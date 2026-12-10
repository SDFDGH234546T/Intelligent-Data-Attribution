# DataAgent Mini 部署方案（后端与底座在线上 + Web 前端在本机）

> 本文档面向**「数据底座 + FastAPI 后端 + 分析沙箱全部部署到腾讯云服务器（`1.13.20.100`），Web 前端在本机开发调试」**的架构：
> - **本机（Windows）**：负责构建镜像包并上传、运行 React 前端（`http://localhost:7001`）代理请求至线上后端。
> - **腾讯云服务器（`1.13.20.100`）**：运行数据底座（PG + ES + Redis + Doris，已完成）、`dataagent-sandbox:latest` 沙箱镜像、FastAPI 后端（`:7000`）以及后续 `evals/` 评测任务。

---

## 1. 架构分工与网络前提

| 组件 | 运行位置 | 地址/端口 | 说明 |
| --- | --- | --- | --- |
| PG / ES / Redis / Doris | 云服务器 | `127.0.0.1:5432/9200/6379/9030` | 已部署并完成造数与元数据初始化 |
| `dataagent-sandbox:latest` | 云服务器 Docker | 本机 Docker Socket | 本机打包上传，供线上后端按需拉起禁网分析容器 |
| FastAPI 后端 | 云服务器 | `0.0.0.0:7000`（容器 `--network host`） | 挂载宿主机 `/opt/dataagent/dataagent-mini` 与 `/var/run/docker.sock` |
| React 前端（Vite） | 本机 Windows | `http://localhost:7001` | `/api` 代理至线上后端 `:7000`（走 SSH 隧道或安全组白名单） |

> **上线前提醒**：后端运行在云服务器上时，需要服务器能访问外网 **`https://api.deepseek.com`** 与 **`https://api.siliconflow.cn/v1`**（均为国内节点直连）。

---

## 2. 第一步：把沙箱镜像同步到服务器

利用本机 Docker Desktop 刚构建好的 `dataagent-sandbox:latest`，直接导出上传，无需在服务器重新拉依赖构建：

### 2.1 本机导出并上传（Windows PowerShell）

```powershell
# 1. 确认本机沙箱镜像已构建完成
docker images dataagent-sandbox:latest

# 2. 导出为 tar 包并上传到服务器（约 1~2 GB）
docker save -o dataagent-sandbox.tar dataagent-sandbox:latest
scp dataagent-sandbox.tar ubuntu@1.13.20.100:/opt/dataagent/
rm dataagent-sandbox.tar
```

### 2.2 服务器导入镜像（服务器 SSH）

```bash
docker load -i /opt/dataagent/dataagent-sandbox.tar
rm -f /opt/dataagent/dataagent-sandbox.tar
docker images dataagent-sandbox:latest
```

---

## 3. 第二步：上传代码与配置到服务器

### 3.1 打包上传主项目代码（本机 PowerShell）

在项目根目录 `d:\0708\14_智数归因项目\代码\dataagent-mini` 执行（排除 `.venv`、`web` 依赖、`logs` 与 `.git`，保留 `conf/.env`、`conf/app_config.yaml` 等）：

```powershell
tar --exclude=".venv" --exclude="web/node_modules" --exclude="dbmock" --exclude="logs" --exclude=".git" -czf dataagent-app.tar.gz .
scp dataagent-app.tar.gz ubuntu@1.13.20.100:/opt/dataagent/
rm dataagent-app.tar.gz
```

### 3.2 服务器解压并核对配置（服务器 SSH）

```bash
cd /opt/dataagent/dataagent-mini
tar -xzf /opt/dataagent/dataagent-app.tar.gz
rm -f /opt/dataagent/dataagent-app.tar.gz
```

核对服务器上的两个配置文件（因为后端就在服务器上，所有底座地址均为 **`127.0.0.1`**）：

1. **`/opt/dataagent/dataagent-mini/conf/app_config.yaml`**：
   - `doris.host`、`auth_postgresql.host`、`meta_postgresql.host`、`langgraph_postgresql.host`、`elasticsearch.host` 均为 `127.0.0.1`
   - `metadata.redis_url`: `redis://127.0.0.1:6379/4`
   - `sandbox.redis_url`: `${oc.env:SANDBOX_REDIS_URL,redis://127.0.0.1:6379/2}`
   - `sandbox.docker_host`: `${oc.env:SANDBOX_DOCKER_HOST,""}`

2. **`/opt/dataagent/dataagent-mini/conf/.env`**：
   - 确认 `POSTGRES_PASSWORD`、`DORIS_ADMIN_PASSWORD`、`DORIS_CREDENTIAL_ENCRYPTION_KEY`（与此前执行 `bootstrap_users` 时完全一致）、`DEEPSEEK_API_KEY`、`SILICONFLOW_API_KEY` 齐全；
   - 确认 `SANDBOX_REDIS_URL=redis://127.0.0.1:6379/2`；
   - 确认 `SANDBOX_DOCKER_HOST` 已注释或留空（后端直接连本机 `/var/run/docker.sock`）。

---

## 4. 第三步：在本机制作后端运行镜像并上线启动

为避免服务器连接 PyPI 下载上百个依赖包慢或超时，**在本机制作好后端基础依赖镜像 `dataagent-backend-base:latest`** 上传到服务器，同时把服务器 `/opt/dataagent/dataagent-mini` 目录挂载进容器运行——这样**既不用在服务器折腾 Python/uv 环境，改代码或看 `logs/` 也直接在宿主机目录完成**。

