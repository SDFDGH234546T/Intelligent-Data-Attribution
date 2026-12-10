"""验证评测数据集、SQL 比对、召回指标、沙箱 Stub 与对比报告。"""

import asyncio
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from app.metadata.models.search import (
    SemanticColumnRecallResult,
    SemanticMetricRecallResult,
    SemanticResourceRecallResponse,
    SemanticTableContext,
    SemanticValueRecallResult,
)
from app.shared.config.app_config import CONFIG_DIR
from evals.harness.sandbox_stub import LocalEvalSandboxStub
from evals.metrics.recall_metrics import aggregate_l1_metrics, evaluate_recall_case
from evals.metrics.sql_compare import compare_result_sets
from evals.reports.diff_report import build_l1_diff_markdown, build_l2_diff_markdown
from evals.validate_dataset import load_dataset, validate_metadata_references


def test_smoke_dataset_has_18_valid_cases() -> None:
    cases = load_dataset(Path("evals/datasets/phase1_smoke.jsonl"))
    assert len(cases) == 18
    errors = validate_metadata_references(cases, CONFIG_DIR / "meta_config.yaml")
    assert errors == []


def test_sql_compare_handles_tolerance_reordering_and_order_sensitivity() -> None:
    res = compare_result_sets(
        ("dt", "gmv"),
        [(date(2026, 6, 1), Decimal("100.12340")), (date(2026, 6, 2), Decimal("200.5"))],
        ("biz_date", "total_gmv"),
        [("2026-06-02", 200.50001), ("2026-06-01", 100.12341)],
        order_sensitive=False,
    )
    assert res.match is True
    assert res.status == "EX_PASS"

    reordered = compare_result_sets(
        ("dt", "gmv"),
        [(date(2026, 6, 1), Decimal("100.0"))],
        ("gmv", "dt"),
        [(100.0, "2026-06-01")],
        order_sensitive=False,
    )
    assert reordered.match is True
    assert reordered.status == "EX_PASS_COL_REORDERED"

    order_fail = compare_result_sets(
        ("k", "v"),
        [("a", 10), ("b", 5)],
        ("k", "v"),
        [("b", 5), ("a", 10)],
        order_sensitive=True,
    )
    assert order_fail.match is False
    assert order_fail.status == "WRONG_RESULT"

    subset = compare_result_sets(
        ("name", "gmv"),
        [("手机", 100)],
        ("id", "name", "gmv"),
        [(1, "手机", 100)],
        order_sensitive=False,
    )
    assert subset.match is False
    assert subset.subset_match is True


def test_recall_metrics_and_local_sandbox_stub(tmp_path: Path) -> None:
    resp = SemanticResourceRecallResponse(
        status="success",
        terms=["下单GMV"],
        tables=[
            SemanticTableContext(
                name="dwd_trade_order_detail_di",
                role="fact",
                description="订单",
                primary_key_columns=["order_detail_id"],
            )
        ],
        columns=[
            SemanticColumnRecallResult(
                t_name="dwd_trade_order_detail_di",
                name="receivable_amount",
                type="DECIMAL",
                description="应收金额",
                alias=[],
                examples=[],
                reference_t_name=None,
                reference_c_name=None,
                inclusion_reasons=["direct_match"],
                rank_score=1.0,
            )
        ],
        metrics=[
            SemanticMetricRecallResult(
                name="下单GMV",
                description="SUM(receivable_amount)",
                alias=[],
                relevant_columns=[],
                rank_score=1.0,
            )
        ],
        values=[
            SemanticValueRecallResult(
                value="支付宝",
                t_name="dim_payment_type",
                c_name="payment_type_name",
                rank_score=1.0,
            )
        ],
        failures=[],
        warnings=[],
        truncated=False,
    )
    payload = {
        "tables": {"dwd_trade_order_detail_di": {"columns": {"receivable_amount": {}}}},
        "metrics": {"下单GMV": {}},
    }
    trace_dict = {
        "steps": {
            "5_context_assembly": {"bloat_ratio": 1.0, "by_reason_count": {"direct_match": 1}},
            "6_payload_projection": {"columns": 1, "payload_bytes": 240, "est_tokens": 60},
        }
    }
    expected = {
        "required_tables": ["dwd_trade_order_detail_di"],
        "required_columns": [["dwd_trade_order_detail_di", "receivable_amount"]],
        "required_metrics": ["下单GMV"],
        "required_values": [["dim_payment_type", "payment_type_name", "支付宝"]],
    }
    case_res = evaluate_recall_case(expected, resp, payload, trace_dict, latency_ms=42.5)
    assert case_res["table_full_hit"] == 1.0
    assert case_res["column_recall"] == 1.0
    assert case_res["metric_recall"] == 1.0
    assert case_res["value_recall"] == 1.0
    summary = aggregate_l1_metrics([case_res])
    assert summary["avg_payload_est_tokens"] == 60

    stub = LocalEvalSandboxStub(tmp_path)
    conv_id = uuid4()
    backend = stub.graph_backend(1, conv_id)
    assert backend.workspace_dir == "/"
    out_path = asyncio.run(
        stub.write_artifact(1, conv_id, "query_1.csv", BytesIO(b"a,b\n1,2\n"))
    )
    assert out_path == "/query_1.csv"
    assert (tmp_path / "user_1" / str(conv_id) / "query_1.csv").read_bytes() == b"a,b\n1,2\n"
    read_res = backend.read(out_path)
    assert read_res.error is None
    assert "1,2" in read_res.file_data["content"]


def test_diff_report_markdown() -> None:
    l2_base = {
        "tag": "v0",
        "summary": {"first_pass_ex": 0.5, "avg_total_tokens": 5000, "cache_hit_ratio": 0.2},
        "cases": [{"case_id": "smoke_001", "verdict": "WRONG_RESULT"}],
    }
    l2_exp = {
        "tag": "exp1",
        "summary": {"first_pass_ex": 0.75, "avg_total_tokens": 3000, "cache_hit_ratio": 0.5},
        "cases": [{"case_id": "smoke_001", "verdict": "EX_FIRST_PASS"}],
    }
    md = build_l2_diff_markdown(l2_base, l2_exp)
    assert "First-Pass EX" in md
    assert "+25.0pp" in md
    assert "smoke_001" in md

    l1_md = build_l1_diff_markdown(
        {"tag": "v0", "modes": {"oracle": {"summary": {"table_full_hit_rate": 0.8}}}},
        {"tag": "exp1", "modes": {"oracle": {"summary": {"table_full_hit_rate": 0.9}}}},
    )
    assert "+10.0pp" in l1_md
