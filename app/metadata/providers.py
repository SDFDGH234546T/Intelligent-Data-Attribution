# 文件：app/metadata/providers.py
"""元数据应用服务组装。"""

import asyncio
import time

from elasticsearch import AsyncElasticsearch

from app.metadata.repositories.column_index import ColumnESRepo
from app.metadata.repositories.metric_index import MetricESRepo
from app.metadata.repositories.postgres import MetaPGRepo
from app.metadata.repositories.source_doris import SourceDorisRepo
from app.metadata.repositories.value_index import ValueESRepo
from app.metadata.services.index import MetaIndexService
from app.metadata.services.recall_trace import get_current_recall_trace
from app.metadata.services.search import SemanticCatalog, SemanticResourceRecallService
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager


# 【构建元数据索引服务】将 PG、Doris、ES 与向量客户端装配为离线元数据同步服务（meta_repo/source_repo/es_client/embedding_client -> MetaIndexService 实例）。
def build_meta_index_service(
    meta_repo: MetaPGRepo,
    source_repo: SourceDorisRepo,
    es_client: AsyncElasticsearch,
    embedding_client: EmbeddingClient,
) -> MetaIndexService:
    """创建元数据索引同步服务。"""
    # 被谁调：app/metadata/runtime.py 的 metadata_import_service（导入脚本的资源上下文）
    #         在建完 PG 会话、Doris 连接、ES、嵌入客户端后调一次；每次脚本运行一次
    # 参数：
    #   meta_repo: MetaPGRepo —— 元数据库读写仓储，来自 runtime 里 MetaPGRepo(session)，
    #               包着刚开好的 PG 会话
    #   source_repo: SourceDorisRepo —— 业务库（Doris）读取仓储，来自
    #               SourceDorisRepo(connection)，包着 Doris 连接
    #   es_client: AsyncElasticsearch —— ES 异步客户端，来自 runtime 的 AsyncExitStack
    #   embedding_client: EmbeddingClient —— 向量模型客户端，来自 cfg.embedding
    # 返回：MetaIndexService —— import_full / import_incremental_values 都靠它干活；
    #       本函数只做装配，不含导入逻辑
    # 怎么做：三个 ES 仓储各 new 一个、传同一个 es_client，其余依赖原样塞进服务
    # 例：一次装配 6 个依赖，其中 3 个仓储只差一个索引名（data-agent-column /
    #     data-agent-metric / data-agent-value），底下的连接池是同一个
    # 三个 ES 仓储共用一个客户端：它们只是索引名不同，连接池没必要复制三份
    return MetaIndexService(
        meta_repo=meta_repo,
        source_repo=source_repo,
        column_repo=ColumnESRepo(client=es_client),
        metric_repo=MetricESRepo(client=es_client),
        embedding_client=embedding_client,
        value_repo=ValueESRepo(client=es_client),
    )


_CATALOG_CACHE_TTL_SECONDS = 300.0
_CATALOG_CACHE_MAX_ENTRIES = 8
_catalog_cache: dict[int, tuple[float, SemanticCatalog]] = {}
_catalog_lock: asyncio.Lock | None = None


def clear_semantic_catalog_cache() -> None:
    """清空进程内元数据目录缓存（元数据更新后或测试清理时调用）。"""
    _catalog_cache.clear()


def _get_catalog_lock() -> asyncio.Lock:
    global _catalog_lock
    if _catalog_lock is None:
        _catalog_lock = asyncio.Lock()
    return _catalog_lock


# 【构建语义资源召回服务】通过进程内 TTL 缓存复用 PG 元数据目录，避免每次检索重复全量读库（postgres/es_client/embedding_client -> SemanticResourceRecallService 实例）。
async def build_semantic_resource_recall_service(
    postgres: PostgresClientManager,
    es_client: AsyncElasticsearch,
    embedding_client: EmbeddingClient,
    *,
    catalog_ttl_seconds: float = _CATALOG_CACHE_TTL_SECONDS,
) -> SemanticResourceRecallService:
    """读取（或复用 TTL 缓存的）完整目录并构建不依赖数据库事务的检索服务。"""
    start = time.perf_counter()
    cache_key = id(postgres)
    now = time.monotonic()
    cached = _catalog_cache.get(cache_key)
    if cached is not None and catalog_ttl_seconds > 0 and now < cached[0]:
        catalog = cached[1]
    else:
        async with _get_catalog_lock():
            now = time.monotonic()
            cached = _catalog_cache.get(cache_key)
            if cached is not None and catalog_ttl_seconds > 0 and now < cached[0]:
                catalog = cached[1]
            else:
                async with postgres.session() as session:
                    repo = MetaPGRepo(session)
                    tables = await repo.list_table_infos()
                    columns = await repo.list_column_infos()
                    metrics = await repo.list_metric_infos()
                catalog = SemanticCatalog(
                    tables={item.name: item for item in tables},
                    columns={(item.t_name, item.name): item for item in columns},
                    metrics={item.name: item for item in metrics},
                )
                if catalog_ttl_seconds > 0:
                    if len(_catalog_cache) >= _CATALOG_CACHE_MAX_ENTRIES:
                        _catalog_cache.clear()
                    _catalog_cache[cache_key] = (
                        time.monotonic() + catalog_ttl_seconds,
                        catalog,
                    )
    latency_ms = (time.perf_counter() - start) * 1000.0
    if (trace := get_current_recall_trace()) is not None:
        trace.record_catalog_load(
            latency_ms=latency_ms,
            tables=len(catalog.tables),
            columns=len(catalog.columns),
            metrics=len(catalog.metrics),
        )
    return SemanticResourceRecallService(
        embedding_client=embedding_client,
        column_repo=ColumnESRepo(es_client),
        metric_repo=MetricESRepo(es_client),
        value_repo=ValueESRepo(es_client),
        catalog=catalog,
    )