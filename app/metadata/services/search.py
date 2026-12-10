# 文件：app/metadata/services/search.py
"""确定性的元数据语义资源召回服务。"""

# =====================================================================
# 课堂骨架。配套完整实现：../app_metadata/services/search.py（814 行，
# 每个方法都有步骤注释和数据示例，课前预习、课后 diff 都看它）。
#
# 用法：
#   【主动实现】的方法：课上跟着步骤提示补实现，写完和完整实现对照。
#   【直接解读】的方法：代码就在下面，带步骤注释，读懂即可，不用写。
#
# 为什么有的写、有的不写：
#   要写的 = 藏着设计决策的方法——名额给谁占、失败要不要吞、并发怎么限、
#            分数怎么去重累加。这些决策写错，整个模块的行为就错。
#   给全的 = 纯搬运——逐字段拷贝、参数转发、一行推导式，现场写没有
#            教学价值，读懂注释就够了。
# =====================================================================


import asyncio
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeVar

from loguru import logger

from app.metadata.models.catalog import (
    ColumnInfo,
    ColumnKey,
    MetricInfo,
    TableInfo,
    column_reference_key,
)
from app.metadata.models.search import (
    InclusionReason,
    SearchHit,
    SemanticColumnRecallResult,
    SemanticMetricRecallResult,
    SemanticRecallFailure,
    SemanticResourceRecallRequest,
    SemanticResourceRecallResponse,
    SemanticResourceType,
    SemanticTableContext,
    SemanticValueRecallResult,
)
from app.metadata.repositories.column_index import ColumnESRepo
from app.metadata.repositories.metric_index import MetricESRepo
from app.metadata.repositories.semantic_index import SemanticIndexRepo
from app.metadata.repositories.value_index import ValueESRepo
from app.metadata.services.recall_trace import (
    RecallTraceCollector,
    format_recall_key,
    get_current_recall_trace,
)
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.database.base import MetaBase

# RRF 的平滑常数，取 60 是论文经验值：分数 = 1/(60+排名)
# 1 名 0.0164、2 名 0.0161，差距很小，避免单个通道的排名主宰最终结果
_RRF_K = 60
# 索引层多召回几倍候选：融合要去重、要按目录过滤，得留出损失空间
_INDEX_SEARCH_LIMIT_MULTIPLIER = 3
# 直接命中 + 指标依赖的字段上限；主键、外键、引用目标不占名额
_MAX_RANKED_CONTEXT_COLUMNS = 30
# 每个字段带 3 个样例值，够模型认字面样子，再多就是浪费提示词
_COLUMN_EXAMPLE_LIMIT = 3
# 同时在途的 ES 查询数：检索词 × 通道 × 资源类型，过大会挤爆 SSH 隧道或连接池导致超时
_DEFAULT_INDEX_QUERY_CONCURRENCY = 3

# 字段/指标两路共用 _collect_semantic_matches：条目类型=ES 命中的元数据 ORM 实体
CandidateItemT = TypeVar("CandidateItemT", bound=MetaBase)
# 候选的去重键类型：字段路是 ("表","列") 元组，指标路是指标名字符串
CandidateKeyT = TypeVar("CandidateKeyT")
# _run_index_query 限流包装器的协程返回类型（如 list[SearchHit[...]]）
IndexResultT = TypeVar("IndexResultT")
# 取值候选的键 (表名, 列名, 值)：取值没有 ORM 实体，三元组直接当分数字典的键
ValueKey = tuple[str, str, str]


# 【语义元数据内存目录】缓存完整 PG 表、字段、指标查找表，作为召回阶段的白名单与主外键补全数据源（tables/columns/metrics 字典 -> 只读内存目录）。
@dataclass(frozen=True, slots=True)
class SemanticCatalog:
    """语义召回使用的完整元数据目录。"""

    # 三个字典就是三张查找表，检索过程中不再回库
    # 例：columns 958 个，key 是 ("dim_category_info_zip","category_name") 这种二元组
    #     metrics 114 个，key 就是 "下单GMV" 这样的指标名
    #     tables 45 个，key 是表名
    tables: dict[str, TableInfo]
    columns: dict[ColumnKey, ColumnInfo]
    metrics: dict[str, MetricInfo]


# 【单次召回上下文】保存本次检索的请求、内存目录、三类 RRF 累计分数字典以及失败和告警清单（request/catalog -> 单次召回状态载体）。
@dataclass(slots=True)
class RecallContext:
    """单次语义召回的输入、目录和可变状态。"""

    # 检索入参（terms/resource_types/limit_per_type），整次召回只读不改
    request: SemanticResourceRecallRequest
    # 内存目录：ES 命中先过它这道白名单，补全的主键外键也从它查
    catalog: SemanticCatalog
    # 三类分数 dict 是融合的核心账本：一个候选被多个词/通道命中就累加 RRF 分。
    # 例：("dim_category_info_zip","category_name") 在"商品类目"下全文+向量各第 1 名
    #     → 0.0164 + 0.0164 = 0.0328；检索阶段只写分，装配阶段只读分
    column_scores: dict[ColumnKey, float] = field(default_factory=dict)
    # 指标分数同上，key 是指标名（如 "下单GMV"）
    metric_scores: dict[str, float] = field(default_factory=dict)
    # 取值分数同上，key 是 (表,列,值) 三元组
    value_scores: dict[ValueKey, float] = field(default_factory=dict)
    # 检索失败清单：非空 → 响应 status="partial"，清单原样返回给调用方
    failures: list[SemanticRecallFailure] = field(default_factory=list)
    # 运行提示（截断等）：装配和 _build_response 都往里写，直达响应 warnings 字段
    warnings: list[str] = field(default_factory=list)
    # 可选 6 步召回明细追踪器（由外部上下文注入，绝不改变返回给 LLM 的响应）
    trace: RecallTraceCollector | None = None

    # 【计算索引扩召上限】按 limit_per_type 的 3 倍计算单通道向 ES 请求的候选数，为去重与过滤预留损耗（request.limit_per_type -> 索引层查询条数上限）。
    @property
    def search_limit(self) -> int:
        """【主动实现】计算索引层候选扩召数量。"""
        # 业务场景：每个检索词、每个通道向 ES 要多少条。宽进窄出——
        # 入口按 limit_per_type 的 3 倍放（给去重和目录过滤留损耗），出口只留 limit_per_type 条。
        # 实现步骤：返回 limit_per_type * _INDEX_SEARCH_LIMIT_MULTIPLIER
        # 例：limit_per_type=5 → 15（每个词每个通道向 ES 要 15 条）
        return self.request.limit_per_type * _INDEX_SEARCH_LIMIT_MULTIPLIER

    # 【记录后端检索失败】保留非 Exception 取消语义并去重记录单通道失败信息，使响应优雅降级为 partial（backend_name/error/resource_type/channel/term -> 记日志并写入 failures）。
    def record_backend_failure(
        self,
        backend_name: str,
        error: BaseException,
        *,
        resource_type: SemanticResourceType,
        channel: Literal["fulltext", "vector"],
        term: str | None = None,
    ) -> None:
        """【主动实现】记录检索失败范围并保留任务取消语义。"""
        # 业务场景：单条 ES 查询超时/连接失败时，把失败记下来让整体降级为 partial，
        # 而不是让整个请求报 500。
        # 实现步骤：
        # 1. 不是 Exception 就直接 raise（CancelledError、KeyboardInterrupt 必须往上抛，
        #    否则进程被取消时会被当成"检索失败"，继续跑完剩下的查询）
        # 2. 拼失败范围字符串：资源/通道/后端 [+ term]
        # 3. logger.opt(exception=...) 打一条带堆栈的 warning
        # 4. 造 SemanticRecallFailure，按 (资源, 通道, 检索词) 去重后追加
        # 例：backend_name="字段向量", resource_type="column", channel="vector", term="商品类目"
        #     → failure_scope = "column/vector/字段向量, term=商品类目"
        if not isinstance(error,Exception):
            raise error
        # 拼接错误日志信息
        failure_score = (
            f"{resource_type}/{channel}/{backend_name}, term={term}"
            if term is not None
            else f"{resource_type}/{channel}/{backend_name}"
        )

        logger.opt(exception=error).warning(f"检索失败：{failure_score}")

        # 创建错误信息对象
        failure = SemanticRecallFailure(
            resource_type=resource_type,
            channel=channel,
            term=term
        )
        # 记录错误信息
        if failure not in  self.failures:
            self.failures.append(failure)

