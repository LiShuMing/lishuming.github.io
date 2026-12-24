---
title: "数据库测试与 Benchmark：从开源数据集、语义反例到 LLM 驱动的引擎边界探索"
date: 2026-09-18T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "database-testing-benchmarks-llm"
categories:
  - 数据库
tags:
  - 数据库测试
  - Benchmark
  - SQLancer
  - Fuzzing
  - 查询优化器
  - LLM
description: "梳理 TPC、JOB、ClickBench、SQLStorm、SQLancer、Velox Fuzzer 等公开工作，讨论如何联合构造数据、查询、执行状态与判定器，发现数据库正确性错误、性能悬崖及 corner case，并用 LLM 扩展引擎能力边界的测试覆盖。"
draft: false
toc: true
math: true
---

测一个普通 Web 接口时，心里通常是有底的。传进去三条订单参数，断言返回金额等于 `199.00`、状态码等于 `200`，对错一目了然。

可一旦被测对象换成数据库内核，这套直觉马上就不好使了。假设你往一张千万行的表里发了一条包含八表外连接、相关子查询、`COALESCE` 空值转换和滑动窗口的复杂 SQL，引擎算完返回了 `41,829` 行。这时候谁能拍胸脯说，标准答案就该是 `41,829` 行，而不是 `41,830` 行？除非你手里已经有一台绝对没 Bug 的参考引擎，并且在隐式类型转换、字符排序规则（Collation）、浮点舍入和空值语义上与目标方言分毫不差，否则面对随机拼出来的复杂查询，测试者连预期结果都写不出来。这就是数据库测试绕不开的判定器难题（Oracle Problem）。

更让人头疼的是，就算把全套标准基准测试（Benchmark）都跑绿了，也挡不住静默错数（Silent Wrong Result）——也就是进程不报错、不崩溃，只是安安静静吐出算错的数据。之前在 [Dynamic Filter 穿越 Outer Join]({{< relref "2026-08-24-dynamic-filter-outer-join.md" >}}) 里拆过一个典型案例：运行时过滤器在 99.9% 的均匀合成数据上都能合法加速，结果偏偏栽在一个极窄的组合上。右表原本有一行能连上，被提前过滤掉后触发左外连接补出 `NULL`，补出的 `NULL` 又正好穿过上层的 `COALESCE(b.v, 0) = 0`，平白无故多吐出一行脏数据。触发这种缺陷根本用不着 100 GB 的标准数仓，两张只有一行的表就够了；反过来，拿均匀分布的大表跑上百遍，可能一次都踩不中。

一边是数据分布、SQL 语法、配置开关和执行状态叠加出来的组合爆炸，另一边是缺少标准答案的判定器难题。把这两件事放在一起，数据库测试过去十年的演进脉络就清晰了。从公开 Benchmark、跨引擎差分、形式化参考模型，到 SQLancer 的变形测试、算子 Fuzzer，再到引入大模型（LLM）做边界探索，都是在围堵同一对矛盾。下面我想沿着工程落地的顺序慢慢拆开：先看一份测试用例到底包含什么，再聊怎么造判定器、怎么用两行数据击穿优化器、怎么应对嵌套与向量等新负载，最后看看怎么把 LLM 关进确定性闭环。

---

## 一、拆解“数据集”幻觉：为什么跑通 Benchmark 抓不住两行数据的 Bug？

平时聊测试，大家习惯把 CSV/Parquet 文件、TPC-H 脚本和单元测试用例笼统叫做“测试数据集”。可真要把一个线上或压测现场稳定复现到另一台机器上，光存下 SQL 和数据文件远远不够。想把一次数据库测试钉死，至少得同时锁定七个要素：

```text
Test = (Schema, Data, Query, State, Configuration, Environment, Oracle)

Schema        列类型、非空/唯一约束、索引、分区键、物化视图定义
Data          值域边界、重复度、列间相关性、物理排序、文件切分与编码
Query         单条 SQL、API 调用或并发交错的事务序列
State         统计信息快照、Buffer/OS 缓存冷暖、MVCC 版本历史、刷新水位
Configuration 优化器规则开关、并行度（DOP）、内存上限与溢写（Spill）阈值
Environment   引擎提交版本、CPU 架构、时区、排序规则与注入的故障序列
Oracle        显式预期结果、代数等价关系、状态不变量或性能回退界限
```

同一份 Parquet 文件，拿去测列式扫描吞吐时，关心的往往是解压带宽和 SIMD 过滤速度。可换个目标，拿去测格式兼容性时，盯着的就变成了嵌套空值位图（Null Bitmap）、高精度 Decimal 元数据，或者损坏页能不能按契约报错。输入文件一字未改，只要 `State`、`Configuration` 和 `Oracle` 换了，验证的就完全是两码事。

所以挑选公开测试资产时，得先看清它原本擅长暴露哪类问题，才不至于拿着锤子到处找钉子：

