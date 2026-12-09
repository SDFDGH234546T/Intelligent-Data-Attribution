# DataAgent Mini 新服务器从零部署方案

> 本文档面向**全新 Linux 服务器从零部署**，并与 [EVAL_OPTIMIZATION_PLAN.md](EVAL_OPTIMIZATION_PLAN.md) 的分阶段评测节奏严格对齐：
> - **阶段 A（评测前）**：仅部署数据与检索底座（PostgreSQL + Elasticsearch/IK + Redis + Apache Doris + `ecommerce` 示例数据 + 元数据索引），即可跑通 Phase 1（L1 召回 + L2 远程 Doris EX 评测）与优化闭环。
> - **阶段 B（优化达标后）**：再部署禁网分析沙箱镜像、FastAPI 后端、React 前端静态产物与 Nginx 反向代理（含 SSE 流式配置），支撑 Phase 2/3 及正式上线。

---

## 1. 服务器选型与前置要求

### 1.1 最低硬件配置

根据 `docker/compose.yml` 实际资源开销（Elasticsearch `mem_limit: 4g`、Doris FE 堆 2G、Doris BE 4~6G、PG/Redis ~1G、Phase 2+ 沙箱容器预留 2~4G）：

| 资源项 | 最低要求（Phase 1 底座） | 推荐配置（含 Phase 2/3 沙箱上线） |
| --- | --- | --- |
| **操作系统** | Ubuntu 22.04 / 24.04 LTS（或 Debian 12 / Rocky 9，x86_64） | Ubuntu 24.04 LTS (x86_64) |
| **CPU** | 4 vCPU | 8 vCPU |
| **内存** | **16 GB**（8 GB 跑 Doris BE + ES 极易 OOM） | 32 GB |
| **磁盘** | 60 GB SSD（含镜像、Doris 数据与日志） | 100 GB+ SSD |
| **网络** | 可访问外网（拉取 Docker 镜像、官方 PyPI、DeepSeek API、SiliconFlow Embedding API） | 同左 |

### 1.2 端口规划与安全基线（重要）

| 组件 | 端口 | 用途 | 公网策略 |
| --- | --- | --- | --- |
| Nginx（阶段 B） | `80` / `443` | 前端静态页 + `/api` 反代 | 对业务访问方开放 |
| FastAPI 后端（阶段 B） | `7000` | 应用 HTTP / SSE 服务 | **仅监听本机**（Nginx 反代） |
| PostgreSQL 17 | `5432` | `auth` / `meta` / `langgraph` 三库 | **禁止对 `0.0.0.0/0` 开放** |
| Elasticsearch 8.19 + IK | `9200` | 语义与取值索引（默认关闭安全认证） | **禁止对 `0.0.0.0/0` 开放** |
| Redis 8.10 | `6379` | DB4 元数据导入锁 / DB2 沙箱租约（默认无密码） | **禁止对 `0.0.0.0/0` 开放** |
| Apache Doris FE | `9030` / `8030` / `9010` | MySQL 协议查询 / HTTP Web / RPC | **禁止对 `0.0.0.0/0` 开放** |
| Apache Doris BE | `8040` / `9050` | Stream Load 写入 / Heartbeat | **禁止对 `0.0.0.0/0` 开放** |

> **安全警示**：仓库内 `docker/compose.yml` 默认数据库密码为 `123123`、ES 关闭安全认证、Redis 无密码。**新服务器严禁把 5432 / 6379 / 9200 / 9030 / 8030 / 8040 暴露给全网！**
> 推荐做法（二选一）：
> 1. **SSH 隧道方案（最安全，推荐）**：基础设施端口仅绑定 `127.0.0.1`（或云安全组全部拒绝公网入站），本地跑评测时用 SSH 端口转发连远程底座，或直接在远程服务器本机跑评测。
> 2. **IP 白名单 + 改强密码**：云安全组仅放行固定办公 IP 访问 `5432 / 6379 / 9200 / 9030`，同时将 `docker/compose.yml` 中的 PG 与 Doris 默认密码 `123123` 改为强密码。

---

## 2. 服务器系统初始化（一次性）

登录新服务器（Ubuntu 22.04/24.04 示例），依次完成内核参数调优与基础工具安装。

