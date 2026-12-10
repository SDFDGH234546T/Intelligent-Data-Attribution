"""验证召回阶段 6 步明细追踪与单路 ES 异常降级。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from app.metadata.models.catalog import ColumnInfo, TableInfo
from app.metadata.models.search import SearchHit, SemanticResourceRecallRequest
from app.metadata.services.recall_trace import recall_trace_scope
from app.metadata.services.search import SemanticCatalog, SemanticResourceRecallService


def _make_column(t_name: str, name: str, ref_t: str | None = None, ref_c: str | None = None) -> ColumnInfo:
    return ColumnInfo(
        t_name=t_name,
        name=name,
        type="VARCHAR",
        description=name,
        alias=[],
        examples=["ex1"],
        reference_t_name=ref_t,
        reference_c_name=ref_c,
        index_values=False,
    )


def test_recall_trace_records_six_steps_and_partial_degradation() -> None:
    tables = {
        "orders": TableInfo(
            name="orders",
            role="fact",
            description="订单表",
            primary_key_columns=["order_id"],
        ),
        "dim_cat": TableInfo(
            name="dim_cat",
            role="dim",
            description="类目表",
            primary_key_columns=["cat_id"],
        ),
    }
    col_order_id = _make_column("orders", "order_id")
    col_amount = _make_column("orders", "amount", ref_t="dim_cat", ref_c="cat_id")
    col_cat_id = _make_column("dim_cat", "cat_id")
    col_extra = _make_column("orders", "extra_col")
    catalog = SemanticCatalog(
        tables=tables,
        columns={
            ("orders", "order_id"): col_order_id,
            ("orders", "amount"): col_amount,
            ("dim_cat", "cat_id"): col_cat_id,
            ("orders", "extra_col"): col_extra,
        },
        metrics={},
    )

    embedding_client = MagicMock(aembed_documents=AsyncMock(return_value=[[0.1, 0.2]]))
    column_repo = MagicMock(
        search_text_hits=AsyncMock(
            return_value=[
                SearchHit(item=col_amount, score=10.5),
                SearchHit(item=col_extra, score=5.2),
            ]
        ),
        # 模拟向量通道异常，验证 return_exceptions=True 修复后优雅降级为 partial
        search_vector_hits=AsyncMock(side_effect=RuntimeError("es timeout")),
    )
    service = SemanticResourceRecallService(
        embedding_client=embedding_client,
        column_repo=column_repo,
        metric_repo=MagicMock(),
        value_repo=MagicMock(),
        catalog=catalog,
    )

    request = SemanticResourceRecallRequest(
        terms=["金额"], resource_types=["column"], limit_per_type=1
    )

    async def run():
        with recall_trace_scope(call_id="c-1", request_summary={"terms": ["金额"]}) as trace:
            trace.record_catalog_load(latency_ms=12.0, tables=2, columns=4, metrics=0)
            resp = await service.recall(request)
            trace.record_payload_projection(
                tables=2,
                columns=len(resp.columns),
                metrics=0,
                values=0,
                payload_bytes=512,
                est_tokens=128,
            )
            return resp, trace.to_dict()

    response, detail = asyncio.run(run())

    assert response.status == "partial"
    assert len(response.failures) == 1
    assert response.failures[0].channel == "vector"

    steps = detail["steps"]
    assert steps["1_catalog_load"]["columns"] == 4
    assert steps["2_embedding"]["status"] == "ok"
    assert len(steps["3_es_channels"]) == 2
    col_rank = steps["4_rrf_ranking"]["column"]
    assert col_rank["truncated"] is True
    assert col_rank["selected"][0]["key"] == "orders.amount"
    assert col_rank["borderline_dropped_top5"][0]["key"] == "orders.extra_col"
    assembly = steps["5_context_assembly"]
    assert assembly["by_reason_count"]["direct_match"] == 1
    assert assembly["by_reason_count"]["primary_key"] == 2
    assert assembly["bloat_ratio"] >= 2.0
    assert steps["6_payload_projection"]["payload_bytes"] == 512
