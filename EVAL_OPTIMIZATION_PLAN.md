# DataAgent Mini 分阶段评测与 Token 优化方案

> 本文档基于对当前仓库代码的实地核查与需求对齐整理，用于在**项目部署前**补齐详细可观测日志，并按阶段建立「基线度量 → 精准归因 → 低侵入优化 → 回归验证」的闭环体系。远程服务器数据底座部署与本机联调/评测接入步骤见配套文档 [DEPLOYMENT_PLAN.md](DEPLOYMENT_PLAN.md)。

---

## 1. 对齐结论与设计原则

| 设计分支 | 已确认方案 | 核心考量 |
| --- | --- | --- |
| **阶段切分** | **Phase 1 分层拆解**：L1 独立测 `recall_context`（零 LLM Token），L2 测 `planner → explorer` 到 SQL 产出即止（截断 `analyst`/`reviewer`）；后续 Phase 2 测分析/审查，Phase 3 测全链路 | 召回层可零成本快速迭代；L2 保留 Planner 委派链路才能真实暴露二跳与上下文 Token 损耗 |
| **SQL 正确性判据** | 经远程服务器直连真实 Doris，以**执行结果集比对（Execution Accuracy, EX）**为核心判据；L2 阶段使用本地目录 Stub 替代 Docker 沙箱 | 同义 SQL 写法多，结果集比对最客观；跳过容器开销可显著提升评测速度与稳定性 |
| **调用次数上限（L2）** | **有限重试早停模式（仅 L2 评测）**：`planner ≤ 1`、`explorer ≤ 5`（1 次 `recall_context` + 1 次首次 `execute_sql` + 最多 **3 次** SQL 纠错重试；业务 SQL 成功或 `permission_denied` 立即早停）；生产环境单独配置防死循环护栏 | 兼顾省 Token（成功即早停，省去 2 轮汇报汇总）与 SQL 容错，同时能区分 `First-Pass EX` 与 `Retry EX` |
| **日志与可观测性** | **内置统一可观测中间件 + 本地结构化 Trace JSONL**（生产与评测共用，兼容现有 LangSmith）；**召回阶段 6 步明细在生产与评测一律全量记录** | 零外部 SaaS 依赖；前期并发不高，全量 6 步明细便于随时回溯任意线上/离线召回 Bad Case，且绝不污染 LLM 上下文 |
| **评测数据集** | 先构建 **15~20 条精简冒烟集**（聚焦单轮高频问数，同步标注 L1 期望召回与 L2 金标 SQL），跑通闭环后再扩充多轮与越权场景 | 快速产出首份基线并验证优化收益，降低初期标注成本 |
| **优化边界** | **渐进低侵入优化**：先测基线，优先优化召回剪枝/紧凑序列化、Prompt 控轮次、Cache 命中与分模型策略，暂不改动 `planner → explorer` 主架构 | 最小改动原则，优先消除已定位的高确定性 Token 浪费 |

---

## 2. 现状核查与核心瓶颈诊断

通过核查后端核心链路，当前在**可观测性**与**Token 效率**上存在以下具体缺口：

1. **本地日志缺少 LLM/工具级遥测**：
   - `app/shared/observability/log.py` 目前仅输出粗粒度回合起止与异常，未记录每次 LLM 调用的 Token（`input` / `output` / `cache_read` / `reasoning`）、消息体积、工具入参/出参大小与分步耗时。
   - `scripts/trace_report.py` 与 `scripts/langsmith_server.py` 依赖云端 LangSmith 且仅聚合耗时与调用次数，未拉取 Token 明细。
2. **流式 Token 上报需核查开启**：
   - `app/assistant/agents/model_factory.py` 中 `create_configured_model` 设置了 `streaming=True`，但未显式传递 `stream_usage=True`，流式场景下可能缺失 `usage_metadata`（落地 Phase 0 时须首先验证并补齐）。
3. **Phase 1 高概率 Token 消耗热点**：
   - **召回载荷膨胀**：`app/metadata/services/search.py` 的 `ColumnContextBuilder._add_foreign_key_context()` 会将参与表的**全部外键列及其引用目标列**免费补入（不受 30 列名额限制），注释示例即出现“5 条直接命中膨胀为 75 个字段”；`app/assistant/agents/tools/semantic_recall.py` 序列化为较冗长的嵌套 JSON，且作为 `ToolMessage` 在后续每轮 LLM 调用中重复计费。
   - **多余工具轮次**：`resources/assistant/explorer/prompt.md` 第 22 行鼓励在 `execute_sql` 后使用 Python/文件工具核验 Schema、空值率与主键唯一性，导致简单查数也会触发额外的 `shell` 轮次；同时若召回不准会触发 `SHOW TABLES` / `information_schema` 多轮试探。
   - **推理与前缀缓存开销**：`DataAgentDeepSeek` 默认使用 `deepseek-flash`（带 `reasoning_content` 思考过程），`reasoning_tokens` 既拉长耗时又增加输出 Token；另外 `app/assistant/agents/middleware/message_context.py` 在每条 `HumanMessage` 头部动态前置 `当前时间：{received_at}`，需评估其对多轮或同类任务 Prompt Prefix Cache 命中率的影响。
