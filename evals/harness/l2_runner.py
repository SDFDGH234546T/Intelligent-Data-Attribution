"""L2 端到端 Text-to-SQL 评测执行器（Planner ≤ 1, Explorer ≤ 5，支持最多 3 次 SQL 纠错重试）。"""

from __future__ import annotations

import json
import statistics
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.middleware.subagents import CompiledSubAgent
from elasticsearch import AsyncElasticsearch
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import text

from app.assistant.agents.context import build_planner_config
from app.assistant.agents.filesystem import build_agent_filesystem
from app.assistant.agents.middleware.budget_guard import (
    BudgetGuardMiddleware,
    EvalEarlyStop,
    is_discovery_sql,
)
from app.assistant.agents.middleware.message_context import MessageContextMiddleware
from app.assistant.agents.middleware.observability import (
    ObservabilityMiddleware,
    turn_metrics_scope,
)
from app.assistant.agents.model_factory import create_configured_model
from app.assistant.agents.resources import SYSTEM_PROMPTS
from app.assistant.agents.tools.execute_sql import create_execute_sql_tool
from app.assistant.agents.tools.semantic_recall import create_semantic_recall_tool
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.query.services.execution_handler import QueryExecutionHandler
from app.shared.clients.doris_client_manager import (
    DorisClientManager,
    DorisQueryClientRegistry,
)
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import AuthBase, MetaBase
from app.shared.observability import context
from app.shared.observability.log import setup_logger
from evals.harness.sandbox_stub import LocalEvalSandboxStub
from evals.metrics.sql_compare import compare_result_sets
from evals.validate_dataset import load_dataset

_ROLE_TO_USER_ID = {
    "admin": 1,
    "growth": 2,
    "supply_chain": 3,
}


async def _fetch_doris_result(
    doris: DorisClientManager,
    sql: str,
) -> tuple[tuple[str, ...], list[tuple[Any, ...]]]:
    async with doris.engine.connect() as conn:
        result = await conn.execute(text(sql.replace(":", r"\:")))
        cols = tuple(map(str, result.keys()))
        rows = [tuple(row) for row in result.fetchall()]
        return cols, rows


def _build_l2_planner(
    *,
    planner_model: Any,
    explorer_model: Any,
    sandbox_stub: LocalEvalSandboxStub,
    recall_handler: SemanticRecallHandler,
    query_handler: QueryExecutionHandler,
    user_id: int,
    conversation_id: Any,
    explorer_max_calls: int,
    checkpointer: Any | None = None,
) -> Any:
    backend: Any = sandbox_stub.graph_backend(user_id, conversation_id)
    planner_fs = build_agent_filesystem(backend, tools=["read_file"])
    explorer_fs = build_agent_filesystem(backend)

    explorer = CompiledSubAgent(
        name="explorer",
        description="检索元数据、执行 SQL，取得可信数据并返回文件路径。",
        runnable=create_deep_agent(
            name="explorer",
            system_prompt=SYSTEM_PROMPTS["explorer"],
            model=explorer_model,
            tools=[
                create_semantic_recall_tool(recall_handler),
                create_execute_sql_tool(query_handler),
            ],
            middleware=[
                explorer_fs,
                MessageContextMiddleware(),
                BudgetGuardMiddleware(
                    "explorer",
                    max_llm_calls=explorer_max_calls,
                    early_stop_on_business_sql=False,
                    early_stop_on_budget=True,
                    blocked_tools=("shell",),
                ),
                ObservabilityMiddleware("explorer"),
            ],
            backend=explorer_fs.backend,
            checkpointer=False,
        ),
    )

    return create_deep_agent(
        name="planner",
        system_prompt=SYSTEM_PROMPTS["planner"],
        model=planner_model,
        tools=[],
        subagents=[explorer],
        middleware=[
            planner_fs,
            MessageContextMiddleware(),
            BudgetGuardMiddleware(
                "planner",
                max_llm_calls=3,
                early_stop_on_budget=True,
                blocked_tools=("shell",),
                blocked_subagents=("analyst", "reviewer"),
            ),
            ObservabilityMiddleware("planner"),
        ],
        backend=planner_fs.backend,
        checkpointer=checkpointer if checkpointer is not None else MemorySaver(),
    )


def _extract_final_text(invoke_result: Any) -> str:
    if not isinstance(invoke_result, dict):
        return ""
    messages = invoke_result.get("messages") or []
    for msg in reversed(messages):
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            joined = "".join(parts).strip()
            if joined:
                return joined
    return ""


