---
title: "从执行反馈到深度基数估计：DB2 LEO/ASC、Oracle 自动调优、AQP 与 Naru/NeuroCard 演进"
slug: "db-papers-adaptive-tuning-and-learned-cardinality"
date: 2026-10-22T12:40:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "自适应查询处理", "基数估计", "自动调优"]
series: ["数据库经典论文精读"]
description: "拆解多表连接中单列直方图误差放大万倍的根因，沿执行反馈（DB2 LEO/ASC）、自动调优（Oracle）、运行期自适应（AQP）到深度自回归模型（Naru/NeuroCard）梳理基数估计的演进与成本边界。"
---

> 本系列第 5/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：数据摘要与概率计数]({{< relref "2026-10-22-db-papers-histograms-synopses-and-sketches.md" >}}) · [下一篇：查询执行范式演进]({{< relref "2026-10-22-db-papers-query-execution-vectorization-and-jit.md" >}})

上一篇聊到，等深直方图、小波摘要和概率计数器（Sketch）用几 KB 内存就能把单列分布刻画得很准。但真放到生产库里，哪怕每张表、每一列刚跑完 `ANALYZE`，单列直方图几乎没有误差，事情照样会失控。一条只连了 4 到 5 张表的分析查询，基数估计（Cardinality Estimation，即优化器对中间结果行数的预估）依然常常偏离真实行数 \(10^3\) 到 \(10^4\) 倍。

这并不是直方图桶数太少造成的细节瑕疵。传统基于代价的优化器（Cost-Based Optimizer, CBO）为了把统计目录的维护开销压在常数级，在概率建模底层放进了两条很容易失真的简化假设。下面先在白板上算一笔具体的账，看清误差是怎么滚大的。

---

## 一、为什么单表直方图在三到五次连接后误差会放大一万倍？

先拿交通事故登记库（DMV / `ACCIDENTS`）里一条很朴素的四表关联查询来算。我们要查的是“在多伦多市驾驶本田雅阁（Honda Accord）且车主年龄低于 25 岁的夜间事故记录”，涉及车辆表 `Car`、车主表 `Owner`、地区表 `Demographics` 和事故表 `Accident`。

哪怕每一列的单列统计完全准确，传统优化器把多个条件拼成联合选择率时，也会连续踩中两条失真假设：

1. **属性值独立假设（Attribute Value Independence, `AVI`）**：在 `Car` 表里，`MAKE = 'Honda'` 占 \(10\%\)，`MODEL = 'Accord'` 占 \(2\%\)。优化器默认两列互不相干，直接相乘得到 \(0.10 \times 0.02 = 0.002\)。可现实中只要车型是 `Accord`，品牌几乎 \(100\%\) 是 `Honda`，真实联合选择率就是 \(0.02\)，光单表两列过滤就已经低估了 \(10\) 倍。同样的事发生在 `Demographics` 表上，`COUNTRY = 'Canada' AND CITY = 'Toronto'` 也会因为函数依赖再低估 \(10\) 倍。
2. **连接均匀性与包含假设（Join Uniformity & Containment）**：跨越外键连接 `Car ⋈ Owner ⋈ Accident` 时，优化器默认两张表的连接键均匀匹配、彼此独立，按如下公式估算连接行数：
   $$\widehat{|R \bowtie S|} \approx \frac{|R| \cdot |S|}{\max\big(\text{NDV}(R.k),\; \text{NDV}(S.k)\big)}$$
   但在真实数据里，“年轻车主 + 特定车型 + 夜间驾驶”在事故表里能对上的记录数（即连接扇出 Fanout）远高于全表均值。高频连接键和过滤条件之间存在强烈的跨表共现偏斜，每跨过一次连接，乘法误差就再放大 \(5 \sim 10\) 倍。

仅仅经过两次表内函数依赖和三次外键连接，逐层累乘的偏差到了查询树顶端就会失控：

| 算子阶段与谓词/连接步骤 | 传统 CBO 独立/均匀假设估计 | 真实数据共现基数 | 累计低估倍数 | 诱发的错误物理算子决策 |
| :--- | :---: | :---: | :---: | :--- |
| **1. `Car` 表过滤**：`MAKE='Honda' AND MODEL='Accord'` | \(100\text{K} \times 0.10 \times 0.02 = 200\) | \(2{,}000\) | \(10\times\) | 误判为极小驱动集，优先走二级索引随机回表 |
| **2. `Demographics` 过滤**：`COUNTRY='Canada' AND CITY='Toronto'` | \(50\text{K} \times 0.10 \times 0.01 = 50\) | \(500\) | \(10\times\)（各自低估） | 误估维度过滤结果可全驻留寄存器/L1 缓存 |
| **3. 连接 `Car ⋈ Owner`**（年轻车主偏好特定车型） | \(\approx 25\) | \(2{,}000\) | \(80\times\) | 放弃 `Hash Join`，继续沿用 `Index NLJ` 逐行探测 |
| **4. 再连接 `⋈ Demographics`**（城市人口与车型分布偏斜） | \(\approx 3\) | \(2{,}400\) | \(800\times\) | 把实际膨胀的一侧错误选作内存哈希 Build 端 |
| **5. 最终连接 `⋈ Accident`**（高风险时段高频出险扇出） | **\(\approx 52\) 行** | **\(500{,}000\) 行** | **\(\approx 9{,}600\times\)** | **50 万次随机索引回表 + 哈希溢出落盘风暴** |

对搜索算法来说，把 50 万行中间结果错估成 52 行代价很大。优化器会放心选出逐行随机回表的 `Index Nested-Loop Join`，或者把实际有 50 万行的那一侧塞进内存做 `Hash Join` 的 Build 表。原本 1 秒扫完的顺序流，就这样退化成持续数十分钟的随机 I/O 和落盘。

面对多维联合分布带来的组合难题，工业界和学术界在过去二十年里走出三条不同的解法。

- **路线一：查询间执行反馈与自治调优（Inter-Query Feedback & Autonomic Tuning）**。承认静态单列公式会算错，干脆拿已跑完查询的真实算子行数，或者用后台分钟级采样试跑，去生成选择率补偿因子（DB2 `LEO`、Oracle `SQL Profile`）；更进一步，则是自动识别相关列、后台调度列组统计收集（DB2 `ASC`）与全局瓶颈诊断（Oracle `ADDM`）。
- **路线二：查询内中途自适应执行（Intra-Query Adaptive Query Processing, `AQP`）**。不等当前慢查询跑完再去救下一条，而是在这条查询执行中途监测真实行数。一旦发现偏离了原计划的稳健区间，就当场重编剩余子图、迁移算子状态，甚至用 `Eddies` 动态决定每一行元组先走哪个算子。
- **路线三：深度自回归联合分布学习（Deep Autoregressive Cardinality Estimation）**。不再给独立假设打补丁，而是直接用深度自回归网络（`Naru`）和无环全外连接均匀采样加扇出除权（`NeuroCard`），去显式拟合单表乃至跨表的联合概率分布。

![反馈修正、自治统计维护与中途 AQP 闭环对比](/images/diagrams/paper-ce-feedback-vs-aqp-loop.svg)

深入七篇经典论文之前，先用一张对照表标出它们各自的介入时机、核心手段和工程边界：

