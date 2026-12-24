---
title: "深入表达式下推：StarRocks、Doris 与 Databend 如何减少 Scan I/O"
date: 2026-08-24T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-expression-pushdown"
categories:
  - 数据库
tags:
  - Predicate Pushdown
  - Runtime Filter
  - StarRocks
  - Apache Doris
  - Databend
  - 存算分离
description: "从存算分离架构下一次对象存储读取的真实账单出发，深入对比 StarRocks、Apache Doris 与 Databend 的多级索引裁剪、Runtime Bloom 延迟物化及远端 Range 请求合并实现。"
draft: false
toc: true
math: true
---

在 `EXPLAIN` 计划里看到 `PREDICATES: ...` 已经挂到了 `ScanNode` 上，很多时候并不意味着扫描真的变快了。

过去数据存在本机 NVMe SSD 上，多读几十 KB 顶多是微秒级的带宽抖动，不太容易被察觉。换到存算分离（Storage–Compute Disaggregation）架构后，计算节点（CN）自己不存全量数据，每次扫描都得跨网络去 S3 或 OSS 这类对象存储拉文件。这时候，一次多余的读取会牵出一连串真实开销：动辄几十毫秒的 HTTP `GET` 首包延迟、按请求次数计费的云账单、跨机房网卡带宽争抢，以及把本地缓存（Data Cache）里的热页硬生生挤出去。后面解压和列式解码白烧掉的 CPU 周期，同样算在这次查询头上。

所以“谓词下推（Predicate Pushdown）”从来不是一个开或关的布尔开关。拿一张常见的日志宽表来算笔账就清楚了。表里有三个字段：`ts DATETIME` 按时间近似聚簇，`user_id BIGINT` 是 8 字节随机分布整数，`payload_json VARCHAR` 是平均 2 KB 的大宽列。整张表一共 100 万行，现在跑下面这条查询：

```sql
SELECT user_id, payload_json
FROM app_events
WHERE ts >= '2026-08-24 10:00:00'
  AND user_id = 42;
```

最朴素的扫描写法，是把投影用到的 `ts`、`user_id`、`payload_json` 三列全量从对象存储拉回内存，再逐行判断是否满足条件。光搬 100 万行 `payload_json` 就接近 2 GB，其中绝大多数行根本过不了 `WHERE`。为了把这笔冤枉钱省下来，列式存储引擎在读盘路径上叠了四层关卡。

最先出手的是粗粒度范围裁剪。数据既然按 `ts` 近似有序，绝大多数历史数据页在尾部记下的最小最大值（Zone Map 或 Page Index，例如 `[08:00, 08:59]`）就和 `>= 10:00` 毫无交集。引擎只需要看几十字节的尾部元数据，就能整片跳过 95% 的物理页，这些页的真实数据 I/O 直接归零。

幸存下来的 5% 最新数据页里，`user_id` 随机散落，每页区间几乎都是 `[1, 999999]`，范围摘要就派不上用场了。这时引擎转入细粒度存在性裁剪，按需拉取页级持久化 Bloom Filter。凡是位图断言 `42` 一定不在这一页的，同样直接跳过，不用去碰正文数据页。

不过，一旦过滤条件不再是写死的常量 `42`，而是上层 Hash Join 跑起来之后动态传下来的 Runtime Bloom Filter，情况就会拐个弯。写文件时固化进去的持久化 Bloom，和内存里现算出来的运行时 Bloom，哈希种子和位图布局互不兼容，没法拿两张位图直接求交来跳页。引擎只能老老实实掏钱，先把 8 字节的窄列 `user_id` 读进内存跑探测。但它不会同时去拉 2 KB 的 `payload_json`，而是先把命中的行号记成一个稀疏的 `RowId / Selection` 集合，最后只为存活下来的寥寥几行去读宽列页。这套先读窄列、后补宽列的做法，就是延迟物化。

