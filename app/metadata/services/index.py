# 文件：app/metadata/services/index.py
"""元数据全量导入、索引构建与字段取值增量同步。"""

import json
import unicodedata
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import yaml
from loguru import logger
from pydantic import ValidationError as PydanticValidationError
from yaml import YAMLError

from app.metadata import errors as meta_error
from app.metadata.config import MetaConfig
from app.metadata.models.catalog import (
    COLUMN_EXAMPLE_LIMIT,
    ColumnInfo,
    ColumnKey,
    MetricInfo,
    TableInfo,
    ValueInfo,
    column_key_reference,
    column_resource_key,
    serialize_column_examples,
)
from app.metadata.models.search import (
    SemanticIndexDocument,
    SemanticTextType,
    ValueIndexSyncMode,
)
from app.metadata.repositories.column_index import ColumnESRepo
from app.metadata.repositories.metric_index import MetricESRepo
from app.metadata.repositories.postgres import MetaPGRepo
from app.metadata.repositories.source_doris import SourceDorisRepo
from app.metadata.repositories.value_index import ValueESRepo
from app.shared.clients.embedding_client_manager import EmbeddingClient


# 【解析元数据 YAML】将 YAML 字节流解码并依次执行结构校验与跨条目关系校验，失败统一转为业务异常（YAML bytes -> 校验通过的 MetaConfig 对象）。
def parse_metadata_yaml(content: bytes) -> MetaConfig:
    """作用：把上传的 YAML 字节流转成校验通过的 MetaConfig，所有失败转成业务异常。"""
    # 实现步骤：
    # 1. 空内容直接抛 InvalidMetadataError，不给后续环节留坑
    # 2. content.decode("utf-8") 解码，yaml.safe_load 反序列化成 dict
    # 3. MetaConfig.model_validate 做结构校验，_validate_metadata_config 做跨条目校验
    # 4. UnicodeDecodeError / YAMLError / PydanticValidationError 分别转成
    #    InvalidMetadataError，异常链保留原始错误（from exc）
    if not content:
        raise meta_error.MetadataNotFoundError(detail="元数据 YAML 文件不能为空")

    try:
        # 字节流按 UTF-8 解码成字符串，再交给 yaml 反序列化成普通 dict/list
        raw_config = yaml.safe_load(content.decode("utf-8"))
        # pydantic 校验结构：字段类型、必填项、嵌套模型
        config = MetaConfig.model_validate(raw_config)
        # pydantic 管不到的跨条目关系（重名、引用）单独校验
        _validate_metadata_config(config)
        return config
    except UnicodeDecodeError as exc:
        raise meta_error.InvalidMetadataError(
            detail="元数据 YAML 文件必须使用 UTF-8 编码",
        ) from exc
        # YAML 语法错误：缩进、冒号等格式问题
    except YAMLError as exc:
        raise meta_error.InvalidMetadataError(
            detail=f"元数据 YAML 格式解析失败: {exc}",
        ) from exc
        # 结构不符合 MetaConfig 定义：压缩 pydantic 错误明细，带给调用方定位
    except PydanticValidationError as exc:
        errors = exc.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        )
        raise meta_error.InvalidMetadataError(
            detail="元数据 YAML 结构不符合规范要求",
            extensions={"errors": errors},
        ) from exc


# 【校验元数据跨条目规则】检查表名、指标名、表内列名重复以及字段外键和指标依赖字段的存在性（MetaConfig -> 校验通过返回 None，违规抛 InvalidMetadataError）。
def _validate_metadata_config(config: MetaConfig) -> None:
    """作用：校验 pydantic 管不到的跨条目关系：重名与引用存在性。"""
    # 实现步骤：
    # 1. 表名、指标名各自查重（set 去重后长度对比）
    # 2. 每张表内部字段名查重
    # 3. 收集全部 (表名, 字段名) 键集合作为存在性依据
    # 4. 字段 reference 引用、指标 relevant_columns 引用必须都落在键集合里
    table_names = [item.name for item in config.tables]
    metric_names = [item.name for item in config.metrics]

    # set去重后,如果比原有的长度变短,证明有重复的表名和指标名
    if len(set(table_names)) != len(table_names):
        raise meta_error.InvalidMetadataError(detail="元数据 YAML 文件中存在重复的表名")
    if len(set(metric_names)) != len(metric_names):
        raise meta_error.InvalidMetadataError(detail="元数据 YAML 文件中存在重复的指标名")

    #收集全部表名和字段名 , 作为后续引用存在性检查
    keys = {
        (table.name,column.name) for table in config.tables for column in table.columns
    }

    # 检查表信息 / 在检查列信息
    for table in config.tables:
        # 检查是否声明了 重复列
        if len({column.name for column in table.columns}) != len(table.columns):
            raise meta_error.InvalidMetadataError(
                detail=f"表 {table.name} 中存在重复的列名"
            )

        # 检查column中引用的其他表是否真实存在
        for column in table.columns:
            # 配了外键引用（reference）的字段：引用目标必须真实存在于键集合
            if column.reference_t_name is not None:
                reference = (column.reference_t_name, column.reference_c_name)
                if reference not in keys:
                    raise meta_error.InvalidMetadataError(
                        detail=f"字段引用无效: {table.name}.{column.name}"
                    )

    # 指标关联的每个字段引用同样必须是真实存在的字段
    for metric in config.metrics:
        if any((ref.t_name, ref.c_name) not in keys for ref in metric.relevant_columns):
            raise meta_error.InvalidMetadataError(
                detail=f"指标引用不存在的字段: {metric.name}"
            )



