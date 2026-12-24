---
title: "从零实现一个 Cascades Optimizer：optd 全链路源码剖析"
date: 2026-09-01T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-optd-cascades-optimizer"
categories:
  - 数据库
tags:
  - optd
  - Cascades Optimizer
  - 查询优化器
  - Memo
  - DataFusion
  - CBO
description: "从亲手实现一个现代 Cascades Optimizer 的视角，结合 optd 源码，沿着一条 SQL 从接入、Memo 去重、规则匹配、异步递归搜索、手算 Winner 到自适应反馈与 DataFusion 执行计划落地的完整链路拆解核心机制。"
draft: false
toc: true
math: true
---

> 本系列第 2/3 篇 · 优化器 / Cascades · [上一篇]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}}) · [下一篇]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}})

如果从零写一个查询优化器（Query Optimizer），最顺手的做法通常是拿到语法解析器吐出的逻辑计划树，写十几条自顶向下的改写函数。遇到过滤条件就往下推，遇到两表连接就把小表挪到左边，最后把每个逻辑节点逐个替换成物理算子。

只要查询稍微复杂一点，这种“在单棵树上原地修剪”的写法很快就会卡住。不妨看一条最普通的三表内连接（Inner Join）：

```sql
SELECT *
FROM a
JOIN b ON a.k = b.k
JOIN c ON b.k = c.k;
```

解析器最初给出的通常是一棵左深树 `Join(Join(Scan(a), Scan(b)), Scan(c))`。可真要挑出最快的执行方案，我们得同时面对连接顺序重排（Join Reordering）与物理算子选型的组合膨胀。

单看三张表，就能摆出 `Join(Scan(a), Join(Scan(b), Scan(c)))`、`Join(Scan(c), Join(Scan(b), Scan(a)))` 等多种树形，每个逻辑 `Join` 又可以落成 Nested Loop Join、Hash Join 或 Merge Join。如果每次试一种新顺序都把整棵计划树拷贝一遍，`Scan(a)` 和 `Join(b, c)` 这样的公共子树会被反复构造。更让人别扭的是子结论没法复用。哪怕费劲算清楚 `b ⋈ c` 用 Hash Join 最便宜、大约输出 500 行，外层换个方式拿 `a` 从左边连还是从右边连，原地改树都借不上这笔账，只能重算一遍。

还有一个更棘手的两难。像去掉多余投影或常量折叠这类改动稳赚不赔，原地覆盖没问题；但交换连接顺序、或者跨连接下推过滤条件到底划不划算，在底层物理算子算完总账之前谁也说不准。如果过早覆盖了原树，真正更便宜的物理组合就没机会进场了。

现代分析型数据库常用的 Cascades 框架，换了一套思路来解这几个结。它不再问“怎么把眼前这棵树改得更好”，而是把所有语义等价的表达式收进同一个等价类（`Group`），让父算子只引用子 `Group` 的编号，不再抱死某一棵具体子树。这样一来，每个子问题算出的最优物理方案（`Winner`）就能通过动态规划（Dynamic Programming）跨分支共享。搜索途中一旦算出一个可行方案的总价，还能把它当成预算天花板，算到一半就超支的分支直接停手，也就是分支限界（Branch-and-Bound）剪枝。

