---
title: "把 Volcano 改造成真 Cascades：结构化 Memo 去重、可采纳下界剪枝与一次隐藏的 FilterPushDown 失效复盘"
slug: "volcano-to-cascades-memo-and-pruning-lab"
date: 2026-12-20T12:00:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
categories:
  - 数据库
tags:
  - 查询优化器
  - Cascades
  - Volcano
  - Memo
  - 分支定界
  - Join Reorder
description: "基于 xlab/labs/query-optimizer 的控制变量演进实测，在完全相同的代价模型、规则集与 13 组查询套件（含 6 组精确 DP 对拍）下，拆解从 Volcano 到真 Cascades 必须闯过的四道关：Group-ID 结构化去重、修复破坏性物理绑定挽回 star-schema 40.9% 代价、字典序代价下的可采纳下界分支定界剪枝，以及带谓词作用域守卫的 JoinAssociateRule。"
draft: false
toc: true
math: true
---

写完 [optd Cascades]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}})、[Apache Calcite]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}}) 和 [StarRocks 优化器]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 三篇源码笔记后，我心里一直留着一个没亲手验证过的问题。纸面上大家都说，Cascades 靠“Memo 等效类共享 + 自顶向下任务栈 + 分支定界剪枝”赢过 Volcano。但如果把规则集和代价模型锁死成完全一样，亲手把一个雏形优化器从“形似 Cascades”改成“真 Cascades”，到底哪一步贡献了真正的提速，哪一步稍不留神就会悄悄剪掉最优解？

