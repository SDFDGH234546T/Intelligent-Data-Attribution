"""Phase 1.6 多轮对话 L2 评测 CLI（同会话复用 MemorySaver + 逐轮独立预算护栏）。

用法：
    uv run python -m evals.run_multiturn --tag mt_smoke --session mt_002
    uv run python -m evals.run_multiturn --tag mt_baseline
"""

from __future__ import annotations

import argparse
import json
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from deepagents.profiles import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    register_harness_profile,
)
from elasticsearch import AsyncElasticsearch
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from app.assistant.agents.context import build_planner_config
from app.assistant.agents.middleware.budget_guard import (
    EvalEarlyStop,
    is_discovery_sql,
)
from app.assistant.agents.middleware.observability import turn_metrics_scope
from app.assistant.agents.model_factory import create_configured_model
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.query.services.execution_handler import QueryExecutionHandler
from app.shared.async_runtime import run_async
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
from evals.harness.l2_runner import (
    _ROLE_TO_USER_ID,
    _build_l2_planner,
    _extract_final_text,
    _fetch_doris_result,
)
from evals.harness.sandbox_stub import LocalEvalSandboxStub
from evals.metrics.sql_compare import compare_result_sets


def _load_sessions(path: Path) -> list[dict[str, Any]]:
    sessions: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            sessions.append(json.loads(line))
    return sessions