### 2.1 配置内核参数（Doris BE & Elasticsearch 硬性要求）

```bash
# 1. 提高虚拟内存映射数（Doris BE 4.x 要求 >= 2000000，同时满足 ES >= 262144）
sudo sysctl -w vm.max_map_count=2000000
echo "vm.max_map_count=2000000" | sudo tee -a /etc/sysctl.conf

# 2. 关闭 Swap（Doris BE 启动强校验，避免频繁触发或拒绝启动）
sudo swapoff -a
sudo sed -i '/ swap / s/^\(.*\)$/#\1/g' /etc/fstab

# 3. 调高文件句柄上限（Doris BE 与 ES 需要 >= 65536）
cat <<'EOF' | sudo tee -a /etc/security/limits.conf
* soft nofile 65536
* hard nofile 65536
EOF

# 验证生效（需重新登录 SSH 后确认 ulimit -n）
sysctl vm.max_map_count
free -h
```

### 2.2 安装基础软件（Docker、Git LFS、uv、Node.js）

```bash
# 基础工具 + Git LFS（dbmock 种子数据依赖 LFS）
sudo apt-get update
sudo apt-get install -y curl git git-lfs mysql-client postgresql-client

# 安装 Docker Engine 与 Docker Compose v2
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# 重新登录 SSH 使 docker 组权限生效，验证：
docker --version
docker compose version

# 安装 uv（Python 3.13 由 uv 自动管理，默认走官方 PyPI）
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc
uv --version

# （阶段 B 构建前端时再安装）Node.js 20+ LTS
# curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
# sudo apt-get install -y nodejs
```

---

## 3. 阶段 A：Phase 1 评测数据底座部署

本阶段完成后，即可直接运行 [EVAL_OPTIMIZATION_PLAN.md](EVAL_OPTIMIZATION_PLAN.md) 中的 **Phase 0 日志验证** 与 **Phase 1（L1 召回 + L2 远程 Doris EX）评测**，暂无需启动前后端和 Docker 沙箱。

### 3.1 拉取项目代码与子模块

```bash
mkdir -p /opt/dataagent && cd /opt/dataagent
git clone <你的仓库地址> dataagent-mini
cd dataagent-mini

# 拉取 dbmock 子模块及 LFS 种子数据
git submodule update --init --recursive
git -C dbmock lfs pull

# 安装主项目 Python 依赖（使用官方 PyPI 源）
uv sync
```

### 3.2 启动基础服务容器（PG + ES + Redis + Doris）

> **注意**：仓库根目录存在一个 `compose.yml` 副本，但其构建上下文路径 `./elasticsearch`、`./postgres/init-databases.sql`、`./sandbox` 仅在 `docker/` 目录下有效，**务必始终指定 `-f docker/compose.yml`**。

1. **检查网段与密码**（按需调整 `docker/compose.yml`）：
   - 确认新服务器内网路由不与 `172.30.80.0/24`（`doris-network`）冲突；
   - 如需替换默认密码 `123123`，同步修改 `docker/compose.yml` 中 `postgres`、`doris-init`、`doris-be`（healthcheck）三处密码；
   - 若采用 SSH 隧道访问，可将 `ports` 改为 `"127.0.0.1:5432:5432"` 等仅本机监听形式。
2. **仅拉起 Phase 1 所需的数据底座服务**（此时跳过 `sandbox-image` 构建，节省时间）：

```bash
docker compose -f docker/compose.yml up -d --build \
  postgres elasticsearch redis doris-fe doris-init doris-be
```

3. **等待全部服务健康**（首次拉镜像 + Doris BE 注册约需 1~3 分钟）：

```bash
docker compose -f docker/compose.yml ps
```

确认状态：
- `postgres`：`healthy`（首次初始化已自动执行 `docker/postgres/init-databases.sql` 创建 `auth`、`meta`、`langgraph` 三个空库）
- `redis`：`healthy`
- `elasticsearch`：`running`（可通过 `curl -s http://127.0.0.1:9200/_cat/plugins` 验证 `analysis-ik` 已加载）
- `doris-fe` & `doris-be`：`healthy`（`doris-init` 为 `Exited (0)`）