等真正按行号去拉宽列页，还会撞上对象存储特有的网络代价。假设存活行恰好散落在同一个对象的 `[0, 64KB]`、`[68KB, 96KB]`、`[104KB, 160KB]` 三处。如果规规矩矩发三次稀疏 Range 请求，花在三次网络往返（RTT）上的时间，远比多读中间那两段 4KB 和 8KB 缝隙要贵。于是底层 I/O 调度器反而会把相邻的小区间合并（Coalescing），变成一次 `[0, 160KB]` 的整块拉取。

![谓词下推的生效层级：I/O 在哪一级被真正省掉](/images/predicate-pushdown-levels.svg)

*图 1：同一条谓词在扫描算子内部的五级下沉漏斗。前三层（文件/Segment → Block/RowGroup → Page）决定物理页读不读，后两层（行位置延迟物化 → 行值向量化过滤）决定宽列读不读、后续算子算不算。*

算清这四层账单之后，再去读源码就不容易被概念绕晕。下面我跳过分区与分桶裁剪，把视角压进单个 `Segment / Parquet` 文件内部。对照 StarRocks、Apache Doris 与 Databend 的存储执行层代码，看看三套引擎如何处理多级索引求交、Runtime Bloom 边界与云端 I/O 调度。

---

## 一、统一物理模型：从 SQL 标量树到保守候选集与延迟物化

不管上层 SQL 写得多复杂，一条谓词想在存储层省下 I/O，第一步都得把标量表达式树（Predicate Tree）翻译成存储层听得懂的位置筛选条件。

在列存引擎里，所有索引裁剪都守着一条硬规矩：**允许假阳性（误报），绝不允许假阴性（漏报）**。假设某个数据页在列 `x` 上的 Zone Map 记着 `min = 100, max = 199`。面对 `x >= 500`，引擎能稳稳证明整页结果必假（`MustFalse`），直接跳过。可要是面对 `x = 150`，索引只能保守回答“可能存在”，先把这页留进候选集，等真实列值读出来后，再交给残余谓词（Residual Predicate）逐行复核。

正因为索引只给保守上界，不同结构在读盘链路上才有了清楚的分工。

最轻的是有序键与区间摘要（Short Key / Zone Map / Parquet PageIndex）。它们体积很小，判断极快，但效果全看物理聚簇度（Clustering）。如果业务高频小批量乱序写入，后台 Compaction 或 Recluster 又没跟上，所有页的 `[min, max]` 就会彼此大面积重叠，区间裁剪基本失效。

遇到乱序的高基数等值点查（`=` 或短 `IN` 列表），就要靠持久化存在性摘要（Page / Block Bloom Filter）补位。它不要求数据有序，只要位图返回 `false` 就能安全跳页。代价在于它自己占存储，查之前还要多一次索引页读取和哈希计算。如果前序区间索引已经把范围缩得很窄，再去拉 Bloom 索引反而划不来。

等读前索引全都拦不住，最后一道省流手段就是两阶段延迟物化（Late Materialization）。引擎把列拆成两批：先读参与过滤和连接的窄列（Predicate / Join-Key Columns），后读纯输出的宽列（Payload / Lazy Columns）。这步到底赚不赚，取决于 `被省下的宽列字节 × 过滤淘汰率` 能不能盖过二次随机定位（Seek）、行号位图维护和列块拼装的开销。如果过滤率很低（比如 90% 的行都活了下来），或者表里本来就只有几个定长窄列，拆成两阶段反而比一口气顺序扫完更慢。

把“读前索引裁剪 → 窄列过滤 → 宽列按需拉取 → 远端请求合并”串成一条统一漏斗，再把三套引擎摆在一起看，差异就一目了然：

![StarRocks、Doris 与 Databend 存储层多级裁剪与两阶段延迟物化](/images/diagrams/aug-opt-pushdown-scan-engines.svg)

*图 2：StarRocks（`SparseRange`）、Doris（Roaring `_row_bitmap`）与 Databend（`PartInfo` + `RowSelection`）在存储读取器内的三段式协同。先靠多级读前索引收敛候选行集，再由窄列过滤驱动宽列延迟读取，最后在对象存储边界合并碎片区间。*

