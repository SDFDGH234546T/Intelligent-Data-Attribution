# 文件：scripts/trace_report.py
"""按 trace 拉取 LangSmith 运行树，统计一轮对话的耗时分布。

用法：
    uv run python scripts/trace_report.py              # 最近 6 小时最后一条
    uv run python scripts/trace_report.py <trace_id>   # 指定根 run id
"""

import collections
import datetime
import os
import sys
import uuid

from dotenv import load_dotenv
from langsmith import Client

load_dotenv("conf/.env")  # 读 LANGSMITH_API_KEY / ENDPOINT / PROJECT
client = Client()  # 三个变量齐了 SDK 自动连对应区域，不用手填地址
PROJECT = os.getenv("LANGSMITH_PROJECT", "data_agent")
AGENTS = ("planner", "explorer", "analyst", "reviewer")


def sec(run) -> float:
    """单个 run 的墙钟耗时；未结束的记 0。"""
    return (run.end_time - run.start_time).total_seconds() if run.end_time else 0.0


def agent_of(run, by_id: dict) -> str:
    """作用：判断这个 run 由哪个 Agent 发起。
    参数：run 待判断的节点；by_id 全树 {run.id: run}，用来向上找父节点。
    返回：planner / explorer / analyst / reviewer，找不到返回 "-"。
    步骤 1、从当前节点开始向上走；2、遇到名字是四个角色之一的 chain 就返回；
    3、走到根还没命中则返回 "-"。
    """
    cur = run
    while cur is not None:
        # 只有 chain 是角色本体，llm / tool 都挂在它下面
        if cur.run_type == "chain" and cur.name in AGENTS:
            return cur.name
        cur = by_id.get(cur.parent_run_id)
    return "-"


def pick_trace_id() -> uuid.UUID:
    """不传参数时，取最近 6 小时的最后一个根 run。"""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=6)
    # is_root=True 只要根节点：一个用户回合对应一个根 run
    roots = list(client.list_runs(project_name=PROJECT, start_time=since,
                                  is_root=True))
    if not roots:
        raise SystemExit("近 6 小时没有 Trace，先跑一次 Agent 再试")
    roots.sort(key=lambda r: r.start_time)
    return roots[-1].id


def main() -> None:
    trace_id = uuid.UUID(sys.argv[1]) if len(sys.argv) > 1 else pick_trace_id()
    # trace_id 一次拉出整棵树：子 Agent、每轮 LLM、每次工具调用全在里面
    runs = list(client.list_runs(trace_id=trace_id, project_name=PROJECT))
    by_id = {r.id: r for r in runs}
    root = next(r for r in runs if r.parent_run_id is None)

    print(f"trace   {trace_id}")
    print(f"总耗时  {sec(root):.0f}s ({sec(root) / 60:.1f} min)  node={root.name}")
    print(f"节点数  {len(runs)}  status={root.status}")

    # ── ① 按角色聚合：谁占了多少轮 LLM、多少次工具、多少秒
    agg = collections.defaultdict(
        lambda: {"llm": 0, "llm_s": 0.0, "tool": 0, "tool_s": 0.0})
    for r in runs:
        a = agent_of(r, by_id)
        if r.run_type == "llm":
            agg[a]["llm"] += 1
            agg[a]["llm_s"] += sec(r)
        elif r.run_type == "tool":
            # task 是子 Agent 的容器，耗时已被被委派角色记过，再算就翻倍
            if r.name == "task":
                continue
            agg[a]["tool"] += 1
            agg[a]["tool_s"] += sec(r)
    print("\nagent       LLM轮   LLM耗时   工具次   工具耗时")
    for a in sorted(agg, key=lambda k: -(agg[k]["llm_s"] + agg[k]["tool_s"])):
        d = agg[a]
        print(f"{a:<10} {d['llm']:>6}  {d['llm_s']:>7.0f}s {d['tool']:>6}"
              f"  {d['tool_s']:>8.0f}s")

    # ── ② 工具明细：哪种工具被叫得最多（task 单列说明，不计入角色）
    tools = collections.Counter(r.name for r in runs if r.run_type == "tool")
    print(f"\nLLM 调用合计 {sum(agg[a]['llm'] for a in agg)} 轮")
    for name, cnt in tools.most_common():
        total = sum(sec(r) for r in runs if r.run_type == "tool" and r.name == name)
        note = "  ← 嵌套子 Agent，耗时已计入角色" if name == "task" else ""
        print(f"  {name:<16} {cnt:>4} 次  {total:>7.0f}s{note}")

    # ── ③ shell 命令原文：看清模型在反复做什么
    shells = sorted((r for r in runs
                     if r.run_type == "tool" and r.name == "shell"),
                    key=lambda r: r.start_time)
    print(f"\nshell 命令 {len(shells)} 条（前 15 条）")
    for r in shells[:15]:
        cmd = (r.inputs or {}).get("command") or "<未记录>"
        print(f"  {agent_of(r, by_id):<9} {sec(r):>5.1f}s  {cmd[:70]}")


if __name__ == "__main__":
    main()
