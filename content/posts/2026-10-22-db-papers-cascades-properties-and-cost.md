---
title: "查询优化器演进精读：Volcano/Cascades 搜索框架、函数依赖、属性传递与真实 Join 代价"
date: 2026-10-22T12:10:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-cascades-properties-and-cost"
description: "从组合爆炸搜索、物理属性传递非合流反例与简化 I/O 代价公式的 4 倍误判出发，系统精读 Volcano 与 Cascades 搜索框架、Shared-Nothing 零通信并行优化、SQL 三值外连接函数依赖、有限状态自动机顺序推理、SCOPE 并行分区属性格以及即席 Join 真实磁盘缓冲代价模型。"
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "查询优化器", "Cascades", "代价模型"]
series: ["数据库经典论文精读"]
---

> 本系列第 2/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：关系模型与内核架构]({{< relref "2026-10-22-db-papers-relational-model-and-architecture.md" >}}) · [下一篇：外连接重排与子查询去相关]({{< relref "2026-10-22-db-papers-outerjoin-and-subquery-unnesting.md" >}})

关系模型把应用开发者从手写物理导航指针里解放了出来，但复杂度并没有消失，而是全部转移到了查询优化器头上：面对同一条声明式 SQL，怎么在几十毫秒内，从上百亿种等价执行计划里挑出真正跑得最快的那一个？

如果这只是一道普通的图最短路问题，贪心或朴素动态规划早就结束了战斗。可现实里，查询优化器之所以成了数据库内核门槛最高的模块之一，是因为搜索、属性推导和代价估算三件事彼此咬合，哪一环出偏都会连累全局。

先看搜索规模。单算 \(n\) 张表的稠密树（Bushy Tree，允许左右子树各自先连接再合并）连接次序，形态数就高达 \(\frac{(2n-2)!}{(n-1)!}\)。当 \(n = 10\) 时，这个数字已经超过 \(1.76 \times 10^{10}\)；再叠加上聚合提前下推、外连接重排和多种物理算子，穷举很快就会撑爆内存。更麻烦的是，子计划的优劣高度依赖上层上下文：一个单看略贵的 `IndexScan` 或 `MergeJoin`，只要输出流刚好按 `(a)` 有序，就能帮上层 `GROUP BY a` 省掉一次昂贵的全局外部排序。

顺着这条思路往下走，问题还会再多出两层。为了准确识别“免排序”和“免重分区”，优化器得在百万个候选节点上推导排序、分组和哈希分区属性。可一旦混入 SQL 的 `NULL`、外连接或顺序敏感的依赖规则，看似严密的推导就会漏掉最优计划，甚至产出错误结果。到了最后的打分环节，哪怕搜索框架和属性引擎都没出差错，代价模型（Cost Model）照样可能拖后腿。如果它只拿“读写磁盘总页数”估算、忽略多页缓冲对寻道和旋转延迟的非线性影响，就会挑出比真实最优慢 4 倍以上的计划。

在展开本篇精读的七篇经典论文之前，先在白板上推演两个真实反例，直观感受属性推理和代价估算里的棱角。

---

## 白板推演：两道让朴素优化器失手的反例

### 反例一：顺序属性归约顺序颠倒，多排几十 GB 数据

假设底层算子刚扫完主键索引，输出流严格按列 `(a)` 升序排列；上层的 `MergeJoin` 或 `ORDER BY` 要求输入按 `(a, b, c)` 排序。与此同时，优化器从主键和等值谓词里知道了两条函数依赖（Functional Dependencies, FD，即一个列的值唯一决定另一个列的值）：

$$a \to b, \qquad \{a, b\} \to c$$

直觉上很好判断：既然每个确定的 `a` 唯一决定了 `b`，确定的 `(a, b)` 又唯一决定了 `c`，那任意两行 `a` 相等的元组，`b` 和 `c` 必然完全相等。也就是说，按 `(a)` 排好序的数据流天然就已经按 `(a, b, c)` 排好序了，根本不需要再插 `Sort` 算子。

早期商用优化器（例如 Simmen 等人在 IBM DB2 里实现的算法）用“逆向消去被决定属性”的重写归约法，去检查 `(a)` 能不能满足 `(a, b, c)`。把两条不同的套用顺序写到白板上，麻烦立刻露出来：

```text
目标排序要求：(a, b, c)    已知输入有序：(a)    已知 FD：{ a -> b,  (a, b) -> c }

路径 A（先用 (a, b) -> c）：
  (a, b, c)  --[因前缀存在 a, b，消去 c]-->  (a, b)  --[因前缀存在 a，消去 b]-->  (a)  ✅ 匹配成功，免除 Sort！

路径 B（先用 a -> b）：
  (a, b, c)  --[因前缀存在 a，直接消去 b]-->  (a, c)  --[剩余 FD (a, b) -> c 找不到 b！]-->  卡死在 (a, c) ❌ 误判不满足！
```

仅仅因为先用了 `a -> b` 把中间桥梁 `b` 提前抹掉，重写过程就卡死在了 `(a, c)` 上。数学上把这种“换个规则顺序就得出不同终点”的现象叫**非合流性（Non-Confluence）**。结果优化器误判顺序不满足，白白往计划树里塞了一个全量 `Sort`。这正是后面 Neumann 与 Moerkotte（`#13`）用确定有限状态自动机解决的顽疾。

### 反例二：只数读写页数的代价模型，挑出慢 4.14 倍的物理连接

再看代价估算。假设有两张无索引基表 \(R\) 和 \(S\)，每张表大小都是 `10 MB`。按 `8 KB` 页算，各占 `1,250` 页；内存中建哈希表有膨胀系数 \(F = 1.2\)，整张表装进哈希表需要 `1,500` 页（`12 MB`）。现在系统给这条即席连接分配了 `13 MB`（`1,625` 页）缓冲内存。

如果优化器用的是教科书里最常见的“只数磁盘页传输次数（Transfer-only）”公式，结果会怎样？这里 `13 MB > 12 MB` 足够把整张 \(R\) 一次装进内存。无论是 Hybrid Hash Join，还是给内存分块建哈希表的 Nested Block Join（NBJ），两张表都只需各读一遍，总传输页数同为 `1,250 + 1,250 = 2,500` 页。简化模型会判定两者打平，或者随手挑出默认每分区只留 1 页缓冲的 Hybrid Hash。

可 Haas 等人（`#06`）拿真实磁盘参数（寻道 `9.5 ms`、旋转等待 `8.3 ms`、单页传输 `2.6 ms`）算完细账后，结果差了一大截。朴素分配下的 Hybrid Hash 实耗高达 `27.3 s`。反观 NBJ，它把多余的 `1 MB`（`125` 页）全拨给 \(S\) 表做连续大块预读，将 \(S\) 的随机寻道与旋转次数从 `1,250` 次压到了 `10` 次，总耗时只要 `6.6 s`。粗粒度公式直接造成了 **4.14 倍**的误判。

带着这两道反例，下面沿着“搜索框架 → 属性与依赖代数 → 物理 I/O 代价”三层阶梯，依次拆解七篇经典论文。

---

## 搜索框架演进：从 Volcano、Cascades 到零通信分布式并行优化

自从 System R（Selinger 1979）开启自底向上动态规划之后，新算子和新语法越来越多，优化器骨架也经历了三次关键跃迁。它从手写死循环出发，先后走向两阶段规则生成器、按需探索任务栈，以及集群零通信分区搜索。下图汇总了从 EXODUS MESH 到 Volcano、Cascades 和 Shared-Nothing MPQ 的控制流演进：

![查询优化器搜索框架演进：从 Volcano 双阶段 Memo 到 Cascades 按需任务栈与零通信并行拆分](/images/diagrams/paper-opt-volcano-to-cascades.svg)

