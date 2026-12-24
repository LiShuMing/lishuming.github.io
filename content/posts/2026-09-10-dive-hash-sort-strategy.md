---
title: "架构｜Hash 还是 Sort：优化器决策与运行时自适应"
date: 2026-09-10T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-hash-sort-strategy"
categories:
  - 数据库
tags:
  - Hash Join
  - Sort-Merge Join
  - 查询优化器
  - 执行引擎
  - CBO
  - 自适应查询执行
description: "从随机访存与顺序归并的硬件对偶性出发，结合 CockroachDB、TiDB、OceanBase、Trino 与 Apache Doris 源码及三十年论文脉络，拆解优化器与执行引擎如何在物理属性、内存悬崖、数据倾斜和运行时自适应之间做出选择。"
draft: false
toc: true
math: true
---

> 本系列第 2/3 篇 · Join 执行 · [上一篇]({{< relref "2026-08-26-dive-hash-join.md" >}}) · [下一篇]({{< relref "2026-08-24-dynamic-filter-outer-join.md" >}})

算法教科书上有一道看似没有悬念的算术题：哈希表查一次的期望复杂度是 `O(1)`，把 `N` 行数据做等值连接或分组聚合只需要 `O(N)`；而基于比较的排序至少要花 `O(N log N)`。按这个公式推下去，数据库内核干嘛不把等值连接和分组聚合全交给 Hash，还要花大精力维护 Sort-Merge Join 和 Stream Aggregate？

拿一条一亿行的真实连接查询放到现代机器上跑一遍，教科书里没写进大 `O` 的那部分现实，很快就会在两个场景里露出来。

内存宽裕、连接键又分布均匀时，Hash 确实跑得飞快。它不要求全序，只靠 `key → hash → bucket` 把相等的键聚到一块，省掉了大量键值比较。可一旦优化器把不同值个数（NDV）估小了十倍，或者数据里藏着几个占了百万行的超级热点键，Hash 表就会连撞几堵墙。探测时到处随机跳内存，很容易把末级缓存（LLC）和地址翻译快表（TLB）打穿，热点桶还会退化成长冲突链。更麻烦的是内存上限 `M`：哈希表体积逼近 `M` 时，性能不是慢慢变慢，而是发生一次剧烈的**内存溢写（Spill）相变**。原本一次过内存的探测，被迫拆成“分区写盘 → 读回重建 → 二次探测”。如果热点键是因为数值完全一样，怎么换哈希种子（Hash Seed）都切不小，递归哈希分区甚至会原地卡死。

换个角度再看 Sort。它在起步阶段确实要花 `O(N log N)` 的代价，把多列键值拼成定长字节方便快速比较（键归一化，Key Normalization），再做多路归并（k-way Merge）。但它把杂乱的随机访存改造成了连续的顺序读写：哪怕内存吃紧，外部归并排序也能按固定大小的有序顺串（Run）平稳落盘，变慢的斜率很好预测。更重要的是，排序结束后不会人走茶凉，而是会给下游留下一份能接着省钱的物理资产，叫作**有趣顺序（Interesting Ordering）**。

看一条日常报表里很常见的四步流水线：先按用户 `k` 关联订单表和行为表，再按 `k` 分组汇总，最后在每个用户的窗口内按时间 `ts` 排序算留存：

```text
路径 A（局部贪心选 Hash）：
  Scan → HashJoin(k) → HashAgg(k) → Sort(k, ts) → Window(k ORDER BY ts)
         [随机建表探测]   [再建一张哈希表]  [最后全量阻塞重排]

路径 B（前置一次顺序投资，下游连续免单）：
  OrderedScan(k, ts) → MergeJoin(k) → StreamAgg(k) → Window(k ORDER BY ts)
                       [顺序双指针归并]  [单组状态即算即吐] [直接复用已有顺序]
```

只把连接算子单独拎出来比速度，路径 A 的 `HashJoin` 多半赢过带排序负担的 `MergeJoin`。可把账算到整条流水线，情况就反过来了。如果底层存储引擎本来就按 `(k, ts)` 组织好了索引或微分区，路径 B 后面的 `MergeJoin`、`StreamAgg` 和 `Window` 全都能顺着流式扫描往下走。整条链路的峰值内存被压到“只留当前正在处理的那一个分组”，把路径 A 里的两张大哈希表和最后那次全量 `Sort` 一笔省掉。

说到底，“选 Hash 还是选 Sort”从来不是两个孤立算子的单挑，而是在**随机访存的分区能力**与**顺序归并的定序能力**之间算一笔端到端总账。下面按四个层次把这笔账拆开看：先看硬件对偶性，再对照 CockroachDB、TiDB、OceanBase、Trino 和 Apache Doris 五套源码的工程取舍。接着聊内存和倾斜怎么把胜负交叉点挪走，最后落到运行时自适应与三十年论文演进。

---

## 一、硬件与算法对偶：为什么 `O(N)` 与 `O(N log N)` 算不出真实胜负

走进真实的执行引擎，你会发现 Hash 和 Sort 甚至不是互斥的两派，而是两种可以互相嵌套的数据重组原语。**Hash 负责按键分桶（Partitioning）**，把大问题切成互不相干的小块；**Sort 负责按键定序（Ordering）**，把相同键的元组在空间上挨着排成顺串。

