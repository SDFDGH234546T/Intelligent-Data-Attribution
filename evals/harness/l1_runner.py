"""L1 元数据召回离线评测执行器（零 LLM Token）。"""

from __future__ import annotations

import json
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from elasticsearch import AsyncElasticsearch

from app.assistant.agents.tools.semantic_recall import _semantic_recall_payload
from app.metadata.models.search import SemanticResourceRecallRequest
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.metadata.services.recall_trace import recall_trace_scope
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import MetaBase
from app.shared.observability import context
from app.shared.observability.log import setup_logger
from evals.metrics.recall_metrics import aggregate_l1_metrics, evaluate_recall_case
from evals.validate_dataset import load_dataset


async def run_l1_evaluation(
    dataset_path: Path,
    *,
    tag: str = "v0_baseline",
    input_mode: Literal["oracle", "raw", "both"] = "both",
    limit_per_type: int = 5,
    output_dir: Path = Path("evals/outputs"),
) -> dict[str, Any]:
    """运行 L1 召回离线评测并输出报告 JSON。"""
    setup_logger()
    cases = load_dataset(dataset_path)
    run_id = f"l1_{tag}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    modes = ["oracle", "raw"] if input_mode == "both" else [input_mode]

    async with AsyncExitStack() as stack:
        meta_pg = PostgresClientManager(cfg.meta_postgresql, MetaBase)
        stack.push_async_callback(meta_pg.close)
        es = AsyncElasticsearch(hosts=[f"http://{cfg.elasticsearch.host}:{cfg.elasticsearch.port}"])
        stack.push_async_callback(es.close)
        embedding = EmbeddingClient(cfg.embedding)
        stack.push_async_callback(embedding.close)

        handler = SemanticRecallHandler(meta=meta_pg, embedding=embedding, es=es)

        report_by_mode: dict[str, Any] = {}
        run_tok = context.eval_run_id_ctx.set(run_id)
        try:
            for mode in modes:
                case_results: list[dict[str, Any]] = []
                for case in cases:
                    cid = str(case["case_id"])
                    expected = case["expected_recall"]
                    terms = (
                        list(expected["oracle_terms"])
                        if mode == "oracle"
                        else [str(case["question"])]
                    )
                    req = SemanticResourceRecallRequest(
                        terms=terms,
                        resource_types=["column", "metric", "value"],
                        limit_per_type=limit_per_type,
                    )
                    case_tok = context.case_id_ctx.set(f"{cid}:{mode}")
                    try:
                        with recall_trace_scope(
                            request_summary={
                                "terms": terms,
                                "resource_types": ["column", "metric", "value"],
                                "limit_per_type": limit_per_type,
                            }
                        ) as trace:
                            start = time.perf_counter()
                            response = await handler.search(req)
                            latency_ms = (time.perf_counter() - start) * 1000.0
                            payload = _semantic_recall_payload(response)
                            payload_bytes = len(
                                json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                            )
                            trace.record_payload_projection(
                                tables=len(payload["tables"]),
                                columns=sum(len(t["columns"]) for t in payload["tables"].values()),
                                metrics=len(payload["metrics"]),
                                values=len(response.values),
                                payload_bytes=payload_bytes,
                                est_tokens=max(1, payload_bytes // 4),
                            )
                            trace.emit()
                            trace_dict = trace.to_dict()
                    finally:
                        context.case_id_ctx.reset(case_tok)

                    metrics = evaluate_recall_case(
                        expected,
                        response,
                        payload,
                        trace_dict,
                        latency_ms=latency_ms,
                    )
                    metrics["case_id"] = cid
                    metrics["terms"] = terms
                    case_results.append(metrics)

                report_by_mode[mode] = {
                    "summary": aggregate_l1_metrics(case_results),
                    "cases": case_results,
                }
        finally:
            context.eval_run_id_ctx.reset(run_tok)

    output_dir.mkdir(parents=True, exist_ok=True)
    out_file = output_dir / f"{run_id}.json"
    result = {
        "eval_run_id": run_id,
        "tag": tag,
        "dataset": str(dataset_path),
        "limit_per_type": limit_per_type,
        "modes": report_by_mode,
    }
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    result["output_file"] = str(out_file)
    return result
