---
title: "从关系模型到数据库内核架构：Codd、INGRES、SEQUEL、Postgres 与现代 DBMS 全局解剖"
date: 2026-10-22T12:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-relational-model-and-architecture"
description: "从导航式物理指针耦合的工程困境出发，串联 Codd 1970 关系模型与 RM/T 语义扩展、INGRES QUEL 与 SEQUEL 查询语言分野、C. J. Date 对 SQL 多重集与三值逻辑的等价性批判、Postgres 可扩展内核复盘，直至现代关系数据库进程、执行、缓冲与 ARIES WAL 全局架构边界。"
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "关系模型", "SQL", "数据库架构"]
series: ["数据库经典论文精读"]
---

> 本系列第 1/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [下一篇：查询优化器演进]({{< relref "2026-10-22-db-papers-cascades-properties-and-cost.md" >}})

如果要搭一套让上百个业务程序共享读写的持久化数据系统，最直觉的做法是什么？1960 年代的层次型数据库（如 IBM IMS）和网状数据库（CODASYL DBTG）给出的答案很机械。它们把业务实体存成磁盘上的定长记录，再用物理块地址或双向链表指针，把“部门 -> 员工 -> 项目”串成树和网。只要顺着预埋的指针链往下跳，单次查找确实很快。

可业务需求不会永远停在原地。设想系统原本按“供应商 -> 零件”建了一棵指针树，后来采购部门新增了高频需求，要求按零件反查所有合格供应商。管理员不得不重排底层聚簇顺序、拆分溢出页或调整辅助索引链。物理布局一动，那些在循环里写死了 `GET NEXT WITHIN PARENT` 导航路径的业务程序就会成片失效，只能跟着一起重写。

应用逻辑被迫替物理存储布局买单，这正是 E. F. Codd 在 1970 年提出关系模型时要解开的死结。他的药方是用数学上的集合关系（Set Relation）切断物理指针：用户只声明“我要满足什么条件的数据”，至于底层走索引、扫堆表还是做哈希连接，全交给数据库自己决定。

不过，把纸面上干净的一阶谓词逻辑做成工业级数据库，接下来的半个世纪其实打了两场硬仗。一场打在查询语言层：为了省掉中间结果频繁排序去重的成本，也为了表达现实中的缺失数据，商业化的 SQL 引入了允许重复行的多重集（Bag）和三值逻辑（Three-Valued Logic, 3VL）`NULL`。这两个实用补丁直接撞碎了不少经典代数恒等式。另一场打在内核层：应用程序交出导航控制权后，数据库自己得扛起并发调度、查询重写、零拷贝缓冲管理、锁与闩锁分层，以及断电后跨页不变量的原子恢复。

在翻开这一篇的七篇奠基文献之前，不妨先在白板上写两个只有两行数据的 SQL 反例。亲眼看一遍多重集和三值逻辑怎么在毫不起眼的地方让等价改写翻车，后面再读 Codd 和 Date 的争论，会更有体感。

---

## 白板推演：两行数据如何击穿代数恒等式

假设有一张极简的两行两列表 `T(x, y) = {(1, NULL), (NULL, 2)}`。按中学算术和普通集合运算的直觉，和的求和等于求和的和，平均值等于总和除以行数。可把下面这条查询放进任何遵循标准 SQL 的引擎里跑一遍，结果会很意外：

```sql
SELECT SUM(x + y) AS sum_expr,
       SUM(x) + SUM(y) AS expr_sum,
       AVG(x) AS avg_col,
       SUM(x) * 1.0 / COUNT(*) AS sum_div_cnt
FROM T;
```

逐行算一算就能看明白。第一行算 `1 + NULL` 得 `NULL`，第二行算 `NULL + 2` 还是 `NULL`；`SUM` 会自动跳过所有空输入，面对全空输入最终吐出 `NULL`。可右边分开求时，`SUM(x)` 跳过第二行算出 `1`，`SUM(y)` 跳过第一行算出 `2`，加起来是 `3`。仅仅两行数据，`SUM(x + y)` 和 `SUM(x) + SUM(y)` 就分道扬镳了。同理，`AVG(x)` 只按非空行计数算出 `1 / 1 = 1.0`，而 `SUM(x) / COUNT(*)` 把含空值的第二行也算进分母，得出 `1.0 / 2 = 0.5`。

再看优化器里更隐蔽的子查询改写。假设外表行满足 `x = 5`，内表 `S(y) = {(2), (NULL)}`。业务写了一句全称比较 `WHERE 5 > ALL (SELECT y FROM S)`，新手写优化器规则时，很容易顺手套用德摩根定律（De Morgan's Law），把“大于所有元素”改成“不存在不大于的元素”：

```sql
-- 原查询：5 > ALL ({2, NULL})
SELECT 1 WHERE 5 > ALL (SELECT y FROM S);

-- 朴素德摩根改写：NOT EXISTS (... WHERE NOT (5 > y))
SELECT 1 WHERE NOT EXISTS (
    SELECT 1 FROM S WHERE NOT (5 > y)
);
```

两边的真值一核对就露馅了。在原查询里，`5 > 2` 是 `TRUE`，`5 > NULL` 是 `UNKNOWN`，两者合取 `TRUE AND UNKNOWN` 得 `UNKNOWN`；顶层 `WHERE` 只放行 `TRUE`，所以返回 0 行。再看改写后的子查询：第一行 `NOT (5 > 2)` 是 `FALSE`，被内层 `WHERE` 滤掉；第二行 `5 > NULL` 是 `UNKNOWN`，在三值逻辑里 `NOT UNKNOWN` 依然是 `UNKNOWN`，同样被内层 `WHERE` 静默丢弃。结果内层子查询吐出一个空集，外层 `NOT EXISTS (∅)` 判定为 `TRUE`，凭空多出了 1 行错误结果。

为什么 Codd 最初的数学模型完全不吃这套亏？QUEL 和早期 SEQUEL 又是怎么一步步演化出今天这套语义的？Postgres 与现代 DBMS 内核又是如何把声明式查询稳稳落到磁盘扇区和内存槽位上的？下面顺着历史的因果链条，把这七篇论文逐一拆开看。

---

## 关系公理与语义边界：从 Codd 集合解耦到 RM/T 实体身份

从物理指针迷宫走到声明式查询，第一步得在数学上划清界线：哪些信息属于用户依赖的逻辑契约，哪些细节属于系统随时能换掉的物理外衣。下图串起了从导航指针耦合、Codd 集合关系、QUEL 与 SEQUEL 分野，一直到 SQL 多重集与三值逻辑陷阱的演化脉络。

![从导航指针到 SQL 多重集与三值逻辑陷阱的演进脉络](/images/diagrams/paper-rel-model-to-sql-traps.svg)

### Codd (CACM 1970)：用关系集合切断物理指针依赖 {#paper-41}

- **论文来源**：E. F. Codd, *A Relational Model of Data for Large Shared Data Banks*, Communications of the ACM 13(6), June 1970, pp. 377–387 · [原始 PDF（共 11 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/a-relational-model-of-data-for-large-shared-data-banks.pdf)（核心图示见 PDF p. 3 `FIG. 1–2` 的度与重复域角色关系，以及 PDF p. 7 `FIG. 5–7` 的广义连接与自然连接对比）。

