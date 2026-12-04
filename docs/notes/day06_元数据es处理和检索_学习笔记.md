# Day 06：元数据 ES 存储设计与检索原理 — 核心知识与源码精讲

> 原笔记参考：[day06_元数据es处理和检索.txt](./day06_元数据es处理和检索.txt)

## 核心结论：本课要掌握的 3 件事

Day 06 承接元数据持久层（Doris 源表读取），重点攻克**Elasticsearch 元数据存储建模、混合检索融合算法（BM25 + KNN + RRF）以及 ES 实战语法**：

1. **Doris 源表读取的 3 个工程要点**：区分系统元数据表与业务表、防 SQL 注入边界、海量枚举值流式分批防 OOM。
2. **ES 元数据存储设计与“5 个为什么”（核心重点）**：理解为什么只建 3 个索引、为什么拆行存、为什么枚举值不用向量、为什么用 UUID5 做 `_id`、以及双路 RRF 融合逻辑。
3. **ES 实战核心语法**：分词器（`ik_max_word` / `ik_smart`）、Mapping 静态约束、`text` + `keyword` 组合、`_bulk` 批量写与核心 DSL。

---

## 一、Doris 源表持久层（`app/metadata/repositories/source_doris.py`）

1. **两类查询的本质区别**
   * **查表结构**（表是否存在、逻辑主键 `UNIQUE KEY`、列类型）：查数据库自带元数据视图 `information_schema.tables` / `information_schema.columns`。
   * **查业务数据**（样例值、去重枚举值、水位最大值）：查具体业务表。
2. **防 SQL 注入边界（SQLAlchemy Core）**
   * **值参数**（如 `table_name`、水位上下界）：一律用 `:key` 命名占位符绑定，绝不直接拼接。
   * **标识符**（表名、列名）：SQL 语法不支持 `:key` 占位，只能拼接，因此必须先校验白名单或做反引号严格转义。
3. **海量枚举值流式分批防 OOM**
   * 不能 `fetchall()` 一次性把百万级去重值拉进内存，而是采用两级流式分批，边读边批量写入 ES：
     ```python
     # 1. 游标流式拉取，控制单批网络缓冲
     stream = await self._connection.stream_scalars(
         text(sql),
         {"lower_bound": lower_bound, "upper_bound": upper_bound},
         execution_options={"yield_per": batch_size},
     )
     # 2. 按批次 yield 给上层写 ES
     async for batch in stream.partitions(batch_size):
         yield batch
     ```

---

## 二、ES 元数据存储设计与混合检索（核心架构）

### 1. 关键词打分演进：TF-IDF → BM25
* **TF-IDF（老旧）**：词频（TF）越高分越高、全库越稀有的词（IDF）分越高；**缺陷**是同一关键词重复出现 100 次会导致分数无上限膨胀。
* **BM25（ES 默认）**：引入**词频饱和曲线**（同一词出现再多次，得分增长也会趋于平缓上限）+ **文档长度归一化**（避免长文档占便宜）。

### 2. 三大索引的存储与检索全景图

```mermaid
flowchart LR
    subgraph SRC["数据源"]
        PG["PG meta 库<br/>column_info / metric_info"]
        DR["Doris 业务表<br/>去重枚举值"]
    end

    subgraph ES["Elasticsearch 3 个索引 (UUID5 确定性 _id)"]
        I1["data-agent-column<br/>1个列 → 拆 2~N 条文档<br/>(name / alias / description)"]
        I2["data-agent-metric<br/>1个口径 → 拆 2~N 条文档<br/>(name / alias / description)"]
        I3["data-agent-value<br/>1个取值 → 1条文档<br/>(无向量字段)"]
    end

    subgraph SEARCH["在线检索通道"]
        S1["双路召回: BM25全文 + KNN向量(1024维)<br/>→ RRF 融合 1/(60+rank) → Top K"]
        S2["单路召回: BM25 全文 + 精确匹配<br/>→ Top K"]
    end

    PG --> I1
    PG --> I2
    DR --> I3

    I1 --> S1
    I2 --> S1
    I3 --> S2
```

