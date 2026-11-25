# 文件：scripts/langsmith_server.py
"""LangSmith 观测小服务：按「会话 → 回合」两级查看本项目每次运行的 Trace。

独立模块，不依赖 app/、不占用 7000/7001 端口。

【怎么启动】
    1. 前提：conf/.env 里已配好 LANGSMITH_API_KEY / LANGSMITH_PROJECT / LANGSMITH_ENDPOINT
       （主项目开了 LANGSMITH_TRACING=true 就不用再改任何东西）。
    2. 在项目根目录执行：
           uv run python scripts/langsmith_server.py
    3. 浏览器打开 http://127.0.0.1:8010
       - 会话卡片：一个 conversation 一张卡，头部有 user、回合数、累计耗时
       - 每回合：彩色流程条（段宽=该角色耗时占比，悬停看 LLM/工具明细）
       - 点回合行「详情」：角色表 / 工具表 / 报错节点 / 慢调用 / shell 命令 / 全部节点

【怎么测试】（接口都能直接 curl，返回 JSON）
    curl "http://127.0.0.1:8010/api/sessions?hours=6"          # 会话列表（含回合）
    curl "http://127.0.0.1:8010/api/trace/<trace_id>/brief"    # 流程条数据（轻量）
    curl "http://127.0.0.1:8010/api/trace/<trace_id>/summary"  # 完整汇总
    curl "http://127.0.0.1:8010/api/trace/<trace_id>"          # 整棵运行树平铺
    trace_id 从 /api/sessions 返回里拿（每个回合的 trace_id 字段）。

【页面看不懂时的口径】
    绿徽=正常完成，红徽=回合报错，蓝徽=还在跑，黄徽=超过 10 分钟；
    流程条里 planner/explorer/analyst/reviewer 分别是蓝/青/橙/紫，
    哪段长说明时间耗在哪个角色身上。

【注意】
    - 首次点开一个没看过的回合要拉整棵树，几秒；之后 10 分钟内是缓存，毫秒级。
    - 只读查询，不影响主应用；关掉服务不影响项目运行。
"""

import collections
import datetime
import os
import threading
import time
import uuid

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from langsmith import Client

load_dotenv("conf/.env")
client = Client()
PROJECT = os.getenv("LANGSMITH_PROJECT", "data_agent")
AGENTS = ("planner", "explorer", "analyst", "reviewer")
SLOW_LLM_S = 60.0        # 单次模型调用超过该秒数在页面标"慢"
ROOT_SLOW_S = 600.0      # 整回合超过 10 分钟标慢
CACHE_TTL_TREE = 600.0   # 运行树缓存 10 分钟
CACHE_TTL_SESSIONS = 60.0  # 会话列表缓存 1 分钟
WARM_LIMIT = 12          # 会话列表刷新后后台预热的回合数

# 只取渲染需要的字段：默认 select 会把每轮 LLM 的完整 messages 拉回来，慢很多
BASE_FIELDS = ["name", "run_type", "parent_run_id", "start_time", "end_time", "error"]

app = FastAPI(title="LangSmith 观测", docs_url=None, redoc_url=None)

_CACHE: dict[str, tuple[float, object]] = {}
_WARMING: set[str] = set()  # 正在后台预热的 trace_id，防止重复起线程


def _cache_get(key: str, ttl: float):
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def _cache_set(key: str, val) -> None:
    _CACHE[key] = (time.monotonic(), val)


def _sec(run) -> float:
    """单个 run 的墙钟耗时；未结束的记 0。"""
    return (run.end_time - run.start_time).total_seconds() if run.end_time else 0.0


def _agent_of(run, by_id: dict) -> str:
    """向上找父节点，命中四个角色之一的 chain 即归属该角色。"""
    cur = run
    while cur is not None:
        if cur.run_type == "chain" and cur.name in AGENTS:
            return cur.name
        cur = by_id.get(cur.parent_run_id)
    return "-"


def _bjt(t: datetime.datetime | None) -> str:
    """UTC 时间转北京时间字符串；空返回 "-"。"""
    if t is None:
        return "-"
    return (t + datetime.timedelta(hours=8)).strftime("%m-%d %H:%M:%S")


