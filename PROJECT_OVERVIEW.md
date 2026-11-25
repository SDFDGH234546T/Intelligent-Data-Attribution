# DataAgent Mini 项目概览

## 1. 项目核心定位与业务目标

1. `DataAgent Mini` 是一个面向业务数据分析场景的多智能体（Multi-Agent）智能问数与分析平台，能够将自然语言问题转化为数据发现、只读 SQL 查询、沙箱代码计算、结果审查与可视化/文件报告交付。
2. 系统通过 Planner 统筹委派 Explorer（元数据召回与只读取数）、Analyst（禁网沙箱统计分析与出图）和 Reviewer（口径与产物复核）协同完成端到端分析任务，并通过 SSE 向前端实时流式展示过程与交付物。
3. 业务权限与资源隔离以企业级安全为目标：SQL 查询使用按用户角色映射的独立 Apache Doris 只读账号由数据库侧执行真实鉴权，分析计算运行在按用户和会话隔离的禁网 Docker 沙箱容器中。

---

## 2. 技术栈清单

| 类别 | 组件 / 技术 | 版本 / 说明 | 来源文件 |
| --- | --- | --- | --- |
| **语言与运行时** | Python（后端主应用 / `dbmock`） | `>=3.13`（`.python-version` 指定 `3.13`）；`dbmock` 为 `>=3.12` | `pyproject.toml`, `dbmock/pyproject.toml` |
| | TypeScript / Node.js（前端） | TypeScript `~5.9.3`；沙箱镜像内置 Python `3.14-slim` + Node `22-bookworm-slim` | `web/package.json`, `docker/sandbox/Dockerfile` |
| **Web 与前端框架** | 后端：FastAPI + Uvicorn | `fastapi>=0.135.1`, `uvicorn[standard]>=0.52.0` | `pyproject.toml` |
| | 前端：React + Vite + Tailwind CSS | `react@^19.2.4`, `vite@^7.3.6`, `tailwindcss@^3.4.19`, `react-router-dom@^7.18.4`, `zustand@^5.0.11`, `@radix-ui/*` | `web/package.json` |
| **数据库与搜索引擎** | PostgreSQL | 镜像 `postgres:17-alpine`（分 `auth`、`meta`、`langgraph` 三个库，分别存储身份凭据、元数据目录/水位、会话与 LangGraph Checkpoint） | `docker/compose.yml`, `docker/postgres/init-databases.sql` |
| | Apache Doris（OLAP 业务数仓） | 镜像 `apache/doris:fe-4.0.7` / `be-4.0.7`（默认业务库 `ecommerce`） | `docker/compose.yml` |
| | Elasticsearch | 镜像 `elasticsearch:8.19.10` + 中文分词插件 `elasticsearch-analysis-ik-8.19.10`（字段/指标语义向量检索与取值全文检索） | `docker/elasticsearch/Dockerfile` |
| **缓存与协调** | Redis | 镜像 `redis:8.10.0-alpine`（AOF 持久化），客户端 `redis>=6.4,<7`（用于元数据导入互斥租约锁、沙箱归属租约与维护协调） | `docker/compose.yml`, `conf/app_config.yaml` |
| **消息队列** | 无独立 MQ | 未引入 Kafka/RabbitMQ；后台任务（标题生成、过期草稿/会话清理）采用 Web 单进程异步任务，流式推送基于内存事件缓冲 + SSE | `docs/00_架构.md` |
| **核心第三方 SDK（后端）** | Agent / LLM 编排 | `deepagents>=0.7.1,<0.8`, `langgraph>=1.0.7`, `langgraph-checkpoint-postgres>=3.1.2`, `langchain>=1.2.7`, `langchain-deepseek>=1.1.1`, `langchain-openai>=1.1.7` | `pyproject.toml` |
| | 数据访问 / 解析 / 基础设施 | `sqlalchemy[asyncio]>=2.0.46`, `psycopg[binary,pool]>=3.3.4`, `asyncmy>=0.2.11`, `elasticsearch[async]>=8.19,<9`, `sqlglot>=27.0.0`, `docker>=7.1,<8`, `httpx>=0.28.1`, `cryptography>=46.0.4`, `omegaconf>=2.3.0`, `loguru>=0.7.3` | `pyproject.toml` |
| **核心第三方 SDK（前端）** | 请求、渲染与工具 | `axios@^1.20.0`, `react-markdown@^10.1.0`, `remark-gfm@^4.0.1`, `lucide-react@^0.575.0`, `sonner@^2.0.7` | `web/package.json` |
| **沙箱分析依赖** | Python / Node 数据科学栈 | `duckdb==1.5.5`, `pandas==3.0.5`, `polars==1.43.2`, `pyarrow==25.0.1`, `numpy==2.5.2`, `scipy==1.18.0`, `scikit-learn==1.9.0`, `matplotlib==3.11.1`, `seaborn==0.13.2`, `openpyxl==3.1.5`；Node 侧含 `lodash@4.17.21`, `papaparse@5.5.3` | `docker/sandbox/requirements.txt`, `docker/sandbox/package.json` |
| **工程工具链** | 包管理 / Lint / 测试 | 后端：`uv`, `ruff`, `pyright`, `pytest`；前端：`npm`, `biome`, `vitest` | `pyproject.toml`, `web/package.json` |

---

## 3. 一级 / 二级目录职责说明