带着这个问题，我在 [`xlab/labs/query-optimizer`](https://github.com/LiShuMing/xlab/tree/main/labs/query-optimizer) 里做了一轮控制变量改造。结果第一颗迎面撞上的雷，压根不是编译耗时，而是一次悄无声息的计划退化。在星型多表查询 `star-schema` 上，旧版 Cascades 算出来的“最优计划”代价高达 `180,805` 行，比用同一套规则集的 Volcano（`109,666.5`）足足贵了 64.9%。

我把规则表从头查到尾，一条规则都没少。最后翻开 Memo 里的节点指针才看出端倪：物理实现阶段一次顺手的“原地替换子节点”，把 Memo 里共享的逻辑子树改成了物理算子，结果后面的多级 `FilterPushDown` 再也匹配不上了。

修掉这个隐蔽缺陷，再把 Group-ID 结构化去重、可采纳下界剪枝和带作用域守卫的 `JoinAssociateRule` 补齐后，13 组基准查询的总编译耗时从 Volcano 的 `310.15 ms` 压到了 **`124.43 ms`（`2.49×`）**。`star-schema` 的最优代价同步降了 **-40.9%**，落在 **`106,946.5`**（反而比 Volcano 更好）。整个套件累计触发 167 次 Memo 去重命中和 222 次下界预剪枝，并在 13/13 个用例上保持剪枝前后最优解完全一致，6/6 组多表连接也与精确动态规划（DP）`JoinReorderer` 100% 吻合。

![Cascades 自顶向下任务栈、Group-ID 结构化 Memo 与双阶段非破坏性规则展开](/images/diagrams/db-cascades-memo-and-bnb-pruning.svg)

---

## 一、从对象引用到 Group-ID 签名：为什么假 Memo 会发生指数爆炸

如果只扫过教科书里的示意图，写 Memo 时很容易图省事：拿计划树拼出来的字符串或对象 `id()` 当键，建个字典把等价计划归成一组。小查询看着挺正常，可只要打开四表连接重排（`JoinCommute` 加 `JoinAssociate`），这套朴素实现马上就会撑爆搜索空间。

麻烦出在等价类的递归共享上。想象一个三表查询：底下的 \(A \bowtie B\) 已经放进了 `Group#3`，组里既有 \(A \bowtie B\) 也有交换后的 \(B \bowtie A\)，再加上各自对应的 `HashJoin`、`NestedLoopJoin`、`MergeJoin` 实现。上层规则把 \((A \bowtie B) \bowtie C\) 和 \((B \bowtie A) \bowtie C\) 变出来时，如果去重键按具体的子节点对象来拼，它们就会被当成两条互不相干的表达式。表数从 3 张涨到 4 张、5 张，每层子树的变体互相一乘，等价类就膨胀成一片森林。

真正的 Graefe 1995 Cascades Memo 靠一条简单但很硬的规则截断组合爆炸：每条 `GroupExpression` 的子节点不再指向具体的 `RelNode`，只指向子 `Group` 的整数编号。无论 `Group#3` 里面长出多少种交换次序或物理算子，上层节点眼里看到的都只是同一个编号 `3`。

顺着这条规则，我在 `cascades/planner.py` 里把去重签名明确拆成两层：

- **逻辑归组键 `logical_expr_key`**：`(logical_op_name, canonical_attrs, tuple(cg.id for cg in child_groups))`。只要逻辑算子名、规范化属性和子组 ID 元组一致，`_find_or_build_group_for_rel` 就能在 \(O(1)\) 里直接复用已有 `Group`。
- **组内表达式键 `expr_key`**：`(type(rel).__name__, canonical_attrs, trait_set, impl, tuple(cg.id for cg in child_groups))`。同一个 `Group` 里允许逻辑表达式和多种物理实现（如 `HashJoin`、`SortMergeJoin`）共存，但同一物理签名不会重复入组。

接上 Group-ID 去重后，仅在 13 组 `quick` 套件上就拦下了 **167 次重复子计划展开**。其中 `star-schema` 单条查询命中 86 次，`four-table-chain`、`chain_n4` 和 `star_n4` 各命中 21 次，`four-table-chain` 的整张 Memo 被压在区区 10 个 Group、36 条表达式以内。

---

## 二、一次隐藏的 `FilterPushDown` 失效复盘：绝不在原地改写 Memo 逻辑节点

Memo 结构理顺之后，开头那桩 `star-schema` 代价高出 64.9% 的怪事立刻浮了出来。我顺着任务栈单步打日志，复现路径其实非常直白。

根组里原本是一个 `LogicalFilter`，盖在一棵三层 `LogicalJoin` 上面。自顶向下展开时，系统先去优化子组，把子组的最优物理计划（`PhysicalJoin`）选了出来。

问题就出在接下来的“逻辑转物理”步骤。旧版实现为了满足 `_has_physical_children(rel)`，在触发 `LogicalJoin → PhysicalJoin` 这类实现规则之前，直接原地改写了当前逻辑节点的 `rel.inputs[i] = best_physical`。

这一下顺手改写，把后面的逻辑重写规则全坑了。紧接着，同组里的 `FilterPushDown`（匹配模式是 `LogicalFilter(LogicalJoin(L, R))`）过来扫描同一个 `Group`，结果发现子节点已经变成了 `PhysicalJoin`。规则条件 `isinstance(child, LogicalJoin)` 静默返回 `False`，不报错也不告警，只是多级过滤下推链路被拦腰截断。高选择率的过滤谓词被迫滞留在 Join 顶部，中间连接基数平白放大，把 `star-schema` 的计划代价从 `106,946.5` 推高到了 `180,805`。

看清根因之后，修法很干脆。我把 `cascades/planner.py` 里的规则展开循环拆成了互不干扰的两阶段（`for implementation_pass in (False, True):`）：

- **Pass 1（逻辑探索 `_logical_bindings`）**：只基于子组里的纯逻辑表达式做浅拷贝绑定（`copy.copy(expr.rel)` 替换 `inputs`），保证 `FilterPushDown`、`JoinCommute` 和 `JoinAssociate` 永远看到完整的逻辑算子组合，把多级下推跑透；
- **Pass 2（物理实现 `_with_physical_children`）**：永远先对逻辑节点做浅拷贝，再在副本上把子节点换成各子组的最优物理算子去匹配实现规则，绝不原地改动 Memo 里已经登记的逻辑表达式。

只改了这一处，没动任何一条代价公式，`star-schema` 的最优计划代价就从 `180,805` 降到了 **`106,946.5`（-40.9%）**，反而比 Volcano 的 `109,666.5` 更低。原因也很自然：Cascades 的子组逻辑绑定让深层过滤下推和多表结合律联动得更充分。

---

## 三、字典序代价模型下的可采纳下界：为什么减错一个维度就会剪丢最优解

Memo 去重和规则隔离都稳了，接下来才轮到分支定界（Branch-and-Bound）剪枝。它是 Cascades 在编译耗时上拉开 Volcano 的关键，也是最容易写错的地方。

分支定界的直觉其实像预算审批：如果我们手头已经有一个花费 100 块的方案，现在看一个新方案，哪怕只算完它绕不开的硬成本都已经超过 100 块，那后面的细账就不用算了，直接剪掉。但这条逻辑有一条数学底线：**下界估计函数 \(\text{LB}(G)\) 必须严格可采纳（Admissible）**，也就是对等价类 \(G\) 内任意合法物理计划 \(P\)，都必须恒成立 \(\text{LB}(G) \le \text{Cost}(P)\)。只要你把最低花费估高了一点点，剪枝就会把真正更便宜的全局最优解提前枪毙。

在 `optimizer/cost.py` 里，我用的代价模型是一个按 `(rows, cpu, io)` 字典序比较的三元组：先比总处理行数 `rows`，行数一样再比 `cpu`，最后比 `io`。顺着最基本的物理守恒，可以写出一条严格可证明的下界：

$$
\text{LB}(R) = \sum_{T \in \text{Leaves}(R)} \text{Cost}_{\text{scan}}(T) + \text{Cost}\big(\text{rows} = \text{RowCount}(R),\ \text{cpu} = 0,\ \text{io} = 0\big)
$$

它为什么一定可采纳？不管 `JoinCommute`、`JoinAssociate` 还是 `FilterPushDown` 怎么腾挪算子树，任何等价物理计划都至少要把涉及的每张基表各扫一遍，这是叶扫描代价守恒；同时，根算子自身也至少会产出 \(\text{RowCount}(R)\) 行。所有中间算子代价又都是非负的，所以这个下界永远不会高估真实最优计划。

真正藏着暗坑的地方，反而是自顶向下传递剩余预算的减法函数 `_subtract_budget(budget, spent)`（`cascades/planner.py:56-78`）。拿一组具体数字试一下就明白了：假设父组当前已知最优上界是 `budget = (rows=1000, cpu=500, io=100)`，当前候选算子本地已经花掉 `spent = (rows=400, cpu=600, io=20)`。

如果按直觉三个维度各自相减，算出子组剩余预算 `(rows=600, cpu=-100, io=80)`，看到 `cpu` 变负了就判定超支并剪枝，那就错了。因为代价是按字典序比的：只要子组能找出一份 `rows=500, cpu=9999` 的计划，整棵树总代价就是 `(900, 10599, ...)`。它的 `rows = 900 < 1000`，按字典序仍然严格优于当前上界 `(1000, 500, 100)`！

因此 `_subtract_budget` 必须老老实实服从字典序松弛规则：

- 只要 \(\text{budget.rows} - \text{spent.rows} > 0\)，子组允许的剩余行数是这个差值，但 `cpu` 和 `io` 的预算必须放宽到 \(+\infty\)；
- 只有当 \(\text{budget.rows} == \text{spent.rows}\) 时，才收紧去比 `cpu` 差值（同样，只要 `rem_cpu > 0`，`io` 预算就得放宽到 \(+\infty\)）。

这套两级剪枝——进子组前的 `local_est + children_lb >= running_best` 预剪枝，加上预算下推递归剪枝——在 13 组测试上共触发了 **222 次预评估剪枝**。为了确认没有误剪，我专门跑了一组“开启剪枝 vs 关闭剪枝（`enable_pruning=False`）”的同题对拍：**13/13 个查询的最优计划代价与计划哈希完全一致**，零误差。

---

## 四、控制变量实测：Volcano vs 无剪枝 Cascades vs 完整 Cascades vs 精确 DP

在跑全套对比之前，我还给 `JoinAssociateRule` 补了一道谓词与表集合作用域守卫。原因很实在：结合律 \((A \bowtie_{c_1} B) \bowtie_{c_2} C \to A \bowtie_{c_1} (B \bowtie_{c_2} C)\) 不能脱离连接条件瞎转，否则轻则拼出笛卡尔积，重则出现悬挂列引用。守卫要求很明确：只有外层条件 \(c_2\) 只引用 \(B \cup C\) 且同时桥接 \(B\) 与 \(C\)、内层条件 \(c_1\) 只引用 \(A \cup B\) 时，才允许右旋。

把全部机制装齐后，我在同一台机器上跑通了 13 组查询套件（7 个命名查询、3 档 Chain 连接和 3 档 Star 连接）：

![Volcano 与 Cascades 编译耗时、Memo 去重/剪枝计数及 star-schema 代价修复实测对照](/images/diagrams/db-volcano-vs-cascades-scaling-bench.svg)

| 查询用例 | Volcano (ms) | Cascades 无剪枝 (ms) | **Cascades 完整剪枝 (ms)** | 相对 Volcano 提速 | Memo 去重 / 下界剪枝 | 最优代价 (rows) | 精确 DP 校验 |
| :--- | ---: | ---: | ---: | ---: | :---: | ---: | :---: |
| `two-table-join` | `2.11` | `1.31` | `2.40` | `0.88×` | `0 / 2` | `111,000` | — |
| `three-table-join` | `21.14` | `11.31` | **`9.20`** | **`2.30×`** | `11 / 17` | `81,700` | — |
| `star-schema` | `137.45` | `61.42` | **`47.06`** | **`2.92×`** | **`86 / 78`** | **`106,946.5`**（Volcano `109,666.5`） | — |
| `four-table-chain` | `37.66` | `16.43` | **`11.48`** | **`3.28×`** | `21 / 32` | `101,121,100` | — |
| `five-table-star` | `12.39` | `5.41` | **`4.54`** | **`2.73×`** | `0 / 4` | `1,014,160` | — |
| `chain_n3` | `12.48` | `5.27` | **`4.40`** | **`2.84×`** | `3 / 9` | `500,211,000` | Exact (`0.74 ms`) |
| `chain_n4` | `37.59` | `16.52` | **`12.64`** | **`2.97×`** | `21 / 26` | `25,005,612,000` | Exact (`3.27 ms`) |
| `star_n3` | `4.62` | `5.17` | `5.64` | `0.82×` | `3 / 10` | `873,200` | Exact (`0.70 ms`) |
| `star_n4` | `23.96` | `19.39` | **`14.03`** | **`1.71×`** | `21 / 34` | `5,790,000` | Exact (`3.20 ms`) |
| **13 用例汇总** | **`301.20`–`310.15`** | — | **`123.38`–`124.43`** | **`2.44×`–`2.49×`** | **`167 / 222`** | **13/13 剪枝零误差** | **6/6 精确一致** |

把“Volcano → Cascades 无剪枝 → Cascades 完整剪枝 → 专用 DP”四列摆在一起，贡献切分得一目了然。

首先，结构去重吃下了第一大块提速，下界剪枝则随着表数增加吃下第二块。以 `four-table-chain` 为例，只靠 Group-ID Memo 去重（关掉剪枝），耗时就从 Volcano 的 `37.66 ms` 降到了 `16.43 ms`（`2.29×`）。打开可采纳下界剪枝后，又进一步压到 **`11.48 ms`**，相对无剪枝再省 30.1%，总提速 **`3.28×`**。`star_n4` 也是一样，开剪枝后从 `19.39 ms` 降到 `14.03 ms`，再省 27.6%。

其次，小查询上的“启动税”同样清清楚楚。在很简单的 `two-table-join`（`2.11 vs 2.40 ms`）和 `star_n3`（`4.62 vs 5.64 ms`）上，Cascades 维护任务栈、算下界和浅拷贝绑定的固定开销，甚至比 Volcano 略高。而在纯 Inner Join 重排子问题上，专用的自底向上位掩码动态规划 `JoinReorderer` 跑 `chain_n4` 只花了 `3.27 ms`，比通用规则引擎 Cascades 还要快 **3.86×**。

---

## 五、回到工业界优化器的真实坐标

把这组小实验的数字放回工业界，正好能看懂为什么 StarRocks、Apache Calcite、CockroachDB、PostgreSQL 和 DuckDB 这些现代数据库都不再指望单一搜索范式通吃所有阶段。

面对 2–3 表的简单查询，或者常量折叠、列裁剪、子查询去关联这类固定模式改写，直接走轻量的启发式规则管道最划算。像 Calcite 的 `HepPlanner` 和 StarRocks 的 Task Rewrite Phase 都是这套思路，正好避开 Cascades 任务栈和 Memo 维护的固定启动税。

到了 6–12 张表以上的多表 Join 重排，通用 Cascades 规则（交换律加结合律）带着规则匹配和拷贝开销，还是偏重。所以 DuckDB、StarRocks 和 Orca 普遍会在 Memo 之上嵌一个专用的 DPccp、DPhyp 或贪心重排器，正好补上上面实测里 DP 比通用 Cascades 快 `3.86×` 的那截差距。重排完的逻辑候选再交回 Cascades，统一做排序、分布等物理属性（Trait Enforcer）和物化视图透明改写的联合寻优。

当然，这台本机实验里的 `EnforceProperties` 目前只留了简化骨架，代价模型也以行数为第一关键字。如果要接入分布式 Shuffle / Sort Enforcer 和多维加权线性代价公式，下界估计和缓存键还得按 `(group_id, required_traits)` 拆分。这正是我在 [StarRocks]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 和 [optd]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) 源码篇里拆过的下一层复杂度。