### Graefe & McKenna (ICDE 1993)：Volcano 优化器生成器——逻辑/物理解耦与有向动态规划 {#paper-03}

- **论文来源**：Goetz Graefe, William J. McKenna, *The Volcano Optimizer Generator: Extensibility and Efficient Search*, IEEE ICDE 1993, pp. 209–218 · [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/the-volcano-optimizer-generator--extensibility-and-efficient-search.pdf)（核心搜索伪代码 `FindBestPlan` 见 PDF p. 4–5 `Figure 2`；与前代 EXODUS 优化耗时及计划质量对比见 PDF p. 7–8 `Figure 4`）。

在 Volcano 之前，Graefe 参与的第一代可扩展优化器生成器 **EXODUS** 用一张叫 `MESH` 的全局图来驱动规则重写，却在复杂查询上慢得难以接受。病根出在它没有分开“逻辑算子”和“物理算法”：每个 `MESH` 节点把逻辑连接 `Join` 和具体物理实现 `HybridHashJoin` 揉在了一起。底层子树每靠规则衍生出一种新形态，上层所有父节点都得被迫重新匹配和算账（Re-analysis），带来大量重复劳动：

> "First, Volcano makes a distinction between logical expressions and physical expressions. In EXODUS, only one type of node existed in the hash table called MESH, which contained both a logical operator such as join and a physical algorithm such as hybrid hash join." *(PDF p. 6)*

Volcano 把这件事理顺了，确立了延续至今的三大抽象（PDF p. 2–4）：

1. **逻辑代数与变换规则（Logical Algebra & Transformation Rules）**：只描述查询“算什么”，例如 `Join(A, B)` 等价于 `Join(B, A)`，等价表达式放进同一个逻辑等价类（Equivalence Class）。
2. **物理代数与实现规则（Physical Algebra & Implementation Rules）**：描述“怎么算”，比如把逻辑 `Join` 映射到物理 `HashJoin` 或 `MergeJoin`。
3. **物理属性强制器（Enforcers）**：本身不改变逻辑语义、专门用来补齐物理属性（如排序顺序、数据位置）的物理算子，最典型的是 `Sort` 和并行洗牌 `Exchange`。这样逻辑重写规则就不用操心物理排序，物理算子也只需声明自己对输入的属性要求。

在搜索引擎层，Volcano 放弃了 System R 自底向上填满整张表的做法。它改为自顶向下的**有向动态规划（Directed Dynamic Programming，`Figure 2`，PDF p. 4–6）**。核心入口 `FindBestPlan(LogExpr, PhysProp, Limit)` 接收三个参数：目标逻辑等价类、父算子索要的物理属性向量 `PhysProp`，以及分支定界代价上限 `Limit`。备忘录（Memo）哈希表按二元组 `(EquivalenceClass, PhysProp)` 索引，记录三种状态：

- 如果已经算出满足该属性的最优计划，直接 \(O(1)\) 返回；
- 如果之前以某个代价上限 `PrevLimit >= Limit` 搜过且确认无解，直接剪枝失败（负结果记忆化）；
- 如果当前等价类正处于递归展开途中（`in-progress` 标志），立刻阻断，防止双向交换律规则（\(A \bowtie B \leftrightarrow B \bowtie A\)）绕成死循环。

展开等价类时，算法分物理实现和 Enforcer 两条竞标路径（PDF p. 5–6），核心骨架浓缩如下：

```python
def FindBestPlan(equiv_class, req_prop, cost_limit, excl_prop=None):
    entry = Memo.lookup(equiv_class, req_prop)
    if entry.has_winner():
        return entry.best_plan if entry.best_cost <= cost_limit else None
    if entry.failed_limit >= cost_limit or equiv_class.in_progress:
        return None  # 负结果记忆化剪枝 + 双向交换律防环

    best_plan, best_cost = None, cost_limit
    # 路径 1：枚举物理实现规则（如 HashJoin / MergeJoin）
    for expr in equiv_class.logical_members:
        for phys_op in matching_implementation_rules(expr, req_prop, excl_prop):
            rem_limit = best_cost - phys_op.local_cost()
            child_plans = optimize_children(phys_op, rem_limit)
            if child_plans and total_cost(phys_op, child_plans) < best_cost:
                best_plan, best_cost = build_plan(phys_op, child_plans), total_cost(...)

    # 路径 2：插入物理强制器 Enforcer（如 Sort），并传入 excl_prop 防止底下再垫 MergeJoin
    for enforcer, relaxed_prop in matching_enforcers(req_prop, excl_prop):
        sub_plan = FindBestPlan(equiv_class, relaxed_prop,
                                best_cost - enforcer.cost(), excl_prop=req_prop)
        if sub_plan and sub_plan.cost + enforcer.cost() < best_cost:
            best_plan, best_cost = attach(enforcer, sub_plan), sub_plan.cost + enforcer.cost()

    Memo.record(equiv_class, req_prop, best_plan, best_cost, cost_limit)
    return best_plan
```

留意第 17–19 行的排除属性向量（`excl_prop`，Excluding Physical Property Vector）。当上层已经决定插一个 `Sort(a)` 时，递归向同一等价类求无序子计划会显式禁止子搜索再挑出天然按 `(a)` 排序的算子，免得把已经排好序的流再塞进 `Sort` 底下白排一遍。

论文在 Sun SparcStation-1（约 12 MIPS）上测了 2 至 8 张表的连接查询（PDF p. 7–8）。Volcano 整个搜索工作区内存不到 `1 MB`，复杂查询优化耗时比 EXODUS 快出约一个数量级。同时在 4 表以上场景里，它完整保留了有趣顺序（Interesting Orders），找到了代价更优的物理计划：

> "For more complex queries, the EXODUS' and Volcano's optimization times differ by about an order of magnitude." *(PDF p. 8)*

不过 Volcano 留下了一个明显的短板：它的执行被硬切成了两阶段（Two-Phase Separation）。第一阶段完全不看物理需求和代价上限，先把所有逻辑变换规则跑到底，穷举出整张 Memo 等价网；第二阶段才调 `FindBestPlan` 做物理搜索。只要规则库里加上谓词代数变换、子查询展开或聚合移动，第一阶段的逻辑等价表达式就会迅速膨胀。

### Goetz Graefe (IEEE Data Eng. Bull. 1995)：Cascades 框架——按需探索任务栈与紧致分支定界 {#paper-01}

- **论文来源**：Goetz Graefe, *The Cascades Framework for Query Optimization*, IEEE Data Engineering Bulletin 18(3), 1995, pp. 19–29 · [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/the-cascades-framework-for-query-optimization.pdf)（六类核心优化任务状态转移图见 PDF p. 2–3 `Figure 1`）。

1995 年，为了给 Tandem NonStop SQL 和微软 SQL Server 打造下一代工业级优化器，Graefe 推出了 **Cascades**。他用纯 C++ 面向对象基类（`OP-ARG`、`RULE`、`EXPR`）取代了 Volcano 晦涩的代码生成器，更关键的是废除了 Volcano 的两阶段切分（PDF p. 1, 3–4）：

> "In the Cascades optimizer, this separation into two phases is abolished, because it is not useful to derive all logically equivalent forms of all expressions, e.g., of a predicate. A group is explored using transformation rules only on demand, and it is explored only to create all members of the group that match a given pattern." *(PDF p. 3)*

Cascades 把递归函数调用拆解成一个显式的**后进先出（LIFO）面向对象任务栈（Task Stack，`Figure 1`）**，靠六种职责单一的微任务推动 Memo 图演化：