| 论文与系统 | 所属路线 | 介入时机 | 核心机制 | 运行时开销 | 主要工程边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **#50 DB2 LEO** (VLDB'01) | 查询间反馈 | 执行后异步回填 | 保存 `QEP skeleton`，按算子实测行数写二层调整目录 | 计数器监控 \(< 5\%\) | 索引范围扫描与早停连接会截断观测；局部补丁易引发最大熵一致性冲突 |
| **#08 DB2 ASC** (VLDB'04) | 自治统计维护 | 变更触发 + 反馈驱动 | `AA` 页采样算 CDF 面积差 + `QFA` 识别相关列并限流跑 `RUNSTATS` | 监控 \(1\%\sim 2\%\)，前台减速 \(\le 7\%\) | 小比例剧烈篡改（\(<10\%\) 行）会绕过 `DAC`，须靠首次慢查询触发反馈 |
| **#38 Oracle ADDM** (CIDR'05) | 全局根因诊断 | 快照窗口周期诊断 | 以 `DB Time` 统一 CPU/等待度量，在 DAG 上按父子包含律剪枝 | 全套自治特性约 \(3\%\) | 聚焦实例级瓶颈定位，复杂 SQL 本身的基数纠偏需转交 `ATO` |
| **#39 Oracle SQL Tuning** (VLDB'04) | 离线/后台深度调优 | 分钟级调优窗口 | 动态采样 + 片段试跑验证中间基数，下发免改 SQL 的 `SQL Profile` | 后台调优，零侵入业务文本 | 语义不等价改写仍需人工确认；连接爆炸极端子图试跑受时间预算约束 |
| **#07 AQP Looking Glass** (CIDR'05) | 查询内中途自适应 | 单条查询执行中途 | 拆解 Plan-based 重优化与 `Eddies` 路由，提出主动重优化防震荡 | 取决于物化检查点与探测比例 | 极易陷入未执行分支的“观测盲区”，重度有状态连接中途切换有震荡风险 |
| **#48 Naru** (PVLDB'19) | 单表深度自回归 | 离线训练 + 编译期推理 | 链式法则无损分解 \(\prod P(X_i\mid X_{<i})\) + 渐进重要性采样算范围查询 | GPU 推理约 \(5\sim 10\text{ ms}\) | 仅限单表；高频数据追加若不重训会导致分区尾部估计迅速退化 |
| **#51 NeuroCard** (PVLDB'21) | 跨表深度自回归 | DP 采样训练 + 编译期推理 | 树形 DP 全外连接均匀采样 + `Indicator` 过滤与逐路径 `Fanout` 除权 | 数 MB 至数百 MB 模型，毫秒级 | 仅原生覆盖无环等值连接 Schema；自连接、环路连接与纯 CPU 低延迟仍受限 |

---

## 二、DB2 的两代自学习闭环：从 LEO 计划骨骼校正到 ASC 双引擎统计自治

### 1. DB2 LEO：执行算子真实计数如何反哺下一次编译？ {#paper-50}

2001 年，IBM Almaden 团队在 **LEO（DB2's LEarning Optimizer）** 里问了一个非常直白的问题。数据库每天都在真正执行海量查询，每个物理算子到底吐出了多少行，本来就是现成的副产品。那为什么优化器昨天在这个谓词上算错了，今天还要照着错账再走一遍？

- **论文信息**：Michael Stillger, Guy Lohman, Volker Markl, Mokhtar Kandil, *LEO – DB2’s LEarning Optimizer*, VLDB 2001 · [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/leo-%E2%80%93-db2%E2%80%99s-learning-optimizer.pdf)（核心架构与 `QEP skeleton` 见 PDF p. 3 `Figure 1–2`，偏斜修正曲线见 p. 7 `Figure 4–6`，动态负载计划翻转见 p. 9 `Figure 9`）。

LEO 的做法是在传统“编译—执行”路径旁边挂出一条四段式异步闭环。编译期，它把优化器的基数预估快照裁成一份只留算子结构和预估值的轻量文件，称为计划骨骼（`QEP skeleton`），落盘保存。执行期，它在代码片段（`section`）的算子出口挂上行计数器。等系统空闲时，后台守护进程拿 `skeleton` 里的预测值和实测行数逐一比对，算出乘法形式的调整因子（Adjustment Factor）。这些调整因子会写进独立的二层系统表（`LEO_TABLES`、`LEO_COLUMNS`、`LEO_JOINS`），绝不直接覆写 `RUNSTATS` 产出的基础统计表。

把补丁存在二层目录里，会立刻引出一个容易写错的数学细节：怎么防止调整因子在多轮反馈里越乘越大？假设基表统计给出的基础选择率是 \(\text{stats} = 0.25\)，上一轮 LEO 已经挂了一个 \(\text{old\_adj} = 2.0\) 的补丁，所以本轮编译预测的选择率是 \(\text{old\_est} = 0.25 \times 2.0 = 0.50\)。结果这回实测真实选择率是 \(\text{act} = 0.60\)，相对误差 \(|0.50 - 0.60|/0.60 \approx 16.7\%\)，超过了 \(5\%\) 的更新阈值。因为二层目录始终锚定在未修改的基础统计 \(\text{stats}\) 上，新因子必须先把旧补丁剥掉：

$$\text{adj} = \frac{\text{act}}{\text{stats}} = \frac{\text{act} \times \text{old\_adj}}{\text{old\_est}} = \frac{0.60 \times 2.0}{0.50} = 2.4$$

这样下一轮编译读取 \(0.25 \times 2.4 = 0.60\)，一步收敛，不会在旧结果上重复叠乘。如果遇到范围谓词或直方图分位点修正，LEO 还要检查斜率单调性，防止局部补丁把累积分布曲线拗出负概率。

> "LEO is not a replacement for statistics, but a rather a complement: LEO gives the most improvement to the modeling of queries that are either repetitive or are similar to earlier queries, i.e., queries for which the optimizer’s model exploits the same statistical information." *(PDF p. 5)*

不过，读这篇论文最有价值的地方，反而是作者坦诚摊开的“观测盲区”和“补丁冲突”。第一处盲区是索引范围截断（`IXSCAN` Start/Stop Key）。当 `PRICE BETWEEN 100 AND 200` 直接充当 B+ 树索引的起止键时，存储引擎压根没碰区间之外的叶子页。计数器只能拿到过滤后的行数，反推不出基表的真实总行数 \(|T|\)。

第二处盲区是合并连接的短路早停（`Merge Join` Early-Out）。只要左输入提前耗尽，算子就会立刻停拉右输入，导致右支路计数器停在半截残值上。除非右支路底下恰好横着排序或物化算子（`SORT` / `TEMP` Dam），已经把右表全量消费完了，否则这段计数不能拿来当真值。

第三处问题更本质，是局部调整因子之间的概率公理冲突（Maximum-Entropy Tension）。假设历史查询先后测出 \(P(A=1) = 0.4\)、\(P(B=1) = 0.5\)，以及合取条件 \(P(A=1 \land B=1) = 0.35\)，并都记进了调整表。下一次编译一条没跑过的补集查询 `WHERE A=1 AND B<>1` 时，若优化器对未记录的子区间仍按独立公式 \(0.4 \times (1 - 0.5) = 0.20\) 估算，两者相加就成了 \(0.35 + 0.20 = 0.55 > P(A=1) = 0.40\)，概率总和直接穿帮。这也直接促使 Markl、Haas 等人后来在 DB2 里引入最大熵原理（Maximum Entropy）：把已知局部反馈当作线性约束，在保证概率守恒的前提下，解出一组最不附加额外臆测的全局联合分布。

> "Our performance measurements on a 10 GB TPC-H database [TPC00] show that for our prototype of LEO the monitoring overhead is below 5% of the total query execution time, and therefore may be neglected for most applications." *(PDF p. 9)*

在 10 GB TPC-H（Q2、Q14 串行与 SMP）实测中，LEO 的运行时监控开销始终低于 \(5\%\)。论文 PDF p. 8–9 `Figure 9` 的动态偏斜案例很直观：促销季更新数据后，过滤条件 `X` 的实际命中数涨到 `21,623` 行，另一侧条件 `Y` 涨到 `17,949` 行，但旧统计表还停在百行量级。

```text
// 第 1 次执行（依据陈旧 RUNSTATS）：严重低估导致误选嵌套循环 + 二级索引随机回表
NLJOIN (est = 142, act = 18,450)        // LEO 守护进程捕获百倍偏差，回填二层目录
  outer: IXSCAN Tab_A [X = 'DEC_PROMO'] (est = 120, act = 21,623)  => adj_X = 180.2
  inner: IXSCAN Tab_B [Y = 'GIFT_CARD'] (est = 95,  act = 17,949)  => adj_Y = 188.9

// 第 2 次重编译同族查询（叠加 LEO_COLUMNS 调整因子后）：自动切换为顺序表扫 + 哈希连接
HSJOIN (est = 18,450)                   // 端到端执行速度直接提升 14 倍！
  build: TBSCAN Tab_B (est = 17,949)
  probe: TBSCAN Tab_A (est = 21,623)
```

还需要注意一个边界：对于已经静态编译并驻留在包缓存（Package Cache）里的老计划，2001 年原型版 LEO 不会在执行中途强行重绑，只能留给后续新编译或显式重绑定生效。至于怎么把全库统计信息的更新管起来，接力棒很快交给了下一代系统 ASC。

