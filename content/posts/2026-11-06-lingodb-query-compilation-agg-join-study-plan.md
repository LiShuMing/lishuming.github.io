---
title: "【源码】LingoDB 学习报告：聚合、Join 如何变成查询专用程序"
slug: "lingodb-query-compilation-agg-join-study-plan"
date: 2026-11-06T00:00:00+08:00
lastmod: 2026-11-06T00:00:00+08:00
categories:
  - 数据库
tags:
  - LingoDB
  - MLIR
  - LLVM
  - Query Optimizer
  - Hash Join
  - Aggregation
description: "通过一条具体 Join+聚合 SQL 的 56 份 MLIR 编译快照与 TPC-H SF1 实测，拆解 LingoDB 如何把关系算子逐层降低为查询专用机器码，对比 PostgreSQL/StarRocks 执行边界，并剖析编译耗时与运行收益的工程权衡。"
toc: true
math: false
---

阅读 PostgreSQL 和 StarRocks 的执行代码时，通常可以找到与执行计划（Execution Plan）一一对应的执行节点或算子（Operator）：扫描向上吐出记录，或者 `PipelineDriver` 在算子之间传递列式 Chunk。换到 LingoDB，沿着执行入口继续向下看，关系运算却在编译阶段被逐层拆解成状态创建、哈希查找、原地更新和线程合并，最终落成一连串循环、分支与内存访问——等到真正执行时，计划里的“聚合算子对象”已经彻底消失了。

这带来一个核心问题：**一条包含 Join 和聚合的 SQL，究竟是如何在 MLIR 管线里一步步变成查询专用程序的？在这个过程中，数据库优化器管什么，MLIR SubOperator 管什么，LLVM 又管什么？编译本身花掉的 1.28 秒（对比 0.65 秒执行耗时）又划定了怎样的工程适用边界？**

## 1. 先看一条 4×3 SQL 如何穿过 56 个编译 Pass

与其从抽象的 MLIR 架构图讲起，不如直接拿一条在 Docker 里实跑过的小 SQL（两边各带重复键，既能核对 Join 匹配数，又能追踪聚合累加）看 LingoDB 到底对它做了什么（可下载[完整 SQL](/code/lingodb-study-20261106/demo.sql)和[实验记录](/code/lingodb-study-20261106/evidence.json)）：

```sql
SELECT a.k, SUM(a.v * b.w) AS total, COUNT(*) AS n
FROM (VALUES (1, 10), (1, 20), (2, 7), (3, 9)) AS a(k, v)
JOIN (VALUES (1, 2), (1, 3), (2, 4)) AS b(k, w) ON a.k = b.k
GROUP BY a.k
ORDER BY a.k;
```

手算结果很直观：键 `1` 有 `2 × 2 = 4` 种组合，总金额 `(10 + 20) × (2 + 3) = 150`；键 `2` 有 1 种组合，金额 `7 × 4 = 28`；键 `3` 未匹配。打开 `LINGODB_SNAPSHOT_PASSES=true` 后，LingoDB 吐出了 **56 份阶段 IR 快照**，其中 5 个关键节点把“算子消失术”暴露得一清二楚：

| 关键快照 Pass | 中间表示（IR）发生的结构变化 | 这一层真正做的决策 |
| --- | --- | --- |
| `22 · relalg-optimize-implementations` | Join 被标上 `impl = "hash"`，后接 `Aggregation` | 关系代数层定下连接顺序与哈希物理算法 |
| `27 · to-subop` | Join 拆成 `MultiMap`（插、查、扫描列表）；Agg 拆成 `Map`（查找或插入 + `Reduce`） | 把黑盒关系算子打碎成显式的数据流与状态原语 |
| `31 · subop-specialize` | Join 选定 `Buffer + HashIndexedView`；Agg 选定 `HashMap` | 给抽象状态选定物理内存结构与索引布局 |
| `37 · subop-specialize-parallel` | 注入线程本地预聚合片段与 `Merge`；**Join 匹配后的 `a.v * b.w` 与聚合更新被融进同一个执行步骤** | 引入无锁局部状态并打通跨算子流水线融合 |
| `41 · lower-subop-to-cf` | 全部展开为循环、条件分支、结构体字段读写与运行时调用 | 从数据库方言降入通用控制流，交棒 LLVM |

![LingoDB 从关系计划到查询专用代码的转换，以及运行时参与的位置](/images/lingodb-query-compilation.svg)

