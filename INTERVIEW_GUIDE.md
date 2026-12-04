# 「智数归因（DataAgent）」问数与归因分析项目面试复习指南

> **适用对象**：准备后端 / AI 应用开发 / Agent 工程方向校招或实习面试的应届生/学生  
> **代码溯源基准**：当前工作区 `dataagent-mini` 源码（所有文件路径、类名、函数名、参数均已逐行核实，零编造）  
> **项目定位**：面向电商数仓（Apache Doris `ecommerce`）的**智能问数与归因分析 Multi-Agent 平台**，服务管理员、增长运营、供应链等内部业务角色，覆盖“自然语言问数 → 口径检索 → 受控只读取数 → Python 沙箱统计归因 → 独立复算审查 → 自包含 HTML 报告交付”全链路。

---

## 第一部分：项目全局画像与 2 分钟口述稿

### 1. 一句话定位
面向电商数仓的**智能问数与归因分析平台**，通过**多智能体协作 + 混合语义召回 + 受控只读 SQL + Docker 安全沙箱**，解决业务人员“查数门槛高、指标口径不统一、异常波动归因与报告产出周期长，且直接开放数仓存在越权与注入风险”的核心痛点。

### 2. 2 分钟标准项目介绍（可直接背诵，约 380 字）

> **【业务背景】**  
> 在电商运营分析中，增长和供应链团队经常需要查 GMV、转化率或对指标异常波动做多维归因。但底层 Apache Doris 数仓表多、指标口径复杂，业务方不会写 SQL，数据团队又疲于应付临时取数和手工画图，同时还不能把全库权限直接放给所有人。所以我做了「智数归因（DataAgent）」这个智能问数与归因分析平台。
>
> **【整体架构】**  
> 系统采用前后端分离架构：前端用 React + TypeScript 通过 SSE 接收流式思考、子任务状态与图表报告；后端基于 FastAPI 和 LangGraph / DeepAgents，设计了 **Planner + Explorer + Analyst + Reviewer** 四角色多智能体协同；数据层结合 PostgreSQL（身份/元数据/Checkpoint）、Elasticsearch（元数据混合检索）、Redis（分布式租约锁）和 Doris 数仓，并用独立 Docker 容器做 Python 分析沙箱。
>
> **【核心工作与技术难点】**  
> 我重点攻克了四个工程难点：第一，基于 ES 全文 BM25 + BGE-M3 向量做 RRF 混合召回，并自动补齐一层外键和主键，解决 LLM 幻觉和上下文爆炸；第二，用 `sqlglot` AST 校验 + 角色级加密凭据隔离 + 服务端流式游标落盘 CSV，实现安全取数且防 OOM；第三，封装禁网、只读根文件系统的 Docker 沙箱容器池，按用户复用、按会话隔离；第四，将 Agent 后台 Run 与 SSE 连接解耦，配合 512 条/2MB 滑动重放窗口和 15 秒心跳，支持断线重连和断点续传。
>
> **【最终效果】**  
> 最终实现从自然语言提问到元数据检索、安全取数、Python 归因复算再到自包含 HTML 分析报告的端到端闭环，且通过角色隔离实现了管理/增长/供应链三类账号的数据权限管控。

### 3. 技术栈全景表（含选型理由）

| 层级 | 技术/组件 | 项目中实际用途与代码位置 | 为什么选它而不是替代品（一句话选型理由） |
| :--- | :--- | :--- | :--- |
| **Web 接入层** | FastAPI + Uvicorn | 异步 REST & SSE 流式接口（`main.py`, `app/assistant/api/chat.py`） | 原生支持 `async/await` 与 `StreamingResponse`，契合 LLM/IO 密集型长连接，且自动生成 OpenAPI 契约供前端生成类型（`scripts/development/generate_openapi_types.py`） |
| **前端框架** | React 19 + TypeScript + Zustand + Vite + Tailwind CSS | 聊天 UI、SSE 流式渲染、HTML 报告预览（`web/package.json`, `web/src/features/chat/`） | Zustand 比 Redux 更轻量无样板，适合高频增量更新的 SSE 聊天状态；Vite 开发热更新快 |
| **多智能体编排** | LangGraph 1.0 + DeepAgents 0.7 + LangChain 1.2 | Planner 编排、三专家子图、Checkpoint 持久化、中间件拦截（`app/assistant/agents/manager.py`） | LangGraph 原生提供 `AsyncPostgresSaver` 检查点与 `updates/custom/messages` 多通道流式输出，支持真正的断点续传；DeepAgents 封装了 `task` 委派与虚拟文件系统抽象 |
| **大语言模型** | DeepSeek (`deepseek-flash`) + OpenAI 兼容协议 | 推理、规划、SQL 生成、代码编写（`conf/app_config.yaml`, `app/assistant/agents/model_factory.py`） | 性价比高且代码/SQL 推理能力强；通过自定义 `DataAgentDeepSeek` 补齐 `reasoning_content` 回传，同时保留 `ChatOpenAI` 兼容多供应商切换 |
| **向量模型** | `BAAI/bge-m3`（SiliconFlow API，1024 维） | 字段与指标的语义向量化（`conf/app_config.yaml`, `app/shared/clients/embedding_client_manager.py`） | 中英文混合及电商业务术语语义表征优秀，且通过 OpenAI 兼容 API 调用免去本地 GPU 部署负担 |
| **分析型数仓** | Apache Doris 4.0（`mysql+asyncmy`） | 电商业务数仓（`ecommerce`），承载多表聚合查询（`compose.yml`, `app/query/repositories/doris.py`） | 兼容 MySQL 协议、支持列式存储与向量化查询，且原生提供角色/表级权限与 Workload Group 资源隔离 |
| **关系型数据库** | PostgreSQL 17（`psycopg` + SQLAlchemy 2.0 异步） | 分三库：`auth`（用户与加密凭据）、`meta`（元数据目录）、`langgraph`（会话与 Checkpoint）（`docker/postgres/init-databases.sql`） | 一库多用且生态成熟：原生支持 `JSONB`、部分索引（Partial Index）以及 LangGraph 官方 `AsyncPostgresSaver` |
| **搜索引擎** | Elasticsearch 8.19 + IK 分词插件 | 存字段、指标、字段取值 3 个索引，提供 BM25 全文 + HNSW 向量混合检索（`docker/elasticsearch/Dockerfile`, `app/metadata/repositories/`） | 在同一引擎内同时完成中文 IK 精确/全文匹配与稠密向量 KNN 检索，省去维护独立向量库（如 Milvus）的同步复杂度 |
| **SQL 解析器** | `sqlglot` 27.x | 纯内存 Doris 方言 AST 解析、只读安全校验与 SQL 归一化（`app/query/services/guard.py`） | 正则拦截 SQL 注入极易被注释或子查询绕过，`sqlglot` 原生支持 Doris 方言 AST 遍览，确定性远高于正则或 LLM 自检 |
| **分布式协调** | Redis 8.10 | 元数据全量/增量导入互斥锁（DB 4）、沙箱归属租约与短锁（DB 2）（`conf/app_config.yaml`, `app/sandbox/ownership.py`） | 轻量高速，支持原子租约续期与锁机制，天然适配多进程对共享 Docker 宿主与元数据导入的互斥控制 |
| **代码执行沙箱** | Docker（自定义 `dataagent-sandbox:latest`） | 隔离运行 Analyst/Reviewer 的 Python 脚本（预装 pandas/polars/duckdb/matplotlib/scikit-learn 等）（`docker/sandbox/requirements.txt`, `app/sandbox/manager.py`） | 相比宿主机 `exec()` 或子进程，Docker 可硬性施加禁网、只读根、CPU/内存/PID 限额，彻底阻断代码逃逸与数据外泄 |
| **凭据加密** | `cryptography` (Fernet) | 加密落库 Doris 角色查询密码（`app/identity/services/credential.py`） | Fernet 封装了 AES-128-CBC + HMAC-SHA256 认证加密，开箱即用且防止密文被篡改 |

---

## 第二部分：项目架构与核心链路拆解

### 1. 系统分层架构图

```mermaid
flowchart TB
    subgraph Client["前端展示层 (React 19 + TypeScript + Zustand)"]
        UI["Chat UI / 用户切换 / HTML 报告预览<br/>(web/src/pages/Chat, useChatStream.ts)"]
    end

    subgraph API["Web 接入层 (FastAPI + Uvicorn :7000)"]
        MW["中间件栈: CORS → Trace 中间件<br/>(main.py, app/shared/observability/trace.py)"]
        Router["REST & SSE 路由<br/>/api/v1/users | /api/v1/chat | /api/v1/chat/attachment"]
        Err["RFC 9457 ProblemDetails 全局异常处理器<br/>(app/shared/errors/exc_handlers.py)"]
    end

    subgraph AppLayer["应用编排与服务层"]
        RunSvc["ConversationRunService<br/>后台 Run 注册表 + 滑动事件缓存 + SSE 订阅<br/>(app/assistant/services/run.py)"]
        LifeSvc["ConversationLifecycleService & Tasks<br/>逻辑删 + 异步清理 + 300s 定时补偿<br/>(conversation.py, tasks.py)"]
        AgentMgr["AgentManager (LangGraph + DeepAgents)<br/>Planner → Explorer / Analyst / Reviewer<br/>(app/assistant/agents/manager.py)"]
    end

    subgraph DomainLayer["领域能力层"]
        MetaSvc["SemanticRecallHandler & Service<br/>ES BM25 + KNN + RRF + 主外键上下文装配<br/>(app/metadata/services/search.py)"]
        QuerySvc["QueryExecutionHandler<br/>身份解密 → sqlglot AST 校验 → 流式落盘 CSV<br/>(app/query/services/)"]
        SandboxMgr["DockerSandboxManager & RuntimePool<br/>一人一容器 / 一会话一目录 / LRU 池化<br/>(app/sandbox/manager.py)"]
        IdSvc["IdentityService & DorisCredentialCipher<br/>X-User-ID 解析 + Fernet 加解密<br/>(app/identity/services/)"]
    end

    subgraph Infra["基础设施与外部依赖"]
        PG[("PostgreSQL 17<br/>auth / meta / langgraph")]
        ES[("Elasticsearch 8.19<br/>column / metric / value")]
        Doris[("Apache Doris 4.0<br/>ecommerce 数仓")]
        Redis[("Redis 8.10<br/>DB2 沙箱锁 / DB4 导入锁")]
        Docker["Docker Daemon<br/>dataagent-sandbox 容器池"]
        LLM["外部模型 API<br/>DeepSeek LLM & SiliconFlow BGE-M3"]
    end

    UI -- "HTTP / SSE (X-User-ID)" --> MW --> Router
    Router --> RunSvc & LifeSvc & IdSvc
    RunSvc --> AgentMgr
    AgentMgr -- "recall_context" --> MetaSvc
    AgentMgr -- "execute_sql" --> QuerySvc
    AgentMgr -- "shell / read_file / write_file" --> SandboxMgr
    AgentMgr -- "LLM Chat Completions" --> LLM
    MetaSvc --> PG & ES & LLM
    QuerySvc --> IdSvc & Doris & SandboxMgr
    SandboxMgr --> Docker & Redis
    IdSvc --> PG
    RunSvc & LifeSvc --> PG
```

