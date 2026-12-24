---
title: "源码｜LingoDB 查询编译：聚合与 Join 如何变成机器码"
slug: "lingodb-query-compilation-agg-join-study-plan"
date: 2026-11-06T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
tags:
  - LingoDB
  - MLIR
  - LLVM
  - 查询优化器
  - Hash Join
  - Aggregation
description: "通过一条具体 Join+聚合 SQL 的 56 份 MLIR 编译快照与 TPC-H SF1 实测，拆解 LingoDB 如何把关系算子逐层降低为查询专用机器码，对比 PostgreSQL/StarRocks 执行边界，并剖析编译耗时与运行收益的工程权衡。"
toc: true
math: false
---

之前读 PostgreSQL 和 StarRocks 的执行器代码，心里总有一张踏实的对应表。执行计划（Execution Plan）里写着扫描、连接、聚合，源码里就能一一找到对应的执行节点或算子（Operator）。PostgreSQL 靠节点逐条向上拉记录，StarRocks 靠 `PipelineDriver` 在算子之间传递列式 Chunk。

可换到 LingoDB，顺着执行入口往下看，这张对应表就失效了。计划里明明写着 Join 和聚合，但在编译阶段，它们会被一层层拆成状态创建、哈希查找、原地更新和线程合并，最后落成一连串循环、分支和内存访问。等到查询真正跑起来，运行态里已经找不到一个叫“聚合算子”的对象了。

这些算子到底在哪一步被拆掉了？在这个过程里，数据库优化器、MLIR 子操作层和 LLVM 各自负责什么？如果编译本身就要花掉 1.28 秒（而真正跑完数据只要 0.65 秒），这种编译执行路线又划出了怎样的适用边界？

带着这几个问题，我在 Docker 里用一条很小的 SQL 抓出了全部 56 份编译快照，又在 TPC-H SF1 上跑了一轮完整计时。下面顺着快照、源码和实测数据，一步步把这条管线拆开看清楚。

## 1. 先看一条 4×3 SQL 如何穿过 56 个编译 Pass

与其一上来就画抽象的编译器架构图，不如直接看一条实跑过的小查询。下面这条 SQL 在两边都放了重复键，既方便手算核对 Join 匹配数，又能追踪聚合怎么累加（可下载[完整 SQL](/code/lingodb-study-20261106/demo.sql)和[实验记录](/code/lingodb-study-20261106/evidence.json)）：

```sql
SELECT a.k, SUM(a.v * b.w) AS total, COUNT(*) AS n
FROM (VALUES (1, 10), (1, 20), (2, 7), (3, 9)) AS a(k, v)
JOIN (VALUES (1, 2), (1, 3), (2, 4)) AS b(k, w) ON a.k = b.k
GROUP BY a.k
ORDER BY a.k;
```

结果一眼就能算出来：键 `1` 两边各有两条，拼出 `2 × 2 = 4` 种组合，总金额 `(10 + 20) × (2 + 3) = 150`。键 `2` 只有 1 种组合，金额 `7 × 4 = 28`。键 `3` 在右边找不到匹配，直接丢弃。

把这条 SQL 交给 LingoDB，并打开环境变量 `LINGODB_SNAPSHOT_PASSES=true`，编译器一口气吐出了 56 份中间表示（Intermediate Representation, IR）快照。翻完这一整沓快照，算子“消失”的过程其实集中在 5 个关键节点上：

| 关键快照 Pass | 中间表示（IR）发生的结构变化 | 这一层真正做的决策 |
| --- | --- | --- |
| `22 · relalg-optimize-implementations` | Join 被标上 `impl = "hash"`，后接 `Aggregation` | 关系代数层定下连接顺序与哈希物理算法 |
| `27 · to-subop` | Join 拆成 `MultiMap`（插、查、扫描列表）；Agg 拆成 `Map`（查找或插入 + `Reduce`） | 把黑盒关系算子打碎成显式的数据流与状态原语 |
| `31 · subop-specialize` | Join 选定 `Buffer + HashIndexedView`；Agg 选定 `HashMap` | 给抽象状态选定物理内存结构与索引布局 |
| `37 · subop-specialize-parallel` | 注入线程本地预聚合片段与 `Merge`；**Join 匹配后的 `a.v * b.w` 与聚合更新被融进同一个执行步骤** | 引入无锁局部状态并打通跨算子流水线融合 |
| `41 · lower-subop-to-cf` | 全部展开为循环、条件分支、结构体字段读写与运行时调用 | 从数据库方言降入通用控制流，交棒 LLVM |

