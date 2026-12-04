![alt text](思维导图.svg)# Day 05：身份权限完善与元数据提供方案 — 核心知识与源码精讲

> 原笔记参考：[day05_身份权限完善和元数据提供方案.txt](./day05_身份权限完善和元数据提供方案.txt)

## 核心结论：本课要掌握的 3 件事

这一天完成了**身份权限模块的工程收尾**，并正式开启**元数据模块（Text2SQL 的语义大脑）**：

1. **FastAPI 应用级装配与生命周期管理**：理解 `lifespan` + `AsyncExitStack` 如何托管 14 个全局单例的创建与释放，以及两级 `Depends` 注入链路。
2. **元数据架构的“四连问”（本周核心）**：能清晰回答元数据**如何提供、如何存储、如何更新、如何查询**。
3. **PG + Doris 双持久层工程技巧**：掌握多表外键依赖下的全量替换顺序、自引用循环外键破解，以及通过 `information_schema` 读取 Doris 表结构。

---

## 一、身份权限收尾：资源装配与 Web 层启动链路（3.9 ~ 3.11）

```mermaid
flowchart LR
    M["main.py<br/>组装中间件/异常/路由"] --> R["app/runtime.py<br/>lifespan + AsyncExitStack<br/>初始化 14 个全局资源"]
    R --> S["app.state.resources<br/>(WebResources 单例)"]
    S --> D1["app/dependencies.py<br/>WebResourcesDep"]
    D1 --> D2["app/identity/api/dependencies.py<br/>IdentityServiceDep / CurrentUserDep"]
    D2 --> RT["app/identity/api/router.py<br/>GET /api/v1/users"]
```

### 1. 防资源泄漏的 `AsyncExitStack`（`app/runtime.py`）
* 每构造一个客户端或连接池（PG 3 库 / Doris 注册表 / Embedding / ES / Checkpointer / Sandbox / AgentManager 等），**立刻**调用 `stack.push_async_callback(xxx.close)` 注册清理动作。
* **核心价值**：
  * 退出时严格按 **后进先出（LIFO）** 顺序关闭（如先关上层任务与 Agent，再关底层数据库连接池）。
  * 启动中途任一资源初始化失败，前面已建好的资源也会自动关闭，绝不泄漏连接。

### 2. `main.py` 固定装配顺序
1. `setup_logger()`：日志最先就位，确保后续装配报错可见。
2. `FastAPI(lifespan=lifespan, responses=_ERROR_RESPONSES)`：挂载生命周期钩子，并将 422 与默认错误响应统一声明为 RFC 9457 `ProblemDetails`。
3. `_register_middlewares(app)`：`add_middleware` 后注册的包在最外层，实际执行栈为 `CORS(trace(router))`，浏览器 OPTIONS 预检被 CORS 拦下，不污染 trace 日志。
4. `register_exception_handlers(app)`：注册全局异常处理器（必须在路由前）。
5. `_register_routes(app)`：通过 `app.include_router(users_router, prefix="/api/v1/users")` 挂载带公共前缀的子路由。

### 3. 响应对象转换的 3 种写法对比
| 方案 | 写法 | 前提与优缺点 |
| :--- | :--- | :--- |
| **手动构造** | `UserResponse(id=u.id, ...)` | 无需特殊配置，但字段多时冗长易漏。 |
| **显式校验（推荐/项目采用）** | `[UserResponse.model_validate(u) for u in users]` | 需配 `ConfigDict(from_attributes=True)`；类型检查清晰，显式可控。 |
| **框架自动转换** | `@router.get("", response_model=list[UserResponse])` + `return users` | 同样需配 `from_attributes=True`；代码最简，但静态类型检查不如方案二直观。 |

---

## 二、核心架构：元数据提供方案“四连问”（5.1）

> **痛点**：大模型会写 SQL 语法，但不知道公司数仓里有哪些表、字段叫什么、多表如何 JOIN、公司私有业务口径（如“新增 SPU 数”）怎么算、用户口语“北京地区”在库里存的是什么枚举值。