1. **`Optimize Group` 与 `Optimize Expression`**：针对 `(Group, RequiredProp, CostLimit)` 寻找最优物理计划，遍历组内逻辑表达式，按承诺值（`Promise`）从高到低压入规则任务。
2. **`Explore Group` 与 `Explore Expression`（按需模式匹配探索）**：假设某条高层规则只在左子组里存在 `GroupBy` 时才能触发，它不会把左子组的所有等价形式全展开，而是发一个带目标模式（Pattern）的 `Explore Group` 任务，只唤醒能拼出该模式的变换规则。每个 Memo 组维护一份模式记忆位图（`Pattern Memory`），记住哪些模式已经探索过，避免重复干活。若新表达式经自底向上哈希查重 `(Operator, InputGroups)` 发现两个组其实等价、触发组合并（Group Merge），两者的模式记忆位图也会同步合并以守住不变量（PDF p. 4, 7–8）。
3. **`Apply Rule` 与 `Optimize Inputs`（协程化逐输入动态收紧上界）**：当 `Apply Rule` 产出多输入物理算子时（比如双输入 `HashJoin`，本地算子开销 \(C_{\text{local}} = 10\)，父任务总预算上限 \(L = 100\)），`Optimize Inputs` 不会一口气拿宽松上限同时去搜两个子组，而是像协程一样每优完一个输入就回来算一次账：
   - 优化左输入 \(G_1\) 时，传入初始预算 \(L_1 = 100 - 10 = 90\)；假设 \(G_1\) 返回真实最优代价 \(C_1^* = 65\)；
   - `Optimize Inputs` 再次被唤醒，马上算出右输入 \(G_2\) 剩下的可用预算只有 \(L_2 = 100 - 10 - 65 = \mathbf{25}\)。只要 \(G_2\) 里某个分支局部代价超过 `25`，当场剪枝淘汰：

> "Each time after an input has been optimized, the optimize inputs task obtains the best execution cost derived, and derives a new cost limit for optimizing the next input. Thus, pruning is as tight as possible." *(PDF p. 5)*

把这六类任务在 LIFO 栈上的进出顺序摊开，就能看清 Cascades 怎么用纯循环消掉深层递归，并按需唤醒规则：

```text
[栈顶 LIFO 演进轨迹：优化顶层连接组 G0，初始预算 Limit = 100]
1. Push OptimizeGroup(G0, prop=∅, limit=100)
2.   -> Pop 并压入 OptimizeExpr(Join(G1, G2))
3.   -> 按 Promise 高低选出规则：假设“聚合下推穿过连接”要求 G1 内存在 GroupBy 模式
4.   -> Push ExploreGroup(G1, pattern=GroupBy(*))   # 仅按需探索匹配模式，检查 G1.PatternMemory！
5.   -> Push ApplyRule(HashJoinRule, Join(G1, G2))  # 产出物理算子 HashJoin(G1, G2), local_cost = 10
6.   -> Push OptimizeInputs(HashJoin(G1, G2), rem_limit = 90, next_child = 0)
7.      * 第 1 次唤醒：先压入子任务 OptimizeGroup(G1, limit = 90)，自身保留在栈底等待；
8.      * G1 完成后返回最优子代价 C1* = 65；
9.      * 第 2 次唤醒 OptimizeInputs：实时扣减预算 rem_limit = 90 - 65 = 25，
          压入 OptimizeGroup(G2, limit = 25) —— 凡局部开销 > 25 的 G2 候选当场剪枝！
```

除此之外，Cascades 还把谓词提升成一等算子（不再塞在黑盒参数结构体里），并允许同一个算子同时开启 `is-logical` 和 `is-physical` 标志。它把规则过滤分成两步：探索前先看轻量的启发式排序函数 `Promise`（`<= 0` 直接跳过），绑定子树后再跑精确语义守卫 `Condition`。同时配上 `FUNCTION-RULE` 与 `LEAF-OP` / `TREE-OP`，用来通配任意深度的谓词树（PDF p. 6–9）。今天大多数主流分布式和分析型优化器都沿用了这套任务栈骨架。其中包括微软 SQL Server、Greenplum Orca、CockroachDB，以及 Apache Calcite、TiDB、StarRocks 和 Doris。

### Trummer & Koch (2015)：Shared-Nothing 架构上的零通信并行查询优化 {#paper-02}

- **论文来源**：Immanuel Trummer, Christoph Koch, *Parallelizing Query Optimization on Shared-Nothing Architectures*, arXiv:1511.01768v1 (VLDB 2016), EPFL · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/parallelizing-query-optimization-on-shared-nothing-architectures.pdf)（受限幂集笛卡尔积构造伪代码 `AdmJoinResults` 见 PDF p. 6–7；百节点 Spark 集群扩展性实验见 PDF p. 11 `Figure 1–2`）。

单机多核上的并行 Cascades 或并行动态规划，靠的是共享内存里的全局锁或无锁 Memo 表。可到了 Spark、Presto 这类跑在几十台无共享（Shared-Nothing）机器上的系统里，单机方案行不通了。不管是自动生成的 20 表连接，还是需要同时权衡执行时间、云主机租费和内存峰值（保留整条帕累托前沿 Pareto Frontier）的多目标优化，都没法把共享 Memo 直接搬上集群。答案很现实：Memo 条目数随表数 \(n\) 呈指数增长 \(O(2^n)\)，跨节点序列化并同步 Memo 的网络洗牌开销，比单机自己重算还要慢上百倍。

Trummer 与 Koch 换了一条完全相反的极简思路，称为 **MPQ（Massively Parallel Query Optimization）**。它把一整条查询的搜索空间静态切成 \(m = 2^l\) 份互不重叠的顺序约束分区。每个 Worker 节点只领 1 份，全程零网络通信，在本地独立跑完动态规划，最后只把各节点的单个最优解（或帕累托集合）汇总到一起（PDF p. 2–3）：

> "instead of decomposing the query optimization problem into many small optimization tasks, we realize the most coarse-grained problem decomposition possible: the optimization of one query is mapped into exactly one task per worker node." *(PDF p. 2)*

> "This would lead to huge communication overhead on shared-nothing architectures (e.g., the size of the memotable is exponential in the query size) while our algorithm does not require any communication between workers." *(PDF p. 3)*

这里有个关键前提：如果每个 Worker 照样把 \(2^n\) 个表子集全枚举一遍、只在拼装时跳过违规连接，那内存和耗时都降不下来。MPQ 巧妙的地方在于设计了两组互不相交的局部顺序约束，让每个 Worker 从一开始就只生成合法子集，连违规中间状态的内存都不分配（PDF p. 5–9）：

- **左深树（Left-deep Plans，最多 \(m \le 2^{\lfloor n/2 \rfloor}\) 个节点）**：把前 \(2l\) 张表两两配对。Worker 的 `partID` 第 \(i\) 位若为 `0`，就要求连接序列里 \(Q_{2i} \prec Q_{2i+1}\)（\(Q_{2i}\) 必须先于 \(Q_{2i+1}\) 参与连接）；若为 `1` 则反过来 \(Q_{2i+1} \prec Q_{2i}\)。对一对表 \(\{Q_1, Q_2\}\) 而言，原本有 4 个子集，一旦限定 \(Q_1 \prec Q_2\)，单元素子集 \(\{Q_2\}\) 永远不可能作为合法左深前缀出现，合法子集直接从 `4` 个降成 `3` 个（\(\emptyset, \{Q_1\}, \{Q_1, Q_2\}\)）。
  拿 4 张表、4 个 Worker（\(l = 2\)）的例子看最清楚（`Example 2`，PDF p. 6）。两对比特分别约束 \((Q_1, Q_2)\) 和 \((Q_3, Q_4)\) 的先后顺序，整道查询被不重不漏地拆成 4 个独立工作包：