4. **附带代码隐患（待顺带修复）**：
   - `app/metadata/services/search.py` 第 669 行 `_collect_semantic_matches` 中的 `asyncio.gather(...)` 未传 `return_exceptions=True`（同文件第 709 行 `_collect_value_matches` 已传），单路 ES 异常会直接抛错而非按设计降级为 `partial`。

---

## 3. 总体分阶段路线图

```mermaid
flowchart LR
    P0["Phase 0: 可观测性与详细日志\n(Middleware + JSONL + Token 采集)"]
    P1A["Phase 1-L1: 元数据召回离线评测\n(零 LLM Token, 远程 PG/ES)"]
    P1B["Phase 1-L2: Text-to-SQL 评测\n(Planner→Explorer, 远程 Doris EX)"]
    OPT["Phase 1 渐进优化迭代\n(召回瘦身 / Prompt / Cache / 分模型)"]
    P2["Phase 2: 分析与审查评测\n(Analyst + Reviewer + Docker 沙箱)"]
    P3["Phase 3: 全链路端到端与上线监控\n(多轮 / 权限 / 线上抽样回归)"]

    P0 --> P1A --> P1B --> OPT --> P2 --> P3
```

- **Phase 0（前置基础）**：补齐本地结构化 Trace 日志与流式 Token 统计，确保生产与离线评测输出同一套可分析数据。
- **Phase 1（当前重点）**：
  - **L1 召回层**：离线批量调用 `SemanticRecallHandler.search()`，零 LLM 费用，快速定位表/列/指标/取值召回率与载荷体积。
  - **L2 取数层**：在有限重试预算（`planner ≤ 1`、`explorer ≤ 5`，最多 3 次 SQL 纠错重试，业务 SQL 成功后早停）下直连远程 Doris 校验 `Final EX` 与 `First-Pass EX`，定位召回不足、重试率与 Token 消耗瓶颈。
  - **单变量优化迭代**：基于基线数据，按 ROI 从高到低逐项验证优化收益，每轮产出与基线的量化对比报告。
- **Phase 2（后续扩展）**：接入真实 Docker 沙箱，评测 `analyst`（统计/归因/图表代码成功率、HTML 产物完整性）与 `reviewer`（审查拦截准确率、是否产生无谓返工）。
- **Phase 3（上线前后）**：扩充 50+ 条全量回归集（覆盖多轮追问、`growth`/`supply_chain` 越权拒答、复杂归因），并把 Phase 0 日志接入线上日常成本与成功率监控。

---

## 4. Phase 0：详细日志与可观测性设计

### 4.1 架构与挂载点

采用**最小侵入**方式，在现有 `deepagents` 中间件体系与召回服务中补齐可观测链路：

1. **LLM 与工具调用观测（`ObservabilityMiddleware`）**：挂载于 `planner` 与 3 个 Specialist（构造时传入 `agent_name`），通过 `awrap_model_call` 记录耗时、输入消息角色体积与响应 `usage_metadata`，通过 `awrap_tool_call` 记录 `recall_context`、`execute_sql`、`task`、`shell`、文件工具的入参摘要、出参体积、状态码与耗时。
2. **召回阶段 6 步全量追踪（`RecallTraceCollector`）**：在 `app/metadata/providers.py`、`app/metadata/services/search.py` 与 `app/assistant/agents/tools/semantic_recall.py` 注入轻量上下文采集器，**生产与评测一律全量记录 6 个内部步骤明细**，通过独立日志事件落盘，**绝不写入返回给 LLM 的 `ToolMessage`**（避免反向增加 Token）。
3. **回合汇总（`run_agent_turn` / 评测 Runner 收尾）**：借助 `contextvars` 维护回合级累加器（`TurnMetricsCollector`），在回合结束、早停或异常退出时统一落一条 `turn_summary`。
4. **独立日志通道**：在 `app/shared/observability/log.py` 中新增专用 sink，写入 `logs/agent_trace_{YYYY-MM-DD_HH-mm-ss}.jsonl`（按大小滚动并配置留存天数 `retention`，与主应用日志分离，靠 `trace_id` + `conversation_id` + `eval_run_id` 关联）。

### 4.2 流式 Token 采集前置核查