### 1. 元数据如何提供？（5 类信息 + 双源拼装）
日常只需维护一份 `conf/meta_config.yaml`，其余交给脚本从 Doris 自动抓取：
* **表信息**（YAML）：表名、表角色（`dim` 维表被引用 vs `fact` 事实表存业务流水）、业务描述、增量水位列 `value_index_cursor_column`（如 `dw_update_time`）。
* **列信息**（YAML + Doris）：YAML 维护列名、描述、别名、`index_values` 开关；Doris 自动补齐真实数据类型和样例值（最多 `COLUMN_EXAMPLE_LIMIT = 10` 条）。
* **关联信息**（YAML）：通过 `reference_t_name` + `reference_c_name` 声明外键指向的维表与维列，辅助模型写对多表 `JOIN`。
* **公司私有口径**（YAML）：通用常识由大模型自身理解；公司专属口径（名称、公式描述、同义别名、`relevant_columns` 依赖字段）配置在 YAML 中。
* **枚举值信息**（Doris）：YAML 中标记 `index_values: true` 的条件筛选列，从 Doris 拉取去重取值写入索引，将用户口语对齐到真实枚举值。

### 2. 元数据如何存储？（PG 真相源 + ES 检索引擎）

```mermaid
flowchart LR
    Y["meta_config.yaml<br/>(语义/关联/口径)"] --> PG["PostgreSQL meta 库<br/>4张表: 唯一真相源 & 白名单"]
    D["Apache Doris<br/>(真实类型/样例/去重值)"] --> PG
    PG -- "全量同步 (表/列/口径)" --> ES["Elasticsearch<br/>3个索引: 全文 + 1024维向量"]
    D -- "全量 / 增量同步 (枚举值)" --> ES
    PG -. "在线召回提供资源白名单" .-> ES
    ES --> LLM["召回: 表名/列名/JOIN/口径/参考值<br/>输入大模型生成 SQL"]
```

* **PostgreSQL `meta` 库（4 张表）**：唯一真相源（SSOT），强一致事务保障，记录目录、外键关系与增量同步水位。
* **Elasticsearch（3 个索引）**：
  * `data-agent-column`：字段全文 + 向量语义索引
  * `data-agent-metric`：指标全文 + 向量语义索引
  * `data-agent-value`：字段去重取值全文索引（UUID5 确定性 ID，幂等覆盖）

### 3. 元数据如何更新？（全量 vs 增量）
* **全量更新**：`YAML + Doris` → 单事务替换 PG 4 张表 → 重建 ES 3 个索引（适用于表结构、字段说明或指标口径变更）。
* **增量更新（仅同步枚举值）**：只针对配置了 `index_values: true` 且表配有水位列 `value_index_cursor_column` 的字段，读取 PG 记录的上次水位 `value_index_cursor_value`，按 `>= 水位` 从 Doris 增量拉取新值写入 ES，再推进 PG 水位。
* **并发互斥**：全量与增量导入共用 Redis DB 4 的分布式租约锁，防止同时修改目录和索引。

### 4. 元数据如何查询？（在线召回）
1. 从 PostgreSQL `meta` 库读取完整目录，构建当前合法资源的**白名单集合**。
2. 带白名单（`terms` 过滤）查询 Elasticsearch，做**全文关键词 + 向量语义混合召回**，自动排除已下线或陈旧脏索引。
3. 将召回的表、字段、关联路径、口径和参考枚举值拼装为上下文，交给 Explorer Agent 生成 SQL。

---

## 三、元数据持久层工程细节（5.2 ~ 5.4）

### 1. ORM 与内存模型（`app/metadata/models/catalog.py`）
* **4 张 PG 表**：
  * `TableInfo`（`table_info`）：Doris 表名直接做主键，存 `role`、`primary_key_columns`（JSON）、`value_index_cursor_column`。
  * `ColumnInfo`（`column_info`）：`(t_name, name)` 联合主键，带**自引用外键**（指向维表的 `(t_name, name)`）及 `value_index_cursor_value`（JSONB 水位）。
  * `MetricInfo`（`metric_info`）：指标名称、口径说明、`alias`（JSON）。
  * `ColumnMetric`（`column_metric`）：字段 ↔ 指标的多对多关联中间表。