这张跨层轨迹点破了 LingoDB 使用 **MLIR（Multi-Level Intermediate Representation）** 的第一性动机：**不是为了把整条查询强行内联成单个巨型 LLVM 函数，而是把“语义等价变换”“状态结构选型”和“循环代码生成”清晰隔离在各自最合适的抽象层里。** 在关系层（`RelAlg`），编译器懂表、谓词和唯一键，适合做谓词下推与 Join 重排；降到子操作层（`SubOperator`）后，抽象 `Map` 可以自由特化成不同哈希表，Join 的 `MultiMap` 可以特化成缓冲区加哈希索引，而不破坏上层逻辑语义；等最后落入 LLVM 时，数据流与并行边界已经定型，同时数据源读取、内存分配、索引构建与排序等通用重活依然保留在预编译的 C++ 运行时（Runtime）里，避免把编译时间拖垮。[Execution.cpp][execution] 清晰呈现了这条管线的完整顺序。

## 2. 先用 PostgreSQL、StarRocks 校准比较尺度

三者最终都执行机器码。差别在于哪些逻辑在数据库构建时编译好，哪些逻辑根据当前查询再生成，以及运行时保留多大的通用执行框架。把“逐条”“向量化（Vectorization）”“JIT”当成互斥选项，会掩盖它们可以组合的事实。

| 比较维度 | PostgreSQL | StarRocks | 当前 LingoDB 默认 CPU 路径 |
| --- | --- | --- | --- |
| 主要执行骨架 | 执行节点拉取下一条记录 | Driver 在算子之间传递 Chunk | 生成执行步骤、回调和查询专用循环，配合运行时 |
| 常见数据单位 | 一条 tuple，即一条记录 | 一批列式数据 | 扫描以批为入口，生成代码处理批内记录 |
| 查询时的代码生成范围 | 表达式、记录解包及聚合更新相关逻辑 | 受支持的表达式子树 | 可以覆盖表达式、哈希操作和状态字段读写 |
| 跨关系运算的处理方式 | 保留执行节点驱动 | 保留列式算子流水线 | 在降低过程中把更多相邻计算组织进专用执行路径 |

PostgreSQL 的 [`ExecProcNode`][pg-exec] 根据执行节点的函数入口获取下一条记录；哈希聚合的 [`agg_fill_hash_table`][pg-agg] 保留读取输入、查找分组、推进聚合的通用 C 循环。不过它的 JIT 并不只处理简单算术：`ExecBuildAggTrans()` 会把聚合参数计算与状态更新函数调用组织成一个较大表达式，允许一起编译。外层节点驱动和哈希查找框架仍然保留。

StarRocks 的 [`PipelineDriver`][sr-driver] 检查相邻算子的 `has_output()` 与 `need_input()`，再执行 `pull_chunk()`、`push_chunk()`。同时，[表达式 JIT][sr-jit] 可以生成接收列数据、遍历一批行并写出结果列的 LLVM 函数。可见批量列式执行与局部 JIT 并非互斥，真正把 LingoDB 与前两者拉开差距的，是**LingoDB 把跨算子的数据流、哈希探查与状态字段读写也纳入了代码生成边界**。

## 3. 聚合：把分组状态、逐行更新和局部合并分别表达

以 `SELECT k, SUM(v), COUNT(*) FROM t GROUP BY k` 为例，LingoDB 首先需要表达的是：每个 `k` 对应什么状态，输入一行如何更新，多个局部结果如何合并。这些信息明确之后，才继续选择具体状态结构与并行策略。

```text
Create Map<k, {sum, count}>
        │
输入流 → LookupOrInsert(k) → Reduce：更新状态
        │
Scan 聚合状态 → 输出
```

### 3.1 聚合函数在编译阶段构造更新逻辑

[`performAggregation()`][aggregation] 区分两条路径：没有分组键时创建一个 `SimpleState`，有分组键时创建 `Map`，再生成键比较、初始值和 `LookupOrInsert`。随后，`performAggrFuncReduce()` 生成逐行更新及局部状态合并的代码区域。

基本聚合函数通过 `DistAggrFunc` 提供 `createDefaultValue`、`aggregate`、`combine` 三类逻辑。对 `COUNT(*)`，它们分别是零、加一、两份计数相加。这里的 C++ 虚函数主要在编译阶段构造 IR，不能把这些调用直接理解为生成程序每处理一行的虚函数开销。