在 `app/assistant/agents/model_factory.py` 中：
- 对 `DataAgentDeepSeek` / `ChatOpenAI` 显式传入 `stream_usage=True`（并实测验证 DeepSeek API 流式响应返回的 `AIMessage.usage_metadata` 是否完整包含 `input_tokens`、`output_tokens`、`input_token_details.cache_read`、`output_token_details.reasoning`）。
- 若 SDK 在 `awrap_model_call` 返回的 `ModelResponse` 中可稳定取到 `usage_metadata`，直接读取；否则辅以 `AsyncCallbackHandler.on_llm_end` 兜底采集，确保不漏计。

### 4.3 结构化事件 Schema（JSONL）

每行一条 JSON，均携带公共上下文：`ts`、`event_type`、`trace_id`、`conversation_id`、`user_id`、`eval_run_id`（离线评测时非空）、`case_id`（离线评测时非空）。

#### ① `llm_call`（每次大模型调用 1 条）

```json
{
  "event_type": "llm_call",
  "agent": "explorer",
  "model": "deepseek-flash",
  "round_index": 2,
  "latency_ms": 4820,
  "status": "ok",
  "input_messages_count": 5,
  "input_chars_by_role": {
    "system": 1420,
    "human": 180,
    "ai": 640,
    "tool": 11250
  },
  "usage": {
    "input_tokens": 4120,
    "cache_read_tokens": 1280,
    "cache_miss_tokens": 2840,
    "output_tokens": 560,
    "reasoning_tokens": 390,
    "total_tokens": 4680
  },
  "tool_calls_emitted": ["execute_sql"],
  "error": null
}
```

#### ② `tool_call`（每次工具调用 1 条）

```json
{
  "event_type": "tool_call",
  "agent": "explorer",
  "tool_name": "recall_context",
  "call_id": "call_001",
  "latency_ms": 412,
  "status": "ok",
  "args_summary": {
    "terms": ["下单GMV", "商品类目"],
    "resource_types": ["column", "metric", "value"],
    "limit_per_type": 5
  },
  "result_bytes": 18420,
  "result_est_tokens": 4600,
  "metrics": {
    "recall_status": "success",
    "table_count": 6,
    "column_count": 75,
    "metric_count": 5,
    "value_count": 5,
    "truncated": false,
    "failure_count": 0
  },
  "error": null
}
```

> 当 `tool_name == "execute_sql"` 时，`args_summary` 记录 `purpose` 与 `sql`（完整 SQL 便于复盘），`metrics` 记录 `guard_valid`、`guard_issues`、`permission_denied`、`doris_error`、`row_count`、`column_count`。

#### ③ `recall_detail`（每次 `recall_context` 必落 1 条，生产与评测均全量记录 6 步明细）

覆盖召回全流程的 6 个内部步骤，直接定位“是 PG/Embedding 慢、ES 没搜到、cosine 阈值筛掉、RRF 挤掉、还是外键补全膨胀”：

| 步骤 | 采集位置 | 记录内容 | 明确剔除（无观测价值且占空间） |
| --- | --- | --- | --- |
| **Step 1：PG 目录加载** | `providers.py::build_semantic_resource_recall_service` | `latency_ms`、目录总表数/总列数/总指标数 | 未命中的全量目录内容 |
| **Step 2：Embedding 向量化** | `search.py::_retrieve` | 入参 `terms`、`latency_ms`、成功/降级原因 | 1024 维原始浮点向量数组 |
| **Step 3：ES 分通道原始检索** | `search.py::_collect_semantic_matches` / `_collect_value_matches` | 按 `resource_type(column/metric/value)` × `channel(fulltext/vector)` × `term` 记录：`latency_ms`、ES 原始命中 Top-N（`key` + 原始 BM25/cosine `score`）、不在目录白名单被过滤数、词内 `seen_keys` 去重丢弃数、通道异常 | ES 原始 `_source.payload` 完整快照 |
| **Step 4：RRF 融合与截断排名** | `search.py::_rank_context` / `_rank_candidates` | 融合前候选池大小；入选 Top-`limit_per_type` 的 `rrf_score`、`normalized_score` 及**每个候选的 `(term, channel, rank)` 贡献来源**；**截断线外前 5 名临界候选**（如排第 6~10 名，用于诊断“差一点召回”） | 排名靠后的全量长尾候选 |
| **Step 5：上下文装配与膨胀拆解** | `search.py::ColumnContextBuilder.build` | 按 `InclusionReason` 分类统计新增列数与列名清单（`direct_match` / `metric_dependency` / `value_owner` / `foreign_key` / `reference_target` / `primary_key`）；膨胀比（总列数 / 直接命中列数）；触及 30 列名额上限时**被丢弃的列清单** | 重复冗余的完整字段描述副本 |
| **Step 6：工具载荷投影** | `tools/semantic_recall.py::_semantic_recall_payload` | 最终输出给 LLM 的表数/列数/指标数/取值数、JSON 字节数与估算 Token | 原始完整 JSON 正文（已有结构清单可还原） |