def _load_tree(trace_id: str):
    """拉整棵运行树（带 10 分钟缓存）；trace_id 非法或查不到抛 404。"""
    try:
        tid = uuid.UUID(trace_id)
    except ValueError:
        raise HTTPException(400, f"trace_id 不是合法 UUID: {trace_id}")
    cached = _cache_get(f"tree:{tid}", CACHE_TTL_TREE)
    if cached is not None:
        return cached
    runs = list(client.list_runs(trace_id=tid, project_name=PROJECT, select=BASE_FIELDS))
    if not runs:
        raise HTTPException(404, f"LangSmith 里查不到 {trace_id}")
    tree = (runs, {r.id: r for r in runs})
    _cache_set(f"tree:{tid}", tree)
    return tree


def _load_shells(trace_id: str):
    """单独拉 shell 节点（带命令原文），避免为它把整树 inputs 拉一遍。"""
    tid = uuid.UUID(trace_id)
    cached = _cache_get(f"shells:{tid}", CACHE_TTL_TREE)
    if cached is not None:
        return cached
    shells = sorted(
        client.list_runs(trace_id=tid, project_name=PROJECT,
                         run_type="tool", filter='eq(name, "shell")',
                         select=BASE_FIELDS + ["inputs"]),
        key=lambda r: r.start_time,
    )
    _cache_set(f"shells:{tid}", shells)
    return shells


def _aggregate(runs, by_id: dict) -> dict[str, dict]:
    """按角色聚合 LLM/工具的次数与耗时；task 是子 Agent 容器，跳过防翻倍。"""
    agg: dict[str, dict] = collections.defaultdict(
        lambda: {"llm": 0, "llm_s": 0.0, "tool": 0, "tool_s": 0.0})
    for r in runs:
        a = _agent_of(r, by_id)
        if r.run_type == "llm":
            agg[a]["llm"] += 1
            agg[a]["llm_s"] += _sec(r)
        elif r.run_type == "tool":
            if r.name == "task":
                continue
            agg[a]["tool"] += 1
            agg[a]["tool_s"] += _sec(r)
    return agg


def _agents_rows(agg: dict[str, dict]) -> list[dict]:
    """聚合结果转有序行：固定流水线顺序 planner→explorer→analyst→reviewer，其余垫底。"""
    order = list(AGENTS) + [a for a in sorted(agg) if a not in AGENTS]
    rows = []
    for a in order:
        d = agg.get(a)
        if not d or (d["llm"] == 0 and d["tool"] == 0):
            continue
        rows.append({"agent": a, "llm": d["llm"], "llm_s": round(d["llm_s"], 1),
                     "tool": d["tool"], "tool_s": round(d["tool_s"], 1)})
    return rows


@app.get("/api/sessions")
def api_sessions(hours: float = Query(6.0, gt=0, le=48)):
    """会话列表：根 run 按 extra.metadata 的 conversation_id 分组，一话一卡。"""
    cache_key = f"sessions:{hours}"
    items = _cache_get(cache_key, CACHE_TTL_SESSIONS)
    if items is None:
        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
        roots = list(client.list_runs(project_name=PROJECT, start_time=since,
                                      is_root=True, limit=100,
                                      select=BASE_FIELDS + ["extra"]))
        roots.sort(key=lambda r: r.start_time)  # 旧→新，会话内按时间正序
        sessions: dict[str, dict] = {}
        for r in roots:
            md = (r.extra or {}).get("metadata") or {}
            conv = md.get("conversation_id")
            key = str(conv) if conv else "_others_"
            s = sessions.setdefault(key, {
                "conversation_id": key,
                "user_id": md.get("user_id"),
                "turns": [], "total_s": 0.0,
            })
            dur = _sec(r)
            s["total_s"] += dur
            s["turns"].append({
                "trace_id": str(r.id),
                "start": _bjt(r.start_time),
                "dur_s": round(dur, 1),
                "status": "RUNNING" if r.end_time is None else ("ERROR" if r.error else "ok"),
                "slow": dur > ROOT_SLOW_S,
                "error": (r.error or "")[:300] if r.error else "",
            })
        items = []
        for s in sessions.values():
            s["turn_count"] = len(s["turns"])
            s["last"] = s["turns"][-1]["start"] if s["turns"] else "-"
            s["total_s"] = round(s["total_s"], 1)
            items.append(s)
        items.sort(key=lambda s: s["last"], reverse=True)
        _cache_set(cache_key, items)
        _warm_briefs([t["trace_id"] for s in items for t in s["turns"]][:WARM_LIMIT])
    return {"count": len(items), "items": items}


