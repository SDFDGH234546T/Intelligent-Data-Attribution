# 文件：app/metadata/repositories/semantic_index.py
"""语义索引写入与检索。"""

from abc import ABC, abstractmethod
from typing import Any, ClassVar, cast

from elasticsearch import AsyncElasticsearch
from loguru import logger

from app.metadata.errors import CorruptedSemanticIndexDocumentError
from app.metadata.models.search import (
    SearchHit,
    SemanticIndexDocument,
    SemanticTextType,
)
from app.shared.config.app_config import cfg
from app.shared.database.base import MetaBase

# 精确命中时的加权：名称权重最高、别名次之、描述最低
# 业务词往往就是字段名或别名，精确命中比语义相近更可信
_EXACT_TEXT_BOOSTS: dict[SemanticTextType, float] = {
    "name": 8.0,
    "alias": 6.0,
    "description": 4.0,
}


# 【语义索引抽象仓储基类】封装字段与指标共用的 ES 索引重建、批量写入、全文 BM25 与向量 KNN 检索及结果解析（AsyncElasticsearch -> 泛型语义索引操作基类）。
class SemanticIndexRepo[ItemT: MetaBase, KeyT](ABC):
    """
    抽象仓储基类：字段索引、指标索引共用这套ES读写逻辑
    取值索引data-agent-value结构不一样，不继承这个类
    子类只需要实现：指定索引名、payload实体类型、实现资源过滤方法
    能力：重建索引、批量写入、全文BM25检索、向量knn检索、结果解析
    """
    _index_name: ClassVar[str]
    _payload_type: type[ItemT]

    _index_mappings: ClassVar[dict[str, Any]] = {
        "dynamic": False,  # 关闭动态映射，未知字段不会自动新建索引，防止mapping膨胀
        "properties": {
            "resource_key": {"type": "keyword"},  # 资源唯一标识，用于权限过滤、分组
            "text": {
                "type": "text",  # 可分词文本，用于BM25全文检索
                "analyzer": "ik_max_word",        # 写入分词器，细粒度ik分词
                "search_analyzer": "ik_max_word", # 查询分词器，和写入保持一致
                "fields": {"raw": {"type": "keyword", "ignore_above": 1024}}, # raw子字段，用于精确匹配
            },
            "text_type": {"type": "keyword"},  # 标记文本类型 name/alias/description，用于boost加权
            "embedding": {
                "type": "dense_vector",         # 稠密向量字段，用于向量检索
                "dims": cfg.elasticsearch.embedding_size, # 向量维度，和embedding模型对齐
                "index": True,                  # 开启向量索引
                "similarity": "cosine",         # 使用余弦相似度
                "index_options": {"type": "hnsw"}, # HNSW图索引，加速KNN检索
            },
            "payload": {"type": "object", "enabled": False}, # 快照数据，只存不索引
        },
    }

    # 【初始化语义索引仓储】保存外部传入的异步 ES 客户端实例供子类复用（AsyncElasticsearch -> 仓储实例）。
    def __init__(self, client: AsyncElasticsearch) -> None:
        """绑定 Elasticsearch 客户端，索引名称由子类定义。"""
        # 实现步骤：
        # 1. 将外部传入的异步ES客户端保存到实例变量
        # 2. 索引名、payload模型由子类静态变量提供，基类不硬编码
        self._client = client

    # 【重建语义索引】删除旧索引（忽略 404）并按预定义映射创建新索引，用于全量导入清场（无入参 -> 重置目标 ES 索引）。
    async def reset_index(self) -> None:
        """删除当前索引并使用最新映射重建。"""
        # 提示：忽略 404 删除，再按 _index_mappings 建索引
        # 实现步骤：
        # 1. 执行删除索引，设置ignore_status=404，索引不存在时不报错
        # 2. 使用类上预定义的 _index_mappings 创建新索引
        # 3. 适用场景：元数据全量刷新、重建索引
        await self._client.options(ignore_status=404).indices.delete(
            index = self._index_name
        )
        await self._client.indices.create(
            index = self._index_name, mappings=self._index_mappings
        )

    # 【批量写入语义文档】按批次调用 ES bulk 幂等覆盖写入语义文档，全部成功后统一 refresh（SemanticIndexDocument 列表 -> 写入并刷新 ES 索引）。
    async def write_documents(
            self, documents: list[SemanticIndexDocument], *, batch_size: int = 100
    ) -> None:
        """
        批量写入语义文档，使用ES bulk API
        执行步骤：
        1. 按batch_size把文档切分成多批
        2. 每一批组装bulk扁平指令：index指令行 + 文档内容行交替
        3. 批量提交，关闭单次刷新，减少IO开销
        4. 如果任意一条写入报错，直接抛出异常终止
        5. 全部批次写完之后，统一执行一次索引refresh，新数据可被检索
        注意：文档_id是uuid5确定性id，重复写入等价upsert覆盖，不会新增重复文档
        """
        # 按批次循环，切片分批处理文档
        for offset in range(0, len(documents), batch_size):
            operations: list[dict[str, Any]] = []  # 存放bulk扁平指令数组
            # 取出当前批次文档
            for document in documents[offset: offset + batch_size]:
                # bulk格式：操作行 + 数据行成对追加
                operations.extend(
                    [
                        # index指令：指定索引和文档固定_id，存在则覆盖
                        {"index": {"_index": self._index_name, "_id": document.id}},
                        # 文档源数据
                        {
                            "resource_key": document.resource_key,
                            "text": document.text,
                            "text_type": document.text_type,
                            "embedding": document.embedding,
                            "payload": document.payload,
                        },
                    ]
                )
            # 提交bulk批量写入，refresh=False，写完暂不刷新，提升写入吞吐
            result = await self._client.bulk(operations=operations, refresh=False)
            payload = cast(dict[str, Any], result.body)  # 类型强转，消除类型检查告警
            # 判断bulk里面有没有写入错误
            if payload.get("errors"):
                # 收集出错条目
                failures = [
                    item
                    for item in payload.get("items", [])
                    if item["index"].get("error")
                ]
                raise RuntimeError(
                    f"Elasticsearch 语义索引写入失败: index={self._index_name}, errors={failures[:3]}"
                )
        # 文档非空才统一刷新索引，让新数据可检索
        if documents:
            await self._client.indices.refresh(index=self._index_name)

        """
        result 是 ObjectApiResponse 这个包装对象（es 官方异步客户端的响应封装）
        result.body 才是我们真正关心的、ES 返回的原生 JSON 字典。
        cast 只是给类型检查器（mypy/pylance）做标记，运行时不改变数据。
        1. result（响应包装对象）
        它不是字典，是一个包装类，主要属性：
        .body：ES 返回的原始 json 数据（dict），我们业务都读这个
        .status_code：HTTP 状态码，比如 200
        .headers：http 响应头
        .raw：原始 http 报文
        不能直接写 result["items"]，会报错；必须 result.body["items"]
        2. result.body 固定结构（bulk 返回）
        python
        {
          "took": 42,                # 耗时ms
          "errors": True | False,    # 【重点】整批有没有失败项，我们代码就是判断这个
          "items": [
            # 每一条bulk操作，对应这里一个对象，key就是动作名 index / delete / update
            {
              "index": {
                "_index": "data-agent-column",
                "_id": "xxxx-uuid",
                "_version": 1,
                "result": "created",  # created / updated / noop
                "status": 201,
                # 如果失败，这里会多出 "error" 字段
                "error": {
                  "type": "xxx",
                  "reason": "xxx"
                }
              }
            },
            {
              "index": {
                "_index": "data-agent-column",
                "_id": "yyyy-uuid",
                "status": 200,
                "result": "updated"
              }
            }
          ]
        }
        "errors": false：全部成功
        "errors": true：这批里面至少一条失败，去遍历 items，里面单个 item 的 index.error 就是失败详情
        注意：bulk 是部分成功模型！不是原子事务。一部分成功、一部分失败是允许发生的。我们代码检测到 errors 就直接抛异常，属于业务上选择 “只要有一条失败，整批导入失败”。
        3. 对应你代码里这两行的注释，可以直接替换
        python
        # bulk返回ObjectApiResponse包装对象，.body 才是ES原生响应字典
        result = await self._client.bulk(operations=operations, refresh=False)
        # cast：仅类型提示，告诉类型检查器 body 是dict，运行时无任何操作
        payload = cast(dict[str, Any], result.body)
        """

    # 【全文检索语义命中】构造 dis_max 多档加权全文查询并叠加目录白名单过滤，返回解析后的命中列表（query/catalog_keys/limit -> SearchHit 列表）。
    async def search_text_hits(
        self,
        query: str,
        *,
        catalog_keys: frozenset[KeyT] | None,
        limit: int = 5,
    ) -> list[SearchHit[ItemT]]:
        """按资源白名单执行全文检索并解析命中。"""
        # 提示：dis_max 包三个精确命中（按 text_type 加权）+ match_phrase + match；
        #       catalog_keys 不为 None 时再套 bool.filter 做白名单
        # 实现步骤：
        # 1. 如果传入白名单是空集合，直接返回空列表，不请求ES
        # 2. 循环生成三组精确匹配子查询，分别对应name/alias/description，带上各自boost权重
        # 3. 组合短语匹配、普通分词匹配作为兜底查询，全部放入dis_max
        # 4. dis_max作用：只取多个子查询里最高分，分数不累加，避免分数虚高
        # 5. 存在白名单时，外层包bool，增加filter权限过滤
        # 6. 发起ES检索，拿到结果调用 _parse_hits 解析成业务对象返回
        ...
        # 白名单不是None,但是是空列表! 证明对方要设置白名单,但是没有任何白名单直接返回空,为None证明没关注白名单,直接跳过正常查询全部!
        if catalog_keys is not None and not catalog_keys:
            return []
        # 循环生成三组准确匹配的子查询! 分别为name/alias/description做精准匹配,并且配置权重 boost 8 6 4
        exact_queries = [
            {
                "bool": {
                    "filter" : [ {"term" : {"text_type" : text_type}} ] , # 过滤指定的筛选类型
                    "must" : [{
                        "term" : {
                            "text.raw" : {
                                "value" : query ,
                                "case_insensitive" : True, # 忽略大小写
                            }
                        }
                    }],
                    "boost" : boost,
                }
            } for text_type,boost in _EXACT_TEXT_BOOSTS.items()
        ]
        # 将三路合并到一起 3路精准查询  8 6 4  1路有序分词查询  2 1路无序分词查询 1
        text_query: dict[str,Any] = {
            "dis_max" : {
                "queries" : [
                    * exact_queries ,
                    {
                        "match_phrase" : {
                            "text" : {
                                "query" : query ,
                                "boost" : 2,
                            }
                        }
                    },
                    {
                        "match" : {
                            "text" : {
                                "query" : query ,
                                "boost" : 1,
                            }
                        }
                    },
                ]
            }
        }

        # 配置了白名单,添加白名单处理
        if catalog_keys is not None:
            text_query = {
                "bool":{
                    "must" : [text_query] ,
                    "filter" : [ self._resource_filter(catalog_keys) ]
                }
            }
        result = await self._client.search(
            index = self._index_name,
            query = text_query,
            size  = limit
        )

        return self._parse_hits(result)


    # 【向量检索语义命中】使用 HNSW KNN 在白名单范围内检索余弦相似度达标的近邻文档（embedding/catalog_keys/score_threshold/limit -> SearchHit 列表）。
    async def search_vector_hits(
        self,
        embedding: list[float],
        *,
        catalog_keys: frozenset[KeyT] | None,
        score_threshold: float = 0.6,
        limit: int = 5,
    ) -> list[SearchHit[ItemT]]:
        """按资源白名单执行向量检索并解析命中。"""
        # 提示：knn 参数 field/query_vector/k/num_candidates/similarity，白名单塞 knn.filter
        # 实现步骤：
        # 1. 如果传入白名单是空集合，直接返回空
        # 2. 组装knn向量检索参数：向量字段、输入向量、k、候选池数量、相似度阈值
        # 3. 有白名单时，给knn添加filter条件，在权限范围内检索
        # 4. ES内部走HNSW索引做近邻检索
        # 5. 检索结果交给 _parse_hits 解析包装后返回
        if  catalog_keys is not None and not catalog_keys:
            return []
        # 组装knn向量检索参数
        knn: dict[str,Any] = {
            "field" : "embedding",
            "query_vector" : embedding,
            "k" : limit,
            "num_candidates" : min(10000,max(100,limit * 10)),
            "similarity" : score_threshold,

        }

        # 白名单过滤条件
        if catalog_keys is not None:
            knn['filter'] = self._resource_filter(catalog_keys)

        # 执行向量检索
        result = await self._client.search(
            index = self._index_name,
            knn = knn,
            size  = limit
        )

        # 结果解析
        return self._parse_hits(cast(dict[str,Any],result.body))



    # 【构造资源白名单过滤条件】抽象方法，由子类按自身资源键格式生成 ES filter DSL（catalog_keys 集合 -> ES 过滤条件字典）。
    @staticmethod
    @abstractmethod
    def _resource_filter(catalog_keys: frozenset[KeyT]) -> dict[str, Any]:
        """构造当前资源类型的目录范围过滤条件。"""
        # 实现步骤：
        # 1. 子类单独实现，字段索引、指标索引过滤逻辑不一样
        # 2. 输入是资源key集合，输出ES的filter DSL
        # 3. 用于全文检索、向量检索的权限过滤
        ...

    # 【解析 ES 命中结果】将 ES 原始 hits 中的 payload 反序列化为领域实体，遇到损坏文档时记日志并抛出告警异常（ES 响应字典 -> SearchHit 列表）。
    def _parse_hits(
        self,
        result: dict[str, Any],
    ) -> list[SearchHit[ItemT]]:
        """将 Elasticsearch 命中转换为领域结果。"""
        # 提示：读 _source.payload 还原成 _payload_type；反序列化失败抛
        #       CorruptedSemanticIndexDocumentError（带 index_name 和 document_id）
        # 实现步骤：
        # 1. 遍历ES返回的hits命中数组
        # 2. 取出文档的 _id 和 _source 内的payload快照
        # 3. 使用 _payload_type 模型反序列化payload，得到业务对象
        # 4. 包装成 SearchHit（业务对象 + ES原始score）
        # 5. 捕获解析异常，打警告日志，抛出损坏文档自定义异常，不静默吞错
        search_hits = result['hits']['hits']
        converted: list[SearchHit[ItemT]] = []

        for  hit in  search_hits:
            document_id = "missing"
            try:
                document_id = str(hit['_id'])
                payload = hit["_source"]["payload"]
                converted.append(
                    SearchHit(
                        item=self._payload_type(**payload),  # 类型 new 对象
                        score=float(hit.get("_score") or 0.0)
                    )
                )
            except (TypeError,ValueError,KeyError) as exc:
                # 解析异常，打日志，抛出损坏文档异常
                logger.bind(
                    index_name=self._index_name,
                    document_id=document_id,
                    stage="read-corrupted-document",
                ).warning("语义索引读取到损坏文档")
                raise CorruptedSemanticIndexDocumentError(
                    resource_label="语义索引",
                    index_name=self._index_name,
                    document_id=document_id,
                ) from exc
        return converted

if __name__ == "__main__":
    logger.bind(
        index_name="xxx",
        document_id="jjj",
        stage="read-corrupted-document",
    ).warning("语义索引读取到损坏文档")