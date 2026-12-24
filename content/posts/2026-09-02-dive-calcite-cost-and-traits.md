---
title: "深入 Calcite 优化器全链路：Hep/Volcano 骨架、谓词与 Join 重排、Cost 账本与 Trait Enforcement"
date: 2026-09-02T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-calcite-cost-and-traits"
aliases:
  - "/2026/08/24/dive-calcite-optimizer/"
categories:
  - 数据库
tags:
  - Apache Calcite
  - Cascades Optimizer
  - 查询优化器
  - CBO
  - Join Reorder
  - Trait
  - Enforcer
  - StarRocks
  - Apache Doris
description: "从启发式原地重写与等价类代价搜索的根本张力出发，结合 Apache Calcite、StarRocks 与 Apache Doris 源码，全链路剖析 Hep/Volcano 双引擎骨架、Null-Rejecting 与 Outer Join 重排、RelSubset 代价账本与 VolcanoCost 单维裁判、两种 RuleDriver 调度分水岭、Trait Enforcement 协议、真实运行 Trace 以及优化器与执行器的职责边界。"
draft: false
toc: true
math: true
---

> 本系列第 1/3 篇 · 优化器 / Cascades · [下一篇]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}})

读过 Volcano / Cascades 经典论文的人，第一次打开 Apache Calcite 的 [`VolcanoPlanner.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoPlanner.java) 单步调试一条普通的 `Join + ORDER BY` 查询，往往不出十分钟就会撞上三件和教科书直觉拧着来的事。原本只该当哈希表键值的物理属性（`TraitSet`），被直接焊进了等价类图的算子节点里。代价账本上挂着剪枝上界字段，默认搜索引擎却一行都没读过。`EXPLAIN` 打印得整整齐齐的三维代价 `{rows, cpu, io}`，翻到底层比较方法才发现它只看第一列。

这些看似反常的设计，根子都来自查询优化器里一道绕不开的矛盾。如果只写一个原地替换树节点的规则引擎，做常量折叠、子查询解关联、谓词下推这类几乎稳赚的化简时跑得很快。可一旦碰上多表连接顺序（Join Order）或分布式数据搬运（Shuffle 还是 Broadcast），把 `A ⋈ B` 原地改成 `B ⋈ A` 就会把旧树抹掉。要是上层紧跟着 `GROUP BY A.k`，刚才被覆盖掉的旧树反而可能省掉一次全网重洗牌。

那干脆反过来，把刚解析完的关系代数树直接丢进保留全部历史候选的等价类图（Memo）里全量枚举，行不行？问题会来得更快。拿 `a LEFT JOIN b ON a.id = b.id WHERE b.score > 10` 来说，进搜索空间前如果不先利用 `b.score > 10` 把 `LEFT JOIN` 化简成 `INNER JOIN`，连接交换律和结合律根本动不了。而且把几十条表达式归一化、投影裁剪和连接重排规则一锅塞进 Memo，等价类数量几毫秒就会涨到失控。

所以现代生产级优化器的骨架高度一致：先用可编排的启发式重写（RBO）做原地规范化，打薄输入树并打开代数对称性。接着把结果送进按“逻辑等价类 + 物理属性”分桶的动态规划空间（CBO）比全局代价。最后再在选出来的物理树上做局部执行适配。Calcite 作为 Flink、Hive、Druid 等系统共用的可嵌入优化器框架，把前两步拆成了双引擎，也就是 [`HepPlanner`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/hep/HepPlanner.java) 和 [`VolcanoPlanner`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoPlanner.java)。

围绕 Calcite 常见两种相反的误解。一种以为接上它就白得了一整套分布式 CBO 与 Runtime Filter，另一种嫌它的 `RelTraitSet` 和 `RelMetadataQuery` 层层套娃。哪些复杂度是通用框架适配多引擎付出的代价，哪些又是每个优化器都绕不开的硬问题？要分清这两件事，我把 Apache Calcite 和两套垂直整合的自研 MPP 优化器（StarRocks Optimizer、Apache Doris Nereids）放到同一张解剖台上。下面顺着一条查询的完整旅程，从 `HepPlanner`、外连接重排，一路走到 `VolcanoPlanner` 的代价账本、搜索驱动器、Trait 补偿与实跑 Trace，最后落到 CBO 出口外的物理后处理与执行边界。

---

## 一、双引擎骨架：Hep 原地归约、Metadata 总线与 Volcano 两层 Memo

在 Calcite 里，一条 SQL 经过 `SqlNode` 语法解析和 `Validator` 名称绑定、类型校验后，会落成关系算子树 `RelNode` 和标量表达式 `RexNode`。为了让不同存储和执行引擎都能接入，Calcite 没有把具体算子写死，而是把优化所需的信息拆成四组正交抽象：

| 核心抽象 | Calcite 载体 | 承载的工程契约 |
| --- | --- | --- |
| **关系结构** | `RelNode` | 描述 `TableScan`、`Filter`、`Project`、`Join`、`Aggregate` 等代数拓扑 |
| **标量与三值逻辑** | `RexNode` | 表达列引用（`RexInputRef`）、常量、函数调用及包含 `UNKNOWN` 的 SQL 三值逻辑 |
| **物理属性契约** | `RelTraitSet` | 刻画执行引擎方言（`Convention`）、数据分布（`Distribution`）与排序方向（`Collation`） |
| **事实与统计总线** | `RelMetadataQuery` | 按需推导行数、选择率、唯一键、上提谓词（Pulled-up Predicates）与累积代价 |

这四块积木搭稳后，`HepPlanner` 和 `VolcanoPlanner` 的分工就很清楚了：

![Calcite Hep 确定性重写与 Volcano/Memo 等价空间搜索协同](/images/diagrams/aug-opt-calcite-hep-vs-volcano.svg)

*图 1：Calcite 双引擎流水线。先由 `HepPlanner` 在单根可变 DAG 上按确定次序完成解关联、谓词下推与外连接化简，再交由 `VolcanoPlanner` 在 `RelSet / RelSubset` 两层账本中结合 `RelMetadataQuery` 搜索全局最低代价物理树。*

### 1.1 `HepPlanner`：把控执行次序的原地手术刀

[`HepPlanner`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/hep/HepPlanner.java) 把当前计划维护成一棵单根有向无环图（DAG），靠表达式摘要（Digest）合并重复子结构。它的推进顺序完全由 [`HepProgramBuilder`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/hep/HepProgramBuilder.java) 编排。你可以明确指定哪组规则按 `Depth-First` 还是 `Bottom-Up` 遍历、最多跑几轮，或者一直迭代到不再产生变化的不动点（Fixpoint）。新近主干还把图顶点存活校验提前到了遍历循环里，并加上 `matches()` 快速预检来削减空转。

规则的先后次序在这里非常关键。拿外连接和连接重排来说，如果先做连接重排，树里还躺着一堆 `LEFT JOIN`，交换规则根本无从下手。必须先跑常量折叠与谓词推导，找出能挡掉空值的过滤条件，把 `LEFT JOIN` 降级成 `INNER JOIN`，再交给重排阶段，搜索空间才能真正打开。`HepPlanner` 每次命中规则都原地替换节点、不留历史副本，刚好以很低的内存开销做好这类确定性前置归约。

### 1.2 `VolcanoPlanner`：把 `TraitSet` 焊进 `RelSubset` 节点与 `RelMetadataQuery` 总线

到了“局部占优不等于全局最优”的阶段，就该 [`VolcanoPlanner`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoPlanner.java) 接手。教科书里的 Cascades Memo 把等价类记为 `Group`，物理属性只是组内最优计划表的一个查找键；Calcite 则直接把物理属性做成图里的节点。

调用 `setRoot(rel)` 时，规划器会递归走 `registerImpl(rel, null)`，把整棵逻辑树拆开登记进 Memo。在 1.43 开发线中，入口处还补了一道 `checkEmptyRowType(rel)` 门禁：当配置设为 `EmptyRowTypePolicy.FORBIDDEN` 且遇到零列关系节点时，直接拒绝注册。登记过程分三步展开：

- 先计算表达式摘要 `RelDigest`，在 `mapDigestToRel` 里做结构去重；
- 再归入 **`RelSet`（逻辑等价组）**：只要算出来的行集合语义相同，比如 `A ⋈ B` 和 `B ⋈ A`，就放进同一个 `RelSet`；
- 最后按物理属性切分成 **[`RelSubset`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/RelSubset.java)（物理属性分桶）**：同一个 `RelSet` 内，按 `RelTraitSet`（比如执行方言 `Convention.NONE` 还是 `ENUMERABLE`、数据分布 `Distribution`、排序 `RelCollation`）细分出多个子集。特别之处在于 `RelSubset = RelSet × RelTraitSet` 自己就继承自 `RelNode`，登记时算子原本指向具体孩子的边，会全部改指成对应的子 `RelSubset`。

看懂这一步，就能看出 Calcite 和自研优化器的同构与分叉。假如父算子 `MergeJoin` 要求左输入满足“`ENUMERABLE` 方言且按第 `0` 列升序”，它不需要额外维护一张属性需求表。直接把左输入边指到子 `RelSet` 里 trait 为 `ENUMERABLE.[0]` 的那个 `RelSubset` 就行，哪怕这个桶此刻还是空的。

在数学模型上，这套两层结构和 StarRocks、Doris Nereids 的 `Memo → Group → GroupExpression + lowestCostPlans[PhysicalProperties]` 是等价的。真正的架构差异出在统计和属性怎么喂给规则。StarRocks 和 Doris 把统计推导器（`StatisticsCalculator`）与属性推导器直接内聚在自家算子体系里；Calcite 为了让 Flink、Hive 各自挂接统计源，抽出了动态分派总线 [`RelMetadataQuery`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMetadataQuery.java)。规则自身不保存状态，需要行数、唯一键或下层谓词时，就向 `RelMetadataQuery` 发问，再由字节码生成的 Handler 沿树推导并缓存。这层间接性换来了跨引擎扩展能力，代价是读源码时得同时盯紧规则和 Metadata Handler 两条调用链。

逻辑树入库之后，核心入口 `findBestExp()` 的流程只有干净的五步：

```text
findBestExp()
  ├─ ① ensureRootConverters()        为与根 subset 仅差 1 个 trait 的同组 subset 挂接 AbstractConverter
  ├─ ② registerMaterializations()    将物化视图候选注入 Memo 等价类
  ├─ ③ ruleDriver.drive()            ★ 唯一的规则搜索主循环
  │      ├─ IterativeRuleDriver      默认路径：FIFO 队列穷举，无代价上界剪枝
  │      └─ TopDownRuleDriver        可选路径：Cascades 显式任务栈 + 分支限界剪枝
  ├─ ④ dumpRuleAttemptsInfo()        输出规则命中诊断统计
  └─ ⑤ root.buildCheapestPlan(this)  ★ 沿各 RelSubset 现成的 best 指针直接拼出物理树
```

进入下一步前，先留意第 ① 步 `ensureRootConverters()` 里的一个细节：

```java
for (RelNode rel : root.getRels()) {
  if (rel instanceof AbstractConverter && !topDownOpt) {
    subsets.add((RelSubset) ((AbstractConverter) rel).getInput());
  }
}

for (RelSubset subset : root.set.subsets) {
  final ImmutableList<RelTrait> difference =
      root.getTraitSet().difference(subset.getTraitSet());
  if (difference.size() == 1 && subsets.add(subset)) {
    register(new AbstractConverter(subset.getCluster(), subset,
        difference.get(0).getTraitDef(), root.getTraitSet()), root);
  }
}
```

不少人以为只要打开自顶向下模式（`topDownOpt = true`），计划里就不会再出现 `AbstractConverter` 占位转换器。可盯着上面两段循环看：`!topDownOpt` 只管了第一段里去重集合 `subsets` 的预填充，第二段注册循环是无条件执行的。哪怕打开了 `topDownOpt`，只要根等价类里存在与目标属性刚好差 1 个维度的子集（比如 `NONE.[0]` 和 `ENUMERABLE.[0]` 只差 Convention），根节点上照样会被塞进一个 `AbstractConverter`。第七节的实跑 Trace 第 2 行就会直接印证这一点。

---

## 二、撬开搜索空间的第一把钥匙：三值逻辑与 Null-Rejecting 推导

搭好 Hep 与 Volcano 的骨架后，先别急着钻进代价公式。实战中最先拉开计划质量差距的其实是前置两关：外连接化简和合法连接重排。如果这两关没打通，后面的 CBO 算得再细，也只能在残缺的搜索空间里挑次优解。

看一条日常报表里随处可见的 SQL：

```sql
SELECT a.id, b.score
FROM a
LEFT JOIN b ON a.id = b.id
WHERE b.score > 10;
```

左外连接的含义是：当左表 `a` 的某一行在右表 `b` 里找不到匹配时，就把右侧所有列补上 `NULL` 照常输出。可上层紧跟着一道 `WHERE b.score > 10`。按 SQL 三值逻辑（`TRUE` / `FALSE` / `UNKNOWN`），把补出来的 `b.score = NULL` 代进 `NULL > 10`，得到的是 `UNKNOWN`。而 `WHERE` 只放行严格为 `TRUE` 的行，前面辛辛苦苦补出来的 `NULL` 行过不了过滤，一条也留不下。这层 `LEFT JOIN` 从语义上就等价于 `INNER JOIN`。

要让优化器自动推导出这个结论，核心判断只有一个：把某侧补空列全部代换成 `NULL` 后，目标谓词的结果是不是绝对不可能为 `TRUE`（只能落在 `{FALSE, UNKNOWN}`）？满足这条性质的谓词，就叫 **Null-Rejecting（拒绝空值谓词）**。

![Null-Rejecting 三值逻辑推导与 Outer Join 合法重排空间](/images/diagrams/aug-opt-calcite-null-join-reorder.svg)

*图 2：从三值逻辑 Null-Rejecting 证明到合法重排空间的决策链。能挡掉补空行的外连接直接降级为内连接，解锁全空间重排；必须保留补空语义的外连接则交由 CD-C 超图冲突规则约束枚举，同时防住 Anti Join 与 `<=>` 误删合法空值。*

### 2.1 三套引擎实现 Null-Rejecting 的不同手法

围绕同一个数学条件，Calcite、StarRocks 和 Doris 走出了三种风格迥异的工程路径：

- **Calcite 靠算子策略表做静态归纳**：[`Strong.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/Strong.java) 给每种 `SqlKind` 标注了空值传播策略。比如 `Policy.ANY` 表示任一输入为空结果就为空（像 `+`、`=`、`>`），而 `IS NULL`、`COALESCE`、`IS NOT DISTINCT FROM` 走专门分支。调一次 `Strong.isNotTrue(expr, nullColumns)` 就能判定某列全为空时表达式会不会为真。在此之上，[`FilterJoinRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/FilterJoinRule.java)（Smart 模式配合 [`RelOptUtil.simplifyJoin()`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/RelOptUtil.java)）把 `LEFT / RIGHT / FULL JOIN` 逐层收紧。接着 [`RelMdPredicates`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMdPredicates.java) 与 [`JoinPushTransitivePredicatesRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinPushTransitivePredicatesRule.java) 沿等值连接键把一侧的过滤条件传递到另一侧。上游 `68f1613` 还专门修过 `RelMdPredicates` 里 `RIGHT JOIN` 推导谓词误归进左表列表的缺陷。
- **StarRocks 在重写器里一站式闭环**：它不经过独立元数据总线，直接在 [`JoinPredicatePushdown.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rewrite/JoinPredicatePushdown.java) 里连贯完成。`convertOuterToInner()` 调用 `Utils.canEliminateNull()`，把双侧都拒空的 `Full Outer` 直接降成 `Inner`，单侧拒空的收紧为 `Left` 或 `Right Outer`。紧接着 `rangePredicateDerive()`、`equivalenceDerive()` 和 `deriveIsNotNullPredicate()` 把派生出的非空与范围条件写进 `OptimizerContext` 供整棵树共享。
- **Doris Nereids 直接代换 `NULL` 做常量折叠**：[`ExpressionUtils.inferNotNullSlots()`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/util/ExpressionUtils.java) 挑了一条务实的捷径。与其为几百个内置函数手写策略表，不如把目标 `Slot` 直接替换成同类型 `NULL Literal`，扔给现成的常量折叠器 `FoldConstantRule.evaluate()` 算一遍。只要折叠出 `NULL` 或 `FALSE`，该列就一定拒空（为防超宽表达式组合爆炸，代码对宽度、深度和槽位数加了硬上限）。随后 [`InferFilterNotNull`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/rewrite/InferFilterNotNull.java)、[`InferJoinNotNull`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/rewrite/InferJoinNotNull.java) 和 [`EliminateOuterJoin`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/rewrite/EliminateOuterJoin.java) 在不动点循环里逐层剥开嵌套外连接。

推导非空看着直观，实际却藏着两处很容易写错的语义边界，上游提交正好留下了现成教训。

第一处是过滤谓词拒空和聚合函数忽略空值不能共用同一判据。Doris 在 `7ac0eb2f` 里特意把原先共用的入口拆成了两份：`Filter` 谓词继续认“折叠成 `NULL` 或 `FALSE`”。针对 `COUNT / SUM` 这类忽略空值的聚合函数，新增的 `inferNotNullForNullIgnoringAggregate()` 只认折叠成 `NULL`，不认 `FALSE`。道理很直接：`FALSE` 在 `WHERE` 里留不下行，但 `COUNT(expr)` 里如果 `expr` 算出布尔值 `FALSE`，它是合法的非空值，必须计入总数。把它当成空值滤掉，结果就会少算行。

第二处是 Semi / Anti Join 与多列空值比较的非对称问题。内连接 `a.k = b.k` 可以顺手给左右两侧各补一条 `IS NOT NULL`（比如 Calcite 的 [`JoinDeriveIsNotNullFilterRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinDeriveIsNotNullFilterRule.java)），既能裁剪扫描页，又能防止大量 `NULL` 键挤进同一个哈希桶引发数据倾斜（Data Skew）。可换成 `LEFT ANTI JOIN`（`NOT EXISTS`），左表里 `a.k = NULL` 的行恰恰因为跟右表谁都配不上，成了必须保留的合法输出。所以 Calcite 严格限制 `JoinDeriveIsNotNullFilterRule` 只匹配 `JoinRelType.INNER`，`RelMdPredicates` 在 `ANTI` 分支也禁止透传右表谓词。多列行级比较同样容易翻车：Calcite 在 `68f1613` 修复了 `RelOptUtil.isDistinctFrom()` 的旧缺陷。旧代码展开 `ROW(a, b) IS DISTINCT FROM ROW(c, d)` 时，无论正反都用 `AND` 连接，错变成了“两个字段同时不同才算不同”；改成 `neg ? AND : OR` 并递归展开嵌套 `struct` 后，才恢复了正确的德摩根对偶语义。