SQL 语义也在这些阶段保留下来。`COUNT(v)` 要跳过 NULL；可空 `SUM` 的初始状态要表达尚无有效输入，不能无条件用数值零代替。`AVG` 则在前面的[聚合简化 pass][simplify-aggr] 中改写为 `SUM / COUNT`，类型转换与可空性继续进入后续编译。

`DISTINCT` 聚合需要单独看。当前降低实现会按去重输入组织聚合分支，先对分组键加去重列去重，再计算聚合，最后按分组键汇合结果。这意味着研究多个 `COUNT(DISTINCT ...)` 时，需要同时观察去重状态、分支共享及后续汇合，不能只盯一个累加器。

### 3.2 并行化依赖状态可合并，而不只是给循环加线程

子操作层暴露了状态的读写及合并方式，编译器才有条件判断：哪些状态可以为每个线程创建一份，哪些更新需要协调，哪些结果可以在输入结束后合并。相关实现分布在 `ParallelizePass.cpp` 和 [`SpecializeParallelPass.cpp`][parallel-specialize]，并不是所有执行步骤都无条件并行。

当前预聚合路径会引入线程本地的 `PreAggregationHashtableFragment`。它具有一个固定的 1024 桶快速表，输出按哈希分为 64 个分区，这两个参数定义在[状态头文件][preaggr-header]中。其局部查找策略可以概括为：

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

这是一种乐观预聚合（Optimistic Pre-Aggregation）：扫描阶段只检查桶中的快速候选，未命中就追加局部条目，不要求立即沿完整冲突链找到已经出现过的分组。旧条目仍保留在输出缓冲区中，因此同一个分组可以暂时存在多份状态。

最后，[运行时 merge][preaggr-runtime] 收集各线程的分区输出，在分区内建立哈希结构，使用生成的键比较和 `combine` 函数合并重复分组。局部阶段减少了查找工作，代价是可能产生更多条目、占用更多内存，并增加最终合并成本。

因此，评估这条预聚合路径时，核心指标不是“哈希表够不够大”，而是**扫描阶段被乐观预聚合压缩掉了多少行、最终合并阶段又多付了多少内存与归并成本**。低基数或局部热点聚集时，1024 桶快速表能吃掉绝大部分重复键；但面对高基数均匀分布，冲突漏出产生的新增条目会把压力完整转移到运行时 `merge` 阶段（关于 OLAP 引擎里聚合哈希表与两级自适应切换的更多源码拆解，可对照阅读[《OLAP 查询引擎中的 Hash Table 深度调优》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}})）。

## 4. Join：从多值映射到哈希索引，再连接下游计算

Join 的算法没有因为使用 MLIR 就消失。等值哈希连接（Hash Join）仍需要构建侧与探测侧，仍需要处理冲突、重复键和剩余条件；变化在于这些步骤被拆成可改写的子操作，而不是封装在一个不可见的执行函数里。

### 4.1 MultiMap 保留重复键语义

[`translateHJ()`][hash-join] 首先创建 `MultiMap`，把构建侧所需字段插入，再用探测侧的键执行 `Lookup`，随后通过 `NestedMap` 和 `ScanList` 遍历候选记录，读取字段、组合输入并计算剩余谓词。

`MultiMap` 的“多值”直接对应 SQL 语义。同一个键在两边分别出现两次，内连接需要产生四个匹配组合；只给每个键保存一个指针会丢失行。构建侧通常只保存后续所需的键和字段，也不必复制整张输入表的全部列。

相等条件可以用作哈希键，其他条件仍需要计算。哈希值相同也不能代替真实键相等；普通相等连接与允许 NULL 相等的比较方式还需要分别处理。外连接和半连接等变体继续有各自的匹配标记及输出语义，不能只替换输出字段就视为完成。

### 4.2 状态特化把存储记录与建立索引分开

默认启用的 [`MultiMapAsHashIndexedView`][subop-specialize] 会尝试把多值映射改成两部分：先把 `link`、`hash`、键及所需字段存入 Buffer，再通过 `CreateHashIndexedView` 给已有缓冲区建立哈希索引。探测阶段计算哈希，遍历候选链，再执行键检查和后续计算。

[`HashIndexedView::build()`][join-runtime] 展示了运行时的职责：根据缓冲区记录数分配桶数组，并行遍历记录，通过原子操作把条目接到桶链上。索引可以引用原有记录，减少再复制一套完整记录的需要；但缓冲区、桶数组和链访问本身仍有内存及缓存成本。