![LingoDB 从关系计划到查询专用代码的转换，以及运行时参与的位置](/images/lingodb-query-compilation.svg)

顺着这张表看下来，就能明白 LingoDB 为什么选 **MLIR（Multi-Level Intermediate Representation）**。如果直接把关系代数翻译成底层 LLVM IR，编译器会在同一层里同时面对“Join 顺序怎么排”“哈希表用哪种布局”“循环里指针怎么偏移”三类完全不同的问题，代码很快会缠成一团。MLIR 的做法是把编译拆成几层方言，让每一层只处理自己最懂的事。

在最上层的关系方言（`RelAlg`），编译器懂表、谓词和唯一键，最适合做谓词下推与 Join 重排。降到中间的子操作层（`SubOperator`）后，原来的黑盒算子被打碎成了显式的状态与操作：抽象的 `Map` 可以自由特化成不同哈希表，Join 的 `MultiMap` 可以特化成缓冲区加哈希索引，而且不会破坏上层的逻辑语义。

等最后落入 LLVM 时，数据流和并行边界其实已经定型了。不过 LingoDB 也没有把一切都硬编成单个巨型 LLVM 函数：数据源读取、内存分配、索引构建与排序这些通用重活依然留在预编译的 C++ 运行时（Runtime）里，免得把编译耗时拖得太长。[Execution.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/execution/Execution.cpp#L44) 按顺序串起了这条完整的管线。

## 2. 先用 PostgreSQL、StarRocks 校准比较尺度

理解了 LingoDB 的分层思路，再把它放回熟悉的执行器坐标系里看，差异会更清楚。其实 PostgreSQL、StarRocks 和 LingoDB 最终都在 CPU 上跑机器码。真正的差别在于哪些逻辑在构建时提前编死、哪些等查询来了再现编，以及运行时还留着多大的通用框架。很多人把“逐条”“向量化（Vectorization）”“JIT”当成三选一的互斥路线，其实它们完全可以混搭。

| 比较维度 | PostgreSQL | StarRocks | 当前 LingoDB 默认 CPU 路径 |
| --- | --- | --- | --- |
| 主要执行骨架 | 执行节点拉取下一条记录 | Driver 在算子之间传递 Chunk | 生成执行步骤、回调和查询专用循环，配合运行时 |
| 常见数据单位 | 一条 tuple，即一条记录 | 一批列式数据 | 扫描以批为入口，生成代码处理批内记录 |
| 查询时的代码生成范围 | 表达式、记录解包及聚合更新相关逻辑 | 受支持的表达式子树 | 可以覆盖表达式、哈希操作和状态字段读写 |
| 跨关系运算的处理方式 | 保留执行节点驱动 | 保留列式算子流水线 | 在降低过程中把更多相邻计算组织进专用执行路径 |

先看 PostgreSQL。它的 [`ExecProcNode`](https://github.com/postgres/postgres/blob/126976a8ffcfa47f40d3df09243ebf4606001912/src/include/executor/executor.h#L322) 通过节点函数入口逐条向上吐记录，哈希聚合的 [`agg_fill_hash_table`](https://github.com/postgres/postgres/blob/126976a8ffcfa47f40d3df09243ebf4606001912/src/backend/executor/nodeAgg.c#L2627) 保留了读输入、查分组、推进聚合的通用 C 循环。不过它的 JIT 并不只算加减乘除：`ExecBuildAggTrans()` 会把聚合参数计算和状态更新函数打包成一个较大的表达式一起编译，只是外层的节点驱动和哈希查找骨架依然不动。

再看 StarRocks。它的 [`PipelineDriver`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/be/src/exec/runtime/pipeline_driver.cpp#L413) 负责检查相邻算子的 `has_output()` 与 `need_input()`，再通过 `pull_chunk()` 和 `push_chunk()` 传递列式数据块。与此同时，它的[表达式 JIT](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/be/src/exprs/jit/jit_engine.cpp#L75) 也能把热点表达式子树编译成接收整批列数据的 LLVM 函数。

可见，批处理和局部 JIT 并不冲突。真正把 LingoDB 和前两者拉开差距的，是代码生成的边界往外扩了一大圈：LingoDB 连跨算子的数据流、哈希探查和状态字段读写，也一并交给了编译器现场生成。

## 3. 聚合：把分组状态、逐行更新和局部合并分别表达

校准完尺度，我们回到第一个核心算子——聚合。拿最常见的 `SELECT k, SUM(v), COUNT(*) FROM t GROUP BY k` 来看，在选哈希表数据结构之前，LingoDB 要先在 IR 里把三件事交代明白：每个分组键 `k` 对应什么状态、每来一行怎么更新它、多线程算完的几份局部状态最后怎么合到一起。

```text
Create Map<k, {sum, count}>
        │
输入流 → LookupOrInsert(k) → Reduce：更新状态
        │
Scan 聚合状态 → 输出
```

这三件事拆干净之后，后面的数据结构选型和并行改写才有抓手。

### 3.1 聚合函数在编译阶段构造更新逻辑

具体降级逻辑在 [`performAggregation()`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/RelAlgToSubOp/RelAlgToSubOp.cpp#L2128) 里，它会根据有没有 `GROUP BY` 走两条路。没有分组键时，直接建一个单值容器 `SimpleState`；有分组键时，则建一个抽象的 `Map`，顺带生成键比较、初始值填充和 `LookupOrInsert` 操作。紧接着，`performAggrFuncReduce()` 会生成逐行更新和局部合并两块代码区域。

读这段 C++ 代码时容易产生一个误会。各种基本聚合函数都继承自 `DistAggrFunc`，通过虚函数提供 `createDefaultValue`、`aggregate`、`combine` 三类逻辑（对 `COUNT(*)` 就是填零、加一和两份计数相加）。但这些虚函数只在**编译阶段**用来拼接 IR，等机器码生成之后，循环里跑每行数据时早就没有虚函数调用的开销了。

各种琐碎的 SQL 语义，也是在这一步被写进 IR 里的。比如 `COUNT(v)` 必须跳过 `NULL`，可空列的 `SUM` 也不能简单初始化成 `0`，得额外记着“目前还没见过有效值”。至于 `AVG`，在更早的[聚合简化 pass](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/SimplifyAggregations.cpp#L160) 里就被改写成了 `SUM / COUNT`，把类型转换和可空处理交给后续管线。

至于 `DISTINCT` 聚合，不能只盯着单个累加器看。当前实现会把去重输入单独拉出分支：先按“分组键 + 去重列”去一次重，再做聚合计算，最后按分组键把结果汇回一起。所以一旦查询里出现多个 `COUNT(DISTINCT ...)`，真正决定成本的是去重状态、分支共享和最后汇合，而不是加减法本身。

### 3.2 并行化依赖状态可合并，而不只是给循环加线程

把读写和合并方式都暴露在子操作层之后，编译器才能安全地决定怎么并行。它能看清哪些状态可以给每个线程各发一份副本，哪些更新需要协调，哪些结果得等扫描结束后再统一归并。这套判断写在 [`ParallelizePass.cpp`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/ParallelizePass.cpp) 和 [`SpecializeParallelPass.cpp`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeParallelPass.cpp#L23) 里，并不会盲目给所有循环套上多线程。

在默认预聚合路径里，LingoDB 用了一个挺取巧的局部结构，叫 `PreAggregationHashtableFragment`。如果每个线程都维护一张完整的全量哈希表，面对高基数分组时表会越胀越大、缓存全失。LingoDB 反过来给每个线程只发一张固定 1024 桶的极小快速表，同时把输出按哈希切成 64 个分区（两个常量定义在[状态头文件](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/runtime/PreAggregationHashtable.h#L9)中）。每来一行，查找逻辑非常干脆：

```cpp
// 算法示意，省略类型、可空性和锁处理
candidate = fragment.table[bucket(hash(key))];
if (candidate && candidate.hash == hash && candidate.key == key) {
    update(candidate.state, row);
} else {
    entry = append_new_entry(key, initial_state);
    fragment.table[bucket(hash)] = entry;
    update(entry.state, row);
}
```

这套做法叫**乐观预聚合（Optimistic Pre-Aggregation）**。扫描线程只瞥一眼桶里排在最前面的那个候选条目，撞上了就直接原地累加；没撞上也不顺着冲突链表死找，直接往输出缓冲区末尾追加一条新记录，并把桶指针覆写成它。旧记录依然留在缓冲区里，也就是说，同一个分组键在局部阶段可能暂时分散在好几条记录里。

等扫描全部结束，[运行时 merge](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/PreAggregationHashtable.cpp#L46) 再把各线程产出的同号分区收拢到一起，在分区内建真正完整的哈希表，调用编译器生成的键比较和 `combine` 函数把重复分组归并掉。这样一来，扫描阶段省掉了繁重的冲突探测，代价则是缓冲区里可能多出不少未合并条目，增加了内存占用和归并负担。

所以评估这条路径时，光看“哈希表够不够大”会走偏，真正要算的账是：**扫描阶段靠这 1024 个桶压掉了多少行，最后归并阶段又为此多付了多少内存和合并开销**。低基数或者局部热点明显时，1024 桶快表能拦下绝大部分重复键；可一旦遇到高基数均匀分布，频繁撞桶漏出的记录会把压力原封不动推给运行时 `merge`。关于 OLAP 引擎里聚合哈希表与两级自适应切换的更多源码拆解，可以对照看[《OLAP 查询引擎中的 Hash Table 深度调优》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}})。

## 4. Join：从多值映射到哈希索引，再连接下游计算

看明白聚合怎么拆，再看 Join 就顺手多了。用上 MLIR 并不会让经典的等值哈希连接（Hash Join）算法凭空消失：它依然分构建侧和探测侧，依然要处理哈希冲突、重复键和剩余过滤条件。真正的变化在于，这些步骤被拆成了编译器能看懂、能改写的子操作，不再关在一个写死的 C++ 函数里。

### 4.1 MultiMap 保留重复键语义

聚合里一个分组键只对应一份累加状态，但 Join 不行。就像开篇 4×3 SQL 里键 `1` 两边各出现两次，内连接必须吐出四条匹配组合，要是只给每个键留一个指针，数据就会直接丢行。

正因为如此，[`translateHJ()`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/RelAlgToSubOp/RelAlgToSubOp.cpp#L1097) 在把 Join 降级到子操作层时，建的是一个“一键多值”的 `MultiMap`。构建侧把后续真正用到的键和列塞进去（不必整表拷贝），探测侧拿键去 `Lookup`，再用 `NestedMap` 和 `ScanList` 遍历撞上的所有候选记录，拼接左右字段并计算剩余谓词。

这里还有不少容易被忽略的语义细节。等值条件可以拿去做哈希键，其他非等值条件还得留到匹配后再算。哈希值撞上了也不代表键真的相等，而且普通 `=` 和允许 `NULL` 相等的比较方式必须分开生成代码。外连接、半连接这些变体各自还有匹配标记和输出规则，不可能简单换几个输出列就了事。

### 4.2 状态特化把存储记录与建立索引分开

抽象的 `MultiMap` 跑起来之前，还要经过状态特化。默认开启的 [`MultiMapAsHashIndexedView`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeSubOpPass.cpp#L36) 会把它拆成“存数据”和“建索引”两步。构建侧先把 `link`、`hash`、键和所需载荷顺序写进一块 Buffer，写完之后，再通过 `CreateHashIndexedView` 给这块现成的缓冲区套上一层哈希索引。探测阶段算出哈希值，顺着桶链翻候选记录，校验键相等后再算后面的表达式。

翻开 [`HashIndexedView::build()`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/LazyJoinHashtable.cpp#L13)，能很清楚地看到运行时接走了哪些活：它按缓冲区里的总记录数一次性分配桶数组，多线程并行扫过这些记录，再用原子操作把每条记录挂到对应的桶链上。因为索引直接指向缓冲区里的原记录，建表时省掉了一次整行拷贝；当然，缓冲区、桶数组和链表跳转本身的内存与缓存开销依然存在。

更有意思的是下游衔接。在子操作层里，Join 匹配完要算的表达式（比如开篇 SQL 里的 `a.v * b.w`）和紧随其后的聚合更新，可以直接塞进同一个生成执行步骤里。逻辑上写着“Join → 计算 → Agg”，执行时完全不必先把整张 Join 结果物化出来，再传给下一个算子。

### 4.3 GroupJoin 进一步复用连接与聚合的状态访问

顺着“省掉中间步骤”的思路，源码里还有一招更狠的变换。如果一条查询先做 Join，紧接着又按同一个连接键做聚合，按常规流水线走，即便消除了物化，探测完 Join 哈希表之后，还是要拿同一个键再去查一遍聚合哈希表。

当满足一侧连接键唯一等条件时，LingoDB 会把这对算子合并改写成 `GroupJoin`，直接把聚合累加字段塞进 Join 哈希表的条目里：

```text
普通路径：探测 Join 状态 → 找到匹配 → 查找聚合分组 → 更新
GroupJoin：查找到包含聚合状态的条目 → 更新
```

这样一来，原本要维护两张哈希表、查两次键的工作，合并成了一次查找、顺手原地更新。

当然，这条重写有严格的语义边界。[`OptimizeImplementations.cpp`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeImplementations.cpp#L771) 会逐项核对连接键类型、分组键对应关系和键唯一性，排除掉部分去重和外连接计数场景，还会看行数启发式。过关之后，才交由 `GroupJoinLowering` 构造带聚合字段的状态。哪怕后端最终都能编出机器码，关系代数层的正确性前提依然一条都不能松。

## 5. 优化器：规则、Join 搜索与实现特化分阶段合作

前面两节都在看“已经定好的计划怎么翻译成代码”。可如果计划本身就挑错了，比如把两张大表先连在了一起，再好的代码生成也救不回来。排查 LingoDB “为什么选了这个执行方式”时，必须先分清决策发生在哪一层。

关系层的优化顺序定义在 [`createQueryOptPipeline()`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Passes.cpp#L17) 里：依次跑过聚合简化、表达式分解、隐式连接转换、过滤下推、子查询展开、元数据附着、Join 消除、分组键精简、Join 重排和实现选择。这个先后顺序很有讲究，前一步化简得干不干净，直接影响后面能不能识别出 `GroupJoin` 这类模式。

到了 Join 重排这一步，优化器先建出查询图（Query Graph），估算各表和谓词的输出规模，再挑搜索算法。[`OptimizeJoinOrder`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeJoinOrder.cpp#L108) 以子图数量当分水岭：当 `countSubGraphs(1000) < 1000` 时，用 `DPHyp` 按连接图做动态规划（Dynamic Programming）穷举最优顺序。一旦连通子图超过 1000，动态规划搜不动了，就切到 `GOO` 贪心算法（Greedy Operator Ordering）。注意这个 1000 数的是子图规模，不是表的个数。

搜索时用来给计划打分的代价模型（Cost Model）非常简洁，[定义](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/compiler/Dialect/RelAlg/Transforms/queryopt/utils.h#L153)核心只有一行：

```text
Cost(plan) = EstimatedRows(plan) + Σ Cost(child)
```

这个公式一心扑在压缩中间结果行数上，并没有把键宽、构建与探测的 CPU 差异、内存压力和预聚合合并成本统一揉进去。基数估计（Cardinality Estimation）会参考表行数、过滤样本和主键约束，但也夹着不少固定选择率和启发式。比如带分组键的聚合，在当前部分估计路径里干脆直接沿用输入行数，精准度还有不小的打磨空间。

连接顺序敲定之后，[`OptimizeImplementations.cpp`](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeImplementations.cpp#L493) 会接着挑物理算法：识别等值键并标上 `useHashJoin`，或者在有索引且左右规模悬殊时改用索引嵌套循环连接（Index Nested Loop Join）。这里用的也是 `20 * numRowsRight < numRowsLeft` 这样的经验阈值，而不是把所有物理算子塞进一个细粒度代价模型里统一求解。

跨过关系层进入子操作层，状态特化、局部复用、字段读取位置调整、执行步骤编排和并行化再轮番接手。等 LLVM 拿到 IR 时，算法骨架和数据流边界早已落定。LLVM 能把眼前这几个循环榨得很紧，但它改不了关系层埋下的坏 Join 顺序。

## 6. 实测验证：一次关闭特化的崩溃，与 TPC-H SF1 的编译账本

把源码机制理顺之后，我把 LingoDB 放进 Docker 容器真跑了一遍。结果很快撞出两份光看静态代码很难切身感受到的事实：一份暴露了多层编译器在非默认路径上的脆性，另一份直接算清了查询编译在中小数据量上的时间账。

### 6.1 关闭 `Specialize` 触发 LLVM 降低崩溃：多层编译器的维护暗礁

默认情况下，子操作层的优化开关 `LINGODB_SUBOP_OPT` 设为 `ReuseLocal,Specialize,PullGatherUp,Compression`。当时我好奇：如果只摘掉 `Specialize`，不让它把 `MultiMap` 特化成 `HashIndexedView`，基础路径生成的 IR 长什么样？

结果拿开篇那条 4×3 SQL 一跑，Join 退回基础的 `HashMultiMap` 路径后，还没等到执行，就在降入 LLVM 方言时直接报错退出了。我开关快照各跑了两遍，摘掉 `Specialize` 时全部返回退出码 1，切回默认配置两次都正常通过：

```text
'llvm.getelementptr' op expected index 1 indexing a struct to be constant
BACKEND: Could not lower module to llvm dialect
```

顺着报错前一份控制流快照往回翻，问题出在 `HashMultiMap` 某个状态结构体的字段索引上：它在生成阶段就成了非编译期常量，等几层之后撞上 LLVM 校验器才露馅。

这个小插曲把查询编译器相比传统算子引擎的一笔隐性维护成本摆上了台面。在传统解释器里，两种哈希表实现彼此隔开，一条冷门分支就算写坏了也很容易局部兜住。可在多层 IR 降级管线里，哪怕一条默认配置很少走到的中间路径，只要上下游 pass 对结构体布局的隐式约定稍微对不上，错误就会顺着管线往下传，直到最后的 LLVM 校验阶段才直接崩出来。

### 6.2 TPC-H SF1 实测：1.28 秒编译耗时 vs 0.65 秒执行耗时

看完正确性暗礁，再算性能时间账。我单独建了一套 TPC-H SF1 测试库（`lineitem` 表 6,001,215 行），用 4 个线程绑定在同一颗 NUMA 节点的四个物理核心上，关闭快照，每条查询先预热 3 次再正式采样 10 次。22 条查询共 220 次采样全部成功，且结果校验无误。把每次请求完整经历“编译 + 执行”的耗时拆开，账本如下：

| 指标 | Q1 的 10 次中位数 | 22 条查询各自中位数之和 |
| --- | ---: | ---: |
| 引擎执行时间 | 32.688 ms | 646.950 ms |
| 引擎各编译阶段计时之和 | 46.035 ms | 1287.708 ms |
| 客户端往返时间 | 83.657 ms | 2056.228 ms |

（注：右列为 22 条查询各自中位数之和，部分查询在共享主机上存在波动，如 Q12 执行时间 CV 约 38.7%。）

这组数不用多做修饰就很扎眼。在 600 万行规模的 TPC-H SF1 上，纯编译花掉的 1.288 秒，几乎是真正跑数据时间（0.647 秒）的两倍。哪怕是计算非常规整的 Q1，编译也吃掉了 46 ms，比 32.7 ms 的执行耗时还要长。

## 7. 查询编译的架构反思：什么时候 MLIR + LLVM 才真正划算？

把前面五节的源码拆解和第六节的实测数字合在一起，查询编译引擎在真实 OLAP 工程里的边界就比较清晰了。

第一，**“每次查询都从头走完 LLVM”在亚秒短查询上天然吃亏，必须配分层自适应执行**。表只有几百万行、真正算数据只要十几毫秒时，趟完 50 多个 MLIR pass 再过一遍 LLVM 后端，编译税就会直接盖过执行省下来的时间。这也是为什么 Umbra / HyPer 后来都改用字节码虚拟机零延迟起步，只对真正耗时的热点查询异步切去 LLVM 机器码（详见[《查询执行范式演进精读》]({{< relref "2026-10-22-db-papers-query-execution-vectorization-and-jit.md" >}})）。同样，StarRocks、DuckDB 这类向量化引擎只给热点表达式加轻量 JIT，把预编译的列式算子骨架留着，也是为了避开这笔编译税。

第二，**MLIR 多层抽象真正值钱的地方，不在省掉几个单算子指令，而在“跨算子状态融合”**。比如 `GroupJoin` 把聚合状态直接嵌进 Join 槽位省掉二次探查，或者把 Join 匹配后的 `a.v * b.w` 和预聚合更新拧进同一个紧凑循环。这类跨越逻辑边界的状态重组，放在手写 C++ 向量化引擎里往往会导致模板组合爆炸。MLIR 的 SubOperator 层把它们变成了可组合、可校验的 IR 改写规则，这才是它的看家本领。

第三，**优化器代价模型决定了上限，LLVM 只负责兑现下限**。LingoDB 当前的代价模型依然围绕 `EstimatedRows + Σ Cost(child)` 打转，部分分组基数干脆沿用输入行数。只要关系层挑错了 Join 顺序，或者漏算了局部预聚合的归并开销，后端编出再紧凑的机器码也兜不住。

## 8. 复现入口与源码基线

如果你也在本地编好了 LingoDB（Linux Release 构建），下面这条命令就能抓出开篇 SQL 的全部编译快照（把 `$LINGODB_BIN` 和 `$SMOKE_DB` 换成你本机的路径即可）：

```bash
study_out=$(mktemp -d /tmp/lingodb-study-XXXXXX)
mkdir -p "$study_out/snapshots"
cd "$study_out"

LINGODB_PARALLELISM=4 \
LINGODB_EXECUTION_MODE=DEFAULT \
LINGODB_SUBOP_OPT=ReuseLocal,Specialize,PullGatherUp,Compression \
LINGODB_SNAPSHOT_PASSES=true \
LINGODB_SNAPSHOT_DIR="$study_out/snapshots" \
"$LINGODB_BIN/run-sql" /path/to/demo.sql "$SMOKE_DB"
```

翻快照的时候不必从第一份看到第五十六份。打开 `detailed-snapshot-info.json`，直接盯住 `relalg-optimize-implementations`、`to-subop`、`subop-specialize`、`subop-specialize-parallel` 和 `lower-subop-to-cf` 这五个边界，就能看清整条状态变换链。唯一要留神的是，文本快照序列化会剥离表上的 `meta` 统计对象，如果要拿 `mlir-db-opt` 单独重放，记得补上目录元数据。

| 问题 | 固定版本源码入口 |
| --- | --- |
| 整体编译与执行顺序 | [Execution.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/execution/Execution.cpp#L44)、[LLVMBackends.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/execution/LLVMBackends.cpp#L795) |
| 关系优化 pass 顺序与聚合简化 | [RelAlg/Passes.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Passes.cpp#L17)、[SimplifyAggregations.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/SimplifyAggregations.cpp#L160) |
| 聚合与 Join 如何拆成子操作 | [RelAlgToSubOp.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/RelAlgToSubOp/RelAlgToSubOp.cpp#L2128)（`performAggregation`、`translateHJ`、`GroupJoinLowering`） |
| 子操作、状态及引用类型的定义 | [SubOperatorOps.td](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/compiler/Dialect/SubOperator/SubOperatorOps.td) |
| 状态结构特化 | [SpecializeSubOpPass.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeSubOpPass.cpp#L36) |
| 执行步骤及并行状态 | [OrganizeExecutionStepsPass.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/OrganizeExecutionStepsPass.cpp)、[ParallelizePass.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/ParallelizePass.cpp)、[SpecializeParallelPass.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeParallelPass.cpp#L23) |
| 子操作降低为循环及内存访问 | [SubOpToControlFlow.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/SubOpToControlFlow/SubOpToControlFlow.cpp#L3065) |
| 预聚合及 Join 索引的运行时算法 | [PreAggregationHashtable.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/PreAggregationHashtable.cpp#L46)、[LazyJoinHashtable.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/LazyJoinHashtable.cpp#L13) |
| Join 搜索、估算、代价与实现选择 | [OptimizeJoinOrder.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeJoinOrder.cpp#L108)、[QueryGraph.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/queryopt/QueryGraph.cpp#L299)、[utils.h](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/compiler/Dialect/RelAlg/Transforms/queryopt/utils.h#L153)、[OptimizeImplementations.cpp](https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeImplementations.cpp#L493) |

> **源码基线与实验环境**：这次拆解基于 `lingo-db/lingo-db` 提交 [`fab813e8`](https://github.com/lingo-db/lingo-db/commit/fab813e87b9461ca041cf2943d6b03e1f4d1d386)（默认 CPU/LLVM 后端），对照版本为 PostgreSQL [`126976a8`](https://github.com/postgres/postgres/commit/126976a8ffcfa47f40d3df09243ebf4606001912) 与 StarRocks [`f977b53c`](https://github.com/StarRocks/starrocks/commit/f977b53c13eab90425f552675f3b3463ada8b2fc)。TPC-H SF1 实测运行于 Ubuntu 24.04 Docker 容器、Clang/LLVM/MLIR 20.1.8、Arrow 24.0.0、Xeon Platinum 8163（共享主机 4 核 NUMA 绑定、数据预热态）。