```json
{
  "event_type": "recall_detail",
  "call_id": "call_001",
  "request": {
    "terms": ["下单GMV", "商品类目"],
    "resource_types": ["column", "metric", "value"],
    "limit_per_type": 5
  },
  "steps": {
    "1_catalog_load": {"latency_ms": 28, "tables": 45, "columns": 958, "metrics": 114},
    "2_embedding": {"latency_ms": 185, "status": "ok", "term_count": 2, "error": null},
    "3_es_channels": [
      {
        "resource_type": "column",
        "channel": "fulltext",
        "term": "商品类目",
        "latency_ms": 42,
        "raw_hit_count": 15,
        "filtered_not_in_catalog": 0,
        "deduped_in_term": 4,
        "hits": [{"key": "dim_category_info_zip.category_name", "score": 18.42}]
      },
      {
        "resource_type": "column",
        "channel": "vector",
        "term": "商品类目",
        "latency_ms": 55,
        "raw_hit_count": 12,
        "filtered_not_in_catalog": 0,
        "deduped_in_term": 3,
        "hits": [{"key": "dim_category_info_zip.category_name", "score": 0.874}]
      }
    ],
    "4_rrf_ranking": {
      "column": {
        "candidate_pool_size": 48,
        "truncated": true,
        "selected": [
          {
            "key": "dim_category_info_zip.category_name",
            "rrf_score": 0.032787,
            "norm_score": 1.0,
            "sources": ["商品类目/fulltext#1", "商品类目/vector#1"]
          }
        ],
        "borderline_dropped_top5": [
          {"key": "dim_category_info_zip.parent_category_id", "rrf_score": 0.015152, "norm_score": 0.462}
        ]
      }
    },
    "5_context_assembly": {
      "by_reason_count": {
        "direct_match": 5,
        "metric_dependency": 6,
        "value_owner": 2,
        "foreign_key": 28,
        "reference_target": 24,
        "primary_key": 10
      },
      "bloat_ratio": 15.0,
      "ranked_cap_hit": false,
      "dropped_by_cap": []
    },
    "6_payload_projection": {
      "tables": 6,
      "columns": 75,
      "metrics": 5,
      "values": 5,
      "payload_bytes": 18420,
      "est_tokens": 4600
    }
  }
}
```

#### ④ `turn_summary`（每回合 1 条）

> 以下为生产完整回合示例；L2 评测有限重试早停模式下，`total_llm_rounds ≤ 6`（`planner=1`、`explorer≤5`），理想一次通过路径为 3 轮。

```json
{
  "event_type": "turn_summary",
  "status": "ok",
  "total_latency_ms": 14350,
  "total_llm_rounds": 4,
  "total_tool_calls": 3,
  "tokens_total": {
    "input": 12450,
    "cache_read": 5120,
    "output": 1480,
    "reasoning": 920,
    "total": 13930
  },
  "by_agent": {
    "planner": {"llm_rounds": 2, "input_tokens": 3100, "output_tokens": 420, "latency_ms": 4100},
    "explorer": {"llm_rounds": 2, "input_tokens": 9350, "output_tokens": 1060, "latency_ms": 10250}
  },
  "by_tool": {
    "task": {"count": 1, "latency_ms": 10250},
    "recall_context": {"count": 1, "latency_ms": 412, "result_bytes": 18420},
    "execute_sql": {"count": 1, "latency_ms": 230, "error_count": 0}
  },
  "sql_history": [
    {"seq": 1, "sql": "SELECT ...", "status": "success", "row_count": 12}
  ]
}
```

### 4.4 配置开关与安全约束

- 在 `conf/app_config.yaml` 的 `log` 下增加配置：
  - `trace_enabled: true`（开启 `agent_trace_*.jsonl` 写入，含 `llm_call` / `tool_call` / `recall_detail` / `turn_summary`）
  - `trace_rotation: "20MB"`、`trace_retention: "14 days"`（因为全量 `recall_detail` 单条约 15~30KB，显式配置滚动与留存防止磁盘累积占满）
  - `trace_log_llm_messages: false`（默认不落完整对话正文，调试时按需开启）
- 不记录任何密码、API Key 或 Doris 凭据；`sql` 与 `args_summary` 对超长字段做安全截断（如单字段 > 8KB 截断并标记 `truncated_bytes`）。
- 异步队列写盘（复用 `loguru` 的 `enqueue=True`），不阻塞主事件循环。

---

## 5. Phase 1 分层评测架构设计

### 5.1 L1：元数据召回层离线评测（零 LLM Token）

- **执行入口**：新增 `evals/run_l1.py`，直接初始化 `PostgresClientManager(meta)`、`AsyncElasticsearch`、`EmbeddingClient`，复用 `SemanticRecallHandler.search()`（连远程 PG/ES 与 Embedding API）。
- **测试输入**：每条样本支持两组输入：
  1. `oracle_terms`（人工标注的理想拆词，纯粹测检索引擎上限）；
  2. `raw_question`（直接用用户原话作为单 term，测无拆词下限）。