Codd 在论文一开头（PDF p. 1–3）就把靶子立得很清楚。大型共享数据库只要持续增长，底层存储表示就必然重排。想把应用程序护住，必须切断三类最致命的物理耦合：排序依赖（Ordering Dependence）、索引依赖（Indexing Dependence）与访问路径依赖（Access Path Dependence）。如果一个包含 \(n\) 个部分的关系在磁盘上按某条树路径存放，业务代码一旦绑死这条路径，面对其余 \(n! - 1\) 种查询方向就会动弹不得。

为了拿掉位置和指针依赖，Codd 分两层定义了“关系”（PDF p. 3–4）。在纯数学形式层，\(n\) 元关系是笛卡尔积 \(S_1 \times S_2 \times \dots \times S_n\) 的子集，此时域的排列位置仍有意义。到了面向用户的数据子语言层，同一个域可能在关系里出现多次，比如零件装配表 `component` 同时包含两个 `part` 域（见 `FIG. 2`）。单靠域名区分不开，必须引入角色名（Role Name，如 `sub.part`、`super.part`）来唯一标识每一列。

经过命名化之后，二维数组表示遵守严格的集合不变量：每行是一个 \(n\) 元组，行次序没有意义，所有行互不相同，列次序也无关紧要。读原文时还要留心一处早期用词差异。Codd 在第 4 页允许一张关系拥有多个“无冗余主键（nonredundant primary keys）”，对应的其实就是今天所说的候选键（Candidate Keys），后来才演化成从中选出唯一主键。

另一个常被后人记混的概念是范式化。1970 年原文里的 Normalization（PDF p. 5）解决的还不是后来基于函数依赖的 3NF/BCNF，而是消除嵌套表。早期系统常把 `jobhistory` 表直接嵌进员工记录里，在履历里再嵌一层 `salaryhistory` 表，这种取值本身又是关系的列称为非简单域（Nonsimple Domain）。Codd 给出的展平算法很干脆：自顶向下把父关系的主键下推复制到子关系里，把树状嵌套拍平为清一色只含原子标量的二维表。前提是非简单域构成有向树森林，且任何主键自身不能包含非简单域。

至于逻辑语义和物理实现的关系，Codd 留下了两句很清醒的判断：逻辑访问必须对称，但物理性能天然不对称；而且投影算子从定义上就自带去重义务。

> "Naturally, symmetry in performance is not to be expected." *(PDF p. 6)*

> "Suppose now we select certain columns of a relation (striking out the others) and then remove from the resulting array any duplication in the rows. The final array represents a relation which is said to be a projection of the given relation." *(PDF p. 7)*

整篇论文最耐细读的，是第 7–9 页对连接（Join）、复合（Composition）和连接陷阱（Connection Trap）的讨论。在 Codd 1970 的定义里，广义的“连接”指的是任何能无损还原原关系投影的三元关系 \(U\)（即 \(\pi_{12}(U) = R\) 且 \(\pi_{23}(U) = S\)）。

这样的 \(U\) 往往不止一个。把原文 `FIG. 5–7`（PDF p. 7）的元组直接摆出来核对，一眼就能看明白：

| 输入关系 \(R(\text{supplier}, \text{part})\) | 输入关系 \(S(\text{part}, \text{project})\) | 自然连接 \(R * S\)（`FIG. 6`，共 5 行） | 另一保投影连接 \(U\)（`FIG. 7`，仅 3 行） |
| :--- | :--- | :--- | :--- |
| `(1, 1)` | `(1, 1)` | `(1, 1, 1)` | `(1, 1, 2)` |
| `(2, 1)` | `(1, 2)` | `(1, 1, 2)` | `(2, 1, 1)` |
| `(2, 2)` | `(2, 1)` | `(2, 1, 1)` | `(2, 2, 1)` |
| — | — | `(2, 1, 2)` | — |
| — | — | `(2, 2, 1)` | — |

核对右边两列：不管是 5 行的自然连接 \(R * S\)，还是只有 3 行的 \(U\)，抹掉第三列去重后都恰好等于 `{(1,1), (2,1), (2,2)}` = \(R\)，抹掉第一列去重后也都恰好等于 `{(1,1), (1,2), (2,1)}` = \(S\)。自然连接只是所有保投影连接里做笛卡尔全配对的最大元；只有当连接键不重复（点对点映射）时，候选连接才是唯一的。

顺着这个事实往下推，就会踩进著名的连接陷阱（Connection Trap）。把 \(R\)（供应商生产某零件）和 \(S\)（项目需要某零件）做复合——连接后再抹去中间的 `part` 列——结果里会出现 `(supplier=1, project=1)`。业务方很容易误以为“供应商 1 给项目 1 供了货”。可对照右边的真实三元关系 \(U\)，供应商 1 的 1 号零件其实只供给了项目 2，项目 1 用的 1 号零件来自供应商 2。

这划出了一条很硬的建模底线。原文把在所有时刻（independent of time）都能由其他关系无损推导出的目标关系称为强冗余（O-redundancy，PDF p. 9–10）。除非满足强冗余，否则别轻易把独立的三元业务事实拆成两张二元表再去拼。文章最后（PDF p. 10–11）把数据库一致性（Consistency）定义为瞬时快照集合 \(V\) 是否满足声明式约束集 \(Z\)，至于何时检查、违例怎么处理，则留给了后来的事务引擎。

### Codd (TODS 1979)：RM/T 系统代理键、语义图与元代数 {#paper-42}

- **论文来源**：E. F. Codd, *Extending the Database Relational Model to Capture More Meaning*, ACM Transactions on Database Systems 4(4), Dec 1979, pp. 397–434 · [原始 PDF（共 38 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/extending-the-database-relational-model-to-capture-more-meaning.pdf)（三值逻辑真值表见 PDF p. 3；特征实体层次结构见 PDF p. 19 `Fig. 3`）。

1970 年的基础关系模型把世界拍平为原子值表格（Atomic Semantics），简洁归简洁，真放到企业里很快暴露出两个痛点。一是用自然业务属性（比如零件号、员工工号）当主键非常脆弱，公司一重组改编号，所有引用它的子表外键全得级联重写；更麻烦的是新员工刚入职还没分到工号，连主键本身都写不进去。

与此同时，1970 年代末冒出了一批语义数据模型（比如 Chen 的实体—联系图），框线画得很丰富，却把关系模型最值钱的闭合代数运算弄丢了。Codd 在 RM/T 论文开篇直接点出了这个失衡：

> "In recent papers on semantic data modeling there is a strong emphasis on structural aspects, sometimes to the detriment of manipulative aspects. Structure without corresponding operators or inferencing techniques is rather like anatomy without physiology." *(PDF p. 2)*

为了给语义结构补齐“代数生理学”，RM/T 先把实体身份和业务键剥离开来，引入全库唯一、由系统生成且永久不可修改的代理键（Surrogate，取自专用 `E-domain`，PDF p. 14–15）。用户既看不见也改不了代理键的内部比特；要是事后发现两条记录其实指向同一个人，系统就靠专门的 `coalesce` 操作把两个代理键合并，全局引用自动归一。每种实体配一张一元表 `E-relation`，只存当前存活实体的代理键，充当存在性总闸门；实体的具体属性则放进按代理键关联的 `P-relations` 中。

在此基础上，RM/T 用一套本身也是标准关系的目录图（Catalog Graph）来刻画分子级语义（Molecular Semantics，PDF p. 18–27）。拿原文 `Fig. 3`（PDF p. 19）的“员工 -> 工作履历 -> 调薪明细”三级特征层次来说，底层不再拿业务工号做外键，而是全靠系统代理键 `e#` 串起存在依赖：