### 3. 源码级 Mapping 与加权细节（对比课堂笔记）
* 源码位置：`app/metadata/repositories/semantic_index.py` & `app/metadata/services/search.py`
* **Mapping 关键配置**：
  * `"dynamic": False`：关闭动态映射，禁止未知字段污染 Mapping。
  * `"text"`：`analyzer: "ik_max_word"` 细粒度分词 + 子字段 `text.raw`（`keyword` 类型，用于精确匹配加权）。
  * `"embedding"`：`dense_vector`，`dims: 1024`（对齐 `BAAI/bge-m3`），`similarity: "cosine"`，底层 `hnsw` 图索引加速 KNN。
  * `"payload"`：`{"type": "object", "enabled": False}` —— 只存原文快照，**不建索引**，极大节省磁盘与内存。
* **精确命中加权（Boost）**（以项目源码为准）：
  * `name: 8.0` > `alias: 6.0` > `description: 4.0`（课堂口述曾举例 8/6/4 对应名称/描述/别名，**实际源码中别名高于描述**，因为业务黑话更常直接命中别名）。
  * 同一个列/口径的多条文档同时命中时，取**最高分**而非叠加（“宁吃仙桃一个，不吃烂桃一筐”）。
* **RRF 融合公式**：$\text{score} = \frac{1}{k + \text{rank}}$，源码取论文经验值 `_RRF_K = 60`，避免单一检索通道的绝对分值量纲（BM25 无上限 vs Cosine 在 `[-1, 1]`）主导最终排序。
* **批量写入优化**：`bulk(operations=..., refresh=False)` 分批写，全部写完后统一 `refresh` 一次，显著提升写入吞吐。

### 4. 老师留下的“5 个为什么”（面试必背）

| 核心追问 | 标准回答要点 |
| :--- | :--- |
| **1. 为什么只存列、口径、值 3 份索引，没有单独的“表索引”？** | 用户提问最终落到字段与指标上；列文档的 `payload` 和 `resource_key` 已自带表名，在线召回命中列后，直接从内存目录 `SemanticCatalog` 反查整表描述与主外键补全即可。 |
| **2. 为什么列和口径要按名称/别名/描述拆成多条文档，而值不拆？** | 拆行后每条文本语义纯粹，可独立生成精准向量，并按 `text_type` 给名称/别名/描述设不同 `boost` 权重；而枚举值本身就是单个词（如“娃哈哈”），无需拆分。 |
| **3. 为什么列和口径配“全文+向量”，而值不需要向量检索？** | 列名和口径存在大量同义表达（如“GMV”≈“销售总额”），需要向量语义召回；而 `WHERE` 条件枚举值是专有名词/编码，用向量容易召回语义相近但业务错误的竞品（如搜“华为”招出“小米”），用 BM25 字面/模糊匹配更稳。 |
| **4. 为什么文档 `_id` 不用 ES 随机 ID，而用 `UUID5`？** | `UUID5` 是基于命名空间 + 业务坐标（如 `["value", 表, 列, 值]`）的确定性哈希；相同数据重复全量/增量写入时，`_id` 一致会自动 **upsert 覆盖**，实现幂等更新不产生重复脏数据。 |
| **5. 三类数据的检索流程有什么区别？** | **列 & 口径**：BM25 关键词 + KNN 向量双路召回（每路按 `limit * 3` 扩召留足去重损耗）→ RRF 倒数排名融合 → Top K。<br>**值**：BM25 关键词单路召回 → Top K。 |

---

## 三、Elasticsearch 实战语法速查（7.1 ~ 7.7）

