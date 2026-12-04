# Day 04：项目搭建与身份权限设计 — 核心知识与源码精讲

> 原笔记参考：[day04_项目搭建和身份权限设计.txt](./day04_项目搭建和身份权限设计.txt)

## 核心结论：本课要掌握的 4 件事

这一天的核心不是“把代码跑起来”，而是建立**企业级 AI 应用后端的工程骨架与安全底线**：

1. **工程规范**：用 `uv` + 标准 Git 工作流管理项目，掌握大文件与忽略文件踩坑后的补救命令。
2. **公共层设计（`app/shared`）**：理解配置校验、三类客户端分层、统一错误协议、协程上下文日志为何这样封装。
3. **Agent SQL 权限架构（核心重点）**：掌握 **RBAC 解耦** + **SQL 安全执行三道闸门**，以及生产级优化方向（面试高频）。
4. **FastAPI 标准分层开发**：跑通 `Router → Dependency → Service → Repository → Model` 链路，分清 **ORM / Dataclass / Pydantic Schema** 三种模型的职责边界。

---

## 一、工程搭建与 Git 规范（避坑要点）

### 1. 依赖管理
* 使用 `uv sync` 同步项目依赖（对应 `pyproject.toml` 与 `uv.lock`），保证团队环境一致。

### 2. Git 提交规范（Conventional Commits）
用标准前缀区分提交意图，便于回溯与生成 Changelog：
* `feat`：新增业务功能
* `fix`：修复 bug
* `docs`：仅修改文档或注释
* `style`：代码格式调整，不改逻辑
* `refactor`：重构，行为不变
* `perf`：性能优化
* `test`：新增或修改测试
* `build` / `ci`：构建脚本、依赖版本、流水线配置
* `chore`：脚手架、项目初始化、配置文件、杂项维护（如 `chore: 项目搭建和初始化`）
* `revert`：回滚历史提交

### 3. 大文件与 `.gitignore` 急救命令
* **Gitee 免费版不支持 Git LFS**：`git init` 后先执行：
  ```bash
  git lfs uninstall --local
  ```
  并在 `.gitignore` 中忽略 `dbmock/` 等大数据目录。
* **文件已被 Git 追踪后才想忽略**（只移出暂存/追踪区，不删本地文件）：
  ```bash
  git rm --cached <文件名>
  git rm -r --cached <文件夹名>
  ```
  随后补写 `.gitignore` 并重新 `commit`。

---

## 二、公共基础设施 `app/shared/` 设计精讲

| 模块 | 项目源码路径 | 核心设计机制与知识点 |
| :--- | :--- | :--- |
| **配置加载** | `app/shared/config/app_config.py` | **三段式加载**：`dotenv` 加载 `.env` → `OmegaConf` 解析 YAML 中的 `${ENV_VAR}` 占位符 → `Pydantic BaseModel` 做强类型校验。<br>亮点：`ConfigDict(extra="forbid")` 防止配置键名拼写错误悄悄放行；`SecretStr` 防止密码/API Key 被误打印到日志。 |
| **三类客户端** | `app/shared/clients/` | **Embedding**：需牢记向量维度（如 `1024`），必须与 Elasticsearch 索引维度严格一致。<br>**PostgreSQL**：存系统自身结构化业务数据，表结构固定，使用 ORM + `AsyncSession`。<br>**Doris**：数仓分析库，SQL 由 Agent 动态生成，不建业务 ORM 实体；通过 `DorisQueryClientRegistry` **按角色缓存专属连接池**。 |
| **统一异常协议** | `app/shared/errors/base.py`<br>`app/shared/errors/exc_handlers.py` | 遵循 **RFC 9457 Problem Details** 标准（5 个核心字段：`type`、`title`、`status`、`detail`、`instance`）。<br>全局处理器把业务异常 `ProblemError`、422 参数校验异常统一转为 `application/problem+json`；日志按状态码分级：**5xx 打 `error` 完整堆栈，4xx 只打 `warning`**。 |
| **上下文与日志** | `app/shared/observability/context.py`<br>`app/shared/observability/log.py` | **`ContextVar`（协程本地变量）**：类比“北京托运、深圳取行李”。在请求入口写入 `user_id` / `request_id` / `trace_id`，后续任意深层函数及 `Loguru` 格式化器都能直接读取，省去层层参数透传，且并发协程间天然隔离。<br>**`Loguru`**：在 FastAPI 启动初始化时配置控制台与文件 JSON 格式，业务代码直接调用 `logger` 即可自动带上上下文。 |
| **多库 ORM 基类** | `app/shared/database/base.py` | 定义 `AuthBase`、`MetaBase`、`AssistantBase` 三个 `DeclarativeBase`，分别隔离认证库、元数据库、助手运行库的 ORM 元数据。 |
| **Windows 异步兼容** | `app/shared/async_runtime.py` | Windows 下 Psycopg 异步驱动不兼容默认的 `ProactorEventLoop`，通过 `create_event_loop()` 在 `win32` 下强制使用 `asyncio.SelectorEventLoop()`。 |