```text
/* 1. 一元存在总闸门（E-relations）：声明当前存活的实体代理键 */
EMP_E(emp¢)          = { α1, α2 }
JOBHIST_E(jh¢)       = { β1, β2 }
SALHIST_E(sh¢)       = { γ1 }

/* 2. 属性表与上下级特征绑定（P-relations & Characteristic Ties） */
EMP_PROP(emp¢, serial#, name)      = { (α1, 'E009', 'Alice'), (α2, ω_null, 'Bob') }  -- Bob 尚无工号仍可入库！
JOBHIST_PROP(jh¢, emp¢, jobdate)   = { (β1, α1, '1976-03'), (β2, α1, '1978-09') }
SALHIST_PROP(sh¢, jh¢, salary)     = { (γ1, β2, 24000) }

/* 3. 目录图元数据表 CG(sub, sup)：供内核自动实施级联存在检查 */
CG = { ('JOBHIST', 'EMP'), ('SALHIST', 'JOBHIST') }
```

看清这套拆法的好处：新员工 `Bob` 入职当天哪怕工号还是未知空值 \(\omega\)，系统早就给他分好了永恒代理键 `α2`。日后 `Alice` 的工号从 `'E009'` 改成 `'E900'`，只需改 `EMP_PROP` 里一个单元格，`JOBHIST_PROP` 和 `SALHIST_PROP` 里的引用动都不用动。而只要 `α1` 从 `EMP_E` 中删掉，内核顺着目录表 `CG` 就能自动级联清理 `β1, β2` 以及下属的 `γ1`。

除了特征依赖，RM/T 还顺手区分了另外几类语义图关系。关联实体（Associative Entities，目录表 `AG`）把多方参与的联系（如采购合同）升格成拥有独立代理键的一等实体。它允许部分参与方暂取空代理 `E-null`，删掉下属参与方也不强制销毁合同本身。

在分类体系上，RM/T 专门把继承和集合成员拆开。`UGI`（无条件 IS-A 子类继承，构成有向无环偏序图）和 `AGI`（互斥分支泛化）管子类继承。`KG` 单独管“船队包含某艘船”这种不继承属性的集合成员（Cover Membership）关系，避免把 `member-of` 和 `subtype-of` 搅在一起。另外还配了 `US`/`AS`/`UP`/`AP` 四张图关系，用来表达事件流的前驱与后继顺序。

更有意思的是元代数部分。为了让查询能跨未知表名做元编程和图遍历，RM/T 把关系名本身也放进了 `RN-domain`。它定义了名字与关系互转的元算子，包括 `NOTE`、`TAG`、`DENOTE`、`APPLY`，以及要求二元运算满足交换律和结合律的归约算子 `COMPRESS`（PDF p. 29–30）。同时论文还设计了有向图传递闭包算子（`OPEN`、`CLOSE`、`STEP`，PDF p. 30–31），以及适配三值空值的 `TRUE DIVISION` 和 `MAYBE DIVISION`。此外还有异构并集 `OUTER UNION`，它先给缺列的关系补空再求并，和外连接不是一回事（PDF p. 10–11）。论文尾声（PDF p. 36）总结了数据模型的“四重人格”：

> "A data model that is to act as (1) a conceptual framework for defining a wide class of formatted databases and (2) a mediator between stored representations and user views should probably have at least four personalities; a tabular personality (e.g., the extensions of relations in the relational model), a set-theoretic personality (e.g., the relational algebra), an inferential string-formula personality (e.g., predicate logic in modern notation), and a graph-theoretic personality (e.g., labeled, directed hypergraphs for relations)." *(PDF p. 36)*

今天主流 RDBMS 里的 `IDENTITY`、系统隐藏 `ROWID`、级联外键、表继承以及递归 `WITH RECURSIVE` 图查询，几乎都能在这篇 1979 年的 38 页蓝图里找到原型。

---

## 查询语言的工程分野：QUEL、SEQUEL 与 SQL 正交性批判

数学标尺立好了，但业务工程师不可能天天手写希腊字母 \(\pi\)、\(\sigma\) 和存在量词 \(\exists\)。1970 年代中期，伯克利的 INGRES 团队和 IBM 圣何塞实验室几乎同时拿出了两份风格迥异的答卷：QUEL 和 SEQUEL。十年后，由 SEQUEL 演化而来的 SQL 占领市场时，C. J. Date 写下了一篇 47 页的系统批判，提前四十年把优化器工程师每天要填的语义坑指了个遍。

### Held, Stonebraker & Wong (NCC 1975)：INGRES、QUEL 分层语义与查询修改 {#paper-43}

- **论文来源**：Gerald D. Held, Michael R. Stonebraker, Eugene Wong, *INGRES—A Relational Data Base System*, National Computer Conference (NCC), 1975, pp. 409–416 · [原始 PDF（共 8 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/ingres%3A-a-relational-data-base-system.pdf)（运行环境与架构见 PDF p. 1；`QUEL_n` 层次与 `SET`/`SET'` 定义见 PDF p. 2；分解与查询修改见 PDF p. 5–7）。

INGRES 是最早在 DEC PDP-11/40 小型机 UNIX 上，用 C 语言和 YACC 写出来的全功能关系数据库原型。它的查询语言 **QUEL** 直接承袭元组关系演算：用户先声明元组变量（`RANGE OF E IS EMP`），再用 `RETRIEVE` 写出目标列和过滤谓词。

重读 1975 年原文，最打动人的是它对集合与多重集边界的诚实（PDF p. 2–3）。QUEL 按聚合嵌套深度把语言划成 `QUEL_0, QUEL_1, ..., QUEL_n`（下标 \(n\) 算的是嵌套聚合层数，不含聚合的多表连接本身就属于 `QUEL_0`）。只要碰到集合与聚合，QUEL 强制分成两套平行原语：
- **去重集合族（`SET` 与 `COUNT`、`SUM`、`AVG`）**：先消掉投影重复值再计算。输入 `[10, 10, 20]` 时，`SUM(SET(...))` 严格按集合 `{10, 20}` 算出 `30`。
- **保重多重集族（`SET'` 与 `COUNT'`、`SUM'`、`AVG'`）**：保留原始重数，`SUM'(SET'(...))` 算出 `40`。

此外，QUEL 还把全局无分组 `aggregate` 和带 `BY X.g` 的分组 `aggregate-function` 严格分开。把高层 `QUEL_n` 降级消除为 `QUEL_{n-1}` 时（PDF p. 5），系统会依次物化三张临时表，专门给空分组兜底：

```text
/* 示例：统计每个部门（含尚无达标员工的空部门 Lab）的高薪人数 COUNT'(E.NAME BY D.DNAME WHERE ...) */
Step 1 -> TEMP0(DNAME, NAME):  先按内层 WHERE 资格条件过滤连接行，此时 'Sales' 有 2 行，'Lab' 0 行；
Step 2 -> TEMP1(DNAME, CNT):   对 TEMP0 中现存的非空分组求聚合，产出 { ('Sales', 2) }；
Step 3 -> TEMP2(DNAME, CNT):   扫描外层分组全集 D.DNAME，凡未出现在 TEMP1 中的键（'Lab'），
                               按聚合算子数学单位元补齐默认行 { ('Lab', 0) }，再与 TEMP1 求并！
```

空集的默认单位元也规定得毫不含糊：空集 `COUNT` 和 `SUM` 补 `0`，`MAX` 和 `MIN` 分别补域下界和上界，空集 `AVG` 直接界定为无意义（Undefined）。就靠这一步显式的 `TEMP2` 补空并集，早期 INGRES 从一开始就躲开了后来困扰很多 SQL 引擎的“关联聚合空组蒸发（COUNT Bug）”。