---

## 二、StarRocks：以 `SparseRange` 为中枢的九级求交与双通道 Runtime Filter

打开 StarRocks BE 的原生列存读取器 [`segment_iterator.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/rowset/segment_iterator.cpp)，会在索引初始化代码上方看到一句很醒目的注释：`/// the calling order matters, do not change unless you know why.`

为什么要这么在意调用顺序？看它的数据组织方式就明白了。在新近主干（`f977b53`）里，原本庞大的 `_init_internal()` 被拆成了一次性上下文初始化，以及可复用的扫描范围构造函数 `_init_scan_range_and_context()`。整套读前过滤像流水线一样运转，每一种索引筛出的结果都往同一个数据结构里收口，这就是稀疏行号区间 `SparseRange`（`_scan_range`），用来把幸存行压缩成一段段连续的 `[start, end)`。

这条流水线按从便宜到昂贵的次序逐级推进：

1. 从完整 Segment 的行号范围起步，先按分片范围与有序短键索引（`Short Key / Tablet Range`）做二分查找，卡住首尾物理行号。
2. 接着套用主键表或明细表的删除掩码（`Delete Vector`，部分场景可延后），再过一遍低基数位图索引（`Bitmap Index`）。
3. 随后依次执行页级区间裁剪（`Zone Map`）、持久化布隆过滤器（`_get_row_ranges_by_bloom_filter()`）以及全文或倒排索引（`Inverted Index`）。
4. 最后衔接删除条件、向量检索（ANN Index）或采样逻辑，吐出缩水后的 `SparseRange`。主干里还专门加了 `SegmentReadStateCache`，拆分子迭代器时可以通过 `_init_reused_scan()` 直接复用已算好的页级 Zone Map 和 Bloom 裁剪结果，省去重复读索引页的开销。与此同时，引擎把不可重入的数据采样和需要重建距离映射表的向量索引区分开来，避免误复用。

每走完一级索引，新命中的区间就和当前 `_scan_range` 原地求交。这种排法有两个直接好处。排在后面的昂贵索引（例如要额外读盘算哈希的持久化 Page Bloom），只需要检查前序便宜索引剩下的那几个残余 Page。底层列读取器也不用关心行号是谁裁掉的，照着最终的 `SparseRange` 跳页解码就行。

顺着扫描路径往下看，更有意思的是 Runtime Filter 下沉到存储层时的双通道分流。很多人以为 Join 传下来的 Runtime Filter 是一块铁板，StarRocks 却按物理形态把它劈成了两条路：

![Runtime Filter 双通道下推：元数据区间裁剪 vs 行级 Bloom 延迟物化](/images/diagrams/aug-opt-pushdown-runtime-bloom.svg)

*图 3：Runtime Filter 进入扫描层的双通道分流。`MinMax / IN` 化身为 `index_filter_only` 谓词直接查询 Zone Map 实现整页免读；无法与持久化 Bloom 直交的 `Runtime Bloom` 则先读窄连接键列压缩 `RowId`，靠延迟物化省掉宽输出列 I/O。*

第一条是读前元数据区间裁剪通道，逻辑落在 [`runtime_range_pruner.hpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/runtime_range_pruner.hpp)（主干已迁至 `be/src/compute_env/`）。它会从已到达的运行时过滤器里抽出 `MinMaxFilter` 和小型 `InFilter`，再转成带 `index_filter_only` 标记的存储层 `ColumnPredicate` 去查页级 Zone Map。遇到 `slot + c`、`slot - c` 这类单调表达式时，还支持带 `__builtin_sub_overflow` 溢出保护的反向区间求解。

这里为什么要特意打上 `index_filter_only` 标记？假设 Build 端只有 `{1, 100}` 两个值，抽出来的区间是 `[1, 100]`。拿它去踢掉 `[200, 300]` 的数据页肯定安全，但绝不能误以为落在区间里的 `50` 也匹配成功了，所以它只负责跳页，不做最终行级放行。就算过滤器在扫描中途才赶到，`_try_to_update_ranges_by_runtime_filter()` 也会在页边界动态介入，把还没读的后半截 `_scan_range` 当场削窄。

第二条则是行级探测联动延迟物化通道，核心在 [`runtime_filter_predicate.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/runtime_filter_predicate.cpp)。至于重头戏 Runtime Bloom Filter，`segment_iterator.cpp` 里至今还留着一行很诚实的注释：`TODO: support runtime bloom filter push down to page level`。原因正是开头算过的那笔账：持久化 Page Bloom 和内存里的 Runtime Bloom 协议不同，没法隔空判不相交。

StarRocks 的解法，是把 Runtime Bloom 稳稳接进延迟物化管线。`_build_column_oriented_rf()` 会把过滤器绑定到连接键列上，先调 `_predicate_evaluate_late_materialize_read_first_column()` 读出窄连接键列。如果是全字典编码列，它甚至直接在字典词表上跑完过滤，再映射回字典码。等 Runtime Bloom 把存活 `RowId` 压下来，最后才调 `decode_values_by_rowid()` 去拉宽大的输出列。执行期还会实时采样每条过滤器的淘汰率：最多留 3 个有效过滤器，一旦某条单兵淘汰率达到 \(\ge 95\%\) 就只跑它一个；要是几乎滤不掉行，干脆旁路止损。

切换到外部数据湖的 Parquet 读取路径（[`predicate_filter_evaluator.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/formats/parquet/predicate_filter_evaluator.h) 与 [`group_reader.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/formats/parquet/group_reader.cpp)），骨架其实一脉相承。Parquet 文件按行组（Row Group）切块，并把列极值和页偏移分开记在 `PageIndex`（`ColumnIndex + OffsetIndex`）里。引擎先串行过一遍 Row Group 统计信息、Parquet `PageIndex` 和 Row Group Bloom。进组后再把列分成 `Active`（谓词列）与 `Lazy`（延迟输出列），只要 `Active` 列把当前批次筛空，整批 `Lazy` 列直接免读。

更贴近云存储实战的是参数 `io_coalesce_adaptive_lazy_active`。它会盯着前几批里 `Lazy` 列到底有没有被跳过。一旦发现查询过滤率偏低、`Lazy` 列反正每次都要读，引擎就干脆把 `Active` 和 `Lazy` 的远端区间合并成一次大请求一口气拉回来，省掉二次访问对象存储的网络往返。

---

## 三、Apache Doris：Roaring `_row_bitmap` 交集与嵌套子路径延迟读取

看完 StarRocks 用区间列表收敛候选行，再打开 Apache Doris BE 的 [`segment_iterator.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/storage/segment/segment_iterator.cpp)，会遇到一种与 `SparseRange` 对偶的表示方式：压缩位图 `Roaring Bitmap`（`_row_bitmap`）。区间列表擅长表达大段连续行号，而压缩位图在离散行号做交并差运算时非常趁手。

在 `_lazy_init()` 阶段，Doris 先把整个 Segment 的全量行号装进 `_row_bitmap`，再按成本和选择率编排读前裁剪。它先跑有序短键范围 `_get_row_ranges_by_keys()`，遇到 Z-order 或带 Cluster Key 的表会自动跳过前缀假设。接着再结合列条件，依次动用倒排索引（Inverted Index）、字典、页级 Bloom 和 Zone Map。

新近主干（`7ac0eb2f`）里还加了一个很实用的小优化：把已缩小的候选集反向喂给倒排索引。如果其他轻量条件已经把 `_row_bitmap` 削掉一大截，且倒排索引支持消费候选集（`candidate_rows` 比例落在合理区间），引擎就会先做范围收敛再查倒排。同理，[`column_reader.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/storage/segment/column_reader.cpp) 里的 `get_row_ranges_by_bloom_filter()` 也会先翻 `Ordinal Index`（页号与行号偏移的目录），只找出当前 `_row_bitmap` 真正覆盖到的幸存页，绝不为早已被淘汰的数据页白跑一趟持久化 Bloom I/O。

当上层 Join 的 Runtime Filter 送到扫描算子时，Doris 默认给了一个远端等待窗口（`runtimeFilterWaitTimeMs = 1000` 毫秒）。超时就先行开扫，晚到的过滤器只作用于剩余未读分片。抵达之后，[`runtime_filter_consumer.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/runtime_filter/runtime_filter_consumer.cpp) 与 [`scan_operator.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/operator/scan_operator.cpp) 的 `_normalize_predicate()` 会按物理形态做分流：

- 运行时 `IN` 与 `MinMax` 会归一化为 `ColumnValueRange` 和存储层谓词，直接进入读前阶段，参与 Short Key、Zone Map 以及 Parquet `RowGroup / PageIndex` 跳页。
- 运行时 `Bloom` 则转成 [`BloomFilterColumnPredicate`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/storage/predicate/bloom_filter_predicate.h)，在解码出来的 `IColumn` 上做向量化求值，同样支持字典码直筛和低效采样熔断。

到了延迟物化阶段，Doris 的 `_vec_init_lazy_materialization()` 比常见的“谓词列 + 输出列”二分法切得更细，分出了三级梯队：

1. `_predicate_ordinals` 第一顺位读取，负责跑完所有能用列原语加速的静态谓词和 Runtime Bloom。
2. `_common_expr_ordinals` 紧随其后，只为第一轮幸存的行读取复杂公共标量表达式所需的输入列。
3. `_output_ordinals` 垫底，通过 `_read_columns_by_rowids()` 精准拉取最终存活行的纯投影宽列。面对 `Struct / Array / Map` 这类半结构化列，它甚至能把谓词用到的深层子路径和最终输出的其他子路径拆开，等过滤完再按需补齐嵌套字段。

在外部湖表侧，[`vparquet_reader.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/format/parquet/vparquet_reader.cpp) 和 `vparquet_group_reader.cpp` 也串起了同样完整的链路。引擎先走 Row Group 统计与 Bloom，再用 `ColumnIndex/OffsetIndex` 算出页级 `candidate_row_ranges`（并入 Iceberg/Delta 删除向量）。进入行组后，它先读谓词列算出 `FilterMap`，借此驱动 Lazy 列跳读。落到物理字节层时，再由 `MergeRangeFileReader` 把零散的随机访问区间聚合成大块远端请求。

---

## 四、Databend：完全云原生的 Fuse Block Pruning 与自适应 `Prewhere`

StarRocks 和 Doris 都是从本地 SSD 架构一路演进到存算分离的，而 Rust 写的 Databend 从第一天起就长在对象存储上。它在近期的演进里（PR `#19982`，提交 `9431970`）干脆下线了早期自研的 `Native` 存储格式，全面收敛到基于开放 Parquet 格式的 Fuse 引擎路径。

因为每次向对象存储要元数据都要付出几十毫秒延迟，Databend 在真正开扫前专门辟出了一个异步并行裁剪阶段，并用信号量（Semaphore）严格限制并发度，源码位于 [`fuse_pruner.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/pruning/fuse_pruner.rs)。整条裁剪管线干两件事：

- 沿着 `Segment Pruner → Block Pruner → TopN Pruner` 三级流水线，利用本地缓存的 `Block Meta` 统计信息做值域推导（Domain Folding），也就是拿条件区间和块极值求交。一旦证明整块必假（`MustFalse`），或者不可能挤进 `ORDER BY ... LIMIT N` 的前 N 名，连这个 Parquet 数据块（Block）的边都不碰。
- 遇到等值或短 `InList` 点查时，再按需拉取独立的块级持久化 Bloom Index 文件做存在性否决，同时靠并发度门禁防止为了查索引反倒把 S3 请求打满。

当 Hash Join 构建端（[`local_builder.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/service/src/pipelines/processors/transforms/hash_join/runtime_filter/local_builder.rs)）发来运行时过滤器后，扫描端会在 [`runtime_filter_wait.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/operations/read/runtime_filter_wait.rs) 里按 50ms 轮询等待（同时监听取消信号）。拿到过滤器之后，Databend 对不同形态的分工切得很干净。

对于 `MinMax` 和小型 `InList`，处理入口在 [`expr_runtime_pruner.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/pruning/expr_runtime_pruner.rs)。引擎直接把它们和 Block 统计区间做折叠求值，整块跳过。有意思的是，只要运行时 `InList` 元素个数没超过阈值，它还会顺手去查持久化 Block Bloom Index，把运行时的连接键值直接接到了静态文件索引上。

对于无法直查文件索引的 `Runtime Bloom`，它则汇入 `Prewhere` 两阶段读取，代码见 [`read_state.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/operations/read/read_state.rs) 与 [`parquet_data_source_deserializer.rs`](https://github.com/databendlabs/databend/blob/17de8708fd4095e6a062b6100789b9bc351a7230/src/query/storages/fuse/src/operations/read/parquet_data_source_deserializer.rs)。引擎把静态 `Prewhere` 过滤列和 `Runtime Bloom` 探测列合并成第一批预读投影（`Preread Projection`），算完位图交集后当场评估选择率。

这一步的选择率兜底非常关键。只有淘汰率足够高时，引擎才会把位图转成 `RowSelection`（配合默认开启的 `enable_parquet_page_index`）去跳读剩余宽列。如果发现淘汰率平平，它会立刻退回整块顺序反序列化再做内存过滤，避免为了少读三五行数据，把原本的顺序大 I/O 切碎成几百个稀疏小 Seek。

---

## 五、横向能力矩阵与 Scan I/O 的真实盈亏方程

把 StarRocks、Doris 和 Databend 摆在同一张表里看，会发现三家挑的候选集数据结构不同（`SparseRange`、`Roaring Bitmap` 与 `PartInfo + RowSelection`），背后的物理经济学却高度一致：

| 对比维度 | StarRocks | Apache Doris | Databend |
| --- | --- | --- | --- |
| **读前候选行集载体** | 稀疏区间 `SparseRange`（含 `SegmentReadStateCache` 复用） | 压缩位图 `Roaring _row_bitmap` | 块级 `PartInfo` + Parquet `RowSelection` |
| **有序键与区间索引** | Short Key + Segment/Page Zone Map；Parquet PageIndex | Short Key + Zone Map；Parquet Statistics/PageIndex | Cluster Key 聚簇 + Block Stats + Parquet PageIndex |
| **持久化存在性索引** | Native Page Bloom；Parquet Row Group Bloom | Ordinal 定位幸存页后按需查 Page Bloom | 独立异步限流 Block Bloom Index |
| **Runtime MinMax / IN** | 转 `index_filter_only` 谓词动态收缩未读 Zone Map | 归一化为 `ColumnValueRange` 复用短键与区间索引 | Block 统计域折叠；短 `InList` 额外直查持久化 Bloom |
| **Runtime Bloom 生效点** | 先读 Probe 窄列（或字典词）筛 `RowId`，驱动延迟物化 | `BloomFilterColumnPredicate` 列值过滤，驱动三级延迟读取 | 并入 `Preread / Prewhere` 窄列，高淘汰率下推 `RowSelection` |
| **对象存储请求优化** | `SparseRange` 合并、`io_coalesce_adaptive_lazy_active`、Data Cache | `MergeRangeFileReader`、Segment 预取、File Cache | 信号量限流裁剪、Meta Cache、低选择率退回顺序整读 |

顺着这张表，也能理解为什么在线上调优时，不能光看 Query Profile 里写着 `RowsFiltered = 90%` 就以为扫描变快了。把存算分离下一次 Scan 的净省字节和净省耗时写成两个算式，隐性成本马上浮出水面：

$$\text{SavedBytes} \approx \text{PrunedPagesBytes} + \text{LazySkippedPayloadBytes} - \text{ExtraIndexBytes} - \text{CoalesceGapBytes}$$

$$\text{NetTimeSaved} \approx \text{SavedRemoteTransfer} + \text{SavedDecodeCPU} - \text{RFWaitTime} - \text{BloomHashCPU} - \text{ExtraSeekRTT}$$

对着这两个公式，生产环境里最常见的四类“下推了反而没快，甚至变慢”都能找到对应项：

1. **窄投影陷阱**：查询只写 `SELECT count(*) FROM t JOIN d ON t.k = d.k`，投影里除了连接键 `t.k` 没有任何宽 Payload 列。这时 Runtime Bloom 既跳不过数据页，又没有宽列可以延迟物化，省下的 I/O 字节严格为 0，还得倒贴全表算哈希的 CPU，唯一剩下的收益只是少往上层传了一些行。
2. **迟到失效（Late Arrival）**：Build 端建表太慢，拖过了扫描端的等待窗口（比如 1000ms）。等过滤器跨网送到，异步预取器早就把 80% 的数据页拉进内存了。Profile 里的 `RuntimeFilterRows` 可能看着依然漂亮，但 `RemoteBytesRead` 纹丝不动。
3. **聚簇崩坏**：写入端高频小批次乱序灌数、Compaction 又积压时，每个 Page 的 `min..max` 都横跨全月，Zone Map 和 Runtime MinMax 的命中率直接归零。反过来，如果为了微页跳读把 Page 切得太碎，又会让 Footer 和 PageIndex 膨胀，把 S3 `GET` 请求数翻上去。
4. **缓存幻觉**：做 A/B 对比时，第一遍把本地 NVMe Data Cache 跑热了，第二遍加上索引以为快了很多。如果不分清 `RemoteBytesRead`、`LocalCacheRead` 与 `IndexReadBytes`，很容易把本地缓存命中的功劳错算到谓词下推头上。

---

## 六、经典论文脉络、线上 Profile 排障清单与源码索引

三套开源内核里这些看着精巧的设计，其实是数据库系统过去二十多年四条研究脉络在云原生存储上的合流：

- **块级轻量摘要（Zone Map / SMA）**：源自 VLDB 1998 的 [《Small Materialized Aggregates: A Light Weight Index Structure for Data Warehousing》](https://www.vldb.org/conf/1998/p476.pdf)。它用极低维护成本的连续桶极值换取顺序跳读，后来演化出了标准化的 [Parquet Page Index](https://parquet.apache.org/docs/file-format/pageindex/)（物理分离值域 `ColumnIndex` 与偏移 `OffsetIndex`）、[Parquet Bloom Filter](https://github.com/apache/parquet-format/blob/master/BloomFilter.md) 与 [ORC Stripe/Row Index](https://orc.apache.org/specification/ORCv1/)。
- **列存延迟物化（Late Materialization）**：Abadi 等人在 ICDE 2007 的 [《Materialization Strategies in a Column-Oriented DBMS》](https://www.cs.umd.edu/~abadi/papers/abadiicde2007.pdf) 奠定了代价模型，核心是用位置列表（Position List）把过滤列和输出列拆开。
- **横向信息旁路（Sideways Information Passing）**：Ives 等人在 [《Sideways Information Passing for Push-Style Query Processing》](https://www.cis.upenn.edu/~zives/research/push.pdf) 提出跨算子子树传递过滤摘要，正是今天分布式 MPP Runtime Filter 的理论先声。
- **工作负载感知的多维聚簇**：正如 [《Learning Multi-Dimensional Indexes (Flood)》](https://arxiv.org/abs/1912.01668) 所指出的，单一排序键难以兼顾多维过滤。结合历史谓词频率做自动 Recluster，以及半结构化 JSON/Variant 的子列路径裁剪，正在成为云数仓压降扫描成本的新方向。

回到日常线上慢查诊断，怀疑某条 SQL 的扫描层做了无用功时，先固定冷热缓存状态，再按这五步核对 Query Profile 就够用：

1. 看物理跳读比（`TotalPages` vs `PrunedPages / FilteredBlocks`）：确认静态谓词和 Runtime MinMax/IN 有没有真正挡住物理页。如果跳读几乎为零，先查排序键聚簇度和刚写入尚未合并的 Rowset。
2. 算索引与合并税（`IndexReadBytes`、`RemoteRequests` vs `RemoteBytesRead`）：如果平均单次远端请求跌破几十 KB，说明稀疏跳读切得太碎，需要调优 Range Coalescing 合并阈值。
3. 盯过滤器时序（`RFWaitTime` 与到达时刻）：核实 Runtime Filter 是赶在开扫前就位，还是扫完大半才迟到。
4. 验延迟物化实效（`LazyReadRows` 与宽列读取字节）：确认高淘汰率条件排在了第一批谓词列执行，别让昂贵正则或低效过滤器抢跑。
5. 剥离缓存干扰（`LocalCacheHit` vs `CacheMiss`）：做任何参数或索引收益归因前，先看冷读状态下的真实远端字节减量。

最后把三套引擎扫描裁剪与延迟物化的核心源码入口整理在一起，方便按图索骥：

| 核心模块 | 所属引擎 | 关键源码路径 |
| --- | --- | --- |
| 原生 `SparseRange` 多级求交与延迟物化 | StarRocks | [`segment_iterator.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/rowset/segment_iterator.cpp) |
| Runtime Filter 区间裁剪与行级采样执行 | StarRocks | [`runtime_range_pruner.hpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/runtime_range_pruner.hpp)、[`runtime_filter_predicate.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/runtime_filter_predicate.cpp) |
| Parquet 统计/页索引评估与 Active/Lazy 自适应合并 | StarRocks | [`predicate_filter_evaluator.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/formats/parquet/predicate_filter_evaluator.h)、[`group_reader.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/formats/parquet/group_reader.cpp) |
| Roaring `_row_bitmap` 裁剪与三级延迟列读取 | Apache Doris | [`segment_iterator.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/storage/segment/segment_iterator.cpp)、[`column_reader.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/storage/segment/column_reader.cpp) |
| Runtime Filter 谓词归一化与 Parquet 合并读 | Apache Doris | [`runtime_filter_consumer.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/runtime_filter/runtime_filter_consumer.cpp)、[`scan_operator.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/operator/scan_operator.cpp)、[`vparquet_reader.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/format/parquet/vparquet_reader.cpp) |
| Fuse 异步限流块裁剪与运行时统计折叠 | Databend | [`fuse_pruner.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/pruning/fuse_pruner.rs)、[`expr_runtime_pruner.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/pruning/expr_runtime_pruner.rs) |
| Parquet `Prewhere` 自适应 `RowSelection` 与等待轮询 | Databend | [`read_state.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/operations/read/read_state.rs)、[`parquet_data_source_deserializer.rs`](https://github.com/databendlabs/databend/blob/17de8708fd4095e6a062b6100789b9bc351a7230/src/query/storages/fuse/src/operations/read/parquet_data_source_deserializer.rs)、[`runtime_filter_wait.rs`](https://github.com/databendlabs/databend/blob/ab6f27c6aaa53d31f3417bb26b3ab970d7dd0456/src/query/storages/fuse/src/operations/read/runtime_filter_wait.rs) |

---

> 源码基线：初稿基于 `StarRocks/starrocks` 提交 `0fd27fd`（2026-03-30）、`apache/doris` 提交 `5202d06`（2026-08-21）及 `databendlabs/databend` 提交 `ab6f27c`（2026-05-27）。2026-10 对照上游快照 StarRocks `f977b53`、Doris `7ac0eb2f` 与 Databend `17de870` 完成复核。两快照间的主要演进均已融入正文：Databend 在 `9431970`（PR `#19982`）下线旧版 `Native` 格式，统一到 Parquet `ReadState + RowSelection` 路径。StarRocks 拆分 `_init_scan_range_and_context()`、引入 `SegmentReadStateCache`，并将 `runtime_range_pruner.hpp` 迁至 `be/src/compute_env/`。Doris 则为倒排索引补充了 `candidate_rows` 候选位图下推。
