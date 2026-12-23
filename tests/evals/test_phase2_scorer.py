"""Phase 2 确定性评分器单元测试。"""

from evals.metrics.phase2_scorer import (
    check_fact_anchors,
    score_phase2_case,
    validate_chart_artifact,
    validate_html_artifact,
)


def _valid_html() -> str:
    return (
        "<!doctype html><html><head><style>body{color:#333;}</style></head>"
        "<body><h1>2026年8月类目分析</h1>"
        "<p>手机数码 GMV 达 577.65 万元，家居家装达 243.99 万元，整体较7月微降。</p>"
        '<img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"/>'
        "</body></html>" + " " * 120
    )


def test_validate_html_artifact_passes_and_catches_issues() -> None:
    ok = validate_html_artifact(_valid_html())
    assert ok["valid"] is True
    assert ok["issues"] == []

    bad_html = (
        "<html><body><h1>{{title}}</h1>"
        '<script src="https://cdn.example.com/a.js"></script>'
        "<p>来源 /data/12345678-aaaa/a.csv</p></body></html>" + " " * 120
    )
    bad = validate_html_artifact(bad_html)
    assert bad["valid"] is False
    assert "missing_embedded_chart" in bad["issues"]
    assert "contains_external_resource_url" in bad["issues"]
    assert "contains_script_tag" in bad["issues"]
    assert "contains_unreplaced_placeholder" in bad["issues"]
    assert "leaks_internal_data_path" in bad["issues"]


def test_fact_anchors_handles_wan_and_comma_units() -> None:
    anchors = {
        "required_entities": ["手机数码", "家居家装"],
        "numeric_anchors": [
            {"name": "手机数码GMV", "value": 5776503.77, "rel_tol": 0.01},
            {"name": "整体GMV", "value": 12380304.24, "rel_tol": 0.01},
        ],
        "direction_anchors": [{"name": "环比微降", "any_of": ["微降", "下降"]}],
    }
    res = check_fact_anchors(
        "手机数码 577.65万元，家居家装增长显著，8月整体 12,380,304.24 元，环比微降。",
        anchors,
    )
    assert res["all_passed"] is True
    assert res["passed"] == 5


def test_score_phase2_case_verdict_tiers() -> None:
    case_html = {
        "expected_artifact": "html",
        "fact_anchors": {
            "required_entities": ["手机数码"],
            "numeric_anchors": [{"name": "GMV", "value": 5776503.77, "rel_tol": 0.01}],
        },
    }
    # 1. FULL_PASS
    r1 = score_phase2_case(
        case=case_html,
        run_status="ok",
        final_text="结论如下 [[DATAAGENT_ARTIFACT:/data/x/report.html]]",
        html_files={"report.html": _valid_html()},
        chart_files={},
        budget_exceeded_agents=[],
    )
    assert r1["verdict"] == "FULL_PASS"

    # 2. DEGRADED_PASS (facts ok, analyst budget exceeded and no html)
    r2 = score_phase2_case(
        case=case_html,
        run_status="ok",
        final_text="手机数码 GMV 577.65 万元，因分析超时未生成 HTML。",
        html_files={},
        chart_files={},
        budget_exceeded_agents=["analyst"],
    )
    assert r2["verdict"] == "DEGRADED_PASS"

    # 3. FACT_FAIL
    r3 = score_phase2_case(
        case=case_html,
        run_status="ok",
        final_text="报告已生成。",
        html_files={"report.html": _valid_html().replace("577.65", "100.00")},
        chart_files={},
        budget_exceeded_agents=[],
    )
    assert r3["verdict"] == "FACT_FAIL"

    # 4. Chart-only task
    fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 2048
    assert validate_chart_artifact("trend.png", fake_png)["valid"] is True
    r4 = score_phase2_case(
        case={"expected_artifact": "chart", "fact_anchors": {"required_entities": ["8月22日"]}},
        run_status="ok",
        final_text="峰值在8月22日 [[DATAAGENT_ARTIFACT:/data/x/trend.png]]",
        html_files={},
        chart_files={"trend.png": fake_png},
        budget_exceeded_agents=[],
    )
    assert r4["verdict"] == "FULL_PASS"
