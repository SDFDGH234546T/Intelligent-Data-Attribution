# DataAgent Mini 开机重启日常启动指南

> **适用场景**：已完成初次部署（云服务器底座 + 沙箱就绪，本机配置与免密已打通）。  
> **电脑关机重启后，不需要重新造数、初始化用户或导入元数据**，按下面步骤即可恢复运行。

---

## 一、日常开机启动（2 步即用）

### 第 1 步：开启 SSH 隧道（必需，保持窗口不要关闭）

打开一个 PowerShell 窗口执行：

```powershell
ssh -N -o ServerAliveInterval=15 -o ServerAliveCountMax=5 `
  -L 5432:127.0.0.1:5432 `
  -L 9200:127.0.0.1:9200 `
  -L 6379:127.0.0.1:6379 `
  -L 9030:127.0.0.1:9030 `
  ubuntu@1.13.20.100
```

*(正常执行后光标会静默挂起，代表隧道已建立；因已配置免密登录，无需输入密码。)*

**（可选）另开一个 PowerShell 验证 4 个端口是否已就绪**：
```powershell
5432,9200,6379,9030 | ForEach-Object { $c = New-Object System.Net.Sockets.TcpClient; $ok = $c.BeginConnect('127.0.0.1', $_, $null, $null).AsyncWaitHandle.WaitOne(2000, $false) -and $c.Connected; $c.Close(); "$_ : $ok" }
```
全部显示 `True` 即可继续第 2 步。

---

### 第 2 步：按需求启动对应服务

#### 场景 A：打开网页使用系统（前端 + 后端）

分别新开 **两个** PowerShell 窗口，都先进入项目目录：

- **窗口 2 — 启动 FastAPI 后端**（监听 `http://localhost:7000`）：
  ```powershell
  cd d:\0708\14_智数归因项目\代码\dataagent-mini
  uv run main.py
  ```

- **窗口 3 — 启动 React 前端**（监听 `http://localhost:7001`）：
  ```powershell
  cd d:\0708\14_智数归因项目\代码\dataagent-mini
  npm --prefix web run dev
  ```

- **打开浏览器访问**：`http://localhost:7001`，选择预置账号 `admin` / `growth` / `supply_chain` 登录。

#### 场景 B：只跑 Phase 1 评测（无需启动前后端）

在窗口 2 直接执行：

```powershell
cd d:\0708\14_智数归因项目\代码\dataagent-mini

# L1 离线召回评测（0 LLM Token）
uv run python -m evals.run_l1 --tag <你的tag>

# L2 Text-to-SQL 评测
uv run python -m evals.run_l2 --tag <你的tag>
```

---

## 二、如果云服务器也重启过（额外检查 1 步）

服务器上 5 个底座容器已配置 `restart: unless-stopped`，云主机重启后会自动拉起，但 Doris BE / ES 启动约需 1 分钟。如果本机连接报错，可先检查服务器容器状态：

```powershell
ssh ubuntu@1.13.20.100 "docker compose -f /opt/dataagent/dataagent-mini/docker/compose.yml ps"
```

确认 `postgres`、`redis`、`doris-fe`、`doris-be` 状态均为 `healthy`、`elasticsearch` 为 `Up` 即可。

---

## 三、日常关闭顺序

1. 在后端窗口和前端窗口分别按 `Ctrl + C` 停止服务；
2. 在 SSH 隧道窗口按 `Ctrl + C` 关闭隧道；
3. 云服务器保持运行即可，无需手动关闭容器。