| Worker `partID` | 解码出的局部先后约束 | 第 1 组受限幂集 \(P_1\) | 第 2 组受限幂集 \(P_2\) | `AdmJoinResults` 笛卡尔并集规模 |
| :--- | :--- | :--- | :--- | :--- |
| `00`（Worker 0） | \(Q_1 \prec Q_2,\; Q_3 \prec Q_4\) | \(\{\emptyset, \{Q_1\}, \{Q_1, Q_2\}\}\) | \(\{\emptyset, \{Q_3\}, \{Q_3, Q_4\}\}\) | \(3 \times 3 = \mathbf{9}\) 个子集（省去 7 个） |
| `01`（Worker 1） | \(Q_1 \prec Q_2,\; Q_4 \prec Q_3\) | \(\{\emptyset, \{Q_1\}, \{Q_1, Q_2\}\}\) | \(\{\emptyset, \{Q_4\}, \{Q_3, Q_4\}\}\) | \(3 \times 3 = \mathbf{9}\) 个子集（省去 7 个） |
| `10`（Worker 2） | \(Q_2 \prec Q_1,\; Q_3 \prec Q_4\) | \(\{\emptyset, \{Q_2\}, \{Q_1, Q_2\}\}\) | \(\{\emptyset, \{Q_3\}, \{Q_3, Q_4\}\}\) | \(3 \times 3 = \mathbf{9}\) 个子集（省去 7 个） |
| `11`（Worker 3） | \(Q_2 \prec Q_1,\; Q_4 \prec Q_3\) | \(\{\emptyset, \{Q_2\}, \{Q_1, Q_2\}\}\) | \(\{\emptyset, \{Q_4\}, \{Q_3, Q_4\}\}\) | \(3 \times 3 = \mathbf{9}\) 个子集（省去 7 个） |

  `AdmJoinResults` 直接对两组大小为 `3` 的局部幂集做笛卡尔积并集，一次构造出全部 `3 × 3 = 9` 个合法子集（相对全量 \(2^4 = 16\) 省去近一半），连判别分支都不用跑。每多加一层二分约束（Worker 翻倍），单机需保存的中间子集数与 DP 时间复杂度都按 \((3/4)^l\) 指数衰减。
- **稠密树（Bushy Plans，最多 \(m \le 2^{\lfloor n/3 \rfloor}\) 个节点）**：在分叉树上，两张表落在左右两棵独立子树时没法说谁先谁后。作者把表每 3 张编成一组，定义三元树路径偏序 \(Q_x \preceq Q_y \mid Q_z\)：从叶节点 \(Q_z\) 往根节点走的路径上，\(Q_x\) 接入的层级不晚于 \(Q_y\)。翻转一个比特切换 \(x, y\)，就能把任意稠密树不重不漏地二分（排除同时含 \(\{Q_z, Q_y\}\) 却不含 \(Q_x\) 的子集，每组 8 个子集剩 7 个）。这样单节点内存按 \((7/8)^l\)、枚举时间按 \((21/27)^l\) 衰减。论文还用整数规划证明：在固定大小局部约束模板的零通信方案里，\((3/4)\) 和 \((7/8)\) 已经达到理论下界（Theorem 4 & 5，PDF p. 8–9）。

在 100 节点 Spark 1.5 集群（最多 256 个并发 Executor）上的实测验证了这套无锁拆分的效果（PDF p. 10–12）。其中 128 个 Worker 将 24 表左深树优化提速 **8.1 倍**，64 个 Worker 将 18 表稠密树优化提速 **4.8 倍**。而在单子集需维护数十个帕累托计划的 20 表多目标优化（\(\alpha = 10\%\) 近似剪枝）上，256 个 Worker 达到了 **9.4 倍**加速。

---

## 物理属性与函数依赖推理：从三值外连接 FD 图、有限自动机到并行分区格

Cascades 搭好了按需搜索的骨架。可决定优化器能不能认出“免排序 MergeJoin”和“免洗牌分布式 GroupBy”的，是贯穿整棵计划树的函数依赖（FD）与结构物理属性（Structural Properties）推理引擎。下图汇总了 Paulley 外连接严格与松弛 FD 传播、Neumann 确定有限自动机（DFSM）4 字节状态编码，以及微软 SCOPE 全局分区与局部排序/分组非对称蕴含格的协同脉络：

![物理属性与函数依赖传递全景——三值外连接 FD 过滤、DFSM 状态机与 SCOPE 并行结构属性格](/images/diagrams/paper-opt-fd-order-partition-traits.svg)

### Glenn Paulley (Waterloo PhD Thesis 2000)：SQL 多重集、三值逻辑与外连接下的函数依赖推理 {#paper-12}

- **论文来源**：Glenn Norman Paulley, *Exploiting Functional Dependence in Query Optimization*, PhD Thesis, University of Waterloo, 2000 · [原始 PDF（共 334 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/%5Bthesis%5D-exploiting-functional-dependence-in-query-optimization.pdf)（松弛依赖传递律失效反例见 PDF p. 60 `Figure 2.1`；过程化推导符号表见 PDF p. 170 `Table 3.3`；嵌套循环排序拼接错误见 PDF p. 254 `Figure 5.2`）。

在纯集合数据库教材里，Armstrong 公理（自反律、增广律、传递律）简洁干净：既然主键 `P.PartID` 决定 `P.Description`，查询里写 `GROUP BY P.PartID, P.Description` 就可以安全删掉冗长的 `P.Description`（PDF p. 24）：

> "P.PartID is the key of the Part table there exists the functional dependency P.PartID −→ P.Description. Consequently grouping the intermediate result by both columns is unnecessary—grouping the rows by P.PartID alone is sufficient." *(PDF p. 24)*

可一旦进到真实的 ANSI SQL 世界，这套规则马上就变脆了。多重集允许重复行，许多方言的 `UNIQUE` 约束允许存在多行 `NULL`，外连接还会批量制造全 `NULL` 补空行。这时直接套用 Armstrong 传递律，就会改写出错误结果。Paulley 在这部 334 页的博士论文里，把目标对准了带 `NULL` 三值逻辑和外连接的 SQL 多重集。他首次建起严密的**扩展函数依赖图（Extended FD-Graph）**理论（PDF p. 58–62, 87）。它的核心落在三个关键边界上：

1. **严格依赖（Strict FD, \(X \to Y\)）与松弛依赖（Lax FD, \(X \mapsto Y\)）的分水岭**：
   严格依赖 \(X \to Y\) 要求哪怕两行在 \(X\) 列同为 `NULL`（按 `GROUP BY` 判等语义视为相等），它们的 \(Y\) 列也必须一致，常见来源是等值过滤谓词或单表非空主键。松弛依赖 \(X \mapsto Y\) 则跳过含 `NULL` 的行，只约束两侧都非空的值，代价是直接丢掉了无条件传递律。看一个两行反例（`Figure 2.1`，PDF p. 60）：设表 `R(X, Y, Z) = {(1, NULL, 10), (1, NULL, 20)}`。这里 \(X \to Y\) 严格成立（两行 `X=1` 对应的 `Y` 都是 `NULL`），同时 \(Y \mapsto Z\) 松弛成立（压根没有非空 `Y` 违反规则）；可拼在一起看，`X = 1` 却对应了 `Z = 10` 和 `Z = 20` 两个值，\(X \mapsto Z\) 直接失效。论文 `Lemma 2` 严格证明：只有中间桥梁属性集 \(Y\) 静态保证非空（Definite）时，依赖链才能安全传递。

