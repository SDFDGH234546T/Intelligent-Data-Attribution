# Phase 1 Holdout 评测集自检记录

- 评测集路径：`evals/datasets/phase1_holdout.jsonl`
- 题目数量：10 题（`hold_001` ~ `hold_010`）
- 类别分布：`zip_join` 2 题、`multi_join` 2 题、`ratio_metric` 2 题、`top_n` 1 题、`distinct_count` 1 题、`relative_time` 1 题、`cte_or_window` 1 题
- 难度分布：`easy` 4 题、`medium` 4 题、`hard` 2 题
- 校验结果：`evals.validate_dataset --dataset evals/datasets/phase1_holdout.jsonl` 元数据引用 0 errors，10 条金标 SQL 在 Doris 全部执行通过且非空；10 条第二版独立 SQL 与金标结果完全一致。

---

## hold_001

- **id / category / 难度**：`hold_001` / `zip_join` / `easy`
- **题面**：查询2026年4月各仓库名称的正向包裹数
- **金标 SQL**：
  ```sql
  SELECT w.warehouse_name, COUNT(d.delivery_id) AS forward_package_cnt
  FROM dwd_trade_delivery_di d
  JOIN dim_warehouse_info_zip w
    ON d.warehouse_sk = w.warehouse_sk
   AND w.is_current = 1
   AND w.is_deleted = 0
  WHERE d.biz_date >= '2026-04-01'
    AND d.biz_date <= '2026-04-30'
    AND d.delivery_direction = '正向'
  GROUP BY w.warehouse_name
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **11**
  | warehouse_name | forward_package_cnt |
  |---|---:|
  | 东北沈阳仓 | 335 |
  | 西北西安仓 | 365 |
  | 浙闽杭州仓 | 112 |
  | 华南广州仓 | 108 |
  | 苏皖南京仓 | 458 |
- **涉及的表和关键字段**：
  - `dwd_trade_delivery_di`：`delivery_id`、`delivery_direction`、`warehouse_sk`、`biz_date`
  - `dim_warehouse_info_zip`：`warehouse_sk`、`warehouse_name`、`is_current`、`is_deleted`
- **歧义检查**：
  1. 输出仓库 ID 还是仓库名称？题面明确写“仓库名称”，唯一对应 `warehouse_name`。
  2. 是否包含逆向退货包裹？题面明确使用指标“正向包裹数”（元数据定义为 `delivery_direction = '正向'`），已排除逆向包裹。
  3. 按代理键 `warehouse_sk` 还是业务键 `warehouse_id` 关联？已核查 `dim_warehouse_info_zip` 当前共 13 行且 `total_rows = cur_valid = distinct_warehouse_id = distinct_warehouse_sk = 13`，两种关联结果完全一致；且 2026 年 4 月正向包裹中无 `warehouse_id = 0`（未知仓库）记录。
  4. `COUNT(delivery_id)` 与 `COUNT(DISTINCT delivery_id)` 是否存在差异？已核查 2026 年 4 月 `delivery_id` 重复数为 0。
- **维度对应检查**：
  - `dwd_trade_delivery_di.delivery_direction` 与 `delivery_type` 严格 1:1 对应：`正向` <-> `普通快递`（27,771 行），`逆向` <-> `退货快递`（1,192 行）。
  - `dim_warehouse_info_zip` 含 12 个实体仓（4 个中心仓 + 8 个区域仓）和 1 条 `warehouse_id=0`（未知仓库），4 月事实数据仅命中 11 个实体仓，无空值或未知项。
- **第二版 SQL 是否一致**：一致（改用 CTE 过滤 `dim_warehouse_info_zip` 并按 `warehouse_id` 关联、`COUNT(DISTINCT delivery_id)` + `BETWEEN`，结果 11 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有题仅 `smoke_004` 涉及库存快照表的 `warehouse_id` 可用库存，未涉及履约域 `dwd_trade_delivery_di` 与 `dim_warehouse_info_zip`。

---

## hold_002

- **id / category / 难度**：`hold_002` / `zip_join` / `medium`
- **题面**：统计2026年3月各行业类型店铺的评价数和平均评分
- **金标 SQL**：
  ```sql
  SELECT s.industry_type,
         COUNT(c.comment_detail_id) AS comment_cnt,
         AVG(c.comment_level) AS avg_score
  FROM dwd_service_comment_detail_di c
  JOIN dim_shop_info_zip s
    ON c.shop_sk = s.shop_sk
   AND s.is_current = 1
   AND s.is_deleted = 0
  WHERE c.biz_date >= '2026-03-01'
    AND c.biz_date <= '2026-03-31'
    AND c.comment_type = '初评'
  GROUP BY s.industry_type
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **9**
  | industry_type | comment_cnt | avg_score |
  |---|---:|---:|
  | 服饰鞋包 | 128 | 4.0546875 |
  | 手机数码 | 301 | 4.166112956810632 |
  | 母婴玩具 | 7 | 4.0 |
  | 电脑办公 | 13 | 4.384615384615385 |
  | 宠物生活 | 85 | 4.117647058823529 |
