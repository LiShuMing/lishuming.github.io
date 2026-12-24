---
title: "深入 StarRocks Optimizer：Enforcer、Property 级联与 Cost 选型"
date: 2026-09-01T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-starrocks-optimizer"
categories:
  - 数据库
tags:
  - StarRocks
  - Cascades Optimizer
  - 查询优化器
  - CBO
  - Enforcer
  - Physical Property
description: "从分布式 MPP 引擎为什么不能只存“单一最便宜子计划”出发，结合 StarRocks FE 源码剖析 Cascades 协程任务栈、PhysicalPropertySet 级联传导、Exchange/Sort Enforcer 计价闭环，以及 Join 与聚合的真实选型边界。"
draft: false
toc: true
math: true
---

> 本系列第 3/3 篇 · 优化器 / Cascades · [上一篇]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) · 相关：[DOP 三次决策]({{< relref "2026-09-12-dive-dop.md" >}})

在[上一篇剖析 optd]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) 的结尾，我留了一个悬念。在单机教学原型里，每个等价类（`Group`）只需要记住唯一一个最便宜的物理子计划（`Winner`）。可一旦放进多机并行的分布式 MPP 引擎，**“谁是最便宜的子计划”这个问题本身就不再有唯一答案**。

不妨在白板上算一笔最直观的账。假设一条查询要先做两表连接，再按列 `b` 做全局分组聚合：

```sql
SELECT b, COUNT(*)
FROM (
    SELECT t1.a, t2.b
    FROM t1 JOIN t2 ON t1.a = t2.a
) s
GROUP BY b;
```

设想在下层的连接 `Group` 里，有两个合法的物理连接方案：

- **方案甲**：算子自身与扫描总代价只要 `100`，但吐出的数据在集群中是按 `Hash(a)` 散落在各台机器上的；
- **方案乙**：利用了某侧分桶布局，算子总代价略贵，需要 `120`，但吐出的数据天然按 `Hash(b)` 分布。

如果连接 `Group` 只留一个“最便宜擂主”，方案甲（`100`）会把方案乙（`120`）直接淘汰。可等到上层的 `GROUP BY b` 接手时，麻烦就来了：做全局分组聚合，必须保证相同 `b` 值的行落在同一台机器上，也就是按 `Hash(b)` 分布。面对按 `a` 分布的方案甲，优化器只能强插一层跨网重洗牌（Shuffle `Exchange`），额外花掉 `50` 的网络与序列化成本，整棵树总账涨到 `100 + 50 = 150`。反观刚才差点被扔掉的方案乙，输出分布刚好合上层聚合的胃口，一分钱网络税都不用交，总账定格在 **`120 + 0 = 120`**，反而赢了。

哪怕连接列和聚合列本来就是同一组等值键（比如 `t1 JOIN t2 ON t1.a = t2.b` 后面紧跟 `GROUP BY t1.a`），这笔账依然逃不掉。下层连接究竟选把右表复制给每台机器的广播（Broadcast），还是双侧按连接键重分桶（Shuffle），直接决定了上层聚合能不能直接复用连接吐出的数据分布。

算清这笔跨算子的网络账，分布式 Cascades 优化器的三根支柱也就自然浮出来了。首先，每个 `Group` 不能只存一个最优解，必须拿**物理属性集（`PhysicalPropertySet`：数据分布 + 排序顺序 + CTE 作用域）**当键，分桶保存不同物理契约下的最优子计划。其次，属性得双向跑起来：父算子自顶向下提出要求（`Required Property`），子算子自底向上汇报实际交付的形态（`Output Property`）。最后，一旦子计划交付的属性满足不了父要求，优化器就得自动补插一层 `Exchange`（重分布）或 `Sort`（重排序）补偿算子，也就是 **Enforcer**，并把这笔路费算进候选总成本里同台比价。

StarRocks FE 的查询优化器把这套机制实现得很紧凑。下面沿着 `QueryOptimizer.optimizeByCost()` 的完整生命周期，拆解它的任务栈挂起恢复、属性级联、Enforcer 插入，以及生产排障时最常撞上的 Join 与聚合选型边界。

---

## 一、全局鸟瞰：`optimizeByCost()` 的六阶段流水线与决策边界

很多人第一次排查 StarRocks 的 `EXPLAIN COSTS` 时，容易先入为主地把账全算到代价公式头上。看到计划里少了一个 Shuffle，或者多了一个 `SortAgg` 标记，第一反应就是去翻 `CostModel.java`。实际上，CBO 搜索只是整条规划流水线的中间一环，大量计划变形发生在进 Memo 之前或出 Memo 之后。

入口方法 [`QueryOptimizer.optimizeByCost()`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java) 把一次查询规划切成了六个阶段：

![StarRocks QueryOptimizer.optimizeByCost() 的六个阶段与 Cascades 任务栈](/images/starrocks-optimizer-lifecycle.svg)