2. **跨越 `LEFT OUTER JOIN` 补空屏障的可空性判据 \(\eta(p, X)\)（PDF p. 109–110, 191）**：
   算 `R LEFT JOIN S ON p` 时，右侧补空表 \(S\) 原本的主键严格依赖 \(S.C \to S.D\) 还能继续保住吗？乍看所有未匹配的 \(R\) 行都会在右侧补成 `(NULL, NULL)`，似乎会冲毁依赖。细想一下会发现，补出来的全都是整齐划一的 `(S.C = NULL, S.D = NULL)`；唯一能把严格依赖 \(S.C \to S.D\) 破坏掉的，是某条真实匹配上的 \(S\) 行自己恰好带了 `S.C IS NULL` 且 `S.D = 'foo'`，和补空行撞了车。
   基于这一点，Paulley 给出了充分条件 `Lemma 7`。只要 `S.C` 声明了 `NOT NULL`，或者外连接条件 \(p\) 是空值拒绝的（例如 `ON R.A = S.C` 在 `S.C IS NULL` 时绝不为 `TRUE`，记为 \(\eta(p, \{S.C\}) = \text{true}\)），真实匹配行里就不可能混进 `S.C IS NULL`。于是 \(S.C \to S.D\) 在左外连接输出上依然保持严格依赖。整套图推导复杂度控制在多项式级 \(O(\|V\|^2 + \|E\| \cdot \|P\| \cdot \|V\|)\)（`Claim 37`，PDF p. 191）。

3. **外连接上的空值容忍函数陷阱与嵌套循环伪有序 Bug**：
   如果投影列里出现 `COALESCE(S.x, 0)` 或 `CASE WHEN S.x IS NULL` 这类能“看见并改写补空 `NULL`”的标量函数，选择与投影算子就不能随便跨过外连接交换顺序（`Example 13`，PDF p. 77）。更隐蔽的是 `Figure 5.2`（`Example 34`，PDF p. 253–254）揭露的嵌套循环排序拼接 Bug。看下面两张各两行的极简表：

```sql
-- Department 表：两个不同部门同驻 'Waterloo'（Location 非唯一！）
-- D = { (DeptID=10, Location='Waterloo'), (DeptID=20, Location='Waterloo') }
-- Employee 表：复合索引 (DeptID, EmpID) 保证每个部门内部按 EmpID 升序
-- E = { (DeptID=10, EmpID=105), (DeptID=20, EmpID=101) }

SELECT D.Location, E.EmpID
FROM Department D JOIN Employee E ON D.DeptID = E.DeptID
ORDER BY D.Location, E.EmpID;
```

优化器选用索引嵌套循环连接（Index Nested-Loop Join）：外表沿 `Idx_Location` 升序扫 `Department`，每拿一行部门，就去内表沿复合索引 `(DeptID, EmpID)` 顺序探测员工。不少早期优化器直接把外表的 `(D.Location)` 顺序和内表的 `(E.EmpID)` 顺序拼在一起，宣称连接结果天然按 `(D.Location, E.EmpID)` 有序，顺手删掉顶层 `Sort`。

拿这 2 行数据跑一遍马上穿帮：第一轮 `DeptID=10` 吐出 `('Waterloo', 105)`，第二轮 `DeptID=20` 吐出 `('Waterloo', 101)`。在同一个 `'Waterloo'` 分组里，`EmpID` 从 `105` 倒挂成了 `101`。论文 `Theorem 19`（PDF p. 260–261）证明：只有当外表排序前缀属性在当前外表流里构成严格键值依赖（每个 `Location` 至多出现一行）时，内表的局部顺序才能合法追加到全局顺序尾部。

论文也如实标明了理论上限：这套推导算法保证了完全的可靠性（Soundness，Theorem 5，PDF p. 165）。但依据 Klug 不可判定性定理，任意关系代数表达式上的完备函数依赖闭包在理论上不可判定（PDF p. 135）：

> "Perhaps most importantly, we cannot guarantee that the algorithms below determine all possible dependencies in F+. Klug [162] showed that given an arbitrary relational algebra expression e it was impossible to determine all the dependencies that held in e." *(PDF p. 135)*

这套引擎最终落地在商用数据库 Sybase SQL Anywhere 里，支撑起生产级的 `GROUP BY` 列裁剪、`DISTINCT` 消除与冗余连接裁剪（PDF p. 274）。

### Neumann & Moerkotte (2003)：基于有限状态自动机的高效顺序属性优化框架 {#paper-13}

- **论文来源**：Thomas Neumann, Guido Moerkotte, *An Efficient Framework for Order Optimization*, Reihe Informatik 11/2003, University of Mannheim (VLDB 2004) · [原始 PDF（共 24 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/an-efficient-framework-for-order-optimization.pdf)（顺序 NFSM 与确定化 DFSM 构造见 PDF p. 9 `Figure 1–2`；四步编译预处理流水线见 PDF p. 10 `Figure 3`）。

Paulley 解决了“哪些函数依赖合法存活”，接下来的工程难题落在了单次属性检查的速度和内存上。在动态规划或 Cascades 枚举期间，优化器要对成百上千个中间计划调用数百万次顺序蕴含检查 `contains(deliveredOrder, requiredOrder)` 和新算子顺序推导 `inferNewLogicalOrderings`（PDF p. 3）：

> "Since these two operations are called millions of times during plan generation, they are highly performance-critical. The third crucial parameter is the space requirement for annotating every plan node with its output order." *(PDF p. 3)*

而且正如开头反例一所示，Simmen 等人的传统逆向归约算法不仅每次都要做列表重写，还会因为非合流性，在 `{a -> b, (a, b) -> c}` 上把完全合法的 `(a)` 误判成不满足 `(a, b, c)`（PDF p. 8）：

> "Note that if we applied a → b first, then (a, b, c) would reduce to (a, c) and no further reduction is possible. Hence, the rewrite system induced by their reduction process is not confluent. This problem is not mentioned by Simmen et al., but can have the effect that contains returns false whereas it should return true." *(PDF p. 8)*

Neumann 与 Moerkotte 抓住了问题的关键：经 FD 推导出的等价排序虽然可能有无穷多条，但放到具体某一条查询里并非如此。所有物理算子能产出的顺序集合 \(O_P\)，加上所有上层算子会索要测试的顺序集合 \(O_T\)（合称有趣顺序 \(O_I = O_P \cup O_T\)），都是有限且在编译期静态已知的。

于是他们把运行期昂贵的代数推导，搬到查询开始前做成一次性的**有限状态自动机（FSM）预编译**（PDF p. 6–18）：

1. **按三类依赖严格区分自动机转移边**：
   - 一般函数依赖 \(a \to b\)：只能在前缀已经出现 \(a\) 之后追加 \(b\)（把状态 `(a)` 推到 `(a, b)`），不能抹去 \(a\) 变成 `(b)`。好比按员工工号排好序的表，工号决定部门号，但数据绝没有按部门号全局排好序。
   - 等值连接谓词 \(a = b\)（双向互决）：允许在排序列中自由把 \(a\) 换成 \(b\)，于是 `(a)` 等价于 `(b)`。
   - 常量过滤谓词 \(\emptyset \to a\)（全表列值恒定）：允许在任意排序位置插入 \(a\)。
2. **四步剪枝构造与子集确定化（`Figure 3`，PDF p. 10–17）**：先围绕当前查询的有趣顺序 \(O_I\) 和可能生效的 FD 建出非确定有限自动机（NFSM）。接着做剪枝：用算子过滤器 \(\Omega_N\) 踢掉无关 FD、合并人工辅助节点 \(Q_A\)、截掉超出最长有趣顺序前缀的冗余后缀。最后走标准子集构造法（Subset Construction）转成确定有限状态自动机（DFSM），提前算好两张微型查找表：状态兼容性位向量矩阵（Compatibility Matrix）和 FD 集状态转移表（Transition Table）。

