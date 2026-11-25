# DataAgent Mini 本地启动前置条件与入口说明

## 1. 必须配置的环境变量

### 后端：`conf/.env`（注意不是项目根目录 `.env`）

配置加载代码 `app/shared/config/app_config.py` 固定读取 **`conf/.env`**（模板见 `conf/.env.example`），并通过 `OmegaConf` 注入 `conf/app_config.yaml` 后由 Pydantic 严格校验：

| 变量名 | 是否必填 | 校验约束 / 默认值 | 用途 |
| --- | --- | --- | --- |
| `POSTGRES_PASSWORD` | **必填** | 非空字符串 | PostgreSQL 密码（`auth`、`meta`、`langgraph` 三个库共用） |
| `DORIS_ADMIN_PASSWORD` | **必填** | 非空字符串 | Apache Doris 管理账号密码（元数据校验、建角色/授权） |
| `DORIS_CREDENTIAL_ENCRYPTION_KEY` | **必填** | **固定 44 字符**（Fernet 密钥） | 加密存储 Doris 查询角色密码；通过 `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` 生成 |
| `DEEPSEEK_API_KEY` | **必填**（默认模型） | 非空字符串 | `lm_config.models` 中默认 DeepSeek 模型 API 密钥（切换其他模型时对应替换为相应变量） |
| `SILICONFLOW_API_KEY` | 可选（代码允许 `None`，在线检索必填） | `SecretStr \| None` | 默认 `BAAI/bge-m3` 向量化服务 API 密钥 |
| `SANDBOX_REDIS_URL` | 可选 | 默认 `redis://127.0.0.1:6379/2` | 沙箱归属租约与协调 Redis 地址 |
| `SANDBOX_DOCKER_HOST` | 可选 | 默认空（连接本机 Docker） | 远程 Docker Daemon 地址（如 `ssh://...` 或 `tcp://...`） |

> 提示：当前 `conf/app_config.yaml` 中 Doris、PostgreSQL、Elasticsearch 与 `metadata.redis_url` 默认填写了远端 IP（`119.45.106.89`）；若完全使用本地 Docker 基础服务，需将对应 `host` 改为 `127.0.0.1`。

### 前端：`web/.env`

模板见 `web/.env.example`，由 `web/vite.config.ts` 读取：

- `VITE_APP_PROXY`：可选，默认 `http://localhost:7000`，将前端 `/api` 请求代理至后端。

### 造数子模块（仅本地生成 Doris 示例数据时）：`dbmock/.env`

模板见 `dbmock/.env.example`：

- `DB_HOST`（`127.0.0.1`）、`DB_PORT`（`9030`）、`DB_HTTP_PORT`（`8040`）、`DB_USER`（`atguigu`）、`DB_PASSWORD`（`123123`）、`DB_NAME`（`ecommerce`）。

---

## 2. 需要提前拉起的本地依赖与初始化脚本

### 第一步：安装依赖

```bash
uv sync
npm --prefix web ci
```

### 第二步：拉起基础服务与构建沙箱镜像

执行 `docker compose -f docker/compose.yml up -d`（编排见 `docker/compose.yml`），会启动/构建：

1. **PostgreSQL 17**（`5432`）：首次建卷时自动执行 `docker/postgres/init-databases.sql` 创建 `auth`、`meta`、`langgraph` 三个库。
2. **Elasticsearch 8.19.10 + IK 分词插件**（`9200`）。
3. **Redis 8.10.0**（`6379`，开启 AOF）。
4. **Apache Doris 4.0.7**（`doris-fe` `8030/9010/9030`、`doris-be` `8040/9050` 及一次性 `doris-init` 创建管理员账号 `atguigu`）。
5. **沙箱镜像** `dataagent-sandbox:latest`（`replicas: 0`，仅构建镜像供运行时按需拉起禁网分析容器）。

### 第三步：按顺序执行初始化脚本

1. **（可选，本地空库时）生成 Doris 业务数据**：
   - 拉取子模块与 LFS 数据：`git submodule update --init && git -C dbmock lfs pull`
   - 在 `dbmock/` 下执行 `uv sync` → `uv run scripts/init_db.py`（重建 `ecommerce` 库）→ `uv run main.py --start-month 2026-01 --end-month 2026-08`。
2. **（可选，重建 PG 库时）初始化 PostgreSQL 库**（`scripts/init_db.py`）：
   - 命令：`uv run -m scripts.init_db`
   - **注意**：该脚本会先 `DROP DATABASE` 再 `CREATE DATABASE` 重建 `auth`、`meta`、`langgraph`，仅用于首次/重置环境，已有数据时慎用。