### 3.3 初始化 Doris `ecommerce` 业务数据（`dbmock`）

在**远程服务器本机**执行 `dbmock` 造数（直连 `127.0.0.1:9030` 与 Stream Load `127.0.0.1:8040`，避免跨公网 Stream Load 失败与慢速）：

```bash
cd /opt/dataagent/dataagent-mini/dbmock

# 1. 准备 dbmock/.env（若修改过 Doris 密码则同步修改 DB_PASSWORD）
cp .env.example .env
# 确认内容：
# DB_HOST=127.0.0.1
# DB_PORT=9030
# DB_HTTP_PORT=8040
# DB_USER=atguigu
# DB_PASSWORD=123123
# DB_NAME=ecommerce

# 2. 同步 dbmock 依赖
uv sync

# 3. 重建 ecommerce 库并执行建表 DDL（dbmock/scripts/sql/ecommerce.sql）
uv run scripts/init_db.py

# 4. 生成并导入业务数据（按评测所需时间跨度调整起止月份）
uv run main.py --start-month 2026-01 --end-month 2026-08
```

> **提示**：后续编写 [EVAL_OPTIMIZATION_PLAN.md](EVAL_OPTIMIZATION_PLAN.md) 的 18 条冒烟金标集时，样本中的 `reference_time` 与时间过滤条件应落在此处生成的月份区间内（如 `2026-01` ~ `2026-08`），确保金标 SQL 返回非空结果集。

### 3.4 配置后端 `conf/.env` 与 `conf/app_config.yaml`

回到项目根目录 `/opt/dataagent/dataagent-mini`：

1. **生成并填写 `conf/.env`**（注意：后端固定读取 `conf/.env`，不是根目录 `.env`）：

```bash
cp conf/.env.example conf/.env

# 生成 44 位 Fernet 加密密钥（必须固定，后续不可随意更换）
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

编辑 `conf/.env`，填齐必填项：

```dotenv
POSTGRES_PASSWORD=123123               # 与 docker/compose.yml 一致
DORIS_ADMIN_PASSWORD=123123            # 与 docker/compose.yml 一致
DORIS_CREDENTIAL_ENCRYPTION_KEY=<上面生成的44位密钥>
DEEPSEEK_API_KEY=<你的 DeepSeek API Key>
SILICONFLOW_API_KEY=<你的 SiliconFlow API Key>
```

2. **更新 `conf/app_config.yaml` 连接地址**：
   - **若在服务器本机执行初始化与评测**：将 `doris.host`、`auth_postgresql.host`、`meta_postgresql.host`、`langgraph_postgresql.host`、`elasticsearch.host` 全部改为 `127.0.0.1`，`metadata.redis_url` 改为 `redis://127.0.0.1:6379/4`。
   - **若在本地 Windows 电脑跑评测连远程服务器**：
     - 走 SSH 隧道（推荐）：本地 `conf/app_config.yaml` 同样指向 `127.0.0.1`，先在本机启动隧道：
       ```powershell
       ssh -N -L 5432:127.0.0.1:5432 -L 9200:127.0.0.1:9200 -L 6379:127.0.0.1:6379 -L 9030:127.0.0.1:9030 <user>@<新服务器IP>
       ```
     - 走安全组白名单：本地 `conf/app_config.yaml` 的上述 `host` 改为 `<新服务器IP>`，且**两端的 `DORIS_CREDENTIAL_ENCRYPTION_KEY` 必须完全相同**（否则本地无法解密 PG `auth` 库中已加密的 Doris 查询密码）。

### 3.5 初始化用户角色与元数据索引

按以下顺序在服务器上执行（均为幂等操作；**不要**在已有数据时误跑 `scripts.init_db`，因为它会先 `DROP DATABASE`）：

```bash
cd /opt/dataagent/dataagent-mini

# 1. （仅当需要清空重建 PG 三库时才执行；首次 docker 启动已自动建好三库，通常跳过）
# uv run -m scripts.init_db

# 2. 初始化预置用户（admin / growth / supply_chain）与 Doris 只读查询角色（必须）
uv run -m scripts.bootstrap_users

# 3. 全量导入元数据到 PG meta 库，并调用 SiliconFlow Embedding 构建 ES 三类索引（必须）
uv run -m scripts.import_metadata --full
```