---

## 六、四条写优化器时绕不开的铁律

跑完这轮实验，有四条踩出来的教训最值得留在手边：

1. **Memo 里的逻辑节点必须不可变。** 任何物理绑定或临时试探都只能在浅拷贝副本上进行。原地改写共享子树不会报错，却会悄悄让上游的逻辑规则失明。
2. **先写“慢但绝对正确”的参考预言机（Oracle），再开剪枝。** 把无剪枝全展开和独立 DP 算法当回归对照（我这里强制校验 `13/13` 剪枝一致加 `6/6` DP 精确一致），是确认下界函数和预算减法没剪丢最优解最稳妥的办法。
3. **多维字典序代价不能做逐分量预算扣减。** 只要高优先级维度还有余量，低优先级维度的剩余预算就必须放宽为 \(+\infty\)。如果想同时对 CPU 和 IO 紧剪枝，就得把代价收束成单调可加的标量目标函数。
4. **Join 结合律必须带谓词作用域守卫。** 脱离连接条件和关系集合的盲目树旋转，轻则拼出无意义的笛卡尔积撑爆搜索空间，重则产出引用未绑定列的非法执行计划。

---

## 附录：实验环境、源码基线与一键复现

- **硬件与工具链**：Intel Xeon Platinum 8163（48C/96T），Linux 4.19 x86\_64，Python 3.11.7（零第三方必需依赖，可选 `sqlglot`）。
- **源码基线**（[`LiShuMing/xlab`](https://github.com/LiShuMing/xlab)，commit `14f88a5`）：
  - Cascades 任务栈、Group-ID Memo 与非破坏性绑定：`labs/query-optimizer/cascades/planner.py`
  - 字典序代价与可采纳下界：`labs/query-optimizer/optimizer/cost.py`
  - `JoinAssociateRule` 作用域守卫：`labs/query-optimizer/optimizer/rules.py`
  - 13 组 scaling 套件与 DP 对拍：`labs/query-optimizer/compare/bench.py`、`labs/query-optimizer/RESULTS.md`
- **复现命令**：

```bash
# 1. 运行单测与代码规范检查（含剪枝一致性与 DP 对拍断言）
python3 tools/lab.py lint query-optimizer
python3 tools/lab.py test query-optimizer

# 2. 运行 13 组 Volcano vs Cascades vs DP 基准并导出 bench-report-v1.1 JSON
python3 tools/lab.py bench query-optimizer

# 3. 对比两次迭代优化的编译耗时与计划代价差异
python3 tools/lab.py diff query-optimizer --baseline <base.json> --candidate <cand.json>
```