- **涉及的表和关键字段**：
  - `dwd_service_comment_detail_di`：`comment_detail_id`、`comment_type`、`comment_level`、`shop_sk`、`biz_date`
  - `dim_shop_info_zip`：`shop_sk`、`industry_type`、`is_current`、`is_deleted`
- **歧义检查**：
  1. “评价数”是否包含追评？元数据明确定义 `评价数` 为“初评内容数量，排除追评避免重复计算评价主题”，`平均评分` 为“有评分初评的综合评分平均值”。已核查 2026 年 3 月 `comment_type = '初评'` 时 `comment_id` 唯一（重复数 0）且 `comment_level` 无 NULL。
  2. “行业类型”取店铺还是商家？题面明确限定“各行业类型店铺”，且 `dwd_service_comment_detail_di` 仅含 `shop_sk`/`shop_id`、不含 `seller_sk`，唯一指向 `dim_shop_info_zip.industry_type`。
  3. “平均评分”是否会与 `service_score`/`logistics_score` 混淆？元数据中 `平均评分`、`平均服务评分`、`平均物流评分` 是三个独立指标，题面使用标准指标名“平均评分”，唯一对应 `comment_level`。
- **维度对应检查**：
  - `dim_shop_info_zip` 共 392 行，`total_rows = cur_valid = distinct_shop_id = distinct_shop_sk = 392`，共 12 个行业类型 + 1 条 `industry_type IS NULL` 的未知店铺；2026 年 3 月评价仅命中 9 个有效行业类型，无 NULL。
  - `dwd_service_comment_detail_di.comment_type` 取值为 `初评`（7,399 行，0 NULL 评分）和 `追评`（788 行，全部 NULL 评分）。
- **第二版 SQL 是否一致**：一致（改用双 CTE 分别过滤 `dim_shop_info_zip` 与初评记录并按 `shop_id` 关联、`COUNT(comment_id)`，结果 9 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题完全未涉及服务评价域 `dwd_service_comment_detail_di` 与店铺拉链表 `dim_shop_info_zip`。

---

## hold_003

