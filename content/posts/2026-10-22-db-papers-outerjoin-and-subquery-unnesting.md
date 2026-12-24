---
title: "外连接重排与子查询去相关演进：从 COUNT 空集陷阱、EELs 到 HyPer 任意嵌套解耦"
date: 2026-10-22T12:20:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-outerjoin-and-subquery-unnesting"
description: "从外连接非结合律反例与 COUNT(*)=0 关联子查询陷阱出发，系统拆解 Rosenthal 带标签空值代数、IBM EEL 静态冲突与补偿、Dayal 广义外连接聚合、R* 分布式求值协议、Kiessling 空域复审，直至 HyPer 依赖连接任意去相关与全谱系连接算子。"
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "查询优化器", "Join Reorder", "Subquery Unnesting"]
series: ["数据库经典论文精读"]
---

> 本系列第 3/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：查询优化器演进]({{< relref "2026-10-22-db-papers-cascades-properties-and-cost.md" >}}) · [下一篇：数据摘要与概率计数]({{< relref "2026-10-22-db-papers-histograms-synopses-and-sketches.md" >}})

如果 SQL 里全都是等值内连接（Inner Join），查询优化器的日子其实很好过。关系乘法同时满足交换律和结合律，无论把 `(R ⋈ S) ⋈ T` 改写成 `R ⋈ (S ⋈ T)` 还是 `(R ⋈ T) ⋈ S`，产出的行集都分毫不差。动态规划枚举器只需专心估算代价，把最便宜的连接树挑出来就行。

可真实业务里的 SQL 很少这么配合。报表想保留“还没下过单的客户”，就得写 `LEFT OUTER JOIN`；风控想筛出“没有任何异常流水的账户”，就得写 `NOT EXISTS` 或 `NOT IN`。要是分析逻辑还得拿当前行的字段去比对子查询汇总值，就绕不开关联子查询（Correlated Subquery）。

一旦跨进这片水域，内连接优化器赖以成立的两块前提就会同时松动：连接顺序不再随便能换，空集合也不再意味着“顺手滤掉就好”。在翻开七篇奠基论文之前，我先在白板上放两个只有两行数据的极简反例，看看朴素优化规则是怎么悄悄把结果改错的。

## 从两行反例看关系代数的两道裂痕：非结合律与空集消失

### 裂痕一：两行数据击穿外连接与内连接的结合律

先看三张很小的表：`R(a) = {(1), (2)}`，`S(a, b) = {(1, 10), (2, 20)}`，`T(b) = {(10)}` 只有一行。下面这条查询先把 `S` 和 `T` 做内连接，再让 `R` 左外连接这个结果：

```sql
SELECT R.a, S.b, T.b
FROM R
LEFT JOIN (S INNER JOIN T ON S.b = T.b)
  ON R.a = S.a;
```

顺着括号里的顺序算一遍，结果很明确。右边的 `S ⋈ T` 只留下 `(a=1, b=10)` 一行。接着 `R` 去左外连接它，`(1)` 成功配上，产出 `(1, 10, 10)`；`(2)` 在右侧找不到匹配，外连接会替它补上空值，产出 `(2, NULL, NULL)`。所以正确答案是 **2 行**：`{(1, 10, 10), (2, NULL, NULL)}`。

现在换个场景：假设 `S` 很大而 `R` 很小，优化器忍不住像处理内连接那样套用结合律，把计划改写成 `(R LEFT JOIN S ON R.a = S.a) INNER JOIN T ON S.b = T.b`。第一步 `R ⟕ S` 产出 `{(1, 10), (2, 20)}`。可到了第二步与 `T = {(10)}` 做内连接时，比较条件 `S.b = T.b` 既挑数值又拒绝空值（Null-Intolerant，也就是只要参与比较的列为 `NULL`，条件就判假）。`(2, 20)` 因为 `20 = 10` 不成立而被滤掉，最后只剩 **1 行** `{(1, 10, 10)}`。原本受 `LEFT JOIN` 保护的 `R(2)` 就这么不见了。

把上例里的内连接换成反半连接（Antijoin，对应 `NOT EXISTS`，只在右表找不到匹配时才保留左表行），问题同样会出现。令 `R = {(1)}`、`S = {(1, 10)}`、`T = {(10)}`。按原括号算 `R ⟕ (S ▷ T)`，右边 `S ▷ T` 为空集，左外连接补空保留 `(1, NULL)`。可一旦重排成 `(R ⟕ S) ▷ T`，中间结果 `(1, 10)` 会撞上 `T(10)` 被反连接抹掉，最终输出变成 **0 行**。

### 裂痕二：COUNT(*) = 0 关联子查询陷阱与补空计数错觉

看完了连接重排，再看第二道更隐蔽的裂痕。假设部门表 `DEPT(id, name, budget)` 里有两行：`(10, 'Sales', 500)` 和 `(20, 'Lab', 0)`；员工表 `EMP(emp_id, dept_id)` 里只有 `(101, 10)`。其中 20 号部门刚成立，预算为 `0`，名下还没招人。现在想找出“预算不超过员工数乘以 1000”的部门：

```sql
SELECT D.id, D.name
FROM DEPT D
WHERE D.budget <= 1000 * (
    SELECT COUNT(*)
    FROM EMP E
    WHERE E.dept_id = D.id
);
```

按 SQL 规定的逐行代入语义（Tuple-at-a-Time Substitution / Nested Iteration）手算一遍：
- 代入 `D = (10, 'Sales', 500)`：内层匹配到员工 `101`，`COUNT(*) = 1`，`500 <= 1000` 成立，保留 `10`。
- 代入 `D = (20, 'Lab', 0)`：内层过滤完是空集 `∅`。但标量 `COUNT` 在空输入上返回整数 `0`，不是 `NULL`。于是 `0 <= 1000 * 0` 成立，保留 `20`。正确答案是 `{10, 20}`。

逐行扫内表的代价是 \(O(|D| \cdot |E|)\)，表一大就跑不动。为了消灭嵌套循环，Won Kim 在 1982 年提出过经典的 `NEST-JA` 改写：先按 `dept_id` 对 `EMP` 预分组算出临时表 `TEMP(dept_id, cnt)`，再把外层改写成 `DEPT` 和 `TEMP` 的等值内连接 `D.id = TEMP.dept_id AND D.budget <= 1000 * TEMP.cnt`。

可拿上面这两行数据一套，漏洞马上露出来。`EMP` 里根本没有 `dept_id = 20` 的记录，`GROUP BY` 只产出 `{(10, 1)}`。“空集标量计数等于 `0`”这个信息，在分组算子里变成“结果里压根没有这一行”。随后的内连接自然配不上 `20`，悄悄丢掉了 `Lab` 部门，只返回错误答案 `{10}`。这就是优化器史上最著名的 **COUNT Bug**。

那顺着直觉想一想：既然内连接会丢空组，把 `DEPT` 和 `EMP` 改成左外连接 `DEPT LEFT JOIN EMP ON D.id = E.dept_id`，再按 `D.id` 分组算 `COUNT(*)` 行不行？再拿 `20` 号部门验算一次。左外连接为了保住 `20`，会补出一条右侧全空的占位行 `(20, 'Lab', 0, NULL, NULL)`。分组里明明躺着 1 条物理元组，`COUNT(*)` 就会老实算出 **`1`** 而不是 **`0`**。只要原查询条件写成 `D.budget < 1000 * (SELECT COUNT(*) ...)`，`0 < 1000 * 1` 就会把本该淘汰的零员工部门放进结果里。

这两道裂痕其实同源。外连接、反连接和关联子查询，都是在关系乘积之上引入了“结果取决于局部作用域是否为空”的非单调分支语义。想在不改动 `NULL` 三值逻辑、多重集重复行数和标量多行报错的前提下，重新放开全局连接重排与哈希流水线，数据库界前前后后磨了三十多年。

下面我顺着时间线，把这 7 篇经典论文串起来读一遍。路线从 1984 年的带标签空值代数、Dayal 广义外连接聚合、IBM DB2 的 EEL 冲突规则，一直走到慕尼黑工业大学（TUM）HyPer 引擎对任意嵌套 SQL 的通用去相关。

---

## 外连接与反连接重排：从带标签空值代数到 EEL 静态冲突规则

外连接既然破坏了结合律，优化器先要回答一个很实在的问题：能不能不推翻原有的连接顺序搜索框架，只用一套清晰规则标出哪些重排安全、哪些重排需要事后补救？下面这张图把 Rosenthal 的带标签空值代数和 IBM EEL 的静态门控加补偿通道放在一起对照：

![外连接与反连接重排机制：非结合律冲突、EEL 静态资格与补偿清理](/images/diagrams/paper-unnest-outerjoin-eels.svg)

### Rosenthal & Reiner (VLDB 1984)：用带标签空值与支配算子拆解外连接 {#paper-04}

- **论文来源**：Arnon Rosenthal, David Reiner, *Extending the Algebraic Framework of Query Processing to Handle Outerjoins*, VLDB 1984 · [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/join-order/extending-the-algebraic-framework-of-query-processing-to-handle-outerjoins.pdf)（核心重写树示例见 `Figure 5–8`，PDF p. 8–10；算子代数定义见 PDF p. 4–6）。

1980 年代初的查询优化器普遍按三步干活：先把查询展平（Flattening）成多路笛卡尔积，再枚举连接顺序，最后反展平（Unflattening）把选择和投影推回子树。Rosenthal 和 Reiner 觉得，如果把外连接当成一块拆不开的黑盒，每做一次视图展开或连接交换都得重写搜索引擎，代价太高：

> "By expressing queries and processing strategies in terms of relational algebra, one can use the ordinary mechanisms of query optimization and view substitution with a minimum of disruption." *(PDF p. 1)*

他们的想法很有意思：既然外连接只比内连接多了一件“没配上就补空行”的事，那就先往右表塞一行带身份标记的占位空行，照常做普通笛卡尔积，最后把多余的假空行筛掉。围绕这个直觉，论文造了三个一元积木，构成带标签空值（Labelled Nulls）与支配剔除（Dominance Omit）代数：

