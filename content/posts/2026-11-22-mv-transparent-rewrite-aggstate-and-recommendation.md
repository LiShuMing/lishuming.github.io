---
title: "物化视图深水区：SPJG 透明改写、AggState 组合代数、湖仓分区治理与自动推荐闭环"
date: 2026-11-22T18:45:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "mv-transparent-rewrite-aggstate-and-recommendation"
categories:
  - 数据库
tags:
  - 物化视图
  - 查询优化器
  - AggState
  - StarRocks
  - Apache Calcite
  - ClickHouse
  - Snowflake
  - Databricks
description: "围绕宽表加速与 Cube 替换的真实工程张力，结合 StarRocks、Apache Calcite、Apache Doris、ClickHouse 源码及 BigQuery、Redshift、Snowflake、Databricks、MaxCompute 的云数仓实践，系统拆解 SPJG 透明改写与四类补偿机制、AggState 聚合状态组合代数、多列分区/Iceberg 变换与表达式 TTL 治理，以及基于 What-If 核验与云成本 ROI 模型的物化视图自动推荐闭环。"
draft: false
toc: true
math: true
---

设想一家电商或广告分析平台。底层湖仓（Iceberg 加 OLAP 内表）里躺着一张按 `(event_date, region)` 双列分区的百亿行订单事实表 `orders`，旁边挂着客户维表 `customers` 和商品维表 `products`。每天有上千张 BI 看板和两万条定时报表 SQL 反复扫这几张表。有的按 `region` 算近 90 天的 `AVG(amount)` 和 `PERCENTILE_APPROX(latency, 0.99)`，有的只关联 `orders` 和 `customers` 而不碰商品表。还有的要盯截至“今天这一分钟”的实时大盘，偏偏今天这个分区每秒都在进新数据。

碰上这种负载，沿用早期数仓或 Apache Kylin、Druid Cube 的老办法很快会处处受制。先建几张汇总宽表听起来省事，可每加一张新表就得催业务方去改几百个看板里的 SQL；汇总粒度稍微调一下，全线看板又得跟着返工。为了不改业务 SQL，引擎必须支持透明改写（Transparent Rewrite）：用户照旧查原始基表，优化器暗中把查询切到合适的物化视图上，遇到今天还没刷完的分区还得自动把基表最新数据拼回来。

麻烦还不止这一层。就算透明改写跑通了，只要物化视图里直接存了 `AVG(amount)` 或 `PERCENTILE_APPROX(latency, 0.99)` 算出来的最终数值，按天建好的视图就既没法二次上卷（Roll-up）成月报，也没法和今天刚扫出的基表增量拼在一起。再往下看物理存储，现实里的表很少只按单个 `dt` 列分区，更多是 `(dt, region)` 多列分区，或者 Iceberg 的 `day(ts)`、`bucket(user_id, 16)` 这类隐藏变换。老配置里“保留最近 30 个分区（`partition_ttl_number = 30`）”的做法，遇到每天 50 个 region 的表连一天数据都留不住。而在 `MV1 → MV2` 这种嵌套物化视图里，上游清理过期分区稍有闪失，就会把下游攒了一年的历史年报连片删空。等到集群扩到上万张表、每天跑几十万条 SQL，靠 DBA 肉眼挑视图也早就跟不上了。推荐逻辑如果只盯查询扫描量而不算基表写入频次，或者离线推出来的视图上线后优化器压根改写不中，最后只会攒出一堆每天白烧算力的“僵尸视图”。

这四个麻烦首尾相连，刚好拼出云数仓与 Lakehouse 物化视图子系统的四块深水区：SPJG 透明改写、`AggState` 聚合状态组合、湖仓多列分区与表达式 TTL 治理，以及按云成本算账的自动推荐闭环。前阵子我顺着 StarRocks、Apache Calcite、Apache Doris 和 ClickHouse 的源码把这条链路完整过了一遍。顺带也横向对照了 BigQuery、Amazon Redshift、Snowflake、Databricks 和 MaxCompute 的架构取舍。下面按问题在实际落地里露头的顺序，把这四块逐个拆开聊聊。

---

## 一、SPJG 透明改写内核：从结构匹配到四类补偿武器