### 2. 核心业务时序图

#### 链路一：用户发起数据分析请求（端到端流式编排与安全取数）

```mermaid
sequenceDiagram
    autonumber
    actor User as 业务用户(前端)
    participant API as chat.py<br/>POST /api/v1/chat/stream
    participant Turn as ConversationTurnService
    participant Run as ConversationRunService
    participant Planner as Planner 图<br/>(AgentManager)
    participant Explorer as Explorer 子图
    participant Meta as SemanticRecallService
    participant Query as QueryExecutionHandler
    participant Doris as Apache Doris
    participant Sandbox as DockerSandboxManager

    User->>API: POST /stream (X-User-ID, conversation_id, message)
    API->>Turn: turns.start(user_id, conversation_id, message)
    Turn->>Run: runs.start(..., prepare=prepare)
    Note over Run: 同步检查冲突并注册 _ConversationRun<br/>asyncio.create_task(_execute)
    Run->>Turn: 后台任务先执行 prepare()
    Note over Turn: 短事务校验会话、写即时标题(前64字)、草稿转正式<br/>出事务后异步投递标题生成任务
    Turn-->>Run: run.ready.set_result(None)
    Run-->>API: 返回 _consume(run, cursor=0) 异步生成器
    API-->>User: StreamingResponse (SSE, 15s 心跳保活)

    Run->>Planner: planner.astream(input, stream_mode=["updates","custom","messages"])
    Note over Planner: MessageContextMiddleware 前置当前时间<br/>TaskActivityMiddleware 拦截 task 写入 custom 流
    Planner-->>Run: custom: SubagentStatusActivity(explorer, running)
    Run-->>User: SSE event: subagent_status (running)

    Planner->>Explorer: 委派 task(subagent_type="explorer")
    Explorer->>Meta: recall_context(terms, resource_types)
    Meta-->>Explorer: 嵌套 JSON (tables -> columns -> values, metrics)
    Explorer->>Query: execute_sql(sql, purpose)
    Note over Query: 1.短事务查 PG 解密角色凭据<br/>2.sqlglot AST 校验并归一化 SQL<br/>3.取角色专属 Doris 连接池
    Query->>Doris: 服务端流式游标 stream_results=True, yield_per=100
    Doris-->>Query: 分批返回 QueryBatch
    Query->>Sandbox: 流式写临时 CSV 并 write_artifact 上传至 /data/<cid>/*.csv
    Sandbox-->>Query: 返回绝对路径
    Query-->>Explorer: 返回摘要 {path, columns, row_count, sample(5行)}
    Explorer-->>Planner: 返回数据文件路径与核验说明

    Planner-->>Run: messages(打字机 delta) + updates(完整消息投影含附件解析)
    Run-->>User: SSE: thinking / message_delta / message / done
```

#### 链路二：会话删除与幂等资源清理（两阶段删除 + 后台补偿）

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户
    participant API as chat.py<br/>POST /api/v1/chat/delete
    participant Life as ConversationLifecycleService
    participant Tasks as ConversationTasks
    participant Run as ConversationRunService
    participant Agent as AgentManager
    participant Sandbox as DockerSandboxManager
    participant PG as PostgreSQL (langgraph)

    User->>API: POST /delete {conversation_ids}
    API->>Life: request_conversation_deletion(user_id, cid)
    Note over Life: 持进程内 _deletion_lock
    Life->>PG: 短事务写 deletion_requested_at = now() (逻辑隐藏)
    Life->>Run: runs.stop(user_id, cid) 取消并等待后台任务退出
    Life-->>API: 返回 True
    API->>Tasks: tasks.delete_conversation(user_id, cid) (异步投递)
    API-->>User: 立即返回 200 OK

    Note over Tasks,PG: 后台异步执行（或每 300s 周期任务 cleanup_pending_deletions 兜底重试）
    Tasks->>Life: delete_conversation_resources(user_id, cid)
    Life->>Run: 再次确保 runs.stop 完成
    Life->>Agent: checkpointer.adelete_thread(thread_id)
    Life->>Sandbox: 先在 Redis 打删除墓碑 → 删除 /data/<cid> 目录
    Life->>PG: 物理删除 conversations 表记录