Join 匹配后的表达式与聚合更新，可以继续放在同一生成执行步骤中。因此，逻辑上存在“Join → 计算 → Agg”，不等于必须先物化完整 Join 结果，再交给下一个算子。

### 4.3 GroupJoin 进一步复用连接与聚合的状态访问

源码还有一条更强的变换：当 Join 后接按连接键聚合，并满足一侧连接键唯一等条件时，把它改写为 `GroupJoin`。普通流水线融合已经可以减少中间结果物化；这里进一步把聚合状态放入连接查找到的状态中，减少另一套分组结构及重复查找。

```text
普通路径：探测 Join 状态 → 找到匹配 → 查找聚合分组 → 更新
GroupJoin：查找到包含聚合状态的条目 → 更新
```

这个规则具有明确边界。[`OptimizeImplementations.cpp`][group-join-rule] 检查连接键类型、分组键对应关系和键唯一性等条件，并排除部分去重与外连接计数情形；代码中也有行数启发式。随后 `GroupJoinLowering` 创建带聚合字段的状态，在探测时更新。不能因为最终都能生成机器码，就忽略这些关系语义上的前提。

## 5. 优化器：规则、Join 搜索与实现特化分阶段合作

LingoDB 的优化器包含传统数据库的计划优化，也包含面向程序和状态结构的编译优化。要分析“为什么选这个实现”，需要先确定决策发生在哪一层，不能只看最终 LLVM 是否生成得足够好。

[`createQueryOptPipeline()`][relalg-passes] 串起关系优化顺序：聚合简化、表达式分解、隐式连接转换、过滤下推、子查询展开、元数据附着、Join 消除、分组键精简、Join 重排和实现选择等。这些步骤的顺序会影响后续规则能否识别模式。

Join 重排先建立查询图（Query Graph），估算关系及谓词的输出规模，再选择搜索方式。当前 [`OptimizeJoinOrder`][join-order] 在 `countSubGraphs(1000) < 1000` 时使用 `DPHyp`，按连接图做动态规划（Dynamic Programming）；达到该搜索规模阈值时转向 `GOO` 贪心优化（Greedy Operator Ordering）。1000 对应子图计数判断，不是表数量。

当前 `Plan` 的代价模型（Cost Model）的[定义][plan-cost]主要为：

```text
Cost(plan) = EstimatedRows(plan) + Σ Cost(child)
```

它偏向减少中间结果规模，但这里没有统一表达键宽、构建与探测的不同 CPU 成本、内存压力和状态合并成本。基数估计（Cardinality Estimation）会使用表行数、过滤样本及主键信息，也存在固定选择率和其他启发式；例如有分组键的聚合，在当前部分估计路径中直接沿用输入行数，仍有细化空间。

连接顺序确定后，实现选择还会识别等值键，设置 `useHashJoin` 等属性；满足索引及规模条件时，也可以采用索引嵌套循环连接（Index Nested Loop Join）。当前相关分支包含 `20 * numRowsRight < numRowsLeft` 这样的启发式，而不是把所有物理算法统一放进一个细粒度代价搜索。[`OptimizeImplementations.cpp`][implementation] 是分析此类决策的入口。

进入子操作层后，状态结构特化、局部复用、字段读取位置调整、执行步骤组织和并行化继续改写程序。LLVM 接手时，主要算法与数据流边界已经形成。它能优化已有循环和计算，却不能自动纠正一个导致巨大中间结果的 Join 顺序。

## 6. 实测验证：一次关闭特化的崩溃，与 TPC-H SF1 的编译账本

把源码机制放进 Docker 容器真实跑起来，立刻撞出了两份单靠静态读代码绝不会意识到的硬事实：一份暴露了多层编译器在非默认路径上的脆弱性，另一份则直接算清了查询编译在中小规模数据上的时间账。

### 6.1 关闭 `Specialize` 触发 LLVM 降低崩溃：多层编译器的维护暗礁

默认 `LINGODB_SUBOP_OPT` 为 `ReuseLocal,Specialize,PullGatherUp,Compression`。尝试只摘掉 `Specialize` 来观察未特化状态的行为时，开篇那条 4×3 SQL 的 Join 退回基础 `HashMultiMap` 路径，并在降低到 LLVM 方言时直接报错退出（开关快照两次运行均返回退出码 1，默认配置两次均成功）：

```text
'llvm.getelementptr' op expected index 1 indexing a struct to be constant
BACKEND: Could not lower module to llvm dialect
```