这样一来，计划树上的每个物理算子节点只要存一个 **4 字节整数（`int stateID`）**，就能代表它隐含的成百上千种等价逻辑排序。原本复杂的 `contains` 检查和算子引入新等值谓词后的 `infer` 推导，在搜索热路径上都缩成了两行零分支查表：

```cpp
// PlanNode 仅驻留 4 字节状态号：int orderState;
// 1. 判定当前算子输出顺序 delivered 是否满足父算子要求 required（O(1) 位测试）
inline bool contains(int deliveredState, int requiredOrderIdx) {
    return (compatBitMatrix[deliveredState] & (1ULL << requiredOrderIdx)) != 0;
}

// 2. 经过等值连接或选择谓词（引入新 FD 类 fdClassId）后推导新顺序状态（O(1) 数组寻址）
inline int inferNewOrderings(int inputState, int fdClassId) {
    return fdTransitionTable[inputState][fdClassId];
}
```

在 Athlon XP 1800+ 上的实测给出了非常直观的回报（PDF p. 19–22）。对多表连接的 TPC-R Q8，剪枝把 NFSM 节点从 `376` 压到 `38`、DFSM 状态从 `80` 压到 `24` 个，两张查找表总共只占 `912` 字节，预编译耗时只要 `0.2 ms`。由于剪枝合并了对上层没有区分度的细碎顺序差异，动态规划得以更早剪掉次优子计划：候选子计划从 `200,536` 降到 `123,954`，整体计划生成时间从 `262 ms` 缩到 `52 ms`（提速 5.04 倍）。到了 10 表 \(n+1\) 边的复杂图查询，总优化耗时更是从 `202,832 ms` 降到了 `3,021 ms`（提速 67.14 倍）。

### Zhou, Larson & Chaiken (Microsoft SCOPE)：将分区、排序与分组统一纳入 Cascades 并行搜索 {#paper-14}

- **论文来源**：Jingren Zhou, Per-Åke Larson, Ronnie Chaiken, *Incorporating Partitioning and Parallel Plans into the SCOPE Optimizer*, IEEE ICDE 2010, Microsoft Corp. · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/incorporating-partitioning-and-parallel-plans-into-the-scope-optimizer.pdf)（并行 `Exchange` 拓扑与归并算子见 PDF p. 3 `Fig. 2`；Cosmos 集群生产日志查询优化前后计划对比见 PDF p. 11 `Fig. 3`）。

当数据库从单机走向成百上千台机器的分布式集群，比如微软支撑必应搜索后台的 Cosmos / SCOPE 平台，代价重心完全变了。单机局部 `Sort` 的开销，在跨机器网络洗牌（Repartition / `Exchange`）面前往往微不足道。早期分布式系统常用“两阶段法”省事：先用单机优化器选出一棵最优串行计划，再机械地往算子间插并行 `Exchange`。这种割裂设计压根看不见“多花一点局部排序成本，换取省掉下游跨网重分区”的全局最优解。

微软团队选择在 Cascades 内部，用一套统一的**结构物理属性（Structural Properties）**同时描述串行、并行和混合计划（PDF p. 1–5）：

$$\mathcal{S} = \big\{\; P^\theta \;;\; \{A_1, A_2, \dots, A_n\} \;\big\}$$

前半部分 \(P^\theta\) 刻画全局跨节点的数据分区方式：未分区的单流 \(\bot\)、无规则随机分区 \(\emptyset\)、全节点广播副本 \(\top\)，以及按列集哈希 `Hash(X)` 或按区间切分 `Range(X)`。后半部分 \(\{A_1, \dots, A_n\}\) 按先后顺序刻画每个分区内部的数据流形态，包含局部排序 \(C^o\) 与局部分组 \(C^g\)。比如 \(\{ \{a\}^g, \{b\}^o \}\) 表示分区内相同 `a` 的行已经聚成连续块，且每个 `a` 块内部按 `b` 有序。

读这篇论文最值得记住的，是**局部有序性与全局哈希分区在蕴含方向上刚好相反**（PDF p. 5）。

先看局部排序与分组，它是**由细向粗截断前缀（前强后弱）**。单个分区内的数据按 `(a, b)` 排好序，天然就已经按前缀 `(a)` 排好序，即 \((a, b)^o \Rightarrow (a)^o\)。同理，先按 `a` 分组、再在组内按 `b` 分组，自然保证相同 `(a, b)` 聚在一起；但反过来只把相同 `(a, b)` 聚成块，比如 `(1,10), (2,20), (1,30)`，相同的 `a=1` 仍散在两处，因此不能反推：

> "Note that {C1^g, C2^g} ⇒ {{C1, C2}^g} but {{C1, C2}^g} ⇏ {C1^g, C2^g}." *(PDF p. 5)*

再看全局无序分区（如 Hash 分区），方向恰恰反转，是**由少向多超集扩张（少强多弱）**。假设数据按单列 `Hash(a)` 发到 100 台机器：所有 `a = 1` 的行必定落在同一台机器上，那所有 `(a = 1, b = 10)` 的行当然也都在这台机器上。所以 `Hash(a)` 自动满足对超集 `(a, b)` 的同机共址（Co-location）要求。反过来，如果数据按双列 `Hash(a, b)` 分发，`(1, 10)` 可能落在机器 #3，`(1, 20)` 落在机器 #87；此时上层要做 `GROUP BY a`，`Hash(a, b)` 根本不满足对 `(a)` 的分区要求，必须走网络重洗牌。

把这套结构属性接上函数依赖与等值类推理（PDF p. 2, 6–9），就能省掉不少原本看似躲不开的网络洗牌。看原文第 2 页那条经典的“连接后聚合”查询：

```sql
-- 已知 R.c 是表 R 的主键，因此存在严格函数依赖 R.c -> R.a
SELECT R.c, S.d, COUNT(*)
FROM R JOIN S ON R.a = S.b
GROUP BY R.c, S.d;
```

分布式连接刚按连接键 `Hash(R.a)`（因 `R.a = S.b`，等价于 `Hash(S.b)`）在百台机器上做完重分区连接。表面看，当前流的分区键 `{R.a}` 和上层 `GROUP BY` 要的 `{R.c, S.d}` 毫不沾边。可套上两条公理一算就通了：首先，主键决定 `R.c -> R.a`，任意两行只要 `R.c` 相同，`R.a` 就一定相同，所以按 `Hash(R.a)` 分发后，相同 `R.c` 的行必定已经落在同一台机器上（隐式满足 `Part(R.c)`）。其次，按全局分区的超集扩张律，满足 `Part(R.c)` 就自动满足超集 `Part(R.c, S.d)`。结果整场跨机房二次网络重洗牌直接省掉，每台机器原地即可完成最终聚合：

> "If a functional dependency R.c → R.a exists (for instance, R.c is the primary key of R), the join result is also partitioned on R.c so that we can safely perform aggregation without repartitioning the data." *(PDF p. 2)*

为了避免父算子枚举上百种可接受的子分区组合，SCOPE 把上层属性需求紧凑编码成格空间上的闭区间 \([P_{\min}, P_{\max}]\)（外加非空标志），把复杂的并行 `Exchange` 择优压在极小开销内。在 84 台机器的 Cosmos 生产集群上，论文测试了处理 `173 GB` 与 `264 GB` 两份事件日志的作业（默认 150 个分区，见 `Fig. 3`，PDF p. 10–11）。SCOPE 自动把下游连接的 `guid` 列，提拔为上游两个 `DISTINCT` 子查询的哈希分区前缀与局部排序首列。这样一次省掉了两次全量重分区和重排序，在编译耗时不到 `1 秒` 的前提下，把端到端作业时间从 `21 分钟` 压到了约 `11 分钟`。