# 【融合排名候选集合】封装字段、指标、取值三类经 RRF 排序、截断与归一化后的候选及截断标记（三类候选列表与 truncated -> 不可变排名结果）。
@dataclass(frozen=True, slots=True)
class RankedCandidates:
    """三类资源的融合排名结果：已排序、已截断、已归一化。"""

    # 每类是 (键, rank_score) 列表，键类型就是 RecallContext 三个分数 dict 的 key。
    # rank_score 不是权重，是归一化相关性分：原始 RRF 累加分 / 本类最高分，榜首恒为 1.0
    # 例：columns=[(("dwd_trade_order_detail_di","receivable_amount"), 1.0),
    #              (("dim_category_info_zip","category_name"), 0.9919)]
    columns: list[tuple[ColumnKey, float]]
    metrics: list[tuple[str, float]]
    values: list[tuple[ValueKey, float]]
    # 三类只要有一类因名额截断就为 True，最终写进响应 truncated
    truncated: bool


# 【字段上下文条目】暂存待输出字段的元信息、全部引入原因列表及归一化相关性分（ColumnInfo/inclusion_reasons/rank_score -> 装配阶段字段条目）。
@dataclass(slots=True)
class ColumnContext:
    """待返回字段及其引入原因。"""

    info: ColumnInfo
    # 进上下文的原因，可多个：既被直接命中、又是指标依赖、还是主键时全部保留。
    # 用 StrEnum：调用点写错名字直接类型报错，而不是静默产出错误原因
    inclusion_reasons: list[InclusionReason]
    # 归一化相关性分（0~1，榜首恒 1.0），全类只有 direct_match 带分——
    # 指标依赖/取值归属/主键/外键都是补全拉进来的，没参与检索排名，保持 None
    rank_score: float | None = None


