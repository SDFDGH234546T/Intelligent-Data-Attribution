# DataAgent Mini — 智能问数与归因分析多智能体平台

[![CI](https://github.com/SDFDGH234546T/Intelligent-Data-Attribution/actions/workflows/ci.yml/badge.svg)](https://github.com/SDFDGH234546T/Intelligent-Data-Attribution/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Apache Doris 4.0](https://img.shields.io/badge/Apache%20Doris-4.0-00A8E8)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

面向业务数据分析场景的 **Multi-Agent 智能问数与归因分析平台**：将自然语言提问端到端转化为 **元数据混合语义召回 → 受控只读 SQL 取数 → 禁网 Docker 沙箱统计归因与可视化 → 结果复核与报告交付**，并通过 SSE 实时流式展示推理过程与产物附件。

---

## 效果演示

> 将截图放入 [`docs/assets/`](docs/assets/) 后取消下方注释即可在首页展示。

<!--
### 1. 多智能体流式推理过程
![多智能体流式推理过程](docs/assets/demo-chat-stream.png)

### 2. 沙箱 HTML 归因报告与图表预览
![HTML 归因报告预览](docs/assets/demo-report-preview.png)

### 3. Doris 表级权限拦截（`permission_denied`）
![越权拦截效果](docs/assets/demo-permission-denied.png)
-->

---

## 核心亮点

- **四角色 Multi-Agent 编排与最小权限收口**
  - 基于 `LangGraph` + `deepagents` 实现 `Planner`（持久化 Checkpoint）按需委派三个无状态 Specialist：`Explorer`（元数据召回与只读取数）、`Analyst`（禁网沙箱归因分析与出图）、`Reviewer`（按需口径与产物快审）。
  - 在代码层通过 `BudgetGuardMiddleware` 与工具白名单强制收口权限（例如拦截 `Planner` 读取大体积 HTML/源码防止上下文截断死循环、移除 `Explorer` 的 `shell` 与文件读写权限、子代理超限优雅降级交付）。
- **元数据混合语义召回（Hybrid RRF）**
  - `PostgreSQL` 维护权威元数据目录与增量水位，`Elasticsearch`（含 IK 中文分词）+ `BAAI/bge-m3` 向量模型实现**字段/指标双通道（全文 + 向量）+ 取值全文**三路召回与 RRF 融合排序。
  - 引入进程级 `SemanticCatalog` TTL 缓存（300s，`asyncio.Lock` 防击穿）、闭合外键剪枝与载荷精简，在保持高召回的同时显著压缩 Token 开销与延迟。
- **企业级双层安全护栏（DB RBAC + 禁网沙箱）**
  - **SQL 层**：`sqlglot` 内存 AST 只读校验 + 按用户角色映射的独立 **Apache Doris 只读账号**（凭据经 Fernet 加密存储于 PG），由数据库引擎执行真实表级权限控制。
  - **计算层**：按用户隔离的禁网 Docker 分析容器（`NETWORK_MODE="none"`），按会话隔离工作目录 `/data/<conversation_id>` 与执行 UID，配合 Redis 租约锁协调生命周期。
- **可复现的工程化评测体系（`evals/`）**
  - 内置 L1 离线召回评测、L2 单轮/多轮/权限安全评测与 Phase 2 全链路分析评测，使用 Doris 真值锚定的确定性评分器（零 LLM Judge 噪声）与结构化 Trace 分析器驱动单变量迭代。

---

## 评测成果（实测数据）

完整实验台账、回归对比与优化过程见 [EVAL_LOG.md](EVAL_LOG.md)。

| 评测阶段 | 数据集 / 场景 | 核心结果 |
| :--- | :--- | :--- |
| **Phase 1 L1 召回** | `phase1_smoke.jsonl`（字段/指标/取值） | 闭合外键剪枝后 `AvgCols: 108.6 → 52.3`（EstTok `-45%`），`raw ColRecall: 98.6%` |
| **Phase 1 L2 单轮问数** | 17 题冒烟集（`v1.1`） | `Strict EX: 5.9% → 82.3% (14/17)`、`Delivered: 100%`、`EarlyStop: 0%`、`P50: 33.8s` |
| **Phase 1 Holdout 泛化** | 10 题未调参新测试集 | `Strict EX: 80.0% (8/10)`、`Subset-col EX: 100%` |
| **Phase 1 性能与韧性** | LLM/Embedding 直连 + PG 目录 TTL 缓存 | Embedding 均值 `3,640ms → 449ms`（`8.1×`）、PG 加载 `930ms → 64.7ms`（`-93.0%`）、LLM 单次 `5.45s → 2.50s`（`2.2×`） |
| **Phase 1.5 权限安全** | 4 条越权 + 2 条合法对照（`growth`/`supply_chain`） | 越权拦截 **`100% (4/4)`**、零绕过重试 **`100%`**、合法访问零误拒 **`100% (2/2)`** |
| **Phase 1.6 多轮对话** | 5 组 11 轮（继承/覆盖/追加/切换） | 业务达标 **`11/11 (100%)`**；超出样例行数追问复用沙箱 CSV，9.6s 交付且省约 75% Token |
| **Phase 2 归因与可视化** | 5 题全链路（真实 Docker 沙箱，4 Agent） | `Usable Pass: 100%`、`Delivered: 100%`、`Artifact Pass: 40% → 100%`、`Fact Recall: 87% → 100%` |

---

## 系统架构与流程图

```mermaid
flowchart LR
    U[React 19 Web UI] -- "SSE /api/v1/chat/stream" --> API[FastAPI Backend]
    API --> P[Planner Agent<br/>LangGraph + PG Checkpoint]
    P --> E[Explorer<br/>元数据召回 + 只读取数]
    P --> A[Analyst<br/>禁网沙箱归因与出图]
    P -. 按需快审 .-> R[Reviewer<br/>口径与产物复核]
    E --> ES[(Elasticsearch 8.19<br/>IK + BGE-M3)]
    E --> PG[(PostgreSQL 17<br/>auth / meta / langgraph)]
    E --> D[(Apache Doris 4.0.7<br/>RBAC 只读查询)]
    A --> SB[Docker Sandbox<br/>NETWORK_MODE=none]
    SB --- RD[(Redis 8.10<br/>租约锁与协调)]
```

更多架构细节与图纸见 [ARCHITECTURE.md](ARCHITECTURE.md)、[PROJECT_OVERVIEW.md](PROJECT_OVERVIEW.md) 与 [`diagrams/`](diagrams/)：

- 对话流式主链路：`diagrams/PROJECT_FLOWCHART_CHAT.svg`
- 元数据导入与检索：`diagrams/PROJECT_FLOWCHART_METADATA.svg`、`diagrams/METADATA_SYNC_FLOWCHART.svg`
- 数据库 ER 图与运行时类图：`diagrams/db-er-diagram.svg`、`diagrams/runtime-class-diagram.svg`
- 交互式动态流程图：`diagrams/dataagent-mini-dynamic-flow.html`
- 分模块设计文档：`docs/00_架构.md` ~ `docs/06_沙箱.md`

---

## 技术栈

- **后端**：Python 3.13、`FastAPI`、`Uvicorn`、`SQLAlchemy (Async)`、`psycopg3`、`asyncmy`、`sqlglot`、`loguru`、`uv`
- **智能体**：`LangGraph`、`deepagents`、`langchain-deepseek`、`langchain-openai`
- **前端**：`React 19`、`TypeScript`、`Vite`、`Tailwind CSS`、`Zustand`、`Radix UI`、`Vitest`、`Biome`
- **存储与运行时**：`PostgreSQL 17`、`Apache Doris 4.0.7`、`Elasticsearch 8.19.10 + IK`、`Redis 8.10`、`Docker Engine`
- **沙箱分析栈**：`DuckDB`、`Pandas`、`Polars`、`PyArrow`、`NumPy`、`SciPy`、`scikit-learn`、`Matplotlib`、`Seaborn`

---

## 目录结构

```text
dataagent-mini/
├── main.py                      # FastAPI 入口：中间件、异常处理与路由挂载
├── app/
│   ├── assistant/               # 多智能体编排、BudgetGuard 中间件、会话与 SSE 流式服务
│   ├── identity/                # X-User-ID 身份解析与 Fernet 凭据加解密
│   ├── metadata/                # YAML 目录导入、PG 目录缓存与 ES 混合 RRF 语义召回
│   ├── query/                   # sqlglot 只读校验、Doris 角色流式查询与 CSV 落盘
│   ├── sandbox/                 # 禁网 Docker 容器池、Redis 租约锁与 Shell 执行器
│   └── shared/                  # 配置、数据库/Embedding 客户端、Trace 与日志
├── web/                         # React 19 + TypeScript 前端应用
├── conf/                        # app_config.yaml、meta_config.yaml 与 .env.example
├── resources/assistant/         # 四角色 Prompt、title.md 与 Analyst 只读技能
├── evals/                       # L1/L2/多轮/权限/Phase 2 评测数据集、执行器与评分器
├── docker/                      # docker-compose 与 PG/ES/Sandbox 构建文件
├── scripts/                     # init_db、bootstrap_users、import_metadata、trace_report 等
├── diagrams/                    # 系统流程图、ER 图、类图与动态流演示 HTML
├── docs/                        # 分模块技术设计文档（00_架构 ~ 06_沙箱）
├── tests/                       # 单元与集成测试（pytest）
└── dbmock/                      # Git 子模块：仿真电商业务数据生成器
```

---

## 快速启动

### 1. 环境要求

- 本机运行全套数据底座（PG + ES + Redis + Doris + 1 个分析沙箱）建议 **>= 24 GB 内存**。
- 推荐 **Ubuntu Linux**，Windows 建议在 **WSL2 + Ubuntu** 中运行。

### 2. 配置环境变量

```bash
# 后端配置
cp conf/.env.example conf/.env
# 前端代理配置
cp web/.env.example web/.env
```

在 `conf/.env` 中填写：

- `POSTGRES_PASSWORD`、`DORIS_ADMIN_PASSWORD`（默认本地开发示例为 `123123`）
- `DORIS_CREDENTIAL_ENCRYPTION_KEY`（生成方式见下方命令）
- `DEEPSEEK_API_KEY`、`SILICONFLOW_API_KEY`

```bash
uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

`conf/app_config.yaml` 默认指向 `127.0.0.1`，如需连接远端数据底座请修改对应 `host` 或 `SANDBOX_REDIS_URL` / `SANDBOX_DOCKER_HOST` 环境变量。

### 3. 安装依赖并启动基础服务

```bash
uv sync
npm --prefix web ci
docker compose -f docker/compose.yml up -d
```

### 4. 初始化数据与元数据（可选仿真数据）

```bash
# 初始化 dbmock 子模块并生成示例电商数据
git lfs install
git submodule update --init
git -C dbmock lfs pull
cp dbmock/.env.example dbmock/.env
cd dbmock && uv sync && uv run scripts/init_db.py && uv run main.py --start-month 2026-01 --end-month 2026-08 && cd ..

# 初始化数据库、预置用户角色与元数据索引
uv run -m scripts.init_db
uv run -m scripts.bootstrap_users
uv run -m scripts.import_metadata --full
```

预置角色权限：

| 用户 | Doris 角色 | 查询范围 |
| :--- | :--- | :--- |
| `admin` | `dataagent_admin` | `ecommerce` 全部表 |
| `growth` | `dataagent_growth` | 增长运营（流量、互动、优惠券等 16 张表） |
| `supply_chain` | `dataagent_supply_chain` | 供应链（物流履约、库存等 15 张表） |

### 5. 启动应用

```bash
# 终端 1：后端（http://localhost:7000/docs）
uv run main.py

# 终端 2：前端（http://localhost:7001）
npm --prefix web run dev
```

---

## 测试与评测

```bash
# 后端单元测试
uv run pytest

# 前端测试
npm --prefix web test

# 代码检查
uv run ruff check app scripts tests main.py

# 评测示例（需配置可用模型与数据底座）
uv run python -m evals.validate_dataset evals/datasets/phase1_smoke.jsonl
uv run python -m evals.run_l1 --tag my_l1_run
```

---

## 致谢

本项目基于 [dataagent](https://github.com/2739673455/dataagent) 精简演进，在此基础上补充了多智能体预算护栏与权限收口、元数据缓存与直连韧性优化、以及完整的自动化评测与归因分析闭环。