1. **增广算子 `Aug<R|#S>` 与来源标签 `#R`**：给每个可能被补空的非保留侧关系或视图 \(R\) 配一个唯一空值标签 `#R`。算子 \(\text{Aug}\langle R \mid \#S \rangle = R \cup \{(\#S, \dots, \#S)\}\) 往输入里人为塞进一行全为 `#S` 的哨兵空元组。初始查询树里 \(S = R\)，视图展开往下推时才会出现跨关系标签，前提是 \(\text{attrib}(R) \subseteq \text{attrib}(S)\)。
2. **放宽选择 `Sel(P/#S)`**：普通选择谓词遇到空值就判假，会把哨兵行直接杀掉。放宽谓词 \((P / \#S)\) 改成：“要么 \(P\) 成立，要么 \(S\) 里所有出现在 \(P\) 中的属性都等于 `#S`”。这样一来，\(R_1 \times \text{Aug}\langle R_2 \mid \#R_2 \rangle\) 经过 \(\text{Sel}(P / \#R_2)\) 后，真实匹配行全都在，同时每个 \(R_1\) 元组都保底跟着一行 `(#R2, ..., #R2)` 拼出来的候选补空行。
3. **支配偏序与 `Omit<R|#S>`**：放宽选择有个副作用，它会给那些明明已经配上真值的行也留下一条补空影子。作者为此定义偏序：在 `#S` 意义下，只要 \(x = y\)，或者 \(x\) 非空且 \(y = \#S\)，就说 \(x\) 支配（`#S-dominates`）\(y\)；若不同元组 \(t'\) 逐列支配 \(t\)，就说 \(t'\) 支配 \(t\)。最后用 `Omit` 把所有存在支配者的弱势伪行扫出去：

> "A join that uses a relaxed predicate yields tuples not present in the outerjoin. The Omit operator below throws away dominated tuples." *(PDF p. 4)*

凑齐这三块积木，单侧左外连接 \(R_1 \mathbin{\text{⟕}}_P R_2\) 就被拆成了普通笛卡尔积外面套一串一元算子：

$$\text{Proj}\Big[\text{Omit}\big\langle \text{Sel}(P / \#R_2)\big(R_1 \times \text{Aug}\langle R_2 \mid \#R_2 \rangle\big) \;\big|\; \#R_2 \big\rangle,\; \text{output-list}\Big]$$

拿一组两行数据在黑板上走一遍，这套机制立刻就不抽象了。设 \(R_1(a) = \{(1), (2)\}\)，\(R_2(b) = \{(1)\}\)，连接条件 \(P\) 为 \(a = b\)：

1. 注入哨兵：\(\text{Aug}\langle R_2 \mid \#R_2 \rangle = \{(1),\, (\#R_2)\}\)。
2. 做普通笛卡尔积：\(R_1 \times \text{Aug}\langle R_2 \mid \#R_2 \rangle\) 得到 4 行：`{(1, 1), (1, #R2), (2, 1), (2, #R2)}`。
3. 执行放宽选择 `Sel(a = b / #R2)`：`(2, 1)` 两边非空且不等，被淘汰；两条带 `#R2` 的候选行和真匹配 `(1, 1)` 一起过关，剩下 **3 行**：`{(1, 1), (1, #R2), (2, #R2)}`。
4. 执行支配剔除 `Omit< · | #R2>`：看左键同为 `1` 的两行，`(1, 1)` 在第 2 列拿真值 `1` 支配了 `#R2`，于是伪行 `(1, #R2)` 被清掉；`(2, #R2)` 没有支配者，安全留作最终结果 `{(1, 1), (2, #R2)}`。

把外连接拆开之后，遇到多层视图展开（Flattening，PDF p. 5）就能看出好处。假设视图 \(V = R_1 \mathbin{\text{⟕}} R_2\) 又被外层 \(T \mathbin{\text{⟕}} V\) 引用，外层增广 \(\text{Aug}\langle V \mid \#V \rangle\) 得一路往下穿透 \(V\) 内部算子直到叶节点。可穿过笛卡尔积时，不能简单把 \(\text{Aug}\langle R_1 \times R_2 \mid \#V \rangle\) 拆成 \(\text{Aug}\langle R_1 \mid \#V \rangle \times \text{Aug}\langle R_2 \mid \#V \rangle\)，否则会拼出“左边真实 \(R_1\) 行、右边 `#V` 补空行”的混血伪行。论文为此补了一个一致性选择 `Unif(#S)`，规定同一个标签管辖的列要么全为 `#S`，要么全不是 `#S`。

排完连接顺序，下一步是反展平下推（Unflattening，PDF p. 6）。这时一个算子能不能穿过 `Omit`，要看它符不符合两条数学性质：

- **`#S`-单调性（`#S-monotonicity`，Rule 4）**：直觉上就是看算子是不是“更偏爱真实值而不是空值”。严格说，若 \(t \in \text{op}(R)\) 且 \(t'\) 支配 \(t\)，把输入里的 \(t\) 换成更具体的 \(t'\) 后仍有 \(t' \in \text{op}((R - \{t\}) \cup \{t'\})\)，那么 \(\text{Omit}\langle \text{op}(R) \mid \#S \rangle = \text{op}(\text{Omit}\langle R \mid \#S \rangle)\)。常规比较谓词都满足这条性质；但反过来，像 `IS #S`（专门筛未匹配补空行，比如用外连接加 `Has_null(#R2)` 改写全称量词）偏爱空值、拒绝真值，就不满足 `#S`-单调性，硬和 `Omit` 换位置会把结果算成空集。
- **空值拒绝简化（Null Rejection，Section 3.8）**：如果 `Aug<R|#S>` 上方的普通选择 `Sel(P)` 对全 `#S` 补空行恒为假（比如原文 PDF p. 6 里的 `FRACTION = 0.5` 会直接排掉 `STAFF` 的补空行），那 `Aug` 和对应的 `Omit` 就能成对消掉，外连接自动退化为普通内连接。

这也顺手解释了现代 SQL 里一条常见坑：为什么过滤条件写在 `ON` 里和写在 `WHERE` 里，只差一个位置，执行计划却截然不同：

```sql
-- 写法 A：过滤写在 ON 内 -> 对应放宽选择 Sel((R1.a = R2.a AND R2.x = 5) / #R2)
-- 补空哨兵 (#R2, #R2) 自动豁免通过，未匹配 R1 行保留，绝对不能转内连接！
SELECT * FROM R1 LEFT JOIN R2 ON R1.a = R2.a AND R2.x = 5;

-- 写法 B：过滤写在顶层 WHERE -> 对应紧跟在 Omit 之后的严格选择 Sel(R2.x = 5)
-- (#R2 = 5) 恒为假，触发 Null Rejection，Aug 与 Omit 整套消去，安全退化为 R1 ⋈ R2！
SELECT * FROM R1 LEFT JOIN R2 ON R1.a = R2.a WHERE R2.x = 5;
```

读原文时还有两处细节值得留意。一是整套代数建立在集合语义（Set Semantics）上。作者在 PDF p. 6 讨论“删去无输出列的非保留侧表”时专门提醒过：若保留侧一行匹配非保留侧多行，删表会改变返回重复行的个数（Bag 重数）。二是 PDF p. 4 印刷的双侧全外连接公式在乘积输入处只印了 `R1 × Aug<R2|#R2>`，漏印了对 `R1` 的 `Aug<R1|#R1>`，对照同页文字就能发现是排版疏漏。

### Rao, Lindsay, Lohman, Pirahesh & Simmen (IBM RJ 10203, 2000)：用 EEL 与补偿打通外连接及反连接重排 {#paper-05}

- **论文来源**：Jun Rao, Bruce Lindsay, Guy Lohman, Hamid Pirahesh, David Simmen, *Using EELs, a Practical Approach to Outerjoin and Antijoin Reordering*, IBM Almaden Research Report RJ 10203, 2000 · [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/join-order/using-eels%2C-a-practical-approach-to-outerjoin-and-antijoin-reordering.pdf)（非结合律实例见 `Figure 1–2` PDF p. 6；算子冲突矩阵见 `Figure 4` PDF p. 9；补偿算例见 `Figure 6–7` PDF p. 13–14）。

Rosenthal 与 Galindo-Legaria 在 1990–1997 年间（`[RGL90]`、`[GLR97]`）把外连接重排又往前推了一步。他们总结出结合律等价规则、冲突谓词集（Conflicting Sets）和广义外连接（Generalized Outerjoin, GOJ）。但当 IBM Almaden 团队想把这套理论塞进 DB2 的 System R 风格自底向上动态规划（Bottom-Up DP）枚举器时，碰到了三个很现实的卡点。

第一，`[GLR97]` 需要对超图做复杂的图分析，而且只能覆盖语义由查询图唯一决定的简单内/外连接。第二，商业 SQL 里由 `NOT EXISTS` 改写来的反连接（Antijoin，\(\triangleright\)）到处都是，它高度不对称的冲突规则还没接进统一枚举框架。第三，GOJ 每走一步非法交换就立刻插一个昂贵的补偿算子，没法跨多层延迟合并清理。

> "This is because these three types of joins are not always associative with each other... As a result, not all orders will give the same answer as the original query, unless it is given special consideration." *(PDF p. 3)*

IBM 团队给出的方案非常利落。他们不动常规 DP 枚举器合并两个不相交子计划 \(L\) 与 \(R\)（表集并集为 \(U\)）的主干。唯一的改动是给谓词 \(p\) 换了个准入门槛：把常规资格列表 `NEL(p)` 升级成扩展资格列表 `EEL(p)`（Extended Eligibility List）。

两者的直觉差别很容易懂。在普通内连接枚举器里，`NEL(p)` 就是谓词 \(p\) 直接引用到的那些表（原文记表为 `TAB`），只要子计划并集 \(U\) 盖住了 `NEL(p)` 就能做连接。而在含外连接和反连接的原始算子树里，有些表虽然没直接出现在 `p` 里，但如果不先连完它们就急着应用 `p`，就会像开篇反例那样把本该补空的行删掉。`EEL(p)` 干的正是记账的活：它列出“在不做任何事后补偿的前提下，为了算对结果，应用谓词 \(p\) 时 \(U\) 里必须已经到齐的全部表”：

> "The computation of conflicting sets requires some graph analysis and can be complicated. On the other hand, the computation of EELs requires only one traversal of the original operator tree." *(PDF p. 7)*

论文 `Algorithm 4.1`（PDF p. 8）只用一次后序遍历就算出了全树的 `EEL`。每张表 \(T\) 维护一个伴随集 `companion(T)`，初始为 \(\{T\}\)，用来记录哪些表已经被内连接绑成了一体：
- 遇到内连接谓词 \(p\)：先令 \(\text{EEL}(p) = \text{NEL}(p)\)。接着把 \(p\) 引用到的所有表的 `companion` 并成一个集合 \(W\)，再把 \(W\) 里每张表的 `companion` 都更新成 \(W\)。
- 遇到单侧外连接谓词 \(p\)：找出 \(p\) 在置空侧（Null-Producing Side）引用到的表，把它们的 `companion` 并起来记为 \(V\)，令 \(\text{EEL}(p) = \text{NEL}(p) \cup V\)。外连接自己不合并 `companion`。

拿开篇反例 `R LEFT JOIN (S INNER JOIN T)` 走一遍，效果立竿见影。后序遍历先碰到内连接 \(p_{st}\)，算出 \(\text{EEL}(p_{st}) = \{S, T\}\)，同时把 `companion(S)` 和 `companion(T)` 绑成 \(\{S, T\}\)。接着往上碰到左外连接 \(p_{rs}\)，它的 \(\text{NEL}(p_{rs}) = \{R, S\}\)，因为置空侧引用了 \(S\)，于是把 `companion(S) = {S, T}` 并进来，得出 \(\text{EEL}(p_{rs}) = \{R, S, T\}\)。

这样一来，自底向上枚举器只要想先合并 \(\{R\}\) 和 \(\{S\}\)，一看 \(U = \{R, S\}\) 盖不住 \(\text{EEL}(p_{rs}) = \{R, S, T\}\)，错误计划 `(R ⟕ S) ⋈ T` 刚一冒头就被静态门控拦住。反过来，面对可结合的链式左外连接 `(R ⟕ S) ⟕ T`，内层外连接不合并伴随集，各谓词的 `EEL` 都等于 `NEL`，枚举器依然可以自由重排。`Theorem 4.2`（PDF p. 8）证明了，在完成空值简化、谓词均为 Null-Intolerant 且不引入笛卡尔积的简单查询下，`EEL` 门控放出的计划集与结合律规则可达的计划集严格等价。

到了 `Section 4.2`，把反连接（Antijoin）加进来之后，冲突矩阵（`Figure 4`，PDF p. 9）就变得明显不对称了。假设上层算子和下层某侧子算子紧挨着，它们能不能交换（也就是需不需要扩充 `EEL`），可以浓缩成下面这张表：

| 上层算子类型与观察侧 | 下层是内连接 `⋈` | 下层是单侧外连接 `⟕` | 下层是反连接 `▷` | 代数根因简析 |
| :--- | :--- | :--- | :--- | :--- |
| **外连接 `⟕`（保留侧 / 左）** | 可结合 | 可结合 | 可结合 | 左表保留语义与左子树内部筛选互不干扰 |
| **外连接 `⟕`（置空侧 / 右）** | **冲突** | 可结合 | **冲突** | 右侧先置空再做内连接/反连接会误杀补空行或翻转匹配性 |
| **反连接 `▷`（保留侧 / 左）** | 可结合 | **向内指时冲突** | 可结合 | 先反连接删行会剥夺后续外连接保留行的机会 |
| **反连接 `▷`（置空侧 / 右）** | **冲突** | **冲突** | **冲突** | `NOT EXISTS` 对右侧结果集非单调，任何局部增删都会反转输出 |

为此 `Algorithm 4.2`（PDF p. 9–10）把追踪集拆成了 `outer(T)` 和 `anti(T)` 两个集合。它规定反连接谓词 \(p\) 的 `EEL(p)` 必须同时并入两类表：保留侧引用表的 `anti` 集，以及整个置空侧子树的全部表（哪怕 \(p\) 没直接引用它们的列）。

这里有个精读原文才会注意到的细节。PDF p. 10 印出的 `Algorithm 4.2 Part B` 伪代码里，外连接更新那一步只把保留侧的 `anti` 集并给了“被谓词 \(p\) 直接引用的置空侧表”。可同页的 `Example 4.4` 对 `((R ⟕ (S ⋈ T)) ⟕ U) ▷ V` 给出的正确手算表值，却把 \(R\) 一路传给了 \(\text{anti}(T) = \{R, T\}\)，从而算出 \(\text{EEL}(p_{uv}) = \{R, T, U, V\}\)。如果照着字面伪代码漏掉向同一伴随集里 \(T\) 的传播，\(\text{EEL}(p_{uv})\) 就会少一个 \(R\)。结果枚举器会放行“先在 `{S, T, U, V}` 内部反连接置空、最后被 `R` 左外连接补出假行”的错误计划。真要写进代码里，外连接向置空侧传 `anti` 依赖必须覆盖整个内连接伴随闭包，不能只看直接引用的表。

不过，只靠无补偿 `EEL` 有时候实在太亏。设想 `R` 只有几行，`S` 和 `T` 各有上亿行，死守 `EEL` 就被迫先算亿级 `S ⋈ T`。能不能硬着头皮先算 `R ⟕ S`，后面再把答案修对？论文 `Section 5.1`（PDF p. 13–15）给简单内/外连接查询设计了带补偿重排（Reordering with Compensation）的三步走：

1. **连接提升（Promotion）**：绝不能直接跑会丢行的内连接 \(p_{st}\)。先把冲突内连接提级成左外连接，算出 \((R \mathbin{\text{⟕}}_{p_{rs}} S) \mathbin{\text{⟕}}_{p_{st}} T\)，保证 `R` 里没配上的行一个不少地留下来。
2. **条件置空（Nullification）**：引入 \(\text{Null}[\sim p_{st}, S]\)，凡是 \(p_{st}\) 没真正匹配上的行，把之前从 \(S\) 带过来的列（连同 `S.TID`）全抹成 `NULL`，还原 `S ⋈ T` 本来不该产出这一行的事实。
3. **最佳匹配消重（Best Match, `BM`）**：抹空之后还会剩两类垃圾行。一类是同一条左表行原先配了多条没命中 `T` 的 `S` 行，抹空后变成多条一模一样的全空重复行；另一类是某条左表行既有命中 `T` 的完整行，又有没命中 `T` 的残缺空行，后者在非空字段上被前者严格包含（Subsumed）。最后借着基表元组标识符（`TID`）跑一次 `BM` 算子，把重复行和被支配的伪行一起清干净：

$$Q = \text{BM}\Big(\text{Null}[\sim p_{st},\, S]\big((R \mathbin{\text{⟕}}_{p_{rs}} S) \mathbin{\text{⟕}}_{p_{st}} T\big)\Big)$$

拿一组 4 行中间态具体走一遍这个三步修补，直觉就全通了。设 \(R = \{r_1(1), r_2(2)\}\)，\(S = \{s_1(1, 10), s_2(1, 20), s_3(2, 30), s_4(2, 40)\}\)，\(T = \{t_1(10)\}\)，目标语义是 \(R \mathbin{\text{⟕}}_{a} (S \bowtie_{b} T)\)：

| 执行阶段 | 产出的元组集合（附带基表 `TID` 身份） | 为什么此时还不能直接输出？ |
| :--- | :--- | :--- |
| **Step 1：连接提升** \((R \mathbin{\text{⟕}} S) \mathbin{\text{⟕}} T\) | `(r1, s1, t1)`、`(r1, s2, -)`、`(r2, s3, -)`、`(r2, s4, -)` | 虽保住了 `r2`，但混入了未通过 \(S \bowtie T\) 的脏 `S` 列 `s2, s3, s4` |
| **Step 2：条件置空** \(\text{Null}[\sim p_{st}, S]\) | `(r1, s1, t1)`、`(r1, -, -)`、`(r2, -, -)`、`(r2, -, -)` | `(r1, -, -)` 是被真实匹配遮蔽的伪行；`(r2, -, -)` 重复出现了两次 |
| **Step 3：最佳匹配** \(\text{BM}\) | `(r1, s1, t1)`、`(r2, -, -)` | `(r1, -, -)` 被 `(r1, s1, t1)` 严格支配剔除；两条 `(r2, -, -)` 按 `r2.TID` 合并为一 |

和早期 GOJ 每做一次非法交换就急着分组清理不同，这套代数允许把多次置空和 `BM` 顺着算子树往上攒，最后合并成单次 `BM`：

$$\text{BM}\big(\text{Null}[p_2, Y](\text{BM}(\text{Null}[p_1, X](E)))\big) \;\equiv\; \text{BM}\big(\text{Null}[p_2, Y](\text{Null}[p_1, X](E))\big)$$

这样优化器就可以把“带着伪行多走两步让中间结果变胖”和“少做一次哈希分组去重”交给代价模型去权衡。留下的代价是，补偿状态成了计划相关（Plan-Dependent）属性，而且反连接的补偿在这篇论文里依然没有收口。

---

## 第一代去相关与分布式嵌套求值：修补 COUNT 空集陷阱与跨站点执行代价

平铺算子树上的外连接和反连接重排有了着落，接下来自然要面对另一座山头：怎么把层层嵌套的关联子查询安全拉平到同一棵代数树上？下面这张图画出了整条演进脉络，从早期 Kim 预分组的 `COUNT(0)` 陷阱，经由 Dayal 外连接广义聚合和 QUEL 显式键域，一路走到 HyPer 的依赖连接通用解耦：

![子查询去相关演进：从 COUNT(0) 空集陷阱到 HyPer 任意嵌套解耦](/images/diagrams/paper-unnest-count-bug-to-hyper.svg)

### Dayal (VLDB 1987)：Of Nests and Trees——融合非对称外连接与广义聚合 {#paper-15}

- **论文来源**：Umeshwar Dayal, *Of Nests and Trees: A Unified Approach to Processing Queries That Contain Nested Subqueries, Aggregates, and Quantifiers*, VLDB 1987 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/a-unitied-approach-to-processing-queries-that-contain-nested-subqueries%2C-aggregates%2C-and-quantifiers.pdf)（查询图见 `Figure 2.1 / 3.1` PDF p. 3；合法生成树见 `Figure 4.3` PDF p. 8）。

在 Dayal 这篇里程碑论文之前，SQL 去嵌套一直处于东拼西补的状态。Kim (1982) 的预分组连接撞上了 `COUNT` 空集陷阱。Ganski & Wong (1987) 为了补这个洞，搬出难以物理实现的对称全外连接，还把查询劈成两段（先物化外连接聚合表，再跑第二条过滤查询），单遍流水线也就无从谈起。Dayal 点出了根源：传统关系代数只有 `Restrict`、`Project`、`Join`，压根缺少表达重复行控制、分组身份和空匹配保留的一等算子：

> "Existing query optimizers focus on Restrict-Project-Join queries. In practice, however, query languages such as SQL and DAPLEX have many powerful features (e.g., control over duplicates, nested subqueries, grouping, aggregates, and quantifiers) that are not expressible as sequences of Restrict, Project, and Join operations." *(PDF p. 1)*

于是 Dayal 造了一套扩展代数，把嵌套块、聚合与存在量词全部揉进同一张查询图（Query Graph）和单一执行计划 DAG 里：

1. **用 `TID` 锚定元组身份，分开 `Project` 与 `Delta-Project`**：SQL 是多重集（Bag）语言，重复行不能乱增也不能乱删。把 `EMP WHERE Dept# IN (SELECT Dept# FROM DEPT ...)` 直接改写成普通连接，如果一个部门在子查询里出现两次，该部门的员工就会被错误复制两份；反过来，若按员工姓名粗暴 `DISTINCT`，重名的两名员工又会被误删。Dayal 让基础表隐式带上唯一 `TID`（或主键），`Project` 保留重复，而 `Delta-Project` 严格按 `R.*`（含 `R.TID`）消重，从而把 `IN` 精确写成首匹配即停的 `Semijoin(R, S; J) = Delta-Project(Join(R, S; J); R.*)`。
2. **广义连接 `G-Join(R, S; X; J)` 与广义聚合 `G-Agg(R; X; fnvector)`**：`G-Join` 接收一个保留属性集 \(X\)，把真实匹配行和“未匹配 \(R\) 行在 \(X\) 上去重、其余列补 `NULL`”并在一起。当 \(R\) 无重复且 \(X = \emptyset\) 时，它就是普通内连接；当 \(X = R.*\) 时，它就是非对称左外连接。`G-Agg` 则在 `SUM`、`AVG`、`COUNT` 之外，把存在量词 `EXISTS` 和 `NOTEXISTS` 也统一当成布尔聚合函数：初值分别设为 `FALSE` 和 `TRUE`，遇到第一条真实内层元组就翻转，并且直接忽略补空占位行。
3. **单遍流水线根治 `COUNT` 空集陷阱**：回到开篇零员工部门的反例。Dayal 不再单独对内表预分组，而是先沿着有向 `Outerjoin` 边做保留外层 `DEPT`（按 `D.TID`）的非对称左外连接，接着直接送进按 `D.TID` 分组的 `G-Agg` 算 `COUNT(E.Emp#)`。注意这里统计的是内层非空主键列，所以补空占位行精准算出 `0`，最后接上 `Restrict(D.Budget <= 1000 * Count)` 即可：

$$\begin{aligned}
T_{\text{join}} &:= \text{G-Join}\big(\text{DEPT},\, \text{EMP};\; X = \text{DEPT}.*;\; J: D.\text{id} = E.\text{dept\_id}\big) \\
T_{\text{agg}}  &:= \text{G-Agg}\big(T_{\text{join}};\; X = \text{DEPT}.*;\; \text{cnt} := \text{COUNT}(E.\text{emp\_id})\big) \\
Q               &:= \text{Project}\big(\text{Restrict}(T_{\text{agg}};\; D.\text{budget} \le 1000 \cdot \text{cnt});\; D.\text{id},\, D.\text{name}\big)
\end{aligned}$$

再往前推一步，如果子查询里还带着只引用外层表的过滤条件呢？比如 `SELECT COUNT(*) FROM EMP E WHERE E.Dept# = D.Dept# AND D.Loc = 'Boston'`。这个 `D.Loc = 'Boston'` 绝对不能顺手提到顶层 `WHERE`。一旦提上去，所有非波士顿部门会被直接删光；可按 SQL 语义，非波士顿部门只是内层结果为空、拿到 `COUNT = 0`，依然要参与外层 `D.Budget <= 0` 的判断。Dayal 把这类条件标为有向边上的 `Outerrestrict` 并入 `G-Join` 的匹配谓词：非波士顿部门外连接配不上，补出 `(D.*, NULL)`，到了 `G-Agg` 里自然算出 `cnt = 0`。

这套写法在物理执行上也很漂亮。当外层 `DEPT` 作为嵌套循环或归并连接的外表驱动时，`G-Join` 吐出的元组流天然已经按 `D.TID` 聚成一组一组（Grouped）。执行器每扫完一个部门的匹配行，马上就能封账吐出该组的 `COUNT` 并评估外层阈值，连接、计数、过滤和投影一路流水线推进，不需要任何临时表落盘：

> "Unless the optimizer can simultaneously optimize a collection of queries, it will not discover that the join, aggregation, restriction and projection can all be pipelined." *(PDF p. 6)*

为了在多层混合嵌套下探索不同的连接与聚合顺序，Dayal 给查询图节点标了层级 `level`（普通边长 `0`，外连接和外层优先边长 `1`）。合法生成树不能出现跨层边（Straddling Edge，即 \(\text{level}(Y) - \text{level}(X) > 1\)，`Figure 4.3` PDF p. 8），并配合两条聚合移动规则：
- **提前聚合（Eager Aggregation，PDF p. 8）**：只有当聚合向量只涉及单张表、绝对不含 `COUNT` 且连接条件全为等值时，才允许像 Kim 那样先在单表上做 `G-Agg` 再连接。
- **延迟聚合（Lazy Aggregation，PDF p. 9）**：要把“先对 \(R\) 聚合再连 \(S\)”改成“先连再聚合”时，如果一条 \(R\) 行可能匹配多条 \(S\) 行，分组键必须从 \(X\) 扩成 \((X, S.*)\)（含 `S.TID`），不然多个 \(S\) 伙伴的扇出会把同一组的聚合输入翻倍污染：

$$\text{G-Join}\big(\text{G-Agg}(R; X; F),\, S;\, Y;\, J\big) = \text{G-Agg}\big(\text{G-Join}(R, S; Y; J),\, (X, S.*);\, F\big)$$

顺带记一笔这篇论文留下的一个小缺口。Dayal 在 PDF p. 10 试图用函数依赖检测算子 `Test-FD(R; R.TID -> S.B)` 来抓标量子查询返回多行的运行时错误。内层返回两行不同值（比如 `5` 和 `8`）时它能抓到，可如果内层凑巧返回两行一模一样的数（比如两行 `7`），函数依赖依然成立，SQL 标准要求的基数异常就会漏报。这个口子一直等到后来 HyPer 引入专门的 `Single Join` 才补严实。

### Lohman, Daniels, Haas, Kistler & Selinger (VLDB 1984)：R* 分布式嵌套查询的时机与站点协同 {#paper-16}

- **论文来源**：Guy M. Lohman, Dean Daniels, Laura M. Haas, Ruth Kistler, Patricia G. Selinger, *Optimization of Nested Queries in a Distributed Relational Database*, VLDB 1984 · [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/optimization-of-nested-queries-in-a-distributed-relational-database.pdf)（分布式优化主算法与协议见 `Figure 1–5`，PDF p. 7–8）。

Dayal 的思路是尽量把嵌套块揉成同一棵单机扩展代数树。差不多同一时期，IBM San Jose 实验室的 R* 团队（包括 System R 优化器之母 Patricia Selinger 和 Guy Lohman）面对分布式数据库，走了另一条务实路线。当各层查询块（Query Block, QB）的表散落在广域网不同站点上时，并非所有子查询都能展平。就算能展平，也未必比受控的分布式嵌套协议更省网络开销。

可一旦放到分布式环境，嵌套查询优化马上遇到一个“先有鸡还是先有蛋”的死结。自底向上规划要求先定出子查询块 \(K\) 的最优计划和代价，再向上汇报给父块 \(J\)。可子块 \(K\) 到底把结果运到哪个交付站点（Delivery Site），又取决于父块 \(J\) 在哪个应用站点（Application Site）执行这条嵌套谓词。同时，R* 的代价模型在 System R 的 CPU 指令数与磁盘页 I/O 之外，明确算进了跨站点消息数和消息字节数：

> "In R*, costs have been extended to include a linear combination of the number of inter-site messages and the length of inter-site messages, as well as the System R cost components of CPU (number of instructions executed) and I/O (pages accessed)." *(PDF p. 2)*

R* 用两套机制解开了这个死结。

第一套是把求值生命周期精确到祖先层级，分出 `Evaluate-at-Open (EAO)` 与 `Evaluate-at-Application (EAA)`（PDF p. 3–4）。很多时候我们会下意识把子查询粗分成两种：无相关的全查询只跑一次，有相关的父块每行跑一次。R* 指出，在三层以上的嵌套里，这种二分法是错的。看下面这条跨三站点的查询（`EMP` 在站点 1、`DEPT` 在站点 2、`PROJ` 在站点 3）：

```sql
/* QB1 (站点 1) */
SELECT E.NAME FROM EMP E
WHERE  E.DNO IN (
    /* QB2 (站点 2)：自身未引用 QB1，但后代引用了 QB1！ */
    SELECT D.DNO FROM DEPT D
    WHERE  D.BUDGET > (
        /* QB3 (站点 3)：跨过直接父块 QB2，仅引用顶层 QB1 的 E.EMP#！ */
        SELECT SUM(P.COST) FROM PROJ P
        WHERE  P.MGR_EMP# = E.EMP#
    )
);
```

盯住 `QB3` 和 `QB2` 各自相对父块的求值频率，差别立刻就出来了：
- 站在直接父块 `QB2` 的视角，只要顶层 `QB1` 当前行的 `E.EMP#` 没变，哪怕 `QB2` 扫几万行 `DEPT`，`QB3` 算出的 `SUM(P.COST)` 都是同一个常数。所以 `QB3` 相对 `QB2` 属于 **EAO**：每次新 `QB1` 行触发 `QB2` 执行 `OPEN` 时只算一次，把结果缓存在应用站点本地，供 `QB2` 本轮所有行复用，绝不用按 `|EMP| × |DEPT|` 跨网重算。
- 与此同时，相关性会向上传染。`QB2` 自己的 SQL 文本里虽然没写任何 `QB1` 的列，但它的后代 `QB3` 依赖了 `E.EMP#`。所以 `QB2` 整体相对 `QB1` 继承了相关性，属于 **EAA**，必须随 `QB1` 每个候选行重新触发一次 `OPEN`。

记父块候选行数为 \(N_{\text{cand}}\)、发起该相关参数的祖先块 `OPEN` 次数为 \(N_{\text{open}}\)（无相关子查询对应 \(N_{\text{open}} = 1\)），两类协议的总代价记账公式差距很大：

$$\begin{aligned}
\text{Cost}_{\text{EAA}}(K \mid A) &= N_{\text{cand}} \cdot \big(\text{Cost}_{\text{eval}}(K \to A) + \text{Cost}_{\text{msg}}(\text{corr\_params}: A \to B)\big) \\
\text{Cost}_{\text{EAO}}(K \mid A) &= N_{\text{open}} \cdot \big(\text{Cost}_{\text{eval}}(K \to A) + \text{Cost}_{\text{store\_temp}}(A)\big) + N_{\text{cand}} \cdot \text{Cost}_{\text{local\_probe}}(A)
\end{aligned}$$

第二套机制是带着待定站点占位符 `??` 的自底向上延迟绑定协议（PDF p. 5–8）。子块 \(K\) 做自底向上枚举时，除了保留各个“自然结果站点”（本块及后代块涉及的表所在站点）上的最优子计划，还多留一份交付站点暂写 `??` 的候选计划。等优化器推到父块 \(J\)，把中间表 \(C\) 连上新表 \(T\)、凑齐子块 \(K\) 所需的外层列时，再枚举三类应用站点：
- **`A1`（在表 \(T\) 所在站点提前过滤）**：只有当嵌套谓词所需的父块列全部来自单表 \(T\)（其余相关列来自更高祖先且已就绪）时才合法，不等 `C` 和 `T` 跨网汇合就先就地筛掉不合格的 `T` 行。
- **`A2`（在父块 \(J\) 的连接计算或最终交付站点应用）**。
- **`A3`（把父块元组推到子块 \(K\) 的自然结果站点去测）**。

选定应用站点 \(A\) 之后，两种协议按各自路径跑起来。走 EAA 时，父块每测一行就由 \(A\) 给求值站点 \(B\) 发参数、收回单值或布尔标记，总代价按父块估计行数乘单次含交付求值代价来算。面对相关的 `IN` 子查询，R* 在 `Section 6.5` 会把它内部改写成带 `IS NOT NULL` 守卫的 `EXISTS`，命中第一行就立刻早停返回 `FOUND`，省去跨网搬运整张集合。

走 EAO 时，发起块 \(I\) 的站点 \(C\) 和父块应用站点 \(A\) 可能不在同一台机器。R* 为此设计了三角路由：站点 \(C\) 在 `OPEN` 时派代理进程 `INIT'` 到应用站点 \(A\)，参数走 \(C \to A \to B\)，子块算完直接由 \(B \to A\) 落成临时表并回传 `ACK`，省掉了结果绕道 \(C\) 中转的一倍带宽。

不过作者在 `Section 7` 也坦承了这套协议的组合膨胀问题。如果每张表分处不同站点、又靠嵌套谓词串在一起，应用站点的组合会一路相乘放大。比如三表嵌套查询 `Example G`，单站点本来只枚举寥寥几个计划，放进分布式就涨到了 `48` 个完整评估计划（算上局部子计划共 `64` 个）：

> "So the number of candidate plans may grow exponentially with the number of tables, if each table is at a different site and all tables are joined via a nested predicate." *(PDF p. 11)*

### Kiessling (UCB/ERL 84/75, 1984)：重审 SQL 与 QUEL 关联聚合转换的正确性裂痕 {#paper-17}

- **论文来源**：Werner Kiessling, *SQL-Like and Quel-Like Correlation Queries with Aggregates Revisited*, UC Berkeley Technical Report Memorandum No. UCB/ERL 84/75, 1984 · [原始 PDF（共 17 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/sql-like-and-quel-like-correlation-queries-with-aggregates-revisited.pdf)（`PARTS`/`SUPPLY` 反例表见 PDF p. 5–7；跨层双 `COUNT` 查询 `Q3` 见 PDF p. 9–10；Ingres `BY-list` 推演见 PDF p. 12–15）。

就在 R* 发表的同一年，UC Berkeley 的 Werner Kiessling 写了份言辞很犀利的技术报告。他把当时最主流的两套关联聚合方案一起搬上显微镜逐行复算。一边是 SQL 阵营 Kim (1982) 的 `type-JA` 预分组去相关，另一边是 Ingres 阵营 Epstein (1979) 的 QUEL `BY-list` 聚合求值。报告开篇先定下唯一裁判标准——任何关联聚合（`type-JA`）重写，结果必须与逐行代入的嵌套迭代（Nested-Iteration）语义完全一致：

> "The standard method for evaluating correlation queries with aggregates is by nested-iteration, evaluating the inner query block once for each substituted correlation value... By this nested-iteration procedure also the semantics of a type-JA SQL-query is defined in a convenient way." *(PDF p. 4)*

当时不少人还抱有侥幸心理，觉得只要外层键值在内表出现过，就不会撞上 `COUNT` Bug。报告先用一组小而全的测试表（PDF p. 5）打消了这个念头。设零件表 `PARTS(PNUM, QOH) = {(3, 6), (10, 1), (8, 0)}`，供货表 `SUPPLY(PNUM, QUAN, SHIPDATE)` 里零件 `8` 明明有一条 `1983-05-07` 的供货记录。可查询 `Q2` 的内层带了局部过滤 `WHERE S.PNUM = P.PNUM AND S.SHIPDATE < '1980-01-01'`，外层再比 `P.QOH >= (SELECT COUNT(SHIPDATE) ...)`。零件 `8` 那条 1983 年记录被日期谓词筛掉后，有效输入就变空了，标量 `COUNT` 返回 `0`，`0 >= 0` 成立。而 Kim 改写先在过滤后的 `SUPPLY` 上按 `PNUM` 分组，生成的 `TEMP'` 只有 `{(3, 2), (10, 1)}`，随后的内连接照样把零件 `8` 漏掉。

于是又有人想到一个听起来很聪明的“最外层补零”补丁：既然 `TEMP'` 漏了零计数组，我在最外层把查询改成“`PARTS` 内连接 `TEMP'`，或者（`P.QOH >= 0` 且 `P.PNUM NOT IN (SELECT SUPPNUM FROM TEMP')`）”不就能补回来吗？

Kiessling 顺手构造出一条三层双 `COUNT` 嵌套查询 **`Q3`**（PDF p. 9–10），直接把外层打补丁的路堵死了：

```sql
SELECT Ri.Cr
FROM   Ri
WHERE  Ri.Ch = (
    SELECT COUNT(Rj.Cn)
    FROM   Rj
    WHERE  Rj.Cm = (
        SELECT COUNT(Rk.Cp)
        FROM   Rk
        WHERE  Rk.Cq = Ri.Cr   -- 跨过中间层 Rj 直接关联最外层 Ri.Cr！
          AND  Rk.Cs = Rj.Ct
    )
);
```

在作者给出的 6 个外层键值 `{3, 10, 8, 5, 15, 12}` 上，单看 `Ri.Cr = 5`（外层要求 `Ch = 1`）和 `Ri.Cr = 12`（外层要求 `Ch = 0`）这两行，就能看清两种改写是怎么同时翻车的：

| 外层键值 `Ri.Cr` | 最内层真实 `COUNT(Rk.Cp)` | 中间层真实 `COUNT(Rj.Cn)` | 外层期望 `Ri.Ch` | 嵌套迭代真值 | Kim 预分组内连接 | 外层 `NOT IN` 补零补丁 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`Cr = 5`** | `0`（`Rk` 无匹配） | **`1`**（命中 `Rj.Cm = 0` 的行！） | `1` | **入选 (`1 = 1`)** | 漏选（第一层丢失 `0`） | **仍漏选**（补 `0 ≠ 1`） |
| **`Cr = 12`** | `0`（`Rk` 无匹配） | **`1`**（同样命中 `Rj.Cm = 0`！） | `0` | **淘汰 (`0 ≠ 1`)** | 碰巧未入选 | **误入选**（误把缺失当外层 `0`！） |

背后的原因很直白。当 `Ri.Cr = 5` 时，最内层 `Rk` 找不到匹配，产出标量 `0`；偏偏这个 `0` 刚好激活了中间层 `Rj` 里等待 `Rj.Cm = 0` 的元组 `(Cn=74, Cm=0)`，让外层的真实计数变成 `1`。而在内键预分组重写下，`Cr = 5` 和 `Cr = 12` 的零计数在第一层临时表 `Rt1` 里就已经丢了，导致第二层 `Rt2` 根本碰不到 `Cm = 0`。

等到最外层再拿“不在 `Rt2` 里就当外层 `COUNT = 0`”来补救，结果两头落空。真实计数为 `1` 的 `5` 救不回来；同样计为 `1`、本该因 `Ch = 0 ≠ 1` 淘汰的 `12`，反倒被当成零计数组放了进去。信息一旦在内层作用域因为丢空组而坍缩，外层再怎么补救也还原不回去。

那另一边 QUEL / Ingres 表现如何？QUEL 支持显式写 `COUNT(S.SHIPDATE BY P.PNUM WHERE ...)`。Epstein 的经典三步法天然躲开了空集消失陷阱：

```sql
-- Step 1：先提取外层关联键的去重域，并把所有键的计数显式初始化为 0！
CREATE TABLE TEMP1 AS
SELECT DISTINCT P.PNUM, 0 AS CT FROM PARTS P;

-- Step 2：用去重键域 TEMP1 连接内表 SUPPLY（保留内表自身的真实重复行！）计算非零组计数
CREATE TABLE TEMP2b AS
SELECT T.PNUM, COUNT(S.SHIPDATE) AS CT
FROM   TEMP1 T JOIN SUPPLY S ON T.PNUM = S.PNUM AND S.SHIPDATE < '1980-01-01'
GROUP BY T.PNUM;

-- Step 3：用非零计数覆盖 TEMP1（未命中键仍保持 0），最后回接未去重的原始外层表 PARTS！
UPDATE TEMP1 SET CT = TEMP2b.CT FROM TEMP2b WHERE TEMP1.PNUM = TEMP2b.PNUM;
SELECT P.* FROM PARTS P JOIN TEMP1 T ON P.PNUM = T.PNUM WHERE P.QOH >= T.CT;
```

这套思路对头，但 Kiessling 翻查 Ingres 落地实现时，又揪出了两颗新暗雷（PDF p. 12–15）：
- **外层重复键的计数放大**：如果省掉 `TEMP1` 去重，在 Step 2 直接拿原始外层表 `PARTS`（假设非主键列 `P.PNUM = 10` 出现 `2` 次）去连内表 `SUPPLY`（也有 `2` 条 `PNUM = 10`），多对多扇出会把输入撑成 \(2 \times 2 = 4\) 条，算出错误的 `COUNT = 4`。反过来，若对连接结果做整行 `DISTINCT`，内表 `SUPPLY` 里两条合法同值记录又会被压成 `1` 条。正确做法必须守住三条线：连内表时外层键去重、聚合时保留内表真实重复行、回接过滤时恢复外层原始重数。
- **`BY-list` 范围变量消除导致的跨层断链**：Ingres 在多阶段重写 `Q3'` 时，发现临时表列 `T1.Cr` 是外层 `I.Cr` 的完整去重投影，便在子查询里把 `I.Cr` 替换成了 `T1.Cr`。这一换，跨层关联条件 `I.Cr = T1.Cr` 退化成恒真的 `T1.Cr = T1.Cr` 被顺手删掉，最终阶段丢掉了按外层元组对号入座的纽带，多吐出了错误答案 `12`。

Kiessling 在报告末尾还顺便提了一句单块 SQL 里的同类盲区：`WHERE JOB = 'CLERK' GROUP BY DNO HAVING COUNT(*) < 10` 同样会漏掉没有文员的部门：

> "However, consider the slightly changed query where we ask for department that employ less than ten clerks. Now the current WHERE - GROUP BY evaluation order fails to report departments that employ no clerks." *(PDF p. 16)*

回头看，Kiessling 提炼的“先抽去重外层关联域、保留零组初值、最后回接原始外层多重集”这套范式影响深远。它先启发了 Muralikrishna (VLDB 1992) 用外层驱动域和共享扫描 DAG 合并多分支关联聚合，三十年后又成了 HyPer 通用去相关恒等式的直接前身。

---

## 终极解耦与工业闭环：HyPer 任意查询去相关与完整连接家族

Dayal、Kiessling、Seshadri 和 Galindo-Legaria 陆续攻克了单层和多分支关联聚合。但直到 2010 年代中期，主流商业和开源优化器面对更刁钻的 SQL-99 查询还是经常束手无策：比如 `OR` 条件里嵌着关联标量子查询，或者多层 `EXISTS`、`ALL` 与外连接、`GROUP BY` 搅在一起。只要匹配不上预设的几十条启发式模板，优化器就只能退回 \(O(N \cdot M)\) 的嵌套循环。

慕尼黑工业大学的 Thomas Neumann 和 Alfons Kemper 团队用两篇姊妹论文，拿出一套完备的代数推演，给这场三十年的拉锯战画上了句号。

### Neumann & Kemper (BTW 2015)：Unnesting Arbitrary Queries——用依赖连接下推消除相关性 {#paper-19}

- **论文来源**：Thomas Neumann, Alfons Kemper, *Unnesting Arbitrary Queries*, BTW 2015 · [原始 PDF（共 20 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/unnesting-arbitrary-queries.pdf)（依赖连接下推流程见 `Figure 1` PDF p. 7；全套下推代数式见 PDF p. 8–9；等价类替换见 PDF p. 13–15）。

过去的优化器为什么总有解不开的子查询？因为它们都想把语法千奇百怪的子查询“往上提（Pull Up）”成普通连接。可只要子查询里面隔着聚合、外连接、集合差或者非等值 `OR`，谓词就卡住提不上来。Neumann 和 Kemper 干脆反着走。既然里面的东西往外提会被卡住，那就把外面的绑定参数抽出来做成去重小表，一路往下推（Push Down）穿过每个算子，直到叶节点再也没有自由变量。

顺着这个思路，HyPer 把所有关联求值统一写成同一个逻辑算子，叫做依赖连接（Dependent Join，记作 \(T_1 \bowtie_p^d T_2\)）。右边子树 \(T_2\) 里带着引用左侧属性集 \(A(T_1)\) 的自由变量 \(F(T_2)\)。优化器第一阶段还是先试轻量的简单谓词上提（Simple Unnesting）。要是还留着自由变量，就启动第二阶段通用去相关（Universal Unnesting），套用整篇论文的核心——域分解恒等式（PDF p. 6–7）：

$$T_1 \bowtie_p^d T_2 \;\equiv\; T_1 \bowtie_{p \land \big(T_1 =_{\text{IS}} A(D)\big)} \big(D \bowtie^d T_2\big), \qquad D := \Pi_{F(T_2) \cap A(T_1)}(T_1)$$

这个式子虽然短，里面的三处设计正好把前人踩过的坑全绕开了：

1. **局部域去重，不伤外层多重集**：投影算子 \(\Pi\) 只把 \(T_2\) 真正用到的外层列抽出来并去重，得到无重复绑定域（Duplicate-Free Domain）\(D\)。就算外层 \(T_1\) 因为前面的连接让同一个学生 ID 出现了 10 次，\(D\) 里也只留 1 份，\(T_2\) 对每个不同绑定只算一次。算完再连回原封不动的 \(T_1\)，10 条外层行的 Bag 重数丝毫未变。
2. **`NULL`-safe 的 `IS` 回接语义**：回接条件 \(T_1 =_{\text{IS}} A(D)\) 用的是 SQL 的 `IS NOT DISTINCT FROM` 语义。哪怕外层关联列本身就是 `NULL`，这个 `NULL` 绑定也能进 \(D\) 并准确接回外层行，不会像普通 `=` 那样把 `NULL = NULL` 判成 `UNKNOWN` 丢掉。
3. **可控的内存上界**：由于 \(|D| \le |T_1|\)，如果去相关后的顶层连接拿 \(T_1\) 做构建侧哈希连接，额外物化一份 \(D\) 顶多让这个连接的哈希内存翻一倍：

> "Note that, if the original nested join was T1 ⋈_d T2, then |D| ≤ |T1|. Thus, if (after decorrelating the subquery), the top-most join is a hash-join which stores T1 in a hash table, the memory consumption for that join is at most doubled by computing D." *(PDF p. 9)*

有了“\(D\) 无重复”这条硬保证，优化器就能按一张机械的代数表（PDF p. 8–9），把 \(D \bowtie^d \cdot\) 一层层压进 \(T_2\) 内部：

$$\begin{aligned}
D \bowtie^d \sigma_p(T_2) &\;\equiv\; \sigma_p(D \bowtie^d T_2) \\
D \bowtie^d \Pi_A(T_2) &\;\equiv\; \Pi_{A \cup A(D)}(D \bowtie^d T_2) \\
D \bowtie^d (T_a \bowtie_p T_b) &\;\equiv\; (D \bowtie^d T_a) \bowtie_{p \land \text{nat}(D)} (D \bowtie^d T_b) \quad \text{（若单支无关 } D\text{，仅推入相关支）} \\
D \bowtie^d (T_a \mathbin{\text{⟕}}_p T_b) &\;\equiv\; (D \bowtie^d T_a) \mathbin{\text{⟕}}_{p \land \text{nat}(D)} (D \bowtie^d T_b) \quad \text{（一旦 } T_b \text{ 或 } p \text{ 依赖 } D\text{，两侧必同推！）} \\
D \bowtie^d \Gamma_{A;\, a:f}(T) &\;\equiv\; \Gamma_{A \cup A(D);\, a:f}(D \bowtie^d T) \\
D \bowtie^d R &\;\equiv\; D \times R \quad \text{（基表 } F(R) = \emptyset\text{，消除 }\bowtie^d\text{！）}
\end{aligned}$$

这一组规则里最微妙的是外连接、半连接和反连接的不对称下推律。只要左外连接 \(T_a \mathbin{\text{⟕}}_p T_b\) 的补空侧 \(T_b\) 或谓词 \(p\) 依赖了 \(D\)，哪怕左支 \(T_a\) 自己一个外层变量都没引用，也不能只把 \(D\) 推给右支，必须左右两支同时复制 \(D\) 并按 \(D\) 自然匹配。

想一想就能明白原因：同一条 \(T_a\) 行在绑定 \(d_1\) 下可能配上 \(T_b\)，换到绑定 \(d_2\) 下可能配不上而要补空。只有先让左支乘上 \(D\)，给每个绑定备好各自的 \((t_a, d_i)\) 身份，外连接才能按绑定各自判断谁需要补空。全外连接则不管哪侧依赖都必须两侧复制 \(D\)。

至于分组聚合 \(\Gamma_{A; a:f}(T)\)，前面遇到过的无 `GROUP BY` 全局标量聚合（比如 `SELECT COUNT(*)`）在空输入上仍然得给每个 \(d \in D\) 留一行默认值（`0` 或 `NULL`）。落地时要么在前置 SQL 翻译层把它变成左外连接或单值连接，要么在分组前保留 \(D\) 的左外连接域，避免直接内连接把零计数绑定洗掉。

拿传统优化器最头疼的析取非等值查询 **`Query 2`**（PDF p. 15–16）验一下货：

```sql
SELECT s.name, e.course
FROM   students s, exams e
WHERE  s.id = e.sid
  AND  (s.major = 'CS' OR s.major = 'Games Eng')
  AND  e.grade >= (
      SELECT AVG(e2.grade) + 1
      FROM   exams e2
      WHERE  s.id = e2.sid
         OR  (e2.curriculum = s.major AND s.year > e2.date)
  );
```

内层 `WHERE` 用 `OR` 把等值 `s.id = e2.sid` 和范围条件 `s.year > e2.date` 拧在了一起。既没法按 `sid` 单独预分组，也没法靠等值等价类消掉 \(D\)。HyPer 的做法很干脆：从过滤后的 `students ⋈ exams` 抽出三元去重域 \(D(\text{id}, \text{major}, \text{year})\)，推过标量聚合 \(\Gamma\) 直抵 `exams e2`，变成复合析取连接 \(D \bowtie_{\text{id}=\text{sid} \lor (\dots)} e_2\)，按 \((d.\text{id}, d.\text{major}, d.\text{year})\) 分组求均值，最后用 `IS` 语义接回外层。

过滤完 CS 和游戏工程专业的学生后，\(|D|\) 非常小。PostgreSQL 9.1 跑这条查询花了 `12,099 ms`，SQL Server 2014 同样无法去相关；HyPer 只花了 **`42 ms`**（关掉去相关需要 `408 ms`）：

> "Query 2 is more difficult to unnest, and we are not aware of any system besides our HyPer system that is able to unnest it. HyPer can execute that query in 42ms (408ms without unnesting)." *(PDF p. 16)*

反过来，绝大多数常见查询其实是纯等值关联（比如把上面 `OR` 分支拿掉，只留 `WHERE s.id = e2.sid`）。这时推到底层的 \(D \times \text{exams}\) 紧挨着 \(\sigma_{\text{sid} = d.\text{id}}\)，`exams` 自己的 `sid` 列本来就带着绑定值，再专门物化一张 \(D\) 去做连接就显得多余。

论文 `Section 4` 于是补了基于等价类（Equivalence Classes）的域替换（Substitution）优化。只要子树 \(T\) 里有与 \(A(D)\) 同属等值等价类的属性集 \(B \subseteq A(T)\)，就能用映射算子 \(\chi_{A(D):B}(T)\) 零连接代价顶替 \(D \bowtie^d T\)（可空列保留 `IS NOT NULL` 过滤）。

不过这是一个子集包含关系 \(D \bowtie^d T \subseteq \chi_{A(D):B}(T)\)，而不是无条件等价。省掉 \(D\) 意味着放弃了拿外层小集合 \(D\) 提前过滤大内表 \(T\) 的半连接剪枝效应，多算出的无关组得等到顶层回接 \(T_1\) 时再滤掉。HyPer 把这个选择交给代价模型：外层筛得很严、\(|D|\) 很小时保留 \(D\) 提前剪枝；\(|D|\) 几乎覆盖全表时果断替换省下物化开销。在 TPC-H SF=1 标准测试里，`Q4` 从关掉去相关的 `157,616 ms` 降到了 **`7 ms`**，`Q17` 从 `4,664 ms` 降到了 **`9 ms`**。

### Neumann, Leis & Kemper (BTW 2017)：The Complete Story of Joins (in HyPer)——全谱系连接算子与工程实现 {#paper-18}

- **论文来源**：Thomas Neumann, Viktor Leis, Alfons Kemper, *The Complete Story of Joins (in HyPer)*, BTW 2017 · [原始 PDF（共 20 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/the-complete-story-of-joins.pdf)（完整编译流水线见 `Fig. 1` PDF p. 2；外连接与标记哈希表布局见 `Fig. 2` PDF p. 11–12；TPC-H/TPC-DS 算子矩阵见 `Table 1` PDF p. 17）。

2015 年的论文解决了“拿到依赖连接 \(\bowtie^d\) 之后怎么消掉它”，但要把任意一条合法 SQL 滴水不漏地先翻成那棵初始代数树，再重排并物理执行，还缺最后一块拼图。

早期 PostgreSQL 的 `SubPlan` 等系统不敢把所有子查询全翻成关系代数，原因很实际。一旦子查询落在 `SELECT` 列表、`CASE WHEN`、`OR` 或 `NOT IN` 里，传统 `Inner`、`Outer`、`Semi`、`Anti` 四个连接根本装不下这些边界语义。系统只好退回表达式求值器和查询执行器互相调用的互递归（Mutual Recursion）老路。在 TPC-H SF=1 上跑一条简单的 `SELECT p_name, (SELECT l_orderkey FROM lineitem WHERE l_partkey = p_partkey ...)`，结果差距悬殊。PostgreSQL 对 20 万行 `part` 逐行扫 600 万行 `lineitem`，跑了 **`26` 小时**；打通全关系代数管线的 HyPer 单线程只用了 **`17 ms`**（PDF p. 18）：

> "The disadvantage of this simple, non-relational approach is that it makes many important optimizations nearly impossible. In effect, it pre-determines the execution plan of common query patterns to nested-loop-style execution with O(n^2) runtime. We argue that the well-known inner, outer, and semi joins are not enough." *(PDF p. 1)*

为了把互递归清出执行引擎，这篇文章亮出了 HyPer 从 AST 降级、去相关、超图重排到哈希物理实现的整套图纸。最关键的一步，是补齐两个专门兜住 SQL 边界语义的连接算子：

1. **单值连接 `Single Join`**：专门守卫标量子查询的“0 行取 `NULL`、1 行取值、2 行及以上必须报错”铁律，哪怕这两行的值一模一样也得报错。普通左外连接不会报错，Dayal 的函数依赖检测又会放过重复同值行。HyPer 的 `Left Single Hash Join`（`Listing 5`，PDF p. 13）给左侧构建表每条记录旁挂了 1 字节匹配标志：探测侧第一次命中时置标志并输出，第二次命中同一左表元组就当场抛异常中止查询，扫完后把没置标志的条目补 `NULL`。只有当优化器借主键约束或无 `GROUP BY` 全局聚合静态证明“每次最多产出 1 行”时，才会把 `Single Join` 降级成常规 `Left Outer Join`。
2. **标记连接 `Mark Join`**：专门应对不能提前删行的上下文，比如 `WHERE EXISTS(...) OR p.Sabbatical = true`，或者直接写在投影里的 `SELECT x = ANY(SELECT y FROM S)`。如果在算 `EXISTS` 时直接上 `Semi Join`，休假中但没开课的教授会被提前滤掉，压根走不到 `OR` 的右分支。`Mark Join` 选择完整保留左表每一行，只在行尾加一列三值布尔标记 `marker ∈ {TRUE, FALSE, UNKNOWN}`。等到后续谓词下推证明 `marker` 处在顶层合取（Conjunctive）上下文、且上层不关心 `UNKNOWN` 时，优化器才把它特化成轻量的 `Semi` 或 `Anti Semi Join`。

论文 `Listing 6`（PDF p. 14–15）里的 `Left Mark Hash Join`，是处理 SQL 三值逻辑和混合类型转换的绝佳样本。以 `R.x = ANY(SELECT S.y FROM S)` 为例（设 `R.x` 是 `numeric(6,3)`、`S.y` 是 `integer`，公共比较类型收敛到范围更紧的 `integer`），构建、探测和收尾三阶段的标记流转都在下面这张表里：

| 左表键值 `R.x` 类型 | 构建期分流桶与初标 | 右表 `S = ∅`（`!hadElements`） | 右表 `S = {4}`（无 `NULL`） | 右表 `S = {4, NULL}`（`hadNull`） |
| :--- | :--- | :--- | :--- | :--- |
| **`4.000`**（可无损转 `4` 且命中） | 主哈希表 `H`，初标 `FALSE` | 收尾保持 **`FALSE`** | 探测置 **`TRUE`** | 探测置 **`TRUE`**（`TRUE` 不被覆盖） |
| **`5.000`**（可无损转 `5` 但未中） | 主哈希表 `H`，初标 `FALSE` | 收尾保持 **`FALSE`** | 保持 **`FALSE`** | 收尾由 `FALSE` 升为 **`UNKNOWN`** |
| **`3.001`**（非空但不可转整数） | 溢出表 `H[extra]`，初标 `FALSE` | 收尾保持 **`FALSE`** | 保持 **`FALSE`** | 收尾由 `FALSE` 升为 **`UNKNOWN`** |
| **`NULL`**（左键自身为空） | 空值桶 `H[null]`，初标 `UNKNOWN` | 收尾强刷为 **`FALSE`**！ | 保持 **`UNKNOWN`** | 保持 **`UNKNOWN`** |

对照这张状态表，SQL 里最容易写错的两条边角语义一下子就很清楚：
- 空集优先于 `NULL`：哪怕左键是 `NULL`，`NULL = ANY(∅)` 按定义也必须产出 `FALSE`，所以 `!hadElements` 分支专门把 `H[null]` 从 `UNKNOWN` 刷回 `FALSE`。
- 不可转精度值不能直接扔掉：`3.001` 固然不可能等于任何整数 `S.y`，但只要 `S` 里混了一行 `NULL`，`3.001 = 4 OR 3.001 = NULL` 的结果就是 `FALSE OR UNKNOWN = UNKNOWN`。所以 `H[extra]` 必须单拎出来存着，等 `hadNull` 为真时一起升成 `UNKNOWN`。

落实到代码上，收尾判断不过短短几行：

```text
// Left Mark Hash Join 收尾两行核心逻辑（对应论文 Listing 6）
if (!hadElements)
    for (auto& entry : H_null) entry.marker = FALSE;
if (hadNull)
    for (auto& entry : H_main_and_extra)
        if (entry.marker == FALSE) entry.marker = UNKNOWN;
```

到了连接重排与物理执行层，HyPer 用基于超图的动态规划算法 `DPhyp`（PDF p. 9）在无叉积的连通子图上枚举顺序，同时严守非内连接的超边顺序约束。并且它给几乎所有连接都配齐了对称的 `Left` / `Right` 物理变体（约定左构建、右探测），就算逻辑上的保留侧不能互换，优化器照样能翻物理方向，把小表塞进哈希表。

多线程跑 `Semi Join` 时还有个常见竞态：两个探测线程可能同时撞上同一条构建侧元组 `r`，不加防重就会发出两份结果。HyPer 直接用一条无锁原子 CAS 指令去抢 `marker` 的首次置位权：

> "If the semi join is executed multi-threaded, only one thread must be allowed to emit a particular r value. The easiest way to achieve this is to update the marker using atomic instructions." *(PDF p. 13)*

遇到没法走等值哈希的任意不等式外连接或标记连接，HyPer 会退回分块嵌套循环（Blockwise Nested Loop，`Section 5.8`）。它用区间压缩（Interval Compression）跨块紧凑记录右表数百万行的已匹配位图。论文 `Table 1`（PDF p. 17）统计了 TPC-H 和 TPC-DS 全部查询在优化前后的算子存活情况：

| 基准测试集 | 初始翻译生成的连接类型 | 经去相关、谓词下推与特化后最终存活的连接类型 |
| :--- | :--- | :--- |
| **TPC-H（22 条查询）** | `Inner`、`Left Outer`、`Single`、`Left Mark` | `Inner`、`Left/Right Outer`、`Left/Right Semi`、`Left/Right Anti Semi`、`Group Join`（`Single` 与 `Mark` 100% 被消解特化！） |
| **TPC-DS（99 条查询）** | `Inner`、`Left/Full Outer`、`Single`、`Left Mark` | `Inner`、`Left/Right/Full Outer`、`Single`、`Left/Right Mark`、`Left/Right Semi`、`Left Anti Semi`、`Group Join` |

看最后一行就够有说服力了：TPC-DS 跑完所有优化规则之后，计划树里依然留着 `Single Join` 和 `Left/Right Mark Join`。这套全谱系连接家族并不是学院派的装饰，而是现代 SQL 引擎实打实的完备底座。

---

## 横向对比：从特定模式修补到通用代数解耦的演进全景

把这七篇横跨三十三年的文献排在同一张坐标系里，就能看清查询优化器是怎么一步步把“过程式嵌套循环加一堆特判”驯化成“声明式集合代数加静态图约束”的：

| 论文与年份 | 核心代数 / 元数据抽象 | 覆盖的连接与嵌套范围 | 空集（`COUNT=0`）与 `NULL` 三值保障 | 连接顺序搜索自由度 | 物理执行与工程边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **[#04](#paper-04) Rosenthal & Reiner (1984)** | 带标签空值 `#R`、`Aug`、`Sel(P/#S)`、`Omit`、`Unif` | 单/双侧外连接、视图展开、无相关子查询 | 严格区分 `#S-monotonicity`（支配保持）与 `Null Rejection`（外连接转内连接） | 展平为多路笛卡尔积后复用既有结合次序枚举，再按交换条件反展平 | 集合语义推导；删冗余外连接表可能改变 Bag 重复数 |
| **[#05](#paper-05) Rao et al. / IBM EELs (2000)** | 静态扩展资格列表 `EEL(p)` + 提升外连接、`Null`、`BM` | 内连接、单侧外连接、反连接（Antijoin）及复杂 `ON` 谓词 | 依托 `Null-Intolerant` 前提简化；补偿路径用 `TID` 与包含偏序清除伪行 | 无补偿阶段 \(O(1)\) 次树遍历生成静态 `EEL` 接入常规 DP；支持跨层延迟 `BM` 补偿 | 反连接仅支持无补偿重排，反连接补偿与通用全外连接留作后续 |
| **[#15](#paper-15) Dayal *Of Nests and Trees* (1987)** | `Delta-Project`、`G-Join`（保留集 \(X\)）、`G-Agg`（含布尔量词） | 关联 `IN`、`EXISTS`/`NOT EXISTS`、标量聚合与混合量词 | 非对称左外连接保留空匹配外层 `TID`，`COUNT(内层非空键)` 精准还原 `0` | 无跨层边（Straddling Edge）合法生成树 + 提前/延迟聚合双向重写 | 利用外层键聚集属性实现连接—聚合—过滤单遍流水线；`Test-FD` 漏检同值多行 |
| **[#16](#paper-16) Lohman et al. / R\* (1984)** | `EAO` / `EAA` 时机分类、自然站点、`??` 待定站点、`INIT'` | 跨站点多层嵌套谓词（含祖先跨层关联与 `IN` 转 `EXISTS`） | 保留逐行/逐 `OPEN` 嵌套求值语义，`IN` 转 `EXISTS` 显式加 `IS NOT NULL` | 自底向上携带站点候选，枚举 `A1`/`A2`/`A3` 应用站点与传输方向 | 综合建模 CPU、I/O、消息数与字节数；多站点嵌套下候选计划数呈指数膨胀 |
| **[#17](#paper-17) Kiessling (1984)** | 嵌套迭代参考语义复审、QUEL `BY-list` 预留外层键域 `TEMP1` | `type-JA` 关联聚合及跨层双 `COUNT` 嵌套查询 | 证伪内键预分组与最外层补零补丁；要求外层键域先初始化 `COUNT=0` | 揭示局部投影替换（`BY-list` 优化）会切断跨层关联纽带 | 确立“连接内表时外层键去重、回接时恢复外层重数、保留内表真实重复”三原则 |
| **[#19](#paper-19) Neumann & Kemper (2015)** | 依赖连接 \(\bowtie^d\)、去重绑定域 \(D\) 下推、等价类映射 \(\chi\) | **任意嵌套位置与任意复杂度的关联 SQL 查询** | 回接采用 `NULL`-safe `IS` 语义；可空 `ALL` 与空全局聚合需保留外层域语义 | 彻底消除 \(\bowtie^d\) 退化为纯常规代数树，解锁完整选择下推与连接重排 | \(|D| \le |T_1|\) 限制哈希内存最多翻倍；是否用等价类消去 \(D\) 由代价模型权衡剪枝收益 |
| **[#18](#paper-18) Neumann, Leis & Kemper (2017)** | `Single Join`、`Mark Join`、`Left`/`Right` 变体、`DPhyp` | 投影/析取/`WHERE`/`FROM` 全子句任意子查询与全连接族 | `Single` 严格执行 0 行 `NULL`/多行抛错；`Mark` 用 `H[null]`/`H[extra]` 维护完整三值逻辑 | `DPhyp` 带超图顺序约束枚举连通分量，左右变体自由切换哈希构建侧 | 消除互递归 \(O(n^2)\) 灾难；多线程 `Semi` 靠原子 CAS 防重，非等值回退区间压缩块循环 |

今天翻开 DuckDB、Umbra 或 CedarDB 的优化器源码，几乎处处都能看到这条演进主线的影子。解析器刚吐出逻辑计划，就会照着 `#18` 的规则，把标量子查询和量化子查询翻译成带 `Dependent Join` 的 `Single Join` 与 `Mark Join`。

紧接着，去相关器跑一遍 `#19` 的通用域分解下推来消去相关性，同时沿用 `#15` 和 `#17` 的教训守住空分组零计数和 `NULL`-safe 绑定。最后，干净的扁平连接图交给融合了 `#05` 冲突规则的超图枚举器 `DPhyp`，挑出合适的物理哈希连接方向。三十多年里看似千头万绪的边角 Bug，归根结底守的都是同一组基本公理：元组身份、空集默认值，以及三值支配关系。

---

## 参考文献与阅读基线

本篇精读的所有论文均对齐开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`），文中引用的页码均为对应文件内的 PDF 物理页码：

1. `#04`：Arnon Rosenthal, David Reiner. *Extending the Algebraic Framework of Query Processing to Handle Outerjoins*. VLDB 1984, pp. 334–343. [PDF (10 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/join-order/extending-the-algebraic-framework-of-query-processing-to-handle-outerjoins.pdf)
2. `#05`：Jun Rao, Bruce Lindsay, Guy Lohman, Hamid Pirahesh, David Simmen. *Using EELs, a Practical Approach to Outerjoin and Antijoin Reordering*. IBM Research Report RJ 10203, 2000 (ICDE 2001). [PDF (18 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/join-order/using-eels%2C-a-practical-approach-to-outerjoin-and-antijoin-reordering.pdf)
3. `#15`：Umeshwar Dayal. *Of Nests and Trees: A Unified Approach to Processing Queries That Contain Nested Subqueries, Aggregates, and Quantifiers*. VLDB 1987, pp. 197–208. [PDF (12 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/a-unitied-approach-to-processing-queries-that-contain-nested-subqueries%2C-aggregates%2C-and-quantifiers.pdf)
4. `#16`：Guy M. Lohman, Dean Daniels, Laura M. Haas, Ruth Kistler, Patricia G. Selinger. *Optimization of Nested Queries in a Distributed Relational Database*. VLDB 1984, pp. 403–415. [PDF (13 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/optimization-of-nested-queries-in-a-distributed-relational-database.pdf)
5. `#17`：Werner Kiessling. *SQL-Like and Quel-Like Correlation Queries with Aggregates Revisited*. Memorandum No. UCB/ERL 84/75, UC Berkeley, 1984. [PDF (17 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/sql-like-and-quel-like-correlation-queries-with-aggregates-revisited.pdf)
6. `#19`：Thomas Neumann, Alfons Kemper. *Unnesting Arbitrary Queries*. BTW 2015, pp. 383–402. [PDF (20 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/unnesting-arbitrary-queries.pdf)
7. `#18`：Thomas Neumann, Viktor Leis, Alfons Kemper. *The Complete Story of Joins (in HyPer)*. BTW 2017, pp. 31–50. [PDF (20 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/nested-query/the-complete-story-of-joins.pdf)