# 【字段上下文装配器】合并三类召回候选并控制 30 条核心名额，自动补齐一层外键、主键与参与表上下文（SemanticCatalog/warnings -> 可写 SQL 的字段与表上下文）。
class ColumnContextBuilder:
    """合并候选字段，补充主键与直接外键引用，并构建表上下文。"""

    # 【初始化字段上下文装配器】绑定只读语义目录与共享告警列表，并初始化字段去重表与名额计数器（catalog 与 warnings -> ColumnContextBuilder 实例）。
    def __init__(
        self,
        catalog: SemanticCatalog,
        warnings: list[str],
        trace: RecallTraceCollector | None = None,
    ) -> None:
        """【直接解读】初始化语义目录、告警集合和字段上下文缓存。"""
        # 四个状态：只读目录、共享的告警列表、字段上下文（按 (表,字段) 去重）、名额计数
        # 例：_contexts 跑完长这样
        #   {("dwd_trade_order_detail_di","receivable_amount"): ColumnContext(
        #        info=ColumnInfo(...), inclusion_reasons=["direct_match","metric_dependency"], rank_score=1.0)}
        self._catalog = catalog
        self._warnings = warnings
        self._trace = trace
        self._contexts: dict[ColumnKey, ColumnContext] = {}
        # 只统计"占名额"的字段（直接命中 + 指标依赖），30 条封顶
        self._ranked_context_count = 0
        # 一旦因名额满而丢弃过字段，就置真，最后写进 warnings 和 truncated
        self._truncated = False
        self._by_reason_columns: dict[str, list[str]] = defaultdict(list)
        self._dropped_by_cap: list[str] = []

    # 【装配字段与表上下文】按固定优先级装入召回候选、一层外键与主键，生成对外字段/表上下文及截断标记（RankedCandidates -> (字段结果列表, 表上下文列表, truncated)）。
    def build(
        self,
        ranked: RankedCandidates,
    ) -> tuple[
        list[SemanticColumnRecallResult],
        list[SemanticTableContext],
        bool,
    ]:
        """
        【作用】检索阶段已经拿到RRF融合后的候选，但只有零散的命中字段、指标、取值，缺少写SQL必需的主键、关联外键等配套信息。
        本方法就是做上下文装配：按固定优先级把召回候选收进来，区分“占名额的核心字段”和“不占名额的辅助字段”，再补充一层外键、所有表主键，
        把零散召回结果组装成LLM可以直接用来生成可执行SQL的完整元数据上下文，同时控制核心字段数量，防止上下文过长溢出。

        【调用方】由 SemanticResourceRecallService._build_response() 调用
        【调用前置流程（调用本方法之前已经全部完成）】
            1. recall() 总入口接收检索请求
            2. _retrieve()：并发执行全文BM25、向量KNN、取值检索
            3. _merge_hits / _add_candidate_score：多路检索结果执行RRF融合打分，累加分数
            4. _rank_context + _rank_candidates：RRF分数排序、归一化、截断，生成入参 ranked
            → 进入本方法时：ranked 已经是融合、排好序的候选，本方法不再做检索、不再计算RRF分数

        【入参】
            ranked: RankedCandidates，RRF融合排序后的字段、指标、取值候选集合
        【返回值】tuple[字段结果列表, 表上下文列表, 是否截断标记]
            1. list[SemanticColumnRecallResult]：字段详情，包含字段元信息、命中原因、相关性分数
            2. list[SemanticTableContext]：涉及的表信息（表名、角色、描述、主键）
            3. bool：truncated，true代表核心字段名额已满，部分候选被丢弃，上下文不完整

        【实现步骤（顺序固定，不能调换）】
            1. _add_ranked_resources：优先装入召回候选资源
               - direct_match（直接命中字段）、metric_dependency（指标依赖字段）：占用名额上限
               - value_owner（取值归属字段）：不占名额
               - 同一个字段多次命中，只保留一条，合并inclusion_reasons命中来源
            2. _add_foreign_key_context：补充参与表的外键以及外键目标字段，仅展开一层，不递归，不占名额
            3. _add_primary_keys：给所有参与表补充主键字段，用于JOIN、去重、聚合，不占名额
            4. 校验：如果名额已满丢弃过字段，追加warning提示
            5. _build_column_results：把内部ColumnContext转为对外响应模型，样例值最多保留3个
            6. _build_table_contexts：收集所有涉及的表，组装表上下文
            7. 返回字段结果、表上下文、截断标记
        :param ranked:
        :return:
        """
        #  1. _add_ranked_resources：优先装入召回候选资源
        self._add_ranked_resources(ranked)
        #  2. 添加外键信息
        self._add_foreign_key_context()
        #  3. 添加主键信息
        self._add_primary_keys()
        #  4. 校验：如果名额已满丢弃过字段，追加warning提示
        if self._truncated:
            self._warnings.append(
                "排序后的字段上下文已截断，最多保留 "
                f"{_MAX_RANKED_CONTEXT_COLUMNS} 个资源"
            )
        if self._trace is not None:
            self._trace.record_context_assembly(
                by_reason_columns=dict(self._by_reason_columns),
                total_columns=len(self._contexts),
                ranked_cap_hit=self._truncated,
                dropped_by_cap=list(self._dropped_by_cap),
            )
        return (
            self._build_column_results(),
            self._build_table_contexts(),
            self._truncated,
        )

    # 【装入排序召回资源】依次将直接命中列、命中指标依赖列和取值归属列加入字段上下文并标记各自原因（RankedCandidates -> 填充 _contexts 与名额计数）。
    def _add_ranked_resources(self, ranked: RankedCandidates) -> None:
        """【主动实现】添加直接字段、指标依赖字段和值所属字段。"""
        # 业务场景：把三类检索结果翻译成"带原因的字段"，谁占名额谁不占在这一步定
        # （名额由原因的 counts_toward_limit 属性决定，_add_column 不再收布尔参数）。
        # 实现步骤：
        # 1. ranked.columns：逐条 _add_column(key, InclusionReason.DIRECT_MATCH, rank_score)，占名额
        # 2. ranked.metrics：查 metrics[name].relevant_columns，
        #    逐列 _add_column(column_reference_key(reference), InclusionReason.METRIC_DEPENDENCY)，占名额
        # 3. ranked.values：取 (t_name, c_name)，
        #    _add_column(..., InclusionReason.VALUE_OWNER)，不占名额
        # 例：下单GMV 命中且 relevant_columns=[biz_date, receivable_amount]
        #     → 两个字段各补一条 metric_dependency；
        #       receivable_amount 若已被直接命中，只追加原因不重复计数
        # 列信息
        for  key , rank_score in ranked.columns:
            self._add_column(key, InclusionReason.DIRECT_MATCH, rank_score)
        # 指标信息 , 指标关联的是对应的字段
        for metric_name, _ in ranked.metrics:
            for reference in self._catalog.metrics[metric_name].relevant_columns:
                self._add_column(column_reference_key(reference), InclusionReason.METRIC_DEPENDENCY)
        # 取值命中的字段! 说明用户提到这个值出自哪个字段,但不占截断名额
        # 名额由 VALUE_OWNER.counts_toward_limit=False 决定，这里不再传布尔
        for (t_name,c_name,_) , _ in ranked.values:
            self._add_column(
                (t_name,c_name),
                InclusionReason.VALUE_OWNER
            )


    # 【补充一层闭合外键上下文】仅当外键列已被核心召回命中，或目标表同在本轮参与表内时，才补入连接关系（当前参与表 -> 精准外键与目标列）。
    def _add_foreign_key_context(self) -> None:
        """【直接解读】仅补充已命中外键列或闭合参与表之间的外键及其直接引用目标，避免无关维表级联膨胀。"""
        participating_tables = self._participating_tables()
        core_columns = set(self._contexts)
        for column in sorted(
            (
                column_info
                for column_info in self._catalog.columns.values()
                if column_info.t_name in participating_tables
            ),
            key=lambda column_info: (column_info.t_name, column_info.name),
        ):
            target_table = column.reference_t_name
            target_column = column.reference_c_name
            if not target_table or not target_column:
                continue
            col_key = (column.t_name, column.name)
            if col_key not in core_columns and target_table not in participating_tables:
                continue
            self._add_column(
                col_key,
                InclusionReason.FOREIGN_KEY,
            )
            self._add_column(
                (target_table, target_column),
                InclusionReason.REFERENCE_TARGET,
            )

            """
            第 1 步：发现源列 register_channel_code 带 foreign_key，
                    读取它的 reference_* → ("dim_channel_info", "channel_code")
            
            第 2 步：拿这对值去 columns 数组里找 (t_name, name) 相同的记录
                    → 找到了，是第 4 条！读到 type=varchar、description="渠道编码，主键"
            
            第 3 步：写 ON u.register_channel_code = c.channel_code
            """

    # 【补充参与表主键】为所有参与结果的表免费补齐逻辑主键列，支撑 SQL 去重、聚合与连接（当前参与表 -> 补齐 primary_key 列）。
    def _add_primary_keys(self) -> None:
        """【直接解读】为参与结果的表补充主键字段。"""
        # 实现步骤：参与表按名排序 → 查目录拿 primary_key_columns → 逐列补 primary_key
        # 例：dim_category_info_zip 的 primary_key_columns=["category_sk"]
        #     → 补一条 (dim_category_info_zip, category_sk)，不占名额
        # 主键是写 JOIN 和去重的基础，每张参与表都补齐
        for t_name in sorted(self._participating_tables()):
            table_info = self._catalog.tables.get(t_name)
            if table_info is None:
                continue
            for primary_key in table_info.primary_key_columns:
                self._add_column(
                    (t_name, primary_key),
                    InclusionReason.PRIMARY_KEY,
                )

    # 【添加或合并字段上下文】统一处理目录校验、已存在字段的原因合并以及核心字段 30 条上限截断（key/inclusion_reason/rank_score -> 更新 _contexts、计数与截断标记）。
    def _add_column(
        self,
        key: ColumnKey,
        inclusion_reason: InclusionReason,
        rank_score: float | None = None,
    ) -> None:
        """【主动实现】新增字段或合并原因，仅直接命中及指标依赖占用截断名额。"""
        # 业务场景：所有补全动作的唯一入口，去重、名额、截断全部收在这里。
        # 占不占名额不再由调用方传布尔，而是 inclusion_reason.counts_toward_limit
        # （DIRECT_MATCH / METRIC_DEPENDENCY 为真，其余四类为假）。
        # 实现步骤：
        #   1. 目录里查不到 → 直接 return（ES 可能留着旧文档）
        #   2. 已存在 → 只追加 inclusion_reason，不覆盖分数、不重复计数
        #   3. inclusion_reason.counts_toward_limit 且已满 _MAX_RANKED_CONTEXT_COLUMNS
        #    → 置 _truncated 后 return
        # 4. 新建 ColumnContext；counts_toward_limit 为真才把计数 +1
        # 三种结局：
        #   目录没有 → {"dim_category_info_zip","old_column"} 查不到，丢弃
        #   已存在   → 原因从 [DIRECT_MATCH] 变 [DIRECT_MATCH, VALUE_OWNER]
        #   名额满   → 丢弃并置 _truncated=True，响应里 truncated=true
        column_info = self._catalog.columns.get(key)
        # 目录里没有的key直接丢弃! es可能留着旧文档
        if column_info is None:
            return
        existing = self._contexts.get(key)
        col_label = f"{key[0]}.{key[1]}"
        if existing is not None:
            # 已经记录过了!
            # 补全原因
            if inclusion_reason not in existing.inclusion_reasons:
                # 进行原因追加直接返回即可
                existing.inclusion_reasons.append(inclusion_reason)
                if col_label not in self._by_reason_columns[inclusion_reason.value]:
                    self._by_reason_columns[inclusion_reason.value].append(col_label)
            return

        # 之前没有在上下文记录过,字段和原因
        # inclusion_reason 检查是要记录数量的原因! 并且存储需要的上下文字段已经到达了需求上限! 返回后续的就不要了!
        if (inclusion_reason.counts_toward_limit
                and self._ranked_context_count >= _MAX_RANKED_CONTEXT_COLUMNS):
            self._truncated = True
            self._dropped_by_cap.append(col_label)
            return

        # 下面是不计数的 / 或者计数但是没有到达最大的额度
        self._contexts[key] = ColumnContext(
            info=column_info,
            inclusion_reasons=[inclusion_reason],
            rank_score=rank_score,
        )
        self._by_reason_columns[inclusion_reason.value].append(col_label)

        # 检查检查是不是计数的 如果是 数量 + 1
        if inclusion_reason.counts_toward_limit:
            self._ranked_context_count += 1





    # 【提取参与表名集合】汇总当前已收录字段上下文涉及的全部数据表名（_contexts 键 -> 参与表名集合）。
    def _participating_tables(self) -> set[str]:
        """【直接解读】返回当前字段上下文涉及的表。"""
        # 例：_contexts 的 key 来自 2 张表
        #     {("dwd_trade_order_detail_di","receivable_amount"),
        #      ("dwd_trade_order_detail_di","biz_date"),
        #      ("dim_category_info_zip","category_name")}
        #     → 返回 {"dwd_trade_order_detail_di", "dim_category_info_zip"}
        return {t_name for t_name, _ in self._contexts}

    # 【构建字段响应列表】将内部 ColumnContext 转换为对外响应模型并将样例值截断至前 3 条（_contexts -> SemanticColumnRecallResult 列表）。
    def _build_column_results(self) -> list[SemanticColumnRecallResult]:
        """【直接解读】将字段上下文转换为响应模型。"""
        # 实现步骤：遍历 _contexts → 逐字段拷到响应模型 → 样例只截前 3
        # 例：ColumnInfo.examples 原有 10 个 ["乳胶床垫","出行装备","实木床",...]
        #     响应里只剩 3 个；rank_score=0.9919 原样带出
        results: list[SemanticColumnRecallResult] = []
        for context in self._contexts.values():
            column_info = context.info
            results.append(
                SemanticColumnRecallResult(
                    t_name=column_info.t_name,
                    name=column_info.name,
                    type=column_info.type,
                    description=column_info.description,
                    alias=column_info.alias,
                    # 样例只截前 3 个：元数据存 10 个，给模型看 3 个足够
                    examples=column_info.examples[:_COLUMN_EXAMPLE_LIMIT],
                    reference_t_name=column_info.reference_t_name,
                    reference_c_name=column_info.reference_c_name,
                    inclusion_reasons=[reason.value for reason in context.inclusion_reasons],
                    rank_score=context.rank_score,
                )
            )
        return results

    # 【构建表上下文列表】按表名排序查目录，将所有参与表组装为对外表上下文模型（当前参与表 -> SemanticTableContext 列表）。
    def _build_table_contexts(self) -> list[SemanticTableContext]:
        """【直接解读】根据最终字段集合构建表上下文。"""
        # 实现步骤：参与表按名排序 → 查目录 → 转成表上下文（角色/描述/主键）
        # 例：{"dwd_trade_order_detail_di","dim_category_info_zip"}
        #     → [SemanticTableContext(name="dim_category_info_zip", role="dim",
        #                             primary_key_columns=["category_sk"], ...),
        #        SemanticTableContext(name="dwd_trade_order_detail_di", role="fact",
        #                             primary_key_columns=["order_detail_id"], ...)]
        return [
            SemanticTableContext(
                name=table_info.name,
                role=table_info.role,
                description=table_info.description,
                primary_key_columns=table_info.primary_key_columns,
            )
            for t_name in sorted(self._participating_tables())
            if (table_info := self._catalog.tables.get(t_name)) is not None
        ]


