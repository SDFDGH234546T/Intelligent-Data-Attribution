# EVAL_LOG — DataAgent Mini 评测实验台账

## 0. 评测基准锁（仅在题库/模型/数据变更时更新，并在总览表加分割线）
- **题库版本**：`evals/datasets/phase1_smoke.jsonl`（共 18 条冒烟集，时间窗 `2026-01` ~ `2026-08`，已通过远程 Doris `validate_dataset` 全量校验）
- **模型配置**：LLM = `deepseek-flash` (`deepseek-deepseek-flash`) | Embedding = `BAAI/bge-m3` | L2 预算 = `planner <= 3, explorer <= 5`（禁用 `shell` 与 `analyst`/`reviewer`，最多 3 次纠错重试）
- **基线参照**：`v0_baseline`（Commit `578740a`）

---

## 1. 总览对比表（一轮一行，单变量迭代）

| Tag | Commit | 改动点 (单变量) | L1 ColRecall / AvgCols / EstTok | L2 Final EX / 1st-Pass | 回归 (+修/-破) | AvgTok / P95 | 结论 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `v0_baseline` | `578740a` | L1 离线召回基线（`limit_per_type=5` 全量外键/主键级联） | oracle: 97.5% / 108.61 / 7.5k<br>raw: 98.6% / 93.11 / 6.3k | - | - | - | L1 基准 |
| `v0_smoke_check` (`--limit 3`) | `578740a` | L2 3 题抽样基线（未改检索与 Prompt） | 同上 | 0.0% / 0.0% | - | 101.2k / 61.9s | L2 3 题基准 |
| `exp1_fk_prune` | `578740a+` | 闭合外键剪枝（仅命中外键或目标表已命中时补入） | oracle: 95.3% / 52.28 / 4.1k<br>raw: 98.6% / 45.44 / 3.5k | 0.0% / 0.0%<br>(ValidSQL 66.7%) | +0 / -0 | 68.5k / 62.6s | **保留** |
| `exp2_prompt_prune` (`--limit 3`) | `578740a+` | Prompt 控轮次与防冗余探查/拼串（`explorer` & `planner`） | 同上 | **33.3% / 0.0%**<br>(`smoke_003` 首过) | +1 / -0 | 75.0k / 113.2s | 保留 |
| `exp2_es_conc3` (`--limit 3`) | `578740a+` | ES 查询并发上限 `8 → 3`（解决 SSH 隧道并发超时） | 同上 | **66.7% / 0.0%**<br>(`smoke_002, 003` 均过) | +2 / -0 | 69.0k / 131.9s | 保留 |
| `exp1b_payload_trim` (`--limit 3`) | `578740a+` | 精简 `semantic_recall` 载荷（去空键+合并 `ref`） | 同上 | 33.3% / **33.3%**<br>(ValidSQL **100%**) | +1 / -1 | **60.9k** / 114.2s | 保留 |
| `exp1b_full18` (**全量 18 题**) | `578740a+` | 同上，首次完整跑通全量 18 题摸底 | 同上 | **0.0% / 0.0%**<br>(ValidSQL **66.7%**) | - | **66.8k** / 246.0s | **全量基线摸底** |

---

## 2. 分轮实验记录（倒序追加，最新在最上）

### [exp1b_full18] 全量 18 题摸底验收 — 结论：完成全量摸底，暴露 4 类真实瓶颈
- **变更边界 & 产物**：
  - 与 `exp1b_payload_trim` 代码完全一致（新增 `l2_runner.py` 每题实时落盘与 `--resume` 断点续跑）；
  - 全量产物：`evals/outputs/l2_exp1b_full18_20261209_155715.json`（耗时 37m10s，18 题全完，0 崩溃）
- **核心实测汇总**：
  - `Final EX`：`0.0%`（0 / 18）| `ValidSQL`：**`66.7%`**（12 / 18 题均成功执行了业务 SQL）| `BudgetExceeded`：`33.3%`（6 / 18 题）；
  - `AvgTotalTokens`：**`66,789.0`**（较 `v0_smoke_check` `101.2k` 稳定下降 **-34.0%**），`CacheHit` **`75.1%`**，`AvgRecallTokens` `8,846.5`。