- **id / category / 难度**：`hold_003` / `distinct_count` / `easy`
- **题面**：查询2026年4月各优惠券类型的优惠券领取用户数
- **金标 SQL**：
  ```sql
  SELECT t.coupon_type, COUNT(DISTINCT e.user_id) AS receive_user_cnt
  FROM dwd_marketing_user_coupon_event_di e
  JOIN dim_coupon_template_version t
    ON e.coupon_template_version_sk = t.coupon_template_version_sk
  WHERE e.biz_date >= '2026-04-01'
    AND e.biz_date <= '2026-04-30'
    AND e.coupon_event_type = '领取'
  GROUP BY t.coupon_type
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **2**
  | coupon_type | receive_user_cnt |
  |---|---:|
  | 满减券 | 292 |
  | 折扣券 | 437 |
- **涉及的表和关键字段**：
  - `dwd_marketing_user_coupon_event_di`：`user_id`、`coupon_event_type`、`coupon_template_version_sk`、`biz_date`
  - `dim_coupon_template_version`：`coupon_template_version_sk`、`coupon_type`
- **歧义检查**：
  1. 统计领券次数还是去重用户数？题面使用元数据标准指标“优惠券领取用户数”（定义为“领取优惠券的去重用户数”），且 2026 年 4 月去重前后存在差异（折扣券 437 vs 459 次，满减券 292 vs 295 次），必须正确 `COUNT(DISTINCT user_id)`。
  2. 是否会误包含锁定/使用/释放事件？题面明确“领取用户数”，过滤 `coupon_event_type = '领取'`。
  3. 按 `coupon_template_version_sk` 还是 `coupon_template_id` 关联？已核查 `dim_coupon_template_version` 中每个 `coupon_template_id` 仅 1 个版本（满减券 27、折扣券 7、未知 1），两种关联结果一致。
- **维度对应检查**：
  - `dim_coupon_template_version.coupon_type` 取值为 `满减券`（27）、`折扣券`（7）、`未知`（1），2026 年 4 月领券事件仅命中 `满减券` 和 `折扣券`。
  - `dwd_marketing_user_coupon_event_di.coupon_event_type` 取值为 `领取`（6,021）、`锁定`（6,021）、`使用`（5,732）、`释放`（289）。
- **第二版 SQL 是否一致**：一致（改用 CTE 先对 `(coupon_type, user_id)` 去重再 `COUNT(*)` 并通过 `coupon_template_id` 关联，结果 2 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题未涉及营销优惠券域 `dwd_marketing_user_coupon_event_di` 与 `dim_coupon_template_version`。

---

## hold_004

- **id / category / 难度**：`hold_004` / `top_n` / `easy`
- **题面**：查询2026年3月页面浏览量最高的前5个页面名称及其页面浏览量，按页面浏览量降序排列
- **金标 SQL**：
  ```sql
  SELECT p.page_name, COUNT(v.page_view_id) AS pv
  FROM dwd_traffic_page_view_di v
  JOIN dim_page_info p
    ON v.page_sk = p.page_sk
  WHERE v.biz_date >= '2026-03-01'
    AND v.biz_date <= '2026-03-31'
  GROUP BY p.page_name
  ORDER BY pv DESC
  LIMIT 5
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **5**
  | page_name | pv |
  |---|---:|
  | 商品详情页 | 86305 |
  | 搜索结果页 | 35913 |
  | 类目列表页 | 29285 |
  | 首页 | 28467 |
  | 店铺首页 | 14214 |
- **涉及的表和关键字段**：
  - `dwd_traffic_page_view_di`：`page_view_id`、`page_sk`、`biz_date`
  - `dim_page_info`：`page_sk`、`page_name`
- **歧义检查**：
  1. 输出页面类型还是页面名称？题面明确写“页面名称及其页面浏览量”，唯一对应 `dim_page_info.page_name`。
  2. Top 5 是否存在并列？已核查 2026 年 3 月全部 8 个页面的 PV 依次为 `86305, 35913, 29285, 28467, 14214, 7450, 3170, 3170`，前 5 名之间以及第 5 名与第 6 名之间均严格无并列。
  3. 排序方向与数量是否明确？题面显式给出“前5个”与“按页面浏览量降序排列”。
  4. `COUNT(page_view_id)` 与 `COUNT(*)` 是否一致？已核查 2026 年 3 月 `page_view_id` 无重复无空值。
- **维度对应检查**：
  - `dim_page_info` 共 10 条记录（SCD1），每个 `page_sk` / `page_id` 唯一对应一个 `page_name`。
- **第二版 SQL 是否一致**：一致（改用 CTE 先按 `page_id` 聚合 `COUNT(*)` 再关联 `dim_page_info`，结果 5 行及顺序完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题的 Top-N 均为交易域（品牌订单数、类目 GMV、省份 GMV），未涉及页面浏览表 `dwd_traffic_page_view_di` 与 `dim_page_info`。

---

## hold_005