*图 1：`optimizeByCost()` 的六个阶段（左）与阶段 ③ 内部的任务栈挂起/恢复及剪枝闭环（右）。蓝色为前置确定性改写（RBO），橙色为基于 Memo 的代价搜索（CBO），绿色为提取最优树后的物理后处理。*

为什么要摆出“前 RBO → 中 CBO → 后物理改写”的三段式阵型？核心考量是把 Memo 的搜索预算花在刀刃上。

阶段 ① `logicalRuleRewrite` 会先消化一批“做了大概率稳赚不赔”的化简，比如谓词下推（Predicate Pushdown）、列裁剪、子查询解关联、分区裁剪和简单单次 CTE 内联。这样送进阶段 ② `memo.init` 的初始逻辑树就会瘦很多。同时，优化器把全链路需要的输出列集合放进 `TaskContext.requiredColumns`，随任务一路往下传。

即便如此，真进了阶段 ③ `memoOptimize`，面对十几张表关联的复杂报表，无节制地展开连接交换律和结合律依然会把内存撑爆。因此 `memoOptimize` 在装载规则集时设了明确的分级熔断阀：

- 当连接表数量达到 `cbo_max_reorder_node` 时，干脆关掉 CBO 内的连接重排，完全依赖前置启发式顺序；
- 当连接数超过 `cbo_max_reorder_node_use_exhaustive` 时，退化为贪心 `ReorderJoinRule` 加单向交换律，不再做结合律穷举；
- 只有小规模连接才同时放开交换律与结合律探索完整空间，外键表裁剪规则 `CboTablePruneRule` 也只在连接数小于 `10` 时挂载；
- 连接物理实现规则则按会话变量 `join_implementation_mode` 统一装载（早期的 `isMVPlanner()` 特殊分支已在主干移除）。

等阶段 ④ `extractBestPlan` 顺着属性指针把胜出的物理树从 Memo 里抽出来，事情还没完。阶段 ⑤ `physicalRuleRewrite` 和阶段 ⑥ `dynamicRewrite` 会再做一轮“局部外科手术”：比如给满足底层存储有序性的单阶段聚合打上流式 `SortAgg` 标记、把全局单点排序拆成两阶段归并排序、裁掉冗余 Shuffle。全部收口后，才交给 `PlanFragmentBuilder` 切成跨节点并行执行的 Fragment。

---

## 二、显式任务栈与协程挂起：`EnforceAndCostTask` 如何把上下界拧成闭环

看清六段流水线的分工后，我们走进最核心的阶段 ③ `memoOptimize`。动手追任务流之前，先认清 StarRocks 在内存里搭起的五张核心状态表：

| 核心对象 | 承载的搜索状态与职责 |
| --- | --- |
| `Memo` | 管理全部 `Group`，负责新表达式结构去重（`copyIn`）与补偿算子登记（`insertEnforceExpression`） |
| `Group` | 逻辑等价类；核心账本是 `lowestCostExpressions: Map<PhysicalPropertySet, Pair<Double, GroupExpression>>`（按物理属性分桶记录当前最优解）及 `costLowerBounds`（记录各属性下的已知成本下界） |
| `GroupExpression` | 单个算子加子 `Group` 指针；维护 `(outputProperty → inputProperties)` 映射表（供最终回溯提取子树）、各属性下的计价结果，以及防重入的 `appliedRules` 位图 |
| `PhysicalPropertySet` | 物理契约三元组：`DistributionProperty`（数据分布）+ `SortProperty`（排序方向与空值位置）+ `CTEProperty`（已消费的 CTE ID 集合） |
| `TaskContext` | 单次子目标上下文：携带父节点要求的 `requiredProperty`、`requiredColumns` 以及剪枝天花板 `upperBoundCost`（初始为 `Double.MAX_VALUE`） |