- **核心指标**：
  - **Table Recall**：金标 SQL 所需表是否全部命中（Full-Hit Rate & Mean Recall）。
  - **Column Recall**：金标 SQL 所需关键业务列（过滤列、分组列、聚合列）命中率。
  - **Metric Recall**：涉及指标口径的样本中，目标指标命中率。
  - **Value Recall**：涉及具体枚举值的样本中，目标 `(table, column, value)` 命中率。
  - **载荷效率指标**：
    - `avg_returned_columns`（平均返回总列数）
    - `column_bloat_ratio` = `返回总列数 / 直接命中列数`（直观度量外键/主键补全膨胀程度）
    - `avg_payload_chars` / `avg_payload_est_tokens`（`_semantic_recall_payload` 序列化后体积）
    - `truncated_rate`（触及 30 列名额上限比例）
    - `p50_latency_ms` / `p95_latency_ms`

### 5.2 L2：端到端 Text-to-SQL 评测（`planner → explorer`，真连 Doris）

#### 截断、调用上限与轻量化运行方式（不改生产代码主流程）

在 `evals/harness/l2_runner.py` 中构造评测专用图装配，并通过确定性中间件 `BudgetGuardMiddleware` 管控调用次数与早停：

1. **复用真实组件**：真实 `AgentManager` 模型客户端、真实 `SemanticRecallHandler`（连远程 PG/ES，并自动落盘 `recall_detail` 6 步明细）、真实 `QueryExecutionHandler`（走 `QueryGuardService` + 远程 Doris 角色池）。
2. **本地 Stub 替代 Docker 沙箱**：实现轻量 `LocalEvalSandboxStub`（满足 `write_artifact` 与 `graph_backend` 接口，把 CSV 写到 `evals/outputs/<run_id>/<case_id>/` 本地临时目录），**无需拉起 Docker 容器**。
3. **有限重试预算与成功早停机制（仅 L2 评测生效）**：
   - **单角色调用上限**：`planner_max_llm_calls = 1`（只允许 1 次委派 `explorer`），`explorer_max_llm_calls = 5`（1 次 `recall_context` + 1 次首次 SQL + 最多 **3 次**纠错重试）；
   - **业务 SQL 成功早停**：当 `explorer` 调用 `execute_sql` 且 SQL 为业务查询（排除 `SHOW TABLES` / `information_schema` 探测语句）并**执行成功**（或返回不可重试的 `permission_denied`）时，立即触发受控早停异常（`EvalEarlyStop`）结束本轮，**省去 `explorer` 汇报和 `planner` 汇总 2 轮纯文本 Token**；若 SQL 执行报错则不早停，允许模型根据错误信息继续重试（最多 3 次）；
   - **超限拦截**：若 `explorer` 用满 5 次模型调用仍未发出有效业务 `execute_sql`，立即中止并记为 `BUDGET_EXCEEDED_NO_SQL`；
   - **与生产隔离**：生产环境通过 `conf/app_config.yaml` 配置独立防死循环护栏（如 `planner ≤ 6`、`explorer ≤ 10`）；L2 CLI 也提供 `--explorer-max-calls` 参数（默认 `5`），可按需调整。
4. **截断下游与无 Checkpoint 污染**：
   - 评测时使用内存 `MemorySaver`（不污染远程 PG `langgraph` 库）；
   - 拦截对 `analyst` / `reviewer` 的 `task` 委派及 `shell` 工具调用（记录越界尝试计数后直接拦截返回，不烧额外 Token）。
5. **提取最终 SQL**：从 `execute_sql` 工具轨迹中捕获本次产生的业务 SQL（排除 `SHOW TABLES` / `information_schema`）。

#### SQL 执行结果比对规则（Execution Accuracy, EX）

为避免合法 SQL 写法差异导致误判，采用分层规范化比对（`evals/metrics/sql_compare.py`）：

1. **执行与抽样**：用同一角色账号在远程 Doris 上分别执行 `gold_sql` 与 `pred_sql`（均受只读校验与超时保护，例如 30s 超时、结果集上限保护）。
2. **值规范化**：
   - `Decimal` / `float` 统一按相对/绝对容差比对（默认 `abs_tol=1e-4`、`rel_tol=1e-4`）；
   - `DATE` / `DATETIME` 统一转 ISO 字符串；
   - `NULL` 与 `None` 统一映射；去除数值列前导/尾随无意义零差异。
