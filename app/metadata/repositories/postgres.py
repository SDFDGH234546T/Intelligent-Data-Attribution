# 文件：app/metadata/repositories/postgres.py
"""PostgreSQL 元数据仓储层
职责：封装 TableInfo / ColumnInfo / MetricInfo / ColumnMetric 四张元数据表读写；
仓储不自行开启事务，事务由上层调用方控制，调用方通过 session.begin() 划定提交/回滚边界。
能力：全量替换元数据目录、主键查询、更新ES增量同步水位、批量加载指标关联字段。
"""

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.metadata import errors as meta_error
from app.metadata.models.catalog import (
    ColumnInfo,
    ColumnMetric,
    ColumnReference,
    MetricInfo,
    TableInfo,
    column_key_reference,
)


# 【PostgreSQL 元数据仓储】封装表、字段、指标及指标关联中间表的异步数据库读写（AsyncSession -> 元数据目录 CRUD 能力）。
class MetaPGRepo:
    """元数据PG仓储：统一管理表、字段、指标、指标-字段关联中间表的CRUD。"""

    # 【初始化 PG 仓储】绑定外部传入的 SQLAlchemy 异步会话对象，事务边界由调用方控制（AsyncSession -> MetaPGRepo 实例）。
    def __init__(self, session: AsyncSession) -> None:
        """绑定一个外部传入的异步会话实例。"""
        self._session = session

    # 【获取异步会话】对外暴露底层 AsyncSession 供上层通过 session.begin() 管理事务（无入参 -> 当前绑定的 AsyncSession）。
    @property
    def session(self) -> AsyncSession:
        """对外暴露会话对象。
        用途：供上层调用方开启事务，写法示例：
        async with repo.session.begin():
            await repo.replace_catalog(...)
        """
        return self._session

    # 【全量替换元数据目录】在外部事务内清空四张旧表并按依赖顺序重写全部表、字段、指标及关联关系，规避循环外键冲突（tables/columns/metrics 列表 -> 全量刷新 PG 目录表）。
    async def replace_catalog(
        self,
        tables: list[TableInfo],
        columns: list[ColumnInfo],
        metrics: list[MetricInfo],
    ) -> None:
        """全量替换整套元数据目录，必须在调用方开启的事务内执行。
        执行步骤：
        1. 按【子表→主表】顺序删除旧数据，规避外键约束报错；删除顺序：ColumnMetric → ColumnInfo → MetricInfo → TableInfo
        2. 批量新增表信息，flush下发SQL，让后续字段可以关联表
        3. 字段存在循环引用，先清空字段引用关系插入，flush后再回填引用
        4. 批量新增指标主记录，flush下发SQL
        5. 遍历指标的relevant_columns，批量生成ColumnMetric中间表关联记录
        """
        # 1. 循环处理四张表的数据（先子表后主表，否则外键拦）
        for mode in (ColumnMetric, ColumnInfo, MetricInfo, TableInfo):
            await self._session.execute(delete(mode))
        # 2. 先写入表，flush下发SQL，拿到数据库状态
        self._session.add_all(tables)
        # flush: 发送SQL,因为要做主键回显!
        await self._session.flush()

        # 3. 处理字段循环外键问题,先把引用关系暂存, 插入时引用字段置为空! [自引用]
        """
        数据库外键约束：插入一条记录的时候，它写的外键值必须已经在被引用的主表里存在，否则直接报错。
        现在场景：A 字段引用 B 字段，B 字段又引用 A 字段（循环引用）。
        你直接插，不管先插 A 还是先插 B，总有一个外键找不到，PG 直接抛外键违规。
        解决方案：先全部插成【外键 = null】，等所有记录都入库成功之后，再 UPDATE 补上外键。
        """
        references = [
            (item,item.reference_t_name,item.reference_c_name) for item in columns
        ]
        # 置空后插入即可解决,避免引用的时候不存在!
        for item in columns:
            item.reference_c_name = None
            item.reference_t_name = None
        # 进行数据批量插入
        self._session.add_all(columns)
        # 关键：先 flush 把"引用列全为 NULL"的行真正插进库，再做回填
        # 否则下面填回去的值会跟着 INSERT 一起发出去，等于没置空
        await self._session.flush()
        # 还原引用字段的数据值，下个 flush 会生成 UPDATE 补上外键
        for item, ref_t_name, ref_c_name in references:
            item.reference_t_name = ref_t_name
            item.reference_c_name = ref_c_name
        # 4. 新增指标主记录
        self._session.add_all(metrics)
        # 刷新 把更新item 和 新增都添加到库中!
        await self._session.flush()

        # 5. 处理指标信息表对应的中间表记录
        self._session.add_all(
            [
                ColumnMetric(
                    metric_name = metric.name,
                    t_name = reference['t_name'],
                    c_name = reference['c_name'],
                )
                for metric in metrics
                for reference in metric.relevant_columns
            ]
        )

        await self._session.flush()

    # 【更新取值索引增量水位】在 ES 取值写入成功后持久化目标字段的最新游标水位到 column_info（t_name/c_name/cursor_value -> 更新 PG 水位记录）。
    async def update_value_index_cursor(
        self,
        t_name: str,
        c_name: str,
        cursor_value: dict[str, object],
    ) -> None:
        """更新字段ES取值索引的增量同步水位，一般在ES写入成功后调用。
        执行步骤：
        1. 根据复合主键（t_name + c_name）定位目标字段记录
        2. 更新 value_index_cursor_value 字段，记录本次同步的游标
        """
        await self._session.execute(
            update(ColumnInfo)
            .where(ColumnInfo.t_name == t_name, ColumnInfo.name == c_name)
            .values(value_index_cursor_value=cursor_value)
        )

        # orm风格
        # # 先查到这条记录
        # # update(ColumnInfo).where(ColumnInfo.t_name == table_key, ColumnInfo.name == col_key)
        # col = await self._session.get(ColumnInfo, (t_name, c_name))
        # if col is None:
        #     raise xxx
        # # 直接修改属性，会话标记为脏
        # col.value_index_cursor_value = cursor_value
        # # 调用flush下发update
        # await self._session.flush()

    # 【查询全部表元数据】按表名升序读取 PG 中的所有 TableInfo 记录（无入参 -> 排序后的 TableInfo 列表）。
    async def list_table_infos(self) -> list[TableInfo]:
        """查询全部表元数据。
        执行步骤：
        1. 构造select查询TableInfo，按表名排序保证结果稳定
        2. 通过scalars获取单模型结果，转为list返回
        """
        result = await self._session.scalars(select(TableInfo).order_by(TableInfo.name))
        return list(result.all())

    # 【查询单张表元数据】按表名主键获取单条 TableInfo，不存在时抛出 MetadataNotFoundError（t_name -> TableInfo 对象）。
    async def get_table_info(self, t_name: str) -> TableInfo:
        """根据表名主键查询单张表元数据。
        执行步骤：
        1. 使用session.get按主键查询
        2. 查询为空时抛出 MetadataNotFoundError
        """
        result = await self._session.get(TableInfo, t_name)
        if result:
            return result
        raise meta_error.MetadataNotFoundError(detail=f"未找到表元数据: {t_name}")

    # 【查询全部字段元数据】按表名和字段名升序读取 PG 中的所有 ColumnInfo 记录（无入参 -> 排序后的 ColumnInfo 列表）。
    async def list_column_infos(self) -> list[ColumnInfo]:
        """查询全部字段元数据。
        执行步骤：
        1. 构造select查询ColumnInfo，按表名、字段名排序保证结果稳定
        2. 通过scalars获取结果，转为list返回
        """
        result = await self._session.scalars(
            select(ColumnInfo).order_by(ColumnInfo.t_name, ColumnInfo.name)
        )
        return list(result.all())

    # 【查询单个字段元数据】按 (t_name, c_name) 复合主键获取单条 ColumnInfo，不存在时抛出 MetadataNotFoundError（t_name 与 c_name -> ColumnInfo 对象）。
    async def get_column_info(self, t_name: str, c_name: str) -> ColumnInfo:
        """根据【表名+字段名】复合主键查询字段元数据。
        执行步骤：
        1. 使用session.get，传入元组 (t_name, c_name) 匹配复合主键
        2. 查询为空时抛出 MetadataNotFoundError
        """
        result = await self._session.get(ColumnInfo, (t_name, c_name))
        if result:
            return result
        raise meta_error.MetadataNotFoundError(
            detail=f"未找到字段元数据: {t_name}.{c_name}"
        )

    # 【查询全部指标元数据】读取全部 MetricInfo 并批量回填其关联字段列表 relevant_columns（无入参 -> 带关联字段的 MetricInfo 列表）。
    async def list_metric_infos(self) -> list[MetricInfo]:
        """查询全部指标主数据，并填充指标依赖的字段关联。
        执行步骤：
        1. 查询MetricInfo主表，按指标名排序
        2. 拿到指标列表后，调用 _load_metric_references 批量加载关联字段
        3. 返回填充好 relevant_columns 的指标列表
        """
        result = await self._session.scalars(
            select(MetricInfo).order_by(MetricInfo.name)
        )
        metric_infos = list(result.all())
        await self._load_metric_references(metric_infos)
        return metric_infos

    # 【批量加载指标关联字段】通过一次 IN 查询拉取所有指标的 ColumnMetric 关系并回填，消除 N+1 查询（metric_infos 列表 -> 原地填充各指标的 relevant_columns）。
    async def _load_metric_references(self, metric_infos: list[MetricInfo]) -> None:
        """批量加载指标与字段的关联关系，解决N+1查询问题。
        执行步骤：
        1. 构建字典，key为指标名，value存放该指标的关联字段列表
        2. 一次性in查询ColumnMetric，批量拿到所有目标指标的关联记录
        3. 遍历查询结果，按指标名分组存入字典
        4. 遍历指标列表，把分组后的关联数据回填到 metric.relevant_columns
        """
        references_by_metric: dict[str, list[ColumnReference]] = {
            metric_info.name: [] for metric_info in metric_infos
        }
        if not references_by_metric:
            return

        # in_批量查询：一次SQL查出所有目标指标的关联记录，减少数据库交互次数
        result = await self._session.scalars(
            select(ColumnMetric)
            .where(ColumnMetric.metric_name.in_(references_by_metric))
            .order_by(
                ColumnMetric.metric_name,
                ColumnMetric.t_name,
                ColumnMetric.c_name,
            )
        )
        # 遍历查询结果，按指标名分组
        for relation in result:
            references_by_metric[relation.metric_name].append(
                column_key_reference((relation.t_name, relation.c_name))
            )
        # 把分组后的字段引用回填到指标对象的relevant_columns属性
        for metric_info in metric_infos:
            metric_info.relevant_columns = references_by_metric[metric_info.name]