想真正吃透这套骨架，直接扎进几十万行代码的工业级优化器，很容易淹没在各种历史兼容和防御分支里。我在梳理几套开源实现时，发现 CMU 数据库组开源的 [optd](https://github.com/cmu-db/optd) 是一份难得干净的样本。它的代码体量远小于生产数据库，却把计划表示、Memo 去重合并、逻辑与物理规则、异步递归搜索、代价推导、两阶段预算控制、运行时基数反馈和 DataFusion 桥接整条链路都跑通了。

更有意思的是它在物理属性上留出的未竟之处：单 `Winner` 槽位，以及尚未接通 Cascades 主链的 `Required Properties`。这两处留白，正好标出了从单机原型走向 [StarRocks 分布式生产优化器]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 必须跨过的门槛。下面顺着一条 SQL 进入和离开 `optd` 的真实生命周期，把这套最小内核一层层拆开来看。

---

## 一、接入边界：如何在不重写 SQL 引擎的前提下独占规划权

从零做一个通用优化器，没必要自己去写词法解析、Catalog 元数据管理和向量化算子。更务实的工程切法是借壳一个成熟的查询引擎，只把“从关系代数（Relational Algebra）到物理执行计划”这段核心搜索接管过来。`optd` 选择了 Apache DataFusion 作为宿主，并把代码干净地切成了三层：

```text
DataFusion SQL / LogicalPlan
          │
          ▼
optd-datafusion-bridge
  into_optd.rs         DataFusion LogicalPlan → optd PlanNode（位置列索引归一化）
          │
          ▼
optd-datafusion-repr
  plan_nodes.rs        DataFusion 领域算子（Scan/Join/Agg...）与标量谓词类型
  rules/               逻辑变换（Transformation）与物理实现（Implementation）规则
  properties/          Schema、ColumnRef 等逻辑属性推导
  cost/                基础代价模型与运行时自适应代价模型
          │
          ▼
optd-core
  nodes.rs             与宿主无关的通用 PlanNode / PredNode 表示
  cascades/memo.rs     Group、MemoPlanNode、结构去重与 Group Merge
  cascades/tasks2.rs   任务调度、规则触发、上下界剪枝与 Winner 维护
  cost.rs              CostModel 抽象接口
          │
          ▼
optd-datafusion-bridge
  from_optd.rs         optd Physical Plan → DataFusion ExecutionPlan
  physical_collector   注入 CollectorExec 采集运行时真实行数
```

留意这三层之间的依赖方向：`optd-core` 完全不知道世界上有 `TableScan`、`HashJoin` 或 DataFusion 的任何结构。它只要求外部传入的 `NodeType` 能区分“逻辑算子”和“物理算子”。领域算子语义、规则集和代价公式全部收拢在 `optd-datafusion-repr` 中，而与 DataFusion 内部类型打交道的翻译细节，则被隔在最外层的 `optd-datafusion-bridge` 里。

光把分层画干净还不够，要把规划权真正握在自己手里，接入层还得干脆地关掉宿主自带的优化器。翻开 `optd-datafusion-bridge/src/lib.rs` 里的 `create_df_context` 就能看到这几行开关：

```rust
if !use_df_logical {
    session_config.options_mut().optimizer.max_passes = 0;
    builder = builder.with_optimizer_rules(vec![]);
}

builder = builder.with_physical_optimizer_rules(vec![]);
builder = builder.with_query_planner(optimizer.clone());
```

当 `use_df_logical = false` 时，DataFusion 原生的逻辑改写轮次会被清零，物理优化规则则是无条件清空，最后再把 `OptdQueryPlanner` 注册成唯一的物理规划器。这么做的好处很实在：看 `EXPLAIN` 时，所有连接顺序、物理算子拍板和代价估算都百分之百来自 `optd`，不会出现两套优化器互相打架的局面。遇到 DML、DDL 等 `optd` 暂未覆盖的顶层语句时，`OptdQueryPlanner` 会稳妥地回退给 DataFusion 的 `DefaultPhysicalPlanner`，不会把 `unimplemented!` 直接抛给用户。

接管规划入口后，进入 `OptdQueryPlanner::create_physical_plan_inner`，一条查询的主干流水线只剩四步：

```rust
let mut optd_rel = ctx.conv_into_optd(logical_plan)?;

if optimizer.is_heuristic_enabled() {
    optd_rel = optimizer.heuristic_optimize(optd_rel);
}

let (group_id, optimized_rel, meta) =
    optimizer.cascades_optimize(optd_rel)?;

let physical_plan =
    ctx.conv_from_optd(optimized_rel, meta).await?;
```

看到这里很容易生出一个疑问：既然要做基于代价的 Cascades 搜索，为什么进 Memo 之前还要先跑一轮启发式优化（`heuristic_optimize`）？

查看 `DatafusionOptimizer::default_heuristic_rules` 就能明白其中的分寸感。这一阶段只做**无条件正收益的确定性归约**：消除空的 `Project` / `Filter` / `Join` / `Limit`，合并相邻投影与过滤，去掉重复的排序或聚合表达式。此外，像相关子查询这种“外层每扫一行、里层就得跟着查一次”的结构，也会先转换成 `RawDependentJoin`，在这一步解关联（Decorrelate）下推成常规连接。

把这些语法噪声和相关子查询挡在 Memo 外面，一举两得。既不用在 Cascades 里写复杂脆弱的相关子查询规则，也能防止大量毫无比较价值的变形把等价类空间填满。至于真正会改变中间结果行数、需要结合物理算子算总账的 Filter Pushdown 和 Join Reorder，则原封不动留给后面的 Cascades 搜索。

不过，在 `into_optd.rs` 把 DataFusion `LogicalPlan` 翻成 `optd` 内部节点时，最关键的一步不是枚举映射，而是把列引用方式换掉。SQL 里习惯用表别名和列名找字段，可一旦子树被挪动或重命名，按名字查找很容易撞车。`optd` 干脆把所有列引用都统一改写成了稳定的**位置索引（Positional Index）**，也就是按输出列从左到右数 `0, 1, 2...`：

| DataFusion 节点 | optd 节点 | 边界翻译的关键动作 |
| --- | --- | --- |
| `TableScan` | `LogicalScan` | 保存 `TableSource`，自带投影拆成显式的上层 `LogicalProjection` |
| `Projection` | `LogicalProjection` | 标量表达式转 `PredNode`；若含子查询则先挂接 `RawDependentJoin` |
| `Filter` | `LogicalFilter` | 列名解析为输入 Schema 的位置下标，提取子查询 |
| `Join` | `LogicalJoin` | 左孩子占 `[0, left_width)`，右孩子列下标整体偏移 `+ left_width` |
| `Aggregate` | `LogicalAgg` | 拆分为聚合函数列表与分组键表达式列表 |
| `Sort` / `Limit` | `LogicalSort` / `LogicalLimit` | 排序方向、`skip` / `fetch` 参数统一编码进 `predicates` |
| `SubqueryAlias` | 透明穿过 | 内部已全部改用位置下标，无需保留表别名包装 |
| `EmptyRelation` | `LogicalEmptyRelation` | 记录输出 Schema 及是否产出单行占位数据 |

一旦立下了“左输入占 `[0, left_width)`、右输入从 `left_width` 起算”的位置契约，后面所有连接交换律和结合律规则在挪动子树时，都必须严丝合缝地改写谓词里的列偏移量，并维持输出列顺序。这正是手写优化器规则时最容易埋下静默错数 Bug 的地方，我们到第三节看源码时还会专门拆开它。

---

## 二、Memo 的状态契约：为什么关系子树与标量谓词必须分家

做完位置索引归一化与前置归约，逻辑计划就正式跨进了 `optd-core`。早期 `optd` 的设计文档曾让关系算子和标量表达式共用同一套 `RelNode`，但在如今的 `optd-core/src/nodes.rs` 里，两者被明确拆成了两套结构：

```rust
pub enum PlanNodeOrGroup<T> {
    PlanNode(ArcPlanNode<T>),
    Group(GroupId),
}

pub struct PlanNode<T: NodeType> {
    pub typ: T,
    pub children: Vec<PlanNodeOrGroup<T>>,
    pub predicates: Vec<ArcPredNode<T>>,
}

pub struct PredNode<T: NodeType> {
    pub typ: T::PredType,
    pub children: Vec<ArcPredNode<T>>,
    pub data: Option<Value>,
}
```

为什么要把 `children`（关系输入）和 `predicates`（标量谓词参数）拆开？原因回到 Memo 的本职工作：它要压缩的是**关系子问题**的组合空间。`Scan`、`Join`、`Agg` 这类关系算子改变行集和输出列定义，值得建一个 `Group` 来追踪不同的连接次序和物理实现。而 `a.k = b.k`、`x + 1`、`SortOrder(Asc)` 只是算子附带的参数；如果把每个常量和加减号都塞进关系 `Group`，规则匹配器既容易把标量子树错认成关系输入，Memo 的状态表也会很快被细碎表达式挤满。

分家之后，两条线各司其职。关系边沿着 `PlanNode.children` 传播 Schema 与基数；标量树则通过哈希驻留（Interning）放进共享池，结构相同的表达式只存一份，外面只拿整型 `PredId` 轻量共享。这么做的取舍也很清楚：标量表达式不再参与 Cascades 等价搜索，常量折叠和布尔化简需要交给前置规则或执行器来完成。

有了这层区分，再看一棵完整的 `PlanNode` 送进 `optd-core/src/cascades/memo.rs` 后会发生什么。它会被拆解成经典的 `MExpr`，在源码里叫 `MemoPlanNode`：

```rust
pub struct MemoPlanNode<T: NodeType> {
    pub typ: T,
    pub children: Vec<GroupId>,
    pub predicates: Vec<PredId>,
}
```

注意看 `children` 字段：里面存的不再是具体的子算子，而是 **`GroupId`**。Memo 里的整张共享图，靠的就是这三个身份标识：

- **`GroupId`（语义等价类）**：代表输出关系语义完全一致的一组候选表达式；
- **`ExprId`（具体算子表达式）**：代表某个挂着子 `GroupId` 列表和 `PredId` 列表的具体 `MemoPlanNode`；
- **`PredId`（驻留标量参数）**：代表去重后的过滤条件、投影列或排序键。

拿源码测试里的一个真实快照来说，同一个 `Group !31` 里会同时躺着逻辑变换产物和物理实现产物：

```text
Group !31
  expr 8  : Filter(!6, #0 = #2)                             // 笛卡尔积 + 过滤
  expr 15 : Join(Inner, !2, !2, #0 = #2)                    // 逻辑内连接
  expr 25 : PhysicalNestedLoopJoin(!2, !2, #0 = #2)         // 物理嵌套循环连接
  expr 28 : PhysicalHashJoin(!2, !2, left=[#0], right=[#0]) // 物理哈希连接
```

这四条表达式结构各异，吐出的结果集与列定义却分毫不差，因此归入同一个 `Group !31`。区别在于前两条只是供规则继续变形的逻辑跳板，只有后两条物理表达式才有资格参与最终的 `Winner` 竞选。

要把这张共享图维护得严丝合缝，`NaiveMemo` 必须守住三条铁律：

1. **自底向上插入与结构去重（`add_new_group_expr_inner`）**：插入一棵新树时，先递归把所有子 `PlanNode` 送进 Memo 拿到规范化的 `children_group_ids`，再把标量参数驻留为 `pred_ids`。拼出 `MemoPlanNode` 后，再去查哈希表 `expr_node_to_expr_id`。只要算子类型、子 `GroupId` 序列和 `PredId` 序列完全一致，无论哪条规则绕了多大弯路推导出来，都会命中同一个 `ExprId`，不会重复占据搜索空间。
2. **等价规则产物回填原 Group（`add_expr_to_group`）**：当结合律把 `(A ⋈ B) ⋈ C` 改写成 `A ⋈ (B ⋈ C)` 时，新树底下的 `B ⋈ C` 会新建或命中一个子 Group。但新树的根节点 `A ⋈ (...)` 必须通过 `self.optimizer.add_expr_to_group(expr, group_id)` 插回旧根所在的那个 `Group`。这条调用正是规则系统的契约底线：规则返回的不是替代品，而是同一关系语义的另一种写法。
3. **自底向上的级联合并（`merge_group_inner`）**：假设两个原本独立的 `Group`，在后续规则演化中推导出了一模一样的 `MemoPlanNode`，这就说明它们本来语义等价。此时 `merge_group_inner` 会把源 Group 的全部 `ExprId` 并入目标 Group，保留代价更优的 `Winner` 并记录重定向映射，再遍历父表达式，把引用到的旧子 `GroupId` 换成新 ID。如果替换后又让某两个父 `MemoPlanNode` 撞了衫，合并就会顺着父指针一路向上级联传播。（`optd` 叫它 `NaiveMemo`，是因为它目前还靠全表扫描来改写父引用；工业级系统通常会在这里换上并查集 Union-Find 和反向父索引 `Parent Index`。）

正因为同一个 `Group` 里的所有表达式语义严格等价，**逻辑属性（Logical Property）天然归属于 `Group`，而不是单个 `MExpr`**。在 `Group` 刚建好时，`optd` 只拿第一条种子表达式跑一次推导，就把结果固化在 `Group.properties` 上：

- **`SchemaPropertyBuilder`**：锁定输出列名、数据类型与可空性（Nullability）；
- **`ColumnRefPropertyBuilder`**：追踪每个输出槽位源自哪张基表的哪一列（Column Lineage）。它还用并查集维护等值连接建立的列等价集合，例如由 `a.k = b.k` 和 `b.k = c.k` 打通 `{a.k, b.k, c.k}`，方便高级代价模型挑选连接统计信息。

顺着这条不变式，自研优化器还能白捡一把极好用的排错标尺。在 Debug 模式下，每当一条新表达式并入已有 `Group`，只要重算一遍它的 `Schema` 和列血缘，再和 `Group` 原有属性比对即可。一旦对不上，就说明刚才触发的那条规则写坏了列索引或可空性，当场断言报错，不用等到跑出错误查询结果再去大海捞针。

---

## 三、规则系统：模式匹配只是敲门砖，重写列索引才是脏活

容器（Memo）和不变式立稳了，下一步就要靠规则（`Rule`）往等价类里源源不断地注入新候选。`optd` 用一个极简的 Trait 统一了两类规则：

```rust
pub trait Rule<T, O> {
    fn matcher(&self) -> &RuleMatcher<T>;
    fn apply(&self, optimizer: &O, binding: ArcPlanNode<T>) -> Vec<PlanNodeOrGroup<T>>;
    fn name(&self) -> &'static str;
    fn is_impl_rule(&self) -> bool { false }
}
```

其中 `is_impl_rule()` 把优化器里的规则划成了职责分明的两支部队：

- **逻辑变换规则（Transformation Rule，默认 `false`）**：输入逻辑算子，输出等价的逻辑算子（如连接交换律、结合律、过滤下推），负责横向拓宽等价搜索空间；
- **物理实现规则（Implementation Rule，`true`）**：输入逻辑算子，输出可执行的物理算子（如把逻辑 `Join` 落成 `PhysicalHashJoin` 或 `PhysicalNestedLoopJoin`），负责产出能算代价的物理方案。

把上一节的哈希去重（Hash-Consing）和这里的双轨规则合到同一张图里，就能看清一棵初始 `PlanNode` 树是如何压缩进 `Group` 等价类，又如何在组内分化出逻辑跳板与物理候选的：

![optd Memo 自底向上哈希去重与双轨规则演化](/images/diagrams/opt-optd-memo-dedup.svg)

*图 1：标量谓词驻留为 `PredId`，关系子树自底向上归入子 `GroupId` 并在 `expr_node_to_expr_id` 去重。`Transformation` 规则把等价逻辑写法插回原 `Group`，`Implementation` 规则则产出参与 `Winner` 竞选的物理 `GroupExpr`。*

为什么要特意拆开这两类规则？拿结合律 `JoinAssocRule` 这条两层规则举个例子：

```rust
define_rule!(
    JoinAssocRule,
    apply_join_assoc,
    (Join(JoinType::Inner), (Join(JoinType::Inner), a, b), c)
);
```

它想检查左孩子是不是一个 `Inner Join`。此时父任务只需要让左孩子所在的子 `Group` 把藏着的逻辑 `Inner Join` 形态展开出来，也就是只跑 Transformation Rule。它没必要把左孩子底下的几十种物理 Hash Join 或 Sort 组合提前实例化一遍。

规则准备好之后，`RuleMatcher` 还得负责去 Memo 里抓取匹配子树（`Binding`）。这件事比普通树匹配棘手得多：根 `MemoPlanNode` 的左孩子是个 `GroupId`，而那个子 `Group` 里可能同时躺着 5 个不同的 `Inner Join` 表达式。匹配器必须钻进子 `Group` 逐个比对，遇到 `Any` 通配符就保留 `Group(GroupId)` 占位符，最后把多个孩子的匹配结果做**笛卡尔积**，拼出一批完整的 `ArcPlanNode<T>` 交给 `Rule::apply`。

这里的性能暗礁一眼就能看出来。如果左子 Group 有 15 个匹配、右子 Group 也有 15 个匹配，单次规则触发就会物化出 `15 × 15 = 225` 个 Binding。为此，`optd` 在单次产出满 200 个 Binding 时会专门打一条告警日志；生产级内核则往往会把它改成按需流式迭代器，并配合规则优先级 `Promise` 限流。

不过，真正考验规则作者基本功的还不是匹配器，而是 `apply` 函数里的语义守恒。翻开 `optd-datafusion-repr/src/rules/joins.rs`，看看三条最典型的连接规则是怎么绕开位置索引和算子边界陷阱的：

1. **`JoinCommute`（交换律：换完左右孩子，别忘了补一层投影归位）**
   假设左表 `A` 宽 `a_width` 列，右表 `B` 宽 `b_width` 列。直接把 `Join(A, B)` 翻成 `Join(B, A)`，输出列顺序就会变成 `[B..., A...]`，立刻违背原 `Group` 的 Schema 契约。因此 `JoinCommute` 必须连做三步。它先把连接条件里属于 `A` 的列下标 `i` 改写成 `b_width + i`，再把属于 `B` 的列下标 `j` 改写成 `j - a_width`。生成交换后的 `Join(B, A)` 之后，还要在头顶套一层 `LogicalProjection`，把输出列顺序拨回 `[A..., B...]`。这层过渡投影不用担心拖累执行，后续会被 `ProjectionPullUpJoin` 或 `ProjectMergeRule` 顺手消掉。
2. **`JoinAssoc`（结合律：谓词越界引用的连接绝不能硬拆）**
   想把 `(A ⋈ B on cond1) ⋈ C on cond2` 改写成 `A ⋈ (B ⋈ C on cond2') on cond1`，前提是外层条件 `cond2` 只引用了 `B` 和 `C` 的列。源码用 `rewrite_column_refs` 尝试把 `cond2` 里的列索引全部减去 `A` 的宽度。一旦发现有下标落进 `[0, a_width)`（说明 `cond2` 依赖左表 `A`，比如 `a.x + b.y = c.z`），函数就立刻返回 `None`，放弃结合律。同时该规则严格限定 `JoinType::Inner`。因为换作 `Left Outer Join` 后，右表没匹配时会补 `NULL`，一旦谓词属于拒绝空值（Null-Rejecting，碰见 `NULL` 就会滤掉整行）的条件，调换结合顺序就会改变结果集。
3. **`HashJoinRule`（物理实现：算子能力边界检查与保底回退）**
   不是所有逻辑连接都能落成哈希连接。当前 `HashJoinRule` 会逐项核验：必须是 `Inner Join`，连接条件必须是单个等值或一串 `AND` 相连的等值比较，且等号两侧必须直接是分别来自左右输入的 `ColumnRef`。通过后，它把全局位置下标拆回左右表各自的局部列号，产出 `PhysicalHashJoin(left_group, right_group, left_keys, right_keys)`。要是遇到非等值条件 `a.x < b.y`，`HashJoinRule` 安静返回空集，由保底规则落成 `PhysicalNestedLoopJoin`，避免高阶算子挑食把查询弄挂。

---

## 四、搜索与计价闭环：递归任务流、上下界剪枝与手算 Winner

等价容器（Memo）和候选制造机（Rules）都齐活了，接下来就得有人指挥全局：既不能死循环，也不能漏掉好计划，还得趁早剪掉明显昂贵的分支。

经典 Cascades 论文一般会画一个显式任务栈（Task Stack），把 `OptimizeGroup`、`OptimizeExpr`、`ExploreGroup`、`ApplyRule`、`OptimizeInputs` 五类任务轮流压栈弹出。翻开 `optd-core/src/cascades/tasks2.rs`，你会看到一种颇有意思的 Rust 写法。它保留了完全一致的任务切分语义，但用一组**相互递归的 `async fn`** 替代了手写状态机栈帧。这里的 `async` 不是为了多线程并发搜索，而是为了方便穿插状态控制。入口 `fire_optimize_tasks` 会先调 `stacker::grow` 扩出一块 32 MB 的调用栈防爆栈，再用 `pollster` 单线程同步跑完整个 Future。

把这条递归调用链摊开，一次 `OptimizeGroup` 从防环守卫、存量物理候选优先估价、规则展开到 `Winner` 记忆化与超预算剪枝的协作流如下：

![optd tasks2.rs 任务调度、Winner 记忆化与分支限界剪枝](/images/diagrams/opt-optd-task-stack.svg)

*图 2：`tasks2.rs` 任务流全貌。组内物理候选优先执行 `OptimizeInputsTask` 建立有限 `UpperBound`，`in_progress` 与 `fired_rules` 阻断自引用及 `A⋈B ↔ B⋈A` 环路，超预算分支当场截断（可打开[交互式任务流视图](/diagrams/opt-optd-task-stack.html)分阶段高亮查看）。*

相比“先枚举完所有逻辑写法、再统一翻成物理计划”的朴素做法，这段流程藏着 Cascades 的两大精髓。

第一是**逻辑扩张与物理计价交错进行，且物理候选永远先估价**。只要组里已经有一条保底物理方案，任务就立刻调 `OptimizeInput` 算出总成本，设为当前 `upper_bound`。后续规则每吐出一条新的物理方案，马上跟进估价；一旦更便宜就继续收紧上界，用实打实的成本天花板把后面昂贵的搜索分支挡在门外。

第二是**去重靠 Memo，防重入靠 `fired_rules`**。如果只做 Memo 结构去重而不记 `fired_rules: HashMap<ExprId, HashSet<RuleId>>`，连接交换律就会在 `expr 1: A ⋈ B` 和 `expr 2: B ⋈ A` 之间反复匹配、反复生成已经存在的对方。把每个 `(ExprId, RuleId)` 组合记死只触发一次，搜索图才真正保证有限收敛。

再往里看最核心的计价函数 `OptimizeInput`，它把自顶向下的预算收紧和自底向上的动态规划拧在了同一个循环里。假设某个物理算子有多个子 Group 需要依次求最优解，传给第 `i` 个孩子的预算上界为：

$$\text{UpperBound}_{\text{child}_i} = \text{UpperBound}_{\text{parent}} - \text{Cost}_{\text{so\_far}} + \text{Cost}_{\text{current\_child}_i}$$

只要累加过程中的已知开销超过 `UpperBound_parent`，当前物理算子就会当场放弃。目前 `optd` 还没把“尚未开算的兄弟孩子的成本下界（Lower Bound）”算进 `Cost_so_far`，暂按 `0` 保守处理。这样做可能会少剪掉几个分支，但不会误杀真正的最优解。

等所有子 Group 都拿到各自的 `Winner` 后，父节点会调用 `optd-core/src/cost.rs` 里的两个正交接口收尾：

1. **`derive_statistics`**：根据子节点的统计信息推导当前算子的输出行数等统计量，向上汇报数据规模；
2. **`compute_operation_cost`**：计算当前算子自身的局部资源开销，加上所有子 Winner 的累计代价得到 `total_cost`。若加权标量代价 `weighted_cost` 低于当前 Group 的擂主，就更新 `WinnerInfo`（存下 `expr_id`、局部代价、累计代价和 `Arc<Statistics>`）。

光看接口还是有些干，我挑了仓库自带的一条测试 `optd-sqlplannertest/tests/utils/memo_dump.planner.sql`，把一次真实的 `Winner` 诞生过程用纸笔手算了一遍。查询是一条带排序的自连接：

```sql
SELECT *
FROM t1 AS a, t1 AS b
WHERE a.t1v1 = b.t1v1
ORDER BY a.t1v1;
```

先对照 `optd-datafusion-repr/src/cost/base_cost.rs` 里的二维基础代价模型（`Cost = [compute, io]`，`weighted_cost = compute + io`）：

| 物理算子 | 输出行数估算（`derive_statistics`） | 局部算子代价（`compute_operation_cost`） |
| --- | --- | --- |
| `PhysicalScan` | 表统计行数（缺省 `1000`） | `io = rows` |
| `PhysicalFilter` | `max(1, child × 0.01)` | `compute = child_rows × pred_cost` |
| `PhysicalNestedLoopJoin` | `left × right × 0.01` | `compute = left × right × pred_cost + left` |
| `PhysicalHashJoin` | `min(left, right)` | `compute = 2 × left + right` |
| `PhysicalSort` | 与输入行数相同 | `compute = rows × ln(1 + rows)` |

顺着 Memo Trace 一笔笔核对账单，结果非常清爽：

1. **叶子扫描复用**：两个表别名 `a` 和 `b` 扫的是同一张基表 `t1`，结构去重后共享同一个 `Group !2`。缺省表行数为 `1000`，单次扫描局部代价为 `{compute: 0, io: 1000}`，两侧输入合计贡献 `2000` 点 I/O 代价。
2. **连接等价类打擂（`Group !31`）**：这里汇聚了 `Filter + CrossJoin`、逻辑 `InnerJoin`、`PhysicalNestedLoopJoin` 和 `PhysicalHashJoin`。先算嵌套循环连接：局部计算量在 `1000 × 1000` 量级，加上双侧扫描后总加权代价达到 `1,003,000`。再算哈希连接：局部计算代价为 `2 × 1000 + 1000 = 3000`，叠加上双侧扫描的 `2000` 点 I/O，总加权代价只有 **`5000`**。`Group !31` 的擂主毫无悬念归属 `PhysicalHashJoin`，输出基数按 `min(1000, 1000)` 估为 `1000` 行。
3. **根节点排序封顶**：根 Group 的 `PhysicalSort` 接收连接输出的 `1000` 行，局部代价为 `1000 × ln(1001) ≈ 6908.75`。加上子 Winner 的 `5000`，最终根 Group Winner 的总加权代价定格在 **`11908.75`**，提取出的物理树正是 `PhysicalSort → PhysicalHashJoin → (PhysicalScan, PhysicalScan)`。

这套能用纸笔算清的公式当然还代表不了真实的磁盘和 CPU 耗时，比如固定 1% 的过滤选择率就很粗糙。但在自研优化器起步阶段，能让每一分代价都在纸上对得上账，比一上来堆砌直方图重要得多。先把搜索骨架、去重合并和动态规划账本验稳，后面再替换高精度统计和代价模块，排查问题才不会抓瞎。

---

## 五、搜索预算、物理属性断层与运行时自适应反馈

单条小 SQL 跑通后，真把优化器放进多表复杂查询或真实执行环境，马上会冒出三个更深的问题：搜索超时怎么办？父算子要求输入有序或按哈希分布怎么办？统计信息估错了又该怎么补救？我们顺着源码看看 `optd` 在这三道关卡上分别走到了哪一步。

### 5.1 两阶段优化与降级预算：宁可少搜一半，绝不两手空空

连接交换律和结合律一旦全开，`N` 张表的连接空间就会指数级膨胀。如果在还没摸出一棵完整物理计划之前，就把时间全耗在逻辑变形上，一旦规划超时，优化器连个能跑的保底计划都交不出来。

为此，`DatafusionOptimizer::cascades_optimize` 把每次优化拆成了稳扎稳打的两步：

- **Stage 1（锁定基线）**：临时禁用 `JoinCommute` 和 `JoinAssoc`，按原始连接顺序快速跑完一轮搜索，第一时间拿到一棵合法的物理 Winner 和有限的成本上界；
- **Stage 2（放开重排）**：重新启用连接交换与结合规则，调用 `step_next_stage` 清空 `explored_group` 与 `explored_expr` 标记，同时完整保留 Memo、已有 Winner 和 `fired_rules`。这样连接重排就在 Stage 1 建立的成本上界保护下展开。

除了两阶段切分，源码还设了两道硬预算防线。只要 Memo 表达式总数超过空间预算（默认 `partial_explore_space = 1 << 14`），就会立刻停掉所有扩张空间的 Transformation Rule。后续只放行 Implementation Rule，把已有逻辑节点落成物理算子。当任务步数超过迭代预算（默认 `partial_explore_iter = 1 << 18`）时，停止继续展开规则，只要根 Group 已有 Winner 就尽快收工返回。

读这部分源码时，我注意到两处微妙的状态细节，自研时很值得提防。第一，当前的 `explored_group` 只拿裸 `GroupId` 当键，没带上当时的 `UpperBound`。理论上，如果某个子 Group 第一次在极严苛的上界下因剪枝空手而归，后来另一个父分支带着更宽松的上界再来访问它，就不该直接复用“已探索完毕”的旧标记。第二，`step_clear` 在重置查询时重建了 Memo，却没把 `OptimizerContext` 里的预算耗尽标志位一并清零；如果是长生命周期实例连续跑多条查询，单次搜索状态和跨查询状态必须拆干净。

### 5.2 核心断层：已有接口却尚未入场的 `Required Properties`

解决完预算控制，再往物理属性看，就会发现 `optd` 里有一处很清晰的断层。翻开 `optd-core/src/physical_property.rs`，里面其实已经备好了一套工整的接口：`derive` 自底向上推导输出属性，`passthrough` 自顶向下把父要求传给孩子。至于校验与兜底，则由 `satisfies` 检查现有属性能否达标，不满足时交由 `enforce` 补插 Sort 或 Exchange 补偿算子。

可一旦追进 Cascades 搜索主链，就会撞见这么一行：

```rust
fn optimize_with_required_props(...) {
    unimplemented!()
}
```

当前的 DataFusion Cascades 构造器还没有注册物理属性构建器，`GroupInfo` 里也只留了一个孤零零的 `winner: Winner`。这意味着 `optd` 实际求解的子目标退化成了 `Optimize(GroupId, UpperBound)`，缺了关键的第二维 `RequiredProperties`。

少掉这一维会卡住什么？先看单机场景：如果父算子是 `MergeJoin` 或 `ORDER BY`，它没办法向子 Group 发出“请给我按 `a` 列升序的最优计划”的请求。这样一来，“自带索引有序但略慢的扫描”和“无序快扫 + 显式 Sort”就进不了同一个擂台比价。

放到分布式 MPP 引擎里，这个缺口更致命。翻看 `optd-datafusion-bridge/src/from_optd.rs` 把物理节点翻成 DataFusion `ExecutionPlan` 的代码，会看到 `PhysicalHashJoin` 直接硬编码了单一分区模式：

```rust
PartitionMode::CollectLeft
```

也就是说，无论右表多小、左表多大，或者底层数据是不是已经按连接键哈希分桶，搜索内核都看不见 Broadcast 与 Shuffle Exchange 的网络账单。要把 `optd` 推向分布式生产环境，头号手术不是再添二十条改写规则，而是把物理属性集塞进状态表的每一个角落：

```rust
#[derive(Hash, Eq, PartialEq)]
struct WinnerKey {
    group_id: GroupId,
    required: PhysicalPropertySet, // 例如 Ordering + Distribution
}

struct GroupInfo {
    winners: HashMap<PhysicalPropertySet, Winner>, // 每个物理要求各自维护最优擂主
}
```

一旦 `GroupInfo` 升级成按 `PhysicalPropertySet` 索引的多维账本，任务去重键、`OptimizeInput` 的属性下推与 `Enforcer` 补偿计价就能闭环。这部分正是我在[下一篇 StarRocks 优化器剖析]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}})里重点拆解的生产级主战场。