# 【语义资源召回服务】编排字段、指标、取值三类 ES 混合检索、RRF 融合排名与 SQL 上下文装配（向量/ES 仓储/内存目录 -> 完整语义召回能力）。
class SemanticResourceRecallService:
    """聚合元数据、语义索引和字段值索引。"""

    # 【初始化语义资源召回服务】注入向量客户端、三份 ES 仓储、内存目录并创建实例级并发限流信号量（依赖组件与并发上限 -> SemanticResourceRecallService 实例）。
    def __init__(
        self,
        embedding_client: EmbeddingClient,
        column_repo: ColumnESRepo,
        metric_repo: MetricESRepo,
        value_repo: ValueESRepo,
        catalog: SemanticCatalog,
        max_concurrent_index_queries: int = _DEFAULT_INDEX_QUERY_CONCURRENCY,
    ) -> None:
        """【直接解读】初始化元数据语义资源召回服务。"""
        # 六个依赖 + 一个信号量，服务本身不建连接
        # 例：max_concurrent_index_queries=8 → 一次召回里最多 8 条 ES 查询同时在途
        #     terms 2 个 × 2 通道 = 4 个协程，不会触发限流；
        #     terms 5 个 × 2 通道 × 字段/指标 = 20 个协程，就得分批进
        self._embedding_client = embedding_client
        self._column_repo = column_repo
        self._metric_repo = metric_repo
        self._value_repo = value_repo
        self._catalog = catalog
        # 信号量按实例维度限流：限制的是一次召回内部的并发，不跨请求排队
        self._index_query_semaphore = asyncio.Semaphore(max_concurrent_index_queries)

    # 【执行语义资源召回】对外唯一入口，创建本次召回上下文并依次完成多路检索融合与响应装配（SemanticResourceRecallRequest -> SemanticResourceRecallResponse）。
    async def recall(
        self,
        request: SemanticResourceRecallRequest,
    ) -> SemanticResourceRecallResponse:
        """
        【作用】语义召回服务对外唯一入口，接收检索请求，串联「检索融合」和「结果装配」两大阶段，最终返回可用于LLM生成SQL的元数据上下文。
        【调用方】recall_handler.search，HTTP语义召回工具入口，每次检索请求调用一次。
        【前置/后置说明】
            前置：已完成服务实例初始化，目录catalog已经从PG加载完毕；
            后置：返回结构化召回结果，交给上层用于SQL生成。
        【调用流程】
            1. 创建本次请求独立上下文 RecallContext：承载请求参数、全量目录、分数容器、失败、告警信息，全链路共享；
            2. 执行 _retrieve：并发执行ES全文BM25、向量KNN检索，多路结果通过RRF算法累加融合分数，只写分数字典，不做结果组装；
            3. 执行 _build_response：读取RRF分数，排序、归一化、截断，再补全主键、外键上下文，组装指标、字段、取值、表信息，输出最终响应。
        【参数】
            request: SemanticResourceRecallRequest —— 检索请求，来自工具层：
                    terms（检索词列表）、resource_types（要哪几类资源）、limit_per_type（每类上限）
        【返回】
            SemanticResourceRecallResponse —— status( success/partial )、terms、
                    metrics、columns、values、tables、failures、warnings、truncated
        【示例】terms=["商品类目","下单金额"]，limit_per_type=5
            → 5 条指标 + 75 条字段（5 直接命中 + 70 补充）+ 5 条取值 + 2 张表
        :param request:
        :return:
        """
        # 1.创建本次请求独立上下文 RecallContext：承载请求参数、全量目录、分数容器、失败、告警信息，全链路共享；
        context = RecallContext(
            request=request,
            catalog=self._catalog,
            trace=get_current_recall_trace(),
        )
        # 2. 执行 _retrieve：并发执行ES全文BM25、向量KNN检索，多路结果通过RRF算法累加融合分数，只写分数字典，不做结果组装；
        await self._retrieve(context)
        # 3. 执行 _build_response：读取RRF分数，排序、归一化、截断，再补全主键、外键上下文，组装指标、字段、取值、表信息，输出最终响应。
        return self._build_response(context)


    # 【调度多路检索】按请求资源类型共享一次检索词向量化并依次执行字段、指标、取值召回，向量失败时降级全文（RecallContext -> 写入三类 RRF 得分与失败清单）。
    async def _retrieve(self, context: RecallContext) -> None:
        """【主动实现】按资源选择检索，共享一次查询向量生成。"""
        # 业务场景：一次请求里字段、指标、取值三路怎么调度，向量只生成一次。
        # 实现步骤：
        # 1. 先看请求要哪几类资源、目录里有没有相应的东西（目录为空就不发请求）
        # 2. 字段或指标要检 → 检索词一次性 aembed_documents 批量转向量（两条路共用）
        # 3. 向量生成失败 → 只记 failure，全文章道照跑
        # 4. 依次 _collect_column_matches → _collect_metric_matches → _collect_value_matches
        # 例：terms 2 个 → embeddings 2 条 1024 维，字段和指标用同一批
        search_columns = "column" in context.request.resource_types and bool(
            context.catalog.columns
        )
        search_metrics = "metric" in context.request.resource_types and bool(
            context.catalog.metrics
        )
        embeddings: list[list[float]] | None = None

        if search_columns or search_metrics:
            # 进行数据向量化
            embed_start = time.perf_counter()
            try:
                embeddings = await self._embedding_client.aembed_documents(
                    context.request.terms
                )
            except Exception as exc:  # noqa: BLE001
                if context.trace is not None:
                    context.trace.record_embedding(
                        latency_ms=(time.perf_counter() - embed_start) * 1000.0,
                        status="error",
                        term_count=len(context.request.terms),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                # 向量服务挂了不影响全文检索：记下两条失败，继续走后面
                if search_columns:
                    context.record_backend_failure(
                        "向量生成", exc, resource_type="column", channel="vector"
                    )
                if search_metrics:
                    context.record_backend_failure(
                        "向量生成", exc, resource_type="metric", channel="vector"
                    )
            else:
                if context.trace is not None:
                    context.trace.record_embedding(
                        latency_ms=(time.perf_counter() - embed_start) * 1000.0,
                        status="ok",
                        term_count=len(context.request.terms),
                    )
        elif context.trace is not None:
            context.trace.record_embedding(
                latency_ms=0.0,
                status="skipped",
                term_count=len(context.request.terms),
            )
        # 进行列索引信息检索
        if search_columns:
            await self._collect_column_matches(context,embeddings)
        # 进行指标信息检索
        if search_metrics:
            await self._collect_metric_matches(context,embeddings)

        # 取值检索,不需要向量, 同样要有目录才有意义
        if "value" in context.request.resource_types and context.catalog.columns:
            await self._collect_value_matches(context)


    # 【收集字段检索命中】以目录全部字段为白名单，调用通用语义召回流程累加字段 RRF 分数（context 与 embeddings -> 更新 context.column_scores）。
    async def _collect_column_matches(
        self,
        context: RecallContext,
        embeddings: list[list[float]] | None,
    ) -> None:
        """【直接解读】收集并融合字段的全文和向量命中。"""
        # 只做一次参数准备：把字段的三个差异点（repo、白名单、key 取法）传进去
        # 例：catalog_keys = 958 个 ("表","字段") 元组组成的 frozenset
        #     key_of(ColumnInfo(t_name="dim_date", name="date_key")) → ("dim_date","date_key")
        await self._collect_semantic_matches(
            context,
            embeddings,
            self._column_repo,
            resource_type="column",
            # 白名单就是整份目录：ES 里可能留着旧文档，用目录当权威口径过滤一遍
            catalog_keys=frozenset(context.catalog.columns),
            scores=context.column_scores,
            key_of=lambda item: (item.t_name, item.name),
            backend_name="字段",
        )

    # 【收集指标检索命中】以目录全部指标为白名单，调用通用语义召回流程累加指标 RRF 分数（context 与 embeddings -> 更新 context.metric_scores）。
    async def _collect_metric_matches(
        self,
        context: RecallContext,
        embeddings: list[list[float]] | None,
    ) -> None:
        """【直接解读】收集并融合指标的全文和向量命中。"""
        # 和字段唯一的不同：白名单是 114 个指标名，key 就是指标名本身
        # 例：catalog_keys = frozenset({"下单GMV","净支付金额",...})
        #     key_of(MetricInfo(name="下单GMV")) → "下单GMV"
        await self._collect_semantic_matches(
            context,
            embeddings,
            self._metric_repo,
            resource_type="metric",
            catalog_keys=frozenset(context.catalog.metrics),
            scores=context.metric_scores,
            key_of=lambda item: item.name,
            backend_name="指标",
        )

    # 【通用语义通道召回与融合】分别并发执行全文与向量查询，并将结果交由 _merge_hits 过滤去重与累加 RRF 分（context/embeddings/repo/白名单等 -> 更新目标分数字典）。
    async def _collect_semantic_matches(
        self,
        context: RecallContext,
        embeddings: list[list[float]] | None,
        repo: SemanticIndexRepo[CandidateItemT, CandidateKeyT],
        *,
        resource_type: Literal["column", "metric"],
        catalog_keys: frozenset[CandidateKeyT],
        scores: dict[CandidateKeyT, float],
        key_of: Callable[[CandidateItemT], CandidateKeyT],
        backend_name: str,
    ) -> None:
        """【主动实现】共用批量查询与排名融合，各通道失败独立记录。"""
        # 业务场景：字段和指标两路检索的唯一差异是"查哪个索引、白名单是什么、
        # key 怎么取"，全部参数化到这一个方法里，字段/指标各传一份。
        # 实现步骤：
        # 1. for channel in ("fulltext", "vector")：两轮循环，互不影响
        # 2. fulltext：每个 term 一个 search_text_hits 协程
        #    vector：embeddings 为 None 整段跳过；否则每个向量一个 search_vector_hits 协程
        # 3. asyncio.gather(..., return_exceptions=True)，每个查询过 _run_index_query 限流
        # 4. 结果交给 _merge_hits 过滤、去重、累加 RRF 分
        # 例：terms 2 个 → 每通道 2 个协程、2 个结果列表
        for channel in ("fulltext", "vector"):
            # 判断类型 fulltext
            if channel == "fulltext":
                operations = [
                    repo.search_text_hits(term,catalog_keys=catalog_keys,limit=context.search_limit)
                    for term in context.request.terms
                ]
            elif embeddings is not None:
                operations = [
                    repo.search_vector_hits(
                        embedding, catalog_keys=catalog_keys, limit=context.search_limit
                    )
                    for embedding in embeddings
                ]
            else:
                continue

            # 批量执行当前方式的所有查询（return_exceptions=True 保障单路异常可降级 partial）
            timed_results = await asyncio.gather(
                *(self._run_timed_index_query(operation) for operation in operations),
                return_exceptions=True,
            )

            self._merge_hits(
                context,
                timed_results,
                resource_type=resource_type,
                catalog_keys=catalog_keys,
                scores=scores,
                key_of=key_of,
                backend_name=backend_name,
                match_type=channel,
            )

    # 【收集字段取值命中】并发对各检索词执行取值全文检索，校验字段存在且开启 index_values 后累加 RRF 分（RecallContext -> 更新 context.value_scores）。
    async def _collect_value_matches(
        self,
        context: RecallContext,
    ) -> None:
        """【主动实现】检索字段取值，并按各检索词的排名累加融合分数。"""
        # 业务场景：取值只有全文通道，且要先过两道关才能加分。
        # 实现步骤：
        # 1. catalog_columns = frozenset(目录字段)，当白名单
        # 2. 每个 term 一个 search_hits 协程，gather(return_exceptions=True)
        # 3. 按 term 对齐结果，异常记 failure 后 continue
        # 4. 逐条命中判两道关：字段在目录里、且 index_values=True
        # 5. 过关的调 _add_candidate_score，key=(t_name, c_name, value)
        # 例：term="商品类目"，第 1 名 (dim_category_info_zip, category_name, "手机")
        #     → value_scores[(...,"手机")] += 1/61 = 0.016393
        catalog_columns = frozenset(context.catalog.columns)
        timed_results = await asyncio.gather(
            *(
                self._run_timed_index_query(
                    self._value_repo.search_hits(
                        term, catalog_columns=catalog_columns, limit=context.search_limit
                    )
                )
                for term in context.request.terms
            ),
            return_exceptions=True,
        )

        for term, item in zip(context.request.terms, timed_results, strict=True):
            if isinstance(item, BaseException):
                result: list[SearchHit] | BaseException = item
                latency_ms = 0.0
            else:
                result, latency_ms = item
            # 判断是不是异常
            if isinstance(result, BaseException):
                context.record_backend_failure(
                    "字段取值全文",
                    result,
                    resource_type="value",
                    channel="fulltext",
                    term=term,
                )
                if context.trace is not None:
                    context.trace.record_es_channel(
                        resource_type="value",
                        channel="fulltext",
                        term=term,
                        latency_ms=latency_ms,
                        raw_hit_count=0,
                        filtered_not_in_catalog=0,
                        deduped_in_term=0,
                        hits=[],
                        error=f"{type(result).__name__}: {result}",
                    )
                continue

            filtered_count = 0
            trace_hits: list[dict[str, object]] = []
            for rank, hit in enumerate(result, start=1):
                column_key = (hit.item.t_name, hit.item.c_name)
                column_info = context.catalog.columns.get(column_key)
                # 只认目录里标了 index_values 的字段：没标说明这个字段的取值不该被检索
                if column_info is None or not column_info.index_values:
                    filtered_count += 1
                    continue
                key = (hit.item.t_name, hit.item.c_name, hit.item.value)
                trace_hits.append(
                    {"key": format_recall_key(key), "score": round(hit.score, 6)}
                )
                self._add_candidate_score(
                    context.value_scores,
                    key,
                    rank,
                )
                if context.trace is not None:
                    context.trace.add_rrf_source(
                        "value", key, term=term, channel="fulltext", rank=rank
                    )
            if context.trace is not None:
                context.trace.record_es_channel(
                    resource_type="value",
                    channel="fulltext",
                    term=term,
                    latency_ms=latency_ms,
                    raw_hit_count=len(result),
                    filtered_not_in_catalog=filtered_count,
                    deduped_in_term=0,
                    hits=trace_hits,
                )

    # 【限流执行单次索引查询】通过实例级异步信号量控制并发在途 ES 请求数，防止连接池打满（协程 operation -> 该索引查询结果）。
    async def _run_index_query(
        self,
        operation: Awaitable[IndexResultT],
    ) -> IndexResultT:
        """【直接解读】限制当前服务实例的索引查询并发量。"""
        # 用法：所有 ES 查询都包一层，信号量在构造时按实例创建
        # 例：限 8，第 9 个协程进到 async with 就挂起，等前面某个查询结束再放行
        # 目的不是提速，是防止 terms 多时一次压满 ES 连接池
        async with self._index_query_semaphore:
            return await operation

    async def _run_timed_index_query(
        self,
        operation: Awaitable[IndexResultT],
    ) -> tuple[IndexResultT | BaseException, float]:
        """限流执行单次索引查询并返回 (结果或异常, 耗时毫秒)。"""
        start = time.perf_counter()
        try:
            result = await self._run_index_query(operation)
        except Exception as exc:  # noqa: BLE001
            return exc, (time.perf_counter() - start) * 1000.0
        return result, (time.perf_counter() - start) * 1000.0

    # 【合并单通道检索命中】记录失败词项并按目录白名单与词内去重规则，将每个资源按最好排名累加 RRF 分（context/results/白名单等 -> 更新 scores 或 failures）。
    def _merge_hits(
        self,
        context: RecallContext,
        results: Sequence[
            list[SearchHit[CandidateItemT]]
            | tuple[list[SearchHit[CandidateItemT]] | BaseException, float]
            | BaseException
        ],
        *,
        resource_type: Literal["column", "metric"],
        catalog_keys: Collection[CandidateKeyT],
        scores: dict[CandidateKeyT, float],
        key_of: Callable[[CandidateItemT], CandidateKeyT],
        backend_name: str,
        match_type: Literal["fulltext", "vector"],
    ) -> None:
        """【主动实现】按目录过滤命中，每个检索词内去重后按原始排名累加分数。"""
        # 业务场景：一条资源有多条文档（name/description/alias），不去重的话
        # 排名会被文档数量左右——去重是 RRF 公平性的前提。
        # 实现步骤：
        # 1. zip(terms, results, strict=True) 对齐
        # 2. 结果是 BaseException → record_backend_failure，continue 下一个词
        # 3. 词内 seen_keys 去重：key 不在目录里 → 丢；本词内已出现过 → 丢
        # 4. 每个 key 只按它在本词里的最好排名加一次分（调 _add_candidate_score）
        # 例：category_name 有 4 条文档全中，rank 1/3/5/7
        #     → seen_keys 挡住后 3 条，只按 rank=1 加 1/61 = 0.016393
        for term, item in zip(context.request.terms, results, strict=True):
            if isinstance(item, tuple):
                result, latency_ms = item
            else:
                result, latency_ms = item, 0.0
            if isinstance(result, BaseException):
                context.record_backend_failure(
                    backend_name,
                    result,
                    resource_type=resource_type,
                    channel=match_type,
                    term=term,
                )
                if context.trace is not None:
                    context.trace.record_es_channel(
                        resource_type=resource_type,
                        channel=match_type,
                        term=term,
                        latency_ms=latency_ms,
                        raw_hit_count=0,
                        filtered_not_in_catalog=0,
                        deduped_in_term=0,
                        hits=[],
                        error=f"{type(result).__name__}: {result}",
                    )
                continue
            seen_keys: set[CandidateKeyT] = set()
            filtered_count = 0
            deduped_count = 0
            trace_hits: list[dict[str, object]] = []
            for rank, hit in enumerate(result, start=1):
                key = key_of(hit.item)
                if key not in catalog_keys:
                    filtered_count += 1
                    continue
                if key in seen_keys:
                    deduped_count += 1
                    continue
                seen_keys.add(key)
                trace_hits.append(
                    {"key": format_recall_key(key), "score": round(hit.score, 6)}
                )
                self._add_candidate_score(scores, key, rank)
                if context.trace is not None:
                    context.trace.add_rrf_source(
                        resource_type, key, term=term, channel=match_type, rank=rank
                    )
            if context.trace is not None:
                context.trace.record_es_channel(
                    resource_type=resource_type,
                    channel=match_type,
                    term=term,
                    latency_ms=latency_ms,
                    raw_hit_count=len(result),
                    filtered_not_in_catalog=filtered_count,
                    deduped_in_term=deduped_count,
                    hits=trace_hits,
                )


    # 【累加 RRF 倒数排名分】按公式 1/(60+rank) 将单次命中排名贡献累加到候选总分（scores 字典/key/rank -> 原地累加候选得分）。
    @staticmethod
    def _add_candidate_score(
        scores: dict[CandidateKeyT, float],
        key: CandidateKeyT,
        rank: int,
    ) -> None:
        """【直接解读】按候选排名累加倒数排名融合分数。"""
        # RRF：只看排名、不看原始分数，所以不用校准 BM25 分数和 cosine 相似度的量纲
        # 代价是丢掉了分数差距的信息，第 1 名和第 2 名几乎一样重
        # 例：key 第一次以 rank=1 出现 → 0 + 1/(60+1) = 0.016393
        #     同一个 key 又以 rank=2 出现 → 0.016393 + 1/(60+2) = 0.032522
        #     不同词、不同通道各自独立调用一次，所以"两词两通道全中"最多累加 4 次
        scores[key] = scores.get(key, 0.0) + 1 / (_RRF_K + rank)

    # 【构建最终召回响应】依次执行类型内排名、结果装配与主外键上下文补全，拼装完整响应对象（RecallContext -> SemanticResourceRecallResponse）。
    def _build_response(
        self,
        context: RecallContext,
    ) -> SemanticResourceRecallResponse:
        """【直接解读】融合候选排名并组装最终语义召回响应。"""
        # 实现步骤：排名 → 指标结果 → 取值结果 → 字段/表上下文（含补全）→ 拼响应
        # 例：context.failures 为空 → status="success"；
        #     向量服务挂过一次 → ["column/vector"] 非空 → status="partial"
        #     两种情况下字段照样返回，只是调用方知道"信息可能不全"
        ranked = self._rank_context(context)

        # 二、三类结果各自成型（字段这边顺带补全，所以多返回两样）
        metric_results = self._build_metric_results(ranked.metrics, context)
        value_results = self._build_value_results(ranked.values)

        builder = ColumnContextBuilder(
            context.catalog, context.warnings, trace=context.trace
        )
        column_results, table_contexts, context_truncated = builder.build(ranked)

        # 三、拼响应：到这里所有变量都是现成的名字，构造里不再出现函数调用
        return SemanticResourceRecallResponse(
            status="partial" if context.failures else "success",
            terms=context.request.terms,
            metrics=metric_results,
            columns=column_results,
            values=value_results,
            tables=table_contexts,
            failures=context.failures,
            warnings=context.warnings,
            truncated=ranked.truncated or context_truncated,
        )

    # 【对三类候选分别排名】对字段、指标、取值三张得分表独立排序截断与归一化，并汇总截断标记（RecallContext -> RankedCandidates）。
    def _rank_context(self, context: RecallContext) -> RankedCandidates:
        """【直接解读】对三类候选执行类型内融合排名。"""
        # 三类各调一次 _rank_candidates，各截各的 limit
        # 例：column_scores 60 个 key → 取 5，truncated=True
        #     metric_scores 3 个 key  → 全留 3，truncated=False
        #     value_scores 8 个 key   → 取 5，truncated=True
        #     → RankedCandidates.truncated = True（三者取或）
        # 三类各自排名：字段分和指标分不该互相比较
        columns, columns_truncated = self._rank_candidates(
            context.column_scores,
            context.request.limit_per_type,
            trace=context.trace,
            resource_type="column",
        )
        metrics, metrics_truncated = self._rank_candidates(
            context.metric_scores,
            context.request.limit_per_type,
            trace=context.trace,
            resource_type="metric",
        )
        values, values_truncated = self._rank_candidates(
            context.value_scores,
            context.request.limit_per_type,
            trace=context.trace,
            resource_type="value",
        )
        return RankedCandidates(
            columns=columns,
            metrics=metrics,
            values=values,
            truncated=(columns_truncated or metrics_truncated or values_truncated),
        )

    # 【排序截断并归一化候选】按得分降序与键字典序稳定排序，截取前 limit 条并以榜首为分母归一化至 1.0（scores 字典与 limit -> (归一化候选列表, 是否截断)）。
    @staticmethod
    def _rank_candidates(
        scores: dict[CandidateKeyT, float],
        limit: int,
        *,
        trace: RecallTraceCollector | None = None,
        resource_type: Literal["column", "metric", "value"] | None = None,
    ) -> tuple[
        list[tuple[CandidateKeyT, float]],
        bool,
    ]:
        """【主动实现】按融合分数排序、截断，以类型内最高分归一化。"""
        # 业务场景：三类资源各排各的榜，这一步决定"谁进最终响应、分数是多少"。
        # 实现步骤：
        # 1. sorted(scores.items(), key=(-分数, str(key)))：分数降序，同分按 key 定序保证可复现
        # 2. 空候选 → ([], False)
        # 3. 以第一名分数为分母归一化，round 6 位（RRF 原始值 0.016 量级，直接给模型看没意义）
        # 4. 截前 limit 条，len(ordered) > limit 即 truncated
        # 例：0.032787 和 0.032522 → [(key1, 1.0), (key2, 0.9919)]
        ordered = sorted(
            scores.items(),
            key = lambda  item : (-item[1],str(item[0]))
        )
        if not ordered:
            if trace is not None and resource_type is not None:
                trace.record_rrf_ranking(
                    resource_type,
                    ordered=[],
                    ranked=[],
                    truncated=False,
                    limit=limit,
                )
            return [], False

        max_score = ordered[0][1]
        # 归一化分数
        # 归一化：最高分记 1.0，其余按比例。RRF 原始值都在 0.016 量级，
        # 直接给模型看没有意义，归一化后至少能比较"谁更相关"
        ranked = [
            (
                key,
                round(score / max_score, 6),
            )
            for key, score in ordered[:limit]
        ]
        truncated = len(ordered) > limit
        if trace is not None and resource_type is not None:
            trace.record_rrf_ranking(
                resource_type,
                ordered=ordered,
                ranked=ranked,
                truncated=truncated,
                limit=limit,
            )
        return ranked, truncated


    # 【构建指标响应列表】根据排名后的指标名从内存目录查出完整指标信息并组装响应模型（ranked_metrics 与 context -> SemanticMetricRecallResult 列表）。
    def _build_metric_results(
        self,
        ranked_metrics: list[tuple[str, float]],
        context: RecallContext,
    ) -> list[SemanticMetricRecallResult]:
        """【直接解读】构建指标检索响应。"""
        # 例：ranked_metrics = [("商品销售额", 1.0), ("下单GMV", 0.5252)]
        #     → 两条结果，各自带 description / alias / relevant_columns / rank_score
        results: list[SemanticMetricRecallResult] = []
        for name, rank_score in ranked_metrics:
            metric_info = context.catalog.metrics[name]
            results.append(
                SemanticMetricRecallResult(
                    name=metric_info.name,
                    description=metric_info.description,
                    alias=metric_info.alias,
                    relevant_columns=metric_info.relevant_columns,
                    rank_score=rank_score,
                )
            )
        return results

    # 【构建取值响应列表】将排名后的 (表名, 字段名, 取值) 三元组与得分转换为对外取值响应模型（ranked_values -> SemanticValueRecallResult 列表）。
    @staticmethod
    def _build_value_results(
        ranked_values: list[tuple[ValueKey, float]],
    ) -> list[SemanticValueRecallResult]:
        """【直接解读】构建字段值检索响应。"""
        # 例：ranked_values = [(("dim_user_tag_info","tag_group","品类偏好"), 1.0),
        #                     (("dim_page_info","page_type","类目"), 0.9839)]
        #     → 两条 SemanticValueRecallResult，字段顺序按解包后的 (t_name, c_name, value)
        return [
            SemanticValueRecallResult(
                value=value,
                t_name=t_name,
                c_name=c_name,
                rank_score=rank_score,
            )
            for (t_name, c_name, value), rank_score in ranked_values
        ]