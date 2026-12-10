# 文件：app/assistant/agents/tools/semantic_recall.py
"""Explorer 语义召回工具定义。"""

import json
from typing import Any

from langchain.tools import tool
from langchain_core.tools import BaseTool
from loguru import logger

from app.metadata.models.search import (
    SemanticResourceRecallRequest,
    SemanticResourceRecallResponse,
    SemanticResourceType,
)
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.metadata.services.recall_trace import recall_trace_scope


def create_semantic_recall_tool(recall: SemanticRecallHandler) -> BaseTool:
    """创建只负责协议转换的 Explorer 语义召回工具。

    工具不做检索，真正的工作在 SemanticRecallHandler（03_04）；
    异常收成错误字典，不让它穿过工具边界
    """

    @tool(args_schema=SemanticResourceRecallRequest)
    async def recall_context(
        resource_types: list[SemanticResourceType],
        terms: list[str],
        limit_per_type: int = 5,
    ) -> dict[str, Any]:
        """检索字段、指标和字段取值，直接返回本次元数据结果。"""
        # 入参已被 args_schema 校验过：model_construct 跳过二次校验，也不会触发默认值覆盖
        request = SemanticResourceRecallRequest.model_construct(
            terms=terms, resource_types=resource_types, limit_per_type=limit_per_type
        )
        with recall_trace_scope(
            request_summary={
                "terms": terms,
                "resource_types": list(resource_types),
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