---

## 三、带镣铐跳舞：Outer Join Reorder 的合法枚举算法

如果上一轮化简之后，计划里依然留着消不掉的真外连接，优化器还能调换连接顺序吗？

在内连接世界里，交换律 \(A \bowtie B = B \bowtie A\) 和结合律 \((A \bowtie B) \bowtie C = A \bowtie (B \bowtie C)\) 随便用。一旦换成左外连接 \(\mathbin{\text{⟕}}\)，交换律立刻失效，连结合律和左交换结合律（Left-Asscom）也变成有条件成立。看两组对照：

$$(A \mathbin{\text{⟕}}_{A.k = B.k} B) \bowtie_{B.k = C.k} C = A \bowtie (B \bowtie C)$$

上面这步能等价，是因为外层内连接条件引用并拒绝了 `B.k = NULL`，左外连接其实已经被吞掉了。可换成两个左外连接串联，情况就变了：

$$(A \mathbin{\text{⟕}}_{A.x = B.x} B) \mathbin{\text{⟕}}_{B.y = C.y} C \neq A \mathbin{\text{⟕}}_{A.x = B.x} (B \mathbin{\text{⟕}}_{B.y = C.y} C)$$

拿一组极小的数据试一下就能看出来。令 `A` 为空集、`B = {(1, 2)}`、`C = {(2)}`，左边先算 `A ⟕ B` 得到空集，再 `⟕ C` 还是空集；右边先算 `B ⟕ C` 会吐出 `(1, 2, 2)`，在这个空 `A` 上最终虽仍为空，但结构已经不同。只要换成 `A = {(1)}`、`B` 为空集、`C = {(NULL)}`，再加上外层空值敏感条件（或把内层换成反连接、非拒空谓词），两边行数和补空列值马上分岔。Moerkotte 等人在 [《On the Correct and Complete Enumeration of the Core Search Space》](https://dl.acm.org/doi/10.1145/2463676.2465314)（SIGMOD 2013）里做过系统证明。代价模型只能在语义合法的候选集里比价；代价算得再准，也救不回一棵算错结果的树。

工程上，三套系统沿着两代思路处理这个问题。

第一条路线是**扁平化启发式与受限变换矩阵**。Calcite 经典的 [`JoinToMultiJoinRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinToMultiJoinRule.java) 在拍平连接树时，只把内连接骨干拉平，对补空侧（Null-Generating Side）保留边界隔离并登记外连接条件。随后由 [`LoptOptimizeJoinRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/LoptOptimizeJoinRule.java) 构造启发式顺序：如果发现补空表的连接键唯一且输出列没被引用，还能顺手把整张表裁掉。表数超过阈值时，[`Programs.heuristicJoinOrder()`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/tools/Programs.java) 就会切到这条防超时路径。StarRocks 则在 [`JoinReorderProperty.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/join/JoinReorderProperty.java) 里硬编码了一张二维连接类型能力矩阵，区分无条件支持、不支持和 `CONDITIONAL_SUPPORTED`。由于矩阵里还没内嵌通用运行时拒空证明，遇到 `CONDITIONAL_SUPPORTED` 的组合就保守跳过，再配合 `QueryOptimizer.memoOptimize()` 的表数分级熔断守住规划耗时。

第二条路线是**超图（HyperGraph）加冲突检测（CD-C）的 `DPHyp` 完备枚举**。普通连接图里一条边只连两张表；可当外连接破坏了结合律，一次连接往往要求左边整组表先合好，再连右边整组表，这种连接“一组表到另一组表”的边就是超边（HyperEdge）。CD-C 算法的巧妙之处，在于把“哪些表必须先合在一起才能合法触发这次连接”直接编码成超边上的位掩码约束。之后 `DPHyp` 自底向上枚举连通子图和连通补图对（`CSG-CMP`）时，只要组合不满足位掩码，在生成前就直接排除，既不漏掉合法空间，也不会踩进非法重排。

Doris Nereids 和 Calcite 的实验路径都落了这套算法。Doris 用 [`ConflictRulesMaker.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/jobs/joinorder/hypergraph/ConflictRulesMaker.java) 配 [`JoinOrderJob.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/jobs/joinorder/JoinOrderJob.java) 跑完备枚举，大图辅以 `GraphSimplifier` 剪枝，小图与局部变换还配了 [`OuterJoinLAsscomProject`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/exploration/join/OuterJoinLAsscomProject.java) 和 [`OuterJoinAssocProject`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/exploration/join/OuterJoinAssocProject.java)。Calcite 则提供了 [`JoinToHyperGraphRule`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinToHyperGraphRule.java)（用 64 位 `long` 位图表示最多 64 个顶点）、[`ConflictDetectionHelper`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/ConflictDetectionHelper.java) 和 [`DpHyp`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/DpHyp.java)，默认用 `bloat = 127` 控住 DP 表膨胀。

---

## 四、深入 `VolcanoPlanner` 内部：`RelSubset` 代价账本与 `VolcanoCost` 单维裁判

等逻辑重写和合法重排把候选空间打开，接下来就轮到 `VolcanoPlanner` 在一堆候选里决出胜负。真正撑起这场比价的，是三个扣在一起的部件：代价账本、搜索驱动器和 Trait 补偿协议。先看一眼它们的全景关系：

![VolcanoPlanner 的账本、两种 Driver 与 Trait 补偿](/images/calcite-cost-traits.svg)

*图 3：从上到下依次是两套驱动器共用的 `RelSubset` 账本、默认的自底向上穷举路径（蓝）与可选的自顶向下分支限界路径（橙），以及底部的 Trait 补偿和指针提取机制。*

掀开 [`RelSubset.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/RelSubset.java)，两套搜索路径共用的这张核心账本一共记着七笔账：

| 账本字段 | 类型与初值 | 真实工程语义 | 谁负责读写 |
| --- | --- | --- | --- |
| `best` | `@Nullable RelNode` | 当前能满足该 `RelSubset` 属性要求的最便宜物理算子 | `propagateCostImprovements` 写入，`buildCheapestPlan` 读取 |
| `bestCost` | `RelOptCost`（初值 `infCost`） | `best` 算子连同其全部子树的**累计总代价** | 同上 |
| `timestamp` | `int` | 每次 `best` 或 `bestCost` 变动时自增，用于触发 Metadata 缓存失效 | `propagateCostImprovements` |
| `upperBound` | `RelOptCost`（初值 `infCost`） | 分支限界搜索允许的成本天花板 | **仅 `TopDownRuleDriver` 读写** |
| `taskState` | `@Nullable OptimizeState` | 标记 `OPTIMIZING` 或 `COMPLETED` | **仅 `TopDownRuleDriver` 读写** |
| `state` | `int` 位掩码 | 区分属性是已由下层交付（`DELIVERED=1`）还是由上层索要（`REQUIRED=2`） | `setDelivered` / `setRequired`（服务 Top-Down） |
| `enforceDisabled` | `boolean` | 禁止对天然已满足属性的自身子集重复补插 Enforcer | `disableEnforcing()`（服务 Top-Down） |

看到表格下半部分那四个字段，开头那个疑问就有答案了：Calcite 在同一个 `RelSubset` 对象里塞进了两代搜索引擎。跑默认的 `IterativeRuleDriver` 时，后四个字段全程没动过。跑完整个规划，`upperBound` 还是无穷大，`taskState` 还是 `null`，没有一条分支因为太贵被提前截断。真正干活的只有上半部分的 `best`、`bestCost` 和向上冒泡堆。

这也顺带解释了另一个问题：为什么 `findBestExp()` 第 ⑤ 步调 `buildCheapestPlan()` 提取最优计划时，代码里连一次代价比较都没有？因为每次有新算子注册进 `RelSubset` 时，代价竞争就已经当场结算并冒泡传播完了。`ruleDriver.drive()` 只负责催生新候选，账本自己会随时刷新擂主。

### 4.1 局部代价、累计代价与自底向上的堆冒泡

算账分两层：单个算子自身的局部开销由 `RelMetadataQuery.getNonCumulativeCost(rel)`（底层调算子的 `computeSelfCost`）给出，整棵子树的累计总账则由 `VolcanoPlanner.getCost(rel, mq)` 汇总：

```java
@Override public @Nullable RelOptCost getCost(RelNode rel, RelMetadataQuery mq) {
  if (rel instanceof RelSubset) {
    return ((RelSubset) rel).bestCost;          // ① 撞上 RelSubset 立即停步，直接取账本快照！
  }
  if (noneConventionHasInfiniteCost
      && rel.getTraitSet().getTrait(ConventionTraitDef.INSTANCE) == Convention.NONE) {
    return costFactory.makeInfiniteCost();      // ② 逻辑节点一律判为无穷贵，倒逼落成物理算子
  }
  RelOptCost cost = mq.getNonCumulativeCost(rel);
  if (cost == null) {
    return null;
  }
  if (!zeroCost.isLt(cost)) {
    cost = costFactory.makeTinyCost();          // ③ 非正局部代价强行抬成 TINY = (1, 1, 0)
  }
  for (RelNode input : rel.getInputs()) {
    RelOptCost inputCost = getCost(input, mq);
    if (inputCost == null) {
      return null;
    }
    cost = cost.plus(inputCost);
  }
  return cost;
}
```

这段不到三十行的代码里藏着三处容易踩坑的细节：

- **截断递归（关节 ①）**：算父节点累计代价时不会往孙辈钻，碰到输入 `RelSubset` 就直接读它的 `bestCost` 缓存。所以子 `RelSubset` 后来找到更便宜的实现时，必须沿父引用主动往上通知刷新。
- **无穷大防火墙（关节 ②）**：所有 `Convention.NONE` 的逻辑算子代价恒为 `infinite`。逻辑树再短也混不进最终物理计划；不过这也埋下个伏笔，逻辑节点没法直接提供有限的成本下界。
- **隐蔽的 `TINY` 抹平（关节 ③）**：假如自定义算子返回 `(0 rows, 1e9 cpu, 0 io)`，由于后面会看到的 `zeroCost.isLt(cost)` 只比 `rowCount`，`0 < 0` 为假，这笔代价会被判成非正数并替换成 `TINY = (1, 1, 0)`。那 `1e9` 的 CPU 开销就直接被抹掉了。

每当有新物理算子注册进来，`propagateCostImprovements` 就会拉起一个按代价排序的最小堆，自底向上把降价消息传遍全图：

```java
while ((relNode = propagateHeap.poll()) != null) {
  RelOptCost cost = requireNonNull(propagateRels.get(relNode), ...);
  for (RelSubset subset : getSubsetNonNull(relNode).set.subsets) {
    if (!relNode.getTraitSet().satisfies(subset.getTraitSet())) {
      continue;                                  // 属性不达标，没资格竞选该分桶的擂主
    }
    if (relNode != subset.best && !cost.isLt(subset.bestCost)) {
      continue;                                  // 不比现有擂主便宜，跳过
    }
    if (relNode == subset.best && cost.equals(subset.bestCost)) {
      continue;
    }
    subset.timestamp++;
    subset.bestCost = cost;
    subset.best = relNode;
    mq.clearCache(subset);                       // 账本刷新，立刻清空子集与父节点的元数据缓存
    for (RelNode parent : subset.getParents()) {
      mq.clearCache(parent);
      RelOptCost newCost = getCostOrInfinite(parent, mq);
      ...                                        // 父算子跟着变便宜了，继续入堆向上冒泡！
    }
  }
}
```

留意最外层 `for` 循环，它扫的是同一个 `RelSet` 下的所有 `subsets`。只要物理算子交付的属性够强，比如 `EnumerableMergeJoin` 同时交付了 `[[0], [3]]` 排序属性，`satisfies` 检查就会一路通过。于是这一个算子可以同时坐上 `ENUMERABLE.[[0],[3]]`、`ENUMERABLE.[0]` 和无序 `ENUMERABLE.[]` 多个分桶的 `best` 位置。源码注释还记过一个边界情况（见 `JdbcAdapterTest#testVolcanoPlannerInternalValid`）：某些动态元数据变化下，原擂主重算出来的代价甚至可能略微上涨。因此 `relNode == subset.best` 时必须无条件覆盖更新，并连续调用两次 `mq.clearCache` 让元数据缓存和账本保持一致。

搜索结束后，`CheapestPlanReplacer` 从根 `RelSubset` 出发，把沿途每个 `RelSubset` 机械替换成它的 `best` 节点。如果走到某个需要的 `RelSubset` 发现 `best == null`，就会转交给 `DeadEndFinder` 并抛出 `CannotPlanException`。异常文案 *"There are not enough rules to produce a node with desired properties"* 说白了就是：账本上有个分桶直到散场也没填进有限代价的物理算子。

### 4.2 `VolcanoCost` 源码里的 `if (true)`：为什么 CPU 和 I/O 只是摆设？

既然擂主全靠 `cost.isLt(subset.bestCost)` 决出，打开默认的 [`VolcanoCost.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoCost.java) 看看比较逻辑，就会撞上开头提到的第三个意外：

```java
@Override public boolean isLe(RelOptCost other) {
  VolcanoCost that = (VolcanoCost) other;
  if (true) {
    return this == that || this.rowCount <= that.rowCount;
  }
  return (this == that)
      || (this.rowCount <= that.rowCount
          && this.cpu <= that.cpu
          && this.io <= that.io);      // 永远执行不到的死代码
}

@Override public boolean isLt(RelOptCost other) {
  if (true) {
    VolcanoCost that = (VolcanoCost) other;
    return this.rowCount < that.rowCount;
  }
  return isLe(other) && !equals(other);   // 永远执行不到的死代码
}
```

这两个 `if (true)` 在上游源码里原封不动躺了很多年。`VolcanoCost` 内部确实维护着 `(rowCount, cpu, io)` 三个双精度字段，加减乘法和打印 `EXPLAIN` 时也逐维计算。但到了决定胜负的 `isLe` 和 `isLt` 里，`cpu` 和 `io` 完全成了只记账、不判案的装饰列。

这行代码带来四个很实在的后果：

1. 不传入自定义 `RelOptCostFactory` 换掉 `VolcanoCost.FACTORY`，你在算子 `computeSelfCost` 里花再大力气调 CPU 和 I/O 公式，都不会影响选出来的计划；
2. 只要两条候选计划累计的 `rowCount` 相同，裁判就判平局，谁先被枚举出来占住 `best` 谁就胜出（第七节的实跑就能看到这一幕）；
3. `upperBound.minus(...)` 做上界扣减时是三维各自相减，哪怕 `cpu` 减穿成负数，只要 `rowCount` 还是正的，比较器根本察觉不到；
4. 反过来，一旦你在自家引擎里启用了多维比较，必须先审计 Top-Down 路径里的 `minus` 减法逻辑，否则负 CPU 分量会把剪枝逻辑直接打崩。

---

## 五、两种搜索驱动器：84 行穷举队列与 11 类任务的分支限界栈

看清共享账本后，往上看 `findBestExp()` 第 ③ 步的 `ruleDriver.drive()`，两条搜索路径的区别就很明显了。切换开关是系统属性 `calcite.planner.topdown.opt`（默认 `false`）。走 JDBC 连接串可以用 `topDownOpt=true` 触发 `CalcitePrepareImpl.setTopDownOpt`；如果是直接用 `Frameworks` 或 `PlannerImpl` 编程接入，该连接参数不会透传，只能靠 JVM 参数 `-Dcalcite.planner.topdown.opt=true` 或手动调用 `planner.setTopDownOpt(true)` 开启。

### 5.1 默认路径 `IterativeRuleDriver`：极简自底向上穷举

打开 [`IterativeRuleDriver.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/IterativeRuleDriver.java)，核心循环出乎意料地短：

```java
@Override public void drive() {
  while (true) {
    LOGGER.debug("Best cost before rule match: {}", planner.root.bestCost);
    VolcanoRuleMatch match = ruleQueue.popMatch();
    if (match == null) {
      break;
    }
    try {
      match.onMatch();
    } catch (VolcanoTimeoutException e) {
      planner.canonize();
      break;
    }
    planner.canonize();
  }
}
```

早年 Calcite 试过按子集“重要性（Importance）”动态排规则优先级，后来因为维护复杂、还容易饿死某些分支，被直接删掉了。现在的 `IterativeRuleQueue` 就是个干脆的先进先出（FIFO）队列：确定性的等价替换规则（`SubstitutionRule`）进优先队列 `preQueue` 先跑，其余变换和实现规则一视同仁放进普通 `queue` 顺序弹出。只要规则没耗尽、也没撞上 `VolcanoTimeoutException` 超时，循环就会一直跑下去，靠 `RelDigest` 去重和 `skipMatch()` 环路检测控住规模，把能触发的候选全塞进账本比一遍。

### 5.2 可选路径 `TopDownRuleDriver`：Cascades 任务栈与栈序反转技巧

把 `topDownOpt` 设成 `true` 后，接管搜索的是实现完整 Cascades 协议的 [`TopDownRuleDriver.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/TopDownRuleDriver.java)。它用一个后进先出栈（1.43 开发线把过时的 `Stack<Task>` 换成了 `ArrayDeque<Task>`，队首 `push/pop` 行为一致）来驱动 11 类任务：

| 任务类别 | 包含的具体任务与分工 |
| --- | --- |
| **子集生命周期** | `OptimizeGroup`（入口检查已有 Winner，否则压入组内表达式任务）、`GroupOptimized`（收尾打上 `taskState = COMPLETED` 印章） |
| **逻辑空间探索** | `OptimizeMExpr`（区分 `explore` 仅做逻辑扩展与完整实现两模式）、`ExploreInput` + `EnsureGroupExplored`（深入并回收子组的逻辑变换） |
| **规则精准触发** | `ApplyRules`（探索期仅放行 `isTransformationRule`，实现期全放开）、`ApplyRule`（执行单次规则匹配） |
| **物理输入寻优与剪枝** | `OptimizeInput1`（单输入快路径）、`OptimizeInputs`（多输入有状态推进，逐个孩子收紧预算）、`CheckInput`（校验子 Winner，失败则连坐放弃兄弟分支） |
| **属性自底向上反哺** | `DeriveTrait`（当子节点交付了比要求更强的属性时，唤醒父物理算子推导新形态） |

读 `TopDownRuleDriver` 时，有两处压栈写法和实际执行顺序正好相反，不留意很容易看反。

第一处是 `OptimizeGroup.perform()` 对补偿算子（Enforcer，比如为满足排序要求补插的 `Sort`）做的降权处理：

```java
List<RelNode> physicals = new ArrayList<>();
for (RelNode rel : group.set.rels) {
  if (planner.isLogical(rel)) {
    tasks.push(new OptimizeMExpr(rel, group, false));
  } else if (rel.isEnforcer()) {
    // Enforcers have lower priority than other physical nodes.
    physicals.add(0, rel);
  } else {
    physicals.add(rel);
  }
}
for (RelNode rel : physicals) {
  tasks.push(...);
}
```

乍一看 `physicals.add(0, rel)` 把 Enforcer 插到列表开头，容易误以为要让它先跑。可下面紧跟着的循环把 `physicals` 依次 `push` 进后进先出的 `tasks` 栈。排在索引 `0` 的 Enforcer 最先入栈，被压到了栈底；排在后面的真实物理算子最后入栈，反而最先弹出。注释把原因说得很直白：必须先跑真实物理算子，尽快拿出一个有限的 `upperBound`。如果让代价无穷大的占位 Enforcer 先跑，上界一直是 `inf`，剪枝根本起不来。`TopDownRuleQueue` 里也用了同样的手法：`SubstitutionRule` 被 `addLast` 塞到双端队列末尾，正是因为消费时从尾部先取，这样等价替换就会排在物理实现之前执行。

有了显式任务栈，分支限界剪枝才能转起来。它的直觉很简单：手里已经握着一份花 100 块就能跑通的方案，那遇到另一条新路时，只要算子自身开销加上还没展开的兄弟分支“最乐观也得花的钱”已经超过 100，就没必要再往下搜。Calcite 把这个闭环拆成三道环节：

1. **严苛的 Winner 认证（`RelSubset.getWinnerCost`）**：Top-Down 模式下，账本里有 `best` 不算完工，必须同时满足 `taskState == OptimizeState.COMPLETED` 且 `bestCost.isLe(upperBound)`，才算拿到合法 Winner。
2. **仅对物理节点生效的下界估计（`RelMdLowerBoundCost`）**：光有上界不够，还得估出未优化分支至少要花多少钱（Lower Bound）。翻开 [`RelMdLowerBoundCost.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMdLowerBoundCost.java) 会发现，遇到逻辑节点（`planner.isLogical(node)`）它直接返回 `null`。也就是说，在物理候选浮出来之前，Calcite 不会拿逻辑行数提前算下界剪枝；只有物理算子登场后，它才累加自身非无穷代价和各输入的已知下界。
3. **逐个孩子收紧预算（`OptimizeInputs` + `CheckInput`）**：像 Join 这类多输入物理算子，在依次优化第 `i` 个孩子时，分给它的成本天花板等于父预算扣掉自身开销，再减去其余兄弟孩子的下界之和：

$$\text{UB}(\text{child}_i) = \text{UB}(\text{subset}) - \text{SelfCost}(\text{parent}) - \sum_{j \neq i} \text{LB}(\text{child}_j)$$

一旦第 `0` 号孩子拿回真实 Winner，`CheckInput` 立刻用这笔更紧的实付账单换掉原先粗糙的下界，把第 `1` 号孩子的预算压得更低。反过来，要是第 `0` 号孩子在预算内找不到解，`CheckInput` 会直接把 `lowerBoundSum` 置成无穷大，跳过第 `1` 号孩子的搜索。

---

## 六、Trait 补偿协议：`AbstractConverter` 占位符与 `PhysicalNode` 按需传导

除了剪枝，两种驱动器的另一处分水岭在于物理属性补救：父算子要求输入按某列排好序或按某列分桶，但手头现有的子算子并不满足，该怎么补救？

先看属性满足的底层判定。打开 [`RelTraitSet.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/RelTraitSet.java) 的 `satisfies` 方法，循环上限写的是 `Math.min(this.size(), that.size())`，较短集合里未声明的尾部维度会自动视为满足；遇到复合排序属性 `RelCompositeTrait` 时则先做 `simplify()` 折叠。每个 `RelSubset` 还用 `state` 位掩码区分了两种身份：下层算子实际交付出来的属性调 `setDelivered()`，首次交付时置位 `triggerRule = true` 唤醒规则匹配；上层算子伸手索要的属性调 `setRequired()`，只立靶子不虚触发规则。如果推导出的新需求刚好落回孩子原本所在的 `subset`，还会调 `disableEnforcing()` 关掉无意义的自我补偿。

两套驱动器的真正分岔点在 [`RelSet.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/RelSet.java) 的 `addConverters` 调用里：

```java
addConverters(subset, required, !planner.topDownOpt);
```

第三个参数叫 `useAbstractConverter`，传进去的值正好是 `!planner.topDownOpt`。这一行直接切出了两套不同的补偿做法：

| 对照维度 | 默认自底向上路径（`topDownOpt = false`） | 可选自顶向下路径（`topDownOpt = true`） |
| --- | --- | --- |
| **注入的补偿节点** | `new AbstractConverter(cluster, from, null, toTraitSet)` | 调用目标约定的 `convention.enforce(from, toTraitSet)` |
| **自身代价与可执行性** | `makeInfiniteCost()`，纯逻辑占位符，绝不可能被直接选中 | 如 `EnumerableSort`，直接携带有限真实物理代价参与打擂 |
| **如何落地成真算子** | 靠内嵌的 `ExpandConversionRule` 调 `changeTraitsUsingConverters` 展开 | 生下来就是真算子，无需二次规则展开 |

为什么默认路径非要绕 `AbstractConverter` 这个弯？因为在没有自顶向下任务栈的情况下，子算子是在知道父需求之前就被枚举出来的。要把“无序的 `ENUMERABLE` 子集”和父节点想要的“有序 `ENUMERABLE.[0]` 子集”连起来，`RelSet` 只能先在中间插一个无穷代价的 `AbstractConverter` 当引线。等队列排到 `ExpandConversionRule` 时，再调用 `TraitDef.convert()`（例如 [`CollationConversionTest.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/test/java/org/apache/calcite/plan/volcano/CollationConversionTest.java) 验证的转出 `PhysicalSort`）把它换成真正的排序算子。`AbstractConverter` 源码注释自己也写得很坦白：*"AbstractConverters can be messy, so they restrain themselves"*。转换器乱生很容易组合爆炸，所以它给自己立了条规矩：只要目标 `RelSubset` 里已经有了代价小于无穷大的现成实现，就不再触发。

切到 `topDownOpt = true` 后就直白多了。[`EnumerableConvention.enforce()`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/adapter/enumerable/EnumerableConvention.java) 直接一步到位：方言不对就调转换器，缺 `RelCollation` 排序就直接 `EnumerableSort.create(...)` 造出真算子丢进账本比价。

更进一步，Calcite 没有像 StarRocks 那样写一个包揽全局算子的中央 `RequiredPropertyDeriver`，而是把双向属性协商下放给了每个物理算子实现的 [`PhysicalNode.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/PhysicalNode.java) 接口。协商分两个方向：一是父节点带着需求敲门，问子节点能不能配合（自顶向下）；二是子节点刚好顺路产出了一项强属性（比如索引扫描天然有序），反过来问父节点能不能借此省一次排序（自底向上）。

- **自顶向下传需求（`passThroughTraits`）**：算子接到父节点的排序要求后，自己判断是否能转译给孩子。拿 [`EnumerableMergeJoin.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/adapter/enumerable/EnumerableMergeJoin.java) 来说，如果父要求的排序列刚好等于左连接键，就原样下压给左输入，并映射到右连接键压给右输入；如果只是左连接键的前缀，就用 `extendCollation` 补全后再下压；否则直接返回 `null` 拒绝。
- **自底向上推能力（`deriveTraits` + `DeriveMode`）**：某子集产出新的排序属性后，`DeriveTrait` 任务按算子声明的 [`DeriveMode`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/DeriveMode.java)（`LEFT_FIRST`、`RIGHT_FIRST`、`BOTH`、`OMAKASE` 或 `PROHIBITED`）回调父算子。`EnumerableMergeJoin` 声明了 `DeriveMode.BOTH`，左右任一侧交付了覆盖连接键的排序属性，它就能反推出另一侧的配对排序，生成新的有序 Merge Join 变体。顺带一提，1.43 开发线也修掉了它 `implement()` 代码生成里单列布尔连接键被误推为 `Predicate1` 的问题，显式锁定了 `Function1.class`。

把自顶向下压需求、`Convention.enforce()` 兜底补偿和自底向上反哺串在一条时间线上，整个 `PhysicalNode` 协商过程就清楚了：

![Calcite Top-Down 模式下 PhysicalNode 双向 Trait 协商与补偿](/images/diagrams/opt-calcite-trait-negotiation.svg)

*图 4：`TopDownRuleDriver` 驱动的双向 Trait 协商。上层经 `passThroughTraits` 向子 `RelSubset` 下压排序或分布需求，缺失时由 `Convention.enforce()` 补齐；下层若天然交付索引顺序或分桶属性，则经 `DeriveTrait` 回调 `deriveTraits`，派生出免除冗余 `Sort`/`Exchange` 的父算子新变体。*

---

## 七、真实运行 Trace 走读：`Join + ORDER BY` 在两种驱动器下的平局与负 CPU 现场

光读源码还不够直观，我在本地用 `ReflectiveSchema` 搭了一个完全可复现的内存测试集亲手跑了一轮。员工表 `emps` 放 `10,000` 行（`deptno = i % 10`），部门表 `depts` 放 `10` 行，跑一条最常见的连接排序 SQL：

```sql
SELECT e.deptno, e.ename, d.dname
FROM emps e JOIN depts d ON e.deptno = d.deptno
ORDER BY e.deptno;
```

同时打开 `log4j.logger.org.apache.calcite.plan.volcano.task=DEBUG`，抓下 `CalciteTrace.getPlannerTaskTracer()` 的完整轨迹。进 `VolcanoPlanner` 前，两条路径拿到的初始逻辑计划一模一样：

```text
LogicalSort(sort0=[$0], dir0=[ASC])
  LogicalProject(deptno=[$2], ename=[$1], dname=[$4])
    LogicalJoin(condition=[=($2, $3)], joinType=[inner])
      LogicalTableScan(table=[[hr, emps]])
      LogicalTableScan(table=[[hr, depts]])
```

跑完 `findBestExp()`，两条驱动器交出的物理树出现了微妙差异：

- **默认驱动器（`topDownOpt = false`）选出的物理树（大表 `emps` 在左，`depts` 在右）**：

```text
EnumerableCalc(deptno=[$t1], ename=[$t0], dname=[$t3])
    : cumulative cost = {70030.0 rows, 2007540.5914138353 cpu, 0.0 io}
  EnumerableMergeJoin(condition=[=($1, $2)], joinType=[inner])
      : cumulative cost = {55030.0 rows, 1902540.5914138353 cpu, 0.0 io}
    EnumerableSort(sort0=[$1], dir0=[ASC])
        : cumulative cost = {30000.0 rows, 1902069.0743952366 cpu, 0.0 io}
      EnumerableCalc(ename=[$t1], deptno=[$t2])
          : cumulative cost = {20000.0 rows, 60001.0 cpu, 0.0 io}
        EnumerableTableScan(table=[[hr, emps]])
            : cumulative cost = {10000.0 rows, 10001.0 cpu, 0.0 io}
    EnumerableSort(sort0=[$0], dir0=[ASC])
        : cumulative cost = {20.0 rows, 471.5170185988092 cpu, 0.0 io}
      EnumerableTableScan(table=[[hr, depts]])
          : cumulative cost = {10.0 rows, 11.0 cpu, 0.0 io}
```

- **自顶向下驱动器（`topDownOpt = true`）选出的物理树（小表 `depts` 被换到了左边！）**：

```text
EnumerableCalc(deptno=[$t3], ename=[$t2], dname=[$t1])
    : cumulative cost = {70030.0 rows, 2007540.5914138353 cpu, 0.0 io}
  EnumerableMergeJoin(condition=[=($0, $3)], joinType=[inner])
      : cumulative cost = {55030.0 rows, 1902540.5914138353 cpu, 0.0 io}
    EnumerableSort(sort0=[$0], dir0=[ASC])          ← 10 行的 depts 跑到了左侧
        : cumulative cost = {20.0 rows, 471.5170185988092 cpu, 0.0 io}
      EnumerableTableScan(table=[[hr, depts]])
    EnumerableSort(sort0=[$1], dir0=[ASC])          ← 10000 行的 emps 跑到了右侧
        : cumulative cost = {30000.0 rows, 1902069.0743952366 cpu, 0.0 io}
      EnumerableCalc(ename=[$t1], deptno=[$t2])
        EnumerableTableScan(table=[[hr, emps]])
```

对照这两棵树，前面拆过的源码细节都对上了号。先看顶层的 `LogicalSort`，它在两条路径下都消失了：左右输入经 Enforcer 补上 `EnumerableSort` 送进 `EnumerableMergeJoin` 后，Merge Join 输出的排序属性直接满足了根节点的 `ORDER BY e.deptno`，省掉了最外层二次排序。再看左右表位置为什么正好相反：内连接交换左右孩子后，双侧扫描、投影和排序的累计成本完全对称，总账都是 `70030.0 rows, 2007540.59 cpu`。在账本上这是绝对平局。默认队列先枚举出“`emps` 在左”，Top-Down 栈受交换律和 `DeriveMode.BOTH` 的推进次序影响，先锁定了“`depts` 在左”。后续平局候选过不了 `cost.isLt(subset.bestCost)` 的严格小于号，于是两边各自保住了先手擂主。

再把 Top-Down 模式打出来的 410 行 `Execute task` 日志摊开看。里面真正执行规则变换的 `ApplyRule` 只有 41 次，剩下 90% 的任务都在做组状态推进、输入预算切割和属性反哺。抽五个关键阶段出来，整套机制的运行轨迹清清楚楚：

```text
// 阶段 ①：根组启动，ensureRootConverters() 塞进来的根 AbstractConverter 当场现身！
Execute task: OptimizeGroup(group=rel#41:RelSubset#5.ENUMERABLE.[0], upperBound={inf})
Execute task: OptimizeInput1(mExpr=rel#42:AbstractConverter.ENUMERABLE.[0](
                 input=RelSubset#36,convention=ENUMERABLE,sort=[0]), upperBound={inf})
Execute task: OptimizeGroup(group=rel#36:RelSubset#5.NONE.[0], upperBound={inf})
Skip optimizing because of traits: rel#42:AbstractConverter.ENUMERABLE.[0](...)

// 阶段 ②：explore=true，自顶向下深入叶子，仅触发 JoinCommuteRule 等纯逻辑变换规则
Execute task: OptimizeMExpr(mExpr=rel#31:LogicalJoin.NONE.[](...), explore=true)
Execute task: ExploreInput(group=rel#29:RelSubset#1.NONE.[])
Execute task: ApplyRules(mExpr=rel#31:LogicalJoin.NONE.[](...), exploring=true)

// 阶段 ③：首个物理连接 EnumerableHashJoin 登场，在无穷上界 {inf} 下摸底建立首个可行成本
Execute task: OptimizeInputs(mExpr=rel#74:EnumerableHashJoin.ENUMERABLE.[](...),
                 upperBound={inf}, processingChild=0)

// 阶段 ④：有限上界正式激活！第 0 号孩子解出后，第 1 号孩子的上界收紧至 45033.02 rows
Execute task: OptimizeInputs(mExpr=rel#91:EnumerableMergeJoin.ENUMERABLE.[[0], [3]](
                 left=RelSubset#87,right=RelSubset#89,...),
                 upperBound={45033.02585092994 rows, 30012.0 cpu, 0.0 io}, processingChild=1)

// ★ 抓获负 CPU 案发现场：upperBound.minus 逐维相减产生 -29527 与 -4008165 的负 CPU！
Execute task: OptimizeGroup(group=rel#98:RelSubset#3.ENUMERABLE.[2],
                 upperBound={30044.02585092994 rows, -29527.48298140119 cpu, 0.0 io})
Execute task: OptimizeGroup(group=rel#58:RelSubset#6.ENUMERABLE.[],
                 upperBound={30044.02585092994 rows, -4008165.7846168266 cpu, 0.0 io})

// 阶段 ⑤：DeriveTrait 上拉属性，ExpandConversionRule 展开根转换器，根组 COMPLETED 收官
Execute task: DeriveTrait(mExpr=rel#95:EnumerableMergeJoin.ENUMERABLE.[0](...),
                 group=rel#96:RelSubset#6.ENUMERABLE.[0])
Execute task: ApplyRule(match=rule [ExpandConversionRule] rels [#42], exploring=false)
Execute task: GroupOptimized(group=rel#41:RelSubset#5.ENUMERABLE.[0], upperBound={inf})
```

留意阶段 ④ 那两行 `cpu = -29527.48` 和 `cpu = -4008165.78`。下界估算和上界逐维相减在 `cpu` 这一维其实早就减成了负数。之所以整趟搜索没崩，全是因为 `VolcanoCost.isLe` 里的那个 `if (true)` 只盯着 `rowCount` 看，把 `cpu` 维度直接忽略过去了。

---

## 八、出了 Memo 之后：物理后处理、执行边界与工程落地指南

当 `VolcanoPlanner.findBestExp()`（或者 StarRocks 的 `extractBestPlan`、Doris 的 `chooseBestPlan`）从根等价组里取出代价最低的物理树时，规划工作其实还没结束。工业界优化器在这之后都排着一串物理后处理（Post-CBO Physical Rewrite）流水线。

为什么不把这些细节一起塞进 Memo 里算完？看看具体项目就明白了。比如 Runtime Filter 拓扑穿线（在 Join Build 端收集键摘要，再旁路下推给 Probe 端提前过滤），或者低基数全局字典延迟解码（Decode）。再比如全局延迟物化（Global Late Materialization，简称 GLM，等过滤做完再按行号回表捞其余列），还有局部公共子表达式抽取和 Fragment 管道切分。它们都有两个共同点：要么强依赖“谁是 Build、谁是 Probe、哪里插了 Shuffle”的最终定型拓扑；要么在 Memo 里给成千上万个半成品候选逐一挂载，会把规划耗时拉高一个数量级。

因此三套系统都在 CBO 出口后单独设了一段精装修通道：

- **Calcite [`Programs.standard()`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/tools/Programs.java)**：在 `findBestExp()` 之后紧跟第二轮 Hep `calc()` 通道，做物理表达式合并与微调（源码里称为物理 `tweaks`）；
- **StarRocks [`QueryOptimizer`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java)**：先跑 `physicalRuleRewrite()`（冗余 Shuffle 裁剪、流式 `SortAgg` 标记、低基数字典插入、谓词重排、`WidenProjectionNullableRule` 对齐槽位可空性，最后用 `GlobalLateMaterializationRewriter` 插入 `FETCH` 算子），再跑 `dynamicRewrite()`（消除倾斜洗牌、应用历史调优指南）；
- **Doris [`PlanPostProcessors.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/processor/post/PlanPostProcessors.java)**：在 [`NereidsPlanner`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/NereidsPlanner.java) 选出最优树后，串行做单调函数分区裁剪推导（`AddMonotonicFunctionPruningPredicates`）、公共子表达式消除、TopN 延迟物化、Fragment 切分，以及 `RuntimeFilterGenerator` 穿线与无效剪枝。

这个阶段有一条不能破的规矩：后处理只能做不推翻全局代价契约的局部增效，且必须守住执行器的物理类型契约。比如 StarRocks 主干特意规定 `WidenProjectionNullableRule` 必须排在全局延迟物化之前。因为 `FETCH` 算子直接从存储层往目标槽位填值，如果上层投影把列的可空性收窄了，延迟物化就会拼出可空性不匹配的非法内存引用。

顺着后处理再往前看一步，就会碰到大家常问的边界问题：运行时统计反馈和 Dynamic Filter，到底归不归 Calcite 管？先把常被混为一谈的四类优化按时间轴切开：

| 优化机制 | 事实产生时机 | 作用半径 | 是否重构当前查询的 Join 树？ |
| --- | --- | --- | --- |
| **静态统计信息（Static Stats）** | 查询规划前 | 当前查询 CBO 计价 | 是，编译期敲定物理树 |
| **历史执行反馈（HBO / Tuning Guide）** | 上一次查询跑完后 | **后续**同骨架相似查询 | 是，纠偏下一次规划的基数或算子选型 |
| **运行时过滤（Runtime / Dynamic Filter）** | 当前查询 Build 端跑完瞬间 | 当前查询 Probe 端未读数据 | **否**，保持原树不变，走旁路摘要裁剪 |
| **执行中途重优化（Mid-Query Re-opt / AQE）** | 当前 Shuffle / Stage 物化边界 | 当前查询尚未启动的上游阶段 | 是，需运行期中断并迁移中间状态 |

翻遍 Calcite Core 的 `core/src/main/java`，你找不到任何分布式 `RuntimeFilter` 协议、跨节点 Bloom 合并器，也没有中途挂起流水线的状态机。这不是 Calcite 漏写了，而是可嵌入规划库和宿主执行内核之间的天然分界：

![Calcite 的职责边界：规划、执行与反馈各自由谁负责](/images/calcite-feedback-boundary.svg)

*图 5：Calcite Core 与宿主引擎的职责切分。Calcite 止步于规划侧扩展点（`RelMetadataProvider`、`Context`、自定义物理 `RelNode` 与 `Convention.enforce()`）。至于 Build 端键值收集、跨节点合并投递、Scan 页级下推以及历史统计回流（如 StarRocks [`PlanTuningAdvisor`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/feedback/PlanTuningAdvisor.java)、Doris [`HboPlanStatisticsProvider`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/stats/HboPlanStatisticsProvider.java) 与 [`HboStatsCalculator`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/stats/HboStatsCalculator.java)），都必须由拥有网络交换与存储扫描器的宿主引擎闭环实现。*

### 8.1 三套优化器全景对照：通用框架 vs 垂直一体化 MPP 内核

走完全链路，把 Apache Calcite 和系列第 3 篇的 [StarRocks Optimizer]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 以及 Apache Doris Nereids 放到一张表里，每处架构取舍都落到了具体类上：

| 对比维度 | Apache Calcite (`Hep` + `Volcano`) | StarRocks FE Optimizer | Doris Nereids |
| --- | --- | --- | --- |
| **核心架构定位** | 多数据源可嵌入代数与搜索框架 | 垂直整合 MPP 原生优化器 | 垂直整合 MPP 原生优化器 |
| **算子与标量表示** | `RelNode` / `RexNode` | `Operator` / `ScalarOperator` | `Plan` / `Expression` |
| **启发式重写层（RBO）** | `HepPlanner` + `HepProgram` | 树重写任务栈 + 分阶段 `RuleSet` | `Rewriter` + `RewriteJob` |
| **物理属性子目标表示** | `RelSubset = RelSet × RelTraitSet`（编码进算子节点） | `Group.lowestCostExpressions`（按 `PhysicalPropertySet` 哈希分桶） | `Group` + `lowestCostPlans[PhysicalProperties]` |
| **统计与元数据传递** | 动态分派总线 `RelMetadataQuery` | 内置 `StatisticsCalculator` 与属性推导器 | 内置 `StatsCalculator` 与 `DataTrait` |
| **默认代价裁判** | `VolcanoCost` 硬编码只比对 `rowCount` | `realCost = 0.5·cpu + 2.0·mem + 1.5·net` 多维标定 | CPU / Memory / Network 加权多维代价模型 |
| **分支限界剪枝** | 默认驱动器零剪枝；仅 `topDownOpt=true` 且物理候选出现后生效 | `EnforceAndCostTask` 原生内置上界收紧与 `costLowerBounds` 拦截 | Cascades 任务栈原生支持上下界剪枝 |
| **属性双向传导位置** | 分散在各物理算子的 `PhysicalNode.passThrough* / derive*` | 集中式 `RequiredPropertyDeriver` + `OutputPropertyDeriver` + `Guarantor` | `RequestPropertyDeriver` + `ChildOutputPropertyDeriver` + `EnforceMissingPropertiesHelper` |
| **Enforcer 代价形态** | 默认路径先塞无穷代价 `AbstractConverter`，再靠规则二次展开；Top-Down 走 `Convention.enforce()` | `Exchange` / `Sort` 直接以真实物理算子计价入账 | `Distribution` / `Order` Enforcer 直接计价入账 |
| **Null-Rejecting 证明** | `Strong` 算子策略表 + 谓词元数据 | `Utils.canEliminateNull` + `JoinPredicatePushdown` | 槽位代换 `NULL` 后常量折叠（区分谓词与聚合参数） |
| **Outer Join 重排** | `MultiJoin + Lopt`；实验级 CD-C `DPHyp` | 二维能力矩阵 + 按表数分级回退 | 局部探索规则 + CD-C `DPHyp` 超图枚举 |
| **CBO 物理后处理** | `Programs.sequence` + 二阶段 `Calc` | `physicalRuleRewrite` + `dynamicRewrite` | `PlanPostProcessors` |
| **跨查询历史反馈** | 开放 `RelMetadataProvider` 供外部注入 | `PlanTuningAdvisor` 调优指南缓存 | `HboPlanStatisticsProvider` 历史统计匹配 |

说到底，两边换的是不一样的东西。Calcite 付出了多层抽象税，换来跨生态、多 Convention 复用的上限。StarRocks 和 Doris 清楚自家执行器怎么跑 Hash Shuffle、怎么管内存和列存分桶，于是付出自研成本，换来从优化器物理属性直通列存 `Segment` 与向量化算子的垂直协同。

### 8.2 排障七步证据链与 Calcite 集成四条避坑清单

线上排查慢 SQL 时，无论面对哪一套 CBO，最忌讳看到烂计划就去改代价公式系数。更稳妥的做法是沿着七步证据链逐层排查，同时记住两条底线：统计未知（Unknown）不等于零成本（Zero），搜索超时截断（Timeout）也不等于证明了全局最优。

1. **先确认合法候选有没有生成**：借助 Calcite [`RuleMatchVisualizer`](https://calcite.apache.org/javadocAggregate/org/apache/calcite/plan/visualizer/RuleMatchVisualizer.html) / `RelOptListener`，或引擎的 `TRACE LOGS OPTIMIZER`，核对外连接是否化简成功、重排规则有没有因表数超限被熔断。
2. **检查目标物理属性（Trait / Property）是否可达**：看看是不是少了对应的 Converter 或 Enforcer，导致整条分支凑不出根节点要的属性。
3. **抓基数估算第一次偏离数量级的算子**：从底表 `Scan` NDV 到 `Filter` 联合选择率，再到 `Join` 输出行数逐层核对，确认有没有因缺统计回退到拍脑袋的默认值。
4. **拆开胜出与落选候选的 Cost 分项**：看清到底是内存惩罚、网络洗牌还是 CPU 权重左右了胜负。
5. **核对搜索预算闸门**：查查 DP 表 `bloat` 上限、规则匹配次数和超时阈值，有没有把好计划提前截掉。
6. **比对刚出 Memo 时的物理树与最终 Fragment**：确认物理后处理有没有无意破坏数据分布或列的可空性契约。
7. **用四维单测锁死规则边界**：补齐 Positive、Negative、Fixpoint、Property 四类测试，重点覆盖 `b.x IS NULL`、`coalesce(b.x, 0) > 1`、`ROW(a,b) IS DISTINCT FROM ROW(c,d)` 和 `NOT IN / NOT EXISTS` 等反例数据。

如果你的团队打算在自家系统里深度集成或改造 Calcite 的 `VolcanoPlanner`，设计评审时还有四条具体坑位值得提前核对：

1. **想让 CPU、内存或网络字节决定选型，先换掉 `VolcanoCost.FACTORY`**：实现自己的 `RelOptCost` 与 `RelOptCostFactory`，同时检查 `VolcanoPlanner.getCost` 里的 `!zeroCost.isLt(cost)` 判定，别让零行高算力的算子被悄悄抹平成 `TINY`。
2. **启用多维代价比较前，先修 `minus()` 减法下溢**：如果在 `topDownOpt = true` 下让 `isLe` 开始检查 CPU 或网络维度，必须保证 `minus()` 扣减上界时的下界估计自洽，或者加上非负截断保护，否则负 CPU 上界会误杀大批合法物理分支。
3. **打开 `topDownOpt = true` 不只是改一行配置**：自定义物理算子必须完整实现 `PhysicalNode` 接口（`passThroughTraits`、`deriveTraits` 和合适的 `DeriveMode`），否则父节点的排序或分布需求压不下去。
4. **在自定义 `Convention` 里把 `enforce()` 写全**：这是自顶向下模式生成 `Sort` 与 `Exchange` 补偿算子的唯一正规入口。再配齐 `canConvertConvention` 和 `useAbstractConvertersForConversion` 的返回契约，才能避开难以定位的 `CannotPlanException`。

### 8.3 关键源码索引

| 核心主题 | 所属项目 | 关键源码路径 |
| --- | --- | --- |
| Hep 与 Volcano 双引擎核心 | Apache Calcite | [`HepPlanner.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/hep/HepPlanner.java)、[`HepProgramBuilder.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/hep/HepProgramBuilder.java)、[`VolcanoPlanner.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoPlanner.java)、[`Programs.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/tools/Programs.java) |
| 子集账本、默认代价与下界元数据 | Apache Calcite | [`RelSubset.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/RelSubset.java)、[`RelSet.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/RelSet.java)、[`VolcanoCost.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/VolcanoCost.java)、[`RelMetadataQuery.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMetadataQuery.java)、[`RelMdLowerBoundCost.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMdLowerBoundCost.java) |
| 两种 RuleDriver 与开关配置 | Apache Calcite | [`IterativeRuleDriver.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/IterativeRuleDriver.java)、[`IterativeRuleQueue.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/IterativeRuleQueue.java)、[`TopDownRuleDriver.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/TopDownRuleDriver.java)、[`TopDownRuleQueue.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/TopDownRuleQueue.java)、[`CalciteSystemProperty.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/config/CalciteSystemProperty.java)、[`CalciteConnectionProperty.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/config/CalciteConnectionProperty.java) |
| Trait 补偿、Converter 与物理节点传导 | Apache Calcite | [`RelTraitSet.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/RelTraitSet.java)、[`RelCollationTraitDef.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/RelCollationTraitDef.java)、[`AbstractConverter.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/volcano/AbstractConverter.java)、[`CollationConversionTest.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/test/java/org/apache/calcite/plan/volcano/CollationConversionTest.java)、[`PhysicalNode.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/PhysicalNode.java)、[`DeriveMode.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/DeriveMode.java)、[`EnumerableConvention.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/adapter/enumerable/EnumerableConvention.java)、[`EnumerableMergeJoin.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/adapter/enumerable/EnumerableMergeJoin.java)、[`EnumerableMergeJoinRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/adapter/enumerable/EnumerableMergeJoinRule.java) |
| Null-Rejecting 与谓词传递推导 | Apache Calcite | [`Strong.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/Strong.java)、[`FilterJoinRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/FilterJoinRule.java)、[`RelOptUtil.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/plan/RelOptUtil.java)、[`RelMdPredicates.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/metadata/RelMdPredicates.java)、[`JoinPushTransitivePredicatesRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinPushTransitivePredicatesRule.java)、[`JoinDeriveIsNotNullFilterRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinDeriveIsNotNullFilterRule.java) |
| MultiJoin 启发式与超图 DPHyp 重排 | Apache Calcite | [`JoinToMultiJoinRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinToMultiJoinRule.java)、[`LoptOptimizeJoinRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/LoptOptimizeJoinRule.java)、[`JoinToHyperGraphRule.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/JoinToHyperGraphRule.java)、[`ConflictDetectionHelper.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/ConflictDetectionHelper.java)、[`DpHyp.java`](https://github.com/apache/calcite/blob/e8e0dd54145c44f61b73acad1ffb96c14bddff78/core/src/main/java/org/apache/calcite/rel/rules/DpHyp.java) |
| 优化总控、外连接收紧、重排与反馈 | StarRocks | [`QueryOptimizer.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java)、[`JoinPredicatePushdown.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rewrite/JoinPredicatePushdown.java)、[`JoinReorderProperty.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/join/JoinReorderProperty.java)、[`PlanTuningAdvisor.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/feedback/PlanTuningAdvisor.java) |
| Nereids 空值折叠、CD-C 超图、后处理与 HBO | Apache Doris | [`NereidsPlanner.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/NereidsPlanner.java)、[`ExpressionUtils.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/util/ExpressionUtils.java)、[`EliminateOuterJoin.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/rules/rewrite/EliminateOuterJoin.java)、[`ConflictRulesMaker.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/jobs/joinorder/hypergraph/ConflictRulesMaker.java)、[`JoinOrderJob.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/jobs/joinorder/JoinOrderJob.java)、[`PlanPostProcessors.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/processor/post/PlanPostProcessors.java)、[`HboPlanStatisticsProvider.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/stats/HboPlanStatisticsProvider.java)、[`HboStatsCalculator.java`](https://github.com/apache/doris/blob/5202d06dd8feb3390ff32839227eeee89c345b57/fe/fe-core/src/main/java/org/apache/doris/nereids/stats/HboStatsCalculator.java) |

---

> **源码基线说明**：文中的源码链接及第七节实跑输出的物理计划、代价与 410 条任务 Trace，均基于 `apache/calcite` 提交 `e8e0dd5`（2026-05-04，介于 1.41.0 与 [1.42.0 正式版](https://calcite.apache.org/docs/history.html#1420--2026-05-31)之间，采用 `Programs.standard()` 阶段编排配合默认 Enumerable 规则集运行）、`StarRocks/starrocks` 提交 `0fd27fd`（2026-03-30）及 `apache/doris` 提交 `5202d06`（2026-08-21）。2026-10 已对照上游快照 Calcite `68f1613`（1.43.0 开发线）、StarRocks `f977b53` 与 Doris `7ac0eb2f` 完成复核：`RelSubset` 账本字段、`VolcanoCost` 的 `if (true)` 单维比较、`IterativeRuleDriver`（84 行）、`RelMdLowerBoundCost`、Trait 补偿协议及框架分工均未变化。期间上游的几项关键修正与演进已同步融入正文：Calcite 修复多字段 `RelOptUtil.isDistinctFrom()` 的 `OR/AND` 组合逻辑及 `RelMdPredicates` 右外连接推导归类，新增 `EmptyRowTypePolicy` / `checkEmptyRowType`，将 `TopDownRuleDriver` 栈容器由 `Stack` 改为 `ArrayDeque`，并在 `EnumerableMergeJoin` 中为布尔键显式标注 `Function1.class`；StarRocks 在 `GlobalLateMaterializationRewriter` 前置入 `WidenProjectionNullableRule`；Doris 将 `inferNotNull` 按过滤谓词与忽略空值聚合参数分拆，放宽 `OuterJoin*Project` 规范化匹配，并在 `RuntimeFilterPruner` 保留分区/分桶裁剪过滤器。