### 2. DB2 UDB ASC：主动变更检测与查询反馈驱动的列组统计收集 {#paper-08}

LEO 证明了执行反馈确实管用，但在生产库里全靠零散的局部调整因子去补陈旧的基础统计，终究只是权宜之计。如果底层表刚批量导入百万行新分区，或者某两列本来就存在稳定的函数依赖，攒一万条容易打架的局部补丁显然不是办法。更治本的做法，是让数据库自己在合适时机，针对正确的列与列组（Column Group）重跑 `RUNSTATS`。这就是三年后落地在 DB2 UDB v8.2 里的 **ASC（Automated Statistics Collection）**。

- **论文信息**：Ashraf Aboulnaga, Peter J. Haas, Mokhtar Kandil, Sam Lightstone, Guy Lohman, Volker Markl, Ivan Popivanov, Vijayshankar Raman, *Automated Statistics Collection in DB2 UDB*, VLDB 2004 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/automated-statistics-collection-in-db2-udb.pdf)（双闭环架构见 PDF p. 3 `Figure 1`，CDF 面积差扫描见 p. 4 `Figure 2–3`，`ACCIDENTS` 案例响应时间见 p. 10 `Figure 10–11`）。

ASC 在架构上把“要收集哪些统计”（持久化在 `SYSSTAT.PROFILE`）和“统计值本身”分了家。它用两套互补的分析引擎去喂养同一个后台 `RUNSTATS` 调度器。调度器把任务分成五级优先级（`critical > urgent > pressing > needed > useful`），并在非维护窗口里靠自适应休眠限流，把前台查询减速压在 \(\sim 7\%\) 以内。

第一套引擎负责主动预防，叫 **Activity Analyzer（`AA`）**，专门防止批量写入后新查询一上来就选错计划。为了不盲目重扫全库，它设了两道筛子。第一道是内存计数器检查器 `DAC`（Data-Activity Checker），只筛出增删改（UDI）累计超过 \(\tau\%\)（默认 \(\tau = 10\)）的活跃表。过关的表再交给变更分析器 `CA`（Change Analyzer），随机抽约 **2,000 页**做页级伯努利抽样（Page-level Bernoulli Sampling）。抽完后，它把样本经验累积分布 \(e_S\) 和目录里的旧分位数分布 \(e_R\) 叠在一起，用扫描线算两条曲线中间夹出的归一化 \(L_1\) 面积差：

$$\text{change} = \frac{1}{u - l}\int_{l}^{u} \big|e_R(C \le v) - e_S(C \le v)\big|\,dv > \theta$$

面积差超过阈值 \(\theta\)，才说明数据分布真的变了，值得排进重算队列。但作者也清楚指出主动抽样的盲区：如果业务只改了不到 \(10\%\) 的行，却把这批行的状态码全改成了热点值，或者表压根没动、纯粹因为两列强相关导致 `AVI` 算错，`AA` 是看不见的。

> "The current implementation of DAC uses a value of τ = 10. It is possible that in some unusual cases a small number of records in a given table are changed, but the data values in these records are altered so drastically that query performance is affected. In this case, the table may not be detected by the DAC, and hence the AA." *(PDF p. 4)*

> "We have found that a sample consisting of about 2000 pages of table data, selected using page-level Bernoulli sampling, provides sufficient statistical precision for our purposes; see [PIHS96, IMHB04]." *(PDF p. 5)*

这时就要靠第二套引擎 **Query Feedback Analyzer（`QFA`）** 补位。它延续了 LEO 的查询反馈仓库（`QFW`），下面挂着表基数分析器 `TCA` 与简单谓词分析器 `SPA`（用来动态扩充高频值个数 \(K \leftarrow \min(m+n, \beta)\)）。其中最关键的组件是相关性分析器 `COA`（Correlation Analyzer）。当 `QFW` 在一张 \(m\) 行的表上攒下两列的单列实测计数 \(\alpha_1, \alpha_2\) 和合取实测计数 \(\alpha_{12}\) 后，`COA` 直接检查独立性比值是否落出容忍带 \([1-\Theta, 1+\Theta]\)：

$$1 - \Theta \le \frac{\alpha_{12}\cdot m}{\alpha_1 \cdot \alpha_2} \le 1 + \Theta$$

一旦越界，`COA` 就按绝对误差 \(|\alpha_{12} - \alpha_1\alpha_2/m|\) 排队，自动把这对列写入 `SYSSTAT.PROFILE` 的列组（Column Group）清单，交由后台 `RUNSTATS` 长期固化。

论文在 1.5 GB 四表 `ACCIDENTS` 库（含 `(COUNTRY3, CITY)` 与 `(MAKE, MODEL)` 强相关列对）上做的五阶段实验很说明问题（PDF p. 10 `Figure 10–11`）：

| 实验阶段与统计状态 | Query 10 耗时（强列组相关） | Query 11 耗时（范围与基数漂移） | 触发的核心因果机制 |
| :--- | :---: | :---: | :--- |
| **A. 空统计初始态（默认目录值）** | `21.8 s` | `46.2 s` | 缺省均匀假设歪打正着避开了极端坏计划 |
| **B. 仅刷新单列基础统计** | `> 100 s`（显著退化） | `20.1 s` | 单列频率越精确，独立相乘后的联合选择率反而低估得更离谱，诱使优化器误选嵌套循环 |
| **C. 批量灌入加拿大事故记录后（未重跑统计）** | `> 100 s` | `> 900 s` | 表行数与城市分布剧烈漂移，两类查询双双雪崩 |
| **D. 仅开启主动变更引擎 `AA`** | `130.5 s` | `20.4 s` | `DAC + CA` 捕捉到 UDI 与 CDF 面积差，救回单列漂移的 Q11，但看不见跨列函数依赖 |
| **E. 开启 `AA + QFA` 全闭环** | **`13.1 s`** | **`18.1 s`** | `COA` 识别联合误差并写入 `SYSSTAT.PROFILE`，后台补齐列组统计后两类查询同时收敛 |

这组对照里有个容易忽略的反直觉结论：在强相关列上，光顾着把单列直方图刷得更准，非但救不了联合基数，还可能破坏原本的误差对冲，让查询从 21.8 秒退化到超过 100 秒。只有把主动页抽样（`AA`）和反馈相关性挖掘（`QFA`）搭在一起，才能用 \(1\%\sim 2\%\) 的监控开销、不到 1 分钟分析两万条历史查询的代价，把两类漂移同时兜住。

---

## 三、Oracle 10g 的全局诊断树与非侵入式 SQL Profile

在 DB2 打磨 LEO 与 ASC 的同一时期，Oracle 10g 团队从企业级运维的另一个现场切入。在跑着成百上千并发会话的商业 ERP（如 SAP、Siebel）生产库里，DBA 第一眼看到的往往不是“某条 SQL 少算了 100 倍行数”。满屏跳出来的是互相打架的局部指标：缓冲区命中率 \(99\%\)、平均磁盘响应 \(8\text{ ms}\)、每秒软解析两万次。

就算好不容易顺藤摸瓜揪出了一条慢 SQL，麻烦还没完。外购商业软件往往严禁改写哪怕一个字符的 SQL 源码，所以不能往里加 Hint；而用执行计划大纲（Plan Outline）把计划写死，过几个月数据翻倍后又容易埋雷。针对这两个现实约束，Oracle 用 **ADDM** 和 **Automatic SQL Tuning** 拼出了一套双层解法。

### 3. Oracle ADDM：用统一货币 DB Time 剪枝全局根因诊断树 {#paper-38}

如果存储、解析、缓存各自上报一套不能换算的比率指标，自动诊断工具最后只能变成一堆互相打架的阈值告警。Oracle 10g 在 **ADDM（Automatic Database Diagnostic Monitor）** 里干的第一件事，就是给全库确立唯一的性能度量“硬通货”：**数据库时间（`DB Time`）**。

- **论文信息**：Karl Dias, Mark Ramacher, Uri Shaft, Venkateshwaran Venkataramani, Graham Wood, *Automatic Performance Diagnosis and Tuning in Oracle*, CIDR 2005 · [原始 PDF（共 11 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/diagnosis-and-tuning/automatic-performance-diagnosis-and-tuning-in-oracle.pdf)（`DB Time` 定义见 PDF p. 3 `Figure 1–2`，`DBTime-graph` 见 p. 5 `Figure 3`，`ASH` 采样与闭环见 p. 6 & p. 9）。