- **id / category / 难度**：`hold_005` / `ratio_metric` / `easy`
- **题面**：计算2026年2月的好评率和差评率
- **金标 SQL**：
  ```sql
  SELECT SUM(CASE WHEN comment_level IN (4, 5) THEN 1 ELSE 0 END) * 1.0 / COUNT(comment_detail_id) AS good_comment_rate,
         SUM(CASE WHEN comment_level IN (1, 2) THEN 1 ELSE 0 END) * 1.0 / COUNT(comment_detail_id) AS bad_comment_rate
  FROM dwd_service_comment_detail_di
  WHERE biz_date >= '2026-02-01'
    AND biz_date <= '2026-02-28'
    AND comment_type = '初评'
    AND comment_level IS NOT NULL
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **1**
  | good_comment_rate | bad_comment_rate |
  |---:|---:|
  | 0.77125 | 0.09221 |
- **涉及的表和关键字段**：
  - `dwd_service_comment_detail_di`：`comment_detail_id`、`comment_type`、`comment_level`、`biz_date`
- **歧义检查**：
  1. 好评与差评的评分阈值是否有歧义？元数据明确定义：`好评率` 为“初评中综合评分为4或5的评价数除以有评分初评数”，`差评率` 为“初评中综合评分为1或2的评价数除以有评分初评数”。
  2. 分母是否包含追评？元数据明确限定分母为“有评分初评数”，且已核查库中所有追评 `comment_level` 均为 NULL、所有初评 `comment_level` 均非空。
  3. 输出小数还是百分数？题面不含“百分比/百分数”字样，按约定输出小数比值。
- **维度对应检查**：
  - `dwd_service_comment_detail_di.comment_type` 仅含 `初评`（评分 1~5，无 NULL）和 `追评`（评分全 NULL）。
- **第二版 SQL 是否一致**：一致（改用 CTE 过滤初评记录后用 `comment_level >= 4` / `<= 2` 计算比值，结果完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题未涉及评价域；与 `hold_002`（2026 年 3 月按店铺行业类型统计评价数和平均评分）在指标、维度、时间窗口上均完全不同。

---

## hold_006

- **id / category / 难度**：`hold_006` / `ratio_metric` / `medium`
- **题面**：统计2026年1月1日至2026年3月31日各渠道分组的首购订单占比
- **金标 SQL**：
  ```sql
  SELECT c.channel_group,
         COUNT(DISTINCT CASE WHEN o.is_first_order = 1 THEN o.order_id END) * 1.0 / COUNT(DISTINCT o.order_id) AS first_order_ratio
  FROM dwd_trade_order_detail_di o
  JOIN dim_channel_info c
    ON o.channel_sk = c.channel_sk
  WHERE o.biz_date >= '2026-01-01'
    AND o.biz_date <= '2026-03-31'
  GROUP BY c.channel_group
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **3**
  | channel_group | first_order_ratio |
  |---|---:|
  | 自有 | 0.53358 |
  | 小程序 | 0.54344 |
  | 付费 | 0.50691 |
- **涉及的表和关键字段**：
  - `dwd_trade_order_detail_di`：`order_id`、`is_first_order`、`channel_sk`、`biz_date`
  - `dim_channel_info`：`channel_sk`、`channel_group`
- **歧义检查**：
  1. 分子分母按订单明细行还是按去重订单数？元数据明确定义 `首购订单占比` = `首购订单数 / 下单订单数`，其中 `首购订单数` 为 `is_first_order=1` 的去重订单数，`下单订单数` 为 `COUNT(DISTINCT order_id)`。已核查按明细行计数会得到不同结果（如自有 0.52723 vs 0.53358），因此必须按 `order_id` 去重。
  2. 同一 `order_id` 下 `is_first_order` 是否可能不一致？已全表核查 `inconsistent_orders = 0`，完全一致。
  3. 输出渠道名称还是渠道分组？题面明确写“各渠道分组”，唯一对应 `dim_channel_info.channel_group`。
- **维度对应检查**：
  - `dim_channel_info.channel_group` 共 3 个业务分组：`自有`、`小程序`、`付费`，与订单事实表关联后 3 组均有充足样本且无 NULL。
- **第二版 SQL 是否一致**：一致（改用 CTE 先去重至订单粒度 `(order_id, is_first_order, channel_group)` 再求比例，结果 3 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。`smoke_005` 为 2026 上半年按渠道名称统计下单 GMV，`smoke_008` 为 2026 年 7 月按渠道分组统计会话数和跳出率；本题指标（首购订单占比）与时间窗口（2026 Q1）均不同。

---

## hold_007