3. **初始化预置用户与 Doris 只读角色（必须）**（`scripts/bootstrap_users.py`）：
   - 命令：`uv run -m scripts.bootstrap_users`
   - 动作：初始化 `auth` 业务表；在 Doris 中创建 `dataagent_admin`、`dataagent_growth`、`dataagent_supply_chain` 三个只读角色与独立查询账号并授予表权限；将随机密码 Fernet 加密写入 PG `auth` 库并发布 `admin` / `growth` / `supply_chain` 三个应用用户（幂等可重跑）。
4. **导入元数据与构建 ES 索引（必须，可在后端启动前或后执行）**（`scripts/import_metadata.py`）：
   - 命令：`uv run -m scripts.import_metadata --full`（默认读取 `conf/meta_config.yaml`）
   - 动作：校验 YAML 与 Doris 源表，抢占 Redis 导入锁，全量写入 PG `meta` 目录表并构建 ES 字段、指标、字段取值索引。

---

## 3. 启动入口与启动时初始化顺序

### 后端入口：`main.py`

启动命令：`uv run main.py`（或 `make run`，默认监听 `0.0.0.0:7000`；Windows 下通过 `app.shared.async_runtime:create_event_loop` 指定事件循环以兼容 `psycopg` 异步）。

启动按两个阶段依次执行初始化：

#### 阶段一：模块导入与 FastAPI 应用装配（`_create_app()`）

1. **加载全局配置**：导入 `cfg` 时触发 `_load_config()`，读取 `conf/.env` 与 `conf/app_config.yaml` 并完成 Pydantic 校验。
2. **初始化日志**：调用 `setup_logger()` 配置 Loguru 输出与滚动策略。
3. **创建应用实例**：`FastAPI(lifespan=lifespan, responses=_ERROR_RESPONSES)`，将 `422` 与 `default` 错误响应统一声明为 `ProblemDetails`。
4. **注册中间件**（`_register_middlewares`）：先注册 `trace.middleware`，再注册 `CORSMiddleware`（因中间件栈后进先出，实际请求流为 `CORS → trace → router`）。
5. **注册全局异常处理器**：`register_exception_handlers(app)`。
6. **注册路由**（`_register_routes`）：
   - `/api/v1/users`（用户与身份）
   - `/api/v1/chat`（会话、对话流式执行与控制）
   - `/api/v1/chat/attachment`（沙箱附件预览/下载）

#### 阶段二：Uvicorn 触发 `lifespan` 运行时资源初始化（`app/runtime.py`）

1. **构造资源并登记退出栈**（`_create_resources(stack)`）：依次实例化 14 项资源并立即向 `AsyncExitStack` 注册逆序 `close` 回调：
   - 3 个 SQLAlchemy 异步引擎/会话管理器（`auth`、`meta`、`assistant`）
   - `DorisQueryClientRegistry`（按角色管理的 Doris 连接注册表）
   - `EmbeddingClient`（向量化 HTTP 客户端）
   - `AsyncElasticsearch` 客户端
   - `psycopg_pool.AsyncConnectionPool`（`min_size=1, max_size=20, open=False, autocommit=True, prepare_threshold=0`）及 `AsyncPostgresSaver`
   - `DockerSandboxManager`、`SemanticRecallHandler`、`AgentManager`、`ConversationRunService`、`ConversationLifecycleService`、`ConversationTasks`
2. **打开 Checkpoint 连接池**：`await checkpoint_pool.open(wait=True)`。
3. **初始化 LangGraph 表**：`await checkpointer.setup()`。
4. **初始化沙箱管理器**：`await sandbox.init()`（连接 Docker Daemon 与 Redis 协调层）。
5. **初始化多智能体**：`await agents.init()`（构建 LLM 客户端并加载 `resources/assistant/` 静态提示词）。
6. **业务 ORM 建表**：依次对 `auth`、`meta`、`langgraph` 执行 `await postgres.init_tables()`。
7. **启动后台异步任务**：`resources.tasks.start()`（启动过期草稿及待删除会话定期清理）。
8. **挂载至应用状态**：`app.state.resources = resources`，开始对外提供服务；进程退出或启动中途失败时，按 `AsyncExitStack` 逆序释放全部已建资源。

### 前端入口：`web/src/main.tsx`

启动命令：`npm --prefix web run dev`（或 `make web`，通过 Vite 启动，默认访问 `http://localhost:7001`，挂载 React 根节点并渲染 `App`）。