### 5.3 自适应反馈：留住千辛万苦搜出的 Memo，只推翻旧 Winner

物理属性虽然还没接通，但 `optd` 在另一个方向上演示了一条很巧的回路：运行时自适应反馈（Adaptive Feedback）。它的出发点很直接——静态优化时，每个算子输出多少行都是靠统计公式猜出来的；等查询真跑完一遍，流过每个节点的真实行数就不再是谜了。

开启自适应模式后，桥接层 `from_optd.rs` 在构造 DataFusion 物理执行树时，会通过 `PlanNodeMetaMap` 把每个物理节点关联回它所属的 Memo `GroupId`，并在外层套上一个轻量探针算子 `CollectorExec`。查询跑起来后，`CollectorReader` 一边流式转发 `RecordBatch`，一边数出真实流过的行数，流结束时写回共享存储 `RuntimeAdaptionStorage[group_id] = (actual_row_count, iteration)`。

巧思发生在下一轮规划时。普通模式下，每次新查询都会调用 `step_clear` 把 Memo 连根清空；自适应模式调用的则是 **`step_clear_winner`**，与执行期的 `CollectorExec` 探针串成一条“保图重算”的反馈回路：

![optd + DataFusion 运行时基数采集与保留 Memo 重寻优闭环](/images/diagrams/opt-optd-adaptive-feedback.svg)