* **1 个纯内存模型**：`ValueInfo`，不落 PG 库，专用于向 ES 写入字段取值。
* **样例值稳定序列化**（`serialize_column_examples`）：`date/datetime` → `isoformat()`，`Decimal` → `float`，再统一 `sorted(key=str)` 排序，确保重复同步结果完全幂等。

### 2. PG 元数据仓储的 3 个关键技巧（`app/metadata/repositories/postgres.py`）
1. **事务边界由上层控制**：`MetaPGRepo` 不自行提交事务，调用方通过 `async with repo.session.begin():` 统一划定提交与回滚边界。
2. **全量删除必须“先子表、后主表”**：按 `ColumnMetric → ColumnInfo → MetricInfo → TableInfo` 顺序删除，否则触发外键约束报错。
3. **破解自引用循环外键**：插入 `ColumnInfo` 时，如果目标维表字段尚未落库会触发外键错误；标准做法是**先清空引用字段批量插入并 `flush()`，再统一回填引用关系**。

### 3. Doris 源仓储（`app/metadata/repositories/source_doris.py`）
* 只读不写，使用 SQLAlchemy Core 的 `AsyncConnection` + `text()` 原生 SQL。
* 通过 MySQL 协议标准视图 `information_schema.tables` 与 `information_schema.columns`：
  * 校验表是否存在；
  * 过滤 `column_key = 'UNI'` 按 `ordinal_position` 提取 Doris `UNIQUE KEY` 作为逻辑主键；
  * 读取列数据类型、非空样例值及去重枚举值。

---

## 四、自检题（巩固 Day 05）

### 问题 1（生命周期与资源安全）
在 `app/runtime.py` 中，为什么要每 `new` 一个资源就立刻 `stack.push_async_callback(close)`，而不是等 14 个资源全创建完再统一注册清理？

<details>
<summary>点击查看参考思路</summary>

* 如果创建到第 6 个资源（例如 ES 连接或 Checkpoint 池）时抛出异常，前 5 个已经创建好的数据库连接池如果不提前入栈，就不会被关闭，导致连接/文件句柄泄漏。
* 边创建边压栈还能保证关闭顺序严格按 **后进先出（LIFO）** 执行：依赖底层连接的上层服务先停，底层连接池最后关。
</details>

### 问题 2（元数据双存设计）
既然 Elasticsearch 已经存了字段、指标和枚举值索引，为什么在线召回时还要先查一次 PostgreSQL `meta` 库做白名单过滤？

<details>
<summary>点击查看参考思路</summary>

* PG 与 ES 之间没有跨系统分布式事务：如果全量替换目录时 PG 成功而 ES 清理失败（或并发重建中途），ES 里可能残留旧表、已删除字段的脏文档。
* PG `meta` 库是唯一真相源（SSOT），在线召回时先查 PG 生成资源键白名单（`terms` 过滤），既能彻底屏蔽陈旧索引，也能拿到完整的表间关联与结构信息来拼装上下文。
</details>

### 问题 3（关系型数据库外键处理）
`MetaPGRepo.replace_catalog` 为什么删除时必须按 `ColumnMetric → ColumnInfo → MetricInfo → TableInfo` 顺序，插入 `ColumnInfo` 时还要分两步（先置空引用再回填）？

<details>
<summary>点击查看参考思路</summary>

* **删除顺序**：`ColumnMetric` 外键引用 `ColumnInfo` 和 `MetricInfo`，`ColumnInfo` 外键引用 `TableInfo`。必须先删子表再删主表，否则数据库外键约束会直接报错拒绝删除。
* **两步插入**：`ColumnInfo` 存在自引用外键（事实表列引用维表列，甚至可能相互引用），批量插入时被引用的目标列可能尚未 `flush` 到数据库；先将引用字段置 `None` 全部插入并 `flush()`，保证所有目标主键已存在，再回填引用字段即可完美规避外键冲突。
</details>
