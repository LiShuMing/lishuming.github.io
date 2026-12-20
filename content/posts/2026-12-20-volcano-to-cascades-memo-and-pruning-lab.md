---
title: "把 Volcano 改造成真 Cascades：结构化 Memo 去重、可采纳下界剪枝与一次隐藏的 FilterPushDown 失效复盘"
slug: "volcano-to-cascades-memo-and-pruning-lab"
date: 2026-12-20T12:00:00+08:00
lastmod: 2026-12-20T14:15:00+08:00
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

先前写完 [optd Cascades]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}})、[Apache Calcite]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}}) 和 [StarRocks 优化器]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}})三篇源码剖析后，我心里一直留着一个没完全落地的疑问：纸面上大家都知道 Cascades 靠“Memo 等效类共享 + 自顶向下任务栈 + 分支定界剪枝”赢过 Volcano，但在完全相同的规则集和代价模型下，**亲手把一个雏形优化器从“形似 Cascades”改成“真 Cascades”，到底哪一步真正贡献了加速，哪一步稍不注意就会悄悄剪掉最优解？**

在 [`xlab/labs/query-optimizer`](https://github.com/LiShuMing/xlab/tree/main/labs/query-optimizer) 里做控制变量改造时，第一颗迎面撞上的雷甚至不是编译速度，而是一次悄无声息的**正确性回归**：在一张星型多表查询 `star-schema` 上，旧版 Cascades 跑出来的“最优计划”代价高达 **`180,805`** 行，比同规则集的 Volcano（`109,666.5`）足足贵了 **64.9%**！检查规则表，一条规则都没少；直到翻开 Memo 里的节点指针才发现，物理实现阶段一次顺手的“原地替换子节点”，把 Memo 里共享的逻辑子树悄悄改成了物理算子，导致多级 `FilterPushDown` 再也匹配不上。

修掉这个隐蔽缺陷并补齐 Group-ID 结构化去重、可采纳下界剪枝和语义守卫 `JoinAssociateRule` 之后，13 组基准查询的总编译耗时从 Volcano 的 `310.15 ms` 压到 **`124.43 ms`（`2.49×`）**，`star-schema` 代价直降 **`-40.9%`** 至 **`106,946.5`**（反而优于 Volcano），累计触发 **167 次 Memo 去重命中**与 **222 次下界预剪枝**，并在 `13/13` 用例保持剪枝最优性一致、`6/6` 多表连接与精确动态规划（DP）`JoinReorderer` 100% 吻合。

![Cascades 自顶向下任务栈、Group-ID 结构化 Memo 与双阶段非破坏性规则展开](/images/diagrams/db-cascades-memo-and-bnb-pruning.svg)

---

## 一、从对象引用到 Group-ID 签名：为什么假 Memo 会发生指数爆炸

如果只看教科书里的示意图，很容易把 Memo 写成一个“按计划树字符串或对象 `id()` 归组的字典”。可只要打开四表连接重排（`JoinCommute` + `JoinAssociate`），这套朴素实现就会立刻失控。

原因在于关系代数的等价类是**递归共享**的：假设子查询 \(A \bowtie B\) 已经放进了 `Group#3`，里面既有 \(A \bowtie B\) 也有交换后的 \(B \bowtie A\)，外加各自的 `HashJoin`、`NestedLoopJoin`、`MergeJoin` 实现。上层规则把 \((A \bowtie B) \bowtie C\) 和 \((B \bowtie A) \bowtie C\) 变形出来时，如果去重键按**具体子节点对象**拼串，它们就是两条完全不同的表达式；一旦表数从 3 张涨到 4 张、5 张，每层子树的变体会相乘放大，等效类膨胀成一片森林。

真正的 Graefe 1995 Cascades Memo 靠一条简单却铁打的构造原则打破组合爆炸：**每条 `GroupExpression` 的子节点不再指向具体的 `RelNode`，而只指向子 `Group` 的整数编号**。在 `cascades/planner.py` 中，我们把去重签名明确拆成两层：

- **逻辑归组键 `logical_expr_key`**：`(logical_op_name, canonical_attrs, tuple(cg.id for cg in child_groups))`。无论子组里衍生出多少种交换次序或物理算子，只要逻辑算子名、规范化属性和子组 ID 元组一致，`_find_or_build_group_for_rel` 立刻在 \(O(1)\) 内复用已有 `Group`。
- **组内表达式键 `expr_key`**：`(type(rel).__name__, canonical_attrs, trait_set, impl, tuple(cg.id for cg in child_groups))`。同一个 `Group` 内允许逻辑表达式与多种物理实现（如 `HashJoin`、`SortMergeJoin`）共存，但杜绝同一物理签名重复入组。

落地 Group-ID 去重后，仅在 13 组 `quick` 套件上就拦下了 **167 次重复子计划展开**（其中 `star-schema` 单条查询命中 86 次、`four-table-chain` / `chain_n4` / `star_n4` 各命中 21 次），把 `four-table-chain` 的 Memo 规模压在仅 10 个 Group / 36 条表达式内。

---

## 二、一次隐藏的 `FilterPushDown` 失效复盘：绝不在原地改写 Memo 逻辑节点

Memo 建好后，我们碰到了开头那桩 `star-schema` 代价暴涨 64.9% 的怪案。顺着任务栈单步追踪，复现路径非常清晰：

1. 根组是一个 `LogicalFilter` 盖在一棵三层 `LogicalJoin` 上。自顶向下展开时，系统先优化子组，选出子组的最优物理计划（`PhysicalJoin`）。
2. 旧版实现在准备触发“逻辑转物理”规则（如 `LogicalJoin → PhysicalJoin`）前，为了满足 `_has_physical_children(rel)`，直接原地修改了当前逻辑节点的 `rel.inputs[i] = best_physical`。
3. 灾难就在下一步发生：此时同组内的另一条逻辑重写规则 `FilterPushDown`（匹配模式为 `LogicalFilter(LogicalJoin(L, R))`）紧接着扫描同一个 `Group`，结果看到的子节点已经变成了 `PhysicalJoin`——规则条件 `isinstance(child, LogicalJoin)` 静默返回 `False`！多级过滤下推链路被拦腰斩断，高选择率谓词被迫滞留在 Join 顶部，白白放大了中间连接基数，把 `star-schema` 的计划代价从 `106,946.5` 推高到了 `180,805`。

修复思路非常干净，直接落在了 `cascades/planner.py` 的双阶段规则展开循环里（`for implementation_pass in (False, True):`）：
- **Pass 1（逻辑探索 `_logical_bindings`）**：只基于子组里的**纯逻辑表达式**做浅拷贝绑定（`copy.copy(expr.rel)` 替换 `inputs`），确保 `FilterPushDown`、`JoinCommute`、`JoinAssociate` 永远看到完整的逻辑算子组合，把多级下推彻底跑透；
- **Pass 2（物理实现 `_with_physical_children`）**：永远先对逻辑节点做浅拷贝，再在**副本**上把子节点替换为各子组的最优物理算子去匹配实现规则，**绝不原地污染 Memo 内已登记的逻辑表达式**。

改完这一处，没有动任何一条代价公式，`star-schema` 的最优计划代价立刻从 `180,805` 跌到 **`106,946.5`（-40.9%）**，甚至反超了 Volcano 的 `109,666.5`（因为 Cascades 的子组逻辑绑定把深层过滤下推与多表结合律联动得更彻底）。

---

## 三、字典序代价模型下的可采纳下界：为什么减错一个维度就会剪丢最优解

分支定界（Branch-and-Bound）是 Cascades 在编译耗时上甩开 Volcano 的核心武器，也是最容易写错的模块。它的数学底线只有一条：**下界估计函数 \(\text{LB}(G)\) 必须严格可采纳（Admissible）**——对于等价类 \(G\) 内任意合法物理计划 \(P\)，必须恒成立 \(\text{LB}(G) \le \text{Cost}(P)\)。只要有哪怕一条计划的真实代价低于 \(\text{LB}(G)\)，剪枝就可能把全局最优解提前枪毙。

在 `optimizer/cost.py` 中，我们的代价模型是一个按 **`(rows, cpu, io)` 字典序比较**的三元组（优先比较总处理行数 `rows`，行数相等再比 `cpu`，最后比 `io`）。顺着物理守恒定律，很容易构造出一条可严格证明的下界：

$$
\text{LB}(R) = \sum_{T \in \text{Leaves}(R)} \text{Cost}_{\text{scan}}(T) + \text{Cost}\big(\text{rows} = \text{RowCount}(R),\ \text{cpu} = 0,\ \text{io} = 0\big)
$$

为什么它一定可采纳？因为不论 `JoinCommute`、`JoinAssociate` 还是 `FilterPushDown` 怎么腾挪算子树，任何等价物理计划**至少要把子树涉及的每一张基表各扫一遍**（叶扫描代价守恒），而且**根算子自身至少产出 \(\text{RowCount}(R)\) 行**；把它与所有非负中间算子代价对比，永远不会高估真实最优计划。

真正藏着陷阱的是自顶向下传递剩余预算的减法函数 `_subtract_budget(budget, spent)`（`cascades/planner.py:56-78`）。假设父组当前已知最优上界是 `budget = (rows=1000, cpu=500, io=100)`，当前候选算子本地已花 `spent = (rows=400, cpu=600, io=20)`：
- 如果按直觉逐分量相减，算出子组预算 `(rows=600, cpu=-100, io=80)` 并判定“CPU 超支，剪枝”，那就**大错特错**了！
- 因为代价按字典序比较：只要子组能找到一个 `rows=500, cpu=9999` 的计划，整棵树总代价 `(900, 10599, ...)` 的 `rows = 900 < 1000`，**仍然严格优于**当前上界 `(1000, 500, 100)`！

因此 `_subtract_budget` 必须严格服从字典序松弛规则：
- 若 \(\text{budget.rows} - \text{spent.rows} > 0\)，子组允许的剩余行数为差值，但 **`cpu` 与 `io` 预算必须放宽为 \(+\infty\)**；
- 只有当 \(\text{budget.rows} == \text{spent.rows}\) 时，才收紧到比较 `cpu` 差值（且此时若 `rem_cpu > 0`，`io` 放宽为 \(+\infty\)）。

这套两级剪枝（进入子组前的 `local_est + children_lb >= running_best` 预剪枝 + 预算下推递归剪枝）在 13 组测试上共触发了 **222 次预评估剪枝**，并且我们专门跑了一组“开启剪枝 vs 关闭剪枝（`enable_pruning=False`）”的同题对拍：**13/13 个查询的最优计划代价与计划哈希完全一致**，零误剪。

---

## 四、控制变量实测：Volcano vs 无剪枝 Cascades vs 完整 Cascades vs 精确 DP

把所有机制装齐（同时给 `JoinAssociateRule` 加上严格的谓词与表集合作用域守卫——仅当外层连接条件 \(c_2\) 只引用 \(B \cup C\) 且同时桥接 \(B\) 与 \(C\)、内层条件 \(c_1\) 只引用 \(A \cup B\) 时才允许 \((A \bowtie_{c_1} B) \bowtie_{c_2} C \to A \bowtie_{c_1} (B \bowtie_{c_2} C)\)，彻底杜绝非法笛卡尔积或悬挂列引用），我们在同一台机器上跑通了 13 组查询套件（7 个命名查询 + 3 档 Chain 连接 + 3 档 Star 连接）：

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

把“Volcano → Cascades 无剪枝 → Cascades 完整剪枝 → 专用 DP”四列并排摆在一起，有两个极其清晰的量化分解：
1. **结构去重贡献了第一大块加速，下界剪枝随复杂度放大再吃下第二块**：以 `four-table-chain` 为例，单靠 Group-ID Memo 去重（关闭剪枝）就把耗时从 Volcano 的 `37.66 ms` 砍到 `16.43 ms`（`2.29×`）；打开可采纳下界剪枝后再进一步压到 **`11.48 ms`**（相对无剪枝再省 **30.1%**，总计 **`3.28×`**）。同理 `star_n4` 打开剪枝后从 `19.39 ms` 降到 `14.03 ms`（再省 **27.6%**）。
2. **小查询上的“启动税”清晰可见**：在极简单的 `two-table-join`（`2.11 vs 2.40 ms`）和 `star_n3`（`4.62 vs 5.64 ms`）上，Cascades 维护任务栈、构造下界和浅拷贝绑定的固定开销甚至略高于 Volcano；而且在纯 Inner Join 重排子问题上，专用的自底向上位掩码动态规划 `JoinReorderer` 仅需 `3.27 ms` 就能跑完 `chain_n4`（比通用规则引擎 Cascades 还快 **3.86×**）。

---

## 五、回到工业界优化器的真实坐标

这组实测恰好印证了现代工业数据库（StarRocks、Apache Calcite、CockroachDB、PostgreSQL、DuckDB）在架构上的一个共同演进趋势：**没有任何一家现代引擎会指望单一搜索范式通吃全部优化阶段**。

- **对于 2–3 表简单查询或固定模式改写（常量折叠、列裁剪、子查询去关联）**：直接走轻量的启发式规则管道（如 Calcite `HepPlanner`、StarRocks Task Rewrite Phase），避开 Cascades 任务栈和 Memo 维护的固定开销；
- **对于 6–12 张以上的多表 Join 重排**：通用 Cascades 规则应用（交换律 + 结合律）依然带着规则匹配和拷贝开销，工业界普遍像 DuckDB / StarRocks / Orca 那样在 Memo 之上嵌入专用 DPccp / DPhyp / 贪心重排器（正好对应我们实测里 DP 比通用 Cascades 快 `3.86×` 的差距），再把重排后的逻辑候选交回 Cascades 统一做物理属性（排序、分布、Trait Enforcer）与物化视图透明改写的联合寻优。

本机实验的 `EnforceProperties` 目前仅保留简化骨架，且代价模型以行数为第一关键字；如果接入分布式 Shuffle / Sort Enforcer 与多维加权线性代价公式，下界估计与缓存键还需按 `(group_id, required_traits)` 拆分，这正是我们在 [StarRocks]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 与 [optd]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) 源码篇里拆解过的下一层复杂度。

---

## 六、四条写优化器时绕不开的铁律

1. **Memo 里的逻辑节点必须不可变。** 任何物理绑定或临时试探都只能在浅拷贝副本上进行；原地改写共享子树不仅不会报错，还会以极其隐蔽的方式让上游逻辑规则失明。
2. **永远先写一个“慢但绝对正确”的参考预言机（Oracle）再开剪枝。** 把无剪枝全展开和独立 DP 算法作为回归对照（我们强制校验 `13/13` 剪枝一致 + `6/6` DP 精确一致），是验证下界函数和预算减法没有悄悄剪掉最优解的唯一可靠手段。
3. **多维字典序代价不能做逐分量预算扣减。** 只要高优先级维度仍有余量，低优先级维度的剩余预算就必须松弛为 \(+\infty\)；想同时对 CPU 和 IO 紧剪枝，必须把代价坍缩为单调可加的标量目标函数。
4. **Join 结合律必须带谓词作用域守卫。** 脱离连接条件和关系集合的盲目树旋转，轻则构造出无意义的笛卡尔积撑爆搜索空间，重则产出引用未绑定列的非法执行计划。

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