3. **行列对齐**：
   - **列对齐**：不强求列别名一致，优先按列顺序比对；若列数相同但顺序不同，自动尝试基于值集合做列重排匹配（记录为 `EX_PASS_COL_REORDERED`）；若预测 SQL 多带了辅助展示列（如多选了 ID 或名称），额外统计 **Subset-EX（子集包含通过率）** 作为诊断参考，主指标坚持严格列数匹配。
   - **行对齐**：
     - 样本标注 `order_sensitive: false`（普通分组聚合）：按规范化后的行元组做 **Multiset（Counter）比对**（忽略行序，保留重复行次数）；
     - 样本标注 `order_sensitive: true`（Top-N / 排名 / 趋势排序）：按行序逐行比对。
4. **细粒度结果分类（最多 3 次纠错重试）**：
   - `EX_FIRST_PASS`：首次业务 SQL 即执行成功且结果一致；
   - `EX_RETRY_PASS`：经 1~3 次报错修正后最终结果一致；
   - `WRONG_RESULT`：SQL 可执行但结果集不一致（进一步标记：行数不符 / 数值偏差 / 缺列多列）；
   - `EXEC_ERROR`：直至耗尽 3 次重试机会仍被 `QueryGuardService` 拒绝或 Doris 报错；
   - `BUDGET_EXCEEDED_NO_SQL`：`explorer` 用满 5 次调用仍未发出有效业务 SQL；
   - `NO_SQL`：未触发预算上限即提前结束且未生成业务 SQL。

#### L2 核心指标看板

| 维度 | 核心指标 | 说明 |
| --- | --- | --- |
| **准确率** | `Final EX`（最终执行准确率） | `EX_FIRST_PASS + EX_RETRY_PASS` 占比，主质量指标 |
| **准确率** | `First-Pass EX`（首次执行准确率） | 衡量“1 次召回 + 1 次写 SQL”直接写对的能力 |
| **准确率** | `Retry Pass Rate`（重试修复率） | 衡量报错后自我修正的收益与额外 Token 代价 |
| **准确率** | `SQL Valid Rate`（可执行率） | 通过 `QueryGuard` 且 Doris 无报错的比例 |
| **准确率** | `Budget Exceeded Rate` | `BUDGET_EXCEEDED_NO_SQL` 占比 |
| **Token 成本** | `Avg Total Tokens / Case` | 拆分 `planner`（1 轮）vs `explorer`（≤5 轮），再拆分 `input / cache_read / output / reasoning` |
| **Token 成本** | `Cache Hit Ratio` | `cache_read_tokens / input_tokens` |
| **Token 成本** | `Est. Cost / 100 Queries (RMB)` | 按当前模型单价折算，便于跨模型方案横向比较 |
| **执行效率** | `Avg LLM Rounds / Case` | 监控是否逼近理想路径（3 轮 = 1 Planner + 2 Explorer），上限 6 轮 |
| **执行效率** | `Avg SQL Attempts / Case` | 平均每题发起的业务 `execute_sql` 次数（理想为 1.0） |
| **执行效率** | `Avg Recall Payload Tokens` | 联动 `recall_detail` 定位召回体积占比 |
| **执行效率** | `Blocked Tool Attempts` | 记录在 L2 预算内试图调用被截断工具（`shell` / `analyst` / `reviewer`）的次数 |
| **执行效率** | `P50 / P95 Latency (s)` | 端到端响应时间 |

---

## 6. 15~20 条精简冒烟评测集规划

### 6.1 样本结构规范（`evals/datasets/phase1_smoke.jsonl`）

每条样本同时服务 L1 与 L2：

```json
{
  "case_id": "smoke_001",
  "category": "metric_join",
  "difficulty": "medium",
  "user_role": "admin",
  "reference_time": "2026-04-01 10:00:00",
  "question": "统计2025年各一级类目的下单GMV前5名",
  "expected_recall": {
    "oracle_terms": ["一级类目", "下单GMV"],
    "required_tables": ["dwd_trade_order_detail_di", "dim_category_info_zip"],
    "required_columns": [
      ["dwd_trade_order_detail_di", "receivable_amount"],
      ["dim_category_info_zip", "category_name"]
    ],
    "required_metrics": ["下单GMV"],
    "required_values": []
  },
  "gold_sql": "SELECT ... LIMIT 5",
  "order_sensitive": true,
  "notes": "需注意 dim_category_info_zip 拉链表当前生效过滤或按业务日期对齐"
}
```

> 说明：`reference_time` 用于固定相对时间问法（如“上个月”、“近7天”）的语义确定性，评测注入 `additional_kwargs["received_at"]` 以复用 `MessageContextMiddleware`，确保多次回归结果完全可复现。

### 6.2 建议分层配比（18 条）

基于 `conf/meta_config.yaml`（`ecommerce` 库的 45 张表、114 个指标）：