和 `optd` 靠扩栈异步函数递归不同，StarRocks 的 [`TaskScheduler`](https://github.com/StarRocks/starrocks/tree/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/task) 采用了教科书式的显式任务栈 `Stack<OptimizerTask>`。每次从栈顶 `pop` 出任务执行前，调度器都会先调用 `checkTimeout()` 检查规划超时，避免深层递归爆栈或单条慢查询把 FE 卡死。

栈里流转的五类任务，按后进先出（LIFO）的压栈次序紧密配合：

```text
OptimizeGroupTask(G, req, UB)
 ├─ 入口剪枝：若 costLowerBound(req) >= UB 或已存在满足上界的 bestExpr → 直接返回
 ├─ 压入组内逻辑表达式 → OptimizeExpressionTask       （后出栈：晚展开新空间）
 └─ 压入组内物理表达式 → EnforceAndCostTask           （先出栈：早算出可行上界！）
        │
        ├─ RequiredPropertyDeriver 枚举对子节点的候选需求组合
        ├─ 检查当前子 Group 是否已有对应 childReq 的最优解？
        │    ├─ 尚无最优解：
        │    │    1. pushTask(this.clone())            ← 保存当前游标，把自己挂起在栈底
        │    │    2. pushTask(OptimizeGroupTask(child, childReq, UB - curTotalCost))
        │    │    3. return                            ← 让出执行权，先去求解子 Group！
        │    └─ 已有最优解：累加子代价；一旦突破 UB 立即登记下界并放弃当前组合
        ├─ 全部孩子就绪 → ChildOutputPropertyGuarantor 修正 + OutputPropertyDeriver 推导输出
        └─ recordCostsAndEnforce → 满足父需求则直接登记；不满足则追加 Enforcer 算入总账后登记
```

把这张调用图拆开，里面有三个很扎实的工程设计。

第一是 **`rule.promise()` 塑造的探路顺序**。`OptimizeExpressionTask` 展开一个逻辑表达式时，会同时收集逻辑变换规则（`promise = 1`）和物理实现规则（`promise = 2`），并按优先级排序让物理实现先跑。`ApplyRuleTask` 一旦产出新的物理表达式，不会傻等下一轮遍历，而是当场带着当前 `TaskContext` 压入一个 `EnforceAndCostTask`。两招合用，目的是最快打穿一条到底的物理可行路径，把 `upperBoundCost` 从无穷大拉回真实数字，尽快激活全图的分支限界（Branch-and-Bound）剪枝。

第二是 **`EnforceAndCostTask` 手写的状态机挂起（无栈协程，Stackless Coroutine）**。Java 普通方法没法在循环算到第 `i` 个孩子时直接暂停（`yield`），等子任务跑完再从原地继续。因此这个类在成员变量里显式存了 `curChildIndex`、`prevChildIndex`、`curPropertyPairIndex` 和 `curTotalCost` 四个游标。发现某个子 Group 还没算出 `childReq` 对应的最优解时，它就调 `clone()` 把带着当前游标的自己重新压回任务栈，再在头顶压入子 Group 的优化任务（预算收紧为 `UB - curTotalCost`），然后直接返回。等子任务算完弹出栈顶，挂起的父任务回到栈顶，顺着刚才的游标就能无缝接着累加。

第三是**上下界剪枝闭环**。每当一条物理路径顺利算出总成本且低于当前 `UB`，上下文上界就会立刻收紧。反过来，如果累加子成本中途超标，或者恢复执行时发现子任务被上界剪得一个解都没吐出来（`childBestExpr == null`），父任务就调用 `recordLowerBoundCost` 记下一条下界账：“在这个属性要求下，成本至少超过 `UB`”。下次别的分支带着更紧的预算再撞上来，在 `OptimizeGroupTask` 第一行就会被挡回去。

---

## 三、物理属性级联与 Enforcer 账单：从需求下推到并发安全的补偿插入

任务栈的骨架清楚了，接下来看最核心的物理属性（Property）是怎么在算子树里上下穿梭的。StarRocks 没有把这摊逻辑散落在几十个算子类里，而是抽出了职责分明的三组推导器：

- **[`RequiredPropertyDeriver`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/RequiredPropertyDeriver.java)（自顶向下提要求）**：它不盲目枚举所有属性组合，而是结合父节点传下的 `requirementsFromParent` 和自身执行契约，只生成有限几组子需求。例如 Hash Join 只提“左任意 + 右广播 `[ANY, BROADCAST]`”与“双侧按等值键哈希 `[hash(leftEq), hash(rightEq)]`”两套方案。Merge Join 在此基础上给两侧补上等值列 `SortProperty`。全局 `HashAgg` 则按分组列提 `SHUFFLE_AGG`，无分组列时提单点汇聚 `GATHER`。
- **[`OutputPropertyDeriver`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/OutputPropertyDeriver.java)（自底向上报实情）**：根据子计划真实交付的属性和算子物理行为推导输出。比如 Broadcast Join 直接继承左表分布，因为右表只是复制品。Shuffle Join 按主导侧生成 `SHUFFLE_JOIN` 分布（Inner 取左、Right Outer 取右、Full Outer 取左并打上空值放宽标记）。一旦开启落盘（Spill）或分区连接，就调 `resetSortProperty` 诚实抹掉原本的有序属性。
- **`ChildOutputPropertyGuarantor`（横向协同修正）**：等所有孩子都拿到最优解后，再做最后一轮配对升级。如果左右两侧都是本地分桶扫描（`LOCAL`）且同属一个 Colocate 组（两张表在存储层本就按同规则分桶并共置在相同机器上），当场升级为零网络传输的 **Colocate Join**。若左表是 `LOCAL` 而右表需要移动，则尝试改造成只搬运右表单侧数据的 **Bucket-Shuffle Join**。

为了让下层算子建好的数据分布尽可能被上层复用，`PropertyDeriverBase` 里还藏着两个很巧的级联对齐机关：

1. **列序主动对齐**：在多列哈希分布里，`Hash(a, b)` 和 `Hash(b, a)` 算出的分桶号不一样。如果上层按 `(a, b)` 连接、下层按 `(b, a)` 聚合（或反过来），只要列集合相同，`computeShuffleJoinRequiredProperties` 与 `computeAggRequiredShuffleProperties` 就会主动把本层哈希列顺序拨成和父需求一致。外连接场景下还支持 `canRelaxGroupByCols` 空值语义对齐，顺手省掉一层重洗牌。
2. **等价列并查集（`EquivalentDescriptor`）**：经过内连接 `t1.a = t2.b` 之后，同一行里的 `t1.a` 和 `t2.b` 值必然相等，按 `t1.a` 分桶其实天然也按 `t2.b` 分好了桶。`HashDistributionSpec` 内部挂着一个并查集，每过一层内连接就用 `unionDistributionCols` 合并等值列（外连接走 `unionNullRelaxCols`）。到了上层有人点名要 `Hash(t2.b)` 时，一查并查集发现是一家人，直接放行复用。

那万一子计划吐出来的 `OutputProperty` 还是满足不了父节点的 `RequiredProperty` 怎么办？这就轮到 **Enforcer（属性补偿算子）** 出场算账了。

在 StarRocks 里，Enforcer 没有任何特权，就是实打实的普通物理算子。缺数据分布，就由 [`DistributionProperty.appendEnforcers`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/base/DistributionProperty.java) 包一层 `PhysicalDistributionOperator`（落地为 Shuffle / Broadcast / Gather Exchange）；缺有序性，就由 [`SortProperty.appendEnforcers`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/base/SortProperty.java) 包一层 `PhysicalTopNOperator`。整套属性协商、满足性判定与多维账本入库的闭环可以收进下面这张图：

![StarRocks EnforceAndCostTask 物理属性协商与 Enforcer 计价闭环](/images/diagrams/opt-starrocks-property-enforcement.svg)

*图 2：`EnforceAndCostTask` 内部的双向物理属性协商。父需求经列序对齐下推、子最优解经并查集与 Colocate 升级回传；满足父契约则零补偿直通，否则按序追加 `Distribution` / `Sort` Enforcer 并连同路费写入 `lowestCostExpressions`。*

追进 `EnforceAndCostTask` 的收官方法 `recordCostsAndEnforce`，还能看到两处扣得很细的生产级防护：

- **“只问一次”的并发防竞态**：在主干 `f977b53` 里，`recordCostsAndEnforce` 先把 `satisfyOrderProperty` 和 `satisfyDistributionProperty` 算成两个确定的布尔值，再传给 `enforceProperty`，不再像早期版本那样外层判一次 `isSatisfy()`、进函数又重算一次。原因很具体：`HashDistributionSpec.isSatisfy()` 底层会查全局 `ColocateTableIndex`，后台均衡线程 `ColocateTableBalancer` 随时可能并发把某个正在迁移的 Colocate 组标成不稳定。前后问两次要是拿到相反答案，就会掉进空分支漏插 Exchange。
- **防死循环的插入次序**：当分布与顺序双双缺失时，顺序不能乱来。如果目标是单点汇聚 `GATHER`，必须先各节点局部 Sort、再 Gather 归并。如果是其他分布（Shuffle 会打乱顺序），则必须先做 Distribution 重分区、再在目标端 Sort。还有一个边角场景：当前已有序且是 Gather，新需求既要保持有序又要改成 Shuffle。代码会先重置旧属性再依次补上 `Sort + Distribution`，防止在 `[order, gather]` 和 `[order, shuffle]` 之间来回横跳。Enforcer 一旦包上去，当场用 `CostModel.calculateCost(enforcer)` 结算路费写进 `Group.lowestCostExpressions`，绝不再递归触发新一轮 `EnforceAndCostTask`。

---

## 四、端到端推演：一条两表连接聚合 SQL 的 15 步栈帧演化

把前面的任务栈、属性并查集和 Enforcer 串在一起，我用一条经典的连接加聚合查询走读一遍全过程：

```sql
SELECT t1.a, COUNT(*)
FROM t1 JOIN t2 ON t1.a = t2.b
GROUP BY t1.a;
```

假设基表 `t1` 在存储层本身就按 `a` 列哈希分桶（单分区桶映射满足本地复用条件），而 `t2` 的分桶列与 `b` 无关。经过前置 RBO 归约后，Memo 里生成了四个干净的 Group：

```text
G0: LogicalAgg(group by a)       ──▶ children: [G1]
G1: LogicalJoin(t1.a = t2.b)     ──▶ children: [G2, G3]
G2: LogicalScan(t1)
G3: LogicalScan(t2)
```

省去无关旁支规则后，任务栈从根节点 `G0` 一路下钻、挂起、触底反弹再提取最优树的 15 个关键步骤如下：

| 步序 | 弹出栈顶的任务 | 核心状态变迁与协程动作 |
| --- | --- | --- |
| 1–4 | `OptimizeGroupTask(G0, EMPTY, UB=∞)` 及展开任务 | 探索子组 `G1` 的连接交换，调用 `DeriveStatsTask` 算出各组基数统计 |
| 5 | `ApplyRuleTask(AggImplementRule)` | 在 `G0` 生成 `PhysicalHashAggregate`，当场压入 `EnforceAndCostTask(G0-Agg)` |
| 6 | `EnforceAndCostTask(G0-Agg)` | 全局聚合向子组 `G1` 索要 `hash(a) SHUFFLE_AGG`；查账本发现 `G1` 尚无此解 → **`clone()` 挂起自己，压入 `OptimizeGroupTask(G1, hash(a), UB - aggCost)`** |
| 7–8 | `OptimizeGroupTask(G1, hash(a))` → `JoinImplementRule` | 在 `G1` 生成 `PhysicalHashJoin`，压入 `EnforceAndCostTask(G1-Join)` |
| 9 | `EnforceAndCostTask(G1-Join)`（试跑方案 A：广播） | 提出首套子需求 `[ANY, BROADCAST]`；`G2`、`G3` 均无最优解 → **再次挂起自己，下钻叶子 `G2` 与 `G3`** |
| 10 | `EnforceAndCostTask(G2-ScanT1, ANY)` | `t1` 吐出 `LOCAL(a)`，天然满足 `ANY` → 零补偿登记 `G2.best[ANY] = Scan(t1)` |
| 11 | `EnforceAndCostTask(G3-ScanT2, BROADCAST)` | `t2` 本地扫描不满足广播要求 → **追加 `Exchange(BROADCAST)` Enforcer**，以 `scan + broadcast` 总成本登记 `G3.best[BROADCAST]` |
| 12 | `EnforceAndCostTask(G1-Join)` **第 1 次恢复** | 方案 A 双侧就绪！Broadcast Join 继承左孩子 `t1` 的 `LOCAL(a)` 输出，恰好直接满足父任务索要的 `hash(a)`！免插外层 Exchange，登记 `G1.best[hash(a)] = Join(broadcast)` 并收紧成本上界 |
| 13 | `EnforceAndCostTask(G1-Join)`（续跑方案 B：重分布） | 游标切到第二套子需求 `[hash(a), hash(b)]`：左孩子 `G2` 的 `LOCAL(a)` 免网络直通，右孩子 `G3` 插入 `Exchange(SHUFFLE hash(b))`；连接输出 `SHUFFLE_JOIN(a)` 同样满足 `hash(a)`，与方案 A 比拼总成本后保留更便宜者为 `G1.best[hash(a)]` |
| 14 | `EnforceAndCostTask(G0-Agg)` **恢复收官** | 终于拿到 `G1.best[hash(a)]`！累加聚合自身成本，输出满足根要求 `EMPTY`，登记 `G0.best[EMPTY]` |
| 15 | `extractBestPlan(EMPTY, G0)` | 顺着 `GroupExpression` 里记好的 `inputProperties` 链条自顶向下拼出最终物理树 |

第 12 步和第 13 步把分布复用的威力展现得很清楚。如果右表 `t2` 只有几千行，广播方案胜出，提取出的是 `HashAgg → HashJoin(broadcast) → [Scan(t1), Exchange(BROADCAST) ← Scan(t2)]`。如果右表 `t2` 有几千万行，广播的内存惩罚大幅上升，方案 B 反超胜出，提取出的物理树变成：

```text
HashAggregate (group by a)                 ← 索要 SHUFFLE_AGG(hash(a))，分文未花直接复用下层输出！
  └─ HashJoin (shuffle, 输出 SHUFFLE_JOIN(a))
       ├─ OlapScan(t1)                     ← LOCAL(a) 原地满足 hash(a)，省掉左表网络重洗牌
       └─ Exchange(SHUFFLE hash(b))        ← Enforcer 唯一插下的一刀
            └─ OlapScan(t2)
```

整棵树里原本可能出现三次网络洗牌：左表进连接、右表进连接、连接结果再进聚合。靠着 `LOCAL(a)` 属性透传和连接输出分布复用，最终只剩右表 `t2` 这一处 `Exchange`。整个过程没有一条写死的启发式特判，全都是 `PhysicalPropertySet` 和 `Enforcer` 统一算总账的自然结果。

---

## 五、Join 选型真相：为什么代码里有 Merge Join 公式，默认却不会选它？

弄明白了搜索引擎怎么比价，接下来还要看清一个常被忽略的前提：到底有哪些选手拿到了入场券。如果一个物理算子压根没被实现规则放进 `Group`，它的代价公式写得再漂亮也不会生效。

翻开 [`rule/implementation`](https://github.com/StarRocks/starrocks/tree/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/implementation) 目录，确实能看到三条连接实现规则：`HashJoinImplementationRule`（非笛卡尔积且含等值谓词）、`MergeJoinImplementationRule`（含等值谓词）以及兜底非等值连接的 `NestLoopJoinImplementationRule`。可点开 `RuleSet.addAutoJoinImplementationRule()` 就会发现真相：在默认的 `join_implementation_mode = "auto"` 下，**`MergeJoinImplementationRule` 的注册语句至今仍被注释掉（旁边留着 `TODO: implement merge join`）**。

也就是说，在默认生产配置下，不存在“Hash Join 与 Merge Join 靠 Cost 自动二选一”这件事。等值连接由 Hash Join 独挑大梁，非等值或 Cross Join 由 Nested Loop Join（配合惩罚系数 `EXECUTE_COST_PENALTY × cross_join_cost_penalty`）兜底。只有手动把会话变量改成 `SET join_implementation_mode = "merge"`，Merge Join 才会入场，通过 `RequiredPropertyDeriver` 向左右两侧索要等值列排序属性，并把缺失有序性时的 `Sort Enforcer` 计入总账。

这里顺手澄清一个容易看混的名字：CBO 后处理里有条 [`ExchangeSortToMergeRule`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/tree/ExchangeSortToMergeRule.java)。它虽然带着 `Merge` 字样，干的却是把 `Gather` 之上的全局单点排序拆成“各节点局部排序 + 汇聚归并排序”，和 `PhysicalMergeJoinOperator` 毫无关系。`CostModel.visitPhysicalTopN` 对未拆分的单阶段全量排序直接给 `infinite()` 无穷大代价，正是为了倒逼这套两阶段归并落地。

因此，默认模式下 CBO 在连接上的精力主要花在两处：**连接顺序重排**，以及 **Hash Join 的分发形态博弈**（Broadcast、Shuffle、Colocate 或 Bucket-Shuffle）。

进具体计价公式之前，先看清 StarRocks 如何横跨 RBO 与 CBO 治理多表连接空间。前置阶段先把连续连接拍平进 `MultiJoinNode`，按表规模挑选动态规划（DP）、贪心或左深树定出保底顺序。进入 Memo 后，再按表数阈值分级放行 `JoinAssociativityRule` 与 `JoinCommutativityRule`，并靠变换位掩码封死 `A⋈B ↔ B⋈A` 的环路往复：

![StarRocks 多表 Join 搜索治理：RBO 启发式重排与 CBO 位掩码防环](/images/diagrams/opt-starrocks-join-reorder.svg)

*图 3：多表连接的两段式搜索治理。RBO 阶段用 `MultiJoinNode` 按表规模给出启发式基线树；CBO 阶段在小表群放开结合律与交换律（位掩码防环）、大表群逐级熔断，最终交由 `HashJoin` 物理分发竞价。*

排好连接顺序，再对照 [`HashJoinCostModel.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/cost/HashJoinCostModel.java) 与 [`CostModel.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/cost/CostModel.java)，看看物理分发这笔账具体怎么算：

1. **哈希表构建（Build）与内存账单**
   Broadcast 模式下每台 BE 都要独立建一份完整的右表哈希表，构建 CPU 为 `rightOutput`，集群总内存按节点数放大为 `rightOutput × beNum`。一旦右表行数超过硬红线 `broadcast_row_count_limit` 且左表又不够小，`EnforceAndCostTask.checkBroadcastRowCountLimit` 会在进代价比较前直接否决广播方案。Shuffle 模式下数据切分到各并行度，构建 CPU 摊薄为 `rightOutput / parallelFactor`（此处 `parallelFactor = max(BE + CN, DOP)`），总内存只有单份 `rightOutput`。
2. **探测（Probe）的 CPU 缓存未命中惩罚**
   右表哈希表大到塞不进 CPU 缓存时，左表每次探测都会触发主存随机访问。源码用 `mapSize = min(1, keySize) × rightRows` 衡量规模（`keySize` 是等值键平均字节宽之和，套了 `min(1, ...)` 后，只要键非空，`mapSize` 实际上就等于右表行数 `rightRows`），并以 `BOTTOM_NUMBER = 100,000` 行为起征点算惩罚倍数：
   - **Broadcast 模式**：惩罚因子为 `min(12, max(1, ln(mapSize / 100000)))`，封顶放大 12 倍；
   - **Shuffle 模式**：哈希表被并行度切小了，惩罚因子减去以 2 为底的对数折减为 `min(3, max(1, ln(mapSize / 100000) - log₂(parallelFactor)))`（在 `getAvgProbeCost()` 内部，传入的 `parallelFactor` 还额外乘了 `2`），封顶只放大 3 倍。

算子自身的 CPU 和内存开销，再叠加上 Enforcer 产生的跨网传输字节，最后统一送进 `CostModel.getRealCost()` 按固定权重折算成标量总分：

$$\text{realCost} = 0.5 \times \text{CPU} + 2.0 \times \text{Memory} + 1.5 \times \text{Network}$$

看一眼这三个权重系数，StarRocks CBO 的脾气就一目了然了。内存权重 `2.0` 最高，网络 `1.5` 次之，CPU `0.5` 最低。它宁可多花一点本地 CPU，也要尽量避开多机重复驻留大哈希表（重罚 Broadcast 内存）和无谓的全网大表重洗牌（重罚 Shuffle 网络）。

---

## 六、聚合选型双轨制：Memo 内的多阶段博弈与 Memo 外的 Sort Aggregate

连接选型拆完了，再看分析查询的另一大支柱：分组聚合（Aggregate）。StarRocks 处理聚合选型采用了很务实的“双轨制”。拆几个阶段来跑，留在 Memo 里凭代价硬碰硬；至于用哈希表还是流式有序聚合，等出了 Memo 再看底层存储条件。

先看 Memo 内部的阶段拆分。一阶段聚合是直接按分组列跨网重洗牌后算一次全局聚合；两阶段聚合则是每台机器先在本地预聚一把、把数据行数压小，再跨网汇总。规则集初始化时，`SplitTwoPhaseAggRule` 和 `SplitMultiPhaseAggRule` 会作为逻辑变换规则挂载进来。它们把原始的一阶段全局聚合 `GLOBAL agg` 裂变成两阶段 `GLOBAL(split) ← LOCAL(split)`，遇到多个 `COUNT(DISTINCT)` 时还会裂变出三阶段乃至四阶段形态，再全部放进**同一个 `Group`** 里比价：

```text
Group_Agg:
  ├─ 候选 1：GLOBAL agg                             （一阶段：直接按分组键 Shuffle 后全局聚合）
  ├─ 候选 2：GLOBAL(split) ← LOCAL(split)           （二阶段：先本地预聚合压缩行数，再 Shuffle 全局汇总）
  └─ 候选 3：三/四阶段打散形态                       （针对多列 Distinct 或热点数据倾斜）
```

全都放进同一个 `Group` 后，怎么防止基数估高时选出“本地预聚合一行没压掉、白建一次哈希表还得全量发网”的计划？反过来，又怎么防止在含 `DISTINCT` 或高并发场景下误选单阶段、把单个节点打满？StarRocks 用任务层硬闸门和代价层奖惩上了双保险：

- **任务层硬闸门（`canGenerateOneStageAgg`）**：在 `EnforceAndCostTask` 里，只要统计信息缺失、包含 `DISTINCT` 或分组列超过 1 个，一阶段聚合候选就会直接出局。例外只有两种：用户显式指定 `new_planner_agg_stage = 1`，或者命中“单 BE 节点 + 开启 `enable_local_shuffle_agg` + 未开启 `enable_query_cache`（`f977b53` 新增约束）”的本地洗牌豁免。
- **代价层奖惩（`visitPhysicalHashAggregate`）**：除了给非法一阶段判无穷大（`invalidOneStageAggCost`），一旦当前 Group 已经求出了更优的一阶段直通解，后续跑出来的冗余二阶段组合会被 `redundantTwoStageAggCost` 直接判死。常规场景下，二阶段里的 `LOCAL` 预聚合节点以及紧挨着它的那层 `Exchange` 则享受 **`× 0.1` 的一折优惠**，鼓励能明显压缩行数的本地预聚合胜出。

至于常被问到的 **Sort Aggregate（流式排序聚合）**，翻遍整个 Memo 也找不到叫 `PhysicalSortAggregate` 的算子，因为它压根不参与 CBO 代价竞争。它的真身藏在阶段 ⑤ `physicalRuleRewrite` 的 [`PhysicalDistributionAggOptRule.UseSortAGGRule`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/tree/PhysicalDistributionAggOptRule.java) 里。只有当 `enable_sort_aggregate = true` 且同时满足下面五条铁律时，后置规则才会把胜出的 `PhysicalHashAggregateOperator` 原地打上 `useSortAgg = true` 标记，并通知底下的 `OlapScan` 按 Tablet 内主键有序吐数据（`setNeedSortedByKeyPerTablet(true)`）：

1. 聚合本身是一阶段全局聚合（`isGlobal && groupBy 非空`）；
2. 直接子算子就是基表扫描 `OlapScan`；
3. **只命中了单个物理分区**（一旦跨多个分区，相同 Key 散落在不同 Tablet 文件里，没法直接流式归并）；
4. 所有 `GROUP BY` 列都是基表的排序键（Key 列）；
5. `GROUP BY` 列集合恰好覆盖表 Schema 的最左 Key 前缀。

为什么不把 Sort Aggregate 放进 Memo 靠 `SortProperty` 通用推导？理由很直接：哈希聚合通常比全表排序快得多，StarRocks 不会为了做普通聚合去凭空排序。流式聚合唯一的甜点，是免费借用底层存储 Tablet 物理主键前缀的天然有序性，省掉构建全量分组哈希表的内存开销（这条后置规则顺手处理的还有按分桶局部性减少冲突的 `usePerBucketOptmize`）。既然只看存储物理事实就能确定拍板，放在 CBO 之后做轻量标记替换，既不让 Memo 搜索维度膨胀，也干净利落。

---

## 七、全景排障清单与关键源码索引

整条链路追完，以后在线上遇到“为什么 StarRocks 没走 Colocate Join、一阶段聚合或流式聚合”时，不用一上来就盲猜统计信息不准。把优化器的三层筛子摆在手边，按顺序逐层排除，很快就能定位原因：

```text
第一层：硬准入筛子（进不了代价比较）
  ├─ 规则压根没注册？（如 auto 模式下 Merge Join 未启用；表超阈值关闭详尽 Join Reorder）
  ├─ 规则 check() 或任务硬闸门拦住了？（无等值条件、超 broadcast_row_count_limit、canGenerateOneStageAgg 否决）
  │
第二层：Memo 代价与属性擂台（0.5·CPU + 2.0·MEM + 1.5·NET 数字裁决）
  ├─ 子计划的 OutputProperty 能否靠列序对齐或 EquivalentDescriptor 满足父需求？
  ├─ 补插 Exchange / Sort Enforcer 后的总成本是否反超了另一条看似算子更贵的路径？
  ├─ ChildOutputPropertyGuarantor 是否满足 Colocate 组稳定或 Bucket-Shuffle 转换前提？
  │
第三层：CBO 后置确定性改写（Memo 不可见的局部手术）
  └─ SortAgg 的“单分区 + 最左 Key 前缀 + 一阶段直连 Scan”五条铁律是否全中？两阶段归并排序是否触发？
```

如果要打开 IDE 断点跟踪某条慢 SQL 的规划全过程，下面这组按调用链排列的源码入口是最直接的路标：

| 核心模块 | 关键源码路径 |
| --- | --- |
| 优化器六阶段总控 | [`QueryOptimizer.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java) |
| 显式任务栈与挂起恢复 | [`optimizer/task/`](https://github.com/StarRocks/starrocks/tree/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/task)（重点看 `OptimizeGroupTask`、`EnforceAndCostTask`） |
| 双向物理属性推导 | [`RequiredPropertyDeriver.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/RequiredPropertyDeriver.java)、[`OutputPropertyDeriver.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/OutputPropertyDeriver.java) |
| Enforcer 算子构造 | [`DistributionProperty.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/base/DistributionProperty.java)、[`SortProperty.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/base/SortProperty.java) |
| 算子与哈希连接代价模型 | [`CostModel.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/cost/CostModel.java)、[`HashJoinCostModel.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/cost/HashJoinCostModel.java) |
| 连接实现与聚合裂变规则 | [`rule/implementation/`](https://github.com/StarRocks/starrocks/tree/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/implementation)、[`rule/transformation/`](https://github.com/StarRocks/starrocks/tree/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/transformation) |
| 后置 SortAgg 与归并排序改写 | [`PhysicalDistributionAggOptRule.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/tree/PhysicalDistributionAggOptRule.java)、[`ExchangeSortToMergeRule.java`](https://github.com/StarRocks/starrocks/blob/f977b53c13eab90425f552675f3b3463ada8b2fc/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/tree/ExchangeSortToMergeRule.java) |

---

> **源码基线说明**：初稿基于 `StarRocks/starrocks` 提交 `0fd27fd`（2026-03-30），并于 2026-10-28 对照上游提交 `f977b53`（2026-09-22）完成了全量源码复核与链接对齐。两快照间优化器目录共有 254 个文件演进，但核心架构与关键参数均保持不变。这包括 Cascades 任务栈、Property 传导、`CostModel` 系数（`0.5 / 2.0 / 1.5` 权重、`BOTTOM_NUMBER = 100000`、`12 / 3` 缓存惩罚上限）、Auto 模式注释 Merge Join 以及 `UseSortAGGRule` 五条件。主干新增与调整处均已同步进正文：移除 `memoOptimize` 中的 `isMVPlanner()` 分支，将 `rule/tvr/*` 演进为 `rule/ivm/*`。同时纳入了 `recordCostsAndEnforce` 单次判定属性（防 `ColocateTableBalancer` 并发竞态），以及 `canGenerateOneStageAgg` 新增的 `!enable_query_cache` 约束。