### 3.6 Phase 1 评测前连通性自检清单

执行以下命令逐项验收，全部通过即可进入 Phase 0/1 评测：

```bash
# ① 验证 PG 三库与用户表
PGPASSWORD=123123 psql -h 127.0.0.1 -U atguigu -d auth -c "SELECT id, username, doris_role_name FROM users;"
PGPASSWORD=123123 psql -h 127.0.0.1 -U atguigu -d meta -c "SELECT count(*) AS tables FROM table_info; SELECT count(*) AS metrics FROM metric_info;"

# ② 验证 Doris BE 在线、ecommerce 表与数据非空、只读角色已建
mysql -h 127.0.0.1 -P 9030 -u atguigu -p123123 -e "SHOW BACKENDS\G" | grep -E "Host|Alive"
mysql -h 127.0.0.1 -P 9030 -u atguigu -p123123 -D ecommerce -e "SHOW TABLES; SELECT count(*) FROM dwd_trade_order_detail_di;"
mysql -h 127.0.0.1 -P 9030 -u atguigu -p123123 -e "SHOW ROLES;"

# ③ 验证 ES 三个索引（column / metric / value）及 IK 分词插件
curl -s "http://127.0.0.1:9200/_cat/indices/data-agent-*?v"
curl -s "http://127.0.0.1:9200/_cat/plugins?v"

# ④ 验证 Redis
docker compose -f docker/compose.yml exec redis redis-cli ping
```

**验收通过标准**：
- PG `auth.users` 有 3 条记录（`admin` / `growth` / `supply_chain`），`meta` 库含 45 张表与 114 个指标；
- Doris BE `Alive: true`，`ecommerce` 业务表已生成且事实表行数 > 0，`dataagent_admin` / `dataagent_growth` / `dataagent_supply_chain` 三个角色存在；
- ES `data-agent-column`、`data-agent-metric`、`data-agent-value` 三个索引状态非 red 且文档数 > 0，`analysis-ik` 插件可见；
- Redis 返回 `PONG`。

---

## 4. 阶段 B：Phase 2/3 与生产应用正式上线部署

当 Phase 1 的 SQL 准确率与 Token 消耗经评测优化达标后，在同一台服务器（或应用独立节点）继续部署沙箱、后端与前端。

### 4.1 构建禁网分析沙箱镜像

```bash
cd /opt/dataagent/dataagent-mini

# 构建 dataagent-sandbox:latest（replicas: 0，只构建镜像不常驻容器）
# 如需强制沙箱内 Python 依赖走官方 PyPI，可显式覆盖 build arg：
SANDBOX_PYPI_INDEX_URL=https://pypi.org/simple \
  docker compose -f docker/compose.yml build sandbox-image

# 验证镜像已就绪
docker images dataagent-sandbox:latest
```

确认 `conf/app_config.yaml` 中沙箱配置正确：
- `sandbox.redis_url`: `redis://127.0.0.1:6379/2`（与元数据锁 DB 4 隔离）
- `sandbox.docker_host`: `""`（连本机 Docker Daemon；确保运行后端服务的系统用户在 `docker` 组内）

### 4.2 部署 FastAPI 后端（`systemd` 守护）

1. **调整 `conf/app_config.yaml` 生产项**：
   - `cors_origins`：若前后端同域经 Nginx 反代，可保持 `[]`；跨域访问时填入前端正式 Origin（如 `["https://data.example.com"]`）。
   - `log`：配置 `trace_enabled: true`、`trace_rotation: "20MB"`、`trace_retention: "14 days"`（对应 Phase 0 新增的结构化 Trace 日志）。
2. **创建 `systemd` 服务**（`/etc/systemd/system/dataagent-backend.service`）：

