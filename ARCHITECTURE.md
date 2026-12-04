# DataAgent Mini 架构上下文（ARCHITECTURE.md）

> 本文档仅包含经代码核实的事实，面向开发与 Agent 上下文复用。

---

## 1. 架构概览

`DataAgent Mini` 是面向业务数据分析的多智能体问数与分析平台，采用 **前后端分离 + 单进程异步 Web + 禁网 Docker 分析沙箱 + 多数据存储分层** 架构：

- **前端**：React 19 + TypeScript + Vite + Tailwind CSS + Zustand（默认端口 `7001`，`/api` 代理至后端 `7000`）。
- **后端**：Python 3.13 + FastAPI + Uvicorn（单进程事件循环，默认端口 `7000`）。
- **智能体编排**：`deepagents` + `langgraph` + `langchain-deepseek` / `langchain-openai`。Planner 持 `AsyncPostgresSaver` Checkpoint，按需委派 3 个无 Checkpoint 的 Specialist（`explorer`、`analyst`、`reviewer`）。
- **存储与中间层**：
  - **PostgreSQL 17**：拆分为 `auth`（用户与 Fernet 加密的 Doris 凭据）、`meta`（元数据目录与取值增量水位）、`langgraph`（`conversations` 目录表 + LangGraph Checkpoint 表）。
  - **Apache Doris 4.0.7**：OLAP 业务数仓（默认库 `ecommerce`）与实际 SQL 权限控制层。
  - **Elasticsearch 8.19.10 + IK 分词**：字段/指标语义向量检索 + 字段取值全文检索。
  - **Redis 8.10.0**：DB 4 元数据导入互斥租约锁；DB 2（可由 `SANDBOX_REDIS_URL` 覆盖）沙箱归属租约与协调。
  - **Docker Engine**：按用户隔离禁网分析容器（`dataagent-sandbox:latest`，`NETWORK_MODE="none"`），按会话隔离工作目录 `/data/<conversation_id>` 与执行 UID。
- **外部 API**：DeepSeek / OpenAI 兼容 Chat Completions API、SiliconFlow 兼容 Embeddings API（默认 `BAAI/bge-m3`，1024 维）；可选 LangSmith Trace。

---

## 2. 目录地图

```text
dataagent-mini/
├── main.py                      # FastAPI 入口：日志、CORS/Trace 中间件、Problem Details 异常、三组路由
├── app/
│   ├── runtime.py               # lifespan 生命周期：构造/初始化/逆序释放 14 项 WebResources
│   ├── dependencies.py          # 从 app.state.resources 提取 WebResourcesDep
│   ├── shared/                  # 配置加载(app_config.py)、PG/Doris/Embedding 客户端、RFC 9457 错误、Trace/日志
│   ├── identity/                # X-User-ID 依赖注入、users & doris_query_identities ORM、Fernet 凭据加解密
│   ├── metadata/                # YAML 目录导入(全量/增量水位)、PG 目录 + ES 混合 RRF 语义召回
│   ├── query/                   # sqlglot 只读 SQL 校验、角色专属 Doris 流式查询、CSV 落盘沙箱
│   ├── assistant/               # 会话 CRUD、后台 Run 注册表与 SSE 缓冲、Planner/Specialist 图装配与工具封装
│   └── sandbox/                 # Docker 容器池、Redis 租约协调、DockerSandboxBackend 与 Shell 执行器
├── conf/
│   ├── app_config.yaml          # 唯一生效的应用配置文件
│   ├── .env                     # 唯一生效的后端环境变量文件（模板：conf/.env.example）
│   └── meta_config.yaml         # 业务元数据目录定义
├── resources/assistant/         # planner/explorer/analyst/reviewer 提示词、title.md、Analyst 只读技能
├── docker/                      # compose.yml 与 postgres / elasticsearch / sandbox 构建上下文
├── scripts/                     # init_db.py、bootstrap_users.py、import_metadata.py、langsmith_server.py
├── dbmock/                      # Git 子模块（含 LFS 数据），用于生成 Doris ecommerce 示例数据
└── web/                         # React 前端（src/api、src/features/chat、src/identity、src/pages）
```

> 注意：仓库中若存在 `app/app_config.py`、`app/app_config.yaml` 或根目录 `.env`，均未被后端加载，属于无效副本。

---

## 3. 启动方式

### 3.1 必须配置