### 1. 概念类比
| 关系型数据库 (MySQL/PG) | Elasticsearch | 说明 |
| :--- | :--- | :--- |
| Database / Table | `index` | 索引（逻辑数据集合，`type` 在 ES 8 已彻底废弃） |
| Row | `document` | 一条 JSON 文档 |
| Column | `field` | 文档字段 |
| Schema / DDL | `mapping` | 字段类型与分词器约束（**已建字段类型不可修改，需删索引重建**） |
| B+ 树索引 | 倒排索引 / HNSW | 词项 → 文档 ID 列表（全文）/ 图索引（向量） |

### 2. 中文分词器对比
* `ik_max_word`：最细粒度穷尽切分（如“中国人” → `中国人`、`中国`、`国人`），**召回率最高**，本项目写入与查询均使用它。
* `ik_smart`：最粗粒度合理切分（如“中国人” → `中国人`），更精准但召回略低。
* `standard`：默认英文分词器，中文会按单个汉字切碎，中文场景严禁直接使用。

### 3. 常用 DSL 区分（`match` vs `term` vs `terms`）
* **`match` / `multi_match`（用于 `text` 字段）**：先对查询词分词，再走 BM25 算分，适合模糊全文检索。
* **`term`（用于 `keyword` 字段，如 `text.raw`）**：不分词精确匹配，可配 `case_insensitive: true` 和 `boost: 8` 提权。
* **`terms`（用于 `keyword` 字段）**：等价于 SQL 的 `IN (...)`，本项目用来传 PG 目录白名单过滤脏索引。
* **`_bulk` 批量写入**：严格遵循“一行指令 JSON + 一行数据 JSON”交替格式，末尾需换行。

---

## 四、自检题（巩固 Day 06）

### 问题 1（融合算法题）
为什么混合检索（BM25 关键词 + Cosine 向量）不能直接把两个分数相加排序，而要引入 RRF（$\frac{1}{60 + \text{rank}}$）？

<details>
<summary>点击查看参考思路</summary>

* **量纲完全不同**：BM25 分数无固定上限（可能是 5、18、42），而余弦相似度（Cosine）被压缩在 `[-1, 1]`（ES 映射为 `[0, 2]`）之间。直接相加会被 BM25 的大数值彻底淹没向量分。
* **RRF 只看排名不看绝对分**：把各通道的绝对分转为排名倒数，天然屏蔽量纲差异；常数 `60` 起平滑作用，防止单一通道的第 1 名垄断总榜，让“两路都排前列”的候选脱颖而出。
</details>

### 问题 2（ES 建模题）
如果把 `data-agent-column` 里的 `payload` 字段不设 `"enabled": False`，或者不关 `"dynamic": False`，会带来什么隐患？

<details>
<summary>点击查看参考思路</summary>

* `payload` 存放的是完整的列元数据 JSON（含样例值列表、各种嵌套属性），如果开启索引，ES 会为里面每个子字段建倒排索引，导致索引体积暴涨、写入变慢，甚至因为样例值类型不固定触发 Mapping 类型冲突报错。
* 不关 `dynamic: False` 时，一旦误写入未定义的额外字段，ES 会自动修改 Mapping 新增字段，长期运行容易触发 ES 单索引字段数上限（默认 1000）引发写入失败。
</details>

### 问题 3（工程落地题）
在 `app/metadata/services/search.py` 中，为什么每个检索词、每个通道向 ES 请求条数是 `limit_per_type * 3`（宽进窄出），而不是直接要 `limit_per_type` 条？

<details>
<summary>点击查看参考思路</summary>

* **拆行去重损耗**：同一个字段被拆成了 `name` / `alias` / `description` 多条 ES 文档，ES 返回的前 5 条里可能有 3 条都属于同一个字段，去重后就不够 5 个了。
* **多路融合与过滤损耗**：RRF 融合需要各通道提供足够多的候选集做交集打分，同时还要给白名单/目录过滤留出损耗空间，因此入口必须扩召（`× 3`），融合去重后出口再截断为 `limit_per_type`。
</details>