| 目录 / 文件 | 核心职责 |
| --- | --- |
| `main.py` | FastAPI 应用入口，装配日志、CORS/Trace 中间件、Problem Details 异常处理与 `/api/v1/users`、`/api/v1/chat`、`/api/v1/chat/attachment` 三组路由。 |
| **`app/`** | **后端核心业务代码**（含 `runtime.py` 生命周期资源装配、`dependencies.py` 依赖注入） |
| ├─ `app/assistant/` | 多智能体与对话核心：含 `agents/`（Planner/Explorer/Analyst/Reviewer 装配）、`api/`（对话与附件路由）、`services/`（会话、Run 控制、SSE、后台清理任务）、`repositories/` 与 `models/`。 |
| ├─ `app/identity/` | 身份与凭据模块：基于 `X-User-ID` 解析用户与角色，管理 Fernet 加密存储的 Doris 查询账号凭据。 |
| ├─ `app/metadata/` | 元数据治理与检索模块：负责 YAML 目录校验、全量/增量导入、水位管理以及 PostgreSQL + ES 混合语义召回。 |
| ├─ `app/query/` | 受控取数模块：通过 `sqlglot` 做只读 SQL 校验、使用角色凭据流式执行 Doris 查询并将结果 CSV 写入会话沙箱。 |
| ├─ `app/sandbox/` | 沙箱运行时模块：管理按用户隔离的 Docker 容器生命周期、数据卷归档、文件/命令执行、以及基于 Redis 的跨进程租约协调。 |
| └─ `app/shared/` | 公共基础设施：`clients/`（Doris/PG/Embedding 客户端）、`config/`、`database/`、`errors/`、`observability/`、`contracts/`。 |
| **`web/`** | **React + TypeScript 前端应用** |
| ├─ `web/src/api/` | Axios 客户端、错误解析及基于后端 OpenAPI 自动生成的类型契约（`generated.ts`）。 |
| ├─ `web/src/features/chat/` | 对话交互、SSE 流式渲染、任务步骤与附件预览核心功能模块。 |
| ├─ `web/src/identity/` | 用户选择状态、会话隔离存储与路由守卫。 |
| └─ `web/src/pages/` | 页面入口（`SelectUser`、`Chat`、`NotFound`）。 |
| **`conf/`** | 应用配置目录：`app_config.yaml`（模型、数据库、ES、Redis、沙箱配置）、`meta_config.yaml`（业务元数据目录定义）及 `.env` 模板。 |
| **`resources/assistant/`** | 静态提示词与技能资源：包含 `planner`、`explorer`、`analyst`、`reviewer` 四个角色的提示词、`title.md` 以及只读挂载进沙箱的 Analyst 技能文件。 |
| **`docker/`** | 本地与容器化部署配置：`compose.yml`（与根目录 `compose.yml` 一致）及 `elasticsearch/`、`postgres/`、`sandbox/` 构建上下文。 |
| **`scripts/`** | 运维与研发脚本：建表（`init_db.py`）、预置用户与 Doris 授权（`bootstrap_users.py`）、元数据全量/增量导入（`import_metadata.py`）、OpenAPI 类型生成、本地 LangSmith Trace 观测服务（`langsmith_server.py`）。 |
| **`dbmock/`** | 独立 Git 子模块（含 Git LFS 数据），用于向 Doris 生成仿真电商业务数据（`ecommerce`）。 |
| **`docs/`** | 分模块架构与设计文档（`00_架构.md` 至 `06_沙箱.md`）。 |

---

## 4. 依赖的外部服务与中间层 API

1. **大语言模型（LLM）API**
   - 默认配置为 **DeepSeek Chat Completions API**（`https://api.deepseek.com`，模型 `deepseek-flash`，通过 `langchain-deepseek` 调用）。
   - 同时支持接入任意 **OpenAI 兼容 Chat Completions API**（通过 `langchain-openai` 在 `conf/app_config.yaml` 的 `lm_config.models` 中扩展配置，并可为 Planner 与各 Specialist 分别指定）。
2. **文本向量化（Embedding）API**
   - 默认配置为 **SiliconFlow（硅基流动）OpenAI 兼容 Embeddings API**（`https://api.siliconflow.cn/v1`，模型 `BAAI/bge-m3`，1024 维），用于元数据字段/指标的向量生成与语义召回。
3. **Docker Engine API（容器运行时）**
   - 通过 Python `docker` SDK 调用本机或远程 Docker Daemon（支持 `SANDBOX_DOCKER_HOST` 配置 `ssh://` 或 `tcp://`），动态拉起、执行和回收 `dataagent-sandbox:latest` 禁网分析容器及数据卷。
4. **内部数据与检索中间层服务**
   - **Apache Doris**（MySQL 协议 `9030` 端口）：业务数据查询引擎与实际权限控制层（管理账号负责建角色/授权与元数据校验，查询账号负责只读 SQL 执行）。
   - **PostgreSQL**（`5432` 端口）：承载 `auth`、`meta`、`langgraph` 三个关系库。
   - **Elasticsearch**（HTTP `9200` 端口）：承载元数据向量检索与字段取值全文检索索引。
   - **Redis**（`6379` 端口）：DB 4 用于元数据导入分布式租约锁，DB 2（可通过 `SANDBOX_REDIS_URL` 覆盖）用于沙箱归属租约与维护协调。
5. **可选可观测性外部 API（开发/排障用）**
   - **LangSmith API**：支持通过 `LANGSMITH_TRACING` / `LANGSMITH_API_KEY` / `LANGSMITH_ENDPOINT` 上报 LangGraph 运行 Trace，并配套有独立本地查询服务 `scripts/langsmith_server.py`（默认端口 `8010`，不影响主应用运行）。
