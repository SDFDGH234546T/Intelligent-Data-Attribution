"""L1 元数据召回指标与 6 步性能/膨胀分析。"""

from __future__ import annotations

import statistics
from typing import Any

from app.metadata.models.search import SemanticResourceRecallResponse


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def evaluate_recall_case(
    expected: dict[str, Any],
    response: SemanticResourceRecallResponse,
    payload: dict[str, Any],
    trace_dict: dict[str, Any],
    *,
    latency_ms: float,
) -> dict[str, Any]:
    """计算单条样本的 L1 召回率、载荷体积与 6 步拆解指标。"""
    returned_tables = set((payload.get("tables") or {}).keys())
    returned_columns: set[tuple[str, str]] = {
        (t_name, c_name)
        for t_name, t_info in (payload.get("tables") or {}).items()
        for c_name in (t_info.get("columns") or {})
    }
    returned_metrics = set((payload.get("metrics") or {}).keys())
    returned_values: set[tuple[str, str, str]] = {
        (v.t_name, v.c_name, v.value) for v in response.values
    }

    req_tables = list(expected.get("required_tables") or [])
    req_columns = [(c[0], c[1]) for c in (expected.get("required_columns") or [])]
    req_metrics = list(expected.get("required_metrics") or [])
    req_values = [(v[0], v[1], v[2]) for v in (expected.get("required_values") or [])]

    table_hits = [t for t in req_tables if t in returned_tables]
    col_hits = [c for c in req_columns if c in returned_columns]
    metric_hits = [m for m in req_metrics if m in returned_metrics]
    val_hits = [v for v in req_values if v in returned_values]

    table_recall = len(table_hits) / len(req_tables) if req_tables else 1.0
    column_recall = len(col_hits) / len(req_columns) if req_columns else 1.0
    metric_recall = len(metric_hits) / len(req_metrics) if req_metrics else None
    value_recall = len(val_hits) / len(req_values) if req_values else None

    steps = trace_dict.get("steps") or {}
    assembly = steps.get("5_context_assembly") or {}
    proj = steps.get("6_payload_projection") or {}

    return {
        "status": response.status,
        "truncated": bool(response.truncated),
        "latency_ms": round(latency_ms, 2),
        "table_recall": round(table_recall, 4),
        "table_full_hit": float(len(table_hits) == len(req_tables)),
        "missed_tables": [t for t in req_tables if t not in returned_tables],
        "column_recall": round(column_recall, 4),
        "column_full_hit": float(len(col_hits) == len(req_columns)),
        "missed_columns": [f"{c[0]}.{c[1]}" for c in req_columns if c not in returned_columns],
        "metric_recall": round(metric_recall, 4) if metric_recall is not None else None,
        "missed_metrics": [m for m in req_metrics if m not in returned_metrics],
        "value_recall": round(value_recall, 4) if value_recall is not None else None,
        "missed_values": [f"{v[0]}.{v[1]}={v[2]}" for v in req_values if v not in returned_values],
        "returned_columns": int(proj.get("columns") or len(returned_columns)),
        "bloat_ratio": float(assembly.get("bloat_ratio") or 0.0),
        "payload_bytes": int(proj.get("payload_bytes") or 0),
        "payload_est_tokens": int(proj.get("est_tokens") or 0),
        "by_reason_count": assembly.get("by_reason_count") or {},
    }


def aggregate_l1_metrics(case_results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总 L1 评测集指标。"""
    if not case_results:
        return {}
    n = len(case_results)
    metric_vals = [r["metric_recall"] for r in case_results if r["metric_recall"] is not None]
    value_vals = [r["value_recall"] for r in case_results if r["value_recall"] is not None]
    latencies = [float(r["latency_ms"]) for r in case_results]

    return {
        "case_count": n,
        "table_recall_mean": round(statistics.fmean(r["table_recall"] for r in case_results), 4),
        "table_full_hit_rate": round(statistics.fmean(r["table_full_hit"] for r in case_results), 4),
        "column_recall_mean": round(statistics.fmean(r["column_recall"] for r in case_results), 4),
        "column_full_hit_rate": round(statistics.fmean(r["column_full_hit"] for r in case_results), 4),
        "metric_recall_mean": round(statistics.fmean(metric_vals), 4) if metric_vals else None,
        "value_recall_mean": round(statistics.fmean(value_vals), 4) if value_vals else None,
        "avg_returned_columns": round(statistics.fmean(r["returned_columns"] for r in case_results), 2),
        "avg_bloat_ratio": round(statistics.fmean(r["bloat_ratio"] for r in case_results), 2),
        "avg_payload_bytes": round(statistics.fmean(r["payload_bytes"] for r in case_results), 1),
        "avg_payload_est_tokens": round(statistics.fmean(r["payload_est_tokens"] for r in case_results), 1),
        "truncated_rate": round(sum(1 for r in case_results if r["truncated"]) / n, 4),
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
    }