翻查失败前的控制流快照，可以发现 `HashMultiMap` 的某个状态结构体字段索引在生成阶段就变成了非编译期常量。这一现象精准揭示了查询编译器相比传统算子引擎的隐蔽工程代价：**在算子解释器里，两条实现分支彼此独立；而在多层 IR 降级管线里，哪怕一条很少被默认配置走到的中间路径（`HashMultiMap`），只要上下游 pass 对结构体字段布局的隐式约定稍微错位，就会在几层之后的 LLVM 验证器里轰然引爆。**

### 6.2 TPC-H SF1 实测：1.28 秒编译耗时 vs 0.65 秒执行耗时

在独立构建的 TPC-H SF1 基准测试中（`lineitem` 6,001,215 行，4 线程绑定同一 NUMA 节点的四个物理核心，关闭快照，每条查询 3 次预热 + 10 次正式采样，22 条查询共 220 次采样零失败且结果全部校验通过），每次请求完整经历“编译 + 执行”的时间账本如下：

| 指标 | Q1 的 10 次中位数 | 22 条查询各自中位数之和 |
| --- | ---: | ---: |
| 引擎执行时间 | 32.688 ms | 646.950 ms |
| 引擎各编译阶段计时之和 | 46.035 ms | 1287.708 ms |
| 客户端往返时间 | 83.657 ms | 2056.228 ms |

（注：右列为 22 条查询各自中位数之和，且部分查询在共享主机上存在波动，如 Q12 执行时间 CV 约 38.7%。）

这组数字非常直观：**在 600 万行规模的 TPC-H SF1 上，纯编译时间（1.288 秒）几乎是真正跑数据时间（0.647 秒）的两倍！** 哪怕在计算最规整的 Q1 上，编译也吃掉了 46 ms，高于 32.7 ms 的执行耗时。

## 7. 查询编译的架构反思：什么时候 MLIR + LLVM 才真正划算？

把前面五节的源码机制和第六节的实测数字拼在一起，就能看清查询编译引擎在真实 OLAP 工程里的完整取舍边界：

1. **纯“每次现编 LLVM”对亚秒短查询天然吃亏，必须配分层自适应执行**：当表只有几百万行、算子执行只需要十几毫秒时，走完 50 多个 MLIR pass 再过 LLVM 优化后端，编译税直接盖过执行收益。这正是 Umbra / HyPer 后续引入**字节码虚拟机零延迟起步 + 按热点异步切换 LLVM 机器码**（详见[《查询执行范式演进精读》]({{< relref "2026-10-22-db-papers-query-execution-vectorization-and-jit.md" >}})）的物理根源，也是向量化引擎（如 StarRocks/DuckDB）只对热点表达式做轻量 JIT、保留预编译列式算子骨架的务实原因。
2. **MLIR 多层抽象的真正红利不在单算子指令数，而在“跨算子状态融合”**：像 `GroupJoin` 把聚合状态直接嵌进 Join 哈希槽位省掉二次探查，或者把 Join 匹配后的 `a.v * b.w` 与预聚合更新拧进同一个紧凑循环，这类跨越逻辑边界的状态重组，在手写 C++ 向量化引擎里往往意味着爆炸式的模板组合，而 MLIR SubOperator 层把它们变成了可组合、可检验的 IR 改写规则。
3. **优化器代价模型决定上限，LLVM 只负责兑现下限**：LingoDB 当前的 `Plan` 代价模型仍以 `EstimatedRows + Σ Cost(child)` 为主、部分分组基数沿用输入行数；一旦关系层挑错 Join 顺序或漏算局部预聚合合并成本，哪怕后端生成最极致的机器码也救不回来。

## 8. 复现入口与源码基线

在已编译好 LingoDB（Linux Release 构建）的环境中，可用如下命令抓取开篇 SQL 的全部编译快照（将 `$LINGODB_BIN` 与 `$SMOKE_DB` 替换为本地二进制与数据库目录）：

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

跟读快照时，按 `detailed-snapshot-info.json` 依次对照 `relalg-optimize-implementations`、`to-subop`、`subop-specialize`、`subop-specialize-parallel` 与 `lower-subop-to-cf` 五个边界即可快速定位状态变换（注意文本快照序列化会剥离表上的 `meta` 统计对象，用 `mlir-db-opt` 单独重放时需额外留意目录元数据）。