- **id / category / 难度**：`hold_007` / `relative_time` / `medium`
- **题面**：统计上个季度各退款类型的退款申请数和退款申请金额
- **金标 SQL**：
  ```sql
  SELECT refund_type,
         COUNT(refund_detail_id) AS refund_apply_cnt,
         SUM(refund_apply_amount) AS refund_apply_amount
  FROM dwd_trade_refund_detail_di
  WHERE biz_date >= '2026-04-01'
    AND biz_date <= '2026-06-30'
  GROUP BY refund_type
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **2**
  | refund_type | refund_apply_cnt | refund_apply_amount |
  |---|---:|---:|
  | 仅退款 | 318 | 647158.68 |
  | 退货退款 | 496 | 1344678.44 |
- **涉及的表和关键字段**：
  - `dwd_trade_refund_detail_di`：`refund_type`、`refund_detail_id`、`refund_apply_amount`、`biz_date`
- **歧义检查**：
  1. “上个季度”对应的绝对区间是否唯一？锚点日期固定为 `2026-07-08`（2026 年第三季度），上个自然季度唯一对应 `2026-04-01` 至 `2026-06-30`（2026 年第二季度）。
  2. “退款申请金额”是 `apply_goods_amount` 还是 `refund_apply_amount`？元数据明确定义 `退款申请金额` 为“申请退款总金额之和”，且列注释中 `refund_apply_amount` 为“申请退款总金额”。
  3. “退款申请数”是否按 `refund_detail_id` 计数？元数据明确定义 `退款申请数` 公式为 `COUNT(refund_detail_id)`，且已核查 2026 Q2 `refund_detail_id` 重复数为 0、`refund_apply_amount` 空值数为 0。
- **维度对应检查**：
  - `dwd_trade_refund_detail_di.refund_type` 取值仅 `退货退款`（与 `need_return_goods = 1` 严格 1:1 对应）和 `仅退款`（与 `need_return_goods = 0` 严格 1:1 对应），无未知/NULL。
- **第二版 SQL 是否一致**：一致（改用 CTE 过滤 `BETWEEN '2026-04-01' AND '2026-06-30'` 后 `COUNT(*)` 聚合，结果 2 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有相对时间题 `smoke_017`（上个月渠道会话数）与 `smoke_018`（近 7 天每日下单）均不涉及退款域与季度窗口；`smoke_014` 为 2026 年 7 月质量问题退款率，指标、维度、时间窗口均不同。

---

## hold_008

- **id / category / 难度**：`hold_008` / `multi_join` / `medium`
- **题面**：查询2026年4月由中心仓发出的正向包裹中，各物流公司名称对应的正向包裹数和平均包裹重量
- **金标 SQL**：
  ```sql
  SELECT l.logistics_company_name,
         COUNT(d.delivery_id) AS forward_package_cnt,
         AVG(d.package_weight_kg) AS avg_package_weight
  FROM dwd_trade_delivery_di d
  JOIN dim_warehouse_info_zip w
    ON d.warehouse_sk = w.warehouse_sk
   AND w.is_current = 1
   AND w.is_deleted = 0
  JOIN dim_logistics_company l
    ON d.logistics_company_sk = l.logistics_company_sk
  WHERE d.biz_date >= '2026-04-01'
    AND d.biz_date <= '2026-04-30'
    AND d.delivery_direction = '正向'
    AND w.warehouse_type = '中心仓'
  GROUP BY l.logistics_company_name
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **8**
  | logistics_company_name | forward_package_cnt | avg_package_weight |
  |---|---:|---:|
  | 京东物流 | 129 | 4.8258 |
  | 申通快递 | 117 | 7.1957 |
  | 圆通速递 | 128 | 5.2594 |
  | 中通快递 | 148 | 8.1762 |
  | 韵达速递 | 153 | 3.9841 |
- **涉及的表和关键字段**：
  - `dwd_trade_delivery_di`：`delivery_id`、`delivery_direction`、`package_weight_kg`、`warehouse_sk`、`logistics_company_sk`、`biz_date`
  - `dim_warehouse_info_zip`：`warehouse_sk`、`warehouse_type`、`is_current`、`is_deleted`
  - `dim_logistics_company`：`logistics_company_sk`、`logistics_company_name`