在还没有代价模型优化器的年代，INGRES 靠查询分解（Decomposition）和元组替换（Tuple Substitution，PDF p. 5–6）来跑多表连接 `QUEL_0`。做法很直接：先剥掉单表过滤和投影把基表缩瘦，再挑出当前行数最少的元组变量，把它的每一行具体值逐一代进剩余查询模板，把 \(k\) 变量查询降成 \(k-1\) 变量查询，一路递归到单表扫描。作者在论文里也很坦诚，明说这条贪心启发式并不总是最佳选择：

> "Take the variable with the fewest tuples in its range and substitute in turn the actual values of its tuples. This reduces the number of variables by 1." *(PDF p. 5)*

> "Our criterion of choosing the variable with the fewest values is by no means optimal in general." *(PDF p. 6)*

在存储和访问控制方面，INGRES 底层支持堆表、哈希、保序地址计算及压缩变体共 5 种物理结构（PDF p. 6）。顶层则发明了统一的查询修改（Query Modification，PDF p. 7）机制。视图展开、行列级权限、完整性约束，全都在语法树层通过追加 `WHERE` 条件一次改写到位。

比如管理员加了一条约束“员工薪水不得低于 8000”，等业务发起批量降薪请求时，重写器在进执行器之前直接改写语法树：

```text
/* 用户原始 QUEL 更新请求 */
RANGE OF E IS EMP
REPLACE E(SALARY = 0.9 * E.SALARY)
WHERE E.DEPT = "TOY"

/* 经 Query Modification 自动注入更新后镜像（Post-image）约束 */
RANGE OF E IS EMP
REPLACE E(SALARY = 0.9 * E.SALARY)
WHERE E.DEPT = "TOY"
  AND (0.9 * E.SALARY >= 8000)
```

细看多出来的那行 `AND` 条件，就能发现它和现代 SQL `CHECK` 约束的微妙差别。INGRES 把规则直接并进了更新过滤条件里，降薪后会跌破 8000 的员工会被静默跳过，其余合规员工照常降薪。而现代 SQL 遇到 `CHECK` 违例，则会直接中止并回滚整条语句。

### Chamberlin & Boyce (SIGFIDET 1974)：SEQUEL 块映射的起源与早期语义 {#paper-44}

- **论文来源**：Donald D. Chamberlin, Raymond F. Boyce, *SEQUEL: A Structured English Query Language*, ACM SIGFIDET Workshop, 1974, pp. 249–264 · [原始 PDF（共 16 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/sequel%3A-a-structured-english-query-language.pdf)（设计动机见 PDF p. 1；百货商场示例模式 `EMP`/`SALES`/`SUPPLY`/`LOC`/`CLASS` 见 PDF p. 2 `Figure 1`）。

几乎就在 INGRES 打磨 QUEL 的同一时期，IBM 的 Chamberlin 和 Boyce 复盘前代语言 SQUARE 时发现了一个很现实的门槛。让业务分析师像写数理逻辑证明那样声明绑定变量（`RANGE OF X`）和量词，上手成本太高了。能不能借英语里层层嵌套的定语从句，造一种不用显式绑定变量、又能保持关系完备的线性关键字语言？这就是 **SEQUEL** 的由来（PDF p. 1, 4–5）。

SEQUEL 的核心积木是 `SELECT-FROM-WHERE` 映射块（Mapping Block）：把已知列值代入 `WHERE` 匹配，吐出对应的 `SELECT` 目标列集合。跨表查找时直接把内层块嵌在 `WHERE` 右边（如 `WHERE DEPT IN SELECT DEPT FROM LOC WHERE FLOOR = 2`）；只有内外层自关联同一张表时，才按需给外层块贴个标签（如 `B1`，写成 `NAME = B1.MGR`，见 PDF p. 11）。

不过，要是带着今天 ANSI SQL 的肌肉记忆去读 1974 年的 SEQUEL 原文，会撞见四处很有意思的历史语义反转，后来 SQL 的不少包袱正是从这儿埋下的。

第一处，是按上下文自动翻转的去重规则（PDF p. 8）。现代 SQL 默认保留重复行（`SELECT ALL`），要去重得显式写 `DISTINCT`。可在 1974 年的 SEQUEL 里，普通映射默认自动去重；唯独外层套上 `SUM`、`AVG` 这类算术聚合时，内层映射才自动切回保留重复行。作者本意是防止算平均薪水时把两个同薪员工算成一个，却导致同一个子表达式的值竟然取决于外层谁在调用它：

> "if a mathematical function is applied to the results of a mapping, duplicates are preserved by the mapping; otherwise, duplicates are eliminated." *(PDF p. 8)*

第二处，是裸等号默认表示存在量词 `some`（PDF p. 7）。在现代 SQL 里，标量子查询 `x = (SELECT ...)` 只要返回多行就会报错；可在 1974 年的 SEQUEL 里，集合比较只要没写 `ALL`，默认就是集合成员匹配，等价于今天的 `IN` 或 `= ANY`：

> "a set is used in a comparison in the absence of the word 'ALL', the default meaning is 'some'." *(PDF p. 7)*

第三处，是当时还没有 `HAVING` 子句，分组过滤直接混写在 `WHERE` 里（PDF p. 10）。带 `GROUP BY DNAME` 的语句直接写 `WHERE COUNT(NAME) > 10`，行级过滤和组级过滤挤在同一个关键字底下，直到后来修订才拆出 `HAVING`。

第四处，是行内合取 `AND` 与集合交集 `∩` 的严格区分（PDF p. 8）。在百货商场的 `SALES(DEPT, ITEM)` 或 `SUPPLY(SUPPLIER, ITEM)` 表里，想查“同时供应 `'SHOE'` 和 `'DRESS'` 的供应商”，新手常误写成单行合取。1974 年的 SEQUEL 原生提供了两个映射块的集合交集 `∩`（原文 `Q5`）：

```sql
-- 写法 A（行内 AND）：要求单条记录同时满足两个互斥值，或同组双属性匹配，原文 Q5 仅返回 {JOHN}
SELECT SUPPLIER FROM SUPPLY
WHERE ITEM = 'SHOE' AND ITEM = 'DRESS';

-- 写法 B（映射块集合交集 ∩）：分别求两类商品的供应商集合再求交，原文 Q5 正确返回 {JOHN, FRED}
SELECT SUPPLIER FROM SUPPLY WHERE ITEM = 'SHOE'
∩
SELECT SUPPLIER FROM SUPPLY WHERE ITEM = 'DRESS';
```

偏偏商业化早期的 SQL 把原生 `INTERSECT` 砍掉了，直到 SQL-92 才请回来，逼着整整一代开发者绕道自连接或双层 `EXISTS` 去写简单的集合交集。

### C. J. Date (1983)：SQL 语言批判——正交性缺失、重复行与三值逻辑等价崩塌 {#paper-40}

- **论文来源**：C. J. Date, *A Critique of the SQL Database Language*, Dec 1983 Manuscript (published in ACM SIGMOD Record 14(3), 1984, pp. 8–54) · [原始 PDF（共 47 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/a-critique-of-the-sql-database-language.pdf)（数据对象四元偏序菱形格见 PDF p. 5；`FROM` 派生表正交性缺失见 PDF p. 9；`NULL` 与重复行等价崩塌见 PDF p. 27–28, 37–39）。