- **全量 18 题归因分布（真实暴露 4 类关键问题）**：
  1. **多选辅助列导致严格列数不符（5 题：`smoke_001, 006, 016, 017, 018`）** **`[口径/语义歧义]`**：例如只问“品牌名称 + 下单订单数”（2 列），模型额外带上 `brand_id` 或 `detail_row_cnt` 变成 3~11 列。
  2. **多出 1 行（如 `UNION ALL` 对比口径 / 合计行 / 未滤空值）（4 题：`smoke_002, 007, 010, 015`）** **`[口径/语义歧义]`**：`gold=5, pred=6`、`gold=2, pred=3`、`gold=1, pred=2`。
  3. **主 SQL 后多跑“核验/汇总”SQL 覆盖最终答案（3 题：`smoke_003, 008, 011`）** **`[多轮无效重试]`**：`gold=31, pred=1`、`gold=3, pred=1`、`gold=10, pred=2`。
  4. **未能在 5 轮内写出业务 SQL（6 题：`smoke_004, 005, 009, 012, 013, 014`）** **`[外部网络/ES超时]`** + **`[多轮无效重试]`**：部分题期间再次出现本机代理 `ConnectError` 与 ES `ConnectionTimeout`，导致召回残缺进而把 5 轮耗在 `information_schema` 与尝试被禁用的 `shell`/`read_file` 上。
- **下一轮假设（Exp-2b + 评测器/网络稳定性）**：
  1. 在 `explorer/prompt.md` 中明确：**只返回问题要求的指标和维度列，严禁自作主张附带 ID、明细行数或 `UNION ALL` 对比口径行**；
  2. 在 `l2_runner.py` 彻底移除被禁用的 `shell` 工具（省掉 14 次无效试探），并排查本地代理对 `api.siliconflow.cn` 的拦截；
  3. 检查 `sql_compare.py` 对“主查询多带辅助列（如多带了 `brand_id`）但核心指标/维度完全一致”是否应区分 `Strict EX` 与 `Relaxed/Subset EX` 观察（同时通过 Prompt 优先追求 Strict EX 提升）。

---