---

## 物理代价真相：内存缓冲区博弈如何改写教科书 Join 公式

搜索框架不漏候选，属性自动机不插冤枉 `Sort` 和 `Exchange`，最后拍板的裁判就只剩物理代价模型（Cost Model）。如果裁判手里的计分牌本身不准，前面再精巧的架构也会被带偏。

### Haas, Carey & Livny (1993)：追寻即席连接代价的真相 {#paper-06}

- **论文来源**：Laura M. Haas, Michael J. Carey, Miron Livny, *Seeking the Truth About Ad Hoc Join Costs*, Technical Report #1148, Univ. of Wisconsin–Madison & IBM Almaden, May 1993 (VLDB Journal 1997) · [原始 PDF（共 27 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/cost-model/seeking-the-truth-about-ad-hoc-join-costs.pdf)（三元组详细磁盘代价公式与 Fujitsu M2266 参数表见 PDF p. 5–6 `Table 1`；缓冲分配偏差与三类代价模型误判对比见 PDF p. 22–23 `Table 3–4`）。

长期以来，不少论文评测新连接算法时习惯用简化的指标：要么只数读写了多少页（`Transfer-only`，当每页 I/O 代价恒定），要么只数发起了几次系统 I/O（`I/O-count-only`）。它们还常随手假定每次只用 1 页缓冲，或者把内存对半平分。三位作者决定把无预建索引的即席等值连接（Ad Hoc Equijoin）账本算清楚。他们选了五种经典物理连接：分块嵌套循环（NBJ，对内存里的 \(R\) 分块建哈希表）、排序归并（SMJ）、Simple Hash、Grace Hash 和 Hybrid Hash。随后把它们放到同一套真实机械磁盘三维代价方程下同台比较（PDF p. 5–6）：

$$C_T = N_S \cdot T_S \;+\; N_{I/O} \cdot T_L \;+\; N_X \cdot T_X$$

拿文中的基准磁盘 Fujitsu M2266（页大小 \(P = 8\text{ KB}\)）来说：一次磁头寻道耗时 \(T_S = 9.5\text{ ms}\)，半圈旋转延迟 \(T_L = 8.3\text{ ms}\)，真正把 `8 KB` 数据传进内存的时间只要 \(T_X = 2.6\text{ ms}\)。单页随机读一次要花 `9.5 + 8.3 + 2.6 = 20.4 ms`，而一次连续顺序读 `64` 页平均每页只要 `2.88 ms`，相差超过 **7 倍**。

只要引入多页块缓冲（Multi-page I/O Buffering），所有连接算子内部都会出现同一场内存零和博弈。一方面，多划一些页给输入输出的连续读写缓冲，能成倍压低寻道次数 \(N_S\) 和旋转等待次数 \(N_{I/O}\)。另一方面，这会直接挤占算子核心工作区（比如 NBJ 装 \(R\) 分块的哈希表 \(M_R\)、SMJ 生成初始顺串的败者树工作区 `WS`、Grace/Hybrid Hash 驻留内存的 `R_0` 分区）。工作区一旦缩水跨过离散台阶，就会多出一轮全表扫描或临时文件落盘，总传输页数 \(N_X\) 随即阶梯式抬升。

我把原文第 17–18 页关于 **NBJ 离散台阶调优**的经典算例拆成三步手算一遍，最能看出连续导数和整数台阶的差别：

- 设总可用缓冲内存 \(M = 500\) 页（`4 MB`），基表 \(|R| = |S| = 1,250\) 页（各 `10 MB`），哈希表膨胀系数 \(F = 1.2\)，完整装下 \(R\) 共需 \(F|R| = 1,500\) 页。
- 若直接对连续化 I/O 公式求导找极值，会算得内表 \(S\) 读缓冲 \(M_S = 37\) 页、外表 \(R\) 哈希工作区 \(M_R = 463\) 页。按此切分，\(R\) 要拆成 \(NB = \lceil 1,500 / 463 \rceil = \mathbf{4}\) 块轮流装入内存，内表 \(S\) 跟着重扫 4 遍；每扫一遍 \(S\)，要发起 \(\lceil 1,250 / 37 \rceil = \mathbf{34}\) 次磁盘块读。
- 可停下来细想：既然横竖都要扫 4 遍 \(S\)，拿 `463` 页装每块 \(R\) 就浪费了。把 1,500 页均分成 4 块，每块其实只需要 \(M_R' = \lceil 1,500 / 4 \rceil = \mathbf{375}\) 页。把省出来的 `463 - 375 = 88` 页全转给 \(S\) 的连续读缓冲，\(M_S'\) 立刻从 `37` 页涨到 `125` 页。此时 \(R\) 的分块轮数还是 4 轮（总页传输数 \(N_X\) 分毫不增），但每轮扫描 \(S\) 的磁盘 I/O 次数从 `34` 次降到了 \(1,250 / 125 = \mathbf{10}\) 次，凭空省下近百次寻道和旋转等待。

同样的道理也适用于大内存场景。当内存宽裕到 \(M = 1,625\) 页（`13 MB`）时，早期文献（Hagmann 1986）曾给出“把 50% 内存分给内表 \(S\) 缓冲最优”的经验法则。本文证明，那条法则只在 \(T_L/T_X \to \infty\) 且 \(|S|/M \to \infty\) 的双无穷极限下才成立。放在真实磁盘上，真分一半内存给 \(S\) 会把原本 1 趟就能装下的 \(R\) 逼成 2 趟。真正的最优切分是给 \(R\) 留足 `1,500` 页保住单趟扫描，把剩下的约 `4%`（或 `125` 页）全交给 \(S\) 做大块预读（PDF p. 14, 18）：

> "For the larger memory, the minimum occurs at around 4%, or 63 pages (this is the largest amount of memory we can give to S and still have R fit in memory in one chunk, minimizing transfer costs)." *(PDF p. 14)*

> "by optimizing the buffer allocations, we reduced the negative effect of the excessive I/Os that were occurring with the naive allocations. Thus, the effect of page transfers was increased — but only because we significantly reduced the number of I/Os." *(PDF p. 24)*

论文 `Table 4`（PDF p. 23）给出了一组很能说明问题的实测对比（\(|R|=10\text{ MB}, |S|=10\text{ MB}\)，衡量不同简化代价模型选出的计划在真实三维磁盘上的实际耗时）：

| 可用缓冲内存 \(M\) | 只数传输页数模型（`Transfer-only`） | 只数 I/O 次数模型（`I/O-count-only`） | 完整三维磁盘加缓冲调优模型（`Detailed`） | 简化模型最大慢速比 |
| :--- | :--- | :--- | :--- | :--- |
| **`1 MB`（紧缺两趟区）** | 选朴素 Hybrid Hash -> 实耗 **`83.4 s`** | 选大块 NBJ -> 实耗 **`85.7 s`** | 选缓冲调优 Grace/Hybrid -> 实耗 **`26.6 s`** | **3.22x**（`85.7 / 26.6`） |
| **`13 MB`（单趟临界区）** | Hybrid Hash 与 NBJ 判平 -> 实耗 **`27.3 s`** | 选大块 NBJ -> 实耗 **`6.6 s`** | 锁定 `125` 页预读缓冲 NBJ -> 实耗 **`6.6 s`** | **4.14x**（`27.3 / 6.6`） |