### 4.1 本机制作并上传后端运行镜像（Windows PowerShell）

在项目根目录创建临时 Dockerfile 并构建（用完即删，不污染仓库）：

```powershell
@"
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /uvx /usr/local/bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ENV PATH="/app/.venv/bin:`$PATH"
"@ | Set-Content -Encoding UTF8 Dockerfile.backend.tmp

docker build --platform linux/amd64 -f Dockerfile.backend.tmp -t dataagent-backend-base:latest .
Remove-Item Dockerfile.backend.tmp

docker save -o dataagent-backend-base.tar dataagent-backend-base:latest
scp dataagent-backend-base.tar ubuntu@1.13.20.100:/opt/dataagent/
rm dataagent-backend-base.tar
```

### 4.2 服务器导入镜像并启动后端容器（服务器 SSH）

```bash
# 1. 导入后端运行镜像
docker load -i /opt/dataagent/dataagent-backend-base.tar
rm -f /opt/dataagent/dataagent-backend-base.tar

# 2. 启动后端容器（--network host 直连 127.0.0.1 底座，挂载代码目录与 docker.sock）
# 注意：必须使用单 Worker（main.py 默认单进程），避免 SSE 缓冲与 Run 注册表分裂
docker rm -f dataagent-backend 2>/dev/null || true
docker run -d \
  --name dataagent-backend \
  --restart unless-stopped \
  --network host \
  -v /opt/dataagent/dataagent-mini:/app \
  -v /app/.venv \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -w /app \
  dataagent-backend-base:latest \
  python main.py
```

> **说明**：`-v /app/.venv` 是为了保护镜像里预装好的 `/app/.venv` 不被宿主机目录覆盖。

### 4.3 验证线上后端是否启动成功（服务器 SSH）

```bash
# 查看启动日志（看到 Uvicorn running on http://0.0.0.0:7000 即成功）
docker logs -f --tail 50 dataagent-backend

# 验证接口返回预置用户（admin / growth / supply_chain）
curl -s http://127.0.0.1:7000/api/v1/users
```

---

## 5. 第四步：本机 Web 前端接入线上后端

本机不需要启动 Python 后端，只需运行 Vite 前端开发服务器（`http://localhost:7001`）。

### 5.1 打通前端到线上 `:7000` 的连接（二选一）

- **方式 A：SSH 隧道（推荐，无需开放 `7000` 公网端口）**  
  在本机新开一个 PowerShell 窗口保持运行：
  ```powershell
  ssh -N -o ServerAliveInterval=15 -o ServerAliveCountMax=5 -L 7000:127.0.0.1:7000 ubuntu@1.13.20.100
  ```
  此时本机 `web/.env` 保持默认（代理到 `http://localhost:7000`）即可。

- **方式 B：安全组放行 `7000` 直连**  
  1. 在腾讯云安全组对你的本机 IP 放行 `TCP:7000`；
  2. 在本机 `web/.env`（可从 `web/.env.example` 复制）中配置：
     ```dotenv
     VITE_APP_PROXY=http://1.13.20.100:7000
     ```

### 5.2 启动本机 Web 前端（Windows PowerShell）

```powershell
cd d:\0708\14_智数归因项目\代码\dataagent-mini
npm --prefix web ci      # 首次运行需安装依赖，已安装可跳过
npm --prefix web run dev
```

浏览器访问 **`http://localhost:7001`**，即可通过本机页面直接操作云端后端、Doris 与分析沙箱。

---

## 6. 日常迭代、评测与排障速查

### 6.1 后续更新后端代码
本机修改完代码后，同步到服务器 `/opt/dataagent/dataagent-mini`（如 `scp` 覆盖改动文件），然后重启容器立即生效：
```bash
docker restart dataagent-backend
```

### 6.2 在线上服务器执行 Phase 1 评测
因为后端容器已包含全部运行依赖且直连服务器 `127.0.0.1` 底座，直接用 `docker exec` 在容器内跑评测即可（评测报告与 `logs/agent_trace_*.jsonl` 会直接写回宿主机目录）：
```bash
docker exec -it dataagent-backend python -m evals.validate_dataset
docker exec -it dataagent-backend python -m evals.run_l1 --tag v0_baseline
docker exec -it dataagent-backend python -m evals.run_l2 --tag v0_baseline
```

### 6.3 常见排障

| 现象 | 根因 | 处理方式 |
| --- | --- | --- |
| `dataagent-backend` 启动报 `PermissionDenied` 访问 `docker.sock` | 容器运行用户权限问题（默认 root 一般有权限） | 查看 `docker logs dataagent-backend`，若宿主机 sock 权限异常可检查 `/var/run/docker.sock` 权限 |
| 对话时后端报 `DeepSeek` / `SiliconFlow` 连接超时 | 腾讯云服务器出口拦截或网络不通 | 在服务器测试 `curl -I https://api.deepseek.com` 与 `curl -I https://api.siliconflow.cn` 确认出网策略 |
| 本机 Web 访问报 `ECONNREFUSED 127.0.0.1:7000` | SSH 隧道未开启或已断开 | 检查本机 `-L 7000:127.0.0.1:7000` 窗口是否存活 |
| 后端报 Doris 凭据解密失败 | 服务器 `conf/.env` 与此前 `bootstrap_users` 密钥不一致 | 确保服务器 `conf/.env` 中的 `DORIS_CREDENTIAL_ENCRYPTION_KEY` 与初始化时完全一致 |