| 类别 | 条数 | 典型考察点 |
| --- | --- | --- |
| **A. 单表基础统计** | 4 | 单事实表聚合、去重计数、简单筛选（测最简问数是否存在过度推理与冗余轮次） |
| **B. 多表星型 JOIN** | 4 | 事实表关联渠道/店铺/品牌/地域等维表（测外键召回与 JOIN 粒度正确性） |
| **C. 拉链表（`*_zip`）关联** | 3 | 关联 `dim_category_info_zip` / `dim_sku_info_zip` / `dim_user_info_zip` 等（测防笛卡尔积与生效记录过滤） |
| **D. 业务指标口径** | 3 | 直接提问 `meta_config.yaml` 中定义的复合指标（测指标召回与公式忠实度） |
| **E. 枚举取值过滤** | 2 | 问题含具体中文品类、渠道名或状态词（测 `value` 索引召回与精确过滤值） |
| **F. 相对时间窗口** | 2 | 结合 `reference_time` 的同比/环比/近 N 天/上月统计（测 `dim_date` 与时间条件生成） |
| **合计** | **18** | 后续 Phase 1.5 再扩充至 40~50 条（补入多轮追问、`growth`/`supply_chain` 越权 `permission_denied` 与不可回答拒答） |

### 6.3 金标预校验脚本

在正式跑评测前，通过 `evals/validate_dataset.py` 对 `phase1_smoke.jsonl` 做一次性预检：
1. 校验每条 `required_tables` / `required_columns` / `required_metrics` 均存在于当前 `conf/meta_config.yaml`；
2. 经远程 Doris 实际执行每条 `gold_sql`，确认 0 报错且返回非空结果集（避免“空表假通过”），并缓存金标结果快照与行数供核对。

---

## 7. Phase 1 渐进低侵入优化实验清单

所有优化严格遵循**先基线、单变量对照、以数据说话**流程：

### Step 0：建立基线（`v0_baseline`）
- 不改任何业务逻辑，完整跑一遍 L1 与 L2（18 条冒烟集），产出基线报告与每条样本的 Token 分解表，明确瓶颈占比（例如：是 `recall_context` 载荷过大？是单次召回不足导致 `explorer` 触发 `BUDGET_EXCEEDED_NO_SQL`？还是 `reasoning_tokens` 占比过高？）。

### 优化实验队列（按预期 ROI 排序）

| 编号 | 优化方向 | 涉及文件（低侵入） | 具体手段 | 重点观察指标 |
| --- | --- | --- | --- | --- |
| **Exp-1** | **召回载荷瘦身与外键剪枝** | `app/metadata/services/search.py`、`app/assistant/agents/tools/semantic_recall.py` | ① 约束 `_add_foreign_key_context`：仅补与本次参与表之间**可相互连接的外键**，或对非命中目标表的外键只保留极简元数据（去掉多余 `examples`/`alias`），避免 5 列膨胀至 75 列；② `_semantic_recall_payload` 剔除空值/空数组键，测试**紧凑文本/DSL 格式**替代冗余嵌套 JSON（预计单次召回载荷缩减 50%~70%） | L1 载荷 Token、L2 `explorer` 输入 Token、`First-Pass EX` 是否无损 |
| **Exp-2** | **Prompt 控轮次与防冗余工具调用** | `resources/assistant/explorer/prompt.md`、`resources/assistant/planner/prompt.md` | **L2 直接生效**：① 引导 `explorer` 首次 `recall_context` 一次性打包完整 `terms` 与 `resource_types`，避免碎步二次召回或无谓 `SHOW TABLES` 触发 `BUDGET_EXCEEDED_NO_SQL`；② 精简 `planner` 委派 `description`（清晰传达指标/维度/时间约束且去冗余）；**生产非早停回合收益（Phase 2 回归验证）**：③ 明确“单纯查数”完成后直接交付，禁止 `explorer` 额外调用 `shell`/Python 二次核验与 `planner` 重复 `read_file` | **L2**：`Budget Exceeded Rate`、`First-Pass EX`、`Blocked Tool Attempts`、总 Token；**生产/Phase 2 抽检**：`shell` / `read_file` 调用次 |
| **Exp-3** | **Prompt Cache 与推理开销调优** | `app/assistant/agents/middleware/message_context.py`、`conf/app_config.yaml` | ① 检查动态时间戳注入方式与 System Prompt 稳定性，最大化 DeepSeek `cache_read_tokens` 占比；② 对比开启/关闭深度思考（或区分普通 Chat 模型 vs 推理模型）在单轮取数场景的 `reasoning_tokens` 与 EX 权衡 | `Cache Hit Ratio`、`reasoning_tokens` 占比、P95 延迟 |
| **Exp-4** | **按 Specialist 分模型路由** | `conf/app_config.yaml`（已有 `agent.specialists` 机制） | 评估 `planner` 使用更轻量快速模型（只做意图理解与任务委派）、`explorer` 保留强 SQL 模型，构建「准确率 - 成本 - 延迟」帕累托对比表 | 分角色成本、总延迟、`First-Pass EX` |
| **Exp-5** | **Bad Case 驱动的召回精度调优** | `app/metadata/services/search.py`、`conf/meta_config.yaml` | 根据 L1/L2 漏召回样本，针对性补充高频业务别名、调整 ES 全文/向量字段权重或 `_RRF_K` / `limit_per_type`（`_collect_semantic_matches` 缺失 `return_exceptions=True` 已在 Phase 0 修复） | L1 Table/Column/Metric Recall、L2 First-Pass EX |