def _warm_briefs(trace_ids: list[str]) -> None:
    """后台线程预热门票概要；跳过已缓存与已在预热中的，出错静默。"""
    todo = [tid for tid in trace_ids
            if _cache_get(f"brief:{tid}", CACHE_TTL_TREE) is None
            and tid not in _WARMING]
    if not todo:
        return

    def run():
        for tid in todo:
            _WARMING.add(tid)
            try:
                _brief_data(tid)
            except Exception:
                pass
            finally:
                _WARMING.discard(tid)

    threading.Thread(target=run, daemon=True).start()


def _brief_data(trace_id: str) -> dict:
    """单回合概要：状态/耗时/节点数 + 各角色 LLM 工具聚合（流程条用），带缓存。"""
    cached = _cache_get(f"brief:{trace_id}", CACHE_TTL_TREE)
    if cached is not None:
        return cached
    runs, by_id = _load_tree(trace_id)
    root = next((r for r in runs if r.parent_run_id is None), None)
    if root is None:
        raise HTTPException(404, "树里没有根节点")
    agg = _aggregate(runs, by_id)
    data = {
        "trace_id": trace_id,
        "status": "RUNNING" if root.end_time is None else ("ERROR" if root.error else "ok"),
        "dur_s": round(_sec(root), 1),
        "nodes": len(runs),
        "agents": _agents_rows(agg),
        "error_count": sum(1 for r in runs if r.error),
        "slow_count": sum(1 for r in runs
                          if r.run_type == "llm" and _sec(r) > SLOW_LLM_S),
    }
    _cache_set(f"brief:{trace_id}", data)
    return data


@app.get("/api/trace/{trace_id}/brief")
def api_brief(trace_id: str):
    """流程条数据源。首次约几秒（拉树），命中缓存毫秒级。"""
    return _brief_data(trace_id)


@app.get("/api/trace/{trace_id}")
def api_trace(trace_id: str):
    """整棵树平铺：每个节点一行，异常节点标红、慢 LLM 标慢。"""
    runs, by_id = _load_tree(trace_id)
    runs = sorted(runs, key=lambda r: r.start_time)
    items = [{
        "name": r.name,
        "type": r.run_type,
        "agent": _agent_of(r, by_id),
        "start": _bjt(r.start_time),
        "dur_s": round(_sec(r), 1),
        "status": "RUNNING" if r.end_time is None else ("ERROR" if r.error else "ok"),
        "slow": r.run_type == "llm" and _sec(r) > SLOW_LLM_S,
        "error": (r.error or "")[:160] if r.error else "",
    } for r in runs]
    return {"trace_id": trace_id, "count": len(items), "items": items}


@app.get("/api/trace/{trace_id}/summary")
def api_summary(trace_id: str):
    """单回合汇总：总耗时、按角色聚合、工具明细、慢 LLM、报错节点、shell 原文。"""
    runs, by_id = _load_tree(trace_id)
    root = next((r for r in runs if r.parent_run_id is None), None)
    if root is None:
        raise HTTPException(404, "树里没有根节点")

    agg = _aggregate(runs, by_id)
    tools = collections.Counter(r.name for r in runs if r.run_type == "tool")
    tool_rows = [{
        "name": name,
        "count": cnt,
        "total_s": round(sum(_sec(r) for r in runs if r.run_type == "tool" and r.name == name), 1),
    } for name, cnt in tools.most_common()]

    shells = _load_shells(trace_id)
    shell_rows = [{
        "agent": _agent_of(r, by_id),
        "dur_s": round(_sec(r), 1),
        "command": str((r.inputs or {}).get("command") or "<未记录>")[:120],
    } for r in shells[:30]]

    slow_llms = [{
        "agent": _agent_of(r, by_id),
        "dur_s": round(_sec(r), 1),
        "start": _bjt(r.start_time),
    } for r in runs if r.run_type == "llm" and _sec(r) > SLOW_LLM_S]

    errors = [{
        "name": r.name,
        "type": r.run_type,
        "start": _bjt(r.start_time),
        "error": (r.error or "")[:200],
    } for r in runs if r.error]

    return {
        "trace_id": trace_id,
        "status": "RUNNING" if root.end_time is None else ("ERROR" if root.error else "ok"),
        "dur_s": round(_sec(root), 1),
        "nodes": len(runs),
        "agents": _agents_rows(agg),
        "tools": tool_rows,
        "slow_llms": slow_llms,
        "errors": errors,
        "shells": shell_rows,
        "shell_total": len(shells),
    }


