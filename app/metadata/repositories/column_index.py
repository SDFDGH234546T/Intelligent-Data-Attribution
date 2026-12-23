# 文件：app/metadata/repositories/column_index.py
"""字段语义索引访问。"""

from typing import Any

from app.metadata.models.catalog import ColumnInfo, ColumnKey, column_resource_key
from app.metadata.repositories.semantic_index import SemanticIndexRepo


# 【字段语义索引仓储】管理 data-agent-column 索引的字段全文与向量检索读写（AsyncElasticsearch -> 字段索引操作能力）。
class ColumnESRepo(SemanticIndexRepo[ColumnInfo, ColumnKey]):
    """字段全文与向量索引存储。"""

    _index_name = "data-agent-column"
    _payload_type = ColumnInfo

    # 【构造字段白名单过滤条件】将允许检索的 (表名, 字段名) 集合转为有序 ES terms 过滤条件（catalog_keys 集合 -> ES filter DSL 字典）。
    @staticmethod
    def _resource_filter(catalog_keys: frozenset[ColumnKey]) -> dict[str, Any]:
        """构造字段资源键白名单过滤条件。"""
        # 提示：把 (表, 字段) 坐标转成 resource_key 字符串，排序后塞进 terms 查询
        # 实现步骤：
        # 1. 遍历传入的 ColumnKey 集合，调用 column_resource_key 生成 resource_key
        # 2. 对 key 列表排序，保证 DSL 稳定
        # 3. 包装成 terms 查询，只匹配白名单内的 resource_key
        return {
            "terms" : {
                "resource_key" : [
                    column_resource_key(t_name,c_name) for t_name,c_name in sorted(catalog_keys)
                ]
            }
        }