---

## 三、核心架构：Agent 的身份与 SQL 权限控制

### 1. 为什么用 RBAC（基于角色的访问控制）？
* **核心思想**：人没有直接权限，人只有角色，角色才有权限（`账号 — 角色 — 权限`）。
* **在项目中的落地**（参考 `scripts/bootstrap_users.py`）：
  * `users` 表：存系统用户（`admin` / `growth` / `supply_chain`）及其绑定的 `doris_role_name`。
  * `doris_query_identities` 表：存每个角色对应的 Doris 专属查询账号（如 `dataagent_growth_query`）和加密后的密码密文。
  * Doris 数据库：实际的表级查询权限授予在对应的 Doris 角色/查询账号上。
* **解耦价值**：
  * 公司来新人 → 只需往 `users` 加记录并绑定角色。
  * 公司新增部门或调整表权限 → 只需维护 `doris_query_identities` 与 Doris 角色权限，无需逐个修改用户。

### 2. 安全执行 SQL 的“三道闸门”

```mermaid
flowchart LR
    A["Agent 生成 SQL"] --> B["第一道: SQL 语法与只读校验<br/>(app/query/services/guard.py)"]
    B -- "语法错 / 非只读" --> A2["打回给 Agent<br/>允许反思重写"]
    B -- "校验通过" --> C["第二道: 身份解析与凭据解密<br/>(app/identity 模块)"]
    C --> D["第三道: 角色专属账号执行 SQL<br/>(Doris 原生权限拦截)"]
    D -- "越权 (错误码 1142)" --> E["如实反馈给 Agent 与用户<br/>禁止静默绕过"]
    D -- "执行成功" --> F["流式落盘 CSV 写入沙箱"]
```

* **越界处理策略（确定性安全底线）**：
  * **第一道失败（语法错误/非只读）**：属于模型生成失误，**给机会**，把错误信息返回给 Agent 让其修正。
  * **第三道失败（权限不足，Doris 报 1142）**：属于业务越权，**绝不给重试绕过空间**，必须在工具返回值与 Prompt 中明确约束，将无权限信息如实返回给前端和用户。

### 3. 架构演进与面试加分项（4 个优化方向）
1. **权限粒度细化**：当前控制到表级；生产可结合 Doris 列权限/视图下沉到**列级（甚至行级）**。
2. **共用角色审计溯源**：多人共用同一个角色（如 `dataagent_growth`），日志必须同时记录 `user_id` + `role_name`，保证每次查询都能追溯到具体个人。
3. **失败前置化**：当前执行 SQL 时才由 Doris 报 1142 发现越权；可缓存“角色 ↔ 可查表清单”，在送库前做一次静态表名校验，减少无效连接开销。
4. **认证与凭据安全升级**：当前开发阶段通过 `X-User-ID` 请求头选人、静态密文存密码；生产需升级为 JWT/OAuth Token 鉴权，并支持数据库查询账号密码定时轮换。

---

## 四、FastAPI 分层与身份模块源码走读

以 `GET /api/v1/users` 与查询凭据解析为例，梳理 `app/identity/` 的标准分层：

### 1. 三类模型严格分离（高频易混点）

| 模型类型 | 项目代码 | 职责与特点 |
| :--- | :--- | :--- |
| **ORM 表模型** | `app/identity/models/account.py` (`User`)<br>`app/identity/models/doris.py` (`DorisQueryIdentity`) | 映射 PostgreSQL 表结构；`encrypted_password` 存密文（落库形态）。 |
| **接口响应模型** | `app/identity/api/schemas.py` (`UserResponse`) | 继承 Pydantic `BaseModel`，配置 `from_attributes=True`，精确控制接口对外暴露的字段，防止敏感字段泄漏。 |
| **内存业务对象** | `app/identity/models/doris.py` (`ResolvedQueryPrincipal`) | 解密后的“查询通行证”（只活在内存，不落库）。<br>工程细节：`frozen=True`（不可变防篡改）、`slots=True`（省内存防动态挂属性）、`password: str = field(repr=False)`（打印日志时不带出明文密码）。 |