- **歧义检查**：
  1. “中心仓”对应的字段是否唯一？`dim_warehouse_info_zip.warehouse_type` 仅含 `中心仓`、`区域仓`、`未知`，唯一对应 `warehouse_type = '中心仓'`。
  2. 是否存在 JOIN 扇出？`dwd_trade_delivery_di` 为每包裹一行，`dim_warehouse_info_zip`（过滤有效版本后）与 `dim_logistics_company` 均为维度主键唯一，三表关联为严格 N:1:1，无扇出。
  3. `package_weight_kg` 是否存在空值？已核查 2026 年 4 月正向包裹重量空值数为 0。
- **维度对应检查**：
  - `dim_logistics_company` 含 8 家有效快递公司（`logistics_company_id` 1~8）及 1 条未知记录（`id=0`），2026 年 4 月中心仓正向包裹命中全部 8 家有效物流公司，无未知记录。
  - `dim_warehouse_info_zip.warehouse_type`：`中心仓`（4 个）、`区域仓`（8 个）、`未知`（1 个）。
- **第二版 SQL 是否一致**：一致（改用 CTE 筛选中心仓 `warehouse_id` 并以业务键 `warehouse_id`、`logistics_company_id` 关联，结果 8 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题未涉及 `dwd_trade_delivery_di` 与 `dim_logistics_company`；与 `hold_001`（按仓库名称统计全部仓库正向包裹数）在维度（物流公司）、过滤条件（中心仓）、新增指标（平均包裹重量）及三表关联结构上均明显区分。

---

## hold_009