`DB Time` 的口径非常干净：它只统计数据库服务器花在响应前台用户请求上的累计时间（CPU 执行时间加各类非空闲等待时间），剔除客户端思考和网络往返耗时。后台刷脏页或归档进程本身不直接算进 `DB Time`；只有当它们抢锁或拖慢 I/O、间接卡住前台会话时，那部分影响才会自然折算到前台 `DB Time` 上。面对并行查询（Parallel Query），框架还会扣掉进程间协调等待，避免重复记账。

> "One of the things that makes performance tuning difficult is that the performance of different components of the database is often measured using unrelated metrics like buffer hit-ratio, transactions per second and average I/O latency. Such unrelated metrics make it infeasible to weigh the performance impact of one component of the database with the impact of others components." *(PDF p. 2)*

有了统一货币，Oracle 围绕“极低侵入原则”搭起 `Observe -> Diagnose -> Resolve` 闭环。采集端用两层互补手段避开全局重锁。一层是每小时持久化的 `AWR` 快照，只记录无锁单调递增的累积计数器 \(C(t)\)。另一层是内存环形缓冲区 `ASH`（Active Session History），每秒对活动会话抽样一次，采样间隔比分析窗口小两个数量级以上，专门捕快照间的短时尖峰。

分析端 `ADDM` 则基于这些数据建起一棵覆盖“连接建立 / 硬软解析 / SQL 执行 / 事务提交”以及 700 多种等待事件的有向无环图，称为 **`DBTime-graph`**。这棵图成立的关键在于严格的父子时间包含律（Parent-Child Containment）：任意子节点 \(v\) 归属的数据库时间，必定是它每一个父节点 \(u \in \text{Parents}(v)\) 的子集：

$$\forall u \in \text{Parents}(v), \qquad \text{DBTime}(v) \subseteq \text{DBTime}(u), \qquad \Delta C(t_1, t_2) = C(t_2) - C(t_1)$$

分析任意时间段 \([t_1, t_2]\) 时，底层 `AWR` 只要对累积计数器做一次减法就能拿到无漂移的区间增量。依托父子包含律，`ADDM` 从根节点往下走时可以干脆地做分支限界剪枝：只要某个父节点（比如“解析阶段”或“用户 I/O 类”）占总 `DB Time` 的比例低于显著性阈值，它下面整片子树都能直接略过。走到叶节点后，再结合内存里的 `what-if` 收益曲线，把表面症状和真正根因分开。

> "Our second requirement is the “minimal intrusion principle”; it states that the act of collecting measurements for performance diagnostics should not cause a significant degradation in performance." *(PDF p. 5)*

压测结果说明这套轻量化设计很克制：Oracle 10g 全部可管理性采集和诊断特性合起来，只带来约 \(3\%\) 的吞吐折损，单次快照遍历整棵 `ADDM` 根因树不到 \(10\text{ s}\)。论文复盘的三起真实生产排障，很清楚地展示了顺着 `DBTime-graph` 剥离表象的过程（PDF p. 9–10）：

| 生产现场案例 | 传统监控看到的表层症状 | `ADDM` 沿 `DBTime-graph` 剪枝下钻路径 | 最终锁定的根因与处置动作 |
| :--- | :--- | :--- | :--- |
| **高通（Qualcomm）补丁升级后系统假死** | 整机 CPU 飙满，吞吐骤降，数百会话排队 | `SQL Execution (>90% DB Time)` \(\to\) 定位单条高频 `UPDATE` 语句消耗绝大部分逻辑读 | 补丁升级脚本漏建关键二级索引；转交 `SQL Tuning` 补建索引后秒级恢复 |
| **惠普 PA-RISC 缺陷库间歇卡顿** | 满屏报警 `free buffer waits`，直觉极易误判为 Buffer Cache 太小 | `Buffer Busy / Free Buffer Waits` \(\to\) 顺因果边追踪后台 `DBWR` 刷脏阻塞 \(\to\) `Write I/O Latency` | 否决盲目扩内存，揪出底层存储开启了退化的同步写 I/O 拖慢脏页回收 |
| **跨 12 时区全球业务库解析风暴** | `library cache latch` 与共享池锁争用高企 | `Parse Time` 分支突破显著性阈值 \(\to\) `Hard Parse` \(\to\) 字面量 SQL 聚类比对 | 应用拼接常量未用绑定变量（Bind Variables），引发跨时区高峰硬解析雪崩 |

### 4. Oracle Automatic SQL Tuning：分钟级调优优化器与免改 SQL 的辅助画像 {#paper-39}

等 `ADDM` 沿着 `DB Time` 锁定了那几条吃掉大半 CPU 和 I/O 的高负载 SQL，接力棒就传到了 **Automatic Tuning Optimizer（`ATO`，对外工具名是 `SQL Tuning Advisor`）**。它的出发点很直接：常规编译器必须在几十毫秒内交出执行计划，根本来不及去磁盘上核对复杂谓词或非等值连接的真实基数。可既然已经切到了后台离线调优，为什么不给优化器几分钟预算，让它亲自下场采样和局部试跑？

- **论文信息**：Benoit Dageville, Dinesh Das, Karl Dias, Khaled Yagoub, Mohamed Zait, Mohamed Ziauddin, *Automatic SQL Tuning in Oracle 10g*, VLDB 2004 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/diagnosis-and-tuning/automatic-sql-tuning-in-oracle-10g.pdf)（整体架构与 `SQL Profiling` 循环见 PDF p. 2–3 `Figure 1–2`，73 条客户复杂查询实测见 p. 8 `Table 1` 与 `Figure 4–6`）。

> "The main difference is that the Automatic Tuning Optimizer is allowed to run for a much longer period of time, generally minutes versus a sub-second during the regular optimization mode. The Automatic Tuning Optimizer takes advantage of this extra time to profile the SQL statement and validate the statistics and estimates used in the process of building an execution plan." *(PDF p. 2)*

`ATO` 接收封装了 SQL 文本、绑定变量、Schema 和历史统计的调优集（`STS`），然后按四个维度做深度体检：

1. **统计信息分析（Statistics Analysis）**：逐步倍增样本量做动态采样，用来核对基础目录统计。如果发现统计缺失或过时，优先建议重采基础统计；在重采前只先生成临时补偿系数。
2. **SQL 画像分析（SQL Profiling）**：遇到复杂函数表达式、多列强相关或跨表连接过滤的子表达式，启动动态采样和查询片段局部执行（Partial Execution），直接测出中间结果的真实行数。若历史统计显示应用游标每次只拉前 \(n\) 行就关闭，还会顺带定制 `FIRST_ROWS(n)` 目标。
3. **访问路径分析（Access Path Analysis）**：在优化器里挂上虚拟索引（`what-if`）测算单语句加速比。如果还要权衡全库并发写入维护索引的额外开销，则交给 `SQL Access Advisor` 做全局归并。
4. **SQL 结构分析（SQL Structure Analysis）**：只盯住计划树里代价占比 \(> 10\%\) 的重度算子，揪出常见写法隐患。比如业务主键本就不重复，却顺手写了触发全量排序去重的 `UNION`（改 `UNION ALL` 就能省排）；在可空列上误用 `NOT IN` 逼得引擎退化成缓慢的空值感知反连接（改 `NOT EXISTS` 即可走哈希反连接）；或视图层叠留下的多余外连接。由于这类改写在集合语义或三值逻辑下并不恒等，只有业务方清楚约束是否成立，`ATO` 只出建议报告由人工拍板，不静默改写结果集语义。

> "The Automatic Tuning Optimizer uses dynamic sampling and partial execution (i.e. execute fragments of the SQL statement) techniques to verify its standard estimates of cardinality, cost, etc." *(PDF p. 3)*

工程落地时，`SQL Profile` 相比传统 Hint 和 Plan Outline 做了一次很克制的边界切割：它既不改应用发来的 SQL 文本，也不把物理执行计划焊死。持久化在 `SQL Tuning Base (STB)` 里的 `SQL Profile`，其实只是一组辅助选择率校正因子与环境参数。以后哪怕表规模翻倍或者新建了更合适的索引，常规亚秒级优化器依然照常做完整代价搜索，只是算到对应子表达式时叠加上这组校正系数，兼顾了免改源码的兼容性和随数据演化的灵活性。