*图 3：`from_optd.rs` 把物理节点包进 `CollectorExec`，流式转发数据的同时按 `GroupId` 把实测行数写回 `AdaptionStorage`。下一轮经 `step_clear_winner()` 保留已展开的 `MExpr` 与 `fired_rules`，由 `AdaptiveCostModel` 在原图上重算新 `Winner`。*

这个设计把“等价空间结构”和“统计代价评判”切得很干脆。既然 SQL 没变、代数等价定律也没变，上一轮花大力气枚举出来的连接顺序和物理候选本来就合法，出错的只是基数估计。那就把旧擂主撤掉，带着真实基数在原 Memo 上重算一遍账即可。

当然，眼下它还只是单机教学级的闭环。`AdaptiveCostModel` 只在 `PhysicalScan` 节点消费反馈行数，`CollectorExec` 也只统计 `partition == 0` 的单分区计数，而且 `GroupId` 只在单实例内存里有效。要想做成跨会话、跨集群的历史反馈优化（History-Based Optimization，HBO），还得把主键升级成包含表结构与统计版本号的规范化子计划指纹。

---

## 六、从零自研与源码走读路线图

把 `optd` 从头到尾拆完，如果你也打算亲手写一个玩具乃至生产级 Cascades 优化器，切忌一上来就拉几十个算子和直方图统计。真那样做，一旦选错计划，你根本分不清是规则写坏了语义、Memo 漏合了等价类，还是剪枝误杀了候选。更稳妥的推进方式，是分成八小步逐层验明正身：