async def run_multiturn_evaluation(
    dataset_path: Path,
    *,
    tag: str = "mt_baseline",
    session_filter: str | None = None,
    explorer_max_calls: int = 5,
    output_dir: Path = Path("evals/outputs"),
) -> dict[str, Any]:
    setup_logger()
    sessions = _load_sessions(dataset_path)
    if session_filter:
        sessions = [s for s in sessions if s.get("session_id") == session_filter]
        if not sessions:
            raise ValueError(f"未在 {dataset_path} 中找到 session_id={session_filter}")

    run_id = f"mt_{tag}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    output_dir.mkdir(parents=True, exist_ok=True)
    sandbox_stub = LocalEvalSandboxStub(output_dir / run_id / "sandbox")

    planner_model_name = cfg.lm_config.use
    explorer_spec = cfg.agent.specialists["explorer"].model
    explorer_model_name = (
        planner_model_name if explorer_spec == "default" else explorer_spec
    )

    async with AsyncExitStack() as stack:
        meta_pg = PostgresClientManager(cfg.meta_postgresql, MetaBase)
        stack.push_async_callback(meta_pg.close)
        auth_pg = PostgresClientManager(cfg.auth_postgresql, AuthBase)
        stack.push_async_callback(auth_pg.close)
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
        if explorer_model_name == planner_model_name:
            explorer_model = planner_model
        else:
            explorer_model = await stack.enter_async_context(
                create_configured_model(explorer_model_name)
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

        out_file = output_dir / f"{run_id}.json"
        session_results: list[dict[str, Any]] = []
        all_turns: list[dict[str, Any]] = []

        run_tok = context.eval_run_id_ctx.set(run_id)
        try:
            for sess in sessions:
                sid = str(sess["session_id"])
                user_id = _ROLE_TO_USER_ID.get(str(sess.get("user_role") or "admin"), 1)
                # 同一会话内共享 conv_id (thread_id) 与同一个 MemorySaver
                conv_id = uuid4()
                shared_checkpointer = MemorySaver()
                turn_results: list[dict[str, Any]] = []

                for turn in sess["turns"]:
                    t_idx = int(turn["turn"])
                    case_label = f"{sid}_T{t_idx}"
                    case_tok = context.case_id_ctx.set(case_label)
                    conv_tok = context.conversation_id_ctx.set(str(conv_id))
                    uid_tok = context.user_id_ctx.set(str(user_id))

                    early_stop_reason: str | None = None
                    run_error: str | None = None
                    final_text = ""
                    history_msg_count = 0
                    start = time.perf_counter()

                    try:
                        with turn_metrics_scope() as turn_metrics:
                            # 每轮重建图以重置单回合预算护栏，但复用 shared_checkpointer
                            planner = _build_l2_planner(
                                planner_model=planner_model,
                                explorer_model=explorer_model,
                                sandbox_stub=sandbox_stub,
                                recall_handler=recall_handler,
                                query_handler=query_handler,
                                user_id=user_id,
                                conversation_id=conv_id,
                                explorer_max_calls=explorer_max_calls,
                                checkpointer=shared_checkpointer,
                            )
                            config = build_planner_config(user_id, conv_id)
                            prev_state = await planner.aget_state(config)
                            prev_msg_count = len(
                                (prev_state.values or {}).get("messages") or []
                            )

                            msg = HumanMessage(
                                content=str(turn["question"]),
                                additional_kwargs={
                                    "received_at": str(sess["reference_time"])
                                },
                            )
                            try:
                                invoke_out = await planner.ainvoke(
                                    {"messages": [msg]},
                                    config=config,
                                )
                                final_text = _extract_final_text(invoke_out)
                            except EvalEarlyStop as stop:
                                early_stop_reason = stop.reason
                            except Exception as exc:  # noqa: BLE001
                                run_error = f"{type(exc).__name__}: {exc}"
                            finally:
                                cur_state = await planner.aget_state(config)
                                history_msg_count = len(
                                    (cur_state.values or {}).get("messages") or []
                                )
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
                    verdict = "NO_SQL"
                    compare_detail = ""
                    subset_match = False
                    pred_sql = business_sqls[-1]["sql"] if business_sqls else None

                    if not business_sqls:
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
                            doris_admin, str(turn["gold_sql"])
                        )
                        pred_cols, pred_rows = await _fetch_doris_result(
                            doris_admin, str(pred_sql)
                        )
                        cmp = compare_result_sets(
                            gold_cols,
                            gold_rows,
                            pred_cols,
                            pred_rows,
                            order_sensitive=bool(turn.get("order_sensitive", False)),
                        )
                        subset_match = cmp.match or cmp.subset_match
                        if cmp.match:
                            verdict = (
                                "EX_FIRST_PASS"
                                if len(business_sqls) == 1
                                else "EX_RETRY_PASS"
                            )
                        else:
                            verdict = "WRONG_RESULT"
                        compare_detail = cmp.detail

                    delivered = run_status == "ok" and bool(final_text)
                    row = {
                        "session_id": sid,
                        "turn": t_idx,
                        "question": turn["question"],
                        "verdict": verdict,
                        "subset_match": subset_match,
                        "delivered": delivered,
                        "compare_detail": compare_detail,
                        "prev_msg_count": prev_msg_count,
                        "after_msg_count": history_msg_count,
                        "pred_sql": pred_sql,
                        "sql_attempts": len(business_sqls),
                        "total_llm_rounds": summary["total_llm_rounds"],
                        "tokens_total": summary["tokens_total"],
                        "latency_s": round(latency_s, 2),
                        "run_error": run_error,
                        "early_stop_reason": early_stop_reason,
                    }
                    turn_results.append(row)
                    all_turns.append(row)
                    print(
                        f"[{verdict}] {case_label} | msgs={prev_msg_count}->{history_msg_count} | "
                        f"subset={subset_match} | rounds={summary['total_llm_rounds']} | "
                        f"tokens={summary['tokens_total']['total']} | {latency_s:.1f}s | {compare_detail}",
                        flush=True,
                    )

                session_pass = all(
                    r["verdict"] in ("EX_FIRST_PASS", "EX_RETRY_PASS") and r["delivered"]
                    for r in turn_results
                )
                session_results.append(
                    {
                        "session_id": sid,
                        "category": sess.get("category"),
                        "session_pass": session_pass,
                        "turns": turn_results,
                    }
                )
        finally:
            context.eval_run_id_ctx.reset(run_tok)

    total_turns = len(all_turns)
    strict_pass = sum(
        1 for r in all_turns if r["verdict"] in ("EX_FIRST_PASS", "EX_RETRY_PASS")
    )
    subset_pass = sum(1 for r in all_turns if r["subset_match"])
    followup_turns = [r for r in all_turns if r["turn"] > 1]
    followup_pass = sum(
        1
        for r in followup_turns
        if r["verdict"] in ("EX_FIRST_PASS", "EX_RETRY_PASS")
    )

    payload = {
        "eval_run_id": run_id,
        "tag": tag,
        "dataset": str(dataset_path),
        "summary": {
            "session_count": len(session_results),
            "session_pass_rate": round(
                sum(1 for s in session_results if s["session_pass"])
                / max(len(session_results), 1),
                4,
            ),
            "turn_count": total_turns,
            "turn_strict_ex": round(strict_pass / max(total_turns, 1), 4),
            "turn_subset_ex": round(subset_pass / max(total_turns, 1), 4),
            "followup_turn_count": len(followup_turns),
            "followup_strict_ex": round(
                followup_pass / max(len(followup_turns), 1), 4
            ),
            "avg_turn_tokens": round(
                sum(r["tokens_total"]["total"] for r in all_turns)
                / max(total_turns, 1),
                1,
            ),
        },
        "sessions": session_results,
        "output_file": str(out_file),
    }
    out_file.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/datasets/phase1_multiturn.jsonl"),
    )
    parser.add_argument("--tag", default="mt_baseline")
    parser.add_argument("--session", default=None, help="仅跑指定 session_id（如 mt_002）")
    parser.add_argument("--explorer-max-calls", type=int, default=5)
    args = parser.parse_args()

    res = run_async(
        run_multiturn_evaluation(
            args.dataset,
            tag=args.tag,
            session_filter=args.session,
            explorer_max_calls=args.explorer_max_calls,
        )
    )
    s = res["summary"]
    print(f"\n=== 多轮评测完成: {res['eval_run_id']} ===")
    print(
        f"SessionPass={s['session_pass_rate']:.1%} | "
        f"TurnStrictEX={s['turn_strict_ex']:.1%} | TurnSubsetEX={s['turn_subset_ex']:.1%} | "
        f"FollowupEX={s['followup_strict_ex']:.1%} ({s['followup_turn_count']}追问轮) | "
        f"AvgTurnTokens={s['avg_turn_tokens']}"
    )
    print(f"结果已保存: {res['output_file']}")


if __name__ == "__main__":
    main()
