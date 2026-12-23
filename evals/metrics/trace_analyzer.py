"""读取本地 agent_trace_*.jsonl，聚合 Token、轮次与召回 6 步耗时。"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any


def load_trace_events(
    log_dir: Path = Path("logs"),
    *,
    eval_run_id: str | None = None,
) -> list[dict[str, Any]]:
    """从 logs/agent_trace_*.jsonl 读取并可选按 eval_run_id 过滤事件。"""
    events: list[dict[str, Any]] = []
    for path in sorted(log_dir.glob("agent_trace_*.jsonl")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if eval_run_id is not None and item.get("eval_run_id") != eval_run_id:
                continue
            events.append(item)
    return events


def summarize_trace_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """统计 LLM Token 分布、工具耗时及召回 6 步平均耗时。"""
    llm_by_agent: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "latency_ms": 0.0,
        }
    )
    recall_step_latencies: dict[str, list[float]] = defaultdict(list)
    recall_bloat_ratios: list[float] = []

    for ev in events:
        etype = ev.get("event_type")
        if etype == "llm_call":
            agent = str(ev.get("agent") or "unknown")
            usage = ev.get("usage") or {}
            entry = llm_by_agent[agent]
            entry["calls"] += 1
            entry["input_tokens"] += int(usage.get("input_tokens") or 0)
            entry["cache_read_tokens"] += int(usage.get("cache_read_tokens") or 0)
            entry["output_tokens"] += int(usage.get("output_tokens") or 0)
            entry["reasoning_tokens"] += int(usage.get("reasoning_tokens") or 0)
            entry["total_tokens"] += int(usage.get("total_tokens") or 0)
            entry["latency_ms"] = round(entry["latency_ms"] + float(ev.get("latency_ms") or 0.0), 2)
        elif etype == "recall_detail":
            steps = ev.get("steps") or {}
            if "latency_ms" in (steps.get("1_catalog_load") or {}):
                recall_step_latencies["1_catalog_load"].append(
                    float(steps["1_catalog_load"]["latency_ms"])
                )
            if "latency_ms" in (steps.get("2_embedding") or {}):
                recall_step_latencies["2_embedding"].append(
                    float(steps["2_embedding"]["latency_ms"])
                )
            es_lat = sum(
                float(ch.get("latency_ms") or 0.0)
                for ch in (steps.get("3_es_channels") or [])
            )
            recall_step_latencies["3_es_channels_sum"].append(es_lat)
            assembly = steps.get("5_context_assembly") or {}
            if "bloat_ratio" in assembly:
                recall_bloat_ratios.append(float(assembly["bloat_ratio"]))

    return {
        "event_count": len(events),
        "llm_by_agent": {k: dict(v) for k, v in llm_by_agent.items()},
        "recall_step_avg_ms": {
            k: round(statistics.fmean(vals), 2)
            for k, vals in recall_step_latencies.items()
            if vals
        },
        "recall_avg_bloat_ratio": (
            round(statistics.fmean(recall_bloat_ratios), 2)
            if recall_bloat_ratios
            else None
        ),
    }
