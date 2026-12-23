"""Phase 2 分析与可视化全链路评测 CLI（真实远程 Docker 沙箱 + 4 Agent 全链路）。

用法：
    uv run python -m evals.run_phase2 --tag p2_v0_baseline
    uv run python -m evals.run_phase2 --tag p2_v0_baseline --case p2_001
    uv run python -m evals.run_phase2 --resume evals/outputs/p2_p2_v0_baseline_xxx.json
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from elasticsearch import AsyncElasticsearch
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from loguru import logger

from app.assistant.agents.context import build_planner_config
from app.assistant.agents.manager import AgentManager
from app.assistant.agents.middleware.observability import turn_metrics_scope
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.query.services.execution_handler import QueryExecutionHandler
from app.sandbox.manager import DockerSandboxManager
from app.shared.async_runtime import run_async
from app.shared.clients.doris_client_manager import DorisQueryClientRegistry
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import AuthBase, MetaBase
from app.shared.observability import context
from app.shared.observability.log import setup_logger
from evals.harness.l2_runner import _ROLE_TO_USER_ID, _extract_final_text
from evals.metrics.phase2_scorer import score_phase2_case

_BUDGET_EXCEEDED_MSG_RE = re.compile(r"子智能体\s+(\w+)\s+已达到本轮模型调用上限")


def _load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def _detect_budget_exceeded_agents(messages: list[Any], err_text: str | None) -> list[str]:
    agents: list[str] = []
    for msg in messages:
        if isinstance(msg, ToolMessage):
            content = str(msg.content or "")
            for m in _BUDGET_EXCEEDED_MSG_RE.finditer(content):
                name = m.group(1)
                if name not in agents:
                    agents.append(name)
    if err_text:
        m = re.search(r"Agent '(\w+)' exceeded max LLM calls budget", err_text)
        if m and m.group(1) not in agents:
            agents.append(m.group(1))
    return agents


async def _collect_workspace_artifacts(
    backend: Any,
    local_case_dir: Path,
) -> tuple[dict[str, str], dict[str, bytes], list[str]]:
    """列出并下载沙箱工作区内的 .html / .png / .svg 产物，同时备份到本地目录。"""
    workspace_dir = backend.workspace_dir
    find_cmd = (
        f"find {workspace_dir} -maxdepth 3 -type f "
        r"\( -iname '*.html' -o -iname '*.png' -o -iname '*.svg' -o -iname '*.py' \)"
    )
    shell_res = await backend.run_shell(find_cmd)
    raw_paths = [
        line.strip()
        for line in (shell_res.output or "").splitlines()
        if line.strip().startswith("/")
    ]
    script_files = [Path(p).name for p in raw_paths if p.lower().endswith(".py")]
    target_paths = [
        p
        for p in raw_paths
        if p.lower().endswith((".html", ".png", ".svg"))
    ]
    html_files: dict[str, str] = {}
    chart_files: dict[str, bytes] = {}
    if not target_paths:
        return html_files, chart_files, script_files

    local_case_dir.mkdir(parents=True, exist_ok=True)
    downloads = await backend.adownload_files(target_paths)
    for item in downloads:
        if item.error or not item.content:
            continue
        name = Path(item.path).name
        data = item.content
        (local_case_dir / name).write_bytes(data)
        if name.lower().endswith(".html"):
            html_files[name] = data.decode("utf-8", errors="replace")
        elif name.lower().endswith((".png", ".svg")):
            chart_files[name] = data
    return html_files, chart_files, script_files


def _summarize_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    if total == 0:
        return {"total_cases": 0}
    verdict_counts: dict[str, int] = {}
    for r in results:
        v = r["verdict"]
        verdict_counts[v] = verdict_counts.get(v, 0) + 1

    delivered = sum(1 for r in results if r["delivered"])
    artifact_pass = sum(1 for r in results if r["artifact_pass"])
    full_pass = verdict_counts.get("FULL_PASS", 0)
    degraded_pass = verdict_counts.get("DEGRADED_PASS", 0)
    analyst_exceeded = sum(
        1 for r in results if "analyst" in (r.get("budget_exceeded_agents") or [])
    )
    fact_passed = sum(r["facts"]["passed"] for r in results)
    fact_total = sum(r["facts"]["total"] for r in results)
    latencies = [r["latency_s"] for r in results]
    tokens = [r["tokens_total"].get("total", 0) for r in results]
    rounds = [r["total_llm_rounds"] for r in results]

    by_agent_totals: dict[str, dict[str, float]] = {}
    for r in results:
        for agent, stats in (r.get("by_agent") or {}).items():
            agg = by_agent_totals.setdefault(
                agent, {"rounds": 0.0, "tokens": 0.0, "latency_s": 0.0}
            )
            agg["rounds"] += float(stats.get("llm_rounds", 0))
            agg["tokens"] += float(
                stats.get("input_tokens", 0) + stats.get("output_tokens", 0)
            )
            agg["latency_s"] += float(stats.get("latency_ms", 0.0)) / 1000.0
    avg_by_agent = {
        agent: {
            "avg_rounds": round(v["rounds"] / total, 2),
            "avg_tokens": round(v["tokens"] / total, 1),
            "avg_latency_s": round(v["latency_s"] / total, 2),
        }
        for agent, v in by_agent_totals.items()
    }

    return {
        "total_cases": total,
        "verdict_counts": verdict_counts,
        "full_pass_rate": round(full_pass / total, 4),
        "usable_pass_rate": round((full_pass + degraded_pass) / total, 4),
        "delivered_rate": round(delivered / total, 4),
        "artifact_pass_rate": round(artifact_pass / total, 4),
        "fact_anchor_recall": round(fact_passed / fact_total, 4) if fact_total else 1.0,
        "analyst_budget_exceeded_rate": round(analyst_exceeded / total, 4),
        "avg_total_tokens": round(sum(tokens) / total, 1),
        "avg_llm_rounds": round(sum(rounds) / total, 2),
        "p50_latency_s": round(statistics.median(latencies), 2),
        "avg_latency_s": round(sum(latencies) / total, 2),
        "avg_by_agent": avg_by_agent,
    }


def _save_report(
    out_path: Path,
    *,
    run_id: str,
    tag: str,
    dataset: str,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    report = {
        "run_id": run_id,
        "tag": tag,
        "dataset": dataset,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "summary": _summarize_results(results),
        "cases": results,
    }
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


async def run_phase2_evaluation(
    dataset_path: Path,
    *,
    tag: str = "p2_v0_baseline",
    case_filter: str | None = None,
    resume_path: Path | None = None,
    output_dir: Path = Path("evals/outputs"),
) -> dict[str, Any]:
    setup_logger()
    cases = _load_cases(dataset_path)
    if case_filter:
        cases = [c for c in cases if c.get("case_id") == case_filter]
        if not cases:
            raise ValueError(f"未在 {dataset_path} 中找到 case_id={case_filter}")

    output_dir.mkdir(parents=True, exist_ok=True)
    completed_by_id: dict[str, dict[str, Any]] = {}
    if resume_path is not None:
        prev = json.loads(resume_path.read_text(encoding="utf-8"))
        run_id = prev["run_id"]
        tag = prev.get("tag", tag)
        out_path = resume_path
        for item in prev.get("cases") or []:
            completed_by_id[item["case_id"]] = item
        logger.info("断点续跑：已加载 {} 条完成用例", len(completed_by_id))
    else:
        run_id = f"p2_{tag}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
        out_path = output_dir / f"{run_id}.json"

    async with AsyncExitStack() as stack:
        auth_pg = PostgresClientManager(cfg.auth_postgresql, AuthBase)
        stack.push_async_callback(auth_pg.close)
        meta_pg = PostgresClientManager(cfg.meta_postgresql, MetaBase)
        stack.push_async_callback(meta_pg.close)
        es = AsyncElasticsearch(
            hosts=[f"http://{cfg.elasticsearch.host}:{cfg.elasticsearch.port}"],
            request_timeout=30.0,
        )
        stack.push_async_callback(es.close)
        embedding = EmbeddingClient(cfg.embedding)
        stack.push_async_callback(embedding.close)
        doris_registry = DorisQueryClientRegistry(cfg.doris)
        stack.push_async_callback(doris_registry.close)
        recall = SemanticRecallHandler(meta_pg, embedding, es)

        results: list[dict[str, Any]] = []
        for idx, case in enumerate(cases, 1):
            case_id = case["case_id"]
            if case_id in completed_by_id:
                results.append(completed_by_id[case_id])
                print(
                    f"[{idx}/{len(cases)}] {case_id} SKIP (cached: {completed_by_id[case_id]['verdict']})",
                    flush=True,
                )
                continue

            role = case.get("user_role", "admin")
            user_id = _ROLE_TO_USER_ID[role]
            conv_id = uuid4()
            ref_time = case.get("reference_time", "2026-09-01 10:00:00")
            print(f"[{idx}/{len(cases)}] Running {case_id} ({case.get('category')})...", flush=True)

            t0 = time.perf_counter()
            run_status = "ok"
            err_text: str | None = None
            final_text = ""
            messages: list[Any] = []
            html_files: dict[str, str] = {}
            chart_files: dict[str, bytes] = {}
            script_files: list[str] = []

            # 每道题独立创建/释放 DockerSandboxManager，避免长跑多题累积 SSH channel 撞上限
            async with AsyncExitStack() as case_stack:
                sandbox = DockerSandboxManager()
                case_stack.push_async_callback(sandbox.close)
                await sandbox.init()
                query_handler = QueryExecutionHandler(sandbox, auth_pg, doris_registry)
                agents = AgentManager(MemorySaver(), sandbox, recall, query_handler)
                case_stack.push_async_callback(agents.close)
                await agents.init()

                t_eval = context.eval_run_id_ctx.set(run_id)
                t_case = context.case_id_ctx.set(case_id)
                t_conv = context.conversation_id_ctx.set(str(conv_id))
                t_uid = context.user_id_ctx.set(str(user_id))
                try:
                    graph = await agents.create_planner(user_id, conv_id)
                    config = build_planner_config(user_id, conv_id)
                    msg = HumanMessage(
                        content=case["question"],
                        additional_kwargs={"received_at": ref_time},
                    )
                    with turn_metrics_scope() as collector:
                        try:
                            out = await graph.ainvoke({"messages": [msg]}, config=config)
                            messages = list(out.get("messages") or [])
                            final_text = _extract_final_text(out)
                        except Exception as exc:  # noqa: BLE001
                            run_status = "error"
                            err_text = f"{type(exc).__name__}: {exc}"
                            logger.exception("Phase 2 case {} 异常", case_id)
                        summary_evt = collector.emit_summary(
                            status=run_status, error=err_text
                        )
                finally:
                    context.user_id_ctx.reset(t_uid)
                    context.conversation_id_ctx.reset(t_conv)
                    context.case_id_ctx.reset(t_case)
                    context.eval_run_id_ctx.reset(t_eval)

                latency_s = round(time.perf_counter() - t0, 2)
                try:
                    backend = await sandbox.get_backend(user_id, conv_id)
                    local_case_dir = output_dir / run_id / case_id
                    html_files, chart_files, script_files = (
                        await _collect_workspace_artifacts(backend, local_case_dir)
                    )
                    await backend.run_shell(f"rm -rf {backend.workspace_dir}")
                except Exception as cleanup_exc:  # noqa: BLE001
                    logger.warning("拉取或清理远程沙箱工作区失败: {}", cleanup_exc)

            budget_exceeded_agents = _detect_budget_exceeded_agents(messages, err_text)
            scored = score_phase2_case(
                case=case,
                run_status=run_status,
                final_text=final_text,
                html_files=html_files,
                chart_files=chart_files,
                budget_exceeded_agents=budget_exceeded_agents,
            )

            case_record = {
                "case_id": case_id,
                "category": case.get("category"),
                "expected_artifact": case.get("expected_artifact"),
                "latency_s": latency_s,
                "run_status": run_status,
                "error": err_text,
                "script_files": script_files,
                "total_llm_rounds": summary_evt.get("total_llm_rounds", 0),
                "total_tool_calls": summary_evt.get("total_tool_calls", 0),
                "tokens_total": summary_evt.get("tokens_total") or {},
                "by_agent": summary_evt.get("by_agent") or {},
                "by_tool": summary_evt.get("by_tool") or {},
                "final_text_preview": final_text[:600],
                **scored,
            }
            results.append(case_record)
            _save_report(
                out_path,
                run_id=run_id,
                tag=tag,
                dataset=str(dataset_path),
                results=results,
            )
            print(
                f"  -> {case_id}: {case_record['verdict']} | "
                f"art={case_record['artifact_pass']}({case_record['artifact_issues']}) | "
                f"facts={case_record['facts']['passed']}/{case_record['facts']['total']} | "
                f"exceeded={budget_exceeded_agents} | "
                f"rounds={case_record['total_llm_rounds']} | "
                f"tokens={case_record['tokens_total'].get('total', 0)} | "
                f"lat={latency_s}s",
                flush=True,
            )

    final_report = _save_report(
        out_path,
        run_id=run_id,
        tag=tag,
        dataset=str(dataset_path),
        results=results,
    )
    print(f"\nReport saved: {out_path}")
    print(json.dumps(final_report["summary"], ensure_ascii=False, indent=2))
    return final_report


def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 2 分析与可视化全链路评测")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/datasets/phase2_analysis.jsonl"),
    )
    parser.add_argument("--tag", type=str, default="p2_v0_baseline")
    parser.add_argument("--case", type=str, default=None)
    parser.add_argument("--resume", type=Path, default=None)
    args = parser.parse_args()
    run_async(
        run_phase2_evaluation(
            args.dataset,
            tag=args.tag,
            case_filter=args.case,
            resume_path=args.resume,
        )
    )


if __name__ == "__main__":
    main()