```ini
[Unit]
Description=DataAgent Mini FastAPI Backend
After=network.target docker.service

[Service]
Type=simple
User=<部署用户，需在 docker 组>
WorkingDirectory=/opt/dataagent/dataagent-mini
ExecStart=/home/<部署用户>/.local/bin/uv run main.py
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

> **架构约束提醒**：`ConversationRunService` 的后台 Run 注册表与 SSE 缓冲存储在单进程内存中，**必须保持单 Worker 进程运行**（直接运行 `uv run main.py`，禁止开 `--workers > 1` 导致 SSE 重连/停止路由错进程）。

3. **启动并验证后端健康**：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dataagent-backend
sudo systemctl status dataagent-backend
curl -i http://127.0.0.1:7000/api/v1/users
```

### 4.3 构建前端并配置 Nginx 反向代理（关键：SSE 流式配置）

1. **构建前端静态资源**：

```bash
cd /opt/dataagent/dataagent-mini/web
npm ci
npm run build
# 产物输出至 /opt/dataagent/dataagent-mini/web/dist
```

2. **安装并配置 Nginx**（`/etc/nginx/sites-available/dataagent.conf`）：

```nginx
server {
    listen 80;
    server_name _;  # 正式环境替换为域名并配置 HTTPS

    root /opt/dataagent/dataagent-mini/web/dist;
    index index.html;

    # 前端 SPA 路由回退
    location / {
        try_files $uri $uri/ /index.html;
    }

    # 后端 API 与 SSE 流式对话代理
    location /api/ {
        proxy_pass http://127.0.0.1:7000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";

        # 关键：关闭缓冲并放宽超时，避免 /api/v1/chat/stream SSE 卡顿或断流
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
```

启用并重载 Nginx：

```bash
sudo ln -sf /etc/nginx/sites-available/dataagent.conf /etc/nginx/sites-enabled/dataagent.conf
sudo nginx -t && sudo systemctl reload nginx
```

---

## 5. 运维与常见排障速查

### 5.1 日志与备份

- **应用日志**：`/opt/dataagent/dataagent-mini/logs/YYYY-MM-DD.jsonl`
- **Phase 0 观测日志**：`/opt/dataagent/dataagent-mini/logs/agent_trace_YYYY-MM-DD.jsonl`（按 20MB 滚动，默认留存 14 天）
- **定时元数据取值增量同步**（业务库新增数据后按水位刷新 ES 取值索引）：
  ```bash
  # 例：每日凌晨 03:00 执行增量同步（crontab -e）
  0 3 * * * cd /opt/dataagent/dataagent-mini && /home/<用户>/.local/bin/uv run -m scripts.import_metadata --incremental >> logs/cron_meta_sync.log 2>&1
  ```
- **持久化卷**：`postgres-data`、`es-data`、`redis-data`、`doris-fe-meta`、`doris-be-storage` 均由 Docker named volumes 托管，迁移或升级前先做卷备份。

### 5.2 新服务器常见踩坑速查

| 现象 | 根因 | 处理方式 |
| --- | --- | --- |
| `doris-be` 反复重启 | 未调 `vm.max_map_count=2000000` 或未关 Swap 或内存不足 16GB | 按第 2.1 节调内核参数、关 Swap，确认 `free -h` 可用内存充足 |
| `docker compose up` 报错找不到 `./elasticsearch` | 用了根目录 `compose.yml` 而非 `docker/compose.yml` | 始终执行 `docker compose -f docker/compose.yml ...` |
| `import_metadata` 报锁冲突或连不上 Redis | `conf/app_config.yaml` 中 `metadata.redis_url` 仍指旧 IP | 改为当前服务器的 `redis://127.0.0.1:6379/4`（或对应 IP） |
| 本地跑评测解密 Doris 凭据失败 | 本地 `conf/.env` 与服务器的 `DORIS_CREDENTIAL_ENCRYPTION_KEY` 不一致 | 确保两处使用完全相同的 44 位 Fernet 密钥，或同步后重跑 `scripts.bootstrap_users` |
| 前端对话流长时间无输出、最后一次性吐出 | Nginx 未关闭 `proxy_buffering` | 在 `/api/` location 中添加 `proxy_buffering off;` 与 `proxy_read_timeout 600s;` |
| 沙箱容器启动报 `PermissionDenied` | 运行后端服务的用户无权访问 `/var/run/docker.sock` | `sudo usermod -aG docker <user>` 并重启 `dataagent-backend` 服务 |