```

### 3. 目录与模块职责速查（3 分钟定位代码）

| 目录 / 文件 | 核心职责 | 必记入口类 / 函数 |
| :--- | :--- | :--- |
| `main.py` | FastAPI 应用装配、中间件顺序（CORS 包 Trace）、路由前缀挂载 | `_create_app`, `_register_middlewares`, `_register_routes` |
| `app/runtime.py` | 14 项全局资源创建、`AsyncExitStack` 逆序清理、`lifespan` 严格初始化顺序 | `WebResources`, `_create_resources`, `lifespan` |
| `app/shared/` | 全局配置校验（OmegaConf+Pydantic）、连接池管理、RFC 9457 异常基类、Trace/Log | `cfg`, `PostgresClientManager`, `DorisQueryClientRegistry`, `ProblemError` |
| `app/identity/` | `X-User-ID` 请求头身份解析、用户表与 Doris 角色查询凭据 Fernet 加解密 | `CurrentUserDep`, `IdentityService`, `DorisCredentialCipher` |
| `app/metadata/` | 离线全量/增量导入 + 在线 ES BM25/KNN 混合检索 + RRF 融合 + 主外键装配 | `SemanticRecallHandler`, `SemanticResourceRecallService`, `ColumnContextBuilder` |
| `app/query/` | `sqlglot` 只读 SQL 安全校验 + Doris 服务端流式查询 + CSV 落盘与公式注入防御 | `QueryExecutionHandler`, `QueryGuardService`, `AnalysisQueryService`, `DorisQueryRepository` |
| `app/sandbox/` | Docker 沙箱容器池、Redis 分布式租约与锁、tar 归档读写、产物批量校验 | `DockerSandboxManager`, `DockerRuntimePool`, `RedisSandboxOwnership`, `SandboxArchiveStore` |
| `app/assistant/agents/` | Multi-Agent 图编译、DeepSeek 思考字段回传、虚拟文件系统路由、工具与中间件 | `AgentManager`, `DataAgentDeepSeek`, `build_agent_filesystem`, `TaskActivityMiddleware`, `MessageContextMiddleware` |
| `app/assistant/services/` | 后台 Run 注册与事件重放缓存、回合受理、会话逻辑删/物理清理、定时补偿任务 | `ConversationRunService`, `ConversationTurnService`, `ConversationLifecycleService`, `ConversationTasks` |
| `app/assistant/api/` | 会话 CRUD、SSE 流式对话/重连/恢复/停止、附件下载接口 | `api_stream_chat`, `_stream_run_events`, `api_delete_conversations` |
| `resources/assistant/` | 4 个角色静态 Prompt、标题 Prompt、Analyst 只读技能包 | `planner/explorer/analyst/reviewer/prompt.md`, `analyst/skills/*/SKILL.md` |
| `scripts/` | 初始化库表、预定义用户与 Doris 授权、元数据全量/增量导入、OpenAPI 类型生成 | `init_db.py`, `bootstrap_users.py`, `import_metadata.py` |

---

## 第三部分：核心技术点深度剖析（面试官必问深水区）

### 技术点 1：Planner + 三专家多智能体编排与权限收窄
- **代码位置**：`app/assistant/agents/manager.py`（`AgentManager.init`, `_build_planner`, `_build_specialists`）、`app/assistant/agents/filesystem.py`（`build_agent_filesystem`）、`app/assistant/agents/model_factory.py`（`DataAgentDeepSeek`）
- **解决什么问题**：单个通用 Agent 同时负责查元数据、写 SQL、写 Python 归因、画图和自我检查，极易出现上下文污染、角色越界（比如自己编造数据或跳过核验）以及工具调用失控。
- **实现原理与关键细节**：
  1. **职责与工具严格隔离**：
     - `Planner` 只给 `read_file` + `shell`（Prompt 限制仅查看，不写文件、不写 SQL），负责拆解与汇总；挂载 `AsyncPostgresSaver` 检查点支持断点续传。
     - `Explorer` 独占 `recall_context` + `execute_sql` + `shell`；`Analyst` 独占 `/skills/analyst/` 只读技能包；`Reviewer` 独立复算审查。三个 Specialist 全部设置 `checkpointer=False`，省去子图写库开销，只保留 Planner 级恢复点。
  2. **禁用兜底通用子 Agent**：`AgentManager.init()` 通过 `register_harness_profile` 将 `general_purpose_subagent.enabled` 设为 `False`，强制 Planner 只能走定义好的三个专家角色，杜绝绕过管控。
  3. **虚拟文件系统路由（CompositeBackend）**：`build_agent_filesystem` 将 `/data/<conversation_id>` 路由到容器工作区，将 `/skills/analyst/` 路由到宿主机 `FilesystemBackend(virtual_mode=True)` 并通过 `FilesystemPermission(operations=["write"], mode="deny")` 在中间件层禁写，既支持远程 Docker 宿主机无需挂载本机目录，又防篡改技能文件。
  4. **DeepSeek 思考字段回传修复**：`DataAgentDeepSeek._get_request_payload` 使用 `zip(messages, payload["messages"], strict=True)` 将 `AIMessage.additional_kwargs["reasoning_content"]` 精准回填到请求报文，解决 DeepSeek 推理模型多轮 Tool Calling 协议报错；同时设 `max_retries=0` 把重试权收回上层。
- **设计权衡（Trade-off）**：
  - **为什么每次 Run 重新编译图，但模型客户端进程级共享？** 模型客户端初始化耗时长且持有连接池，必须在 `lifespan` 中去重共享；而图里的沙箱后端、工具闭包、技能挂载都绑定具体的 `(user_id, conversation_id)`，图编译本身是纯内存操作开销极小。
  - **局限与 10x 演进**：目前各 Specialist 同步阻塞在 Planner 的 `task` 工具调用里，复杂分析耗时较长；且所有角色默认共用一个模型配置。流量涨 10 倍后可按角色异构路由模型（如 Planner/Reviewer 用强推理模型，Explorer 用低延迟模型），并引入子任务超时与最大递归步数硬限制。

### 技术点 2：多路混合语义召回（BM25 + KNN + RRF）与 SQL 上下文装配
- **代码位置**：`app/metadata/services/search.py`（`SemanticResourceRecallService`, `ColumnContextBuilder`）、`app/metadata/repositories/semantic_index.py`（`SemanticIndexRepo`）、`app/assistant/agents/tools/semantic_recall.py`（`_semantic_recall_payload`）
- **解决什么问题**：电商数仓有数十张表、上千个字段和上百个指标，直接把全量 Schema 塞进 Prompt 会撑爆 Token 且注意力分散；而纯向量检索对精确字段名/枚举值（如“手机”“华东区”）召回差，纯全文检索又抓不住同义业务词。
- **实现原理与关键细节**：
  1. **三索引分层设计**：ES 中维护 `data-agent-column`（字段）、`data-agent-metric`（指标）、`data-agent-value`（字段取值，仅全文无向量）。全文采用 `ik_max_word` 分词 + `raw` 精确子字段加权（`name: 8.0, alias: 6.0, description: 4.0`），向量采用 `dense_vector`（1024 维，HNSW + cosine）。
  2. **一次向量化复用 + 并发限流**：一次请求多个 `terms` 时，先一次性调用 `aembed_documents` 批量生成向量，供字段和指标两路复用；所有 ES 查询通过 `asyncio.Semaphore(8)` 限流，防止连接池被打满。
  3. **RRF 融合与宽进窄出**：每通道按 `limit_per_type * 3` 扩召，用倒数排名融合 $score = \sum \frac{1}{60 + rank}$（`_RRF_K = 60`），并用 PG 内存目录作白名单过滤（防止 ES 残留脏文档）。
  4. **单通道降级**：向量服务或单条 ES 查询异常时，由 `record_backend_failure` 记录并跳过，但绝不吞掉 `CancelledError`（非 `Exception` 直接 `raise`），响应优雅降级为 `status="partial"`。
  5. **智能上下文装配（防爆炸）**：`ColumnContextBuilder` 按固定顺序装入：先装 `DIRECT_MATCH` 与 `METRIC_DEPENDENCY`（受 `_MAX_RANKED_CONTEXT_COLUMNS = 30` 上限控制），再**免费补齐** `VALUE_OWNER`、**仅一层外键及引用目标**（绝不递归，防止顺着星型模型把全库拉进来）以及所有参与表的主键，字段样例截断至前 3 条；最后在工具层组装成 `tables -> columns -> values` 嵌套结构，帮助 LLM 准确理解归属关系。
- **设计权衡（Trade-off）**：
  - **为什么每次召回都从 PG 重新读全量目录（`SemanticRecallHandler.search`）？** 当前目录体量小（约 45 表、958 列、114 指标），3 次短查询极快，省去了复杂的分布式缓存失效逻辑。
  - **10x 演进**：当数仓扩张到上千张表、数万字段时，不能每次全量读 PG 且 `terms` 白名单过滤会超 ES 上限（默认 65536），应改为给元数据目录加版本号 + 本地内存 TTL 缓存/Redis 缓存，并用索引别名（Alias）原子切换替代查询期全量白名单过滤。

### 技术点 3：三段式只读 SQL 安全链路、角色隔离与防 OOM 流式落盘
- **代码位置**：`app/query/services/execution_handler.py`（`QueryExecutionHandler`）、`app/query/services/guard.py`（`QueryGuardService`）、`app/query/repositories/doris.py`（`DorisQueryRepository`）、`app/query/services/executor.py`（`AnalysisQueryService`）、`app/assistant/agents/tools/execute_sql.py`
- **解决什么问题**：LLM 生成的 SQL 不可信，可能包含 DDL/DML、多语句注入、`SLEEP()` 慢攻击、越权查表；且数仓分析结果动辄数十万行，直接全量返回给 LLM 会瞬间撑爆内存与上下文窗口。
- **实现原理与关键细节**：
  1. **防越权身份来源**：`execute_sql_tool` 严格从 `runtime.config["configurable"]["user_id"]` 读取用户身份，绝不允许 LLM 通过工具入参传 `user_id`。
  2. **事务边界刻意拆分**：`QueryExecutionHandler.execute` 分三段：先开**极短 PG 事务**查用户对应的 Doris 角色并由 `DorisCredentialCipher`（Fernet）解密出 `ResolvedQueryPrincipal`（`frozen=True`, 密码 `repr=False` 防泄密日志）后立刻释放 PG 连接；再在纯内存做 SQL 校验；最后才连 Doris，避免慢查询拖垮 PG 连接池。
  3. **AST 静态只读护栏**：`QueryGuardService.check` 用 `sqlglot.parse(sql, read="doris")` 解析：强制仅 1 条语句；仅放行 `exp.Query`（SELECT/WITH/UNION）或 `SHOW TABLES`；`walk()` 递归遍历整棵 AST（含 CTE/子查询）拦截 `DDL/DML/Command/Into/Lock/Hint/Parameter` 等节点；`find_all(exp.Func)` 拦截 `sleep/benchmark/load_file/sys_exec` 等危险函数；最终输出 Doris 方言归一化 SQL 执行。
  4. **角色级连接池与权限短路**：`DorisQueryClientRegistry` 按 `role_name` 缓存独立 Doris 账号连接池（如 `dataagent_growth` 仅授 16 张表，`dataagent_supply_chain` 仅授 15 张表）；遇到 Doris 权限错误码（1044/1142/1143/1221-1225/1227/5087 及 1105 文本匹配）直接映射为 `QueryPermissionDeniedError`，工具返回 `code: "permission_denied"` 并提示停止重试，省去无效 LLM 轮次。
  5. **流式落盘 + CSV 公式注入防御**：`DorisQueryRepository.stream` 启用 `stream_results=True` 与 `yield_per=100`（并转义 SQL 中的 `:` 防被 SQLAlchemy 当绑定参数），取消时 `await connection.invalidate()` 销毁脏连接防污染连接池；`AnalysisQueryService` 边流式写 `tempfile.TemporaryFile` 边收集最多 5 行预览（单单元格截断 512 字符），写完上传沙箱 CSV，只把 `{path, columns, row_count, sample}` 还给 LLM；`_escape_csv_formula` 对 `= + - @` 开头字符串加单引号，防御 Excel 公式注入。
- **设计权衡（Trade-off）**：
  - **为什么既做 `sqlglot` 应用层拦截，又在 Doris 侧做角色授权？** 纵深防御：应用层挡语法注入和危险函数并给出可读错误让 LLM 自修复；Doris 侧做最终表级权限兜底，哪怕静态解析有漏网之鱼也无法越权。
  - **局限与 10x 演进**：目前 `DorisQueryClientRegistry` 缓存凭据后需重启生效，且未对 SQL 强制注入 `LIMIT` 或显式设置查询超时/结果集最大行数；生产化应增加查询超时参数、最大导出行数阈值，并支持凭据热刷新。

### 技术点 4：高安全 Docker 沙箱与多进程容器池治理
- **代码位置**：`app/sandbox/constants.py`、`app/sandbox/manager.py`（`DockerSandboxManager`）、`app/sandbox/runtime_pool.py`、`app/sandbox/ownership.py`
- **解决什么问题**：Analyst 和 Reviewer 需要在运行时执行 LLM 生成的任意 Python/Shell 代码进行统计归因与画图，若直接在宿主机运行存在 RCE、数据外泄、Fork 炸弹和磁盘打满风险；而每次请求都起新容器又太慢且浪费资源。
- **实现原理与关键细节**：
  1. **最小权限安全基线**：`_runtime_container_spec()` 硬编码 12 项加固：`network_mode="none"`（断网防外泄）、`read_only=True`（只读根文件系统）、`cap_drop=["ALL"]`、`no-new-privileges:true`、`user="1000:1000"`、`tmpfs /tmp 256m`、`mem_limit="2g"`、`nano_cpus=2e9`（2 核）、`pids_limit=256`（防 Fork 炸弹）、单文件 50MB、卷配额标签 1GB。
  2. **存储与计算分离（冷创建 + 池化复用）**：容器按 `user_id` 持久化复用于同一数据卷，不同会话通过 `/data/<conversation_id>` 目录与独立分配的会话 UID 隔离；写 CSV 产物/建工作区只需容器处于 `Exited` 态（通过 Docker tar archive API 读写），真正跑命令时才由 `DockerRuntimePool` 启动容器。
  3. **LRU 容量与空闲回收**：最多同时运行 8 个容器（`MAX_RUNNING_CONTAINERS = 8`），超限按最近活动时间淘汰最闲容器；后台每 60 秒巡检，空闲 10 分钟停容器（省 CPU）、空闲 1 小时删容器（释放容器名，保留数据卷）。
  4. **规格摘要防漂移**：`_container_spec_digest()` 对镜像不可变 ID、运行规格、挂载和卷配置算 SHA256 存入容器 Label，配置或镜像变更时自动 `remove(force=True)` 重建。
  5. **多进程协调与性能优化**：借助 Redis 维护 60 秒操作租约，强制固定锁序 `conversation_maintenance -> user_mutation` 防死锁，删除会话时先打墓碑再删目录；针对打开历史会话需校验几十个附件的 N+1 瓶颈，提供 `resolve_artifacts()` 批量接口（单次租约 + 3 秒容器对象缓存 `_storage_container_cache`），把几十秒耗时压到秒级。
- **设计权衡（Trade-off）**：
  - **为什么不用每次一容器（Ephemeral）？** 单用户连续多轮分析需要复用中间 CSV/脚本文件且免去反复冷启动开销。
  - **局限与 10x 演进**：当前 Docker `local` 卷驱动不原生强制磁盘硬配额（代码中已预留 `VOLUME_DRIVER_OPTIONS` 占位符），且单台 Docker 宿主机受限于 8 容器上限；规模扩大需切换至 K8s Pod 池 / Kata Containers / gVisor，并挂载支持硬配额的分布式存储或对象存储。

### 技术点 5：后台 Run 与 SSE 解耦、滑动重放缓存与断点续传
- **代码位置**：`app/assistant/services/run.py`（`ConversationRunService`, `run_agent_turn`）、`app/assistant/api/chat.py`（`_stream_run_events`, `_sse_response`）、`app/assistant/agents/middleware/task_activity.py`
- **解决什么问题**：一次多智能体归因分析可能耗时 1~3 分钟。如果直接把 Agent 执行绑定在 HTTP 请求生命周期里，用户刷新页面、切标签页或网关超时断连都会导致任务中断、数据丢失或重复扣费。
- **实现原理与关键细节**：
  1. **生命周期解耦**：`ConversationRunService.start` 在同步代码段（无 `await` 空隙）检查并发冲突、写入 `self._runs[(user_id, conversation_id)]` 并 `create_task(self._execute(...))`，防止并发连点产生孤儿任务。`run.ready`（`asyncio.Future`）用来把 `prepare()` 阶段的 404/409 错误同步抛给 HTTP 层，受理成功后进入流式执行，前端断连只取消 SSE 消费端，后台 Run 继续跑到结束。
  2. **双维度滑动重放窗口**：`_ConversationRun` 维护共享 `deque` 缓存，设置**条数上限 512 条**与**字节上限 2MB**双重淘汰（防止一条带大附件的 `message` 撑爆内存），用 `run.offset` 记录已淘汰事件绝对序号。重连订阅（`GET /{id}/events`）从 `run.offset` 开始追平；若慢消费者 `cursor < run.offset`，主动发 `error` 要求重连而非推送残缺事件。
  3. **不丢事件的 15 秒 SSE 心跳**：`_stream_run_events` 将 `anext(events)` 包装为 `asyncio.Task`，每次 `await asyncio.wait({next_message_task}, timeout=15)`——超时后仅 `yield ": keep-alive\n\n"` 并继续等待**同一个 Task**（不取消、不重建，避免丢事件），响应头加 `X-Accel-Buffering: no` 禁用 Nginx 缓冲；`finally` 中显式 `cancel()` 并 `await events.aclose()` 防止订阅泄漏。
  4. **多通道事件翻译与屏蔽子 Agent 噪音**：`run_agent_turn` 开启 LangGraph `stream_mode=["updates", "custom", "messages"]`：`custom` 流转发 `TaskActivityMiddleware` 发出的子 Agent 状态（且精准识别 `ToolMessage.status == "error"`）；`messages` 流过滤掉 `lc_agent_name != "planner"` 的子 Agent 内部 token，只把 Planner 的思考和回复推给前端打字机；`updates` 流统一走 `project_messages` 投影完整消息与附件。
  5. **Checkpoint 断点续传**：利用 `AsyncPostgresSaver` 持久化图状态，通过 `can_resume_planner` 检查 `StateSnapshot.next` 是否非空；恢复时传入 `input=None` 即可从中断节点无缝续跑。
- **设计权衡（Trade-off）**：
  - **为什么用进程内 `deque` + `asyncio.Event` 而不是 Redis Stream？** 单机部署下零网络开销、实现简洁、延迟最低。
  - **局限与 10x 演进**：进程内注册表决定了目前**仅支持单 Worker 部署**。横向扩展多实例时，需将 Run 状态、事件流缓冲与取消信号迁移至 Redis Streams + Pub/Sub（或通过网关按 `conversation_id` 做一致性哈希粘性路由）。

### 技术点 6：资源生命周期治理（AsyncExitStack + 两阶段异步删除 + 定时补偿）
- **代码位置**：`app/runtime.py`（`_create_resources`, `lifespan`）、`app/assistant/services/conversation.py`（`ConversationLifecycleService`）、`app/assistant/services/tasks.py`（`ConversationTasks`）、`app/assistant/models/conversation.py`
- **解决什么问题**：系统横跨 3 个 PG 库、ES、Doris、Redis、Docker、LLM 客户端和后台任务，启动顺序错乱或中途失败极易引发连接泄漏；删除会话涉及停 Run、删 Checkpoint、删沙箱文件、删数据库行四步跨系统操作，同步执行慢且半路崩溃会留下大量孤儿资源。
- **实现原理与关键细节**：
  1. **逆序清理与事务式初始化**：`app/runtime.py` 每构造一个客户端立刻 `stack.push_async_callback(close)`，借助 `AsyncExitStack` 后进先出保证中途报错也能回收已建资源；初始化严格按“开 Checkpoint 连接池 → `checkpointer.setup()` → `sandbox.init()` → `agents.init()` → 业务建表 → `tasks.start()`”顺序执行。`AgentManager.init()` 同样采用局部 `AsyncExitStack` + 成功后 `pop_all()` 移交所有权。
  2. **两阶段删除与幂等补偿**：`POST /delete` 仅先在短事务内给 `conversations.deletion_requested_at` 打时间戳（接口秒级返回，列表立刻隐藏）并停止运行中的 Run；真正耗时的物理清理（`runs.stop` → `delete_conversation_state` → `sandbox.delete_conversation` → 删 DB 行）交给 `ConversationTasks` 后台执行。即使进程突然被杀，重启后 `ConversationTasks` 启动即扫、且每 300 秒周期执行 `cleanup_pending_deletions`（待删补偿优先）和 `cleanup_expired_drafts`（清理超过 24 小时未动的草稿，单批上限 100）。
  3. **数据库部分索引（Partial Index）优化**：`Conversation` 模型上特意声明了 `ix_conversations_expired_drafts`（`WHERE is_draft AND deletion_requested_at IS NULL`）和 `ix_conversations_pending_deletions`（`WHERE deletion_requested_at IS NOT NULL`），让后台 5 分钟一次的扫描只碰极少数活跃待清理行，不扫描全表。
- **设计权衡（Trade-off）**：
  - **为什么把 `deletion_requested_at` 置位放在物理删除之前？** 反过来会出现“文件已经删了但列表里还能点进去”的幽灵会话；先逻辑隐藏再按序清理外部资源，最后删库行，每一步都天然幂等。
  - **局限与 10x 演进**：目前 `_deletion_lock` 仅是进程内 `asyncio.Lock()`，多实例同时跑定时任务可能重复捞取同一批待清理记录，演进时需改用 PG `SELECT ... FOR UPDATE SKIP LOCKED` 或 Redis 分布式锁。

---

## 第四部分：高频面试题库与连环追问（18 题，含口语版参考回答）

### 维度一：架构设计与技术选型（4 题）

#### Q1：为什么这个项目要拆成 Planner + Explorer + Analyst + Reviewer 四个 Agent，而不是一个单 Agent 挂全部工具？
- **【考察意图】**：考察是否真的理解 Multi-Agent 的边界收益，而不是为了堆概念硬拆。
- **【参考回答（口语版）】**：
  > 结论先行：拆成四角色主要是为了解决**上下文污染、权限最小化和结果可审计**三个问题，而不是盲目套架构。
  > 第一，从上下文效率看，数据发现阶段的元数据召回和 SQL 调试会产生大量中间 JSON 和报错信息；把它隔离在 `Explorer` 子图里，最后只把清洗好的 CSV 路径和摘要还给 `Planner`，能极大减少主对话的 Token 消耗。
  > 第二，从工具和权限隔离看，在 `app/assistant/agents/manager.py` 里，我们给 `Planner` 只开放了 `read_file` 和只读视角，禁止它直接写 SQL 或改文件；只有 `Explorer` 能调 `recall_context` 和 `execute_sql`；只有 `Analyst` 通过 `CompositeBackend` 挂载了 `/skills/analyst/` 分析与可视化技能包；还专门通过 `register_harness_profile` 禁用了框架自带的通用兜底子 Agent，防止模型绕过分工。
  > 第三，从质量闭环看，让 `Reviewer` 用独立视角去复算关键指标、核对 HTML 源码与数据一致性，能显著降低单 Agent 自己写完自己吹的幻觉问题。
- **【可能的追问与拆招】**：
  - *追问 1：多 Agent 之间怎么传递几万行的查询结果？难道塞进 Prompt 里吗？*
    - **拆招**：绝不塞 Prompt。所有角色共用同一个会话沙箱目录 `/data/<conversation_id>`，`Explorer` 把 Doris 查询结果流式写成 CSV 文件，只通过文本传递绝对路径、Schema、行数和 5 行样例，`Analyst` 和 `Reviewer` 直接在沙箱里用 Python 读这个文件。
  - *追问 2：子 Agent 为什么全部设了 `checkpointer=False`？*
    - **拆招**：断点恢复的粒度是用户回合级别的，由 `Planner` 挂 `AsyncPostgresSaver` 负责。子 Agent 是无状态的单次委派任务，省掉子图 checkpoint 既能减少大量 PG 写入开销，又能避免子图历史状态干扰下一次委派。

#### Q2：你们同时用了 PostgreSQL、Elasticsearch、Redis 和 Doris 四种存储，会不会太重？各自的不可替代性是什么？
- **【考察意图】**：考察存储选型思维，区分“技术堆砌”与“读写特征匹配”。
- **【参考回答（口语版）】**：
  > 看着组件多，其实每一层的读写特征完全不同，职责边界很清晰：
  > 第一，**Apache Doris** 是底层的电商分析型数仓（`ecommerce`），承载多表大宽表聚合分析，并且直接利用它的角色/表级权限和 Workload Group 做数据访问隔离。
  > 第二，**PostgreSQL** 承载强事务与关系元数据，我们在 `docker/postgres/init-databases.sql` 里逻辑拆成了 `auth`（用户与 Fernet 加密凭据）、`meta`（权威表/列/指标目录和增量水位）和 `langgraph`（会话目录与 Checkpoint），同时用上了它的 `JSONB` 和部分索引。
  > 第三，**Elasticsearch** 负责元数据 RAG 召回，我们在一个引擎里同时做中文 IK 分词的 BM25 精确/全文检索和 `dense_vector` HNSW 向量检索，不用再额外维护一套专用向量库。
  > 第四，**Redis** 只做轻量级分布式协调：DB 4 给元数据全量/增量导入加互斥租约锁，DB 2 给 Docker 沙箱做跨进程归属租约与短锁。
- **【可能的追问与拆招】**：
  - *追问：PG 的 `pgvector` 也能做向量检索，为什么还要引入 ES？*
    - **拆招**：`pgvector` 确实能省一个组件，但电商元数据检索里有很多精确字段名、别名和枚举值（比如“商品类目”、“乳胶床垫”），中文 IK 分词 + 字段级 boost（`name:8.0 / alias:6.0 / description:4.0`）的 BM25 能力是 ES 的强项；且如果只是轻量级中小规模项目，未来想降本确实可以考虑把小规模元数据检索收敛到 PG + `pgvector` + `pg_search`。

#### Q3：为什么选 LangGraph + DeepAgents 而不是自己手写一个 `while True` 的 ReAct 循环？
- **【考察意图】**：考察对 Agent 框架选型的权衡能力，是否了解底层机制。
- **【参考回答（口语版）】**：
  > 核心原因是我们需要**持久化状态机、可恢复的断点续传、细粒度多流输出和统一中间件拦截**，这些自己从零写维护成本太高。
  > 结合代码来看，第一，LangGraph 原生提供 `AsyncPostgresSaver`，我们在 `AgentManager.can_resume_planner` 里直接通过 `StateSnapshot.next` 判断中断后有没有待执行节点，传入 `input=None` 就能断点续跑，比自己在 Redis 维护状态标志可靠得多。
  > 第二，LangGraph 的 `astream(stream_mode=["updates", "custom", "messages"])` 让我们可以把打字机流、完整消息落库投影和自定义子 Agent 状态流清晰分开。
  > 第三，DeepAgents 提供了 `CompositeBackend` 文件系统抽象和 `AgentMiddleware`，让我们可以非常干净地实现 `MessageContextMiddleware`（无侵入注入当前时间）和 `TaskActivityMiddleware`（转发子 Agent 进度），而不用侵入核心推理循环。
- **【可能的追问与拆招】**：
  - *追问：用第三方框架有没有踩过坑？*
    - **拆招**：踩过两个很真实的坑：一是 `langchain-deepseek` 原生组装请求体时不回传 `reasoning_content`，导致 DeepSeek 推理模型多轮工具调用报错，我们在 `model_factory.py` 里继承 `ChatDeepSeek` 写了 `DataAgentDeepSeek` 重写 `_get_request_payload` 补齐；二是 `deepagents` 默认开启通用兜底子 Agent，会破坏我们的专家角色约束，必须在 `AgentManager.init()` 里显式注册 `HarnessProfile` 把它关掉。

#### Q4：为什么应用启动时要用 `AsyncExitStack` 管理 14 个资源，初始化顺序有什么讲究？
- **【考察意图】**：考察工程化思维、优雅启停与防资源泄漏意识。
- **【参考回答（口语版）】**：
  > 在 `app/runtime.py` 里，我们把所有连接池、客户端和服务实例收敛到 `WebResources` 中，由 FastAPI 的 `lifespan` 统一托管，核心解决两个问题：**启动中途失败不泄漏、关闭时按依赖逆序释放**。
  > 具体做法是每 `new` 一个资源就立刻 `stack.push_async_callback(close)`。如果第 8 个资源初始化失败，前面 7 个已经建好的连接池会被 `AsyncExitStack` 按后进先出自动关掉。
  > 初始化顺序也是严格按依赖排的：必须先 `checkpoint_pool.open(wait=True)`，再 `checkpointer.setup()` 建表，再 `sandbox.init()` 和 `agents.init()`，再建业务表，**最后才启动 `tasks.start()`**——因为定时清理任务一启动就会去访问数据库和沙箱，如果依赖没就绪就会直接报错。关闭时正好逆序，先停后台任务和 Run，最后才关数据库和 Docker 客户端。
- **【可能的追问与拆招】**：
  - *追问：为什么 `checkpoint_pool` 要专门配 `autocommit=True` 和 `prepare_threshold=0`？*
    - **拆招**：这是 LangGraph `AsyncPostgresSaver` 的硬性要求。Checkpointer 内部自己控制事务边界，且会在同一条连接上反复执行不同参数类型的同名语句，如果不把 `prepare_threshold` 设为 0 关闭服务端预处理缓存，容易触发类型冲突报错。

---

### 维度二：核心实现与底层原理深挖（6 题）

#### Q5：详细介绍一下你们元数据语义召回（RAG）的完整流程，怎么防止 LLM 拿到一堆无关表或者漏掉 JOIN 键？
- **【考察意图】**：深挖 RAG 工程细节，检验是否真正做过检索优化与上下文工程。
- **【参考回答（口语版）】**：
  > 我们的语义召回在 `app/metadata/services/search.py` 里分成**多路检索融合**和**上下文确定性装配**两大阶段：
  > 1. **多路混合检索 + RRF 融合**：收到 `terms` 后，先批量调一次 `BAAI/bge-m3` 拿到 1024 维向量，供字段和指标两路复用；字段和指标同时走 ES 的 BM25 全文（IK 分词 + `name/alias/description` 阶梯 boost）和 HNSW 向量 KNN，取值索引只走全文。每路按 3 倍扩召，通过 `asyncio.Semaphore(8)` 限流并发查询，最后用 RRF（$k=60$）累加融合分数，并用 PG 全量目录做白名单过滤掉 ES 脏文档。
  > 2. **防漏键与防爆炸装配**：`ColumnContextBuilder` 先按分数装入直接命中列和指标依赖列，这部分受 **30 个核心字段名额**限制，防止上下文溢出；接着**不占名额地免费补齐**三类写 SQL 必用的信息：取值归属列、参与表的**一层外键及直接引用目标**、以及参与表的逻辑主键。特别注意外键**只展开一层，不递归**，否则星型/雪花模型会把全库拉进来。
  > 3. **结构化投影**：工具层 `_semantic_recall_payload` 把平铺结果组装成 `tables -> columns -> values` 的嵌套字典，字段样例最多截前 3 条，让模型一眼看清表、列、枚举值的从属关系。
- **【可能的追问与拆招】**：
  - *追问 1：为什么 RRF 常数 $k$ 选 60？RRF 相比加权求和有什么优势？*
    - **拆招**：BM25 的得分是无界的（可能十几到几十），而余弦相似度在 0~1 之间，两者量纲不同很难直接调权重相加。RRF 只依赖排名不依赖原始分值，天然消除量纲差异；$k=60$ 是经典平滑经验值，让第 1 名（1/61）和第 2 名（1/62）差距平缓，避免单一通道的偶发高分主宰最终排序。
  - *追问 2：如果向量的外部 API（SiliconFlow）突然超时或挂了，召回会直接 500 吗？*
    - **拆招**：不会。在 `_retrieve` 里捕获异常后，调用 `record_backend_failure` 记录 `failures` 清单，向量通道跳过，但全文 BM25 通道照常执行，最终响应降级为 `status="partial"` 返回，保证基本查数能力不中断。

#### Q6：你们是怎么保证 LLM 生成的 SQL 既安全（防注入/防删库）又不越权（只能查自己角色的表）的？
- **【考察意图】**：考察安全工程意识与数据库底层鉴权机制。
- **【参考回答（口语版）】**：
  > 我们做了**身份来源隔离 + AST 静态护栏 + Doris 角色物理隔离**三层纵深防御：
  > 1. **身份不可伪造**：在 `app/assistant/agents/tools/execute_sql.py` 中，`user_id` 只能从框架注入的 `runtime.config["configurable"]` 里取，绝对不暴露给 LLM 作为工具参数，防止模型被 Prompt 注入后冒充他人查数。
  > 2. **AST 静态只读校验**：`app/query/services/guard.py` 用 `sqlglot` 按 `doris` 方言解析 SQL，先强制只能是单条语句，拦截多语句堆叠注入；顶层只放行 `SELECT/WITH/UNION`（`exp.Query`）或 `SHOW TABLES`；再通过 `expression.walk()` 深度遍历整棵语法树（包括子查询和 CTE），拦截 `DDL/DML/Command/Into/Lock/Hint/Parameter` 等节点；同时用 `find_all(exp.Func)` 拦截 `sleep/benchmark/load_file/sys_exec` 等副作用函数。校验通过后执行的是 `sqlglot` 重新生成的归一化 SQL。
  > 3. **数据库层角色物理隔离**：每个角色（如 `dataagent_admin`、`dataagent_growth`、`dataagent_supply_chain`）在 Doris 里有独立的只读账号和表级授权，凭据用 Fernet 加密存在 PG `auth` 库中。执行时 `DorisQueryClientRegistry` 按角色分配专属连接池。即使出现静态校验盲区，Doris 底层也会直接拒掉越权查询。
- **【可能的追问与拆招】**：
  - *追问：Doris 拒绝权限后，LLM 会不会死循环换着花样重试 SQL？*
    - **拆招**：我们专门做了短路设计。`DorisQueryRepository` 识别 Doris 权限错误码（1044/1142/1143/1221-1225/1227/5087 以及 1105 包裹文本）并抛出 `QueryPermissionDeniedError`；工具返回 `code: "permission_denied"` 和明确 `hint`，同时在 `explorer/prompt.md` 和 `planner/prompt.md` 中将权限不足设为最高优先级停止规则，直接告知用户联系管理员，不重试。

#### Q7：如果一条 SQL 查出 50 万行数据，后端内存会炸吗？你们的流式查询和结果回传是怎么设计的？
- **【考察意图】**：考察大结果集处理、异步生成器资源回收与细节严谨度。
- **【参考回答（口语版）】**：
  > 不会炸内存，我们采用了**服务端流式游标 + 临时文件落盘 + 摘要回传**的方案，实现在 `app/query/repositories/doris.py` 和 `app/query/services/executor.py`：
  > 1. **服务端游标分批拉取**：通过 SQLAlchemy 异步连接传 `execution_options={"stream_results": True, "yield_per": 100}`，用 `result.partitions(100)` 每批只拉 100 行进内存；并且即使 0 行结果也会产出一个带表头的空批次，保证导出的 CSV 有列名。
  > 2. **流式写临时文件再传沙箱**：`AnalysisQueryService` 打开 `tempfile.TemporaryFile(mode="w+b")` 配合 `TextIOWrapper`，边拉批次边用 `csv.writer` 落盘，同时只在内存保留前 5 行样例（`sample_rows=5`，单单元格超 512 字符截断）；写完 `flush + seek(0)` 上传到沙箱目录，最后只把 `{path, columns, row_count, sample}` 这点极小的摘要还给 LLM。
  > 3. **防连接污染与防公式注入**：流式生成器用 `aclosing()` 包裹保证游标必关；如果任务中途被取消（`asyncio.CancelledError`），因为 Doris 服务端还在往这条连接推数据，代码里显式调用 `await connection.invalidate()` 销毁连接而不是放回连接池；写 CSV 时还通过 `_escape_csv_formula` 对 `= + - @` 开头的值加单引号，防止用户用 Excel 打开导出文件时触发公式注入。
- **【可能的追问与拆招】**：
  - *追问：为什么在执行 SQL 前把 `:` 替换成 `\:`？*
    - **拆招**：`SQLAlchemy.text()` 会把 `:xxx` 当成命名绑定参数解析，但分析 SQL 里经常有时间字符串比如 `'2026-11-10 12:00:00'`，不转义会误判成绑定参数直接报错。

#### Q8：讲一下你们的 Docker 沙箱设计，如何兼顾安全隔离、性能和多会话数据持久化？
- **【考察意图】**：考察容器安全加固、资源池化与并发锁设计。
- **【参考回答（口语版）】**：
  > 我们的沙箱模块在 `app/sandbox/` 下，核心思路是**“安全基线拉满 + 一人一容器一卷 + 冷创建按需启动 + LRU 池化回收”**：
  > 1. **安全加固**：在 `manager.py` 的 `_runtime_container_spec` 里，禁网（`network_mode="none"`）、只读根文件系统（`read_only=True`）、丢弃全部 Linux Capability（`cap_drop=["ALL"]`）、禁提权（`no-new-privileges:true`）、非 root 用户（`1000:1000`）、`/tmp` 用 256MB `tmpfs`，并硬限 2GB 内存、2 核 CPU、256 个 PID（防 Fork 炸弹）。
  > 2. **隔离与持久化**：容器和 Docker Volume 按 `user_id` 持久化，同一用户的不同会话隔离在 `/data/<conversation_id>` 子目录下，且每个会话在容器内分配独立 UID。
  > 3. **冷创建与池化**：写 SQL 产物或下载附件时，容器只需要处于 `Exited` 态，通过 Docker Archive API（tar 流）直接读写，不占运行名额；只有真正跑 `shell` 命令时才由 `DockerRuntimePool` 启动。全机最多同时运行 8 个容器，超了按最近活动时间 LRU 淘汰；空闲 10 分钟停容器、1 小时删容器，但数据卷不删。
  > 4. **规格演进自愈**：把镜像不可变 ID 和 12 项运行规格算一个 SHA256 摘要打在容器 Label 上，一旦改了镜像或限额，下次访问自动重建。
- **【可能的追问与拆招】**：
  - *追问 1：多个请求同时操作同一个会话，比如一边在跑分析一边点了删除，怎么保证不冲突、不死锁？*
    - **拆招**：通过 `RedisSandboxOwnership` 维护 60 秒操作租约，并在 `get_backend` 和 `delete_conversation` 中严格约定相同的加锁顺序：`conversation_maintenance`（会话级）→ `user_mutation`（用户级），消除死锁环；删除时先打 Redis 墓碑标记，后续并发进来的操作在 `assert_available` 直接被拒，然后再删目录。
  - *追问 2：打开一个包含几十个图表的历史会话，逐个去查容器文件存在性会不会很慢？*
    - **拆招**：确实会慢，单次 Docker API 往返加上租约要几百毫秒，40 多个附件就是几十秒。所以我们专门在 `DockerSandboxManager` 里实现了批量接口 `resolve_artifacts()`，整批只拿一次租约、恢复一次容器，再配合 3 秒的 `_storage_container_cache` 容器对象缓存，把耗时从几十秒降到了 2 秒左右。

#### Q9：SSE 流式对话是怎么做到“用户刷新页面/断网后后台不停、重连还能接着看”的？
- **【考察意图】**：考察异步并发编程、生产-消费解耦与长连接工程细节。
- **【参考回答（口语版）】**：
  > 核心在于 `app/assistant/services/run.py` 的 `ConversationRunService` 把 **Agent 执行（生产者）** 和 **SSE 推送（消费者）** 彻底解耦了：
  > 1. **后台任务独立存活**：收到 `/api/v1/chat/stream` 后，同步检查该 `(user_id, conversation_id)` 是否已在运行（防并发冲突），立即注册 `_ConversationRun` 并 `asyncio.create_task` 启动 `_execute`，注册与建任务之间不留 `await` 避免竞态覆盖。HTTP 断连只会取消 SSE 生成器，不会影响后台 `run.task`。
  > 2. **共享滑动事件缓存**：后台每产出一条事件就写进 `_ConversationRun.events`（`deque`），同时维护条数上限 **512 条**和字节上限 **2MB** 两个淘汰阈值，淘汰队头时递增 `run.offset`，再通过 `run.changed.set()` 唤醒所有订阅者。前端刷新页面后调 `GET /{id}/events`，从 `run.offset` 追平缓存再无缝接实时流；如果消费者太慢导致 `cursor < run.offset`，主动发 `error` 让前端重拉历史，不给残缺状态。
  > 3. **防断连心跳与防丢事件**：在 `app/assistant/api/chat.py` 的 `_stream_run_events` 里，把 `anext(events)` 包装成独立 `Task`，用 `asyncio.wait({task}, timeout=15)` 等待——15 秒没事件就发 `: keep-alive\n\n` 保活（防 Nginx/网关 30~60s 掐空闲连接），**并且不取消原 Task 继续等它**，绝不丢事件；响应头加 `X-Accel-Buffering: no` 禁用代理缓冲。
- **【可能的追问与拆招】**：
  - *追问：如果 `prepare()` 阶段（比如会话不存在 404）就失败了，既然已经在后台任务里跑了，怎么把 404 同步返回给 HTTP 接口？*
    - **拆招**：`_ConversationRun` 里有一个 `ready: asyncio.Future[Exception | None]`。后台任务先跑 `prepare()`，成功就 `set_result(None)`，失败就 `set_result(exc)`；主请求协程在返回 `StreamingResponse` 之前会先 `await run.ready`，拿到异常就原样 `raise` 给 FastAPI 全局异常处理器返回 404/409，拿到 `None` 才开始推 SSE 流。

#### Q10：你们怎么向大模型注入“当前时间”，又为什么不直接改写用户消息存进数据库？
- **【考察意图】**：考察对上下文投影、Prompt 污染和中间件设计的细微理解。
- **【参考回答（口语版）】**：
  > 电商分析里用户经常问“上个月 GMV”、“近 7 天转化率”，大模型必须知道每条消息发出时的准确时间。
  > 我们的做法是在 `app/assistant/agents/middleware/message_context.py` 实现了一个 `MessageContextMiddleware`：消息落库时只把接收时间记录在 `HumanMessage.additional_kwargs["received_at"]` 里；每次真正调用 LLM 前，中间件拦截 `request.messages`，用 `message.model_copy(update={"content": [timestamp_block, *content]})` 做**浅拷贝投影**，在发给模型的副本里前置 `"当前时间：{received_at}"`。
  > 这样既让模型精准感知时间，又保证 Checkpoint 和前端历史消息里存的始终是用户的纯净原文，不会被系统注入的提示词污染。
- **【可能的追问与拆招】**：
  - *追问：为什么不把当前时间直接拼在 System Prompt 里？*
    - **拆招**：两个原因：一是跨天多轮对话里，昨天发的消息和今天发的消息对应的时间基准不同，每条用户消息带自己的 `received_at` 更准确；二是把动态变化的时间放进 System Prompt 会破坏大模型服务商（如 DeepSeek）的 **Prefix Cache（KV Cache 缓存命中）**，显著增加 Token 成本和首字延迟。

---

### 维度三：异常边界、性能瓶颈与线上场景题（5 题）

#### Q11：大模型偶尔会产生幻觉（比如编造字段、编造不存在的附件路径、或者把相关性说成因果性），你们在代码和工程上是怎么兜底的？
- **【考察意图】**：考察是否具备“确定性代码兜底 + Prompt 约束”双轨治理意识，而非纯靠 Prompt 祈祷。
- **【参考回答（口语版）】**：
  > 我们坚持“能用代码确定性拦截的，绝不单独依赖 Prompt”：
  > 1. **防编造表和字段**：一方面通过 `SemanticRecallService` 召回权威 PG 目录白名单和真实枚举值；另一方面 SQL 必须经 `execute_sql` 在真实 Doris 上跑通，字段不存在或类型错会直接把错误信息返回给 `Explorer` 修正。
  > 2. **防编造下载附件**：模型按约定在回复里输出 `[[DATAAGENT_ARTIFACT:<absolute_path>]]`，但前端绝不直接信任这个路径。后端在 `project_messages` 投影时，会调用 `DockerSandboxManager.resolve_artifacts()` 校验路径是否在 `/data/<cid>/` 内且文件真实存在可读，越界或不存在的引用直接过滤掉（返回 `None`）。
  > 3. **防统计口径与归因幻觉**：一方面 `Analyst` 必须写 Python 脚本在沙箱里基于真实 CSV 计算，结论可追溯到文件；另一方面引入独立 `Reviewer` 编写独立脚本复算，并在 Prompt（`analyst/prompt.md`, `reviewer/prompt.md`）中强约束区分“已验证事实、统计推断与待验证假设”，缺少因果设计时严禁断言因果。
- **【可能的追问与拆招】**：
  - *追问：如果 LLM 调用工具报错或者超时怎么办？*
    - **拆招**：所有工具（`recall_context`、`execute_sql`、`shell`）都把异常收口成结构化错误字典或明确退出码文本返回给模型，不让异常穿透工具边界炸掉整个图——这样模型能看懂错误原因并自我修正；而模型 API 自身超时（`model_factory.py` 里设了 30 秒且 `max_retries=0`）时，由 `ConversationRunService._execute` 捕获，通过 SSE 下发 `ChatStreamErrorEvent` 提示用户稍后重试，同时 Checkpoint 保留现场供用户点“继续”恢复。

#### Q12：元数据是怎么保持和 Doris 数仓同步的？如果全量导入和增量导入同时触发了怎么办？
- **【考察意图】**：考察数据一致性、增量水位设计与并发互斥能力。
- **【参考回答（口语版）】**：
  > 元数据同步由独立脚本 `scripts/import_metadata.py` 驱动，分全量（`--full`）和增量（`--incremental`）两种模式：
  > - **全量模式**：先校验 `conf/meta_config.yaml` 结构和 Doris 源表存在性，确认无误后清空 PG 元数据目录、水位表和 3 个 ES 索引，重新批量写入并统一 `refresh`（文档 `_id` 用 `uuid5` 确定性生成，支持幂等覆盖）。
  > - **增量模式**：只追加开启了 `index_values` 的字段取值，基于表配置的 `value_index_cursor_column` 读取 `(上次水位, 本次最大水位]` 的新数据，ES 写入成功后才提交新水位；失败重跑时已完成字段保留水位，失败字段从旧水位重试。
  > - **并发互斥**：全量与增量共用同一套 Redis 租约锁（`conf/app_config.yaml` 中 `metadata.redis_url` 指向 Redis DB 4），两种模式互斥运行，避免增量写一半被全量清场。
- **【可能的追问与拆招】**：
  - *追问：如果业务侧有迟到数据（水位比上次旧）或者源表删了数据，增量同步能感知到吗？*
    - **拆招**：不能，这是水位增量模式的固有边界（`README.md` 里也明确说明了）。水位只适合单调递增的新增/更新场景，遇到迟到数据或物理删除，需要定期或在变更后执行全量导入兜底。

#### Q13：如果业务方在沙箱里跑了一个死循环 Python 脚本，或者尝试 `import requests` 外传公司销售数据，系统怎么防御？
- **【考察意图】**：考察安全攻防边界与资源隔离细节。
- **【参考回答（口语版）】**：
  > 这两种场景我们在 `app/sandbox/constants.py` 和 `manager.py` 里都有硬性代码级防线：
  > 1. **防数据外泄**：沙箱容器配置了 `network_mode="none"`，容器内完全没有网卡路由，任何 `requests`/`curl`/直连 Doris 数据库的操作都会直接网络不可达；而且容器内不包含任何业务代码、数据库密码或宿主机挂载目录（连技能文件都是走宿主机 `FilesystemBackend` 虚拟路由，没挂进容器）。
  > 2. **防资源耗尽与死循环**：单条内部命令受 `INTERNAL_COMMAND_TIMEOUT_SECONDS = 60` 超时控制；容器级别硬限 `mem_limit="2g"`、`nano_cpus=2e9`（2 核）、`pids_limit=256`（挡 Fork 炸弹）、`tmpfs /tmp` 限 256MB 且根文件系统只读，单个恶意或死循环脚本最多卡住自己这一个受限容器，绝对拖不垮宿主机和其他用户。
- **【可能的追问与拆招】**：
  - *追问：如果用户在一个会话里反复生成大文件，怎么防止把宿主机磁盘写爆？*
    - **拆招**：应用层限制了单文件最大 50MB（`MAX_FILE_BYTES`），单用户存储配额常量设为 1GB（`MAX_USER_STORAGE_BYTES`）。不过诚实地说，当前 Docker 默认 `local` 卷驱动本身不支持硬配额，我们在 `manager.py` 里预留了 `VOLUME_DRIVER_OPTIONS` 占位符，生产上线需要换成支持配额的存储驱动（如 XFS project quota 或分布式存储）来强制落盘配额。

#### Q14：线上如果出现“用户点了删除会话，但删到一半后端进程重启了”，会不会留下孤儿 Checkpoint 或僵尸沙箱文件？
- **【考察意图】**：考察分布式事务最终一致性与故障恢复能力。
- **【参考回答（口语版）】**：
  > 不会留下僵尸资源，我们在 `app/assistant/services/conversation.py` 和 `tasks.py` 里做了**持久化删除标记 + 幂等清理 + 启动即扫的定时补偿**：
  > 1. 用户点删除时，第一阶段先在 PG `conversations` 表写上 `deletion_requested_at` 时间戳，这个标记是持久化的。
  > 2. 第二阶段按固定顺序执行幂等清理：停 Run → 删 LangGraph Checkpoint → 删沙箱目录（先打 Redis 墓碑）→ 物理删 PG 行。
  > 3. 如果在删完 Checkpoint、还没删沙箱目录时进程崩溃重启，因为 PG 行还在且 `deletion_requested_at IS NOT NULL`，进程重启时 `ConversationTasks.start()` 会**立刻执行首轮扫描**（之后每 300 秒一轮），利用部分索引 `ix_conversations_pending_deletions` 捞出这条记录重跑 `delete_conversation_resources`，把剩下的沙箱目录和数据库行全部补删干净。
- **【可能的追问与拆招】**：
  - *追问：如果过期草稿清理的时候，用户刚好又打开这个草稿开始提问了，会不会把正在聊的会话删掉？*
    - **拆招**：我们在 `delete_conversation_resources` 里做了双重防误删复核：进入清理锁后，先检查 `runs.is_running()`，只要正在跑 Run 就直接跳过本轮；再查库复核 `conversation.is_draft` 仍为真且 `update_at <= cutoff`，如果排队期间用户发了消息（转正式态且刷新了 `update_at`），就会立刻中止删除。

#### Q15：前端聊天页同时渲染几十条消息、多轮工具调用状态和 HTML 报告，前后端契约和异常处理是怎么保证不乱的？
- **【考察意图】**：考察全栈工程规范与 API 契约意识。
- **【参考回答（口语版）】**：
  > 我们做了三项工程化规范：
  > 1. **统一错误协议（RFC 9457 Problem Details）**：在 `main.py` 和 `app/shared/errors/base.py` 里，连 FastAPI 默认的 422 参数校验错误和所有业务异常都统一收口成 `application/problem+json`（含 `type/title/status/detail/instance`），前端 `web/src/api/errors.ts` 只需要写一套错误解析。
  > 2. **OpenAPI 契约强校验**：后端路由与 Pydantic Schema 生成 OpenAPI，通过 `scripts/development/generate_openapi_types.py` 自动生成前端 `web/src/api/generated.ts`，`package.json` 里配了 `contract:check` 校验前后端接口类型一致，防止改了后端字段前端静默崩溃。
  > 3. **前后端统一消息投影**：无论是历史拉取（`GET /ls/{id}`）还是实时 SSE（`updates` 通道），后端都统一走 `app/assistant/messages.py` 的 `project_messages` 投影成相同结构，前端无需维护两套渲染模型。
- **【可能的追问与拆招】**：
  - *追问：SSE 请求期间日志里怎么追踪是哪个用户的哪次请求？*
    - **拆招**：我们用 `ContextVar`（`app/shared/observability/context.py`）结合 `trace.middleware` 注入请求追踪上下文；因为 SSE 流式生成器在 HTTP 路由返回后还会继续执行，我们在三个流式端点里都显式设置了 `context.user_id_ctx.set(str(user_id))`，确保流式期间的每条日志都带着用户标识。

---

### 维度四：项目短板与“反拷打”防御（3 题）

> **面试原则**：千万不要在面试官面前吹牛编造“日活十万、QPS 5000”！诚实承认个人/教学级项目的边界，并顺滑给出**可落地的生产级演进方案**，反而最容易拿高分。

#### Q16：你们现在的认证只是传一个 `X-User-ID` 请求头，这在线上岂不是随便改个 Header 就能冒充 admin？
- **【考察意图】**：测试候选人是否诚实、是否具备生产安全底线思维。
- **【参考回答（口语版）】**：
  > 您看得很准，这确实是当前版本刻意简化的地方。在 `app/identity/api/dependencies.py` 里，目前是通过 `X-User-ID` 请求头选择预定义用户（`admin` / `growth` / `supply_chain`），主要是为了在本地演示时方便快速切换不同 Doris 角色验证数据权限隔离。
  > 如果上生产环境，我会在保持下游 `CurrentUserDep -> User` 契约完全不变的前提下，只替换 `app/identity/` 这一层的鉴权实现：接入企业 SSO / OAuth2 或签发带短时效的 JWT（Access Token + Refresh Token），由鉴权中间件验签后解析出真实的 `user_id`，彻底废弃客户端透传 `X-User-ID`；同时把用户与角色的绑定同步到企业 RBAC 系统。
- **【可能的追问与拆招】**：
  - *追问：那如果管理员修改了某个角色在 Doris 里的密码，现在需要重启服务吗？*
    - **拆招**：是的，目前 `DorisQueryClientRegistry` 把连接池按 `role_name` 缓存在内存字典里，凭据变更需要重启。生产化可以在 `doris_query_identities` 表加一个 `credential_version` 版本号，查询前比对版本号，变化时重建并平滑 `dispose()` 旧连接池。

#### Q17：你们这个项目目前是单机部署的吧？如果现在要水平扩展成 3 个后端实例，哪些地方会立刻出 Bug，怎么改？
- **【考察意图】**：考察分布式系统视角，能否精准定位代码中的“有状态单机假设”。
- **【参考回答（口语版）】**：
  > 对，目前是单进程部署，如果直接水平扩成 3 个实例，至少有**三个点**会出问题，我在读/写代码时也明确梳理过：
  > 1. **最核心的是 `ConversationRunService._runs`（`app/assistant/services/run.py`）**：它是进程内字典，如果请求 `/stream` 打到实例 A，用户刷新页面后 `/events` 或 `/stop` 被负载均衡打到实例 B，实例 B 根本找不到这个 Run。**改法**：短期可在 Nginx/网关层按 `conversation_id` 做一致性哈希粘性路由；长期把事件缓存和停止信号迁到 Redis Streams + Pub/Sub，把 Run 状态存进 Redis。
  > 2. **其次是 `ConversationLifecycleService._deletion_lock`**：目前是进程内 `asyncio.Lock()`，多实例每 5 分钟同时跑 `cleanup_pending_deletions` 会捞到同一批待删会话。**改法**：SQL 捞取改为 PG 的 `SELECT ... FOR UPDATE SKIP LOCKED` 抢占式认领，或者加分布式锁。
  > 3. **最后是 `DockerSandboxManager`**：虽然它已经通过 Redis DB 2 做了跨进程租约协调，但如果多个 Web 实例共用一台远程 Docker 宿主机，8 容器上限和 SSH `MaxSessions` 会成为瓶颈。**改法**：生产环境需要把沙箱底座换成 K8s Pod 池，由 K8s 统一调度算力。
- **【可能的追问与拆招】**：
  - *追问：你们在 `ConversationRunService.start` 里还有没有发现什么并发边界细节？*
    - **拆招**：有！我在看 `run.py` 第 170 行时注意到，等待受理信号目前写的是 `failure = await run.ready`，如果请求在 `prepare()` 还没完成的那几毫秒内突然断连取消，没有像注释里建议的那样包 `asyncio.shield` 并清理 `run.task`，可能会产生竞态。线上修补时应该补齐 `shield` 保护和异常收尾。

#### Q18：你们做过压测或者 LLM 准确率评测（Eval）吗？怎么衡量这个 DataAgent 好不好用、成本高不高？
- **【考察意图】**：考察 AI 工程化落地意识（可观测性、评测体系与成本控制）。
- **【参考回答（口语版）】**：
  > 坦白讲，目前仓库里重点完成了单元测试（`tests/` 下覆盖了 assistant、metadata、query、sandbox、identity 等核心模块）和基础日志追踪（`scripts/trace_report.py`、`scripts/langsmith_server.py`），**还没有建立自动化的黄金评测集（Eval）和大规模并发压测数据**，这是后续工程化最值得补齐的一环。
  > 如果要在团队里上线迭代，我会分三步补齐：
  > 1. **离线评测集（Eval）**：沉淀 100~200 条覆盖电商常见取数与归因的黄金 Case（含标准 SQL、标准指标口径和预期答案），每次改 Prompt、换模型或调 RRF 参数后，自动化跑召回率（Recall@K）、SQL 执行成功率（EX）和答案一致性打分。
  > 2. **Token 与延迟监控**：在模型层统计每次 Run 各角色（Planner/Explorer/Analyst/Reviewer）的 Input/Output Token、Prefix Cache 命中率和耗时分布，针对简单查数做快慢路径分流，并给单次 Run 设置最大步数与 Token 预算熔断。
  > 3. **SQL 与并发保护**：给 `QueryExecutionOptions` 增加单条 SQL 超时与最大导出行数硬上限，避免单个超大查询拖慢整个 Doris 集群。
- **【可能的追问与拆招】**：
  - *追问：如果老板让你把单次分析的成本降 50%，你会从哪几个地方下手？*
    - **拆招**：第一，**异构模型路由**，代码里 `conf/app_config.yaml` 已经支持 `agent.specialists` 单独配模型，可以让 `Explorer`（只做检索和 SQL）用更便宜的小模型，`Planner/Reviewer` 用强模型；第二，**按复杂度跳过非必要角色**，简单取数不触发 `Analyst` 和 `Reviewer`；第三，**优化 Prompt 前缀稳定性**提高 DeepSeek KV Cache 命中率。

---

## 第五部分：考前 10 分钟速记清单

### 1. 必须烂熟于心的关键参数与配置

| 类别 | 参数 / 配置项 | 真实取值 | 所在文件 |
| :--- | :--- | :--- | :--- |
| **服务端口** | 后端 FastAPI / 前端 Vite / PG / ES / Redis / Doris MySQL | `7000` / `7001` / `5432` / `9200` / `6379` / `9030` | `conf/app_config.yaml`, `README.md`, `compose.yml` |
| **数据库分库** | PostgreSQL 三库 / Redis 分库 | PG: `auth`, `meta`, `langgraph`；Redis: DB `2`(沙箱), DB `4`(导入锁) | `docker/postgres/init-databases.sql`, `conf/app_config.yaml` |
| **连接池** | PG & Doris SQLAlchemy 池 / LangGraph Checkpoint 池 | PG&Doris: `pool_size=10, max_overflow=20, pool_recycle=1800, pool_timeout=30`；Checkpoint: `min_size=1, max_size=20, autocommit=True, prepare_threshold=0` | `postgres_client_manager.py`, `doris_client_manager.py`, `app/runtime.py` |
| **模型与超时** | 默认 LLM / 嵌入模型 / 请求超时 | `deepseek-flash`（超时 `30s`, `max_retries=0`）；`BAAI/bge-m3`（`1024` 维，超时 `30.0s`） | `conf/app_config.yaml`, `model_factory.py` |
| **RAG 召回参数** | RRF 常数 / 扩召倍数 / 核心列上限 / 样例数 / ES 并发 | `_RRF_K=60` / `3倍` / `_MAX_RANKED_CONTEXT_COLUMNS=30` / 展示 `3` 条（库存 `10` 条）/ `Semaphore(8)`；精准 boost: `name:8, alias:6, desc:4` | `app/metadata/services/search.py`, `semantic_index.py` |
| **ES 索引名** | 三个语义索引 | `data-agent-column`、`data-agent-metric`、`data-agent-value` | `app/metadata/repositories/{column,metric,value}_index.py` |
| **SQL 流式参数** | 批大小 / 预览行数 / 单格截断 | `batch_size=100` / `sample_rows=5`（上限 100）/ `_SAMPLE_STRING_MAX_CHARS=512` | `app/query/models/execution.py`, `executor.py` |
| **沙箱限制** | CPU / 内存 / PID / 文件 / 卷 / 池上限 / 回收 | `2核` / `2g` / `256` / 单文件 `50MB` / 卷 `1GB` / 最多运行 `8` 个 / 空闲 `600s` 停、`3600s` 删 / 每 `60s` 巡检 / 租约 `60s` / 禁网 `none` | `app/sandbox/constants.py`, `manager.py` |
| **SSE 与后台任务** | SSE 心跳 / 重放窗口 / 清理周期 / 草稿 TTL | 心跳 `15s` / 重放 `512` 条或 `2MB` / 清理每 `300s` 一轮（单批 `100` 条）/ 草稿保留 `1440` 分钟（24h） | `chat.py`, `run.py`, `tasks.py`, `conversation.py` |
| **预定义角色** | 三类电商数据权限角色 | `admin`（全库）、`growth`（16 张增长表）、`supply_chain`（15 张供应链表） | `scripts/bootstrap_users.py`, `README.md` |

### 2. 防踩坑自检表（学生最容易说错的 5 个雷区）

1. **雷区 1：把项目只讲成简单的 Text-to-SQL 工具，讲漏了“归因分析 + 独立审查”闭环**  
   - **真相**：问数（`Explorer` 语义召回 + 安全 SQL 落盘 CSV）只是前半段；项目真正的亮点在于通过共享沙箱把数据交给 `Analyst` 做 Python 统计下钻、归因与自包含 HTML 可视化，再由 `Reviewer` 编写独立脚本复算核验，并严格区分“事实、统计推断与待验证假设”。
2. **雷区 2：说“我们用 Redis 存了聊天消息和 SSE 事件队列”**  
   - **真相**：聊天历史与状态存在 **PostgreSQL `langgraph` 库的 Checkpoint** 里；SSE 滑动重放缓存在**进程内存 `deque`** 里；Redis 只负责**沙箱租约锁（DB 2）和元数据导入互斥锁（DB 4）**。
3. **雷区 3：说“外键补全会递归找出所有关联表”或“只用向量检索”**  
   - **真相**：外键补全**刻意只展开一层**（防星型模型上下文爆炸）；检索是 **ES BM25 全文 + BGE-M3 向量 KNN 的 RRF 混合检索**（且字段取值索引只用全文不用向量）。
4. **雷区 4：说“每个会话起一个独立 Docker 容器，分析完就销毁”**  
   - **真相**：容器按 **`user_id` 持久化复用**，会话按 `/data/<conversation_id>` 目录和独立 UID 隔离；而且是冷创建（写文件不启动），由 `DockerRuntimePool` 控制最多同时运行 8 个容器，空闲 10 分钟停、1 小时删，数据卷保留。
5. **雷区 5：说“我们做了 JWT 鉴权、分布式多机部署和万级 QPS 压测”**  
   - **真相**：当前是 `X-User-ID` 请求头选人、单进程内存 Run 注册表、无压测与自动化 Eval。面试时主动坦承现状并讲清演进路径，比吹牛被问穿强十倍。

### 3. 模拟压力测试题（闭卷口述自测，不给答案）

1. **请画图并口述**：当 `growth` 运营账号问“上个月华东区手机类目下单 GMV 为什么下降了，顺便查一下供应链库存表”，系统从 HTTP 进来到最终回复，每一步经过哪些核心类、触发了哪些安全拦截？
2. **追问细节**：`SemanticResourceRecallService` 里，如果一个字段既被直接检索命中、又是命中指标的依赖字段、同时还是表主键，它的 `inclusion_reasons`、`rank_score` 和 30 条核心名额计数分别怎么算？
3. **故障推演**：假设 `Explorer` 刚在 Doris 上发起一条 50 万行的流式查询，查到第 10 万行时用户在前端点了“停止生成”（`POST /stop`），后端代码从 `ConversationRunService.stop` 一直到 `DorisQueryRepository.stream` 发生了什么？怎么保证 Doris 连接池不被脏连接污染？
4. **并发与架构**：为什么 `ConversationTurnService.start` 要把“写即时标题 + 草稿转正式”放在事务内，而把 `tasks.generate_title` 放在事务外？`ConversationTurnService.resume` 为什么要把 `can_resume_planner` 放在事务外？
5. **系统演进**：如果公司要把这个系统从单机 Demo 推广给 500 名电商运营日常使用（峰值 50 并发分析），请你列出 Top 3 的架构瓶颈，并按投入产出比给出分阶段改造方案。
