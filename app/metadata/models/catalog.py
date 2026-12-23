"""元数据目录模型。
用途：维护Doris数据仓库的业务语义元数据，给Agent生成SQL提供表、字段、指标、关联关系、样例值、取值索引等信息。
表结构：
  table_info      表元数据
  column_info     字段元数据
  metric_info     业务指标元数据（GMV、下单量这类）
  column_metric   字段<->指标多对多关联中间表
内存模型：
  ValueInfo       纯内存实体，不入库，用于往ES写入字段取值索引
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypedDict

from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.database.base import MetaBase


# 【字段引用字典】使用表名与字段名二元组唯一标识一个字段
# 的结构化字典（t_name 与 c_name -> 可序列化字段引用结构）。
class ColumnReference(TypedDict):
    """字段引用结构：唯一标识一个字段，用【表名+字段名】二元组定位。
    用于表达：指标依赖哪个字段、字段关联哪个维度字段。
    """
    t_name: str
    c_name: str


# 内存中用元组 (表名,字段名) 作为字典key、集合元素，方便判重、分组
type ColumnKey = tuple[str, str]

# 每个字段最多保存N条非空样例值，给大模型检索、理解字段含义使用
COLUMN_EXAMPLE_LIMIT = 10


# 【字段引用转元组键】将字段引用字典转换为可用于哈希判重的内存元组键（ColumnReference 字典 -> (t_name, c_name) 元组）。
def column_reference_key(reference: ColumnReference) -> ColumnKey:
    """将字典格式的字段引用，转为内存可用的元组联合键。
    输入：{"t_name":"xxx","c_name":"yyy"}
    输出：("xxx","yyy")
    """
    return reference["t_name"], reference["c_name"]


# 【元组键转字段引用】将内存中的字段元组键转换回可 JSON 序列化的字典结构（(t_name, c_name) 元组 -> ColumnReference 字典）。
def column_key_reference(key: ColumnKey) -> ColumnReference:
    """将内存元组联合键，转回可序列化的字典结构，用于JSON存储、接口返回。
    输入：("xxx","yyy")
    输出：{"t_name":"xxx","c_name":"yyy"}
    """
    return ColumnReference(t_name=key[0], c_name=key[1])


# 【生成字段资源键】将表名和字段名编码为紧凑无空格的稳定 JSON 字符串，用于 ES 过滤与缓存（t_name 与 c_name -> 稳定资源键字符串）。
def column_resource_key(t_name: str, c_name: str) -> str:
    """生成稳定无歧义的字符串唯一标识，用于ES索引、缓存key。
    固定json格式，不添加空格，保证同一组表名字段名永远输出一样字符串。
    """
    return json.dumps(
        [t_name, c_name],
        ensure_ascii=False,
        separators=(",", ":"),  # 紧凑格式，消除空格带来的key不一致问题
    )


# 【序列化字段样例值】将 Doris 查回的日期、小数等原生值转为可存 JSON 的类型并稳定排序（原始样例值列表 -> 序列化且排序后的 JSON 兼容列表）。
def serialize_column_examples(examples: list[Any]) -> list[Any]:
    """字段样例值序列化：Doris 查回的 Python 原生值 → 可存 JSON 的稳定形态。

    作用：取值索引同步时，样例值要写进 PostgreSQL 的 json 列（examples）
    和 ES 文档。JSON 不认识 date / datetime / Decimal，必须先转成基本
    类型，再统一排序——同一批值无论同步多少次，落库结果一字不差。

    转换规则（逐个值处理）：
        datetime / date → isoformat 字符串
        Decimal         → float
        其余（str / int / bool）→ 原样保留
    排序：sorted(key=str)——所有元素先转字符串再按字典序比较；
    不同类型之间直接比较会抛 TypeError，统一转字符串后任何混排
    列表都能排出稳定顺序。

    数据示例：
        输入 ["华东区", Decimal("128.50"), datetime(2026, 10, 1, 8, 0)]
        序列化 → ["华东区", 128.5, "2026-10-01T08:00:00"]
        排序后 → [128.5, "2026-10-01T08:00:00", "华东区"]
        （按字符串比："128.5" < "2026-10-01…" < "华东区"）
    """
    serialized: list[Any] = []
    for value in examples:
        if isinstance(value, (datetime, date)):
            serialized.append(value.isoformat())
        elif isinstance(value, Decimal):
            serialized.append(float(value))
        else:
            serialized.append(value)
    # key=str：元素先转字符串再比——不同类型也能排序，顺序永远一致
    return sorted(serialized, key=str)


# 【表元数据实体】映射 PostgreSQL 的 table_info 表，存储表角色、逻辑主键、业务描述与增量游标列（ORM 模型 -> 持久化表目录记录）。
class TableInfo(MetaBase):
    """表元数据
    记录Doris表基础信息、表角色（事实表/维度表）、逻辑主键、增量游标配置。
    主键直接使用Doris表名，Doris内表名全局唯一，不需要额外自增代理键。
    """

    __tablename__ = "table_info"

    name: Mapped[str] = mapped_column(String(256), primary_key=True, comment="表名称，和Doris表名完全一致")
    role: Mapped[str] = mapped_column(
        String(256), nullable=False, comment="表角色：fact事实表 / dim维度表"
    )
    primary_key_columns: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, comment="逻辑主键字段列表，读取Doris UNIQUE KEY，支持多字段联合主键"
    )
    description: Mapped[str] = mapped_column(Text, nullable=False, comment="业务含义描述，人工维护的语义说明")
    value_index_cursor_column: Mapped[str | None] = mapped_column(
        String(256),
        nullable=True,
        comment="字段取值索引增量游标列。为空=全量同步取值索引；填写字段名=用该字段做增量拉取",
    )


# 【字段元数据实体】映射 PostgreSQL 的 column_info 表，存储字段类型、样例、别名、外键关联与取值增量水位（ORM 模型 -> 持久化字段目录记录）。
class ColumnInfo(MetaBase):
    """字段元数据
    联合主键：t_name + name（表名+字段名）
    记录字段类型、业务说明、样例值、别名、外键关联、取值索引开关、增量水位。
    """

    __tablename__ = "column_info"
    # 自引用外键：当前字段引用另外一个字段（维度关联）
    # ondelete=SET NULL：被引用的字段元数据删除后，本字段的引用关系置空，不会连带删除本表记录
    __table_args__ = (
        ForeignKeyConstraint(
            ["reference_t_name", "reference_c_name"],
            ["column_info.t_name", "column_info.name"],
            ondelete="SET NULL",
        ),
    )

    t_name: Mapped[str] = mapped_column(
        String(256),
        # 级联删除：table_info表记录删除，该表下所有column_info自动删除
        ForeignKey("table_info.name", ondelete="CASCADE"),
        primary_key=True,
        comment="所属表名称",
    )
    name: Mapped[str] = mapped_column(String(256), primary_key=True, comment="字段名称，Doris原始列名")
    type: Mapped[str] = mapped_column(String(256), nullable=False, comment="Doris字段数据类型，如decimal(18,2)、varchar")
    description: Mapped[str] = mapped_column(Text, nullable=False, comment="字段业务语义说明，给Agent理解用")
    examples: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, comment="字段采样样例值，最多COLUMN_EXAMPLE_LIMIT条，辅助语义理解"
    )
    alias: Mapped[list[str]] = mapped_column(JSON, nullable=False, comment="字段别名，同义词，例如sale_amount别名：下单金额、GMV金额")
    index_values: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        # default=False：Python 层默认值（SQLAlchemy 新增对象、代码里没传这个字段时，Python 实例自动给它赋值 False）
        # server_default=text("false")：数据库层默认值（建表 DDL 带上 DEFAULT false；直接在 PG 数据库手动 insert、或者别的程序插入，不填这一列时，数据库自己填 false）
        # 双重兜底，防止绕过 ORM 操作数据库出现 null，保证这个布尔字段永远不会是空。
        server_default=text("false"),
        comment="是否开启取值索引：开启后同步该字段的distinct值到ES，用于语义检索",
    )
    reference_t_name: Mapped[str | None] = mapped_column(
        String(256), comment="关联维度表名称（外键对应的表）"
    )
    reference_c_name: Mapped[str | None] = mapped_column(
        String(256), comment="关联维度字段名称（外键对应的字段）"
    )
    value_index_cursor_value: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, comment="取值索引增量水位：上次同步成功的游标值，用来下一次增量拉取新数据"
    )

    """
    水位 = 上一次同步任务，成功处理到哪个位置的标记。
    你这个字段：value_index_cursor_value 存的就是这个标记。
    拿你之前的例子：
    这张表 dwd_trade_order_detail_di，增量游标列是 biz_date
    第一次跑增量同步，把 biz_date <= '2026-10-01' 的数据全部采集、写到 ES 取值索引
    同步成功之后，把水位记录下来：{"biz_date": "2026-10-01"} 存入这个 JSONB 字段
    下一次再跑同步：只拉 biz_date > "2026-10-01" 的新数据
    跑完更新水位为最新日期，比如 {"biz_date": "2026-10-02"}
    就像水池水位线：水位线以下 = 已经处理完；水位线以上 = 还没处理的新数据。
    关键点
    水位是进度标记，不是业务数据
    任务成功才更新水位；中途失败，水位不动，下次重跑还从上次位置开始，不会丢数据、不会重复乱刷
    为什么是 dict[str, Any]（JSONB）？
    游标列不一定都是日期：有的表用 id 自增，就是 {"id": 123456}；通用性强，所以做成字典
    如果这个字段是 NULL：代表还没有跑过增量同步，下一次要全量拉取
    和你另外一个字段区分开（很容易混）
    value_index_cursor_column：配置，写死用哪一列当游标（biz_date）
    value_index_cursor_value：水位 / 进度，存这一列上次处理到的值（2026-10-01）
    一句话：
    cursor_column = 用哪一列当标尺；cursor_value = 标尺划到哪了（水位）。
    """


# 【指标元数据实体】映射 PostgreSQL 的 metric_info 表，并在内存中附带关联字段列表 relevant_columns（ORM 模型 -> 持久化指标目录记录）。
class MetricInfo(MetaBase):
    """业务指标元数据
    例如：下单GMV、下单单数、支付金额。
    relevant_columns 不属于PG数据库字段，是内存临时组装字段，查询时通过column_metric关联表填充。
    __allow_unmapped__ 告诉SQLAlchemy不要把relevant_columns当成数据库列映射。
    """

    __tablename__ = "metric_info"
    __allow_unmapped__ = True

    name: Mapped[str] = mapped_column(String(256), primary_key=True, comment="指标唯一名称，如：下单GMV")
    description: Mapped[str] = mapped_column(Text, nullable=False, comment="指标口径说明：计算逻辑、过滤条件、统计范围、是否剔除退款等")
    alias: Mapped[list[str]] = mapped_column(JSON, nullable=False, comment="指标别名，用户口语提问同义词，例如GMV、交易额")
    relevant_columns: list[ColumnReference]

    # 【初始化指标实体】支持在构造 MetricInfo 时一并传入不入库的 relevant_columns 关联字段列表（name/description/alias/relevant_columns -> MetricInfo 实例）。
    def __init__(
        self,
        *,
        name: str,
        description: str,
        alias: list[str],
        relevant_columns: list[ColumnReference] | None = None,
    ) -> None:
        """初始化指标。
        relevant_columns 不入库、不出现在建表里，默认构造函数只认识入库字段，
        传它会直接报 TypeError——所以手写 __init__ 让构造时能带上它。
        值由查询时查 column_metric 关联表回填，供接口返回和 LLM 上下文使用。
        """
        self.name = name
        self.description = description
        self.alias = alias
        self.relevant_columns = relevant_columns or []


# 【字段指标关联表实体】映射 PostgreSQL 的 column_metric 中间表，维护指标与依赖字段的多对多关系（ORM 模型 -> 持久化关联记录）。
class ColumnMetric(MetaBase):
    """字段与指标的多对多中间表
    作用：记录一个指标依赖哪些原始字段。
    主键：t_name + c_name + metric_name
    例：指标【下单GMV】关联 dwd_trade_order_detail_di.sale_amount
    """

    __tablename__ = "column_metric"

    __table_args__ = (
        ForeignKeyConstraint(
            ["t_name", "c_name"],
            ["column_info.t_name", "column_info.name"],
            ondelete="CASCADE",
        ),
    )

    """
    联合外键：(t_name, c_name) 两列一起引用 column_info 的联合主键 (t_name, name)。
    单列外键写在 mapped_column(ForeignKey(...)) 就够；两列一起引用列级写法表达不了，
    必须在 __table_args__ 用 ForeignKeyConstraint 声明。
    ondelete="CASCADE"：column_info 的字段删了，这里的关联记录自动跟着删。
    """

    t_name: Mapped[str] = mapped_column(
        String(256),
        primary_key=True,
        comment="关联字段所在表名",
    )
    c_name: Mapped[str] = mapped_column(
        String(256),
        primary_key=True,
        comment="关联字段名称",
    )
    metric_name: Mapped[str] = mapped_column(
        String(256),
        ForeignKey("metric_info.name", ondelete="CASCADE"),
        primary_key=True,
        comment="指标名称",
    )


# 【字段取值内存实体】不入库的纯内存数据载体，用于包装待写入或检索自 ES 的单个字段枚举值（value/t_name/c_name -> ValueInfo 实例）。
@dataclass
class ValueInfo:
    """纯内存数据载体，不入库。
    用途：取值索引同步任务使用，包装一条字段的枚举值，写入ES取值索引库。
    """
    value: str       # 字段的单个枚举取值
    t_name: str      # 该取值来自哪张表
    c_name: str      # 该取值来自哪个字段