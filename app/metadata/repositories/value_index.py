# 文件：app/metadata/repositories/value_index.py
"""字段值索引访问。"""

import json
import uuid
from typing import Any, ClassVar

from elasticsearch import AsyncElasticsearch
from watchfiles import awatch

from app.metadata.models.catalog import ColumnKey, ValueInfo, column_resource_key
from app.metadata.models.search import SearchHit


# 【生成取值文档确定性 ID】基于 (表名, 字段名, 取值) 计算 UUID5，确保重复同步幂等覆盖同一文档（ValueInfo -> 确定性 UUID5 字符串）。
def _value_document_id(value_info: ValueInfo) -> str:
    """作用：由 (表, 字段, 取值) 算出稳定文档 id，重复同步覆盖同一条文档。"""
    # 实现步骤：
    # 1. 按 ["value", 表名, 字段名, 取值] 拼列表，json.dumps 序列化成字符串
    #    （ensure_ascii=False 保留中文原样，separators 紧凑输出，保证同输入同字节串）
    # 2. 以 uuid.NAMESPACE_URL 为命名空间，对序列化结果取 uuid5
    # 3. 转成 str 返回
    identity = json.dumps(
        ["value", value_info.t_name, value_info.c_name, value_info.value],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    # 使用uuid5：基于命名空间+字符串哈希生成确定性uuid；相同输入永远输出同一个id
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))