1. **最小代数骨架**：先只定义 `Scan`、`Filter`、`Join` 三个算子和等值合取谓词，接在 DataFusion 或内存表前端后面，把位置列索引和哈希判等写稳；
2. **Memo 驻留与合并**：实现 `MemoPlanNode` 去重与 `Group Merge`，写死三条单测不变量——同名表扫描唯一、重复插入返回同 `ExprId`、子 Group 合并自动触发重复父节点级联合并；
3. **单条变换规则 + 逻辑属性断言**：先只写一条 `Inner Join Commute`，配齐列下标偏移与顶层归位 `Projection`，在 Debug 模式下强制校验新表达式的 `Schema` 与列血缘等于原 `Group`；
4. **最小物理实现与纸笔代价**：加入 `PhysicalScan`、`NLJ`、`HashJoin`，用简单的线性与乘积公式计价，确保每条双表、三表连接都能手算出与程序一致的 Winner；
5. **递归搜索与无损剪枝对拍**：跑通 `OptimizeGroup / Expr / Inputs` 与 `fired_rules` 后，再打开 `UpperBound` 分支限界，拿随机查询对拍“开剪枝 vs 关剪枝”的最终代价，必须一分不差；
6. **两阶段预算降级**：引入 Stage 1 基线保底与空间/步数双预算，并在 `EXPLAIN` 里显式打印是否触发了截断，避免把“预算耗尽提前收工”错当成代价模型失灵；
7. **接入单机排序属性（`RequiredOrdering`）**：把 `GroupInfo` 升级为 `HashMap<RequiredOrdering, Winner>`，让 `Sort` 作为 `Enforcer` 计入总账。验证同一 Group 在“无序”与“按 `k` 有序”下能选出不同 Winner；
8. **扩展分布式属性与高阶统计**：最后再引入 `Hash / Broadcast / Single` 分布契约、网络交换代价、NDV/直方图估算，以及带稳定签名的运行时基数反馈。