只要翻开支持落盘的现代算子，几乎都能看到两者的混搭。Grace Hash Join 先用 Hash 把左右输入切成几十个磁盘分区，再对能装进内存的小分区建哈希表。分布式 Merge Join 也常先靠 Hash Shuffle 把相同键发给同一个节点，再在节点里做局部排序归并。CockroachDB 的外部哈希连接（[`external_hash_joiner.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/colexec/colexecdisk/external_hash_joiner.go#L24-L55)）走得更远。它先按哈希递归落盘，一旦发现某个分区换了哈希种子还是缩不小（说明撞上了大量重复键），就把这个坏分区单独交给磁盘外排加 Merge Join 兜底。至于其他健康分区，照常走内存 Hash Join。

既然底层原语都在互相借力，评估一条等值连接路径就不能只抄大 `O` 符号。跨网络交换（Exchange）、溢写风险期望和下游顺序复用收益，全得放进同一本成本账里：

$$
C_{\text{hash\_join}} = C_{\text{build}} + C_{\text{probe}} + C_{\text{exchange}} + \mathbb{E}[C_{\text{spill}}]
$$

$$
C_{\text{merge\_join}} = C_{\text{sort}}(L) + C_{\text{sort}}(R) + C_{\text{merge}} + C_{\text{exchange}} - B_{\text{order\_reuse}}
$$

把两条管线的内存布局和外存 I/O 轨迹并排摊开，常数项和非线性拐点长在哪里就一目了然了：

![Hash 与 Sort 的内存访存及外存 I/O 执行管线对偶对比](/images/diagrams/exec-hash-vs-sort-mechanics.svg)

对照这张图，有三个常被大 `O` 复杂度遮住的物理细节值得拆开看。

首先是**访存局部性与内存放大**。Hash Join 建表时不只存键值和有效载荷（Payload），还得背上桶目录负载因子（Load Factor）、冲突链指针和内存分配器对齐开销，真实占用的字节数常常是原始列宽的几倍。一旦哈希目录超出 CPU 的 L3 缓存，每次探测都会退化成高延迟的随机 DRAM 访问。反观现代排序，早就不是教科书里逐字段调虚函数比较器的慢速快排了。它先用前缀键归一化把多列拼成定长无符号整数，直接按 `memcmp` 或寄存器比大小。再配合基数排序（Radix Sort）和 SIMD 排序网络，能把顺序带宽吃得很满。

其次是**下游属性复利（`B_order_reuse`）**。Hash 建出来的哈希表是一次性用品，连接跑完就得销毁，最多把分桶分布传给下游同键算子省掉一次 Shuffle。Sort 产出的有序性却能沿算子树一路往上传，连续免掉后面聚合、窗口或最终 `ORDER BY` 的重排账单。

最后是**首行延迟与阻塞边界**。很多人习惯说“Merge Join 是流式的，Hash Join 是阻塞的”，这个印象其实很片面。一个算子能不能边读边吐、快速响应 `LIMIT 10`，真正取决于它在吐出第一行结果前必须攒够多少状态：

| 物理算子 | 吐出首行前的必要阻塞状态 | 容易踩坑的边界条件 |
| --- | --- | --- |
| **Hash Join** | 必须完整消费完 Build 侧并建好哈希表 | Probe 侧可逐批流式穿过；但 `RIGHT` / `FULL OUTER JOIN` 若需最后扫描未匹配 Build 行，尾阶段仍会停顿 |
| **Merge Join** | 左右两侧输入必须已按连接键有序到达 | 若上游挂着全量 `Sort`，整条链路照样被阻塞；且遇到多对多重复键组时需在内存或磁盘缓冲右侧匹配段 |
| **Hash Aggregate** | 通常需攒齐全部输入以维护完整分组表 | 局部预聚合（Streaming Pre-Aggregation）遇到高基数键无法有效减量时，可直接退化为透传以止损 |
| **Stream Aggregate** | 输入已按分组键连续聚集，仅保留当前单组状态 | 内存占用极小且一结组就向下游吐行，但强依赖上游提供严格分组序 |
| **Sort 家族** | 传统全排需读完全部输入才能吐出最小行 | 若带 `LIMIT K`（Top-N 堆）、或上游已有前缀序（Prefix / Incremental Sort），启动延迟与内存都会骤降 |

正因为首行耗时、峰值内存和总吞吐的权重随场景变化很大，交互式点查（`LIMIT 10`）和夜间全量宽表 ETL 面对同一组统计信息，完全可能选出相反的赢家。

---

## 二、优化器的三维棋盘：算法、数据分布与有趣顺序

跳出单个算子，走进分布式或并行数据库的代价优化器（CBO），问题维度又多了一层。优化器从来不会孤立地问“这步用 Hash 还是 Merge”，而是在**本地算法、数据分布（Distribution）与排序属性（Ordering）**张成的三维空间里联合选型：

```text
JoinCandidate {
    algorithm:    HASH | MERGE | LOOKUP | NESTED_LOOP
    build_side:   LEFT | RIGHT | NONE
    distribution: COLOCATED | BROADCAST | HASH_SHUFFLE | RANGE_SHUFFLE
    ordering:     required / provided sort prefix & collation
    runtime_mode: IN_MEMORY | SPILLABLE | ADAPTIVE
}
```

为什么要把这几个维度绑在一起搜？举个具体的数字例子：拿一张 50 MiB 的维表关联一张 500 GiB 的事实表。如果选广播哈希连接（Broadcast Hash Join），事实表一行都不用过网卡，每个工作节点在本地建一张 50 MiB 小哈希表就能流式扫完。要是换成重分区连接（Partitioned Hash Join 或分布式 Merge Join），500 GiB 事实表就得全量序列化塞进网络做 Shuffle。省掉这次全表网络交换赚回来的时间，比你在哈希探测循环里抠掉十条 CPU 指令大出几个数量级。反过来，如果 Build 侧涨到 20 GiB，继续往 32 个节点广播，集群总内存就会平白放大 32 倍，直接把节点打进 OOM。

当然，在放进代价公式打分之前，优化器得先过一道**语义准入筛子**，把根本算不对结果的非法组合踢出局：

1. **相等性与排序规则语义**：先看连接条件里有没有 `NULL`-safe 等值（`<=>` 或 `IS NOT DISTINCT FROM`），再看左右字符串列的字符集排序规则（Collation）是否一致。一旦排序器的大小写或口音折叠规则跟等值判定对不上，Merge Join 按字典序归并就会漏掉匹配行。
2. **连接方向与复制合法性**：假设做 `A RIGHT JOIN B`，且引擎固定拿右侧 `B` 建哈希表，这时**绝不能把 `B` 广播复制到多台机器上**。因为每台机器只拿着左表 `A` 的一部分分片，某行 `b` 在节点 1 没配上对，不代表它在节点 2 也没配上对；如果各节点各自吐出“未匹配的右表行”，结果里就会多出一堆重复行。

跨过语义准入后，优化器怎么算清前文说的“跨算子复利”？这套账本在 Cascades / Volcano 框架的 Memo 搜索器里落了地，核心做法是按物理属性分开记账。关于 Memo 搜索与属性传递的细节，可看[《深入 Calcite VolcanoPlanner：Cost 账本、两种 RuleDriver 与 Trait Enforcement》]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}})。Memo 组里的每个等价逻辑表达式，不只记“不要求顺序时的最便宜计划”，还会按上层要的物理属性（Required Property）各算一笔账。Sort 和 Exchange 充当**属性强制器（Enforcer）**，花钱造出顺序或分区。Merge Join 和 Stream Aggregate 则是**属性消费者**，把这份投资兑现成更低的算子成本。把 `Ordering` 和 `Distribution` 留在 Memo 状态签名里，局部略贵但全局更省的有序流水线，才不会被贪心剪枝提前杀掉。

---

## 三、五套工业引擎的工程分野：把复杂度预算花在哪里？

棋盘虽然是同一张，但翻开五套主流开源数据库的源码，会看到两条分得很开的工程路线。**CockroachDB、TiDB 和 OceanBase** 把 Ordering 属性和 Merge/Stream 算子完整放进了优化器竞争。**Trino 和 Apache Doris** 这类向量化 MPP 引擎则走了另一条路。它们在通用等值连接里干脆不生成 Sort-Merge Join，把工程预算集中投在分布选型、Runtime Filter 和分区化 Hash Spill 上。

### 3.1 全路径竞争派：CockroachDB、TiDB 与 OceanBase

先看 **CockroachDB**（基线 `8812064`）。它的探索规则 [`GenerateMergeJoins`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/xform/rules/join.opt#L253-L258) 很克制，不会见到等值连接就塞一个双侧全排的 Merge Join，而是只盯着输入端能提供的有趣顺序（Interesting Ordering）派生候选。到了代价估算器 [`coster.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/xform/coster.go#L1062-L1136) 里，两条路径的开销差异写得很直白：

```go
// Hash Join：右侧固定作为 Build 侧写入哈希表，赋予更高的 CPU 系数并叠加行缓冲开销
cost := memo.Cost{C: (1.25*leftRowCount + 1.75*rightRowCount) * cpuCostFactor}
cost.Add(c.rowBufferCost(rightRowCount))

// Merge Join：向量化流水线下左侧近似流式读取，右侧可能因重复键组产生局部缓冲
cost := memo.Cost{C: (0.9*leftRowCount + 1.1*rightRowCount) * cpuCostFactor}
```

看这段代码上方，我注意到一个挺隐蔽的细节：当连接是 `Semi` 或 `Anti` 且 `leftRowCount < rightRowCount` 时，计价函数会悄悄把左右行数对调。为什么？因为 CockroachDB 执行器固定拿右表建哈希表，计划构建器（`execbuilder`）落地时会把小表换到右边，可优化器代数里偏偏没有 `Right Semi/Anti Join` 节点。如果计价函数不提前模拟这次换边，优化器就会以为大表进了哈希表，把好计划算反。至于执行兜底，前文提到的 [`external_hash_joiner.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/colexec/colexecdisk/external_hash_joiner.go#L83-L138) 做到了分区级隔离：正常分区照走 Grace Hash，唯独递归哈希切不开的倾斜分区才单独起外排转 Merge Join，不连累整条查询重跑。

再看 **TiDB**（基线 `fe7ae36`），它同样把顺序准入卡得很细。在 [`physical_merge_join.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_merge_join.go#L49-L124) 与属性推导逻辑（[`L425-L453`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_merge_join.go#L425-L453)）里，优化器会逐项检查连接键有没有命中子节点排序前缀、`ENUM/SET` 和字符集规则是否兼容，以及是否包含暂不支持的 `NULL-safe` 比较。[`physical_stream_agg.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_stream_agg.go#L39-L155) 也把两类候选分得很清：一类顺路消费子节点已有顺序，另一类主动要求子节点补排分组键。最后统一在 [`plan_cost_ver2.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/plan_cost_ver2.go#L737-L820) 里综合行宽、键数、内存和并发因子计价。

到了执行层，TiDB 的 [`hash_join_v2.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/executor/join/hash_join_v2.go#L654-L767) 没有切去排序，而是把分区落盘与恢复（[`L1103-L1164`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/executor/join/hash_join_v2.go#L1103-L1164)）做得很扎实。它先向 `MemTracker` 注册 `spillAction` 回调，内存吃紧时把选定分区刷盘，并让探测端对应分区的行跟着落盘，随后从 `spillHelper.stack` 栈里逐个弹出分区重建探测。让我印象最深的是终止条件 `initMaxSpillRound`：它按 `log(1024) / log(partitionNumber)` 算最大递归轮数，相当于**锁死累计分区总数不超过 1,024**。因为真正拖垮磁盘随机 I/O 和文件句柄的，是裂变出来的总分区个数，而不是抽象的递归深度。

**OceanBase**（基线 `ae69064`）则把白盒代价模型拆到了很细的粒度。翻开 [`ob_opt_est_cost_model.cpp`](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L285-L430)，`cost_hashjoin` 逐项累加 Build 物化、哈希计算、桶插入、Probe 哈希、查表、Join Filter 构建与过滤、残余谓词和输出成本。旁边的 `cost_mergejoin` 和分组聚合成本（[`L1125-L1187`](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L1125-L1187)）也各自独立建模。最有意思的是排序计价入口 [`cost_sort`](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L510-L576)，里面排了严格按顺序匹配的六路分支：

1. `is_local_merge_sort_`（局部归并排序）
2. `prefix_pos_ > 0`（利用已有前缀的增量排序 Prefix Sort）
3. `part_cnt_ > 0 && topn_ >= 0`（窗口分区内 Top-N）
4. `topn_ >= 0`（全局 Top-N 堆排序）
5. `part_cnt_ > 0`（分区排序）
6. `Normal Sort`（兜底全量外排）

为什么要分得这么细？设想一下，如果优化器图省事，把所有 `Sort` 都按全量 `N log N` 算账，那么只需维护小顶堆的 `Top-N`，或者只需在相同前缀组内微调的 `Prefix Sort`，成本都会被严重高估。前置排序一旦被高估，下游一整串靠顺序吃饭的 `Merge Join` 和 `Stream Group` 也会被连带淘汰。

### 3.2 收缩搜索空间派：Trino 与 Apache Doris

切到 **Trino**（基线 `68dae09`）和 **Apache Doris**（基线 `5202d06`），画风一下就变了：通用连接规则里根本找不到 Sort-Merge Join。这当然不是漏写了算法，而是很现实的工程取舍。少养一套连接与外排融合内核，就能把省下的复杂度集中投进分布式 Shuffle 选型、动态过滤（Dynamic/Runtime Filter）和向量化哈希表特化里。

先看 Trino 的 [`DetermineJoinDistributionType.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/sql/planner/iterative/rule/DetermineJoinDistributionType.java#L80-L169)，核心决策是“谁做 Build 侧”乘以“`REPLICATED`（广播）还是 `PARTITIONED`（重分区）”。代码先用 `mustPartition` 封死 `RIGHT` / `FULL` 连接的广播选项，避开前面提过的右表重复输出。等统计信息缺失、只能退回 `getSizeBasedJoin` 靠已知字节数做判断时，它设了一个耐人寻味的阈值 `SIZE_DIFFERENCE_THRESHOLD = 8`。因为残缺统计可能漏算上游过滤或聚合的缩减率，**只有一侧比另一侧小足足 8 倍、误差再大也不大可能颠倒大小时，才敢动手翻转 Build 侧**。

到了本地物理规划阶段（[`LocalExecutionPlanner.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/sql/planner/LocalExecutionPlanner.java#L2869-L2983) 与 [`SpillingJoinProcessor.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/operator/join/spilling/SpillingJoinProcessor.java#L47-L155)），Trino 的落盘条件也卡得很严。除了看会话开关，还必须满足 `!buildOuter` 且并发度固定（`getDriverInstanceCount` 存在）。原因很实际：一旦 Build 侧要追踪外连接的未匹配标志位，跨轮次落盘恢复很容易把状态搞乱。

Doris 的 Nereids 优化器也是类似的思路。它把重心放在连接次序、四种分布方式（Colocate / Bucket Shuffle / Broadcast / Shuffle）和 Runtime Filter 的过滤穿透力上。翻看 [`CostModel.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/cost/CostModel.java#L257-L444) 的 `visitPhysicalHashJoin`，会看到几行很务实的“微扰破平局”逻辑：

- 当左右估计行数打平且统计不可信时，比较连接图连通度 `computeConnectivity`，给较弱一侧加上 `leftRowCount += 1`；
- 若连通度也相同，再比元组字节宽度，给把宽行放进 Build 侧的方案加上 `leftRowCount += 1e-3`；
- 若单表 Build 侧能产出高效的 Runtime Filter，则直接从 `leftRowCount` 里扣掉一笔 `bonus`，诱导优化器优先拼出能尽早裁剪大表的连接次序。

Doris 没去假装把连通度或行宽换算成精确的纳秒数，而是用 `1` 和 `1e-3` 的数量级差直接编码优先级。既然优化器最终只看谁排前面，诚实地管住相对次序，往往比捏造虚假的绝对耗时更靠谱。

在后端执行器 [`pipeline_fragment_context.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/pipeline/pipeline_fragment_context.cpp#L1761-L1810) 里，只有非广播且允许落盘的连接才会建 `PartitionedHashJoinProbeOperatorX` / `SinkOperatorX`。至于 Broadcast Join，既然每个实例都要持有一份完整右表，切分区落盘省不下多少内存，Doris 干脆用 `enable_share_hash_table_for_broadcast_join` 让同节点多实例共享同一张内存哈希表。

把五套系统的取舍摆在同一张表里，两派的得失非常直观：

| 数据库系统 | 优化期主博弈空间 | 重点追踪的物理属性 | 执行期兜底武器 | 架构取舍的代价 |
| --- | --- | --- | --- | --- |
| **CockroachDB** | Hash / Merge / Lookup 全面竞争 | `Ordering` 深入 Memo 状态 | Grace Hash + 坏分区转外排 Merge | 经验成本系数仍需随算子演进调校 |
| **TiDB** | Hash / Merge / Index 连接；Hash / Stream 聚合 | `Ordering` 前缀与字符集准入 | `HashJoinV2` 分区落盘（1,024 分区封顶） | 优化期对潜在落盘轮数的预判仍较粗略 |
| **OceanBase** | 细粒度拆解 Join / 六种 Sort / Group 成本 | `Ordering` 与 `Distribution` 并重 | 自适应工作区（Work Area）与外存执行 | 白盒公式分支繁多，跨硬件校准门槛高 |
| **Trino** | 左右翻转 × `REPLICATED` / `PARTITIONED` | `Distribution` 与外连接合法性 | 分区化 `SpillingJoinProcessor`（禁 `buildOuter`） | 放弃双侧有序直连红利与排序内存稳定性 |
| **Apache Doris** | 连接次序 + 四种分布 + Runtime Filter | `Distribution` 与过滤连通度 | 分区 Hash Spill + 广播共享哈希表 | 排序算子独立服务语义，较少参与连接属性接力 |

---

## 四、移动的交叉点：内存相变、数据倾斜与成本账本的盲区

看了五套系统的实现，自然会浮出一个问题：为什么实验室里调得挺准的成本系数，一上生产还是经常选错？原因在于 Hash 和 Sort 的胜负交叉点（Crossover）根本不是死定在“几百万行”的一个点，而是一张跟着**真实内存字节、键分布偏斜度和运行时配额**上下晃动的曲面。

### 4.1 内存悬崖与长尾倾斜：平均值掩盖了什么

第一个容易把只看行数（Cardinality）的优化器带进沟里的变量，是**哈希表的真实内存体积**：

```text
hash_table_bytes ≈ directory_bytes(load_factor)
                 + distinct_key_bytes
                 + payload_rows × payload_width
                 + duplicate_chain_or_adjacency_bytes
                 + allocator_and_alignment_overhead
```

哪怕两个子计划输出的 `build_rows` 完全相同，512 字节宽的变长字符串行和 8 字节定长整数行，内存开销也会差出几十倍。低基数（低 NDV）在分组聚合里能把状态压得很小，可放到必须保留全部匹配行载荷的 Hash Join 里，成千上万条同键记录照样得全塞进内存，挂成冲突链或邻接数组。

一旦 `hash_table_bytes` 顶穿算子分到的有效内存预算 `M`，代价曲线就会陡然拐弯。在 `bytes < M` 时还是微秒级纯内存流水，越过 `bytes ≈ M` 这条线，立刻就要付整轮磁盘读写（`partition → write → read → rebuild → reprobe`）。更现实的是，在高并发共享集群里，单条查询能分到的 `M` 本身就在随邻居负载波动。编译期写死一个常数内存假设，只要落到水位线附近就很容易踩空。

第二个隐形变量是**数据倾斜（Data Skew）与网络搬运**。分布式 Stage 什么时候算跑完，不取决于平均每个分区有多少行，而取决于最慢的那个热点桶：

$$
T_{\text{stage}} \approx \max_{1 \le i \le p} T(\text{partition}_i) + T_{\text{coordination}}
$$

只记总行数和总 NDV 的统计直方图，看不到藏在长尾里的重尾热点键（Heavy Hitters）。同样是 1 亿行、100 万个不同键，均匀分布时各分区都很轻快。可要是某个默认空值或爆款商品独占了 3,000 万行，Hash Shuffle 会把这 3,000 万行全砸到同一个下游节点上，触发单点落盘；要是遇上多对多连接（`n:m`），输出行数还会急剧膨胀。

相比之下，基于采样的范围切分（Range Partitioning）与归并虽然多一步边界探测，却能更直观地看清值域跨度，把热点区间拆开。硬件演进也在不停改写两条路径的斜率。AVX-512 宽向量拉高了基数排序的速度，NUMA 跨插槽访存惩罚放大了随机跳跃的成本，CXL 远端内存池则引入了新的延迟分层。关于这些硬件边界的变化，可参考[《从芯片到数据中心：2026 AI Infra 与现代系统技术雷达》]({{< relref "2026-09-10-system-ai-infra-hardware-distributed-systems.md" >}})。

### 4.2 成本向量的折叠时机与风险定价

既然决定交叉点的变量这么多，现有数据库的 `Cost` 数据结构接得住吗？翻完前面几个引擎的 `Cost` 定义，我发现它们真正的分歧并不在于“要不要算 CPU、内存和网络分项”，而在于**分项在哪一步被拍扁成一个标量浮点数**：

- **Doris（构造即折叠）**：[`Cost.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/cost/Cost.java#L31-L52) 虽然存了 `cpuCost`、`memoryCost`、`networkCost` 三个字段，但在构造函数里就立刻乘上会话权重，加总成单一 `cost` 标量送去 Memo 淘汰。
- **Trino（延迟到比较器折叠）**：[`LocalCostEstimate.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/cost/LocalCostEstimate.java#L33-L35) 把三维分项一路保留到 [`CostComparator.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/cost/CostComparator.java#L54-L71) 的 `compare` 方法，先用 `checkArgument` 拒绝拿带未知维度的残缺成本瞎比，最后才加权求和。源码里还留着一行很有意思的 `TODO`：
  ```java
  // TODO when one left.getMaxMemory() and right.getMaxMemory() exceeds query memory limit
  //      * configurable safety margin, choose the plan with lower memory usage
  ```
  这行注释直接点破了线性加权和的软肋：一个 CPU 很便宜但内存超限的 Hash 计划，加权总分仍可能压过稳健方案，跑起来却会落盘甚至 OOM。正因为 Trino 把分项留到了比较前一刻，它才看得到 `maxMemory` 下手拦截。
- **TiDB（标量比大小，旁路留账本）**：[`cost_misc.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/util/costusage/cost_misc.go#L49-L68) 里的 `CostVer2` 用单一 `float64` 参与竞选，同时旁挂一个 `CostTrace` 记下各因子明细与可读公式（如 `hashmem(rows*size*factor)`），方便 `EXPLAIN ANALYZE` 排障和离线校准。
- **CockroachDB（位掩码字典序优先）**：[`memo/cost.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/memo/cost.go#L17-L58) 在浮点数 `C` 上面垫了一个 `uint8` 的 `Penalties` 位掩码（涵盖强制 Hint、全表扫描惩罚、无界基数惩罚等）。`Less` 先比掩码高低，同级之内再用 `ulpTolerance = 1000`（相对浮点精度容差）比大小，避免给危险计划硬塞 `1e100` 魔数导致浮点溢出或精度丢失。

就算把这几套设计里最精细的部分拼到一起，离理想的风险感知决策仍缺四块拼图：**预期溢写字节与轮数（`expected_spill_bytes / rounds`）、首行启动耗时（`startup_ns`）、下游属性变现净值，以及基数估计本身的置信度（`confidence`）**。

近两年优化器研究正好集中在补这几块短板：

- **给不确定性定风险价**：PVLDB 2024 的 **[PARQO](https://www.vldb.org/pvldb/vol17/p4627-xiu.pdf)** 不再把基数点估计当成真值，而是引入选择率误差分布，按候选计划 `p` 在不同真实状态 `s` 下的期望后悔惩罚（Expected Penalty）与尾部风险来选型：
  $$
  \operatorname{RiskAwareScore}(p) = \mathbb{E}_s[\operatorname{Cost}(p, s)] + \lambda \cdot \operatorname{TailRisk}\!\left(\operatorname{Cost}(p, s) - \min_q \operatorname{Cost}(q, s)\right)
  $$
  先用敏感性分析锁定两三个关键变量（比如 `build_bytes` 和可用内存之比），就能提前认出“估准了快 15%、一旦估低两倍落盘就慢 10 倍”的脆弱 Hash 计划。在延迟敏感场景下，系统可以主动换到退化更平缓的路径。
- **盯住成对排序与后悔率，而非绝对秒数**：PVLDB 2023 的 **[Lero](https://www.vldb.org/pvldb/vol16/p1466-zhu.pdf)** 指出一个常被忽视的度量误区。哪怕模型预测耗时的平均百分比误差（MAPE）很低，只要在 Hash 和 Sort 交叉点附近把冠亚军排反，选出来的照样是烂计划。反过来，只要成对排序准确率（Pairwise Accuracy）够高、最坏后悔比 \(\operatorname{Regret} = \frac{T(\text{chosen})}{T(\text{best})}\) 受控，绝对数值差十倍也无关紧要。

---

## 五、运行时自适应：在状态边界上安全换挡

就算优化器用上了风险模型，遇上带复杂 UDF 或多表相关过滤的陌生 SQL，编译期还是可能看走眼。这时球传到了执行引擎脚下：**跑了一半发现不对劲，还能不能反悔？**

答案是能，但绝不能鲁莽地把建了一半的哈希表扔掉重排。流式管道里随便重启算子，不只白烧掉已付出的 CPU 和 I/O，更会埋下正确性事故。如果上游已经往客户端吐过一部分结果，或者算子正记着 `LEFT/RIGHT/ANTI JOIN` 的“某行是否匹配过”标记位，中途硬切很快就会造成重复行或丢行。

所以工业界落地的运行时自适应，都守着**三条天然的状态隔离边界（Adaptive Barriers）**：

1. **算子内部的独立分区与微批边界**：这是粒度最细、止损最准的一道防线。不管是连接算子撞上内存配额，还是局部预聚合遇上高基数输入导致缩减率大幅下滑，执行器都只在干净的状态隔离点上换挡。前面看过的 CockroachDB `ExternalHashJoiner` 敢在运行中从 Hash 切去 Sort-Merge，前提就是首轮哈希落盘已经把左右输入按键隔离成了互不相干的分区对（Partition Pair）：

![CBO 编译期选型与运行时状态边界自适应降级](/images/diagrams/exec-hash-sort-adaptive-fallback.svg)

留意这里的触发条件：不是简单看“内存够不够”，而是看**“继续哈希递归已经缩不小分区了”**。而且切换范围被关在还没输出任何结果的单个坏分区里，外连接标记和已完成分区都不受影响。流式预聚合（Streaming Pre-Aggregation）用的是同一套思路。它先在 L1/L2 缓存大小的微型哈希表里攒批聚合，一旦发现分组消减率（Reduction Ratio）低于阈值，就把当前批次刷向下游。随后算子直接切为无状态透传，不在高基数输入上硬撑一张注定溢出的大表。

2. **跨阶段（Stage / Shuffle）物化边界**：在 Spark AQE、Flink Adaptive Batch 或 Trino 容错执行模式下（详见姊妹篇[《查询并行度的三次决策：从初始分区到 AQE 与历史反馈》]({{< relref "2026-09-12-dive-dop.md" >}})），上游 Shuffle 写盘结束那一刻，真实的分区字节分布、最大桶体积和行数全清楚了，下游消费算子还没启动。趁这个空档把原定的 Shuffle Hash / Sort-Merge Join 改成 Broadcast Hash Join，或者把倾斜热点桶拆成多段并行处理，既零浪费地复用了物化结果，又避开了算子半途变轨的状态难题。

3. **跨执行的查询画像边界**：对于每天反复跑同一模板的报表或微服务 SQL，执行器可以把运行期攒下的遥测记下来，包括真实 `build_bytes`、最大桶频率、落盘轮数（`spill_rounds`）、外排归并趟数，以及下游到底有没有用上排序属性。把这些指标和“规范化子计划签名 + 数据快照代际 + 硬件规格”绑在一起，下次编译时就能直接把优化器拉回正轨。

再往下看一层，算法自适应底下其实还压着**资源自适应**。如果同一台机器上并发跑四条查询，每个算子都死抱着编译期分到的静态内存配额，就会出现很拧巴的局面：左边查询只差 50 MiB 内存就能躲开整轮落盘，右边查询却占着 2 GiB 空闲配额在等网络。CIDR 2025 的 **[Paged Memory Management](https://www.vldb.org/cidrdb/papers/2025/p2-otaki.pdf)** 把 Sort、Hash Table 和 Aggregate 的工作区统一收进页式内存池。调度器可以按边际收益在算子间动态腾挪内存，甚至做轻量级查询上下文切换。可用内存 `M` 能按需伸缩之后，不少卡在溢写边缘的 Hash 算子根本走不到落盘那一步。

---

## 六、三十年学术脉络与实验验证标尺

顺着过去三十多年的数据库顶会论文一路串下来，能清楚看到学术界对“Hash 还是 Sort”的追问，早就走出了“谁是宇宙第一”的早期争论，演进了四代问题意识：

- **第一代：外存 I/O 模型与参数化规划（1990s）**。Graefe 在 1993 年的经典综述 [《Query Evaluation Techniques for Large Databases》](https://doi.org/10.1145/152610.152611) 确立了沿用至今的对偶定理：外部归并排序的顺串生成与多路合并，和哈希连接的分区裂变与逐桶探测在数学上同构，内存与输入之比决定读写趟数。同期 Ioannidis 等人的 [参数化查询优化（PQO，1992）](https://www.vldb.org/dblp/db/conf/vldb/IoannidisNSS92.html) 指出缓冲池大小在编译期未知，应当预备覆盖不同参数区间的计划集；Kabra 与 DeWitt 的 [执行期重优化（1998）](https://www.vldb.org/dblp/db/conf/sigmod/KabraD98.html) 则开了在物化点收集统计、修正后续计划的先河。
- **第二代：多核 SIMD 与内存墙之争（2009–2013）**。大内存普及后，瓶颈从磁盘磁头挪到了 CPU 缓存行和寄存器宽度。2009 年 Kim 等人在 [《Sort vs. Hash Revisited》](https://www.vldb.org/pvldb/vol2/vldb09-257.pdf) 里提出，更宽的 SIMD 向量会帮 Sort-Merge 反超。2013 年 Balkesen 等人在 [《Multi-Core, Main-Memory Joins》](https://www.vldb.org/pvldb/vol7/p85-balkesen.pdf) 里在同一硬件上把两派都压到极限，测出多趟基数分区哈希（Radix Hash Join）在多数规模下仍领先，Sort-Merge 只在超大数据集上逼近。这场论战留下的核心共识是：**微架构常数（TLB 页大小、NUMA 拓扑、SIMD 宽度）会实打实地挪动交叉点**。
- **第三代：走出孤立微基准，算全链路真账（2021）**。微基准冠军放进完整 SQL 引擎里还是冠军吗？2021 年慕尼黑工业大学团队在 Umbra 引擎里做了著名的对照实验 [《To Partition, or Not to Partition, That is the Join Question in a Real System》](https://db.in.tum.de/~bandle/papers/bandle-partitionVsNonPartition.pdf)。单算子窄列测试里很能打的 Radix Partitioned Join，放进完整 TPC-H 流水线后频频吃亏。原因在于提前做多趟物理分区，逼着 CPU 把所有输入元组（包括探测时根本连不上、本该被 Bloom Filter 提前筛掉的废数据，以及宽载荷列）反复搬运物化了好几遍；反倒是不预分区的哈希连接配合过滤穿透，在全链路上更稳。
- **第四代：数据结构自免疫、运行时采样与异构内存（2024–2026）**。近三年研究重心明显沉到了压低最坏情况退化上。DaMoN 2024 的 **[Unchained Hash Table](https://db.in.tum.de/~birler/papers/hashtable.pdf)** 用分区构建、连续邻接数组、流水化探测加 Bloom Filter，同时照顾主外键快路径和高重复键倾斜；CIDR 2024 的 **[Perfect Hashing](https://www.vldb.org/cidrdb/2024/is-perfect-hashing-practical-for-olap-systems.html)** 评估了完美哈希在 OLAP 密集查表里的构建与探测平衡；CIDR 2025 的 **[Adaptive Factorization](https://www.vldb.org/cidrdb/papers/2025/p21-gro.pdf)** 趁着 Hash Build 顺手建轻量级度数草图（Sketch），运行时动态决定要不要开因子化压缩以躲避多对多展开爆炸（详见[《深入 Hash Join：从内存哈希表到分区 Spill》]({{< relref "2026-08-26-dive-hash-join.md" >}})及 [Spark 附录]({{< relref "2026-08-26-dive-hash-join.md" >}}#spark-hash-join)）；CIDR 2026 的 **[Hash Joins Meet CXL](https://www.vldb.org/cidrdb/2026/hash-joins-meet-cxl-a-fresh-look.html)** 则发现，在 DRAM + CXL 分层内存上，把数据全搬回本地 DRAM 未必划算，按访问热度部分迁移才能吃满双侧带宽。

把这五套源码和三十年的实验教训压成日常排查标尺，动手改优化器规则或跑评测前，先拿下面五条常见误区对一对：

| 似是而非的经验口诀 | 真实物理机制下的翻车现场 | 正确的验证与设计姿势 |
| --- | --- | --- |
| **“Hash 是 `O(N)`，闭眼无脑选 Hash”** | 撞上宽行内存放大、Build/Probe 估反或重尾热点键时，随机访存失速叠加多轮落盘，延迟很快劣化十倍 | 联合考察 `build_bytes / M` 水位、Top-K 频率与外连接语义，测绘多维交叉曲面而非单条曲线 |
| **“Merge Join 流式低内存，不怕 OOM”** | 若输入原本无序，前置全量 `Sort` 既阻塞又照样外排；且右侧遇到百万级同键组仍需缓冲回退 | 把上游 `Enforcer` 排序费和下游顺序复用红利绑成整棵子树一起算账 |
| **“算子支持 Spill 就绝不会挂”** | 外连接未匹配追踪可能直接禁掉 Spill（如 Trino），且最小工作页缓冲、1,024 分区句柄与并发磁盘争抢仍有硬底线 | 在 `M / input_bytes` 为 `0.1 / 0.25 / 0.5 / 1.0` 多档压力下实测落盘轮数与尾延迟 |
| **“只要把 Cost 耗时拟合准了就行”** | 绝对误差再小，只要交叉点附近冠亚军排反照样选烂计划；且线上日志只录了当选计划，缺失备选反事实样本 | 在相同快照与配额下强制固定 Hash / Merge / Broadcast 跑反事实对照，盯紧 Pairwise 排序率与 P99 Regret |
| **“内核塞进的算法越多越先进”** | 每多一套算子，规则枚举、属性传递、Spill 测试矩阵和校准面就翻一倍（对比 Trino/Doris 的精简路线） | 只有当新算法能稳稳覆盖现有路径搞不定的盲区（如已有序流或极端倾斜兜底）时才值得入列 |

回到最初的问题，现代查询引擎早就不再指望优化器在编译那几毫秒里扮演全知先知。稳健的架构通常会把责任拆成三层：优化器算清跨算子的物理属性复利与风险边界，哈希表和排序内核各自压低最坏情况的退化幅度，执行期再在分区、Stage 和历史反馈三道关卡上留好退路。即便统计信息偶尔失真，查询也能稳稳跑过终点。

---

## 参考资料与源码基线

> **源码基线说明**：文中五个开源系统的实现细节与行号均固定在以下阅读快照：CockroachDB `8812064`、TiDB `fe7ae36`、OceanBase `ae69064`、Trino `68dae09`、Apache Doris `5202d06`。

### 源码入口索引

- **CockroachDB (`8812064`)**：[Join 探索规则 `join.opt`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/xform/rules/join.opt#L253-L258) · [Hash/Merge Join 成本 `coster.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/xform/coster.go#L1062-L1136) · [外部 Hash Join 与 Sort-Merge 降级 `external_hash_joiner.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/colexec/colexecdisk/external_hash_joiner.go#L24-L138) · [`memo.Cost` 与分层比较函数 `cost.go`](https://github.com/cockroachdb/cockroach/blob/8812064a015d2faf99d3fc7e15880f94042954b0/pkg/sql/opt/memo/cost.go#L17-L58)
- **TiDB (`fe7ae36`)**：[`PhysicalMergeJoin` 候选生成](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_merge_join.go#L49-L124) 与 [子节点属性推导](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_merge_join.go#L425-L453) · [`PhysicalStreamAgg` 候选生成](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/operator/physicalop/physical_stream_agg.go#L39-L155) · [Cost Model V2 `plan_cost_ver2.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/core/plan_cost_ver2.go#L737-L820) · [`CostTrace` 结构 `cost_misc.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/planner/util/costusage/cost_misc.go#L49-L68) · [`HashJoinV2` 分区 Spill 与恢复 `hash_join_v2.go`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/executor/join/hash_join_v2.go#L654-L767)（恢复循环见 [`L1103-L1164`](https://github.com/pingcap/tidb/blob/fe7ae3611c83bdf64c911d496ec0509ef63cb27a/pkg/executor/join/hash_join_v2.go#L1103-L1164)）
- **OceanBase (`ae69064`)**：[Merge/Hash Join 成本模型 `ob_opt_est_cost_model.cpp`](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L285-L430) · [六类 Sort 计价分支](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L510-L576) · [Merge/Hash Group 聚合成本](https://github.com/oceanbase/oceanbase/blob/ae69064f9b3f9424997a92934978a14ad5e097ce/src/sql/optimizer/ob_opt_est_cost_model.cpp#L1125-L1187)
- **Trino (`68dae09`)**：[连接分布选择 `DetermineJoinDistributionType.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/sql/planner/iterative/rule/DetermineJoinDistributionType.java#L80-L169) · [三维成本 `LocalCostEstimate.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/cost/LocalCostEstimate.java#L33-L35) 与 [比较折叠 `CostComparator.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/cost/CostComparator.java#L54-L71) · [本地物理规划 `LocalExecutionPlanner.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/sql/planner/LocalExecutionPlanner.java#L2869-L2983) 与 [`SpillingJoinProcessor.java`](https://github.com/trinodb/trino/blob/68dae096719f5ac7a14d5a5cbcbfa1b247c0620c/core/trino-main/src/main/java/io/trino/operator/join/spilling/SpillingJoinProcessor.java#L47-L155)
- **Apache Doris (`5202d06`)**：[Nereids 排序与哈希连接计价 `CostModel.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/cost/CostModel.java#L257-L444) · [构造折叠 `Cost.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/cost/Cost.java#L31-L52) · [分区化 Hash Join Spill 管线 `pipeline_fragment_context.cpp`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/be/src/exec/pipeline/pipeline_fragment_context.cpp#L1761-L1810)

### 参考文献

1. Yannis E. Ioannidis et al., *Parametric Query Optimization*, [VLDB 1992](https://www.vldb.org/dblp/db/conf/vldb/IoannidisNSS92.html).
2. Goetz Graefe, *Query Evaluation Techniques for Large Databases*, [ACM Computing Surveys 1993](https://doi.org/10.1145/152610.152611).
3. Navin Kabra, David J. DeWitt, *Efficient Mid-Query Re-Optimization of Sub-Optimal Query Execution Plans*, [SIGMOD 1998](https://www.vldb.org/dblp/db/conf/sigmod/KabraD98.html).
4. Changkyu Kim et al., *Sort vs. Hash Revisited: Fast Join Implementation on Modern Multi-Core CPUs*, [PVLDB 2009](https://www.vldb.org/pvldb/vol2/vldb09-257.pdf).
5. Cagri Balkesen et al., *Multi-Core, Main-Memory Joins: Sort vs. Hash Revisited*, [PVLDB 2013](https://www.vldb.org/pvldb/vol7/p85-balkesen.pdf).
6. Maximilian Bandle, Jana Giceva, Thomas Neumann, *To Partition, or Not to Partition, That is the Join Question in a Real System*, [SIGMOD 2021](https://db.in.tum.de/~bandle/papers/bandle-partitionVsNonPartition.pdf).
7. Rong Zhu et al., *Lero: A Learning-to-Rank Query Optimizer*, [PVLDB 2023](https://www.vldb.org/pvldb/vol16/p1466-zhu.pdf).
8. Altan Birler, Thomas Neumann, Viktor Leis, *Simple, Efficient, and Robust Hash Tables for Join Processing*, [DaMoN 2024](https://db.in.tum.de/~birler/papers/hashtable.pdf).
9. Haibo Xiu et al., *PARQO: Penalty-Aware Robust Plan Selection in Query Optimization*, [PVLDB 2024](https://www.vldb.org/pvldb/vol17/p4627-xiu.pdf).
10. Kevin P. Gaffney, Jignesh M. Patel, *Is Perfect Hashing Practical for OLAP Systems?*, [CIDR 2024](https://www.vldb.org/cidrdb/2024/is-perfect-hashing-practical-for-olap-systems.html).
11. Riki Otaki et al., *Resource-Adaptive Query Execution with Paged Memory Management*, [CIDR 2025](https://www.vldb.org/cidrdb/papers/2025/p2-otaki.pdf).
12. Paul Groß et al., *Adaptive Factorization Using Linear-Chained Hash Tables*, [CIDR 2025](https://www.vldb.org/cidrdb/papers/2025/p21-gro.pdf).
13. Wentao Huang et al., *Hash Joins Meet CXL: A Fresh Look*, [CIDR 2026](https://www.vldb.org/cidrdb/2026/hash-joins-meet-cxl-a-fresh-look.html).