到了 1983 年，脱胎于 SEQUEL 的 SQL 已随着 IBM SQL/DS 和 DB2 成为事实标准。Codd 的长期搭档 C. J. Date 拿当时 IBM 发布的 SQL 方言当样本，做了次系统体检。他用的两把尺子是编程语言的正交性（Orthogonality，即各特性可自由组合、少搞特例）和关系闭合性（Closure，即运算结果仍是关系、能无缝交给下一层）。Date 先肯定了 SQL 相对导航式语言的效率跃升和关系代数完备性（PDF p. 2, 6），紧接着剖出了三处结构性内伤。

**第一处内伤是处处打补丁的非正交语法和物理概念越界。** 在 1983 年的 SQL 里，表、行、列、标量四类对象构成了一个互不兼容的偏序格（PDF p. 5，单行多列元组和单列多行集合彼此无法比较），语法里满是专断的特例。比如 `FROM` 子句只能写基表或视图名，禁止直接嵌派生子查询 `(SELECT ...)`（PDF p. 9，同样拖到 SQL-92 才补齐）。`SELECT` 默认保留重复行（`ALL`），同属一门语言的 `UNION` 却强制去重（`DISTINCT`）且不提供 `UNION ALL`（PDF p. 26）。比较谓词 `x <= (subquery)` 能嵌子查询，等价的语法糖 `x BETWEEN a AND (subquery)` 却直接报语法错（PDF p. 11）。

更让 Date 难以接受的是逻辑与物理的倒挂。当时的 SQL 竟然不在 `CREATE TABLE` 里提供主键或 `UNIQUE` 约束，反而要求用户靠物理建索引语句 `CREATE UNIQUE INDEX` 来声明列唯一性，直接踩过了 Codd 划下的数据独立性红线：

> "Field uniqueness is a logical property of the data, not a physical property of an access path. It should be specified on CREATE TABLE, not on CREATE INDEX." *(PDF p. 36)*

**第二处内伤是多重集重复行加上自然语言错觉。** SQL 为了省掉投影去重排序的开销，把表退化成了允许重复行的多重集，同时保留了不少容易望文生义的英文关键字。按日常英语语感，*"younger than any member of department D1"* 听起来像“比谁都年轻（小于最小值）”。可在 SQL 里 `ANY` 对应存在量词 \(\exists\)，`AGE < ANY (...)` 的意思是“只要比其中某一个人年轻就行”（PDF p. 15–16）。

Date 在第 37–38 页列出了“查询供应零件 `'P2'` 的供应商姓名”的 7 种常见 SQL 写法，挑三种最常用的并排对比：

```sql
-- 写法 1（平铺连接）：若同一供应商分多批次供应 P2（或非主键连接），直接吐出重复姓名！
SELECT S.SNAME FROM S, SP WHERE S.S# = SP.S# AND SP.P# = 'P2';

-- 写法 2（IN / = ANY 子查询）：外层逐行扫描 S，即使 SP 中有多条匹配也只输出一次 S.SNAME
SELECT S.SNAME FROM S WHERE S.S# IN (SELECT SP.S# FROM SP WHERE SP.P# = 'P2');

-- 写法 3（EXISTS 相关子查询）：对重复行免疫，但改为 NOT IN vs NOT EXISTS 时一旦混入 NULL 立刻分裂！
SELECT S.SNAME FROM S WHERE EXISTS (SELECT * FROM SP WHERE SP.S# = S.S# AND SP.P# = 'P2');
```

在无重复、无空值的纯集合上，这 7 种写法严格等价；可一旦表里混进重复行或者 `NULL`，它们吐出的行数和真值马上各走各的。

**第三处内伤，是 `NULL` 三值逻辑把优化器的等价改写规则搅得支离破碎。** 除了开头白板推演过的 `SUM(x+y) != SUM(x)+SUM(y)`、`AVG(x) != SUM(x)/COUNT(*)`（PDF p. 27–28）和 `> ALL` 转 `NOT EXISTS` 失效（PDF p. 39），SQL 自己对待 `NULL` 的标准也前后矛盾。在 `WHERE` 里 `NULL = NULL` 算 `UNKNOWN`，按不等处理。可到了 `GROUP BY`、`ORDER BY` 和 `UNIQUE` 判重时，两个 `NULL` 却又突然被当成相等并进同一组。

这意味着优化器每加一条看似天经地义的逻辑变换，都得挂上一串 `NOT NULL` 和 `DISTINCT` 前置守卫。Date 在文末留下的提醒，后来在四十年的 SQL 标准膨胀和优化器 Bug 史里一再应验：

> "The mistakes we make now will come back to haunt us in the future. Indeed, the language in its present form is already proving difficult to extend in some (desirable) ways because of limitations in its current structure." *(PDF p. 43)*

---

## 从可扩展原型到工业级内核：Postgres 复盘与现代 DBMS 架构

查询语言大体定型后，真正的工程压力全都压到了数据库内核身上。一边是 CAD 几何图形、地理信息、时序和文本检索不断涌入，只会存整数和定长字符串的传统引擎捉襟见肘。另一边是成千上万并发连接同时读写缓冲池和 B+Tree 页面，锁粒度稍微拿捏不准或刷盘顺序一错，就会死锁甚至丢数据。Postgres 的十年试错和 Hellerstein 等人的现代 DBMS 架构长文，正好把工业级内核的边界画了出来。

![现代关系数据库内核全局架构与状态隔离边界](/images/diagrams/paper-rel-dbms-architecture.svg)

### Hellerstein / Stonebraker & Kemnitz (1991/2019)：回望 Postgres——类型可扩展性的胜利与无覆盖存储的教训 {#paper-53}

- **论文来源**：Joseph M. Hellerstein, *Looking Back at Postgres*, arXiv:1901.01973v1, 2019（为 Stonebraker 图灵奖文集撰写的历史复盘，系统回顾了 Stonebraker 团队 1986–1994 年伯克利 Postgres 原型及 Stonebraker & Kemnitz 1991 里程碑论文） · [原始 PDF（共 9 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/rdbms/looking-back-at-postgres.pdf)（1986 与 1991 特性演进对照表见 PDF p. 2 `Figure 1`）。

1980 年代中期，面向对象数据库（OODB）阵营认为关系表装不下复杂嵌套对象，主张回到指针导航式的持久化对象图。INGRES 创始人 Stonebraker 在伯克利启动继任项目 **Postgres（Post-INGRES）** 时，挑了一条“鱼和熊掌兼得”的对象—关系（Object-Relational）路线。它最外层依然守住声明式关系表，但把列类型、算子、聚合函数和索引访问方法做成由系统目录表（System Catalog）驱动的可插拔扩展（PDF p. 2）。

> "A key aspect of Postgres was to \"have your cake and eat it too\" from a data modeling perspective: Postgres retained tables as its \"outermost\" data type, but allowed columns to have \"complex\" types including nested tuples or tables." *(PDF p. 2)*

今天各大引擎习以为常的抽象数据类型（ADT）和用户自定义函数与聚合（UDF / UDA），就是从这儿成熟起来的。但把黑盒 C 函数接进声明式 SQL，很快撞出了两道内核硬题（PDF p. 3）。

第一道题出在自定义索引上。早期 Postgres 给空间数据接入 R-tree 访问方法时，起初只抽象了键比较和页分裂接口。真放到高并发环境里一跑才发现，索引不能只管搜索，还得和页闩锁（Latching）协议以及崩溃恢复日志深度咬合。这个教训直接催生了后来通用的搜索树扩展框架 **GiST（Generalized Search Tree）**。