---

## 8. 拟新增目录与代码边界

严守最小侵入原则，评测框架独立置于 `evals/` 目录，不向 `app/` 注入评测业务逻辑：

```text
app/
├── assistant/agents/
│   ├── model_factory.py                 # [微改] 核查/开启 stream_usage=True
│   ├── manager.py                       # [微改] 挂载 ObservabilityMiddleware / BudgetGuardMiddleware
│   ├── middleware/
│   │   ├── observability.py             # [新增] 统一 LLM/Tool/Turn 结构化 Trace 中间件
│   │   └── budget_guard.py              # [新增] 确定性模型调用次数上限与评测早停护栏
│   └── tools/
│       └── semantic_recall.py           # [微改] 采集 Step 6 载荷投影体积并触发 recall_detail 落盘
├── metadata/
│   ├── providers.py                     # [微改] 采集 Step 1 PG 目录加载耗时与规模
│   └── services/
│       ├── recall_trace.py              # [新增] RecallTraceCollector（6 步召回明细采集与落盘）
│       └── search.py                    # [微改] 埋点 Step 2~5 + 修复 _collect_semantic_matches return_exceptions
├── shared/
│   ├── config/app_config.py             # [微改] log.trace_* 与 agent 调用预算配置项
│   └── observability/log.py             # [微改] 新增 agent_trace_*.jsonl 独立 sink（含 retention）
evals/                                   # [新增] 独立评测套件（仅开发/评测期运行）
├── datasets/
│   └── phase1_smoke.jsonl               # 18 条 Phase 1 冒烟金标集
├── harness/
│   ├── sandbox_stub.py                  # 本地目录 Stub（替代 Docker 沙箱）
│   ├── l1_runner.py                     # L1 召回离线评测执行器
│   └── l2_runner.py                     # L2 planner(≤1)→explorer(≤5) 最多3次重试早停评测执行器
├── metrics/
│   ├── recall_metrics.py                # Table/Column/Metric/Value Recall & 载荷/6 步瓶颈分析
│   ├── sql_compare.py                   # 远程 Doris 执行与 EX 结果集规范化比对
│   └── trace_analyzer.py                # 读取 agent_trace JSONL，统计 Token/轮次/召回分步延迟
├── reports/
│   └── diff_report.py                   # 对比两次评测 Run（baseline vs exp），生成 Markdown 对比表
├── validate_dataset.py                  # 远程 Doris 校验金标集可用性
├── run_l1.py                            # CLI: uv run python -m evals.run_l1
└── run_l2.py                            # CLI: uv run python -m evals.run_l2 --tag v0_baseline
```

> 附带提醒：后续落地时需把 `evals/outputs/`（含运行生成的临时 CSV 与单次原始明细）加入 `.gitignore`，避免大文件误提交。

---

## 9. 推荐实施顺序与验收节点

待你评审确认本方案后，建议按以下 5 步依次推进，每步独立可验收：

1. **Step 1（Phase 0 日志与护栏落地）**：验证 `stream_usage=True` + 实现 `ObservabilityMiddleware`、`BudgetGuardMiddleware`、`RecallTraceCollector`（6 步召回全量明细）与 `logs/agent_trace_*.jsonl` → 本地跑 1 次对话，确认能完整看到分角色 Token 明细与召回 6 步详情。
2. **Step 2（冒烟集构建与金标校验）**：结合 `conf/meta_config.yaml` 与远程 Doris 真实数据编写 18 条 `phase1_smoke.jsonl` 并通过 `validate_dataset.py` 全部执行校验。
3. **Step 3（L1 + L2 评测脚手架）**：实现 `run_l1.py`、`run_l2.py`、`sql_compare.py` 与 `diff_report.py`。
4. **Step 4（跑出 `v0_baseline` 基线报告）**：在远程 Doris/PG/ES 环境下运行 L1/L2，沉淀基线数据与 Bad Case 清单。
5. **Step 5（按 Exp-1 → Exp-5 逐轮优化）**：每项改动单独跑一轮回归并输出与 `v0_baseline` 的 diff 表（明确展示 EX 变化、单题 Token 降幅、缓存命中率与耗时变化），达标后再开启 Phase 2（`analyst` + `reviewer`）。