### 2. 四层调用链路
1. **Router 层**（`app/identity/api/router.py`）：声明路由与 `response_model=list[UserResponse]`，调用 Service，将 ORM 对象转为 Schema 返回。
2. **Dependency 层**（`app/identity/api/dependencies.py`）：
   * `get_identity_service`：通过 `async with resources.auth.session() as session: yield ...` 托管数据库会话生命周期；同一次请求内 FastAPI 自动缓存依赖，只开一次会话。
   * `_get_current_user`：从请求头读取 `X-User-ID`。`Header(alias="X-User-ID", gt=0)` 把 `<= 0` 的非法值挡在参数校验层（返回 422）；未传请求头则在函数体抛 401 `UserSelectionRequiredError`。
3. **Service 层**（`app/identity/services/identity.py` & `credential.py`）：
   * 编排业务逻辑（`list_users`、`get_user_or_raise`、`get_query_principal`）。
   * `DorisCredentialCipher` 使用 `cryptography.fernet.Fernet` 做对称加解密。**编码规则**：Fernet 只处理 `bytes`——明文密码（可能含中文）用 `utf-8` 互转；Fernet 密钥与 Base64 密文仅含 ASCII，用 `ascii` 互转。
4. **Repository 层**（`app/identity/repositories/identity.py`）：只负责纯 SQLAlchemy 异步查询（`select(...)`），不掺杂业务异常判断。

---

## 五、自检题（检验掌握程度）

### 问题 1（FastAPI 校验与分层）
在 `app/identity/api/dependencies.py` 中，如果前端分别传入 `X-User-ID: -1` 和 `X-User-ID: 999`（数据库不存在），会分别返回什么 HTTP 状态码？为什么不在同一个地方处理？

<details>
<summary>点击查看参考思路</summary>

* `X-User-ID: -1`：触发 `Header(gt=0)` 参数校验失败，由 FastAPI 拦截并经全局异常处理器返回 **422 Unprocessable Entity**（格式/边界非法）。
* `X-User-ID: 999`：通过了格式校验，进入 `IdentityService.get_user_or_raise(999)` 查库未找到，抛出 `UserSelectionRequiredError`，返回 **401 Unauthorized**（业务身份无效，提示前端重新选人）。
* **分层原因**：语法/格式校验留在 API 边界层；涉及查库和业务语义的校验收口到 Service 层，确保路由依赖和后台凭据解析都能复用同一套“认人”逻辑。
</details>

### 问题 2（安全编码细节）
`ResolvedQueryPrincipal` 为什么要加 `@dataclass(frozen=True, slots=True)` 以及 `password: str = field(repr=False)`？如果不加可能引发什么问题？

<details>
<summary>点击查看参考思路</summary>

* `frozen=True`：保证凭据一旦解析完成就不可变，避免在多层传递过程中被意外覆盖或篡改 `role_name` / `query_user`。
* `slots=True`：禁止运行时动态挂载未定义属性，降低内存开销。
* `repr=False`：防止调试打印、异常堆栈或日志序列化对象时把 Doris **明文密码**泄露到日志系统中。
</details>

### 问题 3（Agent 架构面试题）
如果面试官问：“你们 Agent 查数怎么保证不越权？只靠 Prompt 告诉大模型‘你只能查这 15 张表’行不行？”你会怎么回答？

<details>
<summary>点击查看参考思路</summary>

* **绝对不行**。Prompt 属于概率性软约束，大模型存在幻觉或被提示词注入（Prompt Injection）绕过的风险，权限控制必须做到**确定性代码与数据库级兜底**。
* **正确做法（三道闸门）**：
  1. **SQL 静态校验**：拦截写操作与语法错误（语法错允许 Agent 重试）。
  2. **RBAC 身份映射**：通过登录态解析用户对应的角色及加密存储的 Doris 专属查询账号，解密后仅在内存中短暂使用。
  3. **数据库原生权限底线**：用角色专属 Doris 账号执行查询，越权由 Doris 引擎直接抛出 `1142` 拒绝，并将无权限结果如实反馈给用户，绝不绕过。
</details>