第二道题则是昂贵的 UDF 打破了优化器“无脑谓词下推”的习惯。传统优化器默认单行过滤成本几乎为零，所以总挑选择率最低的条件先算。可在 Sequoia 2000 遥感图像项目里，一个裁剪卫星影像的 UDF 谓词 \(A\) 单次耗时 \(c_A = 100\)、选择率 \(s_A = 0.1\)，另一个普通整数过滤 \(B\) 耗时 \(c_B = 1\)、选择率 \(s_B = 0.5\)。按老办法先算 \(A\) 再算 \(B\)，每行期望代价是 \(100 + 0.1 \times 1 = \mathbf{100.1}\)。

换成综合开销和过滤收益的秩公式 \(\text{rank} = (1 - s) / c\) 排序，先跑便宜的 \(B\) 筛掉一半数据，再去调昂贵的 \(A\)，每行期望代价立刻降到 \(1 + 0.5 \times 100 = \mathbf{51}\)。Hellerstein 据此实现了 **Predicate Migration（谓词迁移）**（开源 PostgreSQL 一度因 UDF 统计难以维护将其关闭，后来又重新支持手写函数 `COST` 标注）。

这篇回顾最有价值的部分，是毫不避讳地复盘了 Postgres 当年雄心勃勃、后来却被工业实践淘汰的失败设计（PDF p. 4）。

首当其冲的是无覆盖存储（No-Overwrite Storage）与时间旅行（Time-Travel）。Stonebraker 当年很讨厌预写日志（WAL）冗长的恢复代码，提出“日志即数据（The log is the data）”：更新记录时绝不原地覆盖旧版本，而是直接追加新版本并维护时间戳链。这么做顺带送了任意历史时刻的 `AS OF` 时间旅行查询，而且断电重启后查一下两比特的事务状态表就能恢复服务。

可跑在真实业务负载下，这套设计的三个软肋很快兜不住了。常规读取被迫跨过一大串历史死版本做可见性过滤，磁盘随机 I/O 放大得厉害。后台把冷历史版本搬到索尼光盘塔（Vacuum）成了沉重的同步负担。更致命的是没有独立的重做字节流，根本没法做异地日志传送的主从复制（Log-Shipping Replication）。开源演化为 PostgreSQL 后，社区拿掉了内置时间旅行，换回经典的 WAL 预写日志，只把多版本元组链留下来服务高并发 MVCC（多版本并发控制）。

> "In the end, the Postgres storage system never excelled on performance; versioning and time-travel were removed from PostgreSQL over time and replaced by write-ahead logging." *(PDF p. 4)*

把两套方案放进对照表里，就能清楚看到工程演化为什么会偏向“WAL + MVCC 垃圾回收”：

| 架构维度 | 伯克利 Postgres 无覆盖存储（1987–1994） | 现代 PostgreSQL（WAL + 堆内 MVCC） |
| :--- | :--- | :--- |
| **崩溃恢复延迟** | 瞬时恢复（仅需校验 2-bit 事务提交状态表） | 需从最近 Checkpoint 起扫描重放 WAL 记录 |
| **常规 OLTP 读路径** | 需跨越漫长的历史版本链并频繁查事务时间表 | 结合提示位（Hint Bits）与定期 Vacuum 清理死元组 |
| **历史冷数据归档** | 后台吸尘器（Vacuum）将旧版本异步迁往索尼光盘塔 | 放弃内置时间旅行，仅保留活跃快照可见窗口内的版本 |
| **高可用物理复制** | **天生缺失线性重做字节流**，难以构建流式备库 | 直接通过网络流式发送 WAL 日志实现毫秒级主从同步 |

另一项退场的实验，是想用一套元组级规则系统（Tuple-level Rules）包办视图、触发器、完整性约束和缓存失效。系统同时提供了“执行期逐行触发”和“编译期查询重写”两套实现，结果发现两者在中间状态可见性和递归终止条件上极难调和，最后还是拆成了各司其职的 `VIEW` 重写和标准 SQL `TRIGGER`。此外，文中也回顾了绕开 SQL 解析直调内核 C 函数的 `Fast Path` 接口（PDF p. 6），以及并行两阶段优化器 XPRS（PDF p. 5）留下的探路经验。

### Hellerstein, Stonebraker & Hamilton (FnTDB 2007)：现代数据库内核全局架构解剖 {#paper-29}

- **论文来源**：Joseph M. Hellerstein, Michael Stonebraker, James Hamilton, *Architecture of a Database System*, Foundations and Trends in Databases 1(2), 2007, pp. 141–259 · [原始 PDF（共 119 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/architecture/architecture-of-a-database-system.-foundations-and-trends-in-databases.pdf)（五大核心子系统总图见 PDF p. 4 `Fig. 1.1`；每工作者单进程模型见 PDF p. 13 `Fig. 2.1`；万圣节问题更新计划对比见 PDF p. 52 `Fig. 4.3`）。

如果只能挑一篇文献帮新入职的数据库内核工程师搭起全局坐标系，这篇 119 页的综述很难被替代。三位作者没有堆砌学术算法，而是顺着一条 SQL 在 DB2、Oracle、SQL Server、PostgreSQL 和 MySQL 里的完整生命周期展开。进程调度、查询处理、缓冲池管理与事务恢复四块疆域的状态边界，都在这条主线下讲得很透彻。

#### 1. 进程模型与双层准入控制（Process Models & Admission Control）

成千上万个客户端同时涌进来，内核先得决定拿什么执行载体去接每个活跃会话（PDF p. 10–21）。工程上主要有三种选型：

- **每工作者一 OS 进程（Process per DBMS Worker，如 PostgreSQL、Oracle 默认模式，`Fig. 2.1`）**：直接借用操作系统的地址空间隔离和抢占调度。单个会话崩了不易拖死全局，但必须显式划出大块跨进程共享内存（Shared Memory）放缓冲池、锁表和日志缓冲，高并发下的上下文切换与每连接内存开销也偏高。
- **每工作者一 OS 线程或线程池（Thread per Worker，如 IBM DB2、SQL Server 主流部署）**：线程天然共享虚拟地址空间，指针直传无需转换。但一处野指针越界就能拉垮整个实例，同时也很考验跨平台线程库的扩展性。
- **DBMS 自管轻量级协程或纤程（Lightweight Threads，如 Sybase、SQL Server 可选纤程模式）**：在少量内核线程上自己调度数万个用户态纤程，省去内核态切换。前提是所有磁盘和网络读写都得改成非阻塞异步 I/O，否则一次同步缺页阻塞会把整条内核线程上的纤程全冻住。

光管好连接还挡不住内存雪崩，所以工业级引擎通常设了两道准入控制（PDF p. 22–23）。第一道在网络接入层卡并发连接数；真正保命的是放在查询解析与优化之后的第二道执行准入控制器（Execution Admission Controller）。

只有等优化器算完物理计划，内核才知道这条 SQL 究竟是只读几页的点查，还是要吃掉几 GB 排序和哈希工作区（Work Memory）的重型分析。摸清底细后，准入控制器再拍板是直接放行、削减内存配额降级跑，还是先排进队列，防止把缓冲池拖进剧烈颠簸（Thrashing）：

> "This execution admission controller runs after the query is parsed and optimized, and determines whether a query is postponed, begins execution with fewer resources, or begins execution without additional constraints." *(PDF p. 23)*

#### 2. 查询处理器：延迟鉴权、迭代器零拷贝引用与万圣节问题

SQL 进到关系查询处理器后（PDF p. 36–55），依次经过解析器、语义重写器、优化器和执行器。论文点出了三个教科书很少细讲、却极见工程功力的细节。