说起透明改写，很多人第一反应是“把 SQL 里的基表名替换成视图名”。可一旦落到优化器里，它其实是一道严格的关系代数等价性证明题。给定用户的查询树 \(Q\) 和物化视图定义树 \(V\)，优化器必须构造出一棵读取物理表 \(V_{\text{scan}}\) 的新查询树 \(Q'\)，既要保证在当前数据快照下 \(Q' \equiv Q\) 恒成立，又要确认 \(Q'\) 跑起来真的比 \(Q\) 更便宜。

这套思路的工业界基石，是 Jonathan Goldstein 与 Per-Åke Larson 在 2001 年 SIGMOD 论文里提出的 SPJG（Select–Project–Join–GroupBy）改写框架。后来 Apache Calcite 把它工程化成了 `MaterializedViewRule`。StarRocks 的 `MaterializedViewRewriter` 与 Apache Doris Nereids 的 MTMV 改写器，又在这套框架上补齐了多表宽表、湖仓分区补偿和高并发 CBO 剪枝等实战能力。

![SPJG 物化视图透明改写全链路：结构匹配、三类补偿机制与 Union 分区新鲜度兜底](/images/diagrams/mv-spjg-rewrite-and-compensation.svg)

### 1.1 六步改写流水线：为什么必须放进 CBO 竞价而不是“命中就换”？

一条 SQL 进到优化器后，异步物化视图的透明改写要按顺序走完六道关卡。每一步都在帮下一步缩小搜索空间，或者兜住正确性底线。

第一关是候选剪枝与新鲜度仲裁。生产集群里动辄挂着上千个物化视图，优化器绝不可能拿当前查询去逐个两两匹配。因此 `MvRewritePreprocessor` 会先按“基表集合交集”走倒排索引粗筛一遍，再按相关性评分截出 Top-K 候选集。同一时间，`MVTimelinessArbiter` 会比对基表和候选 MV 的分区版本，先标清楚每个视图里哪些分区还是新鲜的、哪些已经过期变脏。

候选缩到一小把之后，第二关要对齐两边的表和列。`RelationMapping` 负责在 \(Q\) 和 \(V\) 的表扫描节点之间建立双射或单射；遇到同一张表自连接时，合法排列会成倍增加，所以这里必须限制搜索扇出。表对齐后，优化器还要顺着等值连接条件 `a.k = b.k` 推导出列等价类（Equivalence Class）。通俗地说，就是把 `a.k` 和 `b.k` 认作同一个逻辑值并归一到同一代表元，省得查询写 `WHERE a.k = 10`、视图写 `WHERE b.k = 10` 时因为字面不同而错失匹配。

表和列对上了，第三关就要核对过滤条件，证明视图装的数据范围足以盖住查询要的数据（记作 \(P_Q \Rightarrow P_V\)）。直接比较任意复杂布尔表达式很难，所以 `PredicateSplit` 和 `RangeSimplifier` 会把两边的条件统一拆成三部分：等值谓词（Equal）、范围谓词（Range）和残余谓词（Residual）。拆完之后再求差，算出必须补在 MV 扫描之上的最小补偿谓词（Compensation Predicate）\(P_{\text{comp}}\)，让 \(P_V \land P_{\text{comp}} \equiv P_Q\) 成立。举个直观的例子：MV 存了 `dt >= '2026-01-01'`，用户只查 `dt >= '2026-10-01' AND status = 1`，那么从 MV 扫出来之后补一层 `WHERE dt >= '2026-10-01' AND status = 1` 就严丝合缝了。

过滤条件过关后，第四关处理连接补偿与表达式映射。如果查询和视图涉及的表集合不完全一样，先补上所需的连接差异，再把查询要输出的列和残余表达式改写成对 MV 输出列的引用。这里连简单的线性代数等价替换也能处理：比如 MV 存了 `a + 1`，查询要 `a + 2`，`EquationRewriter` 会自动推导出来，不用因为差了个常数就放弃改写。

接着来到第五关聚合上卷（Roll-up）。如果查询的分组键比视图粗，也就是满足 \(G_Q \subset G_V\)，优化器就在 MV 扫描之上套一层二次聚合算子。对常见可加聚合，直接补 `SUM(mv_sum)`、`SUM(mv_cnt)`、`MIN(mv_min)` 即可，均值则拆成 `SUM(mv_sum) / SUM(mv_cnt)` 还原回来。

走完前五关拿到改写树，第六关往往最容易被忽略，却决定了改写会不会帮倒忙：改写后的子树绝不能“命中就硬换”，必须塞进 Cascades Memo，和原始查询计划一起让 CBO 算一遍 Cost。**命中的 MV 并不一定更快。** 假设查询里带着一个选择率极高的主键过滤条件，直查基表走索引点查只要 2 ms，而 MV 里偏偏没建这个索引列，全表扫反而要花 200 ms。让新旧计划在同一个 Memo Group 里同台竞价，是守住透明改写不引发性能回退的最后一道闸门。

### 1.2 决定改写覆盖率的四把核心补偿武器

看清了主流水线，很快会遇到一个现实问题：如果只允许“查询和视图表完全一致、分区全都新鲜”才放行，真实业务里的改写命中率往往不到 10%。StarRocks、Calcite 和 Doris 之所以能靠几张物化视图顶掉一整套 Druid 或 Kylin Cube 集群，靠的是下面四项补偿机制。

**第一把武器是 Query-Delta 补偿（查询比视图多表）。** 假设 MV 只提前算好了 `orders ⋈ customers`，用户查询却写了 `orders ⋈ customers ⋈ products`。只要 MV 输出列里留着关联商品表需要的 `product_id`，优化器就能把 `orders ⋈ customers` 那棵子树直接换成 `MV_scan`，再往上接 `⋈ products`。这样一来，公共事实表加核心维表做成的宽表，就能被各种新冒出来的业务维表关联复用。

**第二把武器是 View-Delta 补偿（大宽表视图比查询多表），这也是替换 Cube 的核心。** 反过来的场景在数仓里更常见：为了少维护几张视图，工程师习惯建一张大宽表 MV，比如 `orders ⋈ customers ⋈ products ⋈ stores`，而某张看板只查 `orders ⋈ customers`。直觉上好像把没用到的 `products` 和 `stores` 丢掉就行，可在关系代数里这一步风险极大。如果 `products` 的连接键不唯一，同一条订单在大宽表 MV 里会被膨胀成多行，最后 `SUM(amount)` 直接翻倍。反过来，如果某条订单在 `products` 里根本没匹配上，Inner Join 早就把这条订单悄悄滤掉了，直接读 MV 就会丢数。

正因为这两条隐患，StarRocks 的 `MaterializedViewRewriter.compensateViewDelta()` 设了硬门槛：只有在表上显式声明或推导出 PK/FK 外键无损连接约束时，才允许触发 View-Delta 改写。所谓无损，就是必须能证明多余连进来的维表既唯一又总能匹配，或者通过 `LEFT JOIN` 关联唯一维表，保证既不丢行也不膨胀行。换句话说，没有 PK/FK 唯一性约束的大宽表，在严格语义下根本不能合法做 View-Delta 改写。

**第三把武器是 Outer Join 语义降级与空值拒绝（Null-Rejecting）。** 假如 MV 定义为 `A LEFT JOIN B`，用户查询的是 `A INNER JOIN B`。这时 MV 存的结果刚好是查询的超集，多出来的只是那些右表没匹配上、`B` 侧列全填 `NULL` 的左表行。只要 MV 输出列里保留了一个在 `B` 表中天然 `NOT NULL` 的列（比如 `B` 的主键，或参与等值 `ON` 条件的列），优化器在 MV 上补一条 `WHERE b.pk IS NOT NULL`，就能无损降级成 `INNER JOIN`。

不过反过来行不通：`INNER JOIN` 的 MV 永远答不了 `LEFT JOIN` 查询，因为没匹配上的行早就丢了。而且推导等价类时，Outer Join 的 `ON` 谓词不能像 Inner Join 那样随意全局传导，必须先经过“空值拒绝（Null-Rejecting）”检查。说白了，只有确认某个过滤条件遇上 `NULL` 一定会判假，才敢放心化简，否则就会把本该保留的 `NULL` 补齐行误杀掉。

**第四把武器是 Union 分区补偿，用来兼顾新鲜度与查询加速。** 异步 MV 最让人头疼的状况，就是基表刚写进今天的新数据，MV 还没来得及刷完。如果引擎一看到有脏分区就整张 MV 全部弃用，那么 24 小时持续写入的事实表上，异步 MV 的命中率几乎会归零。

Union 补偿改写把这道死结解开了。当用户查近 90 天指标，而 MV 的前 89 天分区都新鲜、只有今日分区过期时，优化器会自动拼出一条两路合并的查询：

```sql
SELECT region, SUM(amt)
FROM (
    SELECT region, amt FROM mv_orders   WHERE dt < '2026-11-22'
    UNION ALL
    SELECT region, amt FROM base_orders WHERE dt = '2026-11-22'
) t
GROUP BY region;
```

前 89 天历史数据直走预聚合 MV，只有今天的增量回扫基表，最后在顶层由 `rewriteAggregatesForUnion()` 补一次 Roll-up 聚合。结果和直查基表保持强一致，又没浪费历史预计算的红利。紧接着，`MVCompensationPruneUnionRule` 还会再跑一遍谓词下推和分区裁剪：如果用户本来就只查历史 89 天，基表分支会被直接裁空消掉，退化成纯 MV 扫描。

### 1.3 同步 MV、异步 PCT MV 与行级 IVM MV 的改写分野

把上面这套逻辑放回真实系统里看，切忌把三类物化视图的改写混为一谈。它们底层维护数据的方式不同，改写器的边界也差得很远。

先看同步物化视图（Sync MV / Rollup）。它只支持单表，并且和基表在同一个写入事务里强一致同步更新。在 StarRocks 里，这类视图不需要跨表匹配，也不用做分区新鲜度仲裁，直接由单表 `MaterializedViewSelector` 在索引选择阶段配合表达式、谓词与聚合状态改写就能搞定。

再看异步分区级物化视图（Async PCT MV）。它支持多表 Join 和湖仓外表，靠分区级版本元数据（`MVTimelinessArbiter`）精确找出过期分区，再叠加 `UNION ALL` 局部补偿。目前工业界里，它的透明改写能力是最完备的。

最后看行级增量物化视图（Row-level IVM MV）。虽然借助 TVR / DBSP 思路能把刷新延迟压得很低（细节可见前一篇 [从两个增量实验到云数仓内核]({{< relref "2026-11-22-incremental-computation-principles-and-engines.md" >}})），但它在透明改写上还卡着一道硬坎。基表发生零星行级修改、IVM 任务还没追平水位时，脏数据散落在各个分区里。它没法像分区级 PCT 那样用一句 `WHERE dt = today` 干脆切出来做 `UNION ALL` 补偿，必须引入带正负号标记的 Z-Set 增量流做实时合并读。因此在当前 StarRocks 快照里，`MvRewritePreprocessor` 会显式拒绝 `refresh_mode = INCREMENTAL` 的透明改写。闭源云数仓这边，BigQuery 和 Databricks 则是靠底层托管存储的变更流与版本化元数据，逐步把“增量刷新 + 实时修补读”串在一起。

---

## 二、`AggState` 聚合状态组合代数：让复杂聚合可上卷、可增量

顺着 Union 分区补偿、多级嵌套 MV（`分钟级 MV1 → 小时级 MV2 → 天级 MV3`）以及 Roll-up 改写往深处看，它们其实都押着同一个数学前提：聚合函数必须能拆开算、再合并（Algebraic / Associative）。

`SUM`、`COUNT`、`MIN`、`MAX` 天生满足这个条件，可真实分析业务里占比很高的 `AVG`、`PERCENTILE_APPROX`、`HLL`、`BITMAP`、`MAX_BY`、`MIN_BY`、`ARRAY_AGG`、`MAP_AGG` 就不一样了。不妨拿最常见的 `AVG(latency)` 试算一下：假如昨天 100 万条请求平均耗时 `10 ms`，今天 10 条请求平均耗时 `20 ms`。如果 MV 里只存了最终算出来的浮点数 `12.5` 这种终态标量，拿 `10` 和 `20` 根本算不回合并后的真实均值。`PERCENTILE_APPROX(latency, 0.99)` 也是一样，一旦吐出单一分位数标量，内部用来估算分布的 T-Digest 或 KLL 草图结构就全丢了，再也没法跨分区合并。

### 2.1 四大 Combinator 代数：从 ClickHouse `-State/-Merge` 到 StarRocks PR `#62122`

为了解决“算完就丢信息”的毛病，ClickHouse 很早就借助 `AggregatingMergeTree` 与 `-State`、`-Merge`、`-MergeState` 后缀组合子（Combinator）给出了一套干净的解法。核心思路很简单：物化视图里别存聚合终态结果，而是直接把聚合函数的二进制中间状态（`AggState`）当成一列落盘。比如算均值时存下 `(sum, count)` 二元组，算分位数时存下序列化后的草图。StarRocks 沿着这个方向把状态代数与透明查询改写、增量计算（IVM）打通，并在 PR `#62122`（`be/src/exprs/agg/combinator/agg_state_combine.h`）里补齐了高性能组合子 `*_combine`。

![AggState 聚合状态组合代数，以及多列分区、Iceberg 分区变换与表达式 TTL 治理](/images/diagrams/mv-aggstate-combinators-and-partition-ttl.svg)

整套代数由四个分工明确的组合子拼起来：

| 组合子形态 | 函数类型 | 输入 → 输出契约 | 典型使用场景 | 性能与语义要点 |
| :--- | :--- | :--- | :--- | :--- |
| `{fn}_state(x)` | 标量函数 | 原始列 → 单行 `intermediate_type` | 极简写法配合 `{fn}_union` 入库 | **逐行装箱分配状态对象**，大批量写入时函数调用与内存分配开销偏高 |
| `{fn}_combine(x)`<br>（StarRocks `#62122`） | **聚合函数** | 原始列 → 分组聚合后的 `intermediate_type` | **MV1 物化写入 / IVM 增量预聚合** | 等价于 `fn_union(fn_state(x))`，但在底层直接调用 `_function->update()` 原地累加，彻底消除逐行临时状态构造与二次拷贝 |
| `{fn}_union(state)` | 聚合函数 | `intermediate_type` → `intermediate_type` | **嵌套 MV 上卷（MV1 → MV2）** | 只调用 `_function->merge()` 合并状态并继续序列化，**不触发 `finalize()`**，让下游 MV3 仍保有无限上卷能力 |
| `{fn}_merge(state)` | 聚合函数 | `intermediate_type` → 最终业务 `return_type` | **用户查询透明改写** | 合并状态并在末端调用 `finalize()` 吐出标准 SQL 结果（如 `DOUBLE` 均值或分位数） |

### 2.2 源码里的三个魔鬼细节：改写强制 Roll-up、参数保真与内存防漏

纸面上四个组合子看起来很清爽，可真把 `AggState` 塞进生产级优化器和执行引擎，远不只是多注册几个函数名。翻看源码会发现，至少有三个一踩就会出故障的细节。

**第一个细节，即便 `GROUP BY` 键完全一致，也必须强制走 Roll-up 改写路径。** 在 StarRocks 的 `AggregatedMaterializedViewRewriter.java` 里，有一段写得很直白的注释：

> `// agg_state combinator cannot be used for non-rollup rewrite (convert agg_state to final result),`
> `// so change isRollup to true if mv has agg_state combinator.`

常规场景下，如果 MV 按 `(dt, region)` 聚合，用户查询也正好按 `(dt, region)` 聚合，改写器会走非上卷直读（Non-Rollup Rewrite），直接把查询里的 `Aggregate` 节点砍掉、直接投影 MV 列。可一旦 MV 里存的是 `avg_combine(amount)` 这种二进制中间态，砍掉 `Aggregate` 就会把一坨原始二进制直接吐给用户。因此只要检测到 MV 含有 `AggStateUnionCombinator` 或 `AggStateMergeCombinator` 对应的状态列，改写器就必须强制置 `isRollup = true`，在 MV 扫描之上套一层 `avg_merge(mv_col)`，完成最后的反序列化和 `finalize()`。

**第二个细节是辅助常量参数保真（StarRocks `#83385`）。** 像 `percentile_approx(x, 0.99, 2048)` 或 `max_n(x, 10)` 这类带常量参数的聚合函数，参数 `n` 或 `compression` 并不跟着数据行一起走，却直接决定中间态合并时的截断大小与估算精度。序列化状态元数据 `AggStateDesc` 必须把这些辅助常量参数绑牢并透传给 `_union` 和 `_merge` 阶段，不然跨分区合并时就会丢掉截断阈值，或者悄悄退化成默认精度。

**第三个细节则是包装状态的析构与版本演进（StarRocks `#81054`）。** 像 `HLL`、`Bitmap`、`T-Digest`、`ArrayAgg` 这类复杂聚合状态，内部会在堆上动态申请二级内存块。`AggStateCombinator` 做批量销毁（`batch_destroy`）时，必须把销毁动作穿透给内层被包装的 `AggregateFunction`，漏掉这一步，每次查询都会埋下隐蔽的堆内存泄漏。同时，把引擎内部状态持久化到磁盘，等于把二进制布局升格成了长期存储契约。往后内核升级要是改动了 `T-Digest` 或 `HashSet` 的序列化格式，必须做好版本号兼容，否则老分区里的数据就会读不出来。

---

## 三、湖仓分区治理：多列分区、Iceberg 变换与表达式 TTL

改写路径和聚合状态都理顺之后，落到湖仓一体场景里，下一个让人头疼的是元数据时效性层。它看起来琐碎，却最容易惹出静默丢数或算力浪费：引擎怎么用最小刷新代价维护物化视图，过期数据又该怎么清才不误伤？

### 3.1 多列分区（PR `#52577`）与 Iceberg 分区变换的单调性边界

早期的 OLAP 引擎里，异步物化视图大多只认单个时间列（比如 `date_trunc('day', dt)`）的 1:1 或 N:1 分区映射。可企业数仓的 Hive、Iceberg 和 StarRocks 内表里，多列复合分区随处可见，例如按 `(dt, region)` 或 `(dt, tenant_id)` 切分。Iceberg 更进一步，普遍使用隐藏分区变换（Hidden Partitioning Transform），像 `year(ts)`、`month(ts)`、`day(ts)`、`hour(ts)`、`truncate(code, 4)`、`bucket(user_id, 16)` 都在表定义里直接挂着。

引擎要做精准的分区变更追踪（Partition Change Tracking，PCT），目标很明确：基表只改了 `(2026-11-22, 'ap-east')` 这一个分区时，MV 只重刷对应的那一片，改写时其余几千个新鲜分区照常命中。为了把各种复合分区和变换纳入同一套框架，StarRocks 在 PR `#52577`（涉及 `MVPartitionExprResolver`、`MVTimelinessListPartitionArbiter` 和 `IcebergPartitionUtils`）里划了一条清晰的数学边界：**单调保序映射（Monotonic Partition Mapping）**。

可以拿抽屉来做个类比。如果基表按 `(day(ts), region)` 分区，MV 按 `(month(ts), region)` 上卷分区，`day(ts) → month(ts)` 就像把 28 到 31 个连续天抽屉归并进同一个月大抽屉，而 `region → region` 是恒等映射。这种变换单调保序，仲裁器能严格证明：`(2026-11-22, 'CN')` 的数据变动绝不会波及 `(2026-10, 'CN')` 或 `(2026-11, 'US')`。不管底层是范围分区还是列表分区，系统都能统一归一化成标准区间或集合表达式，直接锁定受影响的那一小撮 MV 分区。

可换作非单调或哈希变换，这条路就行不通了。如果 Iceberg 基表按 `bucket(user_id, 16)` 分区，而 MV 按 `dt` 分区，同一个哈希桶里散落着全年所有日期的记录，改一个 `bucket` 可能牵连 MV 的全部 365 个日期分区。这时 PCT 建立不出局部依赖，引擎必须在建表或刷新规划阶段诚实判定“不支持分区级追踪”。后续只能走三条退路：要求 MV 保留同阶 `bucket` 列，退回全量刷新，或者交给行级增量引擎（TVR / IVM）在文件与行级别消化变更。

### 3.2 表达式 TTL（PR `#53488`）与嵌套物化视图的“防误删护栏”

多列分区铺开后，原本按固定分区数淘汰数据的配置（`partition_ttl_number = 30`）立刻不够用了。按 `(dt, region)` 分区且有 50 个 region 时，留 30 个分区连完整 1 天的数据都装不下。更何况业务往往需要差异化留存，比如普通区留 30 天、测试区只留 3 天、核心财务区永久保留。

为了解开这个束缚，StarRocks 在 PR `#53488` 里引入了表达式 TTL（`partition_retention_condition`），允许直接用标准 SQL 布尔表达式描述保留窗口：

```sql
PROPERTIES (
  "partition_retention_condition" = "dt >= current_date() - INTERVAL 30 DAY AND region != 'sandbox'"
)
```

实现上也有一个很省事的复用：`PartitionSelector.getExpiredPartitionsByRetentionCondition()` 并没有另写一套简陋求值器，而是直接借用 CBO 优化器的分区裁剪器（`PartitionColPredicateEvaluator` / `OptOlapPartitionPruner`）。它把现有分区的边界元数据喂进裁剪器求反集，精准筛出不再满足保留条件的过期分区，再交给后台异步删除。

不过，自动清理一旦遇上嵌套物化视图，就藏着一个极易酿成事故的级联陷阱。设想一条两级链路：明细级 `MV1` 体积庞大，配了表达式 TTL 只留最近 7 天；汇总级 `MV2` 建在 `MV1` 之上，用来撑年度趋势报表，保留 365 天。到了第 8 天凌晨，`MV1` 的 TTL 调度器按规矩删掉 8 天前的分区。如果下游 `MV2` 的刷新仲裁器把“`MV1` 少了那个历史分区”误读成“上游基表把 8 天前的数据真删了”，就会顺手触发级联清理，把 `MV2` 里攒了一年的历史年报一并抹掉。

防住这种误杀，关键是在刷新契约上把“TTL 滚动归档”和“业务数据真删”拆开。下游 MV 只该在自身保留窗口与上游活跃窗口的交集里做增量分区对齐，或者在刷新调度中对上游历史淘汰分区加上保护策略（如 `excluded_trigger_tables`），确保历史汇总资产不被上游短周期 TTL 误伤。

回头看，正是 SPJG View-Delta 改写、`AggState` 组合子、多列分区与表达式 TTL 这三块拼齐之后，现代湖仓引擎才算有了替换 Druid、Kylin 和预计算 Cube 的底气。团队不必再穷举 \(2^d\) 种维度组合把存储撑爆，只需建几张核心宽表和高复用聚合 MV，靠 Roll-up、View-Delta 和 Union 补偿就能动态接住大量即席和固定报表查询。

---

## 四、物化视图自动推荐（MV Advisor）：从 Query Log 到云费用 ROI 闭环

即便透明改写、增量刷新和分区治理全都打磨到位，放到 MaxCompute、BigQuery、Redshift 这类大型云数仓上，依然卡着“最后一公里”。一个坐拥上万张表、每天跑几百万条 SQL 的租户，究竟该建哪 20 个物化视图？

靠人工拍脑袋往往会滑向两个极端。建得太保守，80% 的重复扫描算力照旧白烧；放任各条业务线各自建表，很快冒出几百个高度重叠的视图，既拖慢优化器每次编译的候选匹配耗时，每天刷新的账单还可能反超查询省下来的费用。

这条路线早有渊源。从微软早期的 AutoAdmin，到如今云上的 BigQuery Materialized View Recommender、Amazon Redshift AutoMV 和阿里云 MaxCompute 物化视图推荐，各家的做法逐渐收束到同一条四阶段工程闭环。

![云数仓物化视图自动推荐闭环：Query Log 挖掘、What-If 改写核验与云成本 ROI 背包优化](/images/diagrams/mv-auto-recommendation-roi-pipeline.svg)

### 4.1 四阶段推荐流水线与三个必避陷阱

第一阶段从海量 Query Log 里做挖掘与规范化（Normalization）。直接按原始 SQL 字符串分组几乎没用，光日期常量不同（`'2026-11-21'` 和 `'2026-11-22'`）或表别名不同（`t1` 和 `o`），就能把同一模板的查询切得支离破碎。采集层必须先在 AST 或逻辑计划层剥离字面量、统一表别名和谓词顺序，抽取出规范化的 SPJG 子图签名（涵盖参与表集合、连接图与连接类型、分组键集合、聚合函数集合和过滤维度列）。与此同时，还要把每条查询的执行频次 \(f_q\)、历史扫描字节和 CU（Compute Unit）账单，以及每张基表的 DML 写入频次 \(\lambda_{\text{DML}}\) 一并关联进来。

拿到带权重的查询指纹后，第二阶段做候选生成与蕴含合并（Subsumption Merging）。假如日志里高频出现三类查询：\(Q_1\) 按 `(dt, region, channel)` 聚合，\(Q_2\) 按 `(dt, region)` 聚合，\(Q_3\) 只查 `region = 'CN'`。推荐器绝不该傻傻吐出三个独立 MV，而是借助改写器的蕴含关系，把相似子图向上泛化成一个公共覆盖祖先候选。具体来说，就是按 `(dt, region, channel)` 预聚合，把过滤维度提成分区键或普通列，再顺手把 `AVG`、`PERCENTILE` 升级成 `AggState` 组合列。这样只花 1 份刷新和存储成本，就能同时接住 \(Q_1, Q_2, Q_3\) 三类查询。

第三阶段是最容易翻车的关卡：What-If 优化器改写核验加云成本 ROI 背包求解。很多推荐系统失败，根源在于推荐器和线上改写器成了“两张皮”。离线启发式脚本算着某张候选视图能覆盖 50 条 SQL，真建到线上后，却可能因为缺 PK/FK 约束、隐式类型转换或时区非确定函数，导致线上 CBO 压根改写不中。

靠谱的做法是上 **What-If 虚拟目录校验**。在推荐器内部直接挂一颗与线上同版本的真实 CBO 优化器，把虚拟候选 MV 注册进内存 Catalog，再逐条重放典型历史查询。每条查询都要同时核对两件事：第一，真实优化器能不能改写命中；第二，命中后 CBO 估算的代价是不是明显低于原计划。只有过了双重核验的查询，才允许算进有效覆盖集 \(\text{Cov}(m)\)。

有了真实可信的覆盖集，视图挑选就可以写成一道带存储上限 \(S_{\max}\) 和刷新预算上限 \(R_{\max}\) 的云费用净收益背包问题（Knapsack / ILP）：

$$\text{NetROI}(m) = \sum_{q \in \text{Cov}(m)} f_q \cdot \Big(\text{CU}(q) - \text{CU}(q \mid m)\Big) - \text{CU}_{\text{refresh}}\big(m, \lambda_{\text{DML}}, \text{mode}\big) - \alpha \cdot \text{Cost}_{\text{storage}}(m)$$

求解这个公式时，必须盯紧视图间的收益重叠，也就是组合优化里说的次模性（Submodularity）。打个比方，候选 `MV1` 和 `MV2` 单拎出来都能覆盖同一批 100 条高耗 SQL，独立打分时稳居第一和第二。可一旦先选中了 `MV1`，这 100 条 SQL 已经被加速过了，再选 `MV2` 带来的边际增益就会跌到几乎为零。因此求解器不能按静态总分一把梭，而要采用边际收益密度贪心。每挑进一张最优 MV，就立刻扣减已被覆盖查询的收益，动态重算剩余候选的 \(\Delta\text{NetROI} / \text{Cost}\)。规模可控时也可以直接解整数线性规划（ILP），并限制单张基表上关联的 MV 数量上限，防止拖慢线上编译延迟。

最后来到第四阶段：影子灰度、持续计量与僵尸视图自愈淘汰。线上业务团队对“系统自己建表扣费”天然有防备，因此 BigQuery Recommender、MaxCompute 智能物化视图和 Redshift AutoMV 普遍分两档交付。保守一档是顾问模式（Shadow / Advisory），只输出可审计的 DDL、预计覆盖查询数、预计月度净省 CU 和刷新开销，由人审过再一键建表。放手一档是全托管自愈模式（AutoMV），灰度打开自动建表后，控制面持续跟踪每张托管 MV 的线上改写命中率以及 `查询节省 CU / 刷新消耗 CU` 比值。只要业务下线或负载漂移导致连续 \(K\) 天净收益转负，系统就自动暂停刷新并静默回收，不让僵尸视图继续留在集群里烧钱。

---

## 五、开源与闭源云数仓全景横评

把开源引擎和主流闭源云数仓摆到同一张对照表里，能很清楚地看出各自产品基因带来的取舍：

| 平台 / 引擎 | 透明改写能力 | 聚合状态组合（AggState） | 分区与湖仓治理 | 自动推荐与自治闭环 | 核心定位与取舍 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **StarRocks** | **极强**：SPJG 全量支持（Query/View-Delta、Outer Join、Union 补偿、Roll-up、嵌套 MV） | 原生完整四元组合子（`_state`/`_combine`/`_union`/`_merge`，PR `#62122`）+ 透明改写自动终结 | 多列分区（`#52577`）、Iceberg 变换适配、表达式 TTL（`#53488`）、Hive/Iceberg/Paimon 湖仓 PCT & IVM | 侧重规则可观测（`TRACE REASON MV`）与人工建模，外部诊断工具演进中 | 开源界**综合改写深度 + 湖仓集成**天花板，非常适合替代 Druid/Kylin Cube |
| **Apache Doris** | **强**：Nereids 架构下支持 SPJG、Roll-up、TopN/Window/Limit 改写与 Union 补偿 | 支持 `AGG_STATE` 类型与 `_state`/`_union`/`_merge` | MTMV 分区级追踪与湖仓接入，行级 Table Stream IVM 演进中 | 以手动创建与可观测诊断为主 | 与 StarRocks 在开源 OLAP 赛道并驾齐驱，Nereids 规则工程化规整 |
| **Apache Calcite** | **算法标尺**：`MaterializedViewRule` 完整实现 Goldstein & Larson 论文核心 | 依赖宿主引擎扩展自定义聚合与 Roll-up 规则 | 仅提供逻辑优化框架，不含物理存储与分区元数据 | 无内置运维态推荐器 | 众多开源引擎（Hive/Flink/Spark+Calcite 定制架构）的改写算法蓝本 |
| **ClickHouse** | 弱（传统上依赖显式查表或简单投影 Projection，非全功能多表 SPJG 透明改写） | **组合子鼻祖**：`AggregatingMergeTree` + `-State`/`-Merge`/`-MergeState` 生态最全 | 写入触发增量物化（本质上是插入触发器），多表 Join 语义较弱 | 无全自动多表 MV 推荐 | 极致写入期预聚合吞吐，但把 Join 与改写控制权留给开发者显式建模 |
| **Google BigQuery** | **强（Smart Tuning）**：全托管自动把查询改写至 MV，支持聚合上卷与增量基表合并读 | 内置 `HLL_COUNT.INIT/MERGE` 等草图函数辅助复杂去重 | 托管列存与分区对齐，复杂多表更新下自动回退重算 | **成熟**：每日自动基于历史扫描生成 **MV Recommender** 建议与字节节省预估 | Serverless 按扫描字节计费基因决定了它把 Smart Tuning 与自动推荐做得最顺滑 |
| **Amazon Redshift** | **强（Automatic Query Rewrite）**：支持透明改写与精细新鲜度门禁（`SYS_MV_AQMV_HISTORY`） | 侧重常规可加聚合与增量刷新 | 托管本地/RA3 分区存储与自动刷新调度 | **成熟（AutoMV）**：自动监测负载创建、刷新并在负收益时自动淘汰 | 企业数仓实用主义标杆，强调自动化同时保留清晰审计视图 |
| **Snowflake** | **克制**：传统 MV 仅限单表且无 Join；复杂多表管线全面转向 **Dynamic Tables** 显式查询 | 提供 `BITMAP_AGG` / `HLL_ACCUMULATE` 等显式状态函数 | Dynamic Tables 声明式 `TARGET_LAG` 全自动编排 DAG | 偏向声明式建模与自动聚类/搜索优化，不押注黑盒多表透明改写 | 刻意规避复杂多表透明改写的不确定性，用显式声明式数据管线换取可预测 SLA |
| **Databricks** | 演进中（Unity Catalog MVs + Photon 加速） | 结合 Delta/Enzyme 增量状态维护 | 深度绑定 Delta Lake / Liquid Clustering；提供 `EXPLAIN CREATE MV` 事前校验增量资格 | 强调开发者事前可验证性，而非全黑盒自动改写 | 湖仓工程化路线：先把增量刷新与 Photon 性能打透，再逐步扩展透明改写 |
| **阿里云 MaxCompute** | 面向超大规模批/湖仓的 SPJG 透明改写与分区/增量融合 | 支持复杂聚合改写与增量中间状态协同 | EB 级多级分区、CDC 增量构建与多租户资源隔离 | **核心发力方向**：依托超大规模多租户 Query Log + CU 账单驱动推荐、改写与增量降本闭环 | 在超大规模按量/CU 计费场景下，“增量计算 + 透明改写 + 自动推荐”直接等价于真金白银的算力降本 |

---

## 六、架构落地时的四条底线

如果今天要为一个湖仓或 AI 数据平台引入或重构物化视图能力，这四条经验很值得先画在白板最上方。

先把“查询加速”和“数据建模”两条线分开。面向 BI 和即席查询做透明加速（不改 SQL），就得老老实实把 SPJG 补偿（View-Delta、Union）和 CBO Cost 竞价磨扎实。至于复杂多跳 ETL 加工，不如学 Snowflake Dynamic Tables 走显式声明式增量表，别强求所有复杂 SQL 都能被黑盒改写命中。

碰到复杂聚合时，用 `AggState` 而不是堆特判代码。与其在优化器里给 `AVG`、`STDDEV`、`PERCENTILE`、`MAX_BY` 写几十条硬编码分支，不如统一搭好 `_combine`、`_union`、`_merge` 状态组合代数，并且从第一天起就把状态版本号和辅助常量参数写进元数据契约。

湖仓分区映射宁可保守回退，也不要静默算错数。只对能严格证明单调保序的分区表达式与 Iceberg 变换，才放行 PCT 局部刷新和 Union 改写。遇上多列分区，尽早用表达式 TTL 替代固定分区数，同时在嵌套 MV 链路上把 TTL 淘汰和基表删除语义隔开。

最后，推荐系统必须和线上 CBO 共用同一颗大脑。没有 What-If 优化器真实改写核验、没有把基表 DML 刷新 CU 算进 ROI 公式、也没有僵尸视图自动下线机制的推荐器，跑上半年多半会变成集群里最烧钱的角落。

---

## 源码基线与参考资料

- **本地核验源码快照**：
  - StarRocks（`a9a9fd7`）：`fe/fe-core/.../rule/transformation/materialization/MaterializedViewRewriter.java`、`AggregatedMaterializedViewRewriter.java`、`MVCompensationPruneUnionRule.java`、`be/src/exprs/agg/combinator/agg_state_combine.h`、`fe/fe-core/.../connector/iceberg/IcebergPartitionUtils.java`、`fe/fe-core/.../rule/transformation/partition/PartitionSelector.java`；关键历史提交 `#52577`（`2db7d69`）、`#53488`（`b34b61e`）、`#62122`（`b7380d3`）、`#81054`（`e8f363f`）、`#83385`（`7dd4de4`）。
  - Apache Calcite（`89aa632`）：`core/src/main/java/org/apache/calcite/rel/rules/materialize/MaterializedViewRule.java`。
  - Apache Doris（`5ff9558`）：`fe/fe-core/.../nereids/rules/exploration/mv/AbstractMaterializedViewAggregateRule.java`、`RelationMapping.java`。
  - ClickHouse（`c824bb6`）：`src/AggregateFunctions/Combinators/AggregateFunctionMerge.h`、`AggregateFunctionState`。
- **经典论文与云数仓公开资料**：
  - Jonathan Goldstein & Per-Åke Larson, *Optimizing Queries Using Materialized Views: A Practical, Scalable Solution*, SIGMOD 2001.
  - Sanjay Agrawal, Surajit Chaudhuri & Vivek Narasayya, *Automated Selection of Materialized Views and Indexes in SQL Databases* (AutoAdmin), VLDB 2000.
  - Google Cloud BigQuery Documentation: *Smart Tuning* & *Materialized View Recommender*；AWS Redshift Documentation: *Automatic Query Rewriting (`SYS_MV_AQMV_HISTORY`)* & *Automated Materialized Views (AutoMV)*；Snowflake Dynamic Tables & `BITMAP_AGG`；Databricks Unity Catalog Materialized Views & `EXPLAIN CREATE MATERIALIZED VIEW`；阿里云 MaxCompute 物化视图与智能推荐文档。