- **id / category / 难度**：`hold_009` / `multi_join` / `hard`
- **题面**：统计2026年4月各渠道名称的搜索点击率
- **金标 SQL**：
  ```sql
  WITH clicked_search AS (
    SELECT DISTINCT search_detail_id
    FROM dwd_traffic_search_click_di
    WHERE biz_date >= '2026-04-01'
      AND biz_date <= '2026-04-30'
  )
  SELECT c.channel_name,
         COUNT(DISTINCT cs.search_detail_id) * 1.0 / COUNT(DISTINCT s.search_detail_id) AS search_ctr
  FROM dwd_traffic_search_di s
  JOIN dim_channel_info c
    ON s.channel_sk = c.channel_sk
  LEFT JOIN clicked_search cs
    ON s.search_detail_id = cs.search_detail_id
  WHERE s.biz_date >= '2026-04-01'
    AND s.biz_date <= '2026-04-30'
    AND s.is_search_success = 1
  GROUP BY c.channel_name
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **5**
  | channel_name | search_ctr |
  |---|---:|
  | 移动网页 | 0.66002 |
  | 桌面网站 | 0.67276 |
  | 移动应用 | 0.69512 |
  | 微信小程序 | 0.69249 |
  | 搜索广告 | 0.66113 |
- **涉及的表和关键字段**：
  - `dwd_traffic_search_di`：`search_detail_id`、`is_search_success`、`channel_sk`、`biz_date`
  - `dwd_traffic_search_click_di`：`search_detail_id`、`biz_date`
  - `dim_channel_info`：`channel_sk`、`channel_name`
- **歧义检查**：
  1. “搜索点击率”口径是“点击次数/搜索次数”还是“有点击的搜索请求数/成功搜索请求数”？元数据明确定义 `搜索点击率` 为“产生至少一次点击的搜索请求数除以成功搜索请求数”，且 `dwd_traffic_search_di` 中存在 `is_search_success = 1` 标识；已核查 `is_search_success = 0` 的搜索请求点击数为 0。
  2. 直接关联 `dwd_traffic_search_click_di` 是否会扇出？一次搜索可能对应多次点击（1:N），必须先按 `search_detail_id` 去重或使用 `COUNT(DISTINCT ...)`，避免分母重复计数。
  3. 是否存在跨月点击（4 月搜索在 5 月点击）导致日期过滤位置产生歧义？已实测 `clicked_in_month` 与 `clicked_all_time` 在全部 5 个渠道上完全相等（0 跨月差异），因此无论点击表是否带 4 月日期过滤结果均完全一致。
- **维度对应检查**：
  - `dim_channel_info.channel_name` 命中 5 个渠道：`移动应用`、`移动网页`、`微信小程序`、`桌面网站`、`搜索广告`，无空值或未知项。
  - `dwd_traffic_search_di` 中 `is_search_success` 与 `is_no_result` 严格互补（4 月数据：`is_search_success=1, is_no_result=0` 共 18,471 行；`is_search_success=0, is_no_result=1` 共 1,475 行）。
- **第二版 SQL 是否一致**：一致（改用 `EXISTS` 子查询不带点击表日期过滤写法，结果 5 行完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。已有 17 题完全未涉及搜索域 `dwd_traffic_search_di` 与 `dwd_traffic_search_click_di`。

---

## hold_010

- **id / category / 难度**：`hold_010` / `cte_or_window` / `hard`
- **题面**：查询2026年4月30日各仓库类型中期末可用库存排名前2的仓库，返回仓库类型、仓库名称和期末可用库存，按仓库类型升序、期末可用库存降序排列
- **金标 SQL**：
  ```sql
  WITH wh_inv AS (
    SELECT w.warehouse_type,
           w.warehouse_name,
           SUM(s.available_qty) AS total_available_qty
    FROM dwd_inventory_daily_snapshot_df s
    JOIN dim_warehouse_info_zip w
      ON s.warehouse_sk = w.warehouse_sk
     AND w.is_current = 1
     AND w.is_deleted = 0
    WHERE s.biz_date = '2026-04-30'
    GROUP BY w.warehouse_type, w.warehouse_name
  ),
  ranked AS (
    SELECT warehouse_type,
           warehouse_name,
           total_available_qty,
           ROW_NUMBER() OVER (PARTITION BY warehouse_type ORDER BY total_available_qty DESC, warehouse_name ASC) AS rn
    FROM wh_inv
  )
  SELECT warehouse_type, warehouse_name, total_available_qty
  FROM ranked
  WHERE rn <= 2
  ORDER BY warehouse_type ASC, total_available_qty DESC
  ```
- **金标结果（前 5 行 + 总行数）**：总行数 **4**
  | warehouse_type | warehouse_name | total_available_qty |
  |---|---|---:|
  | 中心仓 | 华北北京仓 | 7295 |
  | 中心仓 | 西南成都仓 | 7132 |
  | 区域仓 | 西北西安仓 | 7883 |
  | 区域仓 | 东北沈阳仓 | 7497 |
- **涉及的表和关键字段**：
  - `dwd_inventory_daily_snapshot_df`：`available_qty`、`warehouse_sk`、`biz_date`
  - `dim_warehouse_info_zip`：`warehouse_sk`、`warehouse_type`、`warehouse_name`、`is_current`、`is_deleted`
- **歧义检查**：
  1. 输出列是否唯一？题面显式写出“返回仓库类型、仓库名称和期末可用库存”，不含排名辅助列，消除列数与列含义歧义。
  2. `ROW_NUMBER()`、`RANK()`、`DENSE_RANK()` 是否会产生差异？已核查 2026-04-30 各仓库类型内所有仓库的可用库存均互不相等（中心仓前 3 名 `7295 > 7132 > 6332`，区域仓前 3 名 `7883 > 7497 > 7474`），三种窗口函数结果完全一致。
  3. 排序规则是否确定？题面显式规定“按仓库类型升序、期末可用库存降序排列”，结果顺序完全确定。
  4. 是否存在“未知”仓库类型？已核查 2026-04-30 库存快照仅含 12 个实体仓（4 个中心仓 + 8 个区域仓），无未知仓库。
- **维度对应检查**：
  - `dim_warehouse_info_zip.warehouse_type` 在库存快照中仅出现 `中心仓`（4 仓）与 `区域仓`（8 仓），每组取前 2 共 4 行。
- **第二版 SQL 是否一致**：一致（改用内联子查询 + `RANK()` 窗口函数 + `warehouse_id` 关联，结果 4 行及顺序完全一致）。
- **与已有 17 题的重复性检查结论**：无重复。`smoke_004` 为 2026-08-01 单表按 `warehouse_id` 查可用库存；本题时间（2026-04-30）、拉链表关联（`warehouse_type` + `warehouse_name`）及分组内 Top-2 窗口函数均与已有题完全不同。