### [exp1b_payload_trim] `semantic_recall` 载荷无损瘦身（`--limit 3`） — 结论：保留
- **变更边界 & 产物**：
  - 修改 [app/assistant/agents/tools/semantic_recall.py](app/assistant/agents/tools/semantic_recall.py#L81-L132) `_semantic_recall_payload()`：剔除空值/空数组/空字典键，并将非空外键合并为 `ref: "table.column"`；
  - L2 产物（`--limit 3`）：`evals/outputs/l2_exp1b_payload_trim_20261209_143346.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_22-33-46.jsonl`
- **核心对比（vs `v0_smoke_check` 基线）**：
  - `AvgTotalTokens`：**101,235.7 → 60,866.7（-39.9%，累计立省 4.04 万/题）**；
  - `AvgRecallTokens`：**16,779.0 → 7,695.7（-54.1%）**；
  - `ValidSQL`：**33.3% → 100.0%**，`BudgetExceeded`：**33.3% → 0.0%**；
  - `First-Pass EX`：**0.0% → 33.3%**（`smoke_002` 首次一次过 `EX_FIRST_PASS`）。
- **典型 Bad Case 归因**：
  - `smoke_001` **`[口径/语义歧义]`** + **`[多轮无效重试]`**：第 3 条 SQL 已写对，但第 4 条多跑一条 `UNION ALL` 对比“全部订单 vs 排除已取消”导致 `gold=1, pred=2`；
  - `smoke_003` **`[外部网络/代理瞬断]`** + **`[多轮无效重试]`**：仍受代理访问 SiliconFlow `ConnectError` 与尝试 `shell`/`read_file` 消耗轮次，5 轮结束时只跑到枚举探测 SQL。
- **下一轮假设**：先评估全量 18 题（`uv run python -m evals.run_l2 --tag exp1b_full18`）摸清全部 18 题在多表 JOIN / 复杂指标 / 权限拦截下的真实分布，再决定下一步是移除 L2 中被禁用的 `shell` 工具还是做 **Exp-3（Prompt Cache 与推理开销调优）**。

---

### [exp2_es_conc3] ES 并发限流 `8 → 3`（`--limit 3`） — 结论：保留
- **变更边界 & 产物**：
  - 修改 [app/metadata/services/search.py](app/metadata/services/search.py#L70)：将 `_DEFAULT_INDEX_QUERY_CONCURRENCY` 从 `8` 降为 `3`；
  - L2 产物（`--limit 3`）：`evals/outputs/l2_exp2_es_conc3_20261209_140644.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_22-06-44.jsonl`
- **核心对比（vs `v0_smoke_check` 基线）**：
  - `Final EX`：**0.0% → 66.7%（`+66.7pp`）**，`smoke_002` 与 `smoke_003` 均通过（`EX_RETRY_PASS`）；
  - `ValidSQL`：**33.3% → 66.7%（`+33.3pp`）**；
  - `AvgTotalTokens`：**101,235.7 → 69,001.0（-31.8%，立省 32.2k/题）**；
  - ES `ConnectionTimeout`：**彻底归零（0 次超时）**。
- **典型 Bad Case 归因**：
  - `smoke_001` **`[外部网络/代理瞬断]`** + **`[多轮无效重试]`**：`22:07:00` 经系统代理请求 SiliconFlow Embedding 触发 `httpcore._async.http_proxy` `ConnectError` 导致首次向量召回缺失，随后 `explorer` 二次召回并连查 2 次 `information_schema.columns`（因 >50 行截断又调 `read_file` 报错），5 轮耗尽未写业务 SQL。
- **下一轮假设（Exp-1b：载荷 JSON 瘦身）**：
  - 精简 `app/assistant/agents/tools/semantic_recall.py` 的返回结构（剔除空数组/空值键），进一步压低 `explorer` 多轮对话的输入 Token（当前 69.0k → 目标 30k~40k）。

---

### [exp2_prompt_prune] Prompt 控轮次与防冗余探查（`--limit 3`） — 结论：保留（需排查 ES 隧道超时）
- **变更边界 & 产物**：
  - 修改 [resources/assistant/explorer/prompt.md](resources/assistant/explorer/prompt.md) 与 [resources/assistant/planner/prompt.md](resources/assistant/planner/prompt.md)：禁止召回命中后盲目 `SHOW TABLES`、`information_schema`、`GROUP_CONCAT` 拼串及多余自检 SQL，约束 `planner` 首轮直接委派 `explorer`；
  - L2 产物（`--limit 3`）：`evals/outputs/l2_exp2_prompt_prune_20261209_134638.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_21-46-38.jsonl`
- **核心对比（vs `exp1_fk_prune`）**：
  - `Final EX`：**0.0% → 33.3%（`+33.3pp`）**，`smoke_003` 成功通过（`EX_RETRY_PASS`），不再出现末句多跑 `GROUP_CONCAT` 覆盖正确答案；
  - `smoke_001` Token 进一步降至 **61,508**（`SHOW TABLES` 已被成功消除）；
  - 但 `smoke_001` 与 `smoke_002` 在 `recall_context` 期间均出现大量 ES `ConnectionTimeout`（单题耗时飙升至 100s~166s，拉高均值到 `74,963` / `P95=113.2s`）。
- **典型 Bad Case 归因**：
  - `smoke_001` / `smoke_002` **`[外部网络/ES 隧道超时]`** + **`[多轮无效重试]`**：Windows 经 SSH `-L 9200` 转发并发请求远程 ES 触发多路 `ConnectionTimeout`，导致 `recall_context` 仅部分返回（`partial`），`explorer` 拿不到完整字段被迫去查 `information_schema.columns`（返回 >50 行又被截断），5 轮耗尽；
  - `smoke_003` **`EX_RETRY_PASS`**：主口径 SQL 完全正确并顺利通过，虽仍多查了辅助 SQL 但未覆盖最终答案。
- **下一轮假设**：
  1. 先解决 **ES 并发超时**（如降低 `search.py` 并发度或检查服务器 ES/隧道直连）与 **从工具列表层彻底移除 L2 中被禁用的 `shell`**（避免模型白白尝试调用并被拦截浪费轮次）；
  2. 再叠加 **Exp-1b（`_semantic_recall_payload` 紧凑格式瘦身，去掉空值与冗余 JSON 键）**，预期 `AvgTokens` 压至 **30k 以下** 且 `Final EX` 升至 **66%~100%**。

---

### [exp1_fk_prune] 闭合外键剪枝 — 结论：保留
- **变更边界 & 产物**：
  - 仅修改 [app/metadata/services/search.py](app/metadata/services/search.py) `ColumnContextBuilder._add_foreign_key_context()`：仅当外键列已被核心召回命中、或目标表同在本轮 `participating_tables` 内时才补入 `FOREIGN_KEY` 与 `REFERENCE_TARGET`；
  - L1 产物：`evals/outputs/l1_exp1_fk_prune_20261209_125557.json`
  - L2 产物（`--limit 3`）：`evals/outputs/l2_exp1_fk_prune_20261209_130143.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_20-55-57.jsonl`（L1）、`logs/agent_trace_2026-12-09_21-01-43.jsonl`（L2）
- **核心对比（vs `v0_baseline` / `v0_smoke_check`）**：
  - L1 `raw` 模式：`TableFull=100.0%`（0 变化）、`ColRecall=98.6%`（0 变化），AvgCols **93.11 → 45.44（-51.2%）**，EstTokens **6,340.6 → 3,482.6（-45.1%）**；
  - L1 `oracle` 模式：`TableFull=94.4%`（-5.6pp，1 题少 1 张维表）、`ColRecall=95.3%`（-2.2pp），AvgCols **108.61 → 52.28（-51.9%）**，EstTokens **7,474.8 → 4,124.4（-44.8%）**；
  - L2（`--limit 3`）：`AvgTotalTokens` **101,235.7 → 68,490.7（-32.3%）**，`AvgRecallTokens` **16,779.0 → 9,318.0（-44.5%）**，`ValidSQL` **33.3% → 66.7%**（`smoke_002` 从 `EXEC_ERROR` 变为可执行）。
- **典型 Bad Case 归因（EX 仍为 0% 的瓶颈已完全转移到行为习惯）**：
  - `smoke_001` **`[多轮无效重试]`**：单次召回字节已从 116.8 KB 降至 41.8 KB（-64.2%），但 `explorer` 仍连发 6 条 `information_schema` / `GROUP_CONCAT` 探查 SQL 与 1 次 `shell`，耗尽 5 轮预算未写业务 SQL；
  - `smoke_002` / `smoke_003` **`[多轮无效重试]`**：`explorer` 把宝贵轮次耗在 `SHOW TABLES`、全表探查与辅助统计上，导致无法在 5 轮内干净产出目标口径 SQL。
- **下一轮假设（Exp-2）**：优化 `resources/assistant/explorer/prompt.md` 与 `planner/prompt.md`：禁止召回命中后盲目 `SHOW TABLES` / `information_schema`、禁止生成 `GROUP_CONCAT` 拼串或多余校验 SQL，预计将 `Final EX` 从 0% 拉升至 66%+ 且 `AvgTokens` 再降 40%~50%。

---

### [v0_smoke_check] L2 前 3 题基线与诊断（`smoke_001` ~ `smoke_003`） — 结论：L2 3 题基准
- **变更边界 & 产物**：
  - 未修改检索与 Prompt 逻辑；修复评测器 3 处工程问题（`run_async` Windows 事件循环、`l2_runner.py` `status=="ok"` 判定与 `planner<=3`、以及 `sandbox_stub.py` 长文件名截断，其中 `sandbox_stub.py` 于本轮后修复）；
  - L2 产物：`evals/outputs/l2_v0_smoke_check_20261209_115001.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_19-50-01.jsonl`
- **逐题实测结果与 Bad Case 归因**：
  - `smoke_001`（`BUDGET_EXCEEDED_NO_SQL`，`6 rounds`，`146,853 tokens`，`124.9s`）：
    - **`[外键/载荷膨胀]`** + **`[多轮无效重试]`**：`explorer` 调了 2 次 `recall_context` 吐出 **116 KB（~29,189 Tokens）** 元数据（耗时 99.8s），随后连调 `SHOW TABLES`、`information_schema.columns`、4 次 `read_file`（3 次错）及 1 次 `shell`（被拦截），5 轮预算耗尽仍未写出业务 SQL。
  - `smoke_002`（`EXEC_ERROR`，`6 rounds`，`89,111 tokens`，`61.9s`）：
    - **`[多轮无效重试]`** + **工程路径问题（已修）**：第 2 轮已写出正确的 `dwd_traffic_session_di` 分组统计 SQL（0 报错），但后续又多跑 3 条全表唯一性核查 SQL，最后一条因中文 `purpose` 过长触发 Windows 260 字符路径限制 `[Errno 2]`（已通过 `sandbox_stub.py` 文件名截断修复）。
  - `smoke_003`（`WRONG_RESULT`，`gold=31, pred=1`，`6 rounds`，`67,743 tokens`，`57.1s`）：
    - **`[多轮无效重试]`**：第 5 条 SQL 已正确写出 7 月 31 天的按日加购数查询（`dim_date LEFT JOIN dwd_interaction_cart_event_di`），但第 6 条为了自己预览方便多跑了一句 `GROUP_CONCAT` 拼成 1 行，第 7 条又查 `information_schema.tables`，导致评测器取末条业务 SQL 时被判行数不符。
- **优化方案（单变量推进）**：
  1. **Exp-1（外键级联剪枝，下一轮立即执行）**：修改 `app/metadata/services/search.py` 的 `ColumnContextBuilder._add_foreign_key_context()`，改为**闭合外键剪枝**（仅当 `target_table` 同在核心 `participating_tables` 内时才补入 `FOREIGN_KEY` 与 `REFERENCE_TARGET`），消除无关维表与无关主键膨胀；先跑 L1 全量 18 题（0 Token）与 L2 `--limit 3` 验证。
  2. **Exp-2（Prompt 控轮次与防冗余 SQL，Exp-1 验证后执行）**：修改 `resources/assistant/explorer/prompt.md`，禁止在召回命中后盲目 `SHOW TABLES` / `information_schema`、禁止写完主口径 SQL 后再跑 `GROUP_CONCAT` 拼串或多余全表校验 SQL，确保拿到主查询结果即止。

---

### [v0_baseline] L1 离线召回基线建档 — 结论：L1 基准
- **变更边界 & 产物**：
  - 未修改检索与 Prompt 逻辑（仅接入 Phase 0 Trace 与 BudgetGuard 观测）；
  - L1 产物：`evals/outputs/l1_v0_baseline_20261209_090634.json`
  - Trace 日志：`logs/agent_trace_2026-12-09_17-06-34.jsonl`
- **L1 实测分析**：
  - 准确率已达标：`TableFull=100.0%`、`MetricRecall=100.0%`、`ColRecall=97.5%(oracle) / 98.6%(raw)`。
  - 核心瓶颈确认：**`[外键/载荷膨胀]`**。`limit_per_type=5` 实际膨胀出 **93~109 列（`18.6x ~ 21.7x`）**，单次 `recall_context` 载荷即耗 **6,341 ~ 7,475 Tokens**；抽样可见 `5_context_assembly` 中 `foreign_key`（如 66 列）、`reference_target`（27 列）、`primary_key`（16 列）占绝大部分冗余。
- **下一轮假设**：先执行 **Exp-1** 收紧 `ColumnContextBuilder` 外键级联膨胀，验证在不损失召回率的前提下将单次载荷 Token 压降 50%+。

---

## 附：固定归因标签枚举（统一口径，方便后期统计占比）
`[召回漏列]` `[外键/载荷膨胀]` `[口径/语义歧义]` `[SQL语法/方言错]` `[多轮无效重试]` `[金标/数据瑕疵]`