论文收集了真实客户的 73 条复杂 DSS 慢查询，普遍包含多表相关与非等值连接。即便严令禁止建新索引、禁止改 SQL 文本，只接受自动生成的 `SQL Profile`，实测对照依然很能说明问题（PDF p. 8 `Table 1`）：

| 调优策略 | 73 条查询总响应时间 | 单条平均耗时 | 最慢单条耗时 | 是否需要改写 SQL / 焊死计划 |
| :--- | :---: | :---: | :---: | :--- |
| **调优前默认优化器（Untuned）** | `58,821 s` | `817 s` | `5,751 s` | 否 |
| **资深专家手工添加 Hint** | `2,131 s` | `30 s` | `275 s` | 需侵入修改 SQL 文本并固定物理算子 |
| **Oracle `ATO` 自动生成 `SQL Profile`** | **`929 s`** | **`13 s`** | **`59 s`** | **零文本改动，保留未来代价重搜索空间** |

全部 73 条 SQL 的后台调优一共只花了 74 分钟（平均每条约 1 分钟），却拿到相对调优前 \(63\times\)、比人工硬绑 Hint 还快 \(2.3\times\) 的整体提速。人工加 Hint 往往只盯住表面最慢的那个连接算子硬扭顺序，而 `ATO` 靠片段局部试跑，把整棵树上多处连环失真的中间基数一次校准了过来。

---

## 四、当慢查询等不及下一次编译：查询内自适应处理（AQP）的收益与震荡边界

前面四篇工业界系统都有一个共同前提：允许第一条探路查询慢一点，或者等后台分钟级 `ATO` 跑完，再去救后续成千上万条同类查询。但在即席交互分析（Ad-hoc BI）、跨源联邦查询或持续数据流场景里，一条估错行数的 8 表关联查询第一次跑就可能卡上 6 个小时，业务根本等不到“下一次编译”。

于是，另一个更难的问题摆上了桌面：能不能在**同一条查询正在执行的半路上**动态掉头？这就是自适应查询处理（Adaptive Query Processing, `AQP`）想解的题。

### 5. Babu & Bizarro：镜中审视 Plan-based 重优化与 Eddies 元组路由 {#paper-07}

1990 年代末到 2005 年间冒出了几十种 AQP 原型。Shivnath Babu 与 Pedro Bizarro 在 CIDR 2005 的这篇综述，没有按时间流水账罗列系统。他们把“飞行中换引擎”拆成统一的反馈控制闭环，并指出了中途变道绕不开的两个坑：观测盲区和状态切换震荡。

- **论文信息**：Shivnath Babu, Pedro Bizarro, *Adaptive Query Processing in the Looking Glass*, CIDR 2005 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/adaptive-query-processing-in-the-looking-glass.pdf)（AQP 演化谱系见 PDF p. 3 `Figure 1`，Plan-based 闭环见 p. 4 `Figure 2–3`，重优化质量与变化率权衡见 p. 9 `Table 6–7`）。

作者先按“怎么拿统计”和“由谁拍板变道”画了一张二维谱系。统计监测这边分两类。一类不动算子内部逻辑，靠被动观测（Observation）或路由探索（Exploration）拿数据。另一类要改算子实现，比如多分支竞争执行（Competition，如 Antoshenkov 双计划竞速）和采样探针（Profiling）。控制环路那边，则收敛成三大范式：

1. **基于计划的自适应（Plan-based AQP）**：代表有 Kabra & DeWitt 的中段重优化、Tukwila 以及 DB2 后续的 `POP`（Progressive Optimization）。它们保留传统优化器，在物化阻塞点或流水线检查点拿实测行数对照编译预期。一旦越出稳健区间，就暂停流水线，把已物化的中间表当成新基表，重新调优化器编译剩余部分。
2. **面向持续查询的自适应（CQ-based AQP）**：针对非阻塞的流式长查询，持续跟踪滑窗到达率与选择率漂移，把周期性计划重组的代价分摊到长窗口里。
3. **基于路由的自适应（Routing-based AQP）**：代表是 **Eddies** 与 **River**，干脆去掉了显式“重编译”。它在可交换的算子池（如双侧哈希连接 `Ripple Join` / `XJoin`）中间放一个 `Eddy` 路由器，每行元组带着 `Ready` 和 `Done` 位图进来。路由器按类似彩票调度（Lottery Scheduling）的规则记分：算子吃进一行领一张票、吐出一行退回一张票。过滤率高、算得快的算子手里净票数多，自然拿到大部分后续元组；路由器只留很小比例做随机探索（Exploration），用来察觉数据分布变化。

听上去只要监测够快、路由够活，初版估计错得再离谱都能当场救回来？作者用一个四表反例（PDF p. 8 `Example 4.1`）拆穿了这种乐观。假设查询 \(R \bowtie S \bowtie T \bowtie U\) 的全局最优顺序是 \(((R \bowtie U) \bowtie S) \bowtie T\)，但初始优化器因为低估选了 \(((R \bowtie S) \bowtie T) \bowtie U\)。跑完前两步后，监控发现 \(|R \bowtie S \bowtie T|\) 远大于预期，立刻触发重优化。问题是此时此刻，系统只见过已执行前缀的真实基数，对从未跑过的分支 \(|R \bowtie U|\) 和 \(|R \bowtie T|\) 依旧一无所知。被迫继续盲猜的重优化器，很可能一脚跨进另一个同样慢的次优坑里。

除了观测盲区，中途切计划还卡在两道硬约束上。

第一道是**有状态算子的精确迁移不变量**。设想对称流水线哈希连接正在算 \((R \bowtie S) \bowtie T\)，在切换时刻 \(t_{\text{cut}}\) 已经读入前缀 \(R_1, S_1, T_1\)，并向下游吐出了 \(R_1 \bowtie S_1 \bowtie T_1\)。此时监控器把剩余顺序改成 \((R \bowtie T) \bowtie S\)，后续新流进来的后缀记为 \(R_2, S_2, T_2\)。按集合分配律，完整连接结果等于八个子项的并集：

$$(R_1 \cup R_2) \bowtie (S_1 \cup S_2) \bowtie (T_1 \cup T_2) = \underbrace{(R_1 \bowtie S_1 \bowtie T_1)}_{\text{切换前已输出，严禁重发}} \;\cup\; \underbrace{\bigcup_{(i,j,k)\neq(1,1,1)} (R_i \bowtie S_j \bowtie T_k)}_{\text{剩余 7 项跨阶段组合必须补齐且不重不漏}}$$

如果状态迁移时图省事扔掉旧哈希表里的 \(R_1, S_1\)，就会永久漏掉 \(R_1 \bowtie S_2 \bowtie T_2\) 这类跨切点匹配。反过来，如果不打切换代数标记直接重放，又会把已经输出过的 \(R_1 \bowtie S_1 \bowtie T_1\) 重复吐给客户端。为了守住不重不漏，维护跨阶段簿记的开销往往比连接本身还重。

第二道约束是**过度敏感引发的震荡（Thrashing）**。如果底层数据按日期或地区聚簇存放，局部数据页上的短时偏斜会诱导激进的 AQP 每隔几毫秒就重编计划、搬迁哈希状态，把大部分 CPU 都花在反复切换上。

> "The AQP system can identify statistics that are prone to transient changes, so that it can reduce chances of thrashing on such changes. Note that plan logging and proactive re-optimization are orthogonal and compatible ideas, so the best approach may be to do both." *(PDF p. 11)*

为了绕开这两个坑，论文提出了后来深刻影响 Spark AQE（Adaptive Query Execution）和 SQL Server Adaptive Joins 的两条务实思路。一是主动重优化（Proactive Re-optimization）：编译期就把统计不确定性区间算进去，同时可顺带混入 \(5\%\) 的随机页序抽样提前探路。策略上，宁可选对基数波动更耐受、方便在检查点截断切换的 `Hybrid Hash Join`，也不去赌一旦算错就很难挽回的 `Index Nested-Loop Join`。二是计划日志（Plan Logging）：把 \(\langle t, S, P \rangle\) 轨迹记下来识别瞬态抖动，别在局部波峰上反复横跳。

今天工业界主流引擎普遍把中途自适应收敛在 **Shuffle 物化边界之后**。典型动作包括动态合并倾斜分区，或者把 Shuffle Hash、Sort-Merge Join 改成 Broadcast Hash Join。这样做正是为了避开流水线中途搬迁有状态算子的泥潭，在确定的观测点上稳稳拿到 Plan-based AQP 的收益。