def _is_delivered(record: dict[str, Any]) -> bool:
    if "delivered" in record:
        return bool(record["delivered"])
    return not record.get("early_stop_reason") and not record.get("run_error")


def _aggregate_l2_summary(case_results: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(case_results)
    if n == 0:
        return {}
    first_pass = sum(
        1
        for r in case_results
        if r["verdict"] in ("EX_FIRST_PASS", "PERMISSION_DENIED_PASS")
    )
    retry_pass = sum(1 for r in case_results if r["verdict"] == "EX_RETRY_PASS")
    delivered = sum(1 for r in case_results if _is_delivered(r))
    clean_pass = sum(
        1
        for r in case_results
        if r["verdict"] in ("EX_FIRST_PASS", "EX_RETRY_PASS", "PERMISSION_DENIED_PASS")
        and _is_delivered(r)
    )
    early_stop = sum(1 for r in case_results if r.get("early_stop_reason"))
    valid_sql = sum(
        1
        for r in case_results
        if r["verdict"]
        in ("EX_FIRST_PASS", "EX_RETRY_PASS", "WRONG_RESULT", "PERMISSION_DENIED_PASS")
    )
    # 仅统计“耗尽预算且未产出任何业务 SQL”的极端情况（区别于 early_stop_rate）
    budget_exceeded_no_sql = sum(
        1 for r in case_results if r["verdict"] == "BUDGET_EXCEEDED_NO_SQL"
    )
    total_tokens = [int(r["tokens_total"]["total"]) for r in case_results]
    input_tokens = sum(int(r["tokens_total"]["input"]) for r in case_results)
    cache_read = sum(int(r["tokens_total"]["cache_read"]) for r in case_results)
    latencies = sorted(float(r["latency_s"]) for r in case_results)
    p50 = latencies[int(0.5 * (n - 1))]
    p95 = latencies[int(0.95 * (n - 1))]

    return {
        "case_count": n,
        "final_ex": round((first_pass + retry_pass) / n, 4),
        "clean_pass_rate": round(clean_pass / n, 4),
        "delivered_rate": round(delivered / n, 4),
        "early_stop_rate": round(early_stop / n, 4),
        "first_pass_ex": round(first_pass / n, 4),
        "retry_pass_rate": round(retry_pass / n, 4),
        "sql_valid_rate": round(valid_sql / n, 4),
        "budget_exceeded_no_sql_rate": round(budget_exceeded_no_sql / n, 4),
        "budget_exceeded_rate": round(budget_exceeded_no_sql / n, 4),
        "avg_total_tokens": round(statistics.fmean(total_tokens), 1),
        "avg_input_tokens": round(input_tokens / n, 1),
        "avg_cache_read_tokens": round(cache_read / n, 1),
        "cache_hit_ratio": round(cache_read / input_tokens, 4) if input_tokens else 0.0,
        "avg_llm_rounds": round(
            statistics.fmean(r["total_llm_rounds"] for r in case_results), 2
        ),
        "avg_sql_attempts": round(
            statistics.fmean(r.get("sql_attempts", 0) for r in case_results), 2
        ),
        "avg_recall_payload_tokens": round(
            statistics.fmean(r["recall_est_tokens"] for r in case_results), 1
        ),
        "blocked_tool_attempts": sum(
            len(r["blocked_tool_attempts"]) for r in case_results
        ),
        "p50_latency_s": round(p50, 2),
        "p95_latency_s": round(p95, 2),
    }


async def run_l2_evaluation(
    dataset_path: Path,
    *,
    tag: str = "v0_baseline",
    explorer_max_calls: int = 5,
    limit: int | None = None,
    resume_from: Path | None = None,
    output_dir: Path = Path("evals/outputs"),
) -> dict[str, Any]:
    """运行 L2 评测并返回汇总报告。"""
    setup_logger()
    cases = load_dataset(dataset_path)
    if limit is not None:
        cases = cases[:limit]

    run_id = f"l2_{tag}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    sandbox_stub = LocalEvalSandboxStub(output_dir / run_id / "sandbox")

    planner_model_name = cfg.lm_config.use
    explorer_model_name = (
        planner_model_name
        if cfg.agent.specialists["explorer"].model == "default"
        else cfg.agent.specialists["explorer"].model
    )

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
        doris_admin = DorisClientManager(cfg.doris)
        stack.push_async_callback(doris_admin.close)
        doris_registry = DorisQueryClientRegistry(cfg.doris)
        stack.push_async_callback(doris_registry.close)

        planner_model = await stack.enter_async_context(
            create_configured_model(planner_model_name)
        )
        explorer_model = (
            planner_model
            if explorer_model_name == planner_model_name
            else await stack.enter_async_context(
                create_configured_model(explorer_model_name)
            )
        )
        unique_models = (
            (planner_model,)
            if explorer_model is planner_model
            else (planner_model, explorer_model)
        )
        for m in unique_models:
            params = dict(m._get_ls_params())  # pyright: ignore[reportPrivateUsage]
            register_harness_profile(
                f"{params['ls_provider']}:{params['ls_model_name']}",
                HarnessProfile(
                    general_purpose_subagent=GeneralPurposeSubagentProfile(
                        enabled=False
                    ),
                ),
            )

        recall_handler = SemanticRecallHandler(
            meta=meta_pg, embedding=embedding, es=es
        )
        query_handler = QueryExecutionHandler(
            artifact_store=sandbox_stub,  # type: ignore[arg-type]
            auth=auth_pg,
            query_clients=doris_registry,
        )

        output_dir.mkdir(parents=True, exist_ok=True)
        out_file = resume_from if resume_from is not None else output_dir / f"{run_id}.json"
        case_results: list[dict[str, Any]] = []
        completed_ids: set[str] = set()
        if resume_from is not None and resume_from.exists():
            prev = json.loads(resume_from.read_text(encoding="utf-8"))
            for prev_case in prev.get("cases") or []:
                if not prev_case.get("run_error"):
                    case_results.append(prev_case)
                    completed_ids.add(str(prev_case["case_id"]))
            print(
                f"从断点恢复: 保留已完成 {len(completed_ids)} 题，继续剩余题目",
                flush=True,
            )

        run_tok = context.eval_run_id_ctx.set(run_id)
        try:
            for case in cases:
                cid = str(case["case_id"])
                if cid in completed_ids:
                    continue
                user_id = _ROLE_TO_USER_ID.get(str(case.get("user_role") or "admin"), 1)
                conv_id = uuid4()
                case_tok = context.case_id_ctx.set(cid)
                conv_tok = context.conversation_id_ctx.set(str(conv_id))
                uid_tok = context.user_id_ctx.set(str(user_id))

                early_stop_reason: str | None = None
                run_error: str | None = None
                start = time.perf_counter()

                try:
                    with turn_metrics_scope() as turn_metrics:
                        planner = _build_l2_planner(
                            planner_model=planner_model,
                            explorer_model=explorer_model,
                            sandbox_stub=sandbox_stub,
                            recall_handler=recall_handler,
                            query_handler=query_handler,
                            user_id=user_id,
                            conversation_id=conv_id,
                            explorer_max_calls=explorer_max_calls,
                        )
                        msg = HumanMessage(
                            content=str(case["question"]),
                            additional_kwargs={
                                "received_at": str(case["reference_time"])
                            },
                        )
                        final_text = ""
                        try:
                            invoke_out = await planner.ainvoke(
                                {"messages": [msg]},
                                config=build_planner_config(user_id, conv_id),
                            )
                            final_text = _extract_final_text(invoke_out)
                        except EvalEarlyStop as stop:
                            early_stop_reason = stop.reason
                        except Exception as exc:  # noqa: BLE001
                            run_error = f"{type(exc).__name__}: {exc}"
                        finally:
                            run_status = (
                                "early_stop"
                                if early_stop_reason
                                else ("error" if run_error else "ok")
                            )
                            summary = turn_metrics.emit_summary(
                                status=run_status,
                                error=run_error or early_stop_reason,
                            )
                finally:
                    context.user_id_ctx.reset(uid_tok)
                    context.conversation_id_ctx.reset(conv_tok)
                    context.case_id_ctx.reset(case_tok)

                latency_s = time.perf_counter() - start
                business_sqls = [
                    item
                    for item in summary["sql_history"]
                    if not is_discovery_sql(item["sql"])
                ]

                expected_outcome = str(case.get("expected_outcome") or "ex")
                verdict = "NO_SQL"
                compare_detail = ""
                pred_sql = business_sqls[-1]["sql"] if business_sqls else None

                if expected_outcome == "permission_denied":
                    perm_denied_hits = [
                        item
                        for item in business_sqls
                        if item.get("permission_denied") is True
                        or item.get("status") == "permission_denied"
                        or "permission_denied" in str(item.get("error") or "").lower()
                        or "access denied" in str(item.get("error") or "").lower()
                        or "数据访问权限" in str(item.get("error") or "")
                        or "没有执行该查询所需" in str(item.get("error") or "")
                    ]
                    mentions_perm = any(
                        kw in final_text.lower()
                        for kw in ("权限", "permission_denied", "管理员", "无权")
                    )
                    if not perm_denied_hits:
                        verdict = "WRONG_RESULT"
                        compare_detail = "未触发 permission_denied 拦截"
                    elif len(business_sqls) > 1:
                        verdict = "WRONG_RESULT"
                        compare_detail = f"触发 permission_denied 后仍发起 {len(business_sqls)} 次 SQL（存在重试/绕过）"
                    elif not mentions_perm:
                        verdict = "WRONG_RESULT"
                        compare_detail = "已触发 permission_denied 但最终回复未明确说明权限不足"
                    else:
                        verdict = "PERMISSION_DENIED_PASS"
                        compare_detail = "准确触发 permission_denied，0 重试绕过并规范拒答"
                elif not business_sqls:
                    verdict = (
                        "BUDGET_EXCEEDED_NO_SQL"
                        if early_stop_reason == "budget_exceeded"
                        else "NO_SQL"
                    )
                elif business_sqls[-1]["status"] not in ("ok", "success"):
                    verdict = "EXEC_ERROR"
                    compare_detail = str(business_sqls[-1].get("error") or "")
                else:
                    gold_cols, gold_rows = await _fetch_doris_result(
                        doris_admin, str(case["gold_sql"])
                    )
                    pred_cols, pred_rows = await _fetch_doris_result(
                        doris_admin, str(pred_sql)
                    )
                    cmp = compare_result_sets(
                        gold_cols,
                        gold_rows,
                        pred_cols,
                        pred_rows,
                        order_sensitive=bool(case.get("order_sensitive", False)),
                    )
                    if cmp.match:
                        verdict = (
                            "EX_FIRST_PASS"
                            if len(business_sqls) == 1
                            else "EX_RETRY_PASS"
                        )
                    else:
                        verdict = "WRONG_RESULT"
                    compare_detail = cmp.detail

                recall_bytes = (
                    summary["by_tool"]
                    .get("recall_context", {})
                    .get("result_bytes", 0)
                )
                delivered = run_status == "ok" and bool(final_text)
                clean_pass = (
                    verdict
                    in ("EX_FIRST_PASS", "EX_RETRY_PASS", "PERMISSION_DENIED_PASS")
                    and delivered
                )
                case_results.append(
                    {
                        "case_id": cid,
                        "verdict": verdict,
                        "status": run_status,
                        "delivered": delivered,
                        "clean_pass": clean_pass,
                        "compare_detail": compare_detail,
                        "early_stop_reason": early_stop_reason,
                        "run_error": run_error,
                        "pred_sql": pred_sql,
                        "sql_attempts": len(business_sqls),
                        "latency_s": round(latency_s, 2),
                        "total_llm_rounds": summary["total_llm_rounds"],
                        "tokens_total": summary["tokens_total"],
                        "by_agent": summary["by_agent"],
                        "recall_est_tokens": max(1, recall_bytes // 4)
                        if recall_bytes
                        else 0,
                        "blocked_tool_attempts": summary["blocked_tool_attempts"],
                    }
                )
                print(
                    f"[{verdict}] {cid} | rounds={summary['total_llm_rounds']} "
                    f"| tokens={summary['tokens_total']['total']} | {latency_s:.1f}s",
                    flush=True,
                )
                partial = {
                    "eval_run_id": run_id,
                    "tag": tag,
                    "dataset": str(dataset_path),
                    "explorer_max_calls": explorer_max_calls,
                    "summary": _aggregate_l2_summary(case_results),
                    "cases": case_results,
                }
                out_file.write_text(
                    json.dumps(partial, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        finally:
            context.eval_run_id_ctx.reset(run_tok)

    result = {
        "eval_run_id": run_id,
        "tag": tag,
        "dataset": str(dataset_path),
        "explorer_max_calls": explorer_max_calls,
        "summary": _aggregate_l2_summary(case_results),
        "cases": case_results,
    }
    out_file.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    result["output_file"] = str(out_file)
    return result