这张表把两类简化模型的盲区照得很清楚。在 `1 MB` 紧缺内存下，`I/O-count-only` 贪图单次大块读写的调用数少，盲目选了需要反复重扫内表的 NBJ，慢了 3.22 倍。到了 `13 MB` 充裕内存下，`Transfer-only` 只看到两张表各读一遍，对 Hybrid Hash 默认单页缓冲引发的上千次随机寻道毫无察觉，又慢了 4.14 倍。

即便放到今天 NVMe SSD 和云对象存储普及的环境里，这条规律照样成立。随机 `4 KB` 读延迟和顺序 `1 MB` 吞吐之间依然隔着几倍到几十倍的差距；而内存哈希工作区一旦被读写缓冲挤破阈值、触发落盘（Spill to Disk），延迟还是会陡然抬升。脱离执行器真实内存切分和存储硬件延迟特征的代价公式，很难选对计划。

---

## 横向对比：现代工业级优化器的三层协同全景

把本篇精读的七篇文献串起来，刚好拼出一台现代工业级查询优化器的完整结构。从 SQL Server、Greenplum Orca 到 TiDB、StarRocks、Apache Doris，顶层任务调度、中层属性推导与底层物理计价都落在这个框架里：

| 论文与年份 | 所属优化器层级 | 解决的核心第一性原理矛盾 | 关键数据结构 / 算法原语 | 代表性量化收益与工程边界 |
| :--- | :--- | :--- | :--- | :--- |
| **[#03](#paper-03) Volcano (1993)** | 搜索框架层 | 消除 EXODUS 逻辑与物理混杂引发的重复重算 | 逻辑等价类、物理强制器 `Enforcer`、有向 DP + 负结果记忆化 | 工作区 `< 1 MB`，复杂查询编译比 EXODUS 快约 **10 倍**；受限于第一阶段全量逻辑展开 |
| **[#01](#paper-01) Cascades (1995)** | 搜索框架层 | 废除先穷举逻辑再物理择优的两阶段爆炸墙 | 六类微任务 LIFO 栈、按需 `Pattern Memory`、`Optimize Inputs` 动态收紧预算 | 实现最紧致分支定界剪枝；确立现代商业与开源优化器事实标准骨架 |
| **[#02](#paper-02) MPQ 并行优化 (2015)** | 分布式搜索层 | 破解 Shared-Nothing 集群跨网同步指数级 Memo 瓶颈 | 零通信粗粒度拆分、局部顺序约束幂集笛卡尔积 `AdmJoinResults` | 内存与耗时按 \((3/4)^l\)（左深）及 \((7/8)^l, (21/27)^l\)（稠密）衰减；Spark 百节点最高加速 **9.4 倍** |
| **[#12](#paper-12) Paulley FD 理论 (2000)** | 依赖与语义层 | 修复 `NULL` 三值逻辑与外连接补空击穿 Armstrong 传递律 | 扩展 FD 图、严格依赖 \(\to\) vs 松弛依赖 \(\mapsto\)、外连接可空判据 \(\eta(p, X)\) | 多项式时间可靠推导；堵住嵌套循环非唯一前缀排序拼接等隐蔽正确性漏洞 |
| **[#13](#paper-13) Neumann 顺序框架 (2003)** | 物理属性推理层 | 根治逆向重写非合流漏判与百万次属性检查开销 | 有趣顺序剪枝 NFSM -> 确定化 DFSM + **每节点 4 字节整数状态** | `contains` 与 `infer` 降至 \(O(1)\) 查表；TPC-R Q8 快 **5 倍**（表仅 `912 B`），10 表查询快 **67 倍** |
| **[#14](#paper-14) Microsoft SCOPE (2010)** | 并行结构属性层 | 打通分布式分区与单机排序/分组的联合代价搜索 | 统一结构属性 \(\{P^\theta; \{A_i\}\}\)、局部截断 vs 全局超集非对称律、区间需求 \([P_{\min}, P_{\max}]\) | 借 FD 消除冗余网络洗牌；84 节点百 GB 日志作业从 `21 min` 降至 **`11 min`**（编译 `< 1 s`） |
| **[#06](#paper-06) Haas 即席 Join 代价 (1993)** | 物理代价模型层 | 纠偏单维页计数公式对多页缓冲与寻道开销的失明 | 三维磁盘公式 \(N_S T_S + N_{I/O} T_L + N_X T_X\) + 离散整数块缓冲调优 | 揭示连续导数外还需离散天花板对齐；避免简化模型高达 **3.1–4.14 倍**的算法错选 |

当一条复杂的分布式分析 SQL 进入现代引擎时，三层部件是这样咬合运转的：Cascades 任务栈（`#01`）按需唤醒变换与实现规则，超大规模多目标场景还可以借 MPQ（`#02`）做无通信并行切分。每当算子向输入索要排序或分区属性时，由严格/松弛函数依赖图（`#12`）、\(O(1)\) 状态机（`#13`）和全局—局部结构属性格（`#14`）组成的 Trait 引擎，立刻算出能不能省掉 `Sort` 和 `Exchange`。最后，每个候选物理算子按真实可用内存配额与硬件延迟参数（`#06`）报出代价，反馈回 `Optimize Inputs` 剪掉昂贵分支。

不过，真实业务 SQL 里的麻烦还不止内连接与分组。一旦查询里混进破坏结合律的 `LEFT/FULL OUTER JOIN`，或是破坏空集单调性的关联子查询（`NOT EXISTS`、`COUNT(*) = 0`），连把表达式安全放进 Memo 等价组的前提都会动摇。这正是下一篇《外连接重排与子查询去相关》要正面拆解的问题。

---

## 参考文献与阅读基线

本篇精读的 7 篇论文均对照开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`）核对，文中引用的页码均为对应文件内的 PDF 物理页码：

1. **#03**：Goetz Graefe, William J. McKenna. *The Volcano Optimizer Generator: Extensibility and Efficient Search*. IEEE ICDE 1993, pp. 209–218. [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/the-volcano-optimizer-generator--extensibility-and-efficient-search.pdf)
2. **#01**：Goetz Graefe. *The Cascades Framework for Query Optimization*. IEEE Data Engineering Bulletin 18(3), 1995, pp. 19–29. [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/the-cascades-framework-for-query-optimization.pdf)
3. **#02**：Immanuel Trummer, Christoph Koch. *Parallelizing Query Optimization on Shared-Nothing Architectures*. arXiv:1511.01768v1 (VLDB 2016). [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/optimizer-framework/parallelizing-query-optimization-on-shared-nothing-architectures.pdf)
4. **#12**：Glenn Norman Paulley. *Exploiting Functional Dependence in Query Optimization*. PhD Thesis, University of Waterloo, 2000. [原始 PDF（共 334 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/%5Bthesis%5D-exploiting-functional-dependence-in-query-optimization.pdf)
5. **#13**：Thomas Neumann, Guido Moerkotte. *An Efficient Framework for Order Optimization*. Technical Report 11/2003, Univ. of Mannheim (VLDB 2004). [原始 PDF（共 24 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/an-efficient-framework-for-order-optimization.pdf)
6. **#14**：Jingren Zhou, Per-Åke Larson, Ronnie Chaiken. *Incorporating Partitioning and Parallel Plans into the SCOPE Optimizer*. IEEE ICDE 2010. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/functional-dependencies/incorporating-partitioning-and-parallel-plans-into-the-scope-optimizer.pdf)
7. **#06**：Laura M. Haas, Michael J. Carey, Miron Livny. *Seeking the Truth About Ad Hoc Join Costs*. Technical Report #1148, May 1993 (VLDB Journal 1997). [原始 PDF（共 27 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/cost-model/seeking-the-truth-about-ad-hoc-join-costs.pdf)
