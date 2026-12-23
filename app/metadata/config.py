# 文件：app/metadata/config.py
"""元数据导入配置模型。
用于校验 meta_config.yaml 整体结构，导入时由 MetaConfig.model_validate 加载解析；
开启 extra="forbid"，YAML 出现未定义键直接报错，防止配置写错静默忽略。
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# 名称约束：自动去除首尾空白，长度1~256
# 复用场景：表名、字段名、指标唯一标识名（代码侧英文标识）
MetadataName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]
# 描述文本：自动去首尾空白，用于业务说明、向量语义检索
MetadataDescription = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
# 别名：业务口语名称，用于前端展示、Agent语义召回、模糊检索
MetadataAlias = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]


# 【元数据配置模型基类】为所有元数据 YAML 配置模型提供禁止未知字段的严格校验基类（YAML 子节点字典 -> 严格校验后的配置模型）。
class MetaConfigModel(BaseModel):
    """元数据配置模型基类。
    所有YAML子节点模型都继承它；
    extra="forbid"：YAML里写了模型不存在的key，直接抛出校验异常，杜绝拼写错误。
    """
    model_config = ConfigDict(extra="forbid")


# 【字段引用配置】通过表名和字段名唯一定位指标依赖的原始字段（t_name 与 c_name -> 指标关联字段引用配置）。
class ColumnReferenceConfig(MetaConfigModel):
    """字段引用配置
    作用：唯一定位一个字段，由【表名+字段名】联合确定；
    使用位置：MetricConfig.relevant_columns，用来记录指标依赖哪些原始字段；
    导入脚本会基于这个列表，自动生成中间表 ColumnMetric 的关联记录。
    """
    t_name: MetadataName
    c_name: MetadataName


# 【字段配置】定义单个字段的业务描述、别名、取值索引开关与外键引用规则（YAML 字段节点 -> 校验通过的字段配置对象）。
class ColumnConfig(MetaConfigModel):
    """字段元数据配置
    对应一张表下面的单个字段，存入 ColumnInfo 实体。
    """
    name: MetadataName
    description: MetadataDescription
    alias: list[MetadataAlias] = Field(default_factory=list, max_length=100)
    # 是否构建该字段枚举值索引：true=同步去重值到ES，用于下拉枚举、取值过滤
    index_values: bool
    # 外键关联-目标表名：用于维度关联解析，如 fact表date_key关联dim_date.date_key
    reference_t_name: MetadataName | None = None
    # 外键关联-目标字段名
    reference_c_name: MetadataName | None = None

    # 【校验外键引用】校验外键引用表名和字段名必须成对提供或同时为空（当前 ColumnConfig 实例 -> 通过则返回自身，否则抛 ValueError）。
    @model_validator(mode="after")
    def validate_reference(self) -> "ColumnConfig":
        """校验外键成对规则：引用表、引用字段必须同时填写，或者同时为空。
        只填其中一个属于非法配置，直接拦截。
        """
        if (self.reference_t_name is None) != (self.reference_c_name is None):
            raise ValueError("引用表名和引用字段名必须同时提供")
        return self


# 【表配置】定义 Doris 业务表的角色、描述、取值增量游标列及其下属字段清单（YAML 表节点 -> 校验通过的表配置对象）。
class TableConfig(MetaConfigModel):
    """表元数据配置
    对应 Doris 里的一张业务表，导入后存入 TableInfo 实体。
    """
    name: MetadataName
    # 表类型：fact事实表（度量、明细数据） / dim维度表（属性描述、维表）
    role: Literal["fact", "dim"]
    description: MetadataDescription
    # 枚举值同步增量游标字段：一般是日期/自增ID；null=该表不做取值增量同步
    value_index_cursor_column: MetadataName | None = None
    # 该表下属全部字段列表
    columns: list[ColumnConfig] = Field(default_factory=list)


# 【指标配置】定义业务指标的名称、口径描述、别名及依赖字段列表（YAML 指标节点 -> 校验通过的指标配置对象）。
class MetricConfig(MetaConfigModel):
    """指标元数据配置
    对应业务指标，导入存入 MetricInfo；
    relevant_columns 是生成 ColumnMetric 多对多关联中间表的数据源。
    """
    name: MetadataName
    description: MetadataDescription
    # 指标依赖的原始字段集合：告诉Agent计算这个指标需要哪些表、哪些字段
    relevant_columns: list[ColumnReferenceConfig] = Field(
        default_factory=list,
        max_length=100,
    )
    # 指标业务别名列表，支持多个口语名称，用于语义检索
    alias: list[MetadataAlias] = Field(default_factory=list, max_length=100)


# 【元数据总配置】对应 meta_config.yaml 根节点，汇总所有表与指标元数据配置（完整 YAML 字典 -> 顶层 MetaConfig 对象）。
class MetaConfig(MetaConfigModel):
    """YAML根节点总配置
    整个meta_config.yaml的顶层结构，一次性加载所有表、指标元数据。
    """
    tables: list[TableConfig] = Field(default_factory=list)
    metrics: list[MetricConfig] = Field(default_factory=list)