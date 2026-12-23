# 文件：app/metadata/services/recall_trace.py
"""召回阶段 6 步明细追踪采集器。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from app.shared.observability.log import emit_trace_event


def format_recall_key(key: Any) -> str:
    """将字段/指标/取值候选键格式化为可读字符串。"""
    if isinstance(key, tuple):
        return ".".join(str(part) for part in key)
    return str(key)


@dataclass(slots=True)
class RecallTraceCollector:
    """采集单次 recall_context 的 6 个内部步骤明细。"""

    call_id: str | None = None
    request_summary: dict[str, Any] = field(default_factory=dict)
    catalog_load: dict[str, Any] = field(default_factory=dict)
    embedding: dict[str, Any] = field(default_factory=dict)
    es_channels: list[dict[str, Any]] = field(default_factory=list)
    rrf_sources: dict[str, dict[Any, list[str]]] = field(
        default_factory=lambda: {
            "column": defaultdict(list),
            "metric": defaultdict(list),
            "value": defaultdict(list),
        }
    )
    rrf_ranking: dict[str, Any] = field(default_factory=dict)
    context_assembly: dict[str, Any] = field(default_factory=dict)
    payload_projection: dict[str, Any] = field(default_factory=dict)

    def record_catalog_load(
        self,
        *,
        latency_ms: float,
        tables: int,
        columns: int,
        metrics: int,
    ) -> None:
        """Step 1：记录 PG 目录加载耗时与规模。"""
        self.catalog_load = {
            "latency_ms": round(latency_ms, 2),
            "tables": tables,
            "columns": columns,
            "metrics": metrics,
        }

    def record_embedding(
        self,
        *,
        latency_ms: float,
        status: Literal["ok", "error", "skipped"],
        term_count: int,
        error: str | None = None,
    ) -> None:
        """Step 2：记录检索词向量化耗时与状态（不落盘原始浮点向量）。"""
        self.embedding = {
            "latency_ms": round(latency_ms, 2),
            "status": status,
            "term_count": term_count,
            "error": error,
        }

    def record_es_channel(
        self,
        *,
        resource_type: Literal["column", "metric", "value"],
        channel: Literal["fulltext", "vector"],
        term: str,
        latency_ms: float,
        raw_hit_count: int,
        filtered_not_in_catalog: int,
        deduped_in_term: int,
        hits: list[dict[str, Any]],
        error: str | None = None,
    ) -> None:
        """Step 3：记录单通道单检索词 ES 原始命中与过滤计数。"""
        self.es_channels.append(
            {
                "resource_type": resource_type,
                "channel": channel,
                "term": term,
                "latency_ms": round(latency_ms, 2),
                "raw_hit_count": raw_hit_count,
                "filtered_not_in_catalog": filtered_not_in_catalog,
                "deduped_in_term": deduped_in_term,
                "hits": hits,
                "error": error,
            }
        )

    def add_rrf_source(
        self,
        resource_type: Literal["column", "metric", "value"],
        key: Any,
        *,
        term: str,
        channel: Literal["fulltext", "vector"],
        rank: int,
    ) -> None:
        """记录候选在 RRF 中的词与通道贡献来源。"""
        self.rrf_sources[resource_type][key].append(f"{term}/{channel}#{rank}")

    def record_rrf_ranking(
        self,
        resource_type: Literal["column", "metric", "value"],
        *,
        ordered: list[tuple[Any, float]],
        ranked: list[tuple[Any, float]],
        truncated: bool,
        limit: int,
    ) -> None:
        """Step 4：记录 RRF 融合排序、入选来源及截断线外前 5 临界候选。"""
        max_score = ordered[0][1] if ordered else 1.0
        raw_by_key = dict(ordered)
        sources_map = self.rrf_sources.get(resource_type, {})

        selected = [
            {
                "key": format_recall_key(key),
                "rrf_score": round(raw_by_key.get(key, 0.0), 6),
                "norm_score": norm_score,
                "sources": list(sources_map.get(key, [])),
            }
            for key, norm_score in ranked
        ]
        borderline = [
            {
                "key": format_recall_key(key),
                "rrf_score": round(raw_score, 6),
                "norm_score": round(raw_score / max_score, 6) if max_score > 0 else 0.0,
            }
            for key, raw_score in ordered[limit : limit + 5]
        ]
        self.rrf_ranking[resource_type] = {
            "candidate_pool_size": len(ordered),
            "truncated": truncated,
            "selected": selected,
            "borderline_dropped_top5": borderline,
        }

    def record_context_assembly(
        self,
        *,
        by_reason_columns: dict[str, list[str]],
        total_columns: int,
        ranked_cap_hit: bool,
        dropped_by_cap: list[str],
    ) -> None:
        """Step 5：记录上下文装配各原因列数、膨胀比及截断丢弃列。"""
        by_reason_count = {
            reason: len(cols) for reason, cols in by_reason_columns.items()
        }
        direct_count = by_reason_count.get("direct_match", 0)
        bloat_ratio = (
            round(total_columns / direct_count, 2)
            if direct_count > 0
            else float(total_columns)
        )
        self.context_assembly = {
            "by_reason_count": by_reason_count,
            "by_reason_columns": by_reason_columns,
            "total_columns": total_columns,
            "bloat_ratio": bloat_ratio,
            "ranked_cap_hit": ranked_cap_hit,
            "dropped_by_cap": dropped_by_cap,
        }

    def record_payload_projection(
        self,
        *,
        tables: int,
        columns: int,
        metrics: int,
        values: int,
        payload_bytes: int,
        est_tokens: int,
    ) -> None:
        """Step 6：记录最终投影给模型的元数据规模与估算 Token。"""
        self.payload_projection = {
            "tables": tables,
            "columns": columns,
            "metrics": metrics,
            "values": values,
            "payload_bytes": payload_bytes,
            "est_tokens": est_tokens,
        }

    def to_dict(self) -> dict[str, Any]:
        """导出完整 6 步明细字典。"""
        return {
            "call_id": self.call_id,
            "request": self.request_summary,
            "steps": {
                "1_catalog_load": self.catalog_load,
                "2_embedding": self.embedding,
                "3_es_channels": self.es_channels,
                "4_rrf_ranking": self.rrf_ranking,
                "5_context_assembly": self.context_assembly,
                "6_payload_projection": self.payload_projection,
            },
        }

    def emit(self) -> None:
        """向结构化 Trace 日志输出 recall_detail 事件。"""
        emit_trace_event("recall_detail", self.to_dict())


_RECALL_TRACE_CTX: ContextVar[RecallTraceCollector | None] = ContextVar(
    "recall_trace_collector", default=None
)


def get_current_recall_trace() -> RecallTraceCollector | None:
    """获取当前协程上下文中的召回追踪器。"""
    return _RECALL_TRACE_CTX.get()


@contextmanager
def recall_trace_scope(
    *,
    call_id: str | None = None,
    request_summary: dict[str, Any] | None = None,
) -> Generator[RecallTraceCollector]:
    """在当前异步上下文绑定一个 RecallTraceCollector。"""
    collector = RecallTraceCollector(
        call_id=call_id,
        request_summary=request_summary or {},
    )
    token = _RECALL_TRACE_CTX.set(collector)
    try:
        yield collector
    finally:
        _RECALL_TRACE_CTX.reset(token)