@app.get("/", response_class=HTMLResponse)
def index():
    """可视化页面：原生 JS fetch 渲染，不引任何前端依赖。"""
    return PAGE


PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>LangSmith 回合观测</title>
<style>
  :root {
    --bg: #f4f6f9; --card: #ffffff; --line: #e6e9ef; --txt: #1f2937;
    --muted: #8a94a6; --accent: #3b82f6;
    --planner: #6366f1; --explorer: #14b8a6; --analyst: #f59e0b;
    --reviewer: #a855f7; --other: #94a3b8;
    --ok: #16a34a; --err: #dc2626; --run: #2563eb; --warn: #d97706;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--txt);
         font: 14px/1.5 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 20px 16px 60px; }
  header { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; margin-bottom: 16px; }
  header h1 { font-size: 19px; margin: 0; letter-spacing: .5px; }
  header .sp { flex: 1; }
  select, button { font: inherit; padding: 5px 12px; border: 1px solid var(--line);
         border-radius: 8px; background: var(--card); cursor: pointer; }
  button:hover { border-color: var(--accent); color: var(--accent); }
  .legend { display: flex; gap: 10px; font-size: 12px; color: var(--muted); align-items: center; }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 4px; }

  .sess { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
          margin-bottom: 14px; overflow: hidden; box-shadow: 0 1px 2px rgba(15,23,42,.04); }
  .sess-h { display: flex; align-items: center; gap: 10px; padding: 11px 16px;
            cursor: pointer; user-select: none; }
  .sess-h:hover { background: #f8fafc; }
  .sess-h .uid { background: #eef2ff; color: #4f46e5; font-weight: 600; font-size: 12px;
                 padding: 2px 9px; border-radius: 999px; }
  .sess-h .cid { font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--muted); }
  .sess-h .meta { margin-left: auto; font-size: 12px; color: var(--muted); }
  .sess-h .arrow { transition: transform .15s; color: var(--muted); font-size: 12px; }
  .sess.closed .arrow { transform: rotate(-90deg); }
  .sess.closed .sess-b { display: none; }

  .turn { border-top: 1px solid var(--line); padding: 10px 16px 12px; }
  .turn-h { display: flex; align-items: center; gap: 10px; cursor: pointer; }
  .turn-h:hover .tt { color: var(--accent); }
  .tt { font-weight: 600; font-size: 13px; }
  .badge { font-size: 11px; padding: 1px 8px; border-radius: 999px; font-weight: 600; }
  .b-ok  { background: #dcfce7; color: var(--ok); }
  .b-err { background: #fee2e2; color: var(--err); }
  .b-run { background: #dbeafe; color: var(--run); }
  .b-warn { background: #fef3c7; color: var(--warn); }
  .dur { font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--txt); }
  .dur.slow { color: var(--warn); font-weight: 700; }
  .turn-h .open { margin-left: auto; font-size: 12px; color: var(--muted); }
  .turn-h .open::after { content: "详情 ▾"; }
  .turn.open .turn-h .open::after { content: "收起 ▴"; }

  .bar { position: relative; height: 14px; border-radius: 7px; background: #eef1f6;
         overflow: hidden; margin: 8px 0 4px 0; }
  .seg { position: absolute; top: 0; height: 100%; min-width: 3px; opacity: .92; }
  .seg:hover { opacity: 1; outline: 1px solid rgba(255,255,255,.8); }
  .bar-cap { font-size: 11px; color: var(--muted); display: flex; gap: 12px; flex-wrap: wrap; }
  .bar-cap b { color: var(--txt); font-weight: 600; }
  .err-line { margin-top: 6px; font-size: 12px; color: var(--err);
              background: #fef2f2; border-radius: 6px; padding: 6px 10px;
              white-space: normal; word-break: break-all; }
  .skeleton { height: 14px; border-radius: 7px; margin: 8px 0 4px;
    background: linear-gradient(90deg,#eef1f6 25%,#e2e7ef 37%,#eef1f6 63%);
    background-size: 400% 100%; animation: sk 1.2s infinite; }
  @keyframes sk { 0% {background-position: 100% 0;} 100% {background-position: 0 0;} }

  .detail { display: none; margin-top: 10px; border-top: 1px dashed var(--line); padding-top: 12px; }
  .turn.open .detail { display: block; }
  .chips { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
  .chip { background: #f1f5f9; border-radius: 8px; padding: 5px 11px; font-size: 12px; }
  .chip b { font-family: ui-monospace, Consolas, monospace; }
  h3 { font-size: 13px; margin: 14px 0 6px; color: #475569; text-transform: none; }
  table { border-collapse: collapse; width: 100%; font-size: 12.5px; background: var(--card); }
  th, td { border: 1px solid var(--line); padding: 4px 9px; text-align: left; }
  th { background: #f8fafc; color: #64748b; font-weight: 600; }
  tr.err td { background: #fef2f2; color: var(--err); }
  tr.slow td { color: var(--warn); font-weight: 600; }
  code { font-family: ui-monospace, Consolas, monospace; font-size: 12px;
         background: #f1f5f9; padding: 1px 5px; border-radius: 4px; }
  details summary { cursor: pointer; font-size: 12.5px; color: var(--accent); margin-top: 10px; }
  .muted { color: var(--muted); }
  .loading { color: var(--muted); font-size: 12px; padding: 6px 0; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>LangSmith 回合观测</h1>
    <div class="legend">
      <span><i class="dot" style="background:var(--planner)"></i>planner</span>
      <span><i class="dot" style="background:var(--explorer)"></i>explorer</span>
      <span><i class="dot" style="background:var(--analyst)"></i>analyst</span>
      <span><i class="dot" style="background:var(--reviewer)"></i>reviewer</span>
      <span><i class="dot" style="background:var(--other)"></i>其他</span>
    </div>
    <div class="sp"></div>
    <select id="hours">
      <option value="1">最近 1 小时</option>
      <option value="6" selected>最近 6 小时</option>
      <option value="24">最近 24 小时</option>
      <option value="48">最近 48 小时</option>
    </select>
    <button onclick="loadSessions()">刷新</button>
  </header>
  <div id="sessions"><div class="loading">加载中…</div></div>
</div>
<script>
const AGENT_COLOR = { planner: "var(--planner)", explorer: "var(--explorer)",
  analyst: "var(--analyst)", reviewer: "var(--reviewer)", "-": "var(--other)" };
const q = s => document.querySelector(s);
const briefCache = {};   // tid -> brief 数据
const detailCache = {};  // tid -> {summary, tree} 已加载的详情
const fmtS = v => v >= 60 ? Math.floor(v/60) + "m" + Math.round(v%60) + "s" : v + "s";

async function loadSessions() {
  q("#sessions").innerHTML = "<div class='loading'>加载中…</div>";
  const data = await (await fetch(`/api/sessions?hours=${q("#hours").value}`)).json();
  if (!data.items.length) { q("#sessions").innerHTML = "<div class='loading'>这段时间没有回合记录</div>"; return; }
  let html = "";
  for (const s of data.items) {
    const isOther = s.conversation_id === "_others_";
    const name = isOther ? "其他散装 run（脚本 / 测试）" : "会话 " + s.conversation_id.slice(0, 8) + "…";
    const uid = isOther ? "" : `<span class="uid">user ${s.user_id}</span>`;
    const closed = isOther ? " closed" : "";
    html += `<div class="sess${closed}" data-cid="${s.conversation_id}">
      <div class="sess-h" onclick="this.parentNode.classList.toggle('closed')">
        ${uid}<span class="tt">${name}</span>
        <span class="meta">${s.turn_count} 个回合 · 累计 ${fmtS(s.total_s)} · 最近 ${s.last}</span>
        <span class="arrow">▾</span>
      </div>
      <div class="sess-b">`;
    for (const t of s.turns) html += turnHtml(t);
    html += `</div></div>`;
  }
  q("#sessions").innerHTML = html;
  // 小并发池拉流程条数据（服务端有缓存+预热，命中即毫秒级）
  const tids = [];
  for (const s of data.items) for (const t of s.turns) tids.push([t.trace_id, t.slow]);
  runPool(tids, 4, ([tid, slow]) => fillBrief(tid, slow));
}

async function runPool(items, size, worker) {
  let i = 0;
  const lanes = Array.from({ length: Math.min(size, items.length) }, async () => {
    while (i < items.length) { const cur = items[i++]; await worker(cur); }
  });
  await Promise.all(lanes);
}

function turnHtml(t) {
  const badge = t.status === "ERROR" ? `<span class="badge b-err">报错</span>`
    : t.status === "RUNNING" ? `<span class="badge b-run">进行中</span>`
    : (t.slow ? `<span class="badge b-warn">超 10 分钟</span>` : `<span class="badge b-ok">完成</span>`);
  return `<div class="turn" id="turn_${t.trace_id}">
    <div class="turn-h" onclick="toggleDetail('${t.trace_id}')">
      <span class="tt">${t.start}</span>${badge}
      <span class="dur${t.slow ? " slow" : ""}">${fmtS(t.dur_s)}</span>
      <span class="open"></span>
    </div>
    <div class="skeleton" id="bar_${t.trace_id}"></div>
    <div class="bar-cap" id="cap_${t.trace_id}"></div>
    ${t.error ? `<div class="err-line">${esc(t.error.slice(0, 160))}</div>` : ""}
    <div class="detail" id="detail_${t.trace_id}"></div>
  </div>`;
}

async function fillBrief(tid, slow) {
  try {
    let b = briefCache[tid];
    if (!b) {
      for (let k = 0; k < 2 && !b; k++) {          // 失败重试一次
        if (k) await new Promise(r => setTimeout(r, 1200));
        try { b = await (await fetch(`/api/trace/${tid}/brief`)).json(); }
        catch (e) { if (k) throw e; }
      }
    }
    briefCache[tid] = b;
    const bar = q("#bar_" + tid), cap = q("#cap_" + tid);
    if (!bar) return;
    const total = b.agents.reduce((x, a) => x + a.llm_s + a.tool_s, 0) || 1;
    let left = 0, segs = "", caps = [];
    for (const a of b.agents) {
      const w = ((a.llm_s + a.tool_s) / total) * 100;
      const c = AGENT_COLOR[a.agent] || AGENT_COLOR["-"];
      const tip = `${a.agent}：LLM ${a.llm}轮/${fmtS(a.llm_s)} · 工具 ${a.tool}次/${fmtS(a.tool_s)}`;
      segs += `<div class="seg" style="left:${left}%;width:${w}%;background:${c}" title="${tip}"></div>`;
      caps.push(`<span><i class="dot" style="background:${c}"></i><b>${a.agent}</b> ${a.llm}轮·${a.tool}次·${fmtS(a.llm_s + a.tool_s)}</span>`);
      left += w;
    }
    bar.outerHTML = `<div class="bar" id="bar_${tid}">${segs}</div>`;
    let extra = ` · <span>${b.nodes} 节点</span>`;
    if (b.error_count) extra += ` · <span style="color:var(--err)">报错 ${b.error_count}</span>`;
    if (b.slow_count) extra += ` · <span style="color:var(--warn)">慢调用 ${b.slow_count}</span>`;
    cap.innerHTML = caps.join("") + extra;
  } catch (e) {
    const bar = q("#bar_" + tid);
    if (bar) bar.outerHTML = `<div class="bar-cap muted">概要加载失败：${esc(String(e).slice(0, 80))}</div>`;
  }
}

async function toggleDetail(tid) {
  const turn = q("#turn_" + tid);
  const opening = !turn.classList.contains("open");
  turn.classList.toggle("open");
  if (!opening) return;
  const box = q("#detail_" + tid);
  if (detailCache[tid]) { box.innerHTML = detailCache[tid]; return; }
  box.innerHTML = "<div class='loading'>拉取整棵运行树…长回合首次约几秒，之后走缓存</div>";
  try {
    const [s, tree] = await Promise.all([
      (await fetch(`/api/trace/${tid}/summary`)).json(),
      (await fetch(`/api/trace/${tid}`)).json(),
    ]);
    box.innerHTML = renderDetail(s, tree);
    detailCache[tid] = box.innerHTML;
  } catch (e) {
    box.innerHTML = `<div class="loading">详情加载失败：${esc(String(e).slice(0, 100))}</div>`;
  }
}

function renderDetail(s, tree) {
  let html = `<div class="chips">
    <span class="chip">状态 <b>${s.status}</b></span>
    <span class="chip">总耗时 <b>${fmtS(s.dur_s)}</b></span>
    <span class="chip">节点 <b>${s.nodes}</b></span>
    <span class="chip">shell <b>${s.shell_total}</b> 条</span>
  </div>`;
  html += `<h3>按角色聚合</h3><table><tr><th>角色</th><th>LLM 轮</th><th>LLM 耗时</th><th>工具次</th><th>工具耗时</th></tr>`;
  for (const a of s.agents) html += `<tr><td><i class="dot" style="background:${AGENT_COLOR[a.agent]||AGENT_COLOR["-"]}"></i>${a.agent}</td><td>${a.llm}</td><td>${fmtS(a.llm_s)}</td><td>${a.tool}</td><td>${fmtS(a.tool_s)}</td></tr>`;
  html += `</table>`;
  html += `<h3>工具明细</h3><table><tr><th>工具</th><th>次数</th><th>总耗时</th></tr>`;
  for (const t of s.tools) html += `<tr><td><code>${t.name}</code></td><td>${t.count}</td><td>${fmtS(t.total_s)}</td></tr>`;
  html += `</table>`;
  if (s.errors.length) {
    html += `<h3>报错节点</h3><table><tr><th>时间</th><th>类型</th><th>节点</th><th>错误</th></tr>`;
    for (const e of s.errors) html += `<tr class="err"><td>${e.start}</td><td>${e.type}</td><td>${e.name}</td><td style="white-space:normal">${esc(e.error)}</td></tr>`;
    html += `</table>`;
  }
  if (s.slow_llms.length) {
    html += `<h3>慢模型调用（&gt;60s）</h3><table><tr><th>时间</th><th>角色</th><th>耗时</th></tr>`;
    for (const e of s.slow_llms) html += `<tr class="slow"><td>${e.start}</td><td>${e.agent}</td><td>${fmtS(e.dur_s)}</td></tr>`;
    html += `</table>`;
  }
  html += `<h3>shell 命令（前 ${s.shells.length} 条）</h3><table><tr><th>角色</th><th>耗时</th><th>命令</th></tr>`;
  for (const c of s.shells) html += `<tr><td>${c.agent}</td><td>${fmtS(c.dur_s)}</td><td style="white-space:normal"><code>${esc(c.command)}</code></td></tr>`;
  html += `</table>`;
  html += `<details><summary>全部节点（${tree.count}，点开看逐条）</summary>
    <table><tr><th>时间</th><th>类型</th><th>节点</th><th>角色</th><th>耗时</th><th>状态</th></tr>`;
  for (const n of tree.items) {
    const cls = n.status === "ERROR" ? " class='err'" : (n.slow ? " class='slow'" : "");
    html += `<tr${cls}><td>${n.start}</td><td>${n.type}</td><td>${n.name}</td><td>${n.agent}</td><td>${fmtS(n.dur_s)}</td><td>${n.status}</td></tr>`;
  }
  return html + `</table></details>`;
}

function esc(s) { return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
loadSessions();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8010, log_level="warning")