1. **后端 `conf/.env`**（由 `app/shared/config/app_config.py` 固定读取）：
   - `POSTGRES_PASSWORD`、`DORIS_ADMIN_PASSWORD`
   - `DORIS_CREDENTIAL_ENCRYPTION_KEY`（固定 44 字符 Fernet 密钥）
   - `DEEPSEEK_API_KEY`（默认 LLM）、`SILICONFLOW_API_KEY`（在线检索 Embedding）
   - 可选覆盖：`SANDBOX_REDIS_URL`（默认 `redis://127.0.0.1:6379/2`）、`SANDBOX_DOCKER_HOST`（默认连本机 Docker）
2. **后端 `conf/app_config.yaml`**：确认 Doris / PG / ES / Redis 的 `host` 与目标环境（本地或远端）一致。
3. **前端 `web/.env`**：可选配置 `VITE_APP_PROXY=http://localhost:7000`。

### 3.2 启动与初始化顺序

```bash
# 1. 安装依赖
uv sync && npm --prefix web ci

# 2. 拉起基础设施并构建沙箱镜像
docker compose -f docker/compose.yml up -d

# 3. （可选，首次/重置环境）初始化 PG 库（注意：会先 DROP 再 CREATE）
uv run -m scripts.init_db

# 4. 初始化预置用户（admin / growth / supply_chain）与 Doris 只读角色（幂等）
uv run -m scripts.bootstrap_users

# 5. 全量导入元数据并构建 ES 索引
uv run -m scripts.import_metadata --full

# 6. 启动后端（:7000）与前端（:7001）
uv run main.py
npm --prefix web run dev
```

### 3.3 后端启动初始化序列

1. **模块装配（`main.py::_create_app`）**：加载 `cfg` → `setup_logger()` → 创建 `FastAPI(lifespan=lifespan)` → 注册中间件（实际顺序 `CORS → trace → router`）→ 注册全局异常处理器 → 挂载 `/api/v1/users`、`/api/v1/chat`、`/api/v1/chat/attachment`。
2. **运行时装配（`app/runtime.py::lifespan`）**：构造 14 项 `WebResources` 并逐个登记 `AsyncExitStack` 逆序清理 → `checkpoint_pool.open(wait=True)` → `checkpointer.setup()` → `sandbox.init()` → `agents.init()` → 3 个 PG 库 `init_tables()` → `tasks.start()`（启动定时清理循环）→ 挂载至 `app.state.resources`。

---

## 4. 核心数据流（`POST /api/v1/chat/stream`）

1. **鉴权与会话受理**：
   - `X-User-ID` 经 `_get_current_user` 查 PG `auth.users`（缺头或不存在返回 401）。
   - `ConversationTurnService.start` 定义 `prepare()` 回调，在短事务内校验 `conversations` 归属、将草稿转正式并写入前 64 字即时标题；事务外投递后台标题生成任务。
2. **后台 Run 与 SSE 流**：
   - `ConversationRunService.start` 校验 `(user_id, conversation_id)` 无并发 Run（否则 409），同步注册 `_ConversationRun` 并 `create_task(_execute)`，等待 `prepare()` 完成后返回 `_consume(run, 0)`。
   - `_stream_run_events` 消费共享内存缓存（上限 512 条 / 2MB），每 15 秒无事件发送 `: keep-alive\n\n` 心跳。
3. **多智能体执行与工具链路（`run_agent_turn`）**：
   - `AgentManager.create_planner` 获取 `DockerSandboxBackend` 并编译 Planner + 3 个子图；通过 `planner.astream(stream_mode=["updates", "custom", "messages"])` 驱动执行，自动读写 PG `langgraph` Checkpoint。
   - **元数据召回（`recall_context`）**：短会话读 PG `meta` 完整目录 → 并发请求 Embedding API + ES（上限 8 并发，单路失败降级 `partial`）→ 组装 `表 -> 列 -> 取值` 与指标上下文。
   - **只读取数（`execute_sql`）**：从 `runtime.config["configurable"]` 强取 `user_id`/`conversation_id` → 短事务解密 `auth.doris_query_identities` → `sqlglot` 内存校验 → 角色专属 Doris 连接池流式查询 → CSV 写入沙箱并返回摘要（Doris 拒权返回 `code: "permission_denied"`）。
   - **沙箱计算（`shell`）**：通过 `DockerSandboxBackend.run_shell` 在禁网容器内以会话 UID 执行脚本并产出报告/图表。

---