第一个是把权限检查故意推迟到执行期（PDF p. 38）。编译优化阶段只核对表和列存不存在，把用户级权限校验留到执行器真正启动那一刻。这么做是为了保住计划缓存（Plan Cache）的复用率：不然两个权限略有不同的业务账号发来一模一样的参数化 SQL，都没法共享同一份物理计划。

第二个是借完整性约束做语义重写（PDF p. 39–41）。除了常见的视图展开和常量折叠，重写器还能利用外键做冗余连接消除（Join Elimination）。举个例子，`EMP.dept_id` 引用 `DEPT(id)` 主键且声明了 `NOT NULL`，业务只查 `SELECT E.name FROM EMP E JOIN DEPT D ON E.dept_id = D.id`，压根没读 `DEPT` 的任何列。重写器不用碰磁盘就能静态证明每行员工必有且仅有一行对应部门，直接把整张 `DEPT` 表和连接算子从计划树里消掉。

第三个在执行器内部，围绕着迭代器内存管理、元组形态和更新陷阱展开（PDF p. 48–54, 101–102）。物理计划由经典的 `open / get_next / close` 火山迭代器（外加封装跨线程/跨节点网络洗牌的 `Exchange` 算子）驱动。为了避免高频 `malloc/free` 制造碎片和泄漏，执行器统一在内存上下文（Memory Context / Arena）里成片申请内存，查询结束或算子重置时整块释放。

算子之间传递元组时，内核会在两种形态间权衡。`BP-tuple` 直接捏着一个指向缓冲池已固定（Pinned）槽位的页内指针，零拷贝很省 CPU，可如果捏着不放就会占死缓冲页。`M-tuple` 则把需要的列拷到算子私有堆内存里，立刻 `unpin` 还掉缓冲页，排序和哈希建表这类阻塞算子只能用它。

而执行器里最经典的正确性陷阱，要数 `Fig. 4.3`（PDF p. 52）展示的万圣节问题（Halloween Problem）。假设员工表 `EMP` 在 `salary` 列上有升序 B+Tree 索引，现跑一条看似人畜无害的调薪语句：

```sql
UPDATE EMP
SET salary = salary * 1.1
WHERE salary < 1000;
```

如果计划直接用 `IndexScan(EMP.salary < 1000)`，一边顺着索引往右扫，一边把可搜索谓词（SARG, Search Argument，PDF p. 54）命中的记录原地改写索引键，怪事就发生了。一名原本 `800` 薪水的员工先被扫出来涨到 `880`，更新算子把新键 `(880, RID)` 插回了当前 B+Tree 游标的右侧前方。几微秒后，继续向右走的游标又撞上自己刚写进去的 `880`，再涨到 `968`，接着涨到 `1064.8`，直到越过 `1000` 才停手。

现代优化器会在编译期检查扫描路径和更新目标键有没有交集。只要存在重叠，优化器要么强切回堆表顺序扫描，要么在 `IndexScan` 和 `Update` 之间塞一道阻塞物化屏障。它先把所有待改记录的 `RID` 收集到临时表或排序流里，收集齐了再统一动手写，把“边读边追尾自己写进去的新键”这条死循环拦腰截断。

#### 3. 存储、三级并发原语（`Pin` / `Latch` / `Lock`）与 ARIES 生理日志

沉到最底层的事务存储管理器（PDF p. 71–98），先碰到的一个老问题是：为什么主流商业数据库都要绕开操作系统的文件系统页缓存，宁可用 Direct I/O 或裸设备自己管缓冲池？原文引用的经验测算显示，裸设备比走 OS 缓存的文件系统在 TPC-C 上还能高出约 `6%` 吞吐（PDF p. 72）。但比吞吐更根本的原因在于控制权——操作系统压根不知道数据页和事务日志之间谁必须先落盘。

在同一个 8KB 缓冲页上，为了既跑满多线程吞吐、又守住 ACID 隔离，内核把并发原语严格切成互不混用的三层（PDF p. 84, 94–96）：

- **`Pin`（页驻留引用计数）**：只管告诉缓冲池淘汰算法（如 Clock / LRU-2），“这页正有人读或改，别把它换出去覆盖”，本身不管读写互斥。
- **`Latch`（物理内存闩锁）**：保护缓冲页内部槽位数组、B+Tree 页分裂指针或全局哈希桶的极短临界区，通常只拿几十到几百个 CPU 周期。获取顺序由内核代码死死管住（例如 B+Tree 的 Latch Crabbing 耦合攀爬），绝对不允许死锁，也就不用跑昂贵的死锁检测。
- **`Lock`（逻辑事务锁）**：记在全局动态哈希锁表里，保护行、键区间或表的逻辑可见性，按严格两阶段封锁（Strict 2PL）一路拿到事务提交或回滚，避免物理回滚误伤并发读到脏数据的事务。遇到范围查询要防幻读（Phantom）时，B+Tree 会上 Next-Key Locking（下一键锁）。比如索引里现有 `{1, 5, 100}`，查 `WHERE x BETWEEN 3 AND 7` 不仅锁住 `5`，还得把紧挨着的上界 `100` 锁死。这时别的事务哪怕只想插一个毫不相干的 `50`，也会撞在 `(5, 100]` 区间锁上被挡住，这就是用键区间锁换串行化的真实代价。

最后看持久性与崩溃恢复（PDF p. 88–93）。为了同时装下大事务又不拖慢提交，现代引擎几乎清一色选了 `STEAL` 加 `NOT-FORCE` 策略：`STEAL` 允许事务还没提交时就把脏页刷盘腾内存，`NOT-FORCE` 则允许事务提交时不必把随机分散的脏页全刷下去。

撑起这套策略的，是刻在缓冲槽位和提交路径上的预写日志（WAL）与 ARIES 生理日志（Physiological Logging），核心就是两条日志序列号（LSN）硬不等式：

$$\text{Flush Dirty Page } P \implies \text{pageLSN}(P) \le \text{flushedLSN}$$

$$\text{Ack Client Commit } T \implies \text{commitLSN}(T) \le \text{flushedLSN}$$

落到实际代码路径上，它们对应三条铁律：
- 脏页落盘之前，其 `pageLSN` 对应的日志记录必须先写进磁盘（保证 `STEAL` 之后万一要回滚，日志里有旧账可查）；
- 所有日志记录必须严格按 LSN 顺序刷盘；
- 给客户端回 `COMMIT` 成功之前，提交日志必须已经落盘（保证 `NOT-FORCE` 断电后能重做回来，配合 Group Commit 摊薄单次刷盘成本）。

还有个很容易被问住的问题：ARIES 为什么一定要分“物理 REDO”和“逻辑 UNDO”？不妨模拟一个两事务并发的场景：事务 \(T_1\) 往 B+Tree 插一行触发了叶子页分裂，紧接着事务 \(T_2\) 往刚分出来的新叶子页插了一行并提交，然后机器突然断电，重启后 \(T_1\) 需要回滚。

如果对 \(T_1\) 做傻瓜式的物理字节镜像回滚，直接拿分裂前的老页把磁盘盖回去，\(T_2\) 已经提交的数据就会跟着蒸发。ARIES 的做法分两步。第一步顺着物理页日志向前重演历史（Repeating History），把磁盘精确拉回断电那一刻的物理页状态。同时它用嵌套顶层动作（Nested Top Actions）把已完成的 B+Tree 页分裂固化下来，不再做物理撤销。第二步再对未提交事务做逻辑逆操作，按逻辑键把 \(T_1\) 插的那一行从当前 B+Tree 里删掉。