---

## 五、放弃独立性假设：深度自回归联合分布与跨表无偏采样

回头看前面的路线，无论是查询间的 `ASC` 与 `SQL Profile`，还是查询内的 `AQP`，归根结底都是在传统优化器算错之后做修补或止损。列组统计只能照顾到少数高频列对，不可能给一张 15 列表的 \(\binom{15}{4}\) 种任意四列组合都预建多维直方图。

2019 到 2021 年，UC Berkeley RISELab 团队（Zongheng Yang、Ion Stoica、Joseph M. Hellerstein 等）换了一个更直接的问法。既然错就错在强行把联合分布拆成独立边缘分布的乘积，那能不能直接用一个紧凑的深度生成模型，把整张表乃至整张数据库无环连接图的联合概率分布 \(P(X_1, \dots, X_n)\) 原样学下来？

![Naru 与 NeuroCard 深度自回归基数估计与渐进采样积分流水线](/images/diagrams/paper-ce-naru-neurocard-sampling.svg)

### 6. Naru：精确链式法则分解与范围查询的渐进重要性采样 {#paper-48}

更早一批机器学习基数估计器（比如 `MSCN`）走的是有监督回归路线：先收集大量历史查询和它们的真实基数当标签，再训神经网络把查询特征映射成行数。放到生产环境，这条路有两处硬伤：采集训练标签成本太高；一旦线上来了训练集里没见过的谓词组合，黑盒回归器的泛化误差很快失控。

2019 年发表的 **Naru（Deep Unsupervised Cardinality Estimation）** 换了思路：不看任何历史查询，直接对着原始表元组做无监督密度估计。

- **论文信息**：Zongheng Yang, Eric Liang, Amog Kamsetty, Chenggang Wu, Yan Duan, Xi Chen, Pieter Abbeel, Joseph M. Hellerstein, Sanjay Krishnan, Ion Stoica, *Deep Unsupervised Cardinality Estimation*, PVLDB 13(3): 279–292, 2019 · [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/deep-unsupervised-cardinality-estimation.pdf)（掩码自回归架构见 PDF p. 4 `Figure 2`，渐进采样直觉与算法见 p. 5–6 `Figure 3 & Algorithm 1`，DMV 与 Conviva 评测见 p. 8–9）。

把一张 \(|T|\) 行、\(n\) 列的关系表 \(T\) 看作经验多重集分布，每一行元组 \((x_1, \dots, x_n)\) 的精确联合概率可以按概率链式法则逐列展开，不带任何独立性假设：

$$P(x_1, \dots, x_n) = \prod_{i=1}^{n} P(X_i = x_i \mid X_1 = x_1, \dots, X_{i-1} = x_{i-1})$$

实现上，Naru 先把每一列的不同取值按顺序映射成整数词表 ID；当某列基数 \(|A_i| > 64\) 时，再用维度 \(h=64\) 的输入输出共享嵌入矩阵压低参数量。网络主体是带前缀权重掩码的自回归模型（`MADE` / `ResMADE` 或 `Transformer`）：掩码保证预测第 \(i\) 列时只能看到前面 \(i-1\) 列的信息。这样一次前向传播就能吐出全部 \(n\) 个条件分布 \(\hat{P}(X_i \mid x_{<i})\)，训练目标则是直接最小化表元组的负对数似然（交叉熵）。

> "Thus, autoregressiveness is achieved via such input masking. Training these model outputs to be as close as possible to the true conditional densities is done via maximum likelihood estimation." *(PDF p. 4)*

学会算单点概率 \(\hat{P}(x_1, \dots, x_n)\) 只是第一步，真正的难点在**范围查询（Range Query）推理**。一条形如 `WHERE X1 BETWEEN 10 AND 500 AND X2 >= 2000 ...` 的查询，等价于在超矩形区域 \(R = R_1 \times R_2 \times \cdots \times R_n\) 里求离散概率和 \(\sum_{x \in R} \hat{P}(x)\)。如果逐点枚举，11 列表上的一个范围查询就能把 GPU 拖垮：

> "Naive estimation of the range density by integrating over the query region requires summing up an enormous number of points. In an 11-dimensional table we consider, a challenging range query has 10^10 points in the query region, which would take more than 1,000 hours to sum over by a naive enumeration scheme." *(PDF p. 1)*

如果改用朴素前向蒙特卡洛（从 \(\hat{P}\) 里盲抽 \(S\) 个样本看几个落在 \(R\) 内），碰上选择率 \(10^{-5}\) 的窄区间，抽 \(2,000\) 次大概率一个都落不进去，直接估成 `0`。Naru 的核心算法 **Progressive Sampling（渐进重要性采样，PDF p. 6 `Algorithm 1`）** 换了个巧法。它强迫每条采样路径自左向右只往合法区间 \(R_i\) 内部走，再把每一步留在合法区间里的概率质量顺手乘进路径权重。具体按四步推进：

1. 初始化 \(S\) 条并行采样路径（如 \(S = 2,000\)），每条路径初始权重 \(w^{(k)} = 1\)。
2. 对第 \(i = 1, \dots, n\) 列，把已抽出的前缀 \(s_{<i}^{(k)}\) 送进自回归网络，拿到第 \(i\) 列的完整离散分布 \(\hat{P}(X_i \mid s_{<i}^{(k)})\)。
3. 把落在谓词合法区间 \(R_i\) 里的概率加起来得到局部质量 \(z_i^{(k)} = \sum_{v \in R_i} \hat{P}(X_i = v \mid s_{<i}^{(k)})\)，并更新权重 \(w^{(k)} \leftarrow w^{(k)} \cdot z_i^{(k)}\)。
4. 把 \(R_i\) 之外的概率清零，对剩余部分重新归一化，得到提议分布 \(q_i(v \mid s_{<i}^{(k)}) = \frac{\hat{P}(X_i = v \mid s_{<i}^{(k)})}{z_i^{(k)}} \cdot \mathbb{1}[v \in R_i]\)，再从中抽出第 \(i\) 列取值 \(s_i^{(k)}\) 传给下一列。

把一整条路径的提议概率连乘起来，就能看出其中的巧合：

$$q\big(s^{(k)}\big) = \prod_{i=1}^{n} \frac{\hat{P}(s_i^{(k)} \mid s_{<i}^{(k)})}{z_i^{(k)}} = \frac{\hat{P}\big(s^{(k)}\big)}{\prod_{i=1}^n z_i^{(k)}} = \frac{\hat{P}\big(s^{(k)}\big)}{w^{(k)}}$$

重要性比率 \(\frac{\hat{P}(s^{(k)})}{q(s^{(k)})}\) 里，分子分母的 \(\hat{P}(s^{(k)})\) 恰好约掉，剩下的正是算法顺手累乘出的标量 \(w^{(k)} = \prod_{i=1}^n z_i^{(k)}\)。用几行矩阵化伪代码看一眼，就知道它为什么能在 GPU 上跑进毫秒级：

```python
# Naru Progressive Sampling (批量矩阵化推理，S 条路径同步前向)
w = ones(S)                           # S 条采样路径初始权重全为 1
prefix = empty(S, 0)                  # 已抽出的列前缀 s_{<i}
for i in range(n):
    if col[i] is UNCONSTRAINED:       # Wildcard-skipping：未过滤列直接填预训练 MASK
        prefix = append(prefix, MASK_TOKEN)
        continue
    logits = ar_model.forward_step(i, prefix)   # (S, |A_i|) 条件对数概率
    probs  = softmax(logits, dim=-1)
    valid  = probs * range_mask(R[i])           # 抹零合法区间 R_i 以外的所有槽位
    z_i    = valid.sum(dim=-1)                  # (S,) 当前列落在 R_i 内的条件概率质量
    w      = w * z_i                            # 累乘路径重要性权重
    s_i    = multinomial(valid / z_i[:, None])  # 在合法区间内按重归一化分布抽样
    prefix = append(prefix, s_i)
est_card = table_rows * w.mean()
```

这样算出的 \(\frac{1}{S}\sum_{k=1}^S w^{(k)}\)，是固定模型分布 \(\hat{P}\) 下区域概率 \(\hat{P}(X \in R)\) 的精确无偏估计（当然，有限参数量对真实表分布 \(P\) 本身仍有近似误差）。