如果想直接拉下 `optd` 源码动手调试，按状态依赖顺藤摸瓜，读通这八个核心文件就够了：

1. [`optd-core/src/nodes.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-core/src/nodes.rs)：看清 `PlanNode`、`PredNode` 与 `PlanNodeOrGroup` 的分界；
2. [`optd-core/src/cascades/memo.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-core/src/cascades/memo.rs)：跟进 `add_new_group_expr_inner` 与 `merge_group_inner` 的去重和级联合并；
3. [`optd-core/src/cascades/rule_match.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-core/src/cascades/rule_match.rs)：看模式匹配器如何穿过子 `Group` 枚举笛卡尔积 `Binding`；
4. [`optd-datafusion-repr/src/rules/joins.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-datafusion-repr/src/rules/joins.rs)：对照 `JoinCommute`、`JoinAssoc` 与 `HashJoinRule` 体会列偏移与模式守恒；
5. [`optd-core/src/cascades/tasks2.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-core/src/cascades/tasks2.rs)：顺着 `optimize_group_inner` 追完交错计价与上下界传递；
6. [`optd-datafusion-repr/src/cost/base_cost.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-datafusion-repr/src/cost/base_cost.rs)：对照公式手算测试集里的 Winner；
7. [`optd-datafusion-repr/src/lib.rs`](https://github.com/cmu-db/optd/blob/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-datafusion-repr/src/lib.rs)：查看默认规则集、两阶段切换与 `step_clear_winner`；
8. [`optd-datafusion-bridge/src/`](https://github.com/cmu-db/optd/tree/e31c8e5779538916dca04fad253fdb4d2bdf5ea7/optd-datafusion-bridge/src)：串联 `into_optd.rs`、`from_optd.rs` 与 `physical_collector.rs`。

跑单测时记得打开 `dump_memo_table` 和 `enable_tracing`。最终打印出来的那棵 `EXPLAIN` 物理树，已经抹掉了搜索途中成百上千次交锋的痕迹；优化器真正的取舍与暗病，全写在那些“为什么没能当上 Winner”的被拒候选里。下一篇我们走进生产级的 [StarRocks Optimizer]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}})，看看当 `PhysicalPropertySet`、网络 `Exchange` 和多阶段聚合全部入场后，这张 Cascades 账本会变成什么模样。

## 参考资料

- [cmu-db/optd 仓库源码](https://github.com/cmu-db/optd/tree/e31c8e5779538916dca04fad253fdb4d2bdf5ea7)
- Yongwen Xu, [*Efficiency in the Columbia Database Query Optimizer*](https://15721.courses.cs.cmu.edu/spring2019/papers/22-optimizer1/xu-columbia-thesis1998.pdf) (1998)
- Viktor Leis et al., [*How Good Are Query Optimizers, Really?*](https://15721.courses.cs.cmu.edu/spring2024/papers/16-costmodels/p204-leis.pdf), PVLDB 2015
- Timo Kersten et al., [*Adaptive Optimization of Very Large Join Queries*](https://arxiv.org/abs/1902.08291), SIGMOD 2018

---

> **源码基线说明**：文中的源码路径、类型定义与测试 Trace 均基于 `cmu-db/optd` 提交 `e31c8e5`（2026-09-01，Workspace 锁定 DataFusion `55.0.0`）。仓库内部分早期设计文档仍描述统一的 `RelNode` 与显式任务栈，实际代码已演进为 `PlanNode` / `PredNode` 分离结构与 `tasks2.rs` 扩栈异步递归调用，阅读时以源码实现为准。