# 【元数据索引同步服务】负责全量导入元数据目录与三份 ES 索引，以及按水位增量同步字段枚举值（六大仓储与客户端 -> 元数据全量/增量导入能力）。
class MetaIndexService:
    """导入元数据并同步字段、字段值和指标检索索引。"""

    _embedding_batch_size = 64

    # 【初始化元数据索引服务】注入 PG、Doris、三份 ES 仓储与向量客户端，并初始化同批次上界缓存（六个依赖对象 -> MetaIndexService 实例）。
    def __init__(
        self,
        meta_repo: MetaPGRepo,
        source_repo: SourceDorisRepo,
        column_repo: ColumnESRepo,
        metric_repo: MetricESRepo,
        embedding_client: EmbeddingClient,
        value_repo: ValueESRepo,
    ) -> None:
        """作用：装配六个依赖，服务本身不建连接、不做 IO。"""
        # 实现步骤：
        # 1. 五个仓储/客户端逐个存入私有属性（meta_repo/source_repo/column_repo/
        #    metric_repo/embedding_client/value_repo）
        # 2. 备好同批次取值同步的水位上界缓存 dict
        self._meta_repo = meta_repo
        # 校验源表、读字段类型与样例、流式读取取值
        self._source_repo = source_repo
        # 写字段语义索引
        self._column_repo = column_repo
        # 写指标语义索引
        self._metric_repo = metric_repo
        # 文本转向量
        self._embedding_client = embedding_client
        # 写取值索引
        self._value_repo = value_repo
        # 同一次批量同步里缓存每个 (表, 游标列) 的上界，同表多字段不重复查 max
        self._value_upper_bounds: dict[tuple[str, str], Any] = {}

    # 【全量导入元数据】校验 Doris 源表后重建三份 ES 索引、单事务替换 PG 目录并构建字段/指标/取值全部索引（MetaConfig -> 全量更新 PG 与 ES）。
    async def import_full(self, meta_config: MetaConfig) -> None:
        """作用：全量导入入口——校验源表后替换 PG 目录，重建三份索引。"""
        # 实现步骤：
        # 1. _build_metadata：逐表校验源表存在/游标列存在/字段存在，构造三类实体
        # 2. 三个索引依次 reset_index（先清索引）
        # 3. 一个事务里 replace_catalog 整体替换 PG 目录（后写库）
        # 4. _build_column_indexes 建字段语义索引
        # 5. _build_metric_indexes 建指标语义索引
        # 6. _sync_column_values(mode="full") 建取值索引
        table_infos, column_infos, metric_infos = await self._build_metadata(
            meta_config
        )
        logger.info("元数据配置和源表校验通过")
        # 第 2 步：三份索引删掉重建，丢弃全部旧文档 (es 三个索引)
        for repo in (self._column_repo, self._metric_repo, self._value_repo):
            await repo.reset_index()
        # 第 3 步: 一个事务整体替换PG目录,要么全新要么保持旧目录
        async with self._meta_repo.session.begin():
            await self._meta_repo.replace_catalog(
                table_infos, column_infos, metric_infos
            )
        logger.info(
            "元数据目录写入完成 tables={} columns={} metrics={}",
            len(table_infos),
            len(column_infos),
            len(metric_infos),
        )
        # 第 4 步：字段语义索引（名称/描述/别名 → 向量文档）
        await self._build_column_indexes(column_infos)
        logger.info("字段语义索引构建完成")
        # 第 5 步: 指标语义索引
        await self._build_metric_indexes(metric_infos)
        logger.info("指标语义索引构建完成")
        # 第 6 步: 取值索引, 只处理开了 index_values 的字段,全量模式扫描全表
        await self._sync_column_values(
            [(item.t_name, item.name) for item in column_infos if item.index_values],
            mode="full",
        )
        logger.info("字段取值索引构建完成")
        logger.info("元数据全量导入完成")

    # 【增量同步字段取值】筛选出配置了游标列且开启取值索引的字段，按水位窗口增量同步到 ES 并推进水位（无入参 -> 增量刷新取值索引与 PG 水位）。
    async def import_incremental_values(self) -> None:
        """作用：增量同步入口——只刷新配了游标列且开启 index_values 的字段取值。"""
        # 实现步骤：
        # 1. 一个事务里读出全部表与字段目录（快照）
        # 2. 目录为空直接报错，增量依赖全量导入打底
        # 3. 筛出配了 value_index_cursor_column 的表名集合
        # 4. index_values=True 且表在集合里的字段，以 mode="incremental" 同步
        ...
        async with self._meta_repo.session.begin():
            tables = await self._meta_repo.list_table_infos()
            columns = await self._meta_repo.list_column_infos()

        # 目录为空,说明还没有全量导入过, 根本没法进行增量更新
        if not tables:
            raise RuntimeError(
                "元数据目录为空，无法进行增量更新"
            )
        # 检查表是否配字 value_index_cursor_column 才有水位可以推进
        eligible = {
            table.name
            for table in tables
            if table.value_index_cursor_column is not None
        }

        # 两个条件取交集：字段开了 index_values，且其所在表配了游标列
        await self._sync_column_values(
            [
                (item.t_name, item.name)
                for item in columns
                if item.index_values and item.t_name in eligible
            ],
            mode="incremental",
        )
        logger.info("字段取值增量导入完成")


    # 【构建并校验元数据实体】逐表校验 Doris 源表、游标列与字段存在性，结合真实主键/类型/样例构造三类实体（MetaConfig -> (tables, columns, metrics) 元组）。
    async def _build_metadata(
        self,
        meta_config: MetaConfig,
    ) -> tuple[list[TableInfo], list[ColumnInfo], list[MetricInfo]]:
        """作用：逐表校验源表并构造 TableInfo / ColumnInfo / MetricInfo 三类实体。"""
        # 实现步骤：每表查存在性 → 反查主键造 TableInfo → 查类型校验游标列与字段 → 取样例造 ColumnInfo → 造 MetricInfo
        # 校验三件事：源表存在、游标列存在、配置里的字段在源表里都有
        # 任何一条不满足就整体失败，不写半份目录
        table_infos: list[TableInfo] = []
        column_infos: list[ColumnInfo] = []

        # 逐张表处理：先校验，再取真实信息，最后造实体
        for table_config in meta_config.tables:
            # 源表必须在 Doris 里真实存在，配置写错表名直接整体失败
            if not await self._source_repo.table_exists(table_config.name):
                raise meta_error.InvalidMetadataError(
                    detail=f"数仓源表不存在: {table_config.name}"
                )

            # 主键不来自配置，从源表反查真实主键（后面权限与行级过滤要用）
            primary_key_columns = await self._source_repo.get_primary_key_columns(
                table_config.name
            )
            # 表实体：名称/角色/描述来自配置，主键来自源表
            table_infos.append(
                TableInfo(
                    name=table_config.name,
                    role=table_config.role,
                    primary_key_columns=primary_key_columns,
                    description=table_config.description,
                    value_index_cursor_column=table_config.value_index_cursor_column,
                )
            )

            # 从源表读全部字段的真实类型：字段存在性与类型都以源表为准
            column_types = await self._source_repo.get_column_types(table_config.name)
            # 取值索引增量同步的游标列（比如更新时间）
            cursor_column = table_config.value_index_cursor_column
            # 配了游标列但源表里没有：增量同步会跑挂，提前拦下
            if cursor_column is not None and cursor_column not in column_types:
                raise meta_error.InvalidMetadataError(
                    detail=(
                        "源表中未找到取值索引增量游标字段: "
                        f"{table_config.name}.{cursor_column}"
                    )
                )
            # 配置里声明的每个字段都必须在源表里存在
            for column_config in table_config.columns:
                if column_config.name not in column_types:
                    raise meta_error.InvalidMetadataError(
                        detail=(
                            "源表中未找到指定字段: "
                            f"{table_config.name}.{column_config.name}"
                        )
                    )

            # 本表要取样的字段名单
            target_column_names = [col.name for col in table_config.columns]
            # 一次查回所有目标字段的样例值（避免逐字段扫表）
            table_column_samples:dict[str,list[str]] = (
                await self._source_repo.get_table_columns_sample_values(
                    table_config.name,
                    target_column_names,
                    COLUMN_EXAMPLE_LIMIT,  # 每个字段最多取多少条样例
                )
            )

            # 逐字段造 ColumnInfo：类型来自源表，样例来自 Doris，其余来自配置
            for column_config in table_config.columns:
                # 该字段没取到样例就给空列表，不中断
                column_values = table_column_samples.get(column_config.name, [])
                column_infos.append(
                    ColumnInfo(
                        t_name=table_config.name,
                        name=column_config.name,
                        type=column_types[column_config.name],  # 类型以源表为准
                        examples=serialize_column_examples(column_values),
                        description=column_config.description,
                        alias=sorted(set(column_config.alias)),  # 别名去重排序
                        index_values=column_config.index_values,
                        reference_t_name=column_config.reference_t_name,
                        reference_c_name=column_config.reference_c_name,
                    )
                )

        # 指标没有源表可校验，直接从配置造实体
        metric_infos = [
            MetricInfo(
                name=metric_config.name,
                description=metric_config.description,
                # 关联字段先去重（dict.fromkeys 保序）再排序，最后转成字段引用
                relevant_columns=[
                    column_key_reference(key)
                    #  sorted 确保顺序一致! 因为后续uuid5顺序也影响值
                    for key in sorted(
                        # dict.fromkeys：利用字典key唯一特性，对(表名,字段名)元组去重；遍历字典取出的依旧是元组
                        dict.fromkeys(
                            (reference.t_name, reference.c_name)
                            for reference in metric_config.relevant_columns
                        )
                    )
                ],
                alias=sorted(set(metric_config.alias)),
            )
            for metric_config in meta_config.metrics
        ]
        return table_infos, column_infos, metric_infos

    # 【构建字段语义索引】将全部字段实体拆分为带向量的语义文档并批量写入字段 ES 索引（ColumnInfo 列表 -> 写入 data-agent-column 索引）。
    async def _build_column_indexes(self, columns: list[ColumnInfo]) -> None:
        """作用：把字段实体转成语义文档并写入字段索引。"""
        # 实现步骤：拍平成 (resource_key, payload) → 生成向量文档 → 批量写入
        # 每个字段转成一个 (resource_key, payload) 对，交给通用文档构造器
        documents = await self._build_semantic_documents(
            "column",  # 资源类型进 uuid5，是文档身份的一部分
            [
                (
                    # resource_key："表.字段"，检索白名单按它过滤
                    column_resource_key(column.t_name, column.name),
                    {
                        # payload 原样存入文档（enabled=False 只存不索引），命中后整体还原
                        "t_name": column.t_name,
                        "name": column.name,
                        "type": column.type,
                        "examples": column.examples,
                        "description": column.description,
                        "alias": column.alias,
                        "index_values": column.index_values,
                        "reference_t_name": column.reference_t_name,
                        "reference_c_name": column.reference_c_name,
                    },
                )
                for column in columns
            ],
        )
        # 批量写入字段索引（内部含向量、uuid5 文档 id 与统一 refresh）
        await self._column_repo.write_documents(documents)

    # 【构建指标语义索引】将全部指标实体拆分为带向量的语义文档并批量写入指标 ES 索引（MetricInfo 列表 -> 写入 data-agent-metric 索引）。
    async def _build_metric_indexes(self, metrics: list[MetricInfo]) -> None:
        """作用：把指标实体转成语义文档并写入指标索引。"""
        # 实现步骤：拍平成 (resource_key, payload) → 生成向量文档 → 批量写入
        documents = await self._build_semantic_documents(
            "metric",  # 资源类型进 uuid5，是文档身份的一部分
            [
                (
                    # 指标的 resource_key 就是指标名本身，无坐标转换
                    metric.name,
                    {
                        # payload 存指标的业务字段，命中后还原成 MetricInfo
                        "name": metric.name,
                        "description": metric.description,
                        "relevant_columns": metric.relevant_columns,
                        "alias": metric.alias,
                    },
                )
                for metric in metrics
            ],
        )
        # 批量写入指标索引
        await self._metric_repo.write_documents(documents)

    # 【构建语义索引文档】按名称/描述/别名拆分资源文本并做 NFC 去重，分批向量化后组装确定性 UUID5 文档（resource_type 与资源列表 -> SemanticIndexDocument 列表）。
    async def _build_semantic_documents(
            self,
            resource_type: str,
            resources: list[tuple[str, dict[str, Any]]],
    ) -> list[SemanticIndexDocument]:
        """作用：把资源拆成"一段文本一条文档"，批量转向量后组装语义文档。"""
        # 实现步骤：收集文本 → NFC 规范化去重 → 分批转向量 → zip 配对组装文档
        # NFC 规范化：同一个汉字的不同 Unicode 写法要合并成一个
        # entries.setdefault：文本重复时保留第一次出现的类型（名称优先于别名）
        # sorted(entries)：输出顺序稳定，便于比对与复现
        # 收集所有待向量化文本：(resource_key, 文本, 文本类型, payload)
        texts: list[tuple[str, str, SemanticTextType, dict[str, Any]]] = []
        # 进来的一条资源长这样（dim_date.date_key）：
        #   resource_key = '["dim_date","date_key"]'
        #   payload      = {"name": "date_key", "description": "日期键，格式为 YYYYMMDD。",
        #                   "alias": ["日期键"], "t_name": "dim_date", "type": "int(11)", ...}
        # 逐资源处理
        for resource_key, payload in resources:
            # 资源内文本去重表：规范化文本 → 文本类型
            entries: dict[str, SemanticTextType] = {}
            # 名称和描述各一条，排在前面（重复时类型优先级更高）
            source_texts: list[tuple[str, SemanticTextType]] = [
                (payload["name"], "name"),
                (payload["description"], "description"),
            ]
            # 别名追加在名称/描述之后：setdefault 保留先出现的类型
            source_texts.extend((alias, "alias") for alias in payload["alias"])
            for text_value, text_type in source_texts:
                # NFC 规范化 + 去首尾空白，消除同一文本的不同写法
                # normalize("NFC")：统一合并成单个标准编码；再strip()去掉前后多余空格、不可见空白
                canonical = unicodedata.normalize("NFC", text_value).strip()
                # 空文本（比如没写描述）直接跳过
                if canonical:
                    # setdefault：第一次出现的类型生效，重复文本不再覆盖
                    entries.setdefault(canonical, text_type)
            # 该资源的每段唯一文本进总表；sorted 保证顺序稳定
            # date_key 这三段去重后是 3 条（名称、别名、描述各不同，没有撞车）：
            #   {"date_key": "name", "日期键": "alias", "日期键，格式为 YYYYMMDD。": "description"}
            texts.extend(
                (resource_key, text_value, entries[text_value], payload)
                for text_value in sorted(entries)
            )
        # 走完所有资源后，texts 里是扁平的"文本清单"，每条形如：
        #   ('["dim_date","date_key"]', "date_key", "name", {...})
        #   ('["dim_date","date_key"]', "日期键", "alias", {...})
        #   ('["dim_date","date_key"]', "日期键，格式为 YYYYMMDD。", "description", {...})
        # 全量导入时这个清单有 2163 条（958 个字段的 name + description + alias 摊平去重后的总数）
        documents: list[SemanticIndexDocument] = []
        # 每 64 条一批调 embedding：一次太大超时、太小请求数多
        # 2163 条文本 → 34 批（前 33 批各 64 条，最后一批 51 条）
        for index in range(0, len(texts), self._embedding_batch_size):
            # 第一批 batch 就是上面那 3 条 + 后面 61 条别的字段的文本
            batch = texts[index: index + self._embedding_batch_size]
            # 一批文本一次性转向量
            embeddings = await self._embedding_client.aembed_documents(
                [text_value for _, text_value, _, _ in batch]
            )
            # 返回等长的向量列表：64 条文本 → 64 个 1024 维的 float 列表
            #   [[0.0137, -0.0241, ...1024 个...], [...], ...]
            # strict=True：文本数和向量数必须一一对应，错位直接报错
            for (resource_key, text_value, text_type, payload), embedding in zip(
                    batch, embeddings, strict=True
            ):
                documents.append(
                    SemanticIndexDocument(
                        # uuid5：由 (资源类型, 资源键, 文本) 派生稳定 id，重复导入落到同一文档
                        id=str(
                            uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                json.dumps(
                                    [resource_type, resource_key, text_value],
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            )
                        ),
                        # 文档五个业务字段：资源键 / 文本 / 类型 / 向量 / 快照
                        resource_key=resource_key,
                        text=text_value,
                        text_type=text_type,
                        embedding=embedding,
                        payload=payload,
                        # 以 date_key 的 name 那条为例，组装出来是：
                        #   id         = "eaafb075-cc79-5701-aaca-3289f2b3040c"
                        #   resource_key = '["dim_date","date_key"]'
                        #   text       = "date_key"
                        #   text_type  = "name"
                        #   embedding  = 1024 维向量
                        #   payload    = {"name": "date_key", "description": "日期键，格式为 YYYYMMDD。", ...}
                    )
                )
        # 958 个字段走完，返回 2163 条文档，交给 write_documents 批量写进 data-agent-column
        return documents

    # 【批量同步字段取值】清空本轮上界缓存并对字段键保序去重后，逐个同步取值索引并独立推进水位（column_keys 与 sync mode -> 逐列完成取值同步）。
    async def _sync_column_values(
        self,
        column_keys: list[ColumnKey],    # [(表名,列名),(表名,列名),...]
        *,
        mode: ValueIndexSyncMode,
    ) -> None:
        """作用：按顺序同步一批字段的取值索引，每个字段独立推进自己的水位。"""
        # 实现步骤：清上界缓存 → 去重 → 逐字段调单字段同步
        # 上一批同步留下的上界缓存作废（源表数据可能已变）
        self._value_upper_bounds.clear()
        # dict.fromkeys 去重且保序：同一字段不会同步两次
        for column_key in dict.fromkeys(column_keys):
            # 每个字段独立读水位、独立写 ES、独立提交水位，互不影响
            await self._sync_column_value_index(
                *column_key,
                requested_mode=mode,
            )


    # 【同步单列取值索引】读取字段游标配置与旧水位，写入 ES 取值并在成功后提交新水位到 PG（t_name/c_name/requested_mode -> 更新 ES 取值与 PG 水位）。
    async def _sync_column_value_index(
            self,
            t_name: str,
            c_name: str,
            *,
            requested_mode: ValueIndexSyncMode,
    ) -> None:
        """作用：同步单个字段：读水位 → 写 ES → 成功后才提交新水位。"""
        # 实现步骤：事务读配置与水位 → ensure_index → 执行同步 → 水位推进则提交
        # 水位只在 ES 写成功之后前移；写失败就停在旧水位，下轮重试同一段数据
        # 事务一：读字段与表的目录信息（游标列、上次水位）
        async with self._meta_repo.session.begin():
            column_info = await self._meta_repo.get_column_info(t_name, c_name)
            table_info = await self._meta_repo.get_table_info(t_name)
            # 游标列配置在表上，例："dw_update_time"；没配就是 None
            cursor_column = table_info.value_index_cursor_column
            # 上次水位值存在字段上，例：{"type": "datetime", "value": "2026-10-01T00:00:00"}；首跑为 None
            cursor_value = column_info.value_index_cursor_value
        # 首次同步时索引可能还没建，兜底确保存在
        await self._value_repo.ensure_index()
        # 执行真正的扫描与写入，返回写入条数和新水位
        upserted_count, new_cursor = await self._run_value_sync(
            t_name, c_name, cursor_column, cursor_value, mode=requested_mode
        )
        # 水位确实推进了才写回：新值为 None（没游标）或没变化都跳过
        if new_cursor is not None and new_cursor != cursor_value:
            # 事务二：把新水位持久化到 PG
            async with self._meta_repo.session.begin():
                await self._meta_repo.update_value_index_cursor(
                    t_name, c_name, new_cursor
                )
        logger.info(
            "字段取值导入完成 table={} column={} values={} watermark={}",
            t_name,
            c_name,
            upserted_count,
            new_cursor,
        )


    # 【执行取值扫描与写入】按全量或增量模式从 Doris 流式拉取值并写入 ES，刷新后返回写入条数与新水位（表/列/游标配置/旧水位/mode -> (写入数, 新水位)）。
    async def _run_value_sync(
            self,
            t_name: str,  # 本次要读取和同步的表名
            c_name: str,  # 本次要读取和同步的列名
            cursor_column: str | None,  # 当前表作为游标的列名(水位列)
            cursor_value: dict[str, Any] | None, # 当前列 更新的水位值!
            *,
            mode: ValueIndexSyncMode,
    ) -> tuple[int, dict[str, Any] | None]:
        """作用：按模式确定扫描范围，写完取值后返回条数与新水位。"""
        # 实现步骤：取上界 → 按模式选批次来源 → 分批写入 → 有写入才 refresh → 算新水位
        # full：扫全表；incremental：只扫 (上次水位, 本次上界]；上界没推进就跳过
        # 本次同步的上界：max(游标列) 当前值；没配游标列就是 None
        # 例：SELECT max(dw_update_time) FROM dim_channel_info → datetime(2026, 10, 2, 9, 0)
        upper_bound = (
            # 查询当前表 , 水位列的最大值!  然后和自己记录的值对比!
            await self._value_upper_bound(t_name, cursor_column)
            if cursor_column is not None
            else None
        )
        if mode == "full":
            # 全量：流式扫全表全部值
            batches = self._source_repo.iter_column_value_batches(t_name, c_name)
        else:
            # 增量必须有游标列，配置缺失直接报错
            if cursor_column is None:
                raise RuntimeError("字段取值增量同步缺少游标配置")
            # 上次水位反序列化恢复原类型（datetime/Decimal 等）；首跑为 None
            previous_cursor = (
                self._deserialize_cursor(cursor_value)
                if cursor_value is not None
                else None
            )
            # 上界不存在，或没比上次水位大：源表数据没变化，直接跳过
            if upper_bound is None or (
                    previous_cursor is not None and upper_bound <= previous_cursor
            ):
                logger.info("水位未推进，跳过 table={} column={}", t_name, c_name)
                return 0, cursor_value
            # 增量：只扫 (上次水位, 本次上界] 之间的行
            # 例：previous_cursor = datetime(2026, 10, 1)，upper_bound = datetime(2026, 10, 2)
            #     扫 dw_update_time > '2026-10-01' AND <= '2026-10-02' 的行
            batches = self._source_repo.iter_changed_column_value_batches(
                t_name, c_name, cursor_column, previous_cursor, upper_bound
            )
        # 消费批次流，分批写入取值索引，返回写入条数
        read_count = await self._upsert_value_batches(batches, t_name, c_name)
        # 有写入才 refresh：没写入时刷新是纯浪费
        if read_count:
            await self._value_repo.refresh()
        # 新水位：有上界就记本次上界（下次从它继续）；没游标列维持原水位
        new_cursor = (
            self._serialize_cursor(upper_bound)
            if upper_bound is not None
            else cursor_value
        )
        return read_count, new_cursor


    # 【获取并缓存同步上界】查询表游标列当前最大值并在同批次内缓存，避免同表多列重复查库（table 与 cursor 列名 -> 当前最大水位值）。
    async def _value_upper_bound(self, table: str, cursor: str) -> Any:
        """作用：读某表某游标列的当前最大值，同一批次内只查一次。"""
        # 实现步骤：查缓存 → 未命中才查 Doris 并写缓存 → 返回
        # 同一张表有多个取值字段时，max(游标) 只查一次，避免重复扫表
        # 缓存键：(表名, 游标列名)
        key = (table, cursor)
        # 缓存未命中才真正查源表
        if key not in self._value_upper_bounds:
            self._value_upper_bounds[
                key
            ] = await self._source_repo.get_value_sync_upper_bound(table, cursor)
        return self._value_upper_bounds[key]


    # 【消费并写入取值批次】遍历 Doris 异步取值流，过滤空值、转成 ValueInfo 并分批 upsert 到 ES（异步批次流/t_name/c_name -> 累计写入条数）。
    async def _upsert_value_batches(
            self,
            batches: AsyncIterator[list[Any]],
            t_name: str,
            c_name: str,
    ) -> int:
        """作用：消费批次流，过滤空值后分批写入取值索引，返回写入条数。"""
        # 实现步骤：逐批接收 → 过滤 None → 转 ValueInfo → upsert → 累加计数
        count = 0
        # 异步迭代 Doris 批次流，每批是该字段的一组原始值
        # 例：channel_name 这一批读到 ["微信小程序", "APP", None, "H5"]
        async for values in batches:
            # None（SQL NULL）不进索引；值序列化成文本后造 ValueInfo
            value_infos = [
                ValueInfo(
                    value=self._serialize_value(value),
                    t_name=t_name,
                    c_name=c_name,
                )
                for value in values
                if value is not None
            ]
            # 上面那批造出 3 条（None 被丢掉）：
            #   ValueInfo(value="微信小程序", t_name="dim_channel_info", c_name="channel_name")
            #   ValueInfo(value="APP",       t_name="dim_channel_info", c_name="channel_name")
            #   ValueInfo(value="H5",        t_name="dim_channel_info", c_name="channel_name")
            # 整批都是 NULL 就跳过，不发空请求
            if value_infos:
                await self._value_repo.upsert(value_infos)
                count += len(value_infos)
        return count


    # 【序列化游标水位】将水位值连同类型标签编码为可存入 PG JSONB 的字典，保留日期与小数精度（原生水位值 -> {"type": ..., "value": ...} 字典）。
    @staticmethod
    def _serialize_cursor(value: Any) -> dict[str, object]:
        """作用：把水位值编码成可持久化的 JSON，连类型名一起存。"""
        # 实现步骤：按类型分派——datetime/date/Decimal 转字符串，基础类型原样，不认识就抛错
        # JSON 存不下 datetime/Decimal 的原类型，所以连类型名一起存，反序列化时还原
        # 四个分支各自的结果：
        #   datetime(2026, 10, 1)  → {"type": "datetime", "value": "2026-10-01T00:00:00"}
        #   date(2026, 10, 1)      → {"type": "date",     "value": "2026-10-01"}
        #   Decimal("1234.56")     → {"type": "decimal",  "value": "1234.56"}
        #   20261001               → {"type": "int",      "value": 20261001}
        # datetime：必须先于 date 判断（datetime 是 date 的子类，顺序反了会误判）
        if isinstance(value, datetime):
            return {"type": "datetime", "value": value.isoformat()}
        # date：ISO 字符串
        if isinstance(value, date):
            return {"type": "date", "value": value.isoformat()}
        # Decimal：转字符串保精度
        if isinstance(value, Decimal):
            return {"type": "decimal", "value": str(value)}
        # bool/int/float/str JSON 原生支持；用 type 而非 isinstance，防 bool 冒充 int
        if type(value) in (bool, int, float, str):
            return {"type": type(value).__name__, "value": value}
        # 其余类型（bytes、dict 等）不支持作为水位
        raise TypeError(f"不支持的取值索引游标类型: {type(value).__name__}")


    # 【反序列化游标水位】根据类型标签将 PG JSONB 中持久化的水位还原为 Doris 原始 Python 类型（水位字典 -> 原生 Python 水位值）。
    @staticmethod
    def _deserialize_cursor(payload: dict[str, Any]) -> Any:
        """作用：把持久化的 JSON 水位还原成 Doris 里的原类型。"""
        # 实现步骤：按 type 字段分派还原；对不上任何分支就报格式无效
        # 反向还原，和上面四个示例一一对应：
        #   {"type": "datetime", "value": "2026-10-01T00:00:00"} → datetime(2026, 10, 1)
        #   {"type": "decimal",  "value": "1234.56"}             → Decimal("1234.56")
        # 取出类型名和值
        cursor_type = payload.get("type")
        value = payload.get("value")
        # datetime：从 ISO 字符串还原
        if cursor_type == "datetime" and isinstance(value, str):
            return datetime.fromisoformat(value)
        # date：从 ISO 字符串还原
        if cursor_type == "date" and isinstance(value, str):
            return date.fromisoformat(value)
        # Decimal：字符串还原保精度
        if cursor_type == "decimal" and isinstance(value, str):
            return Decimal(value)
        # float：JSON 里可能读回 int，统一转 float
        if cursor_type == "float" and (type(value) is int or type(value) is float):
            return float(value)
        # bool/int/str：类型名对上且值类型精确匹配（type is，防 bool 冒充 int）才返回
        if isinstance(cursor_type, str) and type(value) is {
            "bool": bool,
            "int": int,
            "str": str,
        }.get(cursor_type):
            return value
        # 类型名不认识或值类型不符：水位数据被篡改或损坏
        raise ValueError("取值索引游标状态格式无效")


    # 【序列化字段枚举值】将字段非空原始值转为可写入 ES 的检索文本，日期类转为 ISO 字符串（原始值 -> 索引文本字符串）。
    @staticmethod
    def _serialize_value(value: Any) -> str:
        """作用：把字段原始值转成可检索的索引文本。"""
        # 实现步骤：datetime/date 转 ISO 字符串，其余 str()；None 已在上游过滤
        # 日期转 ISO 字符串，其余直接 str：ES 里只存可检索的文本
        # 例：date(2026, 11, 5) → "2026-11-05"；Decimal("19.99") → "19.99"；123 → "123"
        # datetime 是 date 的子类，放前面才能命中
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        return str(value)