# 文件：app/assistant/agents/tools/semantic_recall.py
"""Explorer 语义召回工具定义。"""

import json
from typing import Any

from langchain.tools import tool
from langchain_core.tools import BaseTool
from loguru import logger
from pydantic import BaseModel, Field, field_validator

from app.metadata.models.search import (
    SemanticResourceRecallRequest,
    SemanticResourceRecallResponse,
    SemanticResourceType,
)
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.metadata.services.recall_trace import recall_trace_scope

MAX_RECALL_TERMS = 6


def _normalize_recall_terms(values: list[str]) -> list[str]:
    """去除空白、过滤空串、保序去重，并硬截断至 MAX_RECALL_TERMS 个核心词。"""
    normalized = list(
        dict.fromkeys(value.strip() for value in values if value.strip())
    )
    if not normalized:
        raise ValueError("terms 至少需要一个非空检索词")
    return normalized[:MAX_RECALL_TERMS]


class RecallContextInput(BaseModel):
    """Explorer 语义召回工具入参模型。"""

    terms: list[str] = Field(
        min_length=1,
        max_length=MAX_RECALL_TERMS,
        description=(
            f"核心中文业务词列表，建议 2~5 个、最多 {MAX_RECALL_TERMS} 个"
            f"（超过将自动去重并仅保留前 {MAX_RECALL_TERMS} 个）。"
            "仅传核心指标、维度与过滤值，不要传英文表名/列名或同义重复词。"
        ),
    )
    resource_types: list[SemanticResourceType] = Field(
        min_length=1,
        max_length=3,
        description="需要检索的字段、指标或字段值资源类型，通常传 ['column', 'metric', 'value']",
    )
    limit_per_type: int = Field(
        default=5,
        ge=1,
        le=20,
        description="每类候选的最大数量，范围 1 到 20，默认 5",
    )

    @field_validator("terms", mode="before")
    @classmethod
    def normalize_terms(cls, values: Any) -> Any:
        if not isinstance(values, list):
            return values
        if all(isinstance(v, str) for v in values):
            return _normalize_recall_terms(values)
        return values

    @field_validator("resource_types")
    @classmethod
    def deduplicate_resource_types(
        cls, values: list[SemanticResourceType]
    ) -> list[SemanticResourceType]:
        return list(dict.fromkeys(values))


def create_semantic_recall_tool(recall: SemanticRecallHandler) -> BaseTool:
    """创建只负责协议转换的 Explorer 语义召回工具。

    工具不做检索，真正的工作在 SemanticRecallHandler（03_04）；
    异常收成错误字典，不让它穿过工具边界
    """

    @tool(args_schema=RecallContextInput)
    async def recall_context(
        resource_types: list[SemanticResourceType],
        terms: list[str],
        limit_per_type: int = 5,
    ) -> dict[str, Any]:
        """检索字段、指标和字段取值，返回本次 SQL 所需的元数据。

        terms 请仅传 2~5 个核心中文业务词（最多 6 个，超出将自动去重并截断），
        不要传英文表名/列名或同义重复词。
        """
        capped_terms = _normalize_recall_terms(terms)
        deduped_types = list(dict.fromkeys(resource_types))
        # 入参已由 RecallContextInput 与上方函数规范化：model_construct 跳过二次校验
        request = SemanticResourceRecallRequest.model_construct(
            terms=capped_terms,
            resource_types=deduped_types,
            limit_per_type=limit_per_type,
        )
        with recall_trace_scope(
            request_summary={
                "terms": capped_terms,
                "resource_types": deduped_types,
                "limit_per_type": limit_per_type,
            }
        ) as trace:
            try:
                response = await recall.search(request)
            except Exception as exc:  # noqa: BLE001
                # 堆栈留给日志，给模型的只有错误字典：它可以换词重试而不是直接失败
                logger.exception("语义资源召回失败")
                trace.emit()
                return {
                    "status": "error",
                    "message": "语义资源召回失败",
                    "details": [
                        {
                            "type": type(exc).__name__,
                            "msg": str(exc).strip() or "异常未提供详情",
                        }
                    ],
                }
            payload = _semantic_recall_payload(response)
            payload_bytes = len(
                json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            )
            trace.record_payload_projection(
                tables=len(payload["tables"]),
                columns=sum(
                    len(table["columns"]) for table in payload["tables"].values()
                ),
                metrics=len(payload["metrics"]),
                values=len(response.values),
                payload_bytes=payload_bytes,
                est_tokens=max(1, payload_bytes // 4),
            )
            trace.emit()
            return payload

    return recall_context


def _compact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """剔除空值、空列表与空字典键，减少冗余序列化载荷。"""
    return {
        key: value
        for key, value in data.items()
        if value is not None and value != [] and value != {}
    }


def _semantic_recall_payload(
    response: SemanticResourceRecallResponse,
) -> dict[str, Any]:
    """投影模型执行 SQL 所需的紧凑元数据。

    三份平铺结果组装成 表 -> 列 -> 取值 的嵌套结构，同时剔除空值/空数组并合并外键引用。
    """
    values_by_column: dict[tuple[str, str], list[str]] = {}
    for item in response.values:
        values_by_column.setdefault((item.t_name, item.c_name), []).append(item.value)

    tables: dict[str, dict[str, Any]] = {}
    for item in response.tables:
        table_payload = _compact_dict(
            item.model_dump(include={"role", "description", "primary_key_columns"})
        )
        table_payload["columns"] = {}
        tables[item.name] = table_payload

    for item in response.columns:
        table = tables.get(item.t_name)
        if table is None:
            continue
        column = _compact_dict(
            item.model_dump(include={"type", "description", "alias", "examples"})
        )
        if item.reference_t_name and item.reference_c_name:
            column["ref"] = f"{item.reference_t_name}.{item.reference_c_name}"
        values = values_by_column.get((item.t_name, item.name))
        if values:
            column["values"] = values
        table["columns"][item.name] = column

    metrics = {
        item.name: _compact_dict(
            item.model_dump(include={"description", "alias", "relevant_columns"})
        )
        for item in response.metrics
    }
    return {
        "tables": tables,
        "metrics": metrics,
    }