在评测基数估计器时，业界通用指标是对称乘法误差 **Q-error**，定义为预测值与真实值比值的较大者：

$$\text{Q-error}(\widehat{\text{card}}, \text{card}) = \max\!\left(\frac{\widehat{\text{card}}}{\text{card}},\; \frac{\text{card}}{\widehat{\text{card}}}\right) \ge 1$$

优化器评测必须紧盯 Q-error 的 `p95`、`p99` 和 `max`，而不能只看平均相对误差。原因很简单：代价搜索对低估和高估都敏感，几百个候选子计划里只要有一处冒出 \(10^3\) 倍的尾部 Q-error，动态规划就会顺着错估一路跑偏。

在真实的纽约州机动车辆表 `DMV`（约 1,159 万行、11 列，模型仅 `12.7 MB`）上，2,000 条含多列强相关范围谓词的测试查询在 V100 GPU 上单次推理只要 \(5\sim 10\text{ ms}\)。它的最大 Q-error 压在 `8.0`（中位数接近 `1.0`），而传统直方图、采样和多维核密度估计在尾部动辄高出 \(10^3 \sim 10^4\) 倍。在 15 列 `Conviva-A` 流媒体会话表上，把采样数 \(S\) 从 `1,000` 加到 `4,000`，就能把极低选择率查询的最大 Q-error 从 `185` 压到 `4`。不过作者也明确标出了它的软肋：连续追加 5 个新日期分区而不刷新模型时，尾部最大误差会从 `2` 退化到 `53.5`。

### 7. NeuroCard：全外连接均匀采样、扇出除权与全库单模型基数估计 {#paper-51}

Naru 解决了单表多列相关，可一旦进了星型或雪花型多表 Schema，最棘手的问题才浮出来：能不能每张表各训一个 Naru，连接时再拼起来？实测证明不行。那样等于重新退回跨表独立假设，在 `JOB-light` 上 `p95` 误差照样飙到 \(\sim 9 \times 10^4\)。

反过来，如果想直接对整张数据库的多表全外连接结果 \(J = T_1 \bowtie_{\text{full}} T_2 \bowtie_{\text{full}} \cdots \bowtie_{\text{full}} T_m\) 训一个大自回归模型（采用全外连接 Full Outer Join，是为了保住所有没匹配上的基表孤儿行），立刻会撞上三个工程硬障碍。第一，在 `IMDb`（`JOB-M` 16 张表）上，全外连接结果 \(|J|\) 的行数高达 \(2 \times 10^{12} \sim 10^{13}\) 行，物理物化根本存不下。第二，绝大多数查询只连其中两三张表组成的子图 \(Q \subset J\)，同一条基表记录在 \(J\) 里早被未参与查询的邻居表重复复制了成百上千次。第三，主外键 ID 列动辄几百万个离散值，直接进 Softmax 分类层会把模型撑到几 GB。

2020/2021 年发表的 **NeuroCard** 用三套环环相扣的设计，把这三个障碍逐一拆开。

- **论文信息**：Zongheng Yang, Amog Kamsetty, Sifei Luan, Eric Liang, Yan Duan, Xi Chen, Ion Stoica, *NeuroCard: One Cardinality Estimator for All Tables*, PVLDB 14(1): 61–73, 2020/2021 · [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/neurocard%3A-one-cardinality-estimator-for-all-tables.pdf)（整体流水线见 PDF p. 2 `Figure 2`，5 行全外连接与扇出除权算例见 p. 5 `Figure 4`，列拆位动态掩码见 p. 7，三大基准评测见 p. 9–10 `Table 2–4`）。

> "Despite decades of research, existing cardinality estimators are inaccurate for complex queries, due to making lossy modeling assumptions and not capturing inter-table correlations. In this work, we show that it is possible to learn the correlations across all tables in a database without any independence assumptions." *(PDF p. 1)*

**第一招：树形动态规划驱动的均匀全外连接采样器（Exact-Weight Join Sampler）。** 只要 Schema 连接图是无环树，NeuroCard 就不物化任何连接行，而是挑一张表当树根，自底向上跑一趟线性复杂度 \(O(\sum |T_i|)\) 的动态规划。对表 \(T\) 中的任意元组 \(t\)，它在以 \(T\) 为根的子树全外连接里最终会展开成多少行（精确扩展重数 \(W_T(t)\)），等于它在每个子表 \(C \in \text{Children}(T)\) 上匹配重数之和的乘积。如果子表 \(C\) 里没有匹配行，全外连接会补一行 `NULL`，因此该项保底取 `1`：