# 【字段取值索引仓储】管理 data-agent-value 索引的生命周期、批量幂等写入与基于白名单的全文检索（AsyncElasticsearch -> 字段取值索引操作能力）。
class ValueESRepo:
    """字段取值索引存储。"""

    _index_name = "data-agent-value"
    _index_mappings: ClassVar[dict[str, Any]] = {
        "dynamic": False,
        "properties": {
            "resource_key": {"type": "keyword"},
            "value": {
                "type": "text",
                "analyzer": "ik_max_word",
                "search_analyzer": "ik_max_word",
            },
            "t_name": {"type": "keyword"},
            "c_name": {"type": "keyword"},
        },
    }

    # 【初始化取值索引仓储】保存外部传入的异步 ES 客户端实例（AsyncElasticsearch -> ValueESRepo 实例）。
    def __init__(self, client: AsyncElasticsearch) -> None:
        """作用：保存 ES 异步客户端，后续所有读写都通过它发出。"""
        # 实现步骤：
        # 1. 把传入的 AsyncElasticsearch 实例赋给 self._client
        # 2. 索引名由类属性 _index_name 提供，不走构造参数
        self._client = client

    # 【重建取值索引】删除旧取值索引（忽略 404）并按映射新建，用于全量同步前清场（无入参 -> 重置 data-agent-value 索引）。
    async def reset_index(self) -> None:
        """作用：删掉整份取值索引再按映射重建，全量导入前清场。"""
        # 实现步骤：
        # 1. 调 indices.delete，options(ignore_status=404)，索引本来不存在也不报错
        # 2. 调 indices.create，用 _index_mappings 建索引
        # 3. 和 ensure_index 的区别：这里主动丢弃全部旧取值
        await  self._client.options(ignore_status=404).indices.delete(
            index=self._index_name
        )

        await self._client.indices.create(
            index=self._index_name, mappings=self._index_mappings
        )

    # 【确保取值索引存在】索引不存在时按映射创建、已存在时跳过，用于增量同步兜底而不破坏历史数据（无入参 -> 确保索引可用）。
    async def ensure_index(self) -> None:
        """作用：索引不存在才创建，增量同步用，绝不动已有数据。"""
        # 实现步骤：
        # 1. 调 indices.exists 判断索引是否存在
        # 2. 不存在才 create，存在直接返回
        # 3. 增量同步不能删索引（删了历史取值就没了），这里只做存在性兜底
        #
        if not await self._client.indices.exists(index=self._index_name):
            await self._client.indices.create(
                index=self._index_name, mappings=self._index_mappings
            )

    # 【批量幂等写入字段取值】按确定性文档 ID 分批执行 ES bulk 写入，存在则覆盖、不存在则新增（value_infos 列表与 batch_size -> 写入 ES 取值索引）。
    async def upsert(
        self,
        value_infos: list[ValueInfo],
        batch_size: int = 500,
    ) -> None:
        """作用：按稳定 id 分批写入取值文档，存在则覆盖、不存在则新增。"""
        # 实现步骤：
        # 1. 按 batch_size 切片，每片拼一批 bulk 指令
        # 2. 每个取值拼两行：index 动作行（_index + _id=_value_document_id）+ 文档数据行
        # 3. 数据行填 value / t_name / c_name / resource_key（resource_key 用 column_resource_key 拼）
        # 4. bulk(refresh=False) 写入；返回结果有 errors 就抛 RuntimeError
        # 5. 刷新不在这里做，由调用方写完全部批次后统一调 refresh
        # 按batch_size切片, 分批bulk, 防止单次bulk数据量过大
        for i  in range(0,len(value_infos),batch_size):
            batch = value_infos[i : i + batch_size]
            # 定义bulk指令数组
            operations = []

            for value_info in batch:
                operations.append(
                    {
                        "index" : {
                            "_index" : self._index_name,
                            "_id" : _value_document_id(value_info)
                        }
                    }
                )

                operations.append(
                    {
                        "value" : value_info.value,
                        "t_name" : value_info.t_name,
                        "c_name" : value_info.c_name,
                        "resource_key" : column_resource_key(value_info.t_name, value_info.c_name)
                    }
                )
            result = await self._client.bulk(operations=operations, refresh=False)
            if result.body.get("errors"):
                raise RuntimeError("Elasticsearch 批量写入存在失败项")


    # 【刷新取值索引】触发 ES refresh 使刚写入的字段取值立即对检索可见（无入参 -> 刷新 data-agent-value 索引）。
    async def refresh(self) -> None:
        """作用：把写入缓冲区刷成可检索分段，让刚写的取值立刻能搜到。"""
        # 实现步骤：
        # 1. 调 indices.refresh(index=_index_name)，等本次刷新完成
        await self._client.indices.refresh(index=self._index_name)

    # 【检索字段取值命中】在白名单字段范围内对 value 字段执行 BM25 全文匹配并返回达标候选（keyword/catalog_columns/score_threshold/limit -> SearchHit[ValueInfo] 列表）。
    async def search_hits(
        self,
        keyword: str,
        *,
        catalog_columns: frozenset[ColumnKey] | None,
        score_threshold: float = 0.6,
        limit: int = 5,
    ) -> list[SearchHit[ValueInfo]]:
        """作用：在白名单字段范围内按关键词字面匹配取值，返回命中项和分数。"""
        # 实现步骤：
        # 1. 白名单是空集合（不是 None）直接返回 []，不请求 ES
        # 2. 基础查询：match 查 value 字段，交给 ik 分词
        # 3. 有白名单时外层包 bool：must 放 match，filter 放 terms(resource_key)
        # 4. 调 search，带 min_score=score_threshold、size=limit
        # 5. 逐条把 _source 的 value/t_name/c_name 还原成 ValueInfo，分数装进 SearchHit
        # 白名单不为空、但是是空集合，直接返回空列表，没有可检索的字段权限
        if catalog_columns is not None and not catalog_columns:
            return []

        # 基础查询：match对value字段做BM25分词检索
        query: dict[str, Any] = {"match": {"value": keyword}}

        # 传入白名单
        if catalog_columns is not None:
            query = {
                "bool" : {
                    "must" : [
                        query
                    ] ,
                    "filter" : [
                        {"terms": {"resource_key": [column_resource_key(t_name, c_name) for t_name, c_name in catalog_columns]}},
                    ]
                }
            }

        result = await self._client.search(
            index = self._index_name,
            query = query,
            min_score = score_threshold,
            size = limit,
        )

        # 取出ES返回原始json体
        payload = result.body

        # 遍历命中列表，把_source里的数据组装成ValueInfo业务对象，包装成SearchHit返回
        return [
            SearchHit(
                item=ValueInfo(
                    value=hit["_source"]["value"],
                    t_name=hit["_source"]["t_name"],
                    c_name=hit["_source"]["c_name"],
                ),
                score=float(hit.get("_score") or 0.0),  # 取出BM25打分，无分数默认0
            )
            for hit in payload["hits"]["hits"]
        ]