| 问题 | 固定版本源码入口 |
| --- | --- |
| 整体编译与执行顺序 | [Execution.cpp][execution]、[LLVMBackends.cpp][llvm-backend] |
| 关系优化 pass 顺序与聚合简化 | [RelAlg/Passes.cpp][relalg-passes]、[SimplifyAggregations.cpp][simplify-aggr] |
| 聚合与 Join 如何拆成子操作 | [RelAlgToSubOp.cpp][aggregation]（`performAggregation`、`translateHJ`、`GroupJoinLowering`） |
| 子操作、状态及引用类型的定义 | [SubOperatorOps.td][subop-definitions] |
| 状态结构特化 | [SpecializeSubOpPass.cpp][subop-specialize] |
| 执行步骤及并行状态 | [OrganizeExecutionStepsPass.cpp][execution-steps]、[ParallelizePass.cpp][parallelize]、[SpecializeParallelPass.cpp][parallel-specialize] |
| 子操作降低为循环及内存访问 | [SubOpToControlFlow.cpp][subop-to-cf] |
| 预聚合及 Join 索引的运行时算法 | [PreAggregationHashtable.cpp][preaggr-runtime]、[LazyJoinHashtable.cpp][join-runtime] |
| Join 搜索、估算、代价与实现选择 | [OptimizeJoinOrder.cpp][join-order]、[QueryGraph.cpp][query-graph]、[utils.h][plan-cost]、[OptimizeImplementations.cpp][implementation] |

> **源码基线与实验环境**：本文基于 `lingo-db/lingo-db` 提交 [`fab813e8`][lingodb-commit]（默认 CPU/LLVM 后端），对照源码版本为 PostgreSQL [`126976a8`](https://github.com/postgres/postgres/commit/126976a8ffcfa47f40d3df09243ebf4606001912) 与 StarRocks [`f977b53c`](https://github.com/StarRocks/starrocks/commit/f977b53c13eab90425f552675f3b3463ada8b2fc)。TPC-H SF1 实测运行于 Ubuntu 24.04 Docker 容器、Clang/LLVM/MLIR 20.1.8、Arrow 24.0.0、Xeon Platinum 8163（共享主机 4 核 NUMA 绑定、数据预热态）。

[lingodb-commit]: https://github.com/lingo-db/lingo-db/commit/fab813e87b9461ca041cf2943d6b03e1f4d1d386
[execution]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/execution/Execution.cpp#L44
[llvm-backend]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/execution/LLVMBackends.cpp#L795
[aggregation]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/RelAlgToSubOp/RelAlgToSubOp.cpp#L2128
[simplify-aggr]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/SimplifyAggregations.cpp#L160
[parallel-specialize]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeParallelPass.cpp#L23
[preaggr-header]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/runtime/PreAggregationHashtable.h#L9
[preaggr-runtime]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/PreAggregationHashtable.cpp#L46
[hash-join]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/RelAlgToSubOp/RelAlgToSubOp.cpp#L1097
[subop-specialize]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/SpecializeSubOpPass.cpp#L36
[join-runtime]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/runtime/LazyJoinHashtable.cpp#L13
[group-join-rule]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeImplementations.cpp#L771
[relalg-passes]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Passes.cpp#L17
[join-order]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeJoinOrder.cpp#L108
[plan-cost]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/compiler/Dialect/RelAlg/Transforms/queryopt/utils.h#L153
[implementation]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/OptimizeImplementations.cpp#L493
[query-graph]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/RelAlg/Transforms/queryopt/QueryGraph.cpp#L299
[subop-definitions]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/include/lingodb/compiler/Dialect/SubOperator/SubOperatorOps.td
[execution-steps]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/OrganizeExecutionStepsPass.cpp
[parallelize]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Dialect/SubOperator/Transforms/ParallelizePass.cpp
[subop-to-cf]: https://github.com/lingo-db/lingo-db/blob/fab813e87b9461ca041cf2943d6b03e1f4d1d386/src/compiler/Conversion/SubOpToControlFlow/SubOpToControlFlow.cpp#L3065
[pg-exec]: https://github.com/postgres/postgres/blob/126976a8ffcfa47f40d3df09243ebf4606001912/src/include/executor/executor.h#L322
[pg-agg]: https://github.com/postgres/postgres/blob/126976a8ffcfa47f40d3df09243ebf4606001912/src/backend/executor/nodeAgg.c#L2627
[sr-driver]: https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/be/src/exec/runtime/pipeline_driver.cpp#L413
[sr-jit]: https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/be/src/exprs/jit/jit_engine.cpp#L75
