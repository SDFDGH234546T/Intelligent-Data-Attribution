# DataAgent Mini 数据模型图

> 基于 [ARCHITECTURE.md](../ARCHITECTURE.md) 与各模块源码定义核实整理，严格区分**落库表模型（ORM/数据库实体）**与**内存/检索/请求响应模型（dataclass/Pydantic/ES 索引文档）**。

---

## 1. PostgreSQL 落库表模型（ORM / 数据库实体）

涵盖三个独立 PG 数据库：`auth`（`app/identity/models/`）、`langgraph`（`app/assistant/models/conversation.py` 及 `AsyncPostgresSaver` 托管表）、`meta`（`app/metadata/models/catalog.py`）。

```mermaid
erDiagram
    %% ===== auth 库：身份与 Doris 凭据 =====
    doris_query_identities {
        varchar role_name PK "Doris 角色名"
        varchar query_user UK "Doris 只读账号"
        text encrypted_password "Fernet 密文密码"
        varchar workload_group "工作负载组"
    }

    users {
        int id PK "用户ID (X-User-ID)"
        varchar username UK "用户名"
        varchar doris_role_name FK "关联 Doris 角色"
    }

    %% ===== langgraph 库：会话目录与检查点 =====
    conversations {
        uuid id PK "会话ID"
        int user_id "业务关联键: auth.users.id"
        varchar title "会话标题(64字)"
        bool is_draft "草稿标记"
        timestamptz deletion_requested_at "逻辑删除时间戳"
    }

    langgraph_checkpoints {
        varchar thread_id PK "业务关联键: conversations.id"
        varchar checkpoint_id PK "AsyncPostgresSaver 托管检查点"
    }

    %% ===== meta 库：语义元数据目录 =====
    table_info {
        varchar name PK "Doris 表名"
        varchar role "表角色(fact/dim)"
        json primary_key_columns "逻辑主键列表"
        varchar value_index_cursor_column "取值增量游标列"
    }

    column_info {
        varchar t_name PK,FK "所属表名"
        varchar name PK "字段名"
        varchar type "Doris 数据类型"
        bool index_values "取值索引开关"
        varchar reference_t_name FK "自引用维表名"
        varchar reference_c_name FK "自引用维字段名"
        jsonb value_index_cursor_value "取值增量水位"
    }

    metric_info {
        varchar name PK "指标唯一名"
        text description "指标口径说明"
        json alias "同义词别名"
    }

    column_metric {
        varchar t_name PK,FK "关联表名"
        varchar c_name PK,FK "关联字段名"
        varchar metric_name PK,FK "关联指标名"
    }

    %% ===== 关系定义 =====
    doris_query_identities ||--o{ users : "授权多个用户(FK)"
    users ||--o{ conversations : "拥有多条会话(跨库逻辑关联)"
    conversations ||--o{ langgraph_checkpoints : "持久化检查点(thread_id)"

    table_info ||--|{ column_info : "包含多个字段(FK)"
    column_info }o--o| column_info : "引用维度字段(自引用FK)"
    column_info ||--o{ column_metric : "参与多个指标(FK)"
    metric_info ||--o{ column_metric : "依赖多个字段(FK)"
```

---

## 2. 内存 / ES 检索 / 请求响应模型（dataclass / Pydantic / ES 索引文档）

涵盖核心运行态、ES 索引文档与工具/接口契约，均**不落库至 PostgreSQL**（来源：`app/metadata/models/search.py`、`app/identity/models/doris.py`、`app/query/models/`、`app/assistant/models/chat.py`、`app/assistant/services/run.py`）。

```mermaid
classDiagram
    direction TB

    %% ===== 对话流与进程内运行态 =====
    class ChatStreamRequest {
        <<Pydantic 请求>>
        +UUID conversation_id
        +UserMessageRequest message
    }

    class _ConversationRun {
        <<dataclass 进程内运行态>>
        +Future ready
        +deque~RunEvent~ events
        +int replay_bytes
        +bool finished
        +Task task
    }

    class ChatStreamEvent {
        <<Pydantic SSE 帧>>
        +Literal type "message/thinking/delta/subagent_status/error/done"
    }

    class MessageResponse {
        <<Pydantic 消息>>
        +str message_id
        +MessageRole role
        +list~MessagePart~ parts
        +list~Attachment~ attachments
    }

    %% ===== 元数据 ES 索引与语义召回 =====
    class SemanticResourceRecallRequest {
        <<Pydantic 请求>>
        +list~str~ terms
        +list~SemanticResourceType~ resource_types
        +int limit_per_type
    }

    class SemanticIndexDocument {
        <<dataclass / ES 文档>>
        +str id "UUID5 幂等键"
        +str resource_key
        +SemanticTextType text_type
        +list~float~ embedding "1024维向量"
        +dict payload "字段或指标快照"
    }

    class ValueInfo {
        <<dataclass / ES 取值文档>>
        +str value
        +str t_name
        +str c_name
    }

    class SemanticResourceRecallResponse {
        <<Pydantic 响应>>
        +Literal status "success / partial"
        +list~SemanticTableContext~ tables
        +list~SemanticColumnRecallResult~ columns
        +list~SemanticMetricRecallResult~ metrics
        +list~SemanticValueRecallResult~ values
        +list~SemanticRecallFailure~ failures
        +bool truncated
    }

    %% ===== 只读取数与凭据解封 =====
    class ResolvedQueryPrincipal {
        <<dataclass 内存凭据>>
        +str role_name
        +str query_user
        +str password "不落库/不进日志"
    }

    class QueryValidationResult {
        <<Pydantic 校验>>
        +bool valid
        +str normalized_sql
        +list~str~ issues
    }

    class AnalysisQueryResult {
        <<Pydantic 结果摘要>>
        +str path "沙箱 CSV 路径"
        +list~str~ columns
        +int row_count
        +list~dict~ sample
    }

    %% ===== 关系定义 =====
    ChatStreamRequest "1" --> "1" _ConversationRun : 启动或绑定运行态
    _ConversationRun "1" o-- "0..512" ChatStreamEvent : 缓冲 SSE 事件
    ChatStreamEvent "1" *-- "0..1" MessageResponse : 承载完整消息

    SemanticResourceRecallRequest "1" ..> "*" SemanticIndexDocument : 检索 column/metric 索引
    SemanticResourceRecallRequest "1" ..> "*" ValueInfo : 检索 value 索引
    SemanticIndexDocument "*" --> "1" SemanticResourceRecallResponse : RRF 融合并组装
    ValueInfo "*" --> "1" SemanticResourceRecallResponse : 组装枚举取值

    ResolvedQueryPrincipal "1" ..> "1" AnalysisQueryResult : 鉴权连接 Doris 执行查询
    QueryValidationResult "1" --> "0..1" AnalysisQueryResult : 校验通过后流式落盘
```

---

## 3. 模型边界说明

- `MetricInfo.relevant_columns` 在 `app/metadata/models/catalog.py` 中声明了 `__allow_unmapped__ = True`，属于查询时通过 `column_metric` 回填的**内存属性**，非 PostgreSQL 表列。
- `doris_query_identities`（落库密文）与 `ResolvedQueryPrincipal`（内存明文凭据）分别归属落库表模型与运行时内存模型。
- ES 索引 `data-agent-column` / `data-agent-metric` 对应 `SemanticIndexDocument`，`data-agent-value` 对应 `ValueInfo`，均不落库至 PostgreSQL。