> "In ARIES, physical logging is generally used to support REDO, and logical logging is used to support UNDO. This is part of the ARIES rule of \"repeating history\" during recovery to reach the crash state, and then rolling back transactions from that point." *(PDF p. 90)*

---

## 横向对比：从关系逻辑公理到内核物理契约

把这七篇跨越近半个世纪的文献铺在同一张桌上，就能看清数据库系统是怎么一步步在上层逻辑表达力和底层物理可控性之间划边界的。

### 表 1：关系模型与早期查询语言的语义契约演进

| 文献与里程碑 | 数据结构与身份抽象 | 重复行（集合 vs 多重集） | 缺失值与空集聚合处理 | 等价重写安全性与历史遗产 |
| :--- | :--- | :--- | :--- | :--- |
| **[#41](#paper-41) Codd (1970)** | 角色命名原子关系集合；候选键标识；自顶向下消除嵌套表 | **严格集合**（关系定义无重复，投影强制去重） | 未展开三值逻辑；揭示关系复合的**连接陷阱** | 集合代数恒等式完全成立；奠定逻辑与物理路径解耦基石 |
| **[#42](#paper-42) Codd RM/T (1979)** | 系统不可变代理键（`E-domain`）+ `CG`/`AG`/`UGI` 目录图 | 严格集合 + 异构补空并集 `OUTER UNION` | 引入三值逻辑真值表与 `TRUE`/`MAYBE DIVISION` | 用关系自身自举表达实体身份、继承图与传递闭包元运算 |
| **[#43](#paper-43) INGRES QUEL (1975)** | 绑定元组变量演算；按聚合嵌套深度分层 `QUEL_n` | **显式双轨隔离**：`SET`/`SUM` 去重，`SET'`/`SUM'` 保重 | `TEMP2` 为空分组显式补数学默认值（`0` 等），免疫空组蒸发 | 元组替换贪心分解；**查询修改**在语法树层统一视图、权限与约束 |
| **[#44](#paper-44) SEQUEL (1974)** | 无变量嵌套 `SELECT-FROM-WHERE` 英语块映射与块标签 | **上下文隐式翻转**：普通映射去重，套算术聚合时保重 | 裸 `=` 默认表示存在量词 `some`；组过滤混写于 `WHERE` | 极低的用户心智门槛奠定商业胜局，隐式规则埋下语义包袱 |
| **[#40](#paper-40) Date SQL 批判 (1983)** | 非正交四元对象格（`FROM` 禁子查询，唯一性绑死物理索引） | `SELECT` 默认保重 Bag，`UNION` 强制去重且缺 `ALL` | `NULL` 三值逻辑在 `WHERE` 判未知、在 `GROUP BY` 判相等 | 算术分配律、德摩根 `ALL -> NOT EXISTS` 等改写需严苛非空守卫 |

### 表 2：现代关系数据库内核的关键状态隔离机制

| 内核层次与机制对比 | 核心职责与保护对象 | 生命周期与开销尺度 | 一旦混用或失守引发的典型故障 |
| :--- | :--- | :--- | :--- |
| **执行准入控制 vs 连接网关**（`#29`） | 基于优化器估算的排序/哈希工作内存门控活跃查询 | 单条查询执行期 | 大并发重型分析耗尽内存，引发缓冲池与临时盘剧烈颠簸 |
| **`BP-tuple` vs `M-tuple`**（`#29`） | 页内零拷贝槽位指针 vs 算子私有内存堆拷贝 | 单次 `get_next` 跨越算子边界 vs 阻塞物化期 | 滥用 `BP-tuple` 导致缓冲页长期被 `Pin` 死无法淘汰；滥用拷贝浪费 CPU 带宽 |
| **RID 物化屏障**（`#29`） | 先收集全部待改行标识再驱动索引写入 | 单条 `UPDATE` 语句内部 | 索引扫描游标追上自身刚写入的新键值，触发无限更新的**万圣节问题** |
| **`Pin` vs `Latch` vs `Lock`**（`#29`） | 内存页防换出计数 vs 物理内存结构短互斥 vs 事务逻辑可见性 | 算子读页期 / 数十 CPU 周期（禁死锁）/ 直至事务结束（Strict 2PL） | 用重型事务锁保护页分裂拖垮多核吞吐；缺乏 Next-Key 锁放过范围**幻读** |
| **ARIES WAL vs Postgres 无覆盖存储**（`#53`, `#29`） | `STEAL`/`NOT-FORCE` 原地更新 + 生理重做/逻辑回滚 vs 追加历史链 | 顺序追加日志毫秒刷盘 vs 每次读取遍历历史版本与后台重型 GC | 无覆盖存储拖慢常规点查与范围扫，且缺少独立日志流阻断主从复制 |

从 Codd 1970 年那篇 11 页的宣言，走到今天动辄百万行 C++ 或 Rust 代码的工业级数据库，整条演进主线其实一直在解同一道题。上层业务想用操作数学集合一样的简单方式声明意图，底层内核则要在不牺牲并发吞吐和崩溃安全的前提下，把重复行、空值、内存紧张、多核争用和断电恢复全扛下来。

在下一篇里，我们会拆开查询处理器中算法密度最高的一块黑盒——查询优化器（Query Optimizer），看 Volcano 和 Cascades 框架怎么在指数膨胀的等价计划森林里剪枝找路。

---

## 参考文献与阅读基线

这一篇精读的所有论文均对齐开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`），文中引用的页码均为对应文件内的 PDF 物理页码：

1. **#41**：E. F. Codd. *A Relational Model of Data for Large Shared Data Banks*. Communications of the ACM 13(6), June 1970, pp. 377–387. [原始 PDF（共 11 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/a-relational-model-of-data-for-large-shared-data-banks.pdf)
2. **#42**：E. F. Codd. *Extending the Database Relational Model to Capture More Meaning*. ACM Transactions on Database Systems 4(4), Dec 1979, pp. 397–434. [原始 PDF（共 38 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/extending-the-database-relational-model-to-capture-more-meaning.pdf)
3. **#43**：Gerald D. Held, Michael R. Stonebraker, Eugene Wong. *INGRES—A Relational Data Base System*. National Computer Conference (NCC), 1975, pp. 409–416. [原始 PDF（共 8 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/ingres%3A-a-relational-data-base-system.pdf)
4. **#44**：Donald D. Chamberlin, Raymond F. Boyce. *SEQUEL: A Structured English Query Language*. ACM SIGFIDET Workshop on Data Description, Access and Control, 1974, pp. 249–264. [原始 PDF（共 16 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/sequel%3A-a-structured-english-query-language.pdf)
5. **#40**：C. J. Date. *A Critique of the SQL Database Language*. Dec 1983 Manuscript (ACM SIGMOD Record 14(3), 1984, pp. 8–54). [原始 PDF（共 47 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/essentials/a-critique-of-the-sql-database-language.pdf)
6. **#53**：Joseph M. Hellerstein. *Looking Back at Postgres* (reviewing Berkeley Postgres 1986–1994 & Stonebraker & Kemnitz 1991). arXiv:1901.01973v1, 2019. [原始 PDF（共 9 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/rdbms/looking-back-at-postgres.pdf)
7. **#29**：Joseph M. Hellerstein, Michael Stonebraker, James Hamilton. *Architecture of a Database System*. Foundations and Trends in Databases 1(2), 2007, pp. 141–259. [原始 PDF（共 119 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/architecture/architecture-of-a-database-system.-foundations-and-trends-in-databases.pdf)