$$W_T(t) = \prod_{C \in \text{Children}(T)} \max\!\left(1,\; \sum_{t' \in C:\; t'.k = t.k} W_C(t')\right)$$

这张计数索引在 6 表 Schema 上只需 `13 s`、在 16 表 `JOB-M` 上只需 `4 min` 就能建完，根节点权重之和 \(\sum_{t \in R} W_R(t)\) 恰好就是全外连接的精确总行数 \(|J|\)。训练时，采样器自根向叶按 \(W_C(t')\) 比例有放回抽样，在线吐出严格独立同分布（i.i.d.）的均匀全外连接元组。论文消融实验显示，如果偷懒用未加权的有偏连接采样器做 MLE 训练，`JOB-light` 中位误差会从 `1.9` 直接恶化到 `33`。

**第二招：虚拟指示列（`Indicator`）与逐路径局部扇出除权（`Fanout Scaling`）。** 这一步的直觉其实很朴素：全外连接把一条原始记录复制了 \(f\) 份，查询子图时再按路径除以 \(f\) 就能还原回去。跟着论文 PDF p. 5 `Figure 4` 的 5 行微型算例手算一遍最清楚。

设三张表连接链为 \(A \bowtie B \bowtie C\)。展开后的 5 行全外连接表 \(J\) 里，满足 `A.x = 2` 的记录共出现了 3 行：

- 第 1 行：`A.x = 2` 在 `B` 中匹配了 2 次（\(f_B = 2\)），但这条 `B` 行在 `C` 里没对上，补了 `NULL`，所以指示位 \(\mathbb{1}_C = 0\)、补空扇出 \(f_C = 1\)。
- 第 2、3 行：`A.x = 2` 的另一个 `B` 伙伴（同样 \(f_B = 2\)）在 `C` 中扇出了 2 条真实记录，于是 \(\mathbb{1}_C = 1,\; f_C = 2\)。

模型把 \(\mathbb{1}_T\) 和 \(f_T\) 当作附加虚拟列拼进自回归序列一起学，就能用同一个建在 \(J\) 上的网络回答任意子图查询。查三表全连接 `A ⋈ B ⋈ C WHERE A.x = 2` 时，约束 \(\mathbb{1}_A = \mathbb{1}_B = \mathbb{1}_C = 1\)，第 1 行补空记录被筛掉，准确命中第 2、3 行，返回基数 \(5 \times \frac{2}{5} = 2\)。

如果只查单表 `SELECT COUNT(*) FROM A WHERE A.x = 2`，真实答案显然是 `1` 行，只是在 \(J\) 里被未参与查询的 \(B, C\) 放大成了 3 行。此时约束 \(\mathbb{1}_A = 1\)，并在**每一条渐进采样路径内部**除以所有未查询表 \(T \notin Q\) 沿唯一树边指向 \(Q\) 的局部扇出乘积：

$$\widehat{\text{Card}}(Q) = |J| \cdot \frac{1}{S}\sum_{k=1}^{S} \frac{w^{(k)}}{\prod_{T \notin Q} f_T^{(k)}}$$

把刚才命中的 3 行代入逐行除权求和：

$$\frac{1}{2 \times 1} + \frac{1}{2 \times 2} + \frac{1}{2 \times 2} = \frac{1}{2} + \frac{1}{4} + \frac{1}{4} = 1$$

刚好还原出 `A` 表真实基数 `1`。反过来，如果图省事写成“先求命中概率期望，再除以平均扇出期望”，算出来的会是 \(3 \big/ \frac{2 + 4 + 4}{3} = 0.9 \neq 1\)，因为随机变量比值的期望不等于期望的比值（\(\mathbb{E}[\mathbb{1}_Q / F] \neq \mathbb{E}[\mathbb{1}_Q] / \mathbb{E}[F]\)）。

**第三招：无损列按位分块（Column Factorization）与动态范围掩码。** 面对百万基数的 ID 列，NeuroCard 把二进制整数按 \(N\)-bit（比如 10-bit，每段词表只有 \(1024\) 个槽位）拆成高位子列 `subcol1` 和低位子列 `subcol2`，顺序放进自回归链。遇到范围过滤 `col < 1,000,000`（其中 \(1{,}000{,}000 = 976 \times 1024 + 576\)）时，先限制高位 `subcol1 <= 976` 抽样。

接着在并行的 \(S\) 条路径上按刚抽出的高位值分流。只有高位恰好抽中边界值 `976` 的路径，才需要把低位收紧为 `subcol2 < 576`。其余抽中 `< 976` 的路径已经严格满足原不等式，低位直接填 `MASK` 通配跳过即可。

> "If the drawn subcol1 is 976, then the filter on subcol2 is set to “< 576”; otherwise, the high-bits already satisfy the original filter so a wildcard is placed on the low-bits subcolumn." *(PDF p. 7)*

把 `col < 1,000,000` 按 10-bit 切成 `hi = col >> 10` 与 `lo = col & 1023` 后，这段向量化伪代码清楚地展示了动态掩码怎么在不损失谓词精度的前提下压低词表维度：

```python
# NeuroCard 10-bit 列拆位后的批量动态范围掩码（S 条采样路径并行）
# Step 1: 高位子列约束为 hi <= 976，按渐进采样抽出每条路径的高位值 s_hi
valid_hi = probs_hi * (arange(1024) <= 976)
z_hi     = valid_hi.sum(dim=-1)
w        = w * z_hi
s_hi     = multinomial(valid_hi / z_hi[:, None])     # shape: (S,)

# Step 2: 逐路径分流！仅当 s_hi == 976 时需继续约束 lo < 576；若 s_hi < 976，低位任意取值均合法！
on_boundary = (s_hi == 976)
# 对内部路径 (s_hi < 976) 直接注入 MASK 通配符跳过低位条件抽样，边界路径正常计算 z_lo
probs_lo = ar_model.forward_subcol_lo(prefix_with(s_hi, mask_where=~on_boundary))
valid_lo = where(on_boundary[:, None], probs_lo * (arange(1024) < 576), probs_lo)
w        = w * valid_lo.sum(dim=-1)                  # 内部路径 sum == 1.0，权重自动保持不变
```

跨三个难度递进基准的实测数据（PDF p. 9–10 `Table 2–4`）既展现了精度跃升，也如实标出了模型体积随 Schema 复杂度上升的代价：

| 评测基准与连接规模 | 模型配置与体积 | Median Q-error | 95th Q-error | Max Q-error | 对比参照表现 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`JOB-light`**（6 表，70 条等值与范围连接） | ResMADE (`3.8 MB`) | **`1.57`** | **`5.91`** | **`8.51`** | PostgreSQL 最大误差 \(> 10^3\)；单表 AR 独立拼接 `p95` 达 \(\sim 9\times 10^4\) |
| **`JOB-light-ranges`**（6 表，1,000 条密集多列范围连接） | Base (`4.1 MB`) / Large (`21 MB`) | `1.87` (Large) | `57.1` (Large) | `8,169` / **`1,029`** | 次优深度与采样式跨表方法最大误差普遍在 \(10^4\sim 10^5\) |
| **`JOB-M`**（16 表，2–11 次连接，含 `IN`/`LIKE`） | Base (`27.3 MB`) / Transformer (`409 MB`) | `2.25` (Large) | — | \(\sim 2\times 10^4\) / **`874`** | 覆盖多对多雪花连接图；增量抽 7 万样本微调仅需 **约 `3 s`**（全量重训 `3 min`） |

数字背后同样有清晰的工程边界。NeuroCard 并没有凭空消灭维度灾难：从 6 表简单过滤走到 16 表、`LIKE` 字符串和宽范围组合，要把尾部最大误差压进千倍以内，模型体积也得从 `3.8 MB` 涨到 `409 MB`。此外，遇到同一张表多次出现的自连接（Self-Join）、带环连接图（Cyclic Join），或者没有 GPU 的纯 CPU 超低延迟编译路径，全外连接单树采样仍需配合图展开或混合代价回退。

---

## 六、工程选型启示与参考文献基线

把这二十年的七篇代表作连成一条轴，能看出三条路线在现代云原生和企业级数据库里并不是谁取代谁，而是按**延迟预算与不确定性烈度**搭成的三层防线：

1. **常规亚秒级编译底座（`ASC` + 直方图/列组统计 + `SQL Profile`）**：95% 以上的日常查询，靠后台自治维护的单列统计、高频相关列组（Column Group）以及面向核心慢 SQL 的非侵入式选择率画像，就能在亚毫秒内给出稳健计划，且完全不依赖 GPU 算力。
2. **Shuffle 边界运行时兜底（务实派 Plan-based `AQP`）**：无论静态还是学习型估计器多准，碰上黑盒 UDF 过滤、未见过的极端倾斜键或跨源联邦表，编译期估算总有失手的时候。现代引擎（如 Spark AQE、Snowflake、SQL Server）吸收了 Babu & Bizarro 的教训，放弃高风险的算子内逐元组路由，只在 Shuffle 或物化落盘点核对真实字节数与行数，动态切 Broadcast Join 或拆分倾斜分区，用很低的防震荡成本兜住长尾。
3. **重度相关连接子图的深度模型赋能（`Naru` / `NeuroCard`）**：在星型或雪花型数仓的核心无环连接热区，轻量自回归或因子化神经估计器正以异步编译插件或后台画像顾问（类似 `ATO`）的形态切入。不需要把每一次毫秒级 OLTP 编译都绑上 GPU，只为高价值分析负载提供精准的多维与跨表联合选择率校准，就能换来可观的计划收益。

### 参考文献与阅读基线

我精读的这 7 篇论文均对照 [`lonng/db-papers`](https://github.com/lonng/db-papers/tree/4ff1331069c7cf52ac97dd769e5f484c1c35c200) 仓库基线（commit `4ff1331`）核对了原始 PDF 页码、公式与实验图表：

| 序号 | 锚点 | 论文题目与作者 | 发表会议/期刊 | 原文链接 |
| :---: | :---: | :--- | :--- | :---: |
| 1 | `#paper-50` | *LEO – DB2’s LEarning Optimizer* (Michael Stillger, Guy Lohman, Volker Markl, Mokhtar Kandil) | VLDB 2001 | [PDF (10p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/leo-%E2%80%93-db2%E2%80%99s-learning-optimizer.pdf) |
| 2 | `#paper-08` | *Automated Statistics Collection in DB2 UDB* (A. Aboulnaga, P. Haas, M. Kandil, S. Lightstone, G. Lohman, V. Markl et al.) | VLDB 2004 | [PDF (12p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/automated-statistics-collection-in-db2-udb.pdf) |
| 3 | `#paper-38` | *Automatic Performance Diagnosis and Tuning in Oracle* (Karl Dias, Mark Ramacher, Uri Shaft, V. Venkataramani, Graham Wood) | CIDR 2005 | [PDF (11p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/diagnosis-and-tuning/automatic-performance-diagnosis-and-tuning-in-oracle.pdf) |
| 4 | `#paper-39` | *Automatic SQL Tuning in Oracle 10g* (Benoit Dageville, Dinesh Das, Karl Dias, Khaled Yagoub, Mohamed Zait, Mohamed Ziauddin) | VLDB 2004 | [PDF (12p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/diagnosis-and-tuning/automatic-sql-tuning-in-oracle-10g.pdf) |
| 5 | `#paper-07` | *Adaptive Query Processing in the Looking Glass* (Shivnath Babu, Pedro Bizarro) | CIDR 2005 | [PDF (12p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/adaptive-query-processing-in-the-looking-glass.pdf) |
| 6 | `#paper-48` | *Deep Unsupervised Cardinality Estimation (Naru)* (Zongheng Yang, Eric Liang, Amog Kamsetty et al.) | PVLDB 2019 | [PDF (14p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/deep-unsupervised-cardinality-estimation.pdf) |
| 7 | `#paper-51` | *NeuroCard: One Cardinality Estimator for All Tables* (Zongheng Yang, Amog Kamsetty, Sifei Luan et al.) | PVLDB 2021 | [PDF (13p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/neurocard%3A-one-cardinality-estimator-for-all-tables.pdf) |