| 公开资产与入口 | 核心内容与定位 | 最值得复用的结构特征 | 单独使用时的结构性盲区 |
| --- | --- | --- | --- |
| [TPC-H / TPC-DS](https://tpc.org/TPC_Documents_Current_Versions/current_specifications5.asp) | 官方决策支持规范、数据与查询生成器 | 规模可伸缩、多表业务模式与复杂分析模板 | 合成数据偏均匀独立，缺极端倾斜与异常提交历史；改动 Schema 或参数后属派生负载，不可混称官方 TPC 成绩 |
| [Join Order Benchmark（JOB）](https://github.com/gregrahn/join-order-benchmark) | IMDb 真实电影关系快照与 113 条连接查询 | 真实世界的列间强相关性与倾斜分布，专治基数估计偏差 | 聚焦内连接分析，不含更新恢复与复杂嵌套类型；必须锁定同一份 IMDb 快照才具横向可比性 |
| [ClickBench](https://github.com/ClickHouse/ClickBench) | 真实流量宽表数据、各引擎 DDL 与 43 条查询 | 宽表扫描、高基数字符串处理、过滤与聚合压测 | 无多表关联与事务语义；对比时极易受冷暖缓存与数据加载口径干扰 |
| [SQLStorm](https://github.com/SQL-Storm/SQLStorm)（[PVLDB 2025](https://db.in.tum.de/~schmidt/papers/sqlstorm.pdf)） | LLM 生成的 18,251 条复杂查询（覆盖 1/12/220 GB 规模） | 跳出几十条手工模板，显著拓宽 SQL 语法与物理计划形态 | 跨引擎方言与非确定性行为未完全对齐，跨系统结果差异需先排查方言契约而非直接记为 Bug |
| [YCSB](https://github.com/brianfrankcooper/YCSB) / [BenchBase](https://github.com/cmu-db/benchbase) | 键值读写比例压测框架与多数据库 JDBC 事务套件 | 可控键分布（如 Zipfian）、并发争用与标准事务混合负载 | 吞吐数字高不代表隔离级别实现正确，缺少对并发历史异常与崩溃恢复的语义裁决 |
| [DuckDB sqllogictest](https://duckdb.org/docs/current/dev/sqllogictest/overview) | 声明式 SQL 逻辑测试格式与引擎回归语料 | 精确绑定初始化 SQL、查询结果与预期错误类型 | 依赖人工沉淀已知边界，无法自动探索未知的功能交互死角 |
| [Apache parquet-testing](https://github.com/apache/parquet-testing) | 包含 `data`、`bad_data` 与 Variant 等边界文件样例 | 跨引擎列存格式互操作、特殊编码与截断/损坏页防御 | 只检验存储读写契约，不触及上层查询优化器改写 |
| [Velox Fuzzers](https://facebookincubator.github.io/velox/develop/testing/fuzzer.html) | 表达式、聚合与窗口算子的随机输入与计划变体工具 | 在同一批逻辑数据上强行切换编码布局、内存与溢写路径 | 聚焦向量化执行层，不涵盖完整数据库的事务、权限与崩溃恢复 |
| [LDBC SNB](https://github.com/ldbc/ldbc_snb_interactive_v2_impls) / [ANN-Benchmarks](https://github.com/erikbern/ann-benchmarks) / [BEIR](https://github.com/beir-cellar/beir) | 社交图交互负载、向量近邻数据集与多领域文本检索评测 | 图跳数相关性、向量精确 Ground Truth、文档相关性标注 | 评测近似召回率或图遍历性能，不能替代带标量过滤、并发删除与快照可见性的数据库语义验证 |

真把这些公开资产接入团队仓库时，有两条工程红线特别容易踩错。

第一条是分清代码许可与数据许可。一个测试脚本仓库挂着 MIT 协议，并不意味着它脚本里下载的 TPC 工具、IMDb 快照或 Stack Exchange 语料也能随便打包再分发。翻看 [SQLite 的测试说明](https://www.sqlite.org/testing.html) 时也一样，它的公开测试套件和闭源专有的 TH3 高可靠测试集是两套东西，后者并不能直接拉下来当开源语料用。

第二条是把性能基线和破坏性探索隔开。为了逼出 Bug，我们常常需要把表的列改成可空（Nullable）、往里掺极端热点键，或者故意把内存预算压到很低。如果直接在标准基准目录里改来改去，用来观察版本性能趋势的那把尺子就废了。更稳妥的做法是把测试资产拆成三层漏斗：

```text
原始基线层：冻结数据快照、生成工具版本与标准查询，专供跨版本趋势对照
      │  定向注入空值、列相关性、内存压力与并发历史
      ▼
开放探索层：大规模变异与模糊测试，允许海量试错，只求撞出异常现场
      │  自动缩减（Reduce）并定位失效前提
      ▼
核心回归层：最小数据集 + 必要配置开关 + 可执行判定器，随每次提交快速运行
```

探索层每天可能跑出几百万条随机 SQL，千万别把它们原封不动塞进日常 CI。真正值得长期留进核心回归层的，是从海量试错里提炼出来的独立失效机制。

---

## 二、破解判定器难题：没有标准答案，靠什么抓出逻辑错数？

把语法生成器和类型绑定写对，顶多保证数据库不把 SQL 拒之门外。生产环境里最折磨人的，往往是不报错、不崩溃，只悄悄算错行数的逻辑缺陷。既然手里没有人工标好的标准答案，现代数据库测试主要沿着三条路线来构造判定器：跨引擎差分、同引擎代数变形（如 `TLP`、`NoREC`、`PQS`），以及针对并发事务的黑盒依赖环检查（如 `Elle`）。

![数据库测试判定器三条核心验证主线](/images/diagrams/dbres-testing-oracles.svg)

### 2.1 从崩溃检测到变形测试（Metamorphic Testing）

早期最常用的随机测试工具是 [SQLsmith](https://github.com/anse1/sqlsmith)。它读出数据库的元数据，随机拼装类型合法的抽象语法树（AST），靠进程崩溃、断言失败或内部异常来抓 Bug，也就是所谓的 Crash Oracle。后来的 [SQUIRREL（2020）](https://arxiv.org/abs/2006.02398) 和 [SQLRight（2022）](https://github.com/PSU-Security-Universe/sqlright) 补上了结构化变异、语法语义修复和代码覆盖率反馈，能钻进更深的内核分支。可只要没有结果判定器，哪怕一条查询少算了一半数据，进程依然会体面地返回成功。

顺着这个缺口，最自然的念头就是差分测试（Differential Testing）。把同一条 SQL 同时发给 PostgreSQL、DuckDB 和自家引擎，谁的结果跟别人不一样，谁就有嫌疑。但真跑起来很快会撞上两个麻烦。一是各家方言在隐式类型转换、溢出报错和排序稳定性上本来就各有约定，大量假阳性噪声会把真 Bug 埋掉。二是遇到反直觉的优化规则边界，两个引擎完全可能犯一模一样的错。[SemConT](https://arxiv.org/abs/2406.09469) 试着从源头绕开“两家一起错”的问题：它把受限 SQL 子集的形式化语义写成可执行的 Prolog 参考模型，用显式规则代替老牌数据库当标准答案。不过这种形式化模型覆盖的语法有限，与目标产品的兼容契约仍得逐条核对。

那有没有办法不靠外部参考引擎，让被测数据库自己跟自己对账？[SQLancer](https://github.com/sqlancer/sqlancer) 把 Schema/数据生成和逻辑判定拆开，集成了一整套变形测试（Metamorphic Testing）方法（详见 [SQLancer approaches](https://github.com/sqlancer/sqlancer#approaches-and-papers)）。变形测试的直觉其实很朴素：就算我不知道复杂查询 `Q(D)` 的绝对答案是什么，但我可以按数学上必然等价的规则把它改写成另一组查询。左右两边都是引擎自己算出来的，如果连自己跟自己都对不上，内核里肯定有一边撒了谎。

挑里面最有代表性的两条路子看一眼，就能感受到这种巧劲。

第一条叫 [TLP（Ternary Logic Partitioning，OOPSLA 2020）](https://www.research-collection.ethz.ch/bitstream/20.500.11850/456967/2/3428279.pdf)。普通编程语言里的布尔条件非真即假，但 SQL 用的是三值逻辑（Three-Valued Logic）。一旦牵扯进 `NULL`，任意确定性谓词 `p` 的求值结果都会落入 `TRUE`、`FALSE`、`UNKNOWN`（即 `IS NULL`）三个互斥的篮子里。每一行数据必然且只能掉进其中一个篮子。因此，不带过滤的原查询结果，在保留重复行次数的多重集（Bag）意义下，必然等于把三个篮子用 `UNION ALL` 拼回来的结果：

```sql
-- 原始查询：直接扫描全表
SELECT x FROM t;

-- TLP 分区重组查询：强迫优化器走三条不同的谓词过滤路径，再用 UNION ALL 拼回
SELECT x FROM t WHERE x > 0
UNION ALL
SELECT x FROM t WHERE NOT (x > 0)
UNION ALL
SELECT x FROM t WHERE (x > 0) IS NULL;
```

拿一张只有 5 行的小表 `t.x = [NULL, -1, 0, 1, 1]` 过一遍就明白了。第一分支吐出 `[1, 1]`，第二分支吐出 `[-1, 0]`，第三分支吐出 `[NULL]`，拼起来不多不少正好是原来的 5 个值。如果某个索引裁剪或条件下推规则漏算了 `UNKNOWN` 分支，`NULL` 就会凭空消失；反过来，如果测试框架自己手滑把 `UNION ALL` 写成了去重的 `UNION`，重复的 `1` 就会少一个。要把 TLP 推到更复杂的查询上，生成器自身也得懂代数拆解。比如遇到 `AVG(x)`，不能把三个分区的均值直接再求平均，得拆成各分区 `SUM` 之和除以 `COUNT` 之和；遇到 `COUNT(DISTINCT)`、`LIMIT`、窗口函数或 `RANDOM()` 这类非确定性函数，也各有对应的等价前提。

第二条路子是 [NoREC（Non-optimizing Reference Engine Construction，ESEC/FSE 2020）](https://arxiv.org/abs/2007.08292)。它的洞察带点“顺水推舟”的味道：优化器最爱在 `WHERE` 子句里大显身手，拼命做索引选择、分区裁剪和谓词下推，但对 `SELECT` 投影列表里的条件求和往往懒得动。于是可以把过滤条件平移到投影表达式里，人工造出一条不太容易触发激进优化的参照查询：

```sql
-- 待测路径：触发 WHERE 过滤下推、索引扫描或动态裁剪
SELECT COUNT(*) FROM t WHERE x > 0;

-- 参照路径：全表扫描逐行求值，绕开大部分过滤优化规则
SELECT COALESCE(SUM(CASE WHEN x > 0 THEN 1 ELSE 0 END), 0) FROM t;
```

在刚才那 5 行数据上，两条 SQL 都该返回 `2`。留意参照查询最外面包的那一层 `COALESCE(..., 0)`，它可不是多余的。如果表 `t` 是空的，`COUNT(*)` 按标准返回 `0`，而空集上的 `SUM(...)` 返回的是 `NULL`。这也提醒我们变形测试有一条硬规矩：测试器自己构造的等价式必须严丝合缝。此外，最好顺手看一眼执行计划，确认两条 SQL 真的走了不同的内核路径；要是前端重写器太聪明，把它们改成了同一份执行计划，公共路径上的缺陷就还是藏在阴影里。

顺着“寻找不动点”这条思路，近几年顶会冒出来的各种新 Oracle，其实都是在换着花样造不同的对账关系：

| 代表工作 | 核心等价或锚定关系 | 最擅长猎杀哪类内核缺陷 | 适用前提与固有盲区 |
| --- | --- | --- | --- |
| **[PQS](https://www.usenix.org/conference/osdi20/presentation/rigger)**（OSDI 2020） | 先从表中挑定一行数据（Pivot Row），再反向合成保证使该行为 `TRUE` 的复杂谓词 | 复杂连接与表达式求值中的漏行错误 | 测试器内部需自带一套精确的表达式求值器来挑选谓词 |
| **[TLP](https://www.research-collection.ethz.ch/bitstream/20.500.11850/456967/2/3428279.pdf)**（OOPSLA 2020） | `TRUE / FALSE / UNKNOWN` 三值分区合并且保留多重集重数 | 三值逻辑处理、外连接空值与分区裁剪错误 | 含窗口、`LIMIT` 或不可加聚合时需专门设计合并算式 |
| **[NoREC](https://arxiv.org/abs/2007.08292)**（ESEC/FSE 2020） | `WHERE` 过滤计数与全表扫描 `CASE WHEN` 累加结果一致 | 索引扫描、谓词下推与过滤路径优化错误 | 主要针对过滤计数形态，不直接覆盖任意复杂输出结构 |
| **[DQP](https://nus-test.github.io/publication/2024-sigmod-dqp/)**（SIGMOD 2024） | 同一条 SQL 通过 Hint 或优化开关强行走不同物理计划，结果必一致 | Join 算法切换、并行算子与特定物理实现 Bug | 若错误藏在所有计划共享的前置解析或重写阶段，则双方同错 |
| **[EET](https://www.usenix.org/conference/osdi24/presentation/jiang)**（OSDI 2024） | 对查询内子表达式做恒等变换（如布尔/算术等价改写），结果不变 | 表达式折叠、短路求值与优化器规则交互 Bug | 改写必须严格避开整数溢出、除零异常改变与空值传播陷阱 |
| **[CODDTest](https://github.com/sqlancer/sqlancer/pull/1054)**（SIGMOD 2025） | 固定数据库快照下，将子查询或表达式替换为其预先求出的常量值，结果一致 | 常量折叠、常量传播与相关子查询绑定错误 | 必须精确控制变量作用域、类型精度与求值时机 |

### 2.2 跳出单次查询结果：性能退化与并发事务的判定器

单条 `SELECT` 算没算对只是第一关。数据库还有两类要命的故障，光核对静态结果集根本抓不住。

第一类是性能与基数估计退化。结果一行不差，但新版本硬生生慢了 50 倍。面对这类问题，[APOLLO](https://github.com/sslab-gatech/apollo) 负责自动生成、缩减并定位跨版本的性能回退用例。而 [CERT](https://arxiv.org/abs/2306.00355) 则把变形测试借到了优化器的基数估计器（Cardinality Estimator，负责猜算子输出行数的模块）上。给查询加上更严的过滤条件，比如把 `a > 10` 收紧到 `a > 100`，估出来的行数理应只降不增。一旦出现“条件越严、估行反倒越多”的跳跃，统计直方图或相关性推导里多半藏着毛病，接着对照真实计划就能确认它有没有把执行计划带偏。

第二类是并发事务与故障恢复异常。压测报表写着“每秒十万笔事务、零报错”，并不代表系统真的守住了可串行化（Serializable）或快照隔离（Snapshot Isolation）承诺。到了这一层，输入不再是单条 SQL，而是多客户端并发交错的读写序列，再加上网络分区、进程强杀等故障注入。判定器也得升级成历史依赖图检查器。[Jepsen](https://github.com/jepsen-io/jepsen) 负责制造分布式故障，[Elle](https://github.com/jepsen-io/elle) 从观测到的读写历史反推事务依赖环，以此揪出脏读、丢失更新和写偏序（Write Skew）。[OSDI 2023 的 Graph-Based Oracle Construction](https://www.usenix.org/conference/osdi23/presentation/jiang) 则进一步面向通用事务隔离级别，自动构造这类图判定器。

---

## 三、从优化器前提反推反例：两行小数据如何击穿复杂规则？

面对优化器 Bug，一味把随机表灌得越来越大，往往费力不讨好。原因其实很直接：每一条查询改写规则背后，都压着一组经常没写进类型系统的隐式数学前提。比如连接键是不是唯一、谓词是不是拒绝空值、标量子查询是不是最多返回一行、两阶段聚合的中间状态满不满足结合律。顺着这些前提去造恰好踩破假设的最小输入，两行数据就能让有问题的规则露馅。

### 3.1 两个经典的最小语义反例

先看外连接谓词下推。如果某个过滤条件在列取 `NULL` 时绝不可能为真，我们称它是拒绝空值的（Null-Rejecting），比如 `b.v > 0`；反过来，`COALESCE(b.v, 0) = 0` 会把 `NULL` 转成 `0`，就不拒绝空值。现在拿两张只有一行的表试一下：左表 `a` 只有 `(1)`，右表 `b(k, v)` 只有 `(1, 7)`。

```sql
CREATE TABLE a(k INTEGER);
CREATE TABLE b(k INTEGER, v INTEGER);
INSERT INTO a VALUES (1);
INSERT INTO b VALUES (1, 7);

-- 原始查询：先做左外连接得到 (1, 7)，再过滤 COALESCE(7, 0) = 0，正确结果为空集
SELECT a.k, b.v
FROM a LEFT JOIN b ON a.k = b.k
WHERE COALESCE(b.v, 0) = 0;

-- 错误改写示例：若优化器把过滤条件提前压进右表输入
SELECT a.k, b2.v
FROM a
LEFT JOIN (
  SELECT * FROM b WHERE COALESCE(v, 0) = 0
) AS b2 ON a.k = b2.k
WHERE COALESCE(b2.v, 0) = 0;
```

一步一步跟着算一遍，差别就很扎眼。原查询里，`a` 和 `b` 正常连上，产出 `(1, 7)`，接着被 `WHERE` 干干净净滤掉，最终返回空集。可一旦某条不严谨的优化规则把 `COALESCE(v, 0) = 0` 提前压进了 `LEFT JOIN` 右侧，`b` 表里的 `(1, 7)` 在连接前就被过滤掉了。紧接着 `LEFT JOIN` 发现左表的 `1` 找不到右表匹配，按语义补出一行 `(1, NULL)`。这行新补出来的 `NULL` 撞上外层 `COALESCE(b2.v, 0) = 0`，摇身一变成了 `0 = 0`，就这样混进了最终结果。两行数据足够说明问题：凡是不拒绝 `NULL` 的上层谓词，都不能越过外连接的补空侧提前下推。

再看大模型和新手都常混用的 `NOT IN` 与 `NOT EXISTS` 互换：

```sql
CREATE TABLE outer_t(k INTEGER);
CREATE TABLE inner_t(k INTEGER);
INSERT INTO outer_t VALUES (1);
INSERT INTO inner_t VALUES (NULL);

-- 查询 A：计算 1 <> NULL 得到 UNKNOWN，NOT IN 结果为空集
SELECT k FROM outer_t WHERE k NOT IN (SELECT k FROM inner_t);

-- 查询 B：相关子查询无匹配行返回，NOT EXISTS 结果返回 1
SELECT k FROM outer_t
WHERE NOT EXISTS (
  SELECT 1 FROM inner_t WHERE inner_t.k = outer_t.k
);
```

只要内表里混进哪怕一个 `NULL`，`x NOT IN (SELECT y ...)` 展开成的 `x <> y1 AND x <> NULL` 就永远不可能为 `TRUE`，整条查询一行都吐不出来。而按等值条件关联的 `NOT EXISTS` 只问“内表里有没有能让 `inner_t.k = outer_t.k` 成立的行”，遇到 `NULL` 只算没匹配上，照样把外表的 `1` 留下来。因此，凡是涉及反半连接（Anti Join，也就是找左表里在右表无匹配的行）的去相关改写，都必须把“外表键可空、内表为空集、内表含 `NULL`”几个象限逐一测透。这也顺带提了个醒：别轻信大模型随口断言“这两条 SQL 等价”，不然测试器会把完全合法的三值逻辑差异误判成引擎缺陷。

沿着同样的思路，内核里几类高危优化的反例靶心都可以直接列出来：

| 内核优化机制 | 隐含的成立前提 | 定向构造的最小破防输入 |
| --- | --- | --- |
| **连接消除（Join Elimination）** | 被消除侧连接键唯一，且外键匹配存在 | 无匹配行、一对多重复匹配、可空连接键（在未声明主键约束的表上验证） |
| **标量子查询去相关** | 子查询对每个外层行至多返回一行，空集补 `NULL` | 子查询返回 0 行、多行报错边界、外层存在重复键与 `NULL` 键 |
| **两阶段聚合拆分（Partial/Final Agg）** | 局部状态可无损合并，空输入与溢出行为一致 | 空分组、全 `NULL` 输入、高精度 Decimal 累加溢出临界点、乱序合并 |
| **分区裁剪（Partition Pruning）** | 分区元数据、时区/排序规则与查询比较算子完全同构 | 恰好卡在分区右开/闭边界的值、`NULL` 分区、夏令时跨越与过期统计元数据 |
| **Top-K 与延迟物化** | 排序键与物理行号（Row ID）映射在重排/过滤后不漂移 | 大量并列排序值（Ties）跨向量批次切分、带删除标记行的稀疏延迟回表 |

### 3.2 联合分布倾斜与物理阈值的“骑墙测试”

抓逻辑错数靠两行小反例就够用，但要想逼出优化器选烂计划或者执行器崩溃，靶心就得挪到列间联合分布和物理状态切换阈值上。

很多数据生成器只管单列的不同值个数（NDV）和最大最小值，可优化器最常栽跟头的恰恰是单列直方图看不见的列间耦合。假设表里有 `x` 和 `y` 两列，取值都是 `1..100`，每个数字各出现一万次。单看每一列的直方图，下面三份数据长得一模一样：

1. **数据集 A**：`x` 与 `y` 完全独立随机配对，`WHERE x = 7 AND y = 7` 大约只命中 `1` 行。
2. **数据集 B**：严格满足 `y = x`，同样的条件一下子命中 `10,000` 行，比独立假设估出来的行数差出四个数量级。
3. **数据集 C**：99% 的行满足 `y = x`，唯独 1% 的异常行打破规律，专门用来检验那些采样过浅就贸然推导函数依赖的策略。

把均匀表从一千万行灌到一亿行，远不如造出 A、B、C 这三组对照更能暴露基数估计和 Join 顺序的短板。

往下钻到执行引擎内部，暗礁则大多埋在物理状态切换的临界点 `B` 附近。造输入数据时，应该专门围着 `B - 1`、`B`、`B + 1` 做“骑墙扫描”：

- **向量批次（Batch Size，如 1024 或 2048 行）**：测空批次、恰好装满一整批，以及最后一批只剩孤零零 1 行的情况。
- **字符串内联边界（如 12 字节前缀内联）**：按 UTF-8 字节长度而不是字符个数，卡在 11、12、13 字节测多语言字符串的比较与哈希。
- **编码与哈希表切换**：卡在字典编码（Dictionary Encoding，用短整数编号代替重复值）退化为平坦向量的临界 NDV，以及哈希表触发扩容重哈希（Rehash）并伴随长冲突链的那一刻。
- **内存溢写（Spill）边界**：分别测算子内存刚好够用、第一次触发落盘，以及极端热点分组把溢写分区逼进递归二次落盘（Recursive Spill）的场景。

聊到物理路径，有一条规矩必须守住：宣称测了某个内部物理分支，就得拿出运行时计数器或执行计划签名当证据。类型宽度、内存分配器碎片和并发线程数都会把真实的溢写触发线推来推去，光说“我灌了十万行数据”根本不作数。如果跑完用例一看 `spill_bytes == 0`，这条测试只能诚实标成 `not_covered`（未触达目标路径），绝不能算作溢写分支通过。

---

## 四、跨出平坦关系表：复杂类型、向量过滤、增量维护与性能悬崖

现在的分析与湖仓引擎早就不再只处理平坦的整数和字符串了。一旦嵌套类型、半结构化 JSON、近似向量检索和增量物化视图挤进同一条查询，输入契约和结果比较器也得跟着一起升级。

### 4.1 嵌套类型与列式编码：固定逻辑边界值，轮换物理表示

在特性清单里勾上 `supports_array = true` 很容易，但真正把嵌套类型做扎实并不轻松。从语法解析、类型推导、列式字典编码、向量选择掩码（Selection Vector，用来标记批次里存活的行），一直到分组聚合落盘再读回，整条链路都不能丢状态。测 `Array`、`Map`、`Struct` 时，与其随机塞几万个普通整数列表，不如先钉死最容易让空值位图（Null Bitmap）坍缩的 8 个最小逻辑值：

```text
NULL               （整个列表字段为 SQL NULL）
[]                 （非空列表，但长度为 0）
[NULL]             （含 1 个空元素的列表，长度必须为 1）
[1, NULL, 1]       （混合重复值与空元素，保序且保重数）
NULL struct        （整个结构体为 SQL NULL）
{a: NULL}          （结构体本身非空，内部字段 a 为 NULL）
{a: []}            （结构体内嵌空列表）
{a: [NULL]}        （结构体内嵌含 NULL 的列表）
```

如果是 `JSON` 或 `Variant` 这类半结构化列，还要把字段缺失（Missing）、JSON 字面量 `null` 与外层 SQL `NULL` 严格分清。钉死这组逻辑值后，可以借鉴 [Velox Expression Fuzzer](https://facebookincubator.github.io/velox/develop/testing/expression-fuzzer.html) 和 [Aggregation / Window Fuzzer](https://facebookincubator.github.io/velox/develop/testing/fuzzer.html) 的打法：逻辑数据不动，强行轮换底层的物理表示和执行路径。同一批值，从内存常量构造跟从 Parquet 读进来结果一不一样？套上非连续过滤掩码和字典压缩后再做 `UNNEST` 一不一样？内存直接聚合跟触发 Spill 落盘合并后又一不一样？

配套的结果比较器同样得按数据库类型系统重写。如果测试脚本偷懒，把所有输出先 `toString()` 转成字符串再塞进集合（Set）比对，麻烦就大了。SQL `NULL`、字符串 `"null"` 和 JSON `null` 会糊成一锅粥，列表顺序和多重集重复次数也会被悄悄抹平。

### 4.2 非结构化链路与“向量 Top-K + 标量过滤”的顺序陷阱

数据库接上文本检索和向量索引后，从原始字节到最终返回行中间要穿好几道工序：`原始文档解码 → 分块与元数据绑定 → Embedding 向量化 → 索引构建与可见性控制 → 混合过滤检索`。端到端跑通一次检索，只说明整条管道没断。截断图片或非法 UTF-8 测的是解析器防御，文档删掉后还能被搜出来抓的是索引快照可见性 Bug。如果想把数据库自身逻辑和外部大模型服务的波动隔开，就必须冻结预生成的向量，别让上游 Embedding 模型的微小漂移背上存储引擎回退的黑锅。

在这条链路上，最容易被一个笼统的召回率（Recall）数字遮住的语义坑，是带标量过滤条件的近似最近邻检索（Filtered Vector Search）。只要接口向用户承诺“返回满足过滤条件 `predicate(v)` 的前 `K` 个最近邻”，正确的基准真值（Ground Truth）就必须在过滤后的合法候选子集上算出来：

$$\text{Candidates} = \{v \in D \mid \text{predicate}(v)\}, \qquad \text{Truth} = \operatorname{ExactTopK}(\text{Candidates}, q, \text{metric})$$

为什么不能偷懒，先从全局向量索引里捞出最近的 `K` 个点，再套上 `WHERE` 条件过滤（也就是后过滤，Post-filtering）？拿两个点就能看穿：点 `p1` 离查询向量距离为 `1`，但不满足权限或租户过滤条件；点 `p2` 距离为 `2`，满足过滤条件。当查询要 `K = 1` 时，`Filter(TopK(D, 1))` 先抓出 `p1` 再把它滤掉，直接吐出一个空集；符合契约的 `TopK(Filter(D), 1)` 则会老老实实返回 `p2`。

因此，向量检索测试最好拆成三层来核对。第一层是硬正确性：绝不返回越权、已删除或不满足 `WHERE` 谓词的脏数据。第二层是近似质量契约：在约定参数下，对照过滤后的精确真值统计 Recall 和结果不足率。第三层是退化边界：合法候选数少于 `K` 甚至为 0 时的分母处理、等距并列点的打破规则，以及索引后台重建期间的并发读写可见性。

### 4.3 增量计算的时间轴与性能测试的“幸存者偏差”

测到物化视图增量维护（IVM）或流式更新时，静态快照就不够用了，输入必须拉出一条带增删演进的时间轴。还是拿 `LEFT JOIN` 举例，插一次数据能跑通不算数，连续推完下面五步状态跃迁，才能摸出内部计数器的底细：

```text
S0：左表插入 (1)，右表为空             → 视图应输出补空行 (1, NULL)
S1：右表插入第 1 条匹配 (1, 7)         → 之前的补空行必须撤回，输出变为 (1, 7)
S2：右表再插入重复匹配 (1, 7)          → 多重集计数加一，输出两行 (1, 7)
S3：右表删除其中一条 (1, 7)            → 仍剩一条匹配，绝不能提前恢复 (1, NULL)
S4：右表删除最后一条匹配 (1, 7)        → 匹配归零，视图必须重新补回 (1, NULL)
```

每走完一步，都在相同的已提交快照水位上，把增量刷新后的视图内容和基表全量重算的多重集逐行对账。只要中间漏了一次撤回（Retraction）或者引用计数算歪了，马上就能抓住。

再看性能回归测试。它可以跟正确性测试共用同一批可重放用例，但在测量和缩减上要守四条更严的规矩：

1. **先验对错，再量快慢**：新版本快了 30% 却少吐一半数据，这是严重事故；反过来，修了漏算数据的 Bug 导致耗时变长，也不能糊里糊涂算成性能劣化。
2. **隔离缓存与系统漂移**：独立预热后，用基线和候选交替运行的 `ABBA` 配对测量（比如起步至少 10 组配对样本看方差，中位耗时比 `> 1.2` 且绝对增量 `> 50 ms` 再列入异常候选）。区分冷暖数据时留个心眼：光重启数据库进程，清不掉操作系统的 Page Cache。
3. **警惕超时删失与幸存者偏差**：如果基线跑 1 秒，新版本卡到 60 秒被强杀，这叫删失观测（Censored Observation，只知道真实耗时大于截断点）。此时只能记录“回退至少超过 60 倍下界”，既不能把 60 秒当成真实耗时，更不能在汇总时只挑双方都跑完的查询算几何平均加速比。把跑超时、跑崩的查询踢出分母，是性能报告里最常见的自欺欺人。
4. **缩减用例时守住触发条件**：正确性 Reducer 习惯疯狂删行删列，可性能悬崖往往依赖数据规模或倾斜度；十万行删成十行，溢写（Spill）没了，回退也跟着没了。所以性能 Reducer 的保留判据（Interestingness Predicate）必须同时锁死三件事：结果一致、耗时比值仍超阈值、目标物理路径或计数器依然命中。只在这些前提下二分裁剪无关分支，才能留下真正复现悬崖的最小实验。

把这些复杂类型、存储状态和系统边界收拢成一张检查表，平时排测试矩阵时就有了抓手。可以先按对角线做两两成对组合（Pairwise Coverage），再挑几组高危三元组（比如 `NULL × 字典编码 × 过滤掩码`、`Decimal × 两阶段聚合 × Spill`、`Outer Join × 空值敏感谓词 × Runtime Filter`）做重点覆盖：

| 引擎边界维度 | 必须区分的最小输入或状态 | 核心判定依据（Oracle） | 证明路径触达的运行证据 |
| --- | --- | --- | --- |
| **空值、数值与时区** | SQL `NULL`、空串、Decimal 极值/缩放、`NaN`/`±0`、夏令时跳变 | 方言契约 + TLP / 参考实现 | 实际输出类型、异常码与会话时区/排序规则记录 |
| **嵌套与半结构化类型** | `NULL`、`[]`、`[NULL]`、Missing 键、JSON `null` | 递归类型化比对 + 跨物理表示差分 | Null Bitmap 未坍缩，Flat/Dictionary 编码均命中 |
| **列式算子、内存与调度** | 非连续 Selection Vector、空窗口帧、Spill、提前取消的 `LIMIT` | 单/多阶段计划差分 + 资源回收不变量 | `spill_bytes > 0`、取消/重试计数器与内存回落 |
| **外表、索引与分布式恢复** | 截断 Parquet、Schema 演进、MV 并发刷新、Worker 崩溃重放 | 独立 Reader / 基表重算 / 事务历史检查器 | 快照水位一致，故障恢复后无脏文件或重复提交副作用 |

---

## 五、LLM 时代的模糊测试：让模型补齐语法盲区，把裁决权留给确定性工具

手工给每种数据库方言写一套覆盖几百个内置函数、窗口帧语法和专有扩展的随机生成器，维护起来非常吃力。这两年大模型进入数据库测试领域，几项代表工作正好切中了不同的痛点：

- **拓宽分析负载形态（[SQLStorm，PVLDB 2025](https://db.in.tum.de/~schmidt/papers/sqlstorm.pdf)）**：用大模型在真实数据集上合成了 18,251 条复杂分析查询，跳出了传统基准几十个固定模板的同质化计划，用来压测解析、优化与执行多样性很顺手。
- **自动适配多引擎方言（[SQLancer++](https://arxiv.org/abs/2503.21424v2)）**：通过与目标数据库交互试探哪些语法受支持，明显压低了为新引擎手写生成器的门槛。
- **往成熟测试器里注入缺失特征（[ShQveL](https://arxiv.org/abs/2505.02012v2)）**：不让模型漫无目的地瞎编整条查询，而是用带占位槽位的 SQL 草图（SQL Sketch），把模型合成的新函数和语法片段塞进现有的变形测试循环。作者在论文里报告，这套办法在 5 个主流 DBMS 里找出了 55 个未知 Bug，其中 50 个获官方修复。
- **探索长期被冷落的运维与状态特性（[FuzzySQL](https://arxiv.org/abs/2602.19490)）**：专挑 GTID 复制、存储过程、`KILL` 并发中断这类传统 SQL 生成器很少碰到的状态序列，结合变异修复和崩溃重放去挖深层故障。

把这些思路放回真实的工程流水线里，核心架构原则其实就一句：让大模型干它擅长的“读文档提假设、补齐语法盲区”，把“绑定约束、执行度量与对错裁决”牢牢留在确定性程序手里。绝不能既让模型出题，又让模型凭语感批卷子。一旦沙箱执行触发了判定器违例或崩溃，就交给 AST 感知的缩减器（如 `C-Reduce` 或 Delta Debugging），在锁死失效判据的前提下剥掉无关语法分支，沉淀出最小可复现用例：

![LLM 引导的模糊测试与确定性缩减闭环](/images/diagrams/dbres-llm-fuzz-reduce-loop.svg)

举个很实在的用法：假如团队刚重构了 `HashAggregate` 中间状态的序列化代码，与其笼统地让模型“生成一万条复杂 SQL”，不如把状态结构定义、合并约束和溢写触发条件直接喂给它。然后定向要求它生成 SQL Sketch，去覆盖全 `NULL` 分组、空分区、超长变长键和高精度 Decimal 溢写合并。

不过这套协同闭环落地时，藏着一个很隐蔽的反模式：为了修通语法，把测试目标给修没了。设想我们本来要测 `JSON 路径提取 + 窗口函数 + LEFT JOIN` 的组合边界，初版 SQL 报了个绑定错误。如果自动修复循环只拿“查询跑成功（Exit Code 0）”当奖励，模型最省事的做法就是删掉报错的 JSON 和窗口子句，把它改写成一句人畜无害的 `SELECT k FROM t`。表面上看有效执行率飙到了 99%，其实高危交互分支一次都没碰到。

要堵住这个漏洞，每条下发给生成和修复环节的任务都必须锁死覆盖不变量。比如强制校验执行计划与运行指标同时命中 `nested_projection`、`left_outer_join` 和 `spill_bytes > 0`；实在修不通就诚实记作 `not_covered`，绝不靠删条件刷绿灯。同样，评估引入 LLM 到底划不划算，也要在同等 CPU 墙钟预算（另计 Token 账单）下，跟纯手写生成器做消融对照（Ablation）。同时按时间切分隔离历史公开 Issue，防止模型靠背题刷分。算账只认两样东西：新增的有效物理分支，以及去重后的独立根因缺陷数。最后把抓到 Bug 的最小复现包固化成静态文件，日常 CI 只跑确定性构件，不用每次提交都去调大模型。

---

## 六、把探索沉淀为工程资产：契约清单、比较器与分池演进

当测试从一次性找茬变成长期运转的基础设施，沉淀下来的每条回归用例都应该自带一份自包含的契约清单（Manifest），把输入哈希、语义前提、判定方式和必中的运行证据绑在一起：

```yaml
id: outer-join-null-extension-001
intent: predicate-pushdown-must-preserve-null-extension
engine:
  version: "<commit-or-release>"
inputs:
  setup: setup.sql
  query: query.sql
  data_sha256: "<hash>"
semantics:
  result: typed-bag
  deterministic: true
  preconditions: [fixed-snapshot, no-volatile-functions]
oracle:
  kind: explicit-expected
  expected: expected.json
coverage:
  required: [left-outer-join, nullable-right-output, null-accepting-predicate]
execution:
  seed: 17
  timeout_seconds: 30
artifacts: [logical-plan.json, physical-plan.json, profile.json, engine.log]
```

有了这份契约，整套测试底座靠三块基石维持日常运转：

1. **细粒度结论分类与类型化比较器**：别再用非黑即白的 `0 / 1` 退出码一概而论，明确拆出 `pass / result_mismatch / unexpected_error / crash / timeout / expected_rejection / not_covered / inconclusive`。无序查询默认按保留重数的类型化多重集（Typed Multiset）精确比对；带 `ORDER BY` 且存在并列值（Ties）时，校验等价组内的合法排列或补齐决胜键；浮点数则要区分精确位级契约与允许重排误差的聚合计算，别一刀切套个粗糙的 `epsilon` 盖住精度事故。
2. **按预算切分四个测试池**：
   - **语义核心池（每次提交必跑）**：几行小表、毫秒级跑完，带上明确预期答案和历史修复回归，追求零噪点快速定位。
   - **功能组合池（PR 或每晚定时）**：跑 TLP/NoREC 变形验证、列式编码轮换和计划变体差分，强制核验覆盖证据。
   - **性能鲁棒性池（独占隔离硬件）**：跑冻结的 Benchmark 代表子集、列间相关性对照和内存阈值骑墙扫描，留存原始配对样本与资源画像。
   - **开放探索池（受预算约束的后台长任务）**：持续跑覆盖率引导的 Fuzzer、LLM Sketch 合成和故障注入序列，专职找未知缺陷。
3. **用变异测试（Mutation Testing）反测判定器自身**：测试套件全绿，到底是因为内核真没毛病，还是因为判定器坏了？定期在测试环境里故意注释掉一条 `null-safe` 保护、故意漏掉 TLP 的 `IS NULL` 分区，或者把多重集比较器偷偷改成去重集合。如果对应的测试池没有立刻变红报警，要么是数据压根没激活分支，要么是 Oracle 自己留了窟窿。

如果团队打算从零搭这套体系，最务实的节奏并不是一上来铺大摊子接大模型。挑一个高风险语义切面起步就够了，比如 Outer Join + NULL + Runtime Filter，或者嵌套类型 + 两阶段聚合 + Spill。先手写十几个两三行的小表反例，把 `typed-bag` 比较器打通；接着接上一个公开 Benchmark 子集与 TLP/算子差分判定器，把相关性参数和路径命中证据跑顺。等这块确定性底座立稳了，最后再请 LLM 来补齐未覆盖的函数和语法组合，拿实打实的独立新缺陷数去验投入产出。

---

## 参考资料与推荐阅读顺序

如果想把这套机制的来龙去脉顺一遍，可以按下面五步往下读：

1. **变形判定入门**：先看 [NoREC（ESEC/FSE 2020）](https://arxiv.org/abs/2007.08292) 和 [TLP（OOPSLA 2020）](https://www.research-collection.ethz.ch/bitstream/20.500.11850/456967/2/3428279.pdf)，弄明白没有标准答案时怎么靠三值逻辑与代数重写抓逻辑错数。
2. **SQL 层与算子层双轮驱动**：对照 [SQLancer](https://github.com/sqlancer/sqlancer)（含 [PQS](https://www.usenix.org/conference/osdi20/presentation/rigger)、[DQP](https://nus-test.github.io/publication/2024-sigmod-dqp/)、[CODDTest](https://github.com/sqlancer/sqlancer/pull/1054)）与 [Velox Expression](https://facebookincubator.github.io/velox/develop/testing/expression-fuzzer.html) / [Aggregation & Window Fuzzer](https://facebookincubator.github.io/velox/develop/testing/fuzzer.html)，体会高层 SQL 等价变换和底层向量物理表示差分的分工。
3. **多元判定扩展**：继续读 [SemConT](https://arxiv.org/abs/2406.09469)、[EET（OSDI 2024）](https://www.usenix.org/conference/osdi24/presentation/jiang) 和 [Jepsen](https://github.com/jepsen-io/jepsen) / [Elle](https://github.com/jepsen-io/elle) / [OSDI 2023 事务图判定器](https://www.usenix.org/conference/osdi23/presentation/jiang)，补齐形式化语义模型、子表达式变换与并发事务历史验证。
4. **性能悬崖与负载多样性**：结合 [APOLLO](https://github.com/sslab-gatech/apollo)、[CERT](https://arxiv.org/abs/2306.00355) 与 [SQLStorm（PVLDB 2025）](https://db.in.tum.de/~schmidt/papers/sqlstorm.pdf)，把基数单调性检查、性能回退缩减和大规模负载构造串起来。
5. **LLM 协同探索前沿**：对比 [SQLancer++ v2](https://arxiv.org/abs/2503.21424v2)、[ShQveL v2](https://arxiv.org/abs/2505.02012v2) 与 [FuzzySQL](https://arxiv.org/abs/2602.19490)，看清方言自适应探测、SQL Sketch 特征合成和运维状态序列探索各自的边界。

---

> **调研基线与小域验证说明**：本文公开文献与开源项目资料检索截至 2026-09-18。文中引用的五组最小语义反例（TLP/NoREC 三值分区与空表 `COALESCE`、Outer Join 提前下推补 `NULL`、`NOT IN` 与 `NOT EXISTS` 遇 `NULL` 差异、Outer Join 五步增删状态跃迁、`Filter` 与 `Top-K` 先后顺序反例）已于 2026-10-07 使用 Python 标准库内存 SQLite（`3.51.3`）完成多重集语义核验与遗漏 `UNKNOWN` 分支/去重的负向回归检查；`SQLancer++`、`ShQveL`、`FuzzySQL` 依据论文描述讨论其架构机制，未在本地复现实验原型，第六节中的测试清单与分池方案为基于上述工作的工程落地设计。
