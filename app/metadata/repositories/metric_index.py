# 文件：app/metadata/repositories/metric_index.py
"""指标语义索引访问。"""

from typing import Any

from app.metadata.models.catalog import MetricInfo
from app.metadata.repositories.semantic_index import SemanticIndexRepo


# 【指标语义索引仓储】管理 data-agent-metric 索引的指标全文与向量检索读写（AsyncElasticsearch -> 指标索引操作能力）。
class MetricESRepo(SemanticIndexRepo[MetricInfo, str]):
    """指标全文与向量索引存储。"""

    _index_name = "data-agent-metric"
    _payload_type = MetricInfo

    # 【构造指标白名单过滤条件】将允许检索的指标名集合排序并包装为 ES terms 过滤条件（catalog_keys 集合 -> ES filter DSL 字典）。
    @staticmethod
    def _resource_filter(catalog_keys: frozenset[str]) -> dict[str, Any]:
        """构造指标名称白名单过滤条件。"""
        return {"terms": {"resource_key": sorted(catalog_keys)}}