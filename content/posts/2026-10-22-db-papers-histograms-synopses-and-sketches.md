---
title: "数据摘要与概率计数精读：直方图、小波、FM/PCSA、Count-Min Sketch 与 Distinct Sampling"
date: 2026-10-22T12:30:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-histograms-synopses-and-sketches"
description: "从 B ≪ N 的有损压缩下界与均匀行采样在 COUNT(DISTINCT) 上的百倍失真反例出发，系统拆解直方图五维谱系与串行主化最优性、四大摘要统一误差契约、FM/PCSA 随机平均位图、Count-Min Sketch 单侧碰撞上界及 Gibbons 协调去重采样。"
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "直方图", "Sketch", "基数估计"]
series: ["数据库经典论文精读"]
---

> 本系列第 4/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：外连接重排与子查询去相关]({{< relref "2026-10-22-db-papers-outerjoin-and-subquery-unnesting.md" >}}) · [下一篇：执行反馈与深度基数估计]({{< relref "2026-10-22-db-papers-adaptive-tuning-and-learned-cardinality.md" >}})

上一篇处理的是查询优化器的“语义正确性”：怎么把嵌套子查询和外连接安全拆成一张扁平的关系代数图。可等到真正排执行计划时，动态规划枚举器面前摆着几十种等价的连接顺序，光知道“等价”远远不够。在扫描数据之前，优化器必须先猜准三个数：每个过滤条件会筛下多少行，每次等值连接会膨胀出多少行，每次 `GROUP BY` 或 `COUNT(DISTINCT)` 会聚出多少个不同的值。

如果内存管够，把整张 \(N\) 行的表、或者按值域 \(M\) 排开的精确频数向量 \(a = (a_1, a_2, \dots, a_M)\) 全塞进目录缓存里，基数估计就不是难题。现实卡在预算上：留给统计信息的内存 \(B\) 远远小于行数和值域大小（\(B \ll \min(N, M)\)）。商业数据库给单列直方图通常只配两百来个桶，占几千字节。到了网络流量监控或实时数仓里，数据甚至是一边写入、一边可能删除更新的流（即增删数据流 Turnstile Stream），滚过去就没机会回头扫第二遍。

把 \(M\) 维频数硬压进 \(B\) 字节的有损摘要（Synopsis），麻烦马上就来了。点查询盯的是单个频数 \(a_i\)，范围谓词看的是区间前缀和 \(\sum_{l \le i \le r} a_i\)，等值连接关心两张表频数向量的内积 \(\langle a, b \rangle\)（自连接就是二阶矩 \(F_2 = \sum_i a_i^2\)），而去重聚合算的是零阶矩 `NDV`（\(F_0 = |\{i : a_i > 0\}|\)）。这几种目标要保留的信息方向彼此冲突，很难靠同一种压缩格式全部照顾到。

在翻开六篇经典文献之前，先用两个几行就能手算出来的例子，看看最顺手的直觉方案为什么会在去重计数和连接估算上失灵。

## 从两个具体反例看有损压缩的物理边界

### 反例一：为什么 1% 均匀行采样在 COUNT(DISTINCT) 上会酿成百倍误判？

遇到大表估算，很多人的第一反应都很直接：不就是估个数吗，随机抽 `1%` 的行（均匀行采样 Uniform Row Sampling），在样本里跑一遍查询再等比例放大不就行了？

如果是算 `SUM` 或者普通 `COUNT(*)`，这个做法很管用。可一旦换成 `COUNT(DISTINCT key)`，均匀行采样就会撞上信息论的硬墙。拿两张同样有 \(N = 1,000,000\) 行的表来算一笔账：
- **表 X（全唯一键）**：有 \(1,000,000\) 个互不相同的 `user_id`，每个键只出现 `1` 次，真实 `NDV(X) = 1,000,000`。
- **表 Y（中度重复键）**：只有 \(10,000\) 个不同的 `user_id`，每个键均匀出现 `100` 次，真实 `NDV(Y) = 10,000`。两张表的真实去重数整整差出 **\(100\) 倍**。

现在对两张表各做一次 \(p = 1\%\) 的独立伯努利行采样，期望样本量都是 \(n = 10,000\) 行：
- 在表 X 里，抽出来的每一行都属于不同用户，样本里的不同键个数 \(d_X \approx 10,000\)；
- 在表 Y 里，任意一个键出现了 \(c = 100\) 次，它在 \(1\%\) 采样下至少被抽中一次的概率是 \(1 - (1 - 0.01)^{100} \approx 1 - e^{-1} \approx 0.634\)，所以样本里能看到约 \(d_Y \approx 10,000 \times 0.634 = 6,340\) 个不同键。

两张表真实去重数差了 100 倍，抽样结果却只差不到一倍。如果再把分布拧得偏一点，情况会更难分辨。

不妨再看一张表 Z：里面 `6,340` 个高频热键各出现 `156` 次（占走 `989,040` 行），另外有 `10,960` 个冷键各出现 `1` 次，真实 `NDV(Z) = 17,300`。如果把热键换成 `6,230` 个各出现 `158` 次，再配上 `15,580` 个各出现 `1` 次的冷键，样本里看到的不同键数几乎分不出差别。

拿更极端的两组表对比，问题就更清楚了。一边是 \(10^6\) 行全由唯一冷键组成的表（`NDV = 1,000,000`），另一边是 \(5,000\) 个热键占走 \(99.5\%\) 行数、外加 \(5,000\) 个唯一冷键的表（`NDV = 10,000`）。小比例样本里装的几乎都是高频热键的反复出现，真正撑起 `NDV` 的大量单次键（Singletons）一旦漏采，单看样本根本猜不出表外藏着的是一百万个新面孔，还是老面孔的第 101 次重复。Charikar 等人已经给出严格下界：想靠无索引随机行采样把最坏分布下的 `NDV` 误差压在常数倍以内，采样率必须做到 \(\Omega(N)\)，几乎等同于重扫全表。

### 反例二：按属性值相邻分桶，为什么会把自连接基数砍掉一半？

均匀行采样卡在去重计数上，那么换到大家熟悉的区间直方图，它估算连接大小又会出什么问题？

假设列 \(X\) 只有 `{1, 2, 3, 4}` 四个取值，出现频数一高一低交替排列：\(f = (100, 1, 100, 1)\)。要算自连接 `R1 ⋈ R2 ON R1.X = R2.X` 的真实输出行数，其实就是把每个值的频数平方后相加：

$$S_{\text{true}} = \sum_{k=1}^{4} f(k)^2 = 100^2 + 1^2 + 100^2 + 1^2 = 20,002$$

现在假设优化器只买得起 \(\beta = 2\) 个直方图桶。每个桶只记桶里有几个不同值以及总频数，查询时按桶内均匀假设（Uniform Frequency Assumption），用桶内均值替每个值说话。下面两种分桶方式的结果截然不同：
- **方案 A（按属性值连续分桶）**：按习惯把相邻的 `[1, 2]` 放进桶 1（总频数 `101`，均值 `50.5`），把 `[3, 4]` 放进桶 2（同样均值 `50.5`）。按这两个桶算出来的自连接大小是：

$$\hat{S}_{\text{range}} = 2 \times 50.5^2 + 2 \times 50.5^2 = 10,201$$

一共才 4 个值、给了足足一半数量的桶，估算结果却直接少了一半，相对误差逼近 `50%`。根源在于高频的 `100` 和低频的 `1` 被关进同一个桶，取平均时把平方和里的方差项 \(2\sum (f_i - \bar{f})^2\) 抹平了。
- **方案 B（按频数排序后再分桶，即串行直方图 Serial Histogram）**：放开“桶必须是连续区间”的执念，把频数同为 `100` 的 `{1, 3}` 归进桶 1，把频数同为 `1` 的 `{2, 4}` 归进桶 2。这时每个桶里方差都是零，算出的自连接大小 \(\hat{S}_{\text{serial}} = 2 \times 100^2 + 2 \times 1^2 = 20,002\)，误差直接归零。代价也很实在：放弃值域连续性后，桶不能再只靠左右端点描述，必须存显式的键值归属表，范围查询 `WHERE X BETWEEN 1 AND 2` 也没法直接插值了。

这两个例子把数据摘要的核心张力摆得很明白：在 \(B \ll N\) 的空间里，没有一种结构能同时把范围和、点频数、连接内积和带条件的去重计数全做到最好。下面精读的 6 篇论文，正是沿着这条约束线一步步搭起来的。先从 `#10` 和 `#11` 看直方图的五维坐标与主化方差理论，再用 `#09` 拉通样本、直方图、小波与 Sketch 四大家族的误差契约。最后落到 `#52`（FM/PCSA）、`#47`（Count-Min Sketch）与 `#49`（Distinct Sampling）。这三篇分别解决亚线性去重计数、非负流高频点查，以及带未知过滤条件的 `COUNT(DISTINCT)`。

---

## 直方图理论基石：五维分类谱系与串行主化最优性

对于静态表或定期刷新统计信息的表，直方图一直是代价优化器的主力工具。下面两篇论文都由 Yannis Ioannidis 主导：一篇把几十年来名字五花八门的直方图收进同一套坐标系，另一篇从偏序数学出发，证明了等值连接估计到底怎样分桶才能把方差压到最低。

### Ioannidis (VLDB 2003)：The History of Histograms——五维正交谱系与多连接误差放大 {#paper-10}

- **论文来源**：Yannis Ioannidis, *The History of Histograms (abridged)*, VLDB 2003 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/the-history-of-histograms.pdf)（五维分类坐标见 PDF p. 2–3；主流商用系统统计见 PDF p. 8）。

从 1980 年 System R 的全域均匀假设，到 Piatetsky-Shapiro 与 Connell (1984) 提出等深直方图（Equi-depth），直方图一路演进。到了 1990 年代，又陆续冒出 V-Optimal、MaxDiff、Compressed、End-biased 等十来种变体，命名一度让人眼花缭乱。Ioannidis 在这篇综述里把它们拆开重排，发现任何直方图都能用五个正交维度钉死坐标（PDF p. 2–3）。

第一个、也是决定桶边界最关键的维度，是**划分规则（Partition Rule，记作 `p(s, u)`）**。它内部还能拆成四个旋钮：
- **划分类（Partition Class）**：分成任意子集划分、`serial`（按某个排序参数连续成桶、不许交叉），以及它最常用的受限子类 `end-biased`。所谓 `end-biased`，是只留最多 1 个桶装普通元素，其余 \(\beta - 1\) 个桶全用来单独隔离极高频或极低频异常值（单元素桶 Singleton Bucket）。
- **排序参数 `s`（Sort Parameter）**：决定谁和谁算邻居。按属性值 `V` 排天然适合范围查询；按频数 `F` 排能压低桶内频数方差；也可以按面积 `A` 排。
- **源参数 `u`（Source Parameter）**：分桶约束真正盯着衡量的物理量。除了频数 `F`，还可以衡量相邻出现值之间的间距，即跨度 `S`（\(s(k) = v(k+1) - v(k)\)），或者把两者乘起来算面积（Area）\(a(k) = f(k) \cdot s(k)\)。为什么要引入面积？因为传统分桶只盯频数跳变，却看不见两个相邻取值之间隔了 `1` 还是 `10,000` 的空白。把跨度乘进来，就能同时察觉频数突变和值域空洞。
- **划分约束 `p`（Partition Constraint）**：定好排序轴 `s` 和源参数 `u` 之后，怎么下刀切分桶边界，主要有五种常见做法：

| 划分约束 `p` | 桶边界数学定义（设总桶数为 \(\beta\)） | 强项与代价特征 | 典型工业采用（2003 基线） |
| :--- | :--- | :--- | :--- |
| **`equi-sum(V, S)`** | 等宽（Equi-width）：各桶值域跨度相等 | 静态分界无需排序，但单个高频尖峰即可毁掉整桶估计 | 早期轻量统计 |
| **`equi-sum(V, F)`** | 等深（Equi-depth）：各桶累计频数约等于 \(N / \beta\) | 单表范围误差稳控在桶容量级，防倾斜远胜等宽 | Oracle、Sybase |
| **`v-optimal(s, u)`** | 最小化各桶源参数的桶内加权方差总和 \(\sum_{i=1}^{\beta} n_i \sigma_i^2\) | 1D 下动态规划求全局最优（\(O(D^2\beta)\)），自连接与点频均方误差最小 | 学术黄金基准 |
| **`maxdiff(s, u)`** | 在相邻排序元素的源参数差值最大的前 \(\beta - 1\) 处切刀 | 仅需一次排序扫描即可逼近 V-Optimal，无须平方级 DP | Microsoft SQL Server（`maxdiff(V,F)`，最多 199 桶） |
| **`compressed(s, u)`** | 先把频数超过阈值的重尾元素单独装入单元素桶，剩余做 `equi-sum` | 精准剥离高频偏斜（Heavy Hitters），注意它允许多个非单元素桶，比 `end-biased` 更宽泛 | IBM DB2（`compressed(V,F)`，默认 10 单值桶 + 20 等深桶） |

理清划分规则之后，另外四个正交维度分别回答“怎么建、桶里怎么猜、误差怎么保”：
- **构造算法**：一维 V-Optimal 可以用动态规划求精确解，可到了二维及以上，联合矩形最优划分被证明是 NP-Hard 问题（连特例都等价于平面矩形最优剖分）。因此多维直方图只能走贪心切分或查询驱动的在线演化路线。
- **值域近似假设（Value Approximation）**：给定一个桶的范围，里面到底出现过哪些值？早期 Equi-width 和 Equi-depth 默认走连续值假设（Continuous Value Assumption），把整数桶 `[1, 100]` 当成 100 个数全都出现过。Poosala 与 Ioannidis 换成了等间距假设（`uniform spread`）：每个桶多存一个整数 \(d_i\)（桶内真实出现过的不同值个数 `NDV`），再把这 \(d_i\) 个点按步长 \((v_{\max} - v_{\min}) / (d_i - 1)\) 均匀铺开。举个小例子就看出差别了：假设桶 `[1, 101]` 总频数是 `100`，实际只出现过 `{1, 51, 101}` 这 `3` 个值。连续值假设会算出单点频数 `100 / 101 ≈ 0.99`，而 `uniform spread` 直接还原出 `100 / 3 ≈ 33.3`，精度差出三十多倍。
- **频数近似假设与误差保证**：商用直方图几乎都在桶内拿总频数除以 \(d_i\) 做均值回填。正因为用均值回填，最小化桶内方差（`v-optimal`）和最小化点查平方误差天然就是同一件事。

单表误差看着还能兜住，可一旦查询进入多表连接，综述里敲响的警钟就非常现实了（PDF p. 3）。哪怕每张单表的基数估计只偏了一点，放进包含 \(J\) 次连接的分析查询里，局部误差一路相乘，最坏情况下会按连接次数呈指数级放大（Exponential Error Propagation）：

> "In particular, it was shown that, under some rather general conditions, in the worst case, errors propagate exponentially in the query size (i.e., in the number of joins), removing any hope for high-quality estimates for large multi-join queries." *(PDF p. 3)*

单列直方图彼此独立，遇到“城市和邮编高度绑定”这类跨列相关性很快就会失准。为了补这个缺口，论文横向梳理了多维直方图的三条主要路线（PDF p. 5–6）：

| 多维直方图代表作 | 空间划分拓扑 | 构造方式与数据来源 | 核心机制与代价权衡 |
| :--- | :--- | :--- | :--- |
| **`MHIST-2` (Poosala & Ioannidis)** | 两两不交的超矩形树（层次递归二分） | 离线扫描联合频数表 | 每步贪心挑选**边际分布最急需切分（MaxDiff 最大）**的单个维度一刀两断，显著优于多维等深交替切分 |
| **`GENHIST` (Gunopulos et al.)** | 允许高密度小桶叠在大背景桶之上（重叠覆盖） | 离线多趟网格密度识别 | 重叠区的估计密度等于各覆盖桶密度之和，用少量桶即可刻画斜向相关带，但需多趟扫描原表 |
| **`STHoles` (Bruno, Chaudhuri & Gravano)** | 父桶内递归“挖洞”嵌套子桶（扣洞后**有效区域严格不交**！） | **零离线扫描**，纯靠查询执行流逐算子反馈行数在线演化 | 遇到高误差子区间即从父桶分裂出子洞桶并扣减父桶计数与体积，合并相似兄弟桶防超预算 |

哪怕是多维直方图，前提依然是表乖乖躺在磁盘上、允许离线多扫几遍。一旦进入只能单遍过目的高速数据流，静态直方图直接出局，这也正是后文小波和线性 Sketch 登场的背景：

> "Moreover, in a data stream environment, static histograms are not an option at all, as there is no opportunity to store the incoming data or examine it more than once." *(PDF p. 6)*

### Ioannidis (VLDB 1993)：Universality of Serial Histograms——主化理论与等值连接方差最优性 {#paper-11}

- **论文来源**：Yannis E. Ioannidis, *Universality of Serial Histograms*, VLDB 1993 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/universality-of-serial-histograms.pdf)（Zipf 分布见 `Figure 1` PDF p. 4；10 表连接对比见 `Example 4.2` PDF p. 8；串行重组直观图见 `Figure 3` PDF p. 9；零期望偏差反例见 `Example 6.1` PDF p. 11）。

回头看开篇的 4 元素反例，按频数排完序再连续分桶的串行直方图（Serial Histogram，排序参数为频数 `F`）把单次自连接误差降到了零。早在 1991–1993 年初，Ioannidis 与 Christodoulakis 就证明过它在两表连接最坏情况下的最优性。可真正棘手的问题在后面：换成一棵 10 张甚至 \(N\) 张表的树状多表等值连接（Tree Equality-Join），而且同一张表里的两列还存在函数依赖或强相关性，串行直方图还能守住全局最优吗？

Ioannidis 在这篇独著论文里给出了肯定答案：

> "Specifically, serial histograms are shown to be optimal for arbitrary tree equality-join queries when the query result size is maximized, whether or not the attribute independence assumption holds, and when the query result size is minimized and the attribute independence assumption holds." *(PDF p. 1)*

为了把任意树状连接放进同一个代数框架里，论文先借用双向函数依赖 \(a_j \leftrightarrow a_{j+1}\)，把多关系同键团规整成链状 `t-clique` 查询。接着，整条链的真实连接基数 \(S\) 可以写成一串联合频数矩阵乘积的元素总和（`Theorem 2.3`，PDF p. 4）：

$$S = \mathbf{1}^T \cdot Z_0 Z_1 Z_2 \cdots Z_N \cdot \mathbf{1}$$

这个式子并不依赖“属性独立”假设。对于同时参与左右两次连接的中间表 \(R_j(a_j, a_{j+1})\)，\(Z_j\) 直接就是二维联合频数矩阵，第 \((u, w)\) 项记录 \((a_j=v_u, a_{j+1}=v_w)\) 实际共现了多少行。如果表内有函数依赖 \(a_j \to a_{j+1}\)，矩阵每行就最多只有一个非零元；两端的表则是向量或经双向函数依赖提升的对角矩阵。

建完直方图之后，优化器手里只有每个桶的平均频数，已经不知道哪个具体值对应多高的频数。在所有与这份直方图兼容的可能数据世界 \(\mathcal{W}_H\) 里，真实连接基数会落在区间 \([S_{\min}(H), S_{\max}(H)]\) 内。无论采用哪种确定性估计，最坏情况下的最大偏差都逃不开半区间宽度 \((S_{\max} - S_{\min}) / 2\)（或相对偏离函数 \(g(S_{\max}, S')\)）。想压低最坏误差，目标就非常明确：在桶结构规模固定时，尽量把上界 \(S_{\max}\) 压低、把下界 \(S_{\min}\) 抬高。

证明这件事用到的数学工具叫**主化偏序（Majorization）**。它的直觉其实像比较两个群体的贫富差距：假设两个总和相同的降序实向量 \(a, b\)，只要从大到小任意累加前 \(k\) 项（\(1 \le k < M\)），都有 \(\sum_{i=1}^k a_i \ge \sum_{i=1}^k b_i\)，就说 \(a\) 主化 \(b\)，记作 \(a \succ b\)。也就是说，\(a\) 的频数比 \(b\) 更集中在头部；而把桶内频数取均值，本质上是在做“劫富济贫”式的抹平。顺着这个直觉，作者推导出两条关键性质（`Theorem 3.1 / 3.2`，PDF p. 5–6）：

1. 按 Hardy-Littlewood-Pólya 重排不等式，想让矩阵连乘和 \(S\) 冲到最坏上界 \(S_{\max}\)，各张表必须把最高频和最高频对齐（全降序同向配对）；在属性独立假设下，想压到下界 \(S_{\min}\)，则把最高频和最低频反向错配。
2. 随便拿一个高低频混装的非串行直方图 \(H_{\text{non}}\)，只要保持各桶元素个数 \(n_i\) 不变，重新按真实频数降序连续切成串行直方图 \(H_{\text{ser}}\)（`Figure 3`，PDF p. 9），大数全聚进大桶、小数全聚进小桶，就必然满足主化链：

$$f_{\text{true}} \;\succ\; \bar{f}(H_{\text{ser}}) \;\succ\; \bar{f}(H_{\text{non}})$$

由于平方和 \(\sum x_i^2\) 和同序内积都是严格 Schur 凸函数（可以理解为越贫富不均、算出来的值越大），被夹在真实向量和非串行向量中间的 \(\bar{f}(H_{\text{ser}})\) 离真实极值最近，最坏偏差和方差也最小。`Theorem 4.2` 由此证出：不管表内属性是否独立，最大化树状等值连接结果 \(S\) 时，全串行直方图元组一定能拿到全局最优。`Theorem 5.4` 接着证明，在属性独立假设下最小化 \(S\) 时，全串行直方图同样全局最优。

论文 `Example 4.2`（PDF p. 8）给出了一个非常直观的数字对比：在 \(D = 100\) 个取值、Zipf 偏斜参数 \(z = 0.2\) 的 **10 表连接查询**上，不同分桶方式的相对误差差距极大：

| 直方图方案（每关系桶结构固定） | 桶划分方式简述 | 10 表等值连接相对误差 |
| :--- | :--- | :--- |
| **`Trivial`（平凡单桶）** | 全表退化为 1 个均匀桶（System R 默认假设） | **`57.39%`** |
| **`Nonserial`（5 桶非串行）** | 将高低频元素交错分入 `{2, 2, 2, 2, 92}` 五个桶 | **`54.99%`**（建了 5 个桶却几乎没比单桶强！） |
| **`Serial-(a)`（5 桶串行）** | 按频数降序连续切分为 `{2, 2, 2, 2, 92}`（隔离前 8 个高频尖峰） | **`17.16%`** |
| **`Serial-(b)`（5 桶均匀串行）** | 按频数降序连续切分为 `{14, 15, 19, 25, 27}` | **`11.56%`**（误差立降近 5 倍！） |

读到第 6 节（`Theorem 6.1` 与 `Example 6.1`，PDF p. 10–11），我注意到作者还拆穿了一个很有迷惑性的统计错觉。固定直方图桶统计量，在所有满足函数依赖的频数排列上算**有符号误差的数学期望**，代数展开后竟然刚好等于零：

> "Simple algebraic manipulations show that their sum is equal to the sum of the first two parentheses in (4)... Hence, E[S] - E[S'] = 0." *(PDF p. 11)*

期望无偏（\(\mathbb{E}[S - S'] = 0\)），是不是说明随便怎么分桶都能算准？完全不是。作者举了一个两值玩具反例：关系 \(R_0, R_2\) 的频数都是 `{1, 5}`，中间表 \(R_1\) 的两对值频数是 `{2, 10}`。如果用单桶均值估计，结果永远是 `72`。可在真实世界里，同向对齐时 \(S = 1\cdot 2\cdot 1 + 5\cdot 10\cdot 5 = 252\)（低估 `180`），反向对齐时 \(S = 1\cdot 10\cdot 5 + 5\cdot 2\cdot 1 = 60\)（高估 `12`）。正负误差在概率加权下碰巧抵消成了 `0`，但落到每一次具体查询，绝对误差 \(\mathbb{E}[|S - S'|]\) 大得离谱。

这也说明优化器不能只图一阶无偏，必须把由串行直方图决定的二阶方差（V-Optimality）压下来。当然，工程上为纯串行直方图维护显式键值映射太费空间，也不利于范围查询。因此工业界走了一条务实的折中路，就是前面 `#10` 提到的 `end-biased` / `compressed` 直方图。它只花十几个单元素桶把最尖的高频值按频数单独拎出来，吃下串行直方图 80% 的降方差红利；剩下的平滑长尾，照旧按属性值做等深或 MaxDiff 分桶。

---

## 跨越静态与流式边界：四大摘要家族的统一误差契约

一旦数据量长到 TB/PB 级，或者变成跨节点涌来的实时流，直方图就不够用了。数据库领域由此分化出随机采样、直方图、小波和 Sketch 四大家族。下面这张图按“更新约束—查询目标—误差契约”把它们放进了同一张选型地图：

![数据摘要四大家族谱系与误差契约路由](/images/diagrams/paper-sketch-synopsis-taxonomy.svg)

### Cormode, Garofalakis, Haas & Jermaine (FnTDB 2011)：Synopses for Massive Data——四大摘要的统一误差契约 {#paper-09}

- **论文来源**：Graham Cormode, Minos Garofalakis, Peter J. Haas, Chris Jermaine, *Synopses for Massive Data: Samples, Histograms, Wavelets, Sketches*, Foundations and Trends in Databases, Vol. 4, Nos. 1–3, 2011 (© 2012) · [原始 PDF（共 296 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/synopses-for-massive-data%3A-samples%2C-histograms%2C-wavelets%2C-sketches.pdf)（等深直方图范围界见 `Fig. 3.2` PDF p. 76；V-Optimal DP 见 PDF p. 103–104；Haar 小波反例见 `Table 4.1` PDF p. 158；KMV 去重示意参见 `Fig. 5.11` PDF p. 251）。

这部近三百页的长篇专著由四位分别专攻采样、小波直方图和流式 Sketch 的学者合写。它最有价值的地方，不是把四类算法简单拼在一起，而是用三把统一的尺子量清了各自的边界。具体看三个维度：能不能线性合并（Linear Mergeability），支持纯增流（Cash-Register）还是增删流（Turnstile），以及误差按 \(L_1\)、\(L_2\) 还是相对误差算账。

#### 1. 随机采样（Samples）：Horvitz-Thompson 方差耦合与连接独立性幻觉

不等概率采样里最基本的还原思路很直观：某条记录被抽中的概率越低，抽到它之后还原总量时给它的放大权重就越大。数学上这就是 Horvitz-Thompson (HT) 估计量：设元素 \(i\) 进入样本 \(S\) 的边际概率为 \(\pi_i > 0\)，总和 \(Y = \sum_{i=1}^N y_i\) 的无偏估计就是 \(\hat{Y} = \sum_{i \in S} y_i / \pi_i\)。但专著点出了采样碰到复杂算子时真正的软肋：

> "The key point here is that, whereas E[Y] only depends on the individual inclusion probabilities pi, the variance of Y depends on the joint inclusion probabilities pij, which can be challenging to calculate." *(PDF p. 29)*

期望只看单个元素的入选概率 \(\pi_i\)，方差却取决于任意两个元素同时入选的联合概率 \(\pi_{ij}\)。这直接解释了为什么**两个独立均匀样本做连接，结果不再是连接结果的均匀样本**（PDF p. 45）。

拿一组极简数字算一下方差就明白了。假设对表 \(R\) 和表 \(S\) 各抽 \(p = 10\%\) 的独立伯努利样本，做连接 `Sample(R) ⋈ Sample(S)` 后再乘 \(1/p^2 = 100\) 还原。考虑真实连接输出同为 `100` 行的两种数据形状：
- **拓扑甲（一对一均匀匹配）**：\(R\) 里 `100` 行分别匹配 \(S\) 里 `1` 行。任意两条输出行不共享任何基表记录，联合包含概率 \(\pi_{ij} = p^4 = 0.0001 = \pi_i \pi_j\)，彼此独立。代入公式算出的 HT 方差是 \(100 \times (1/0.01 - 1) = 9,900\)，标准差约 `99.5`。
- **拓扑乙（一对百星型倾斜）**：\(R\) 里只有 **1 条**核心记录 \(r_1\)，连上了 \(S\) 里的 `100` 条记录 \(\{s_1, \dots, s_{100}\}\)。单条输出行入选的概率还是 \(\pi_i = p^2 = 0.01\)，所以数学期望照样无偏地等于 `100`。可任意两条输出行 \((r_1, s_u)\) 和 \((r_1, s_v)\) 拴在左表同一枚硬币 \(r_1\) 上，联合入选概率一下跳高十倍：

$$\pi_{ij} = \Pr[r_1 \in S_R \land s_u \in S_S \land s_v \in S_S] = p^3 = 0.001 \;\gg\; \pi_i \pi_j = 0.0001$$

代进 HT 方差公式 \(\text{Var}(\hat{Y}) = \sum_i (\frac{1}{\pi_i} - 1) + \sum_{i \neq j} (\frac{\pi_{ij}}{\pi_i \pi_j} - 1)\)，交叉协方差项直接塞进 \(100 \times 99 \times (\frac{0.001}{0.0001} - 1) = 89,100\)，总方差推高到 `99,000`，标准差超过 `314`。落在实际运行里，\(90\%\) 的时候左表漏抽了 \(r_1\)，估计结果直接是 `0` 行；剩下 \(10\%\) 抽中了 \(r_1\)，估计值又猛跳到近 `1,000` 行。

在流式单表维护这一侧，经典做法是水塘采样（Reservoir Sampling）。第 \(i\) 个元素到达时，以 \(n / i\) 的概率收进样本并随机替换掉水塘里的一个旧槽位，扫一遍就能维持固定容量 \(n\) 的均匀无放回样本。如果流里还要支持任意删除，就得升级成带可逆计数的增删水塘变体。

#### 2. 直方图（Histograms）：确定性跨界误差与动态规划前缀和加速

换到等深直方图（每桶累计频数 \(N / B\)），它处理一维范围计数 \([l, r]\) 时有个很踏实的性质：完全包在区间里面的桶计数准确，误差**只会来自左右端点劈开的最多两个跨界桶**（`Fig. 3.2`，PDF p. 76）。不用做任何分布假设，加性误差上界就锁死在 \(\le 2 \cdot (N / B)\)；若对跨界桶按半桶折中估值，上界还能再收紧到 \(N / B\)。

至于一维 V-Optimal 直方图，想求全局精确解其实写起来并不复杂。先预计算一阶前缀和 \(P[k] = \sum_{i=1}^k f_i\) 和二阶前缀和 \(PP[k] = \sum_{i=1}^k f_i^2\)，任意单桶区间 \([i, j]\) 的平方误差代价都能在 \(O(1)\) 时间内查表算出：

$$\text{SSE}(i, j) = \big(PP[j] - PP[i-1]\big) - \frac{\big(P[j] - P[i-1]\big)^2}{j - i + 1}$$

有了单桶代价，再用标准动态规划递推：

$$D[b, j] = \min_{1 \le i \le j} \Big\{ D[b-1, i-1] + \text{SSE}(i, j) \Big\}$$

这样就能在 \(O(M^2 B)\) 时间、\(O(MB)\) 空间内求出全局最优解（PDF p. 103–104）。拿四点频数数组 \(f = [10, 12, 50, 52]\) 和桶预算 \(B = 2\) 手算一遍：先得 \(P = [10, 22, 72, 124]\)，\(PP = [100, 244, 2744, 5448]\)。枚举第二桶起点 \(i \in \{2, 3, 4\}\)：
- 切在 \(i = 2\)（`[10]` 与 `[12, 50, 52]`）：\(\text{SSE}(1,1) + \text{SSE}(2,4) = 0 + (5348 - 114^2/3) = 1016\)；
- 切在 \(i = 3\)（`[10, 12]` 与 `[50, 52]`）：\(\text{SSE}(1,2) + \text{SSE}(3,4) = (244 - 22^2/2) + (2704 - 102^2/2) = 2 + 2 = \mathbf{4}\)；
- 切在 \(i = 4\)（`[10, 12, 50]` 与 `[52]`）：\(\text{SSE}(1,3) + \text{SSE}(4,4) = (2744 - 72^2/3) + 0 = 1016\)。

DP 稳稳选中 \(i = 3\)，把全局平方误差从上千压到了 `4`；工程上还可以用 \((1+\epsilon)\) 稀疏单调切分把复杂度降到近线性。专著也顺带提醒了一个常见误区（PDF p. 86）：为了省全表扫描而改在随机样本上建等深或 V-Optimal 直方图时，桶边界本身会带上采样波动，原本的确定性误差界也就退化成带置信度的概率界了。

#### 3. 小波摘要（Wavelets）：Parseval 全局 \(L_2\) 最优与单点查询失真的反差

直方图是按区间一刀切，小波摘要换了一种压缩思路：反复把相邻两个数揉成一个平均值和一个半差值（细节系数 Detail Coefficients），就像从近景退到远景看一幅图，平坦区域里的差值全变成了零。对长度为 \(M = 2^k\) 的频数数组做自底向上的 Haar 小波分解，树高只有 \(\log_2 M\)。

用 4 元素数组 `a = [2, 2, 0, 4]` 走一遍两层分解就能看懂：
- **第 1 层（相邻成对）**：前半对 `[2, 2]` 均值是 `2`，半差是 `(2 - 2)/2 = 0`；后半对 `[0, 4]` 均值是 `2`，半差是 `(0 - 4)/2 = -2`。
- **第 0 层（全局根）**：把上一层均值 `[2, 2]` 再求均值得到全局均值 `2`，半差是 `(2 - 2)/2 = 0`。

4 个原始数无损变成了小波系数向量 \(W_a = [2, 0, 0, -2]\)，一半直接归零。一般地，只要把第 \(\ell\) 层（\(\ell = 0\) 为根层）的细节系数除以 \(\sqrt{2^{k - \ell}}\) 做归一化，Haar 小波基就成了一组标准正交基。按照线性代数里的 Parseval 定理，截断带来的全局平方误差总和，恰好等于被丢掉的归一化系数 \(c_j^*\) 的平方和：

$$\|a - \hat{a}\|_2^2 = \sum_{i=0}^{M-1} (a_i - \hat{a}_i)^2 \;=\; \sum_{j \notin \text{Top-}B} (c_j^*)^2$$

所以贪心留下绝对值最大的前 \(B\) 个归一化系数，在所有 \(B\) 项截断方案里天然就是全局 \(L_2\) 误差最优的。还原速度也很快：单点查询沿根到叶路径累加 \(\log_2 M + 1\) 项，任意范围和沿左右端点路径累加最多 \(2\log_2 M\) 项。

听起来很美，但专著在 `Table 4.1`（PDF p. 158）里放了一组 16 元素的重构实验，给“全局 \(L_2\) 最优”泼了盆冷水：

> "Conventional wavelet synopses optimized for overall L2 error may not always be the best choice for AQP systems. The quality of the approximate answers such synopses provide can vary widely, and users have no way of knowing the accuracy of any particular answer." *(PDF p. 157)*

在这组 16 个元素的例子里，保留最大的 8 个归一化系数之后，区间 `[0, 2]` 的真实和是 `285`，区间 `[3, 5]` 的真实和只有 `93`，两者差了三倍多。可小波重构给这两个区间算出的估计值竟然**一模一样，全是 `195`**。因为中等幅度的局部细节系数被一刀切归零，误差全砸在了特定子树里。如果业务在乎的是单点最大相对误差或绝对误差，就不能用简单的贪心截断，得改用小波树上的动态规划配额或随机取整（Randomized Rounding）。

#### 4. 线性素描（Sketches）：可加同态映射与三大误差标尺

前面三类结构碰上分布式分片并行汇总，或者高频增删流（General Turnstile Stream，允许加减计数且最终频数非负或有界），维护起来都很吃力。这时只能靠满足**线性同态性 \(S(a + \Delta) = S(a) + S(\Delta)\)** 的随机投影 Sketch：两个分片各自算好摘要，直接对应相加就等于全量摘要，单次更新开销也只有 \(O(\log(1/\delta))\)。

专著按误差标尺把频数矩 Sketch 家族拉平对比：
- **Count-Min Sketch**（下节 `#47` 细拆）：空间 \(O(\epsilon^{-1} \log(1/\delta))\)，误差锚定在一阶总流长 \(\epsilon \|a\|_1\) 上。
- **Count Sketch (Charikar et al.)**：哈希进桶时顺手乘一个随机正负号 \(\xi_j(i) \in \{-1, +1\}\) 对冲碰撞偏置，查询取各行中位数。空间放大到 \(O(\epsilon^{-2} \log(1/\delta))\)，换来更紧的二阶范数误差标尺 \(\epsilon \|a\|_2 = \epsilon \sqrt{F_2}\)。当分布比较平缓、或者头部尖峰已经剥离时，\(\|a\|_2 \ll \|a\|_1\)，精度比 Count-Min Sketch 高出一截。
- **AMS Sketch (Alon-Matias-Szegedy)**：用一个满足 **4-wise 独立**的随机符号函数 \(\xi: \{1..M\} \to \{-1, +1\}\) 维护单个线性计数器 \(Z = \sum_i \xi(i) a_i\)。这里有个常见疑问：为什么两两独立不够，非要 4-wise 独立（也就是任意 4 个不同键的符号组合彼此独立）？把平方期望和方差展开就清楚了。算一阶无偏时，两两独立（\(\mathbb{E}[\xi(i)\xi(j)] = 0, i\neq j\)）确实够用：

$$\mathbb{E}[Z^2] = \sum_i a_i^2 \underbrace{\mathbb{E}[\xi(i)^2]}_{=1} + \sum_{i \neq j} a_i a_j \underbrace{\mathbb{E}[\xi(i)\xi(j)]}_{=0} = \sum_i a_i^2 = F_2$$

可一旦要控住 \(Z^2\) 的方差 \(\mathbb{E}[Z^4] - (\mathbb{E}[Z^2])^2\)，展开四次方会出现四个不同下标相乘的交叉项 \(\xi(i)\xi(j)\xi(k)\xi(\ell)\)。只有两两独立时，四元组乘积的期望未必为零。必须拉高到 4-wise 独立，才能把所有非成对的四次交叉项清零，把方差锁在 \(\text{Var}(Z^2) = 2\sum_{i\neq j} a_i^2 a_j^2 \le 2 F_2^2\)。借此就能在 \(O(\epsilon^{-2}\log(1/\delta))\) 空间内无偏估算自连接大小 \(F_2\) 与两表连接内积 \(\langle a, b \rangle\)，误差为 \(\epsilon \|a\|_2 \|b\|_2\)。
- **零阶矩去重摘要对比（KMV vs 位图族，PDF p. 251–258）**：还有一类叫 **KMV（\(k\)-Minimum Values，`Fig. 5.11`）** 的结构，思路很朴素：把每个键哈希到 \([0, 1]\) 区间，只留下哈希值最小的前 \(k\) 个不同键。因为第 \(k\) 小的值 \(U_{(k)}\) 在均匀分布下的期望是 \(k / (\text{NDV} + 1)\)，反过来就得到无偏估计 \(\widehat{\text{NDV}} = (k - 1) / U_{(k)}\)，相对标准误大约 \(1/\sqrt{k-2}\)。专著指出这里同样没有通吃方案：单论单列 `NDV` 的字节效率，位图和寄存器族遥遥领先；但 KMV 手里留着真实的最小哈希键集合，做多集合并集、交集和 Jaccard 相似度估算时顺手得多。

---

## 亚线性概率计数与条件去重采样：从前导零位图到协调蓄水池

有了四大家族的宏观坐标，接下来我们挑出流式统计里最有代表性的三套引擎细拆。它们各自盯住一个硬骨头，用很干净的概率不变量破了局。下图把三套引擎的哈希路由、内存状态机和解码公式并排画在了一起：

![概率计数与去重采样三大引擎：FM/PCSA、Count-Min Sketch 与 Distinct Sampling](/images/diagrams/paper-sketch-fm-cms-distinct-sampling.svg)

### Flajolet & Martin (JCSS 1985)：Probabilistic Counting (FM / PCSA)——前导零位图与随机平均对数内存计数 {#paper-52}

- **论文来源**：Philippe Flajolet, G. Nigel Martin, *Probabilistic Counting Algorithms for Data Base Applications*, Journal of Computer and System Sciences 31(2), 1985, pp. 182–209 · [原始 PDF（共 28 页）](https://algo.inria.fr/flajolet/Publications/FlMa85.pdf)（`PCSA` 伪代码与误差表见 `FIG. 1` & `TABLE II` PDF p. 16；位图长度界见 PDF p. 21；Unix `man` 模拟实验见 `TABLE III / IV` PDF p. 23）。

回到开篇的第一个死局：内存远小于行数 \(N\)，既不能建哈希表存键，也不能排序去重，怎么单遍扫描估出 `COUNT(DISTINCT)`？

Flajolet 与 Martin 抓住了去重计数独有的代数性质——**幂等性（Idempotence）**。同一个键 \(x\) 无论出现 1 次还是 100 万次，它对摘要状态的改动必须完全一致。确定性哈希函数 \(h(x) \in \{0, 1\}^L\) 正好满足这个条件：相同的键永远映射出同一串伪随机比特。

接下来怎么从一串随机比特里反推出“大概见过多少个不同键”？打个比方，连续抛硬币，抛 2 次大概率就能见到一次“直接正面”，但要想连续抛到 9 次反面再出正面，平均得试 1,024 轮。论文把这个直觉定义成了比特串 \(y\) 的秩 \(\rho(y)\)：从最低有效位（最右侧）往左数，第一个 `1` 出现的 0 起始下标（例如 \(\rho(\dots\texttt{1}) = 0\)，\(\rho(\dots\texttt{10}) = 1\)，\(\rho(\dots\texttt{1000}) = 3\)）。在均匀哈希下，任意新键命中 \(\rho(h(x)) = k\) 的概率恰好按 \(2^{-(k+1)}\) 衰减。

于是只需要开一个长度仅为 \(L\) 比特的位图 `BITMAP[0..L-1]`（32 位就够覆盖数十亿基数），初始全 `0`。每来一条记录 \(x\)，就把 `BITMAP[ρ(h(x))]` 置为 `1`。重复键每次点亮的都是同一个位置，天然免疫重复计数。

扫完全表之后，该读位图的哪一位来反推不同键总数 \(n\)？不少二手资料以为初代 FM 算法是读“最高置 `1` 位”。其实翻看 1985 年原文会发现，Flajolet 刻意避开了抖动较大的最高位 \(P_n\)，转而读取 **`BITMAP` 里最左侧第一个还是 `0` 的下标 \(R_n\)（即最小未见秩）**。作者用 Mellin 变换和复分析泊松化方法，在 `Theorem 1` 中算出了 \(R_n\) 的渐近分布：

$$\mathbb{E}[R_n] = \log_2(\varphi n) + P(\log_2 n) + o(1), \qquad \varphi \approx 0.77351, \qquad \sigma(R_n) \approx 1.12127$$

式子里的周期摆动项 \(|P(u)| < 10^{-5}\)，在工程双精度下几乎可以忽略。更重要的是，它的标准差 \(\sigma(R_n) \approx 1.12\) 比最高置 `1` 位的标准差（约 \(1.87\)）缩窄了近四成。不过还原时一定别忘除以修正因子 \(\varphi \approx 0.77351\)，否则直接算 \(2^{R_n}\) 会系统性偏低约 \(23\%\)。

即便如此，单个位图仍有约 \(1.12\) 比特的标准差，放到指数 \(2^{R_n} / \varphi\) 上就是两倍左右的抖动。如果硬给每条记录跑 \(m\) 个独立哈希再取平均，CPU 开销就跟着翻 \(m\) 倍。既想**每次只算 1 次哈希、保持 \(O(1)\) 更新**，又想拿到 \(\sqrt{m}\) 倍的精度提升，该怎么办？论文给出的分桶技巧叫**随机平均（Stochastic Averaging，即 `PCSA` 算法）**，后来直接催生了 LogLog 与 HyperLogLog：

> "It turns out that an effect very similar to straight averaging may be achieved by a device that we call stochastic averaging. The idea consists in using the hashing function in order to distribute each record into one of m lots, computing a = h(x) mod m." *(PDF p. 15)*

做法非常利落（`FIG. 1`，PDF p. 16）：准备 \(m = 2^p\) 个位图（比如 \(m = 64\) 或 \(256\)）。每来一条记录 \(x\)，只算一次哈希 \(h(x)\)，拿低位挑桶，拿高位算秩，几行位运算就完事：

```c
// PCSA 单遍流式更新（每个元素仅需 1 次哈希与 2 条位指令！）
uint32_t hv    = hash32(x);
uint32_t alpha = hv & (m - 1);          // 低 p 位决定分桶号 α = h(x) mod m
uint32_t quot  = hv >> p;               // 高位商 q = h(x) div m
int      rank  = __builtin_ctz(quot);   // ρ(q)：最低有效位首个 1 的 0 起始下标
BITMAP[alpha] |= (1u << rank);          // 幂等置位，天然支持重复与并行 OR 合并

// 查询解码：统计每桶最左 0 位下标 R[j]（即最低未见秩），对数均值后指数还原
double sum_R = 0.0;
for (int j = 0; j < m; ++j)
    sum_R += __builtin_ctz(~BITMAP[j]); // 取反后 ctz 恰为最左 0 的下标！
double est_ndv = ((double)m / 0.77351) * pow(2.0, sum_R / m);
```

\(n\) 个不同元素就这样均匀分流到 \(m\) 个子桶，每桶期望承接 \(n / m\) 个键。解码时先把 \(m\) 个位图的最左零位下标求算术平均（在对数尺度上平均），再做指数还原并乘回 \(m / \varphi\)：

$$\hat{n}_{\text{PCSA}} = \left\lfloor \frac{m}{\varphi} \cdot 2^{\frac{1}{m}\sum_{j=0}^{m-1} R^{(j)}} \right\rfloor$$

为什么必须先平均 \(R^{(j)}\) 再取 \(2^{(\cdot)}\)（即几何平均），而不能先算 \(2^{R^{(j)}}\) 再算算术平均？因为一旦某个桶碰巧撞上一次极小概率的大秩，指数放大后会把算术平均直接拉偏。`Theorem 2` 给出 `PCSA` 的乘性偏置仅 \(1 + 0.31/m + o(1/m)\)，渐近相对标准误差为：

$$\text{RSE}(\hat{n}_{\text{PCSA}}) \approx \frac{0.78}{\sqrt{m}}$$

翻到论文 `TABLE II`（PDF p. 16），几档常见桶数对应的内存和精度账目很清楚：

| 子位图数 \(m\) | 32 位字总内存开销 | 理论乘性偏置 \(1 + 0.31/m\) | 渐近相对标准误 \(\text{RSE}\) | 典型适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **`m = 16`** | `64 Bytes` | `1.019`（`+1.9%`） | **`19.5%`** | 极窄内存槽位下的粗粒度基数数量级感知 |
| **`m = 64`** | `256 Bytes` | `1.005`（`+0.5%`） | **`9.7%`** | 数据库单列常规统计（论文推荐甜点值） |
| **`m = 256`** | `1,024 Bytes` (`1 KB`) | `1.001`（`+0.1%`） | **`4.8%`** | 高精度优化器编目与跨分片 `COUNT(DISTINCT)` |
| **`m = 1024`** | `4,096 Bytes` (`4 KB`) | `1.0003` | **`2.4%`** | 近似报表仪表盘与实时流监控 |

至于单个位图该开多长，作者也给了明确上界（PDF p. 21）：

> "Since the probability distribution of the R-parameter has a very steep distribution, it suffices to select L in such a way that L > log2(n/nmap) + 4." *(PDF p. 21)*

更有意思的是，这 \(L\) 个比特还能继续往里压（PDF p. 21–22）。随着新键不断涌入，每个位图的低位很快填成实心的 `111...1`，高位全空着 `000...0`。真正决定 \(R^{(j)}\) 的信息，只集中在 `1` 和 `0` 交界处宽约 8 比特的过渡带（Fringe）上。所以每个子桶其实只需要两样东西：
- 一个约 \(\lceil \log_2 L \rceil \approx 5\) 比特的左边界指针 `base`，记下连续全 `1` 前缀推到了第几位；
- 一个固定 `8` 比特的滑动窗口位图，只要最低位变成 `1` 就右移窗口并递增 `base`。

这样单桶空间直接从 \(O(\log N)\) 比特降到理论下界级的 \(O(\log \log N)\) 比特（总空间 \(O(m \log \log N)\) 比特）。后来 Durand & Flajolet (2003) 提出只存最高位下标 5 比特寄存器、改用调和平均压制离群值的 LogLog 与 HyperLogLog，血脉正是从这里长出来的。

而且由于位图只做单调置 `1`，多节点并行扫描后的 `PCSA` 摘要只要按位或（Bitwise `OR`）就能无损合并。工程落地时只需留心两个边界：
- **小基数非线性区**：当每桶平均不同键数太少（\(n / m \lesssim 10\text{–}20\)，大量桶还空着）时，渐近公式会明显偏高，需要切回原文的小基数修正表或按空桶比例估算（Linear Counting）。
- **删除流扩展**：单比特置 `1` 之后分不清是被 1 个键还是 50 个键点亮的。如果要支持增删流（Turnstile），需要按论文 PDF p. 24 的方案把每个比特换成小宽度引用计数器，增流 `+1`、删流 `-1`。

### Cormode & Muthukrishnan (J. Algorithms 2005)：Count-Min Sketch——单侧哈希碰撞噪声与线性流摘要 {#paper-47}

- **论文来源**：Graham Cormode, S. Muthukrishnan, *An Improved Data Stream Summary: The Count-Min Sketch and its Applications*, Journal of Algorithms 55(1), 2005, pp. 58–75 · [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/an-improved-data-stream-summary%3A-the-count-min-sketch-and-its-applications%2C-journal-of-algorithms.pdf)（点查与内积证明见 PDF p. 6–9；二进区间树见 PDF p. 10–11；复杂度汇总见 `Table 1` PDF p. 15）。

`PCSA` 解决了零阶矩 `NDV`，但它只记总数、不认单个键。如果我想追问某个热点键 \(i\) 出现了几次（点频数 \(a_i\)）、哪些键占了总流量的 `1%` 以上（Heavy Hitters），或者流数据的分位数（Quantiles），位图就答不上来了。早期的 AMS 和 Count Sketch 需要 4-wise 独立哈希、随机正负号外加 Chernoff 界，空间关于 \(1/\epsilon\) 是平方级的 \(O(\epsilon^{-2})\)，大 \(O\) 后面藏着的常数因子更是超过 `256`。

Cormode 与 Muthukrishnan 换了个极朴素的角度：在非负频数流（\(a_k \ge 0\)）里，哈希碰撞只会把别人的正计数错加到自己桶里，读数只多不少。既然误差本来就朝一边偏，为什么还要硬塞随机正负号去制造双向晃动？干脆多开几行独立哈希表，查询时取所有行的最小值（`Min`），那个撞得最轻的桶自然就是最紧的上界。

这套 **Count-Min Sketch (`CMS`)** 的核心证明只用四步初等概率论就能讲清（`Theorem 1`，PDF p. 7–8）：
1. **结构与更新**：开一个 \(d\) 行 \(w\) 列的非负整数矩阵 \(\text{count}[1..d, 1..w]\)。宽度取 \(w = \lceil e / \epsilon \rceil\)（\(e \approx 2.718\)；注：原文 PDF p. 7 正文把 \(w = b/\epsilon\) 错印成了 `w = \epsilon / b`，顺着后文期望推导即可确认应为 \(w = \lceil e/\epsilon \rceil\)），行数取 \(d = \lceil \ln(1/\delta) \rceil\)。每行配一个只需要两两独立（Pairwise Independent，比如极快的 `(a*x + b) mod p mod w`）的哈希函数 \(h_j: \{1..n\} \to \{1..w\}\)。收到更新 \((i_t, c_t)\) 时，对每一行累加 \(\text{count}[j, h_j(i_t)] \mathrel{+}= c_t\)。
2. **碰撞噪声拆解**：只要底层频数向量非负（\(a_k \ge 0\)，包括纯增流和不会出现负库存的严格增删流 Strict Turnstile），第 \(j\) 行桶里的读数就是真实频数加上同桶其他键带来的碰撞噪声 \(X_{i,j}\)：

$$\text{count}[j, h_j(i)] = a_i + X_{i,j}, \qquad X_{i,j} = \sum_{k \neq i} \mathbb{I}\big[h_j(k) = h_j(i)\big] \cdot a_k \;\ge\; 0$$

3. **两两独立期望 + Markov 不等式**：因为哈希函数两两独立，两个不同键撞进同一桶的概率 \(\Pr[h_j(k) = h_j(i)] \le 1/w \le \epsilon / e\)，由期望线性性马上得出单行噪声的期望上界：

$$\mathbb{E}[X_{i,j}] = \sum_{k \neq i} \Pr\big[h_j(k) = h_j(i)\big] \cdot a_k \;\le\; \frac{1}{w} \sum_{k=1}^{n} a_k = \frac{\|a\|_1}{w} \;\le\; \frac{\epsilon \|a\|_1}{e}$$

一个非负随机变量的平均值已经压得很低，它就不太可能频繁冒出远超均值的大值。套上最基础的 Markov 不等式，单行碰撞噪声超标的概率不超过 \(1/e\)：

$$\Pr\big[X_{i,j} > \epsilon \|a\|_1\big] \;\le\; \frac{\mathbb{E}[X_{i,j}]}{\epsilon \|a\|_1} \;\le\; \frac{1}{e}$$

4. **取 `Min` 压低失效率**：查询输出 \(\hat{a}_i = \min_{1 \le j \le d} \text{count}[j, h_j(i)]\)。由于每一行都满足 \(\text{count}[j, h_j(i)] \ge a_i\)，下界 \(\hat{a}_i \ge a_i\) 百分百成立（单侧误差）。而上界被打破，只有当全部 \(d\) 个独立哈希行**同时**发生超标碰撞时才会发生，概率至多为 \((1/e)^d \le e^{-\ln(1/\delta)} = \delta\)：

$$\Pr\Big[a_i \;\le\; \hat{a}_i \;\le\; a_i + \epsilon \|a\|_1\Big] \;\ge\; 1 - \delta$$

用一个 \(d = 3, w = 4\) 的小快照就能看清这个过程。假设真实流里有热键 `A: 100`、`B: 80` 和查询键 `C: 5`：
- 第 1 行哈希里，`C` 撞上热键 `A`，桶读数是 `5 + 100 = 105`；
- 第 2 行哈希里，`C` 又撞上热键 `B`，桶读数是 `5 + 80 = 85`；
- 第 3 行哈希里，`C` 落进了空桶，读数保持干净的 `5`。

查询 `C` 时算 \(\min(105, 85, 5) = 5\)，前两行高出几十倍的碰撞噪声直接被第 3 行挡在门外。整个证明没碰高阶矩也没用 Chernoff 界，隐藏常数因子从 `256+` 降到了 `e ≈ 2.72 < 3`：

> "This allows a simple calculation of the failure probability, without recourse to Chernoff bounds. This significantly improves the constants involved: in [5], for example, the constant factors within the big-Oh notation is at least 256; here, the constant factor is less than 3." *(PDF p. 8)*

> "The error bound here is one-sided, as opposed to all previous constructions which gave two-sided errors. This brings benefits for many applications which use sketches." *(PDF p. 8)*

不过单侧 `Min` 聚合有一个铁前提：\(X_{i,j} \ge 0\)。如果数据流允许最终频数取负值（广义有符号向量），某一行碰上一堆负数碰撞就会把 \(\min_j\) 拉到远低于真实值 \(a_i\)。遇到这种情况，论文 `Theorem 2`（PDF p. 8）证明必须改取各行中位数（`Median`）：把单行越界概率压到 \(< 1/8\)，再用 Chernoff 界控住过半行出错的概率。代价是放弃单侧确定性下界，退回 \(a_i \pm 3\epsilon \|a\|_1\) 的双侧界。

靠着这张线性计数器矩阵，`CMS` 顺手拿下了三项常见的数据库流式任务（PDF p. 9–15，`Table 1`）：

- **两表连接大小 / 内积估计 \(\langle a, b \rangle\)**：把两张表各自 `CMS` 的同一行桶逐位乘起来再求和：

$$\widehat{\langle a, b \rangle}_j = \sum_{k=1}^{w} \text{count}_a[j, k]\cdot \text{count}_b[j, k] = \langle a, b \rangle + \sum_{\substack{p \neq q \\ h_j(p) = h_j(q)}} a_p b_q$$

非负交叉项照样只增不减，对各行取 \(\min_{1 \le j \le d}\)，用 \(O(\epsilon^{-1}\log(1/\delta))\) 空间就能拿到 \(\langle a, b \rangle + \epsilon \|a\|_1 \|b\|_1\) 的单侧上界。

- **二进区间分层（Dyadic Ranges）求范围和与 \(\epsilon\)-分位数**：如果查长区间 \([l, r]\) 时老老实实逐点查 \(r - l + 1\) 次 `CMS` 再相加，加性误差会乘上区间长度变成 \((r - l + 1)\epsilon \|a\|_1\)，很快失真。作者的解法像拼尺子刻度：在值域 \(\{1..n\}\) 上建 \(\log_2 n + 1\) 层二进区间树，第 \(\ell\) 层追踪粒度为 \(2^\ell\) 的对齐块 \([k\cdot 2^\ell + 1,\, (k+1)\cdot 2^\ell]\)。每层放一个精度缩放到 \(\epsilon' = \epsilon / (2\log_2 n)\)、失效率缩放到 \(\delta' = \delta / (2\log_2 n)\) 的 `CMS`。任意连续范围 \([l, r]\) 都能拆成最多 \(2\log_2 n\) 个互不相交的对齐块。拿值域 `[1..16]` 里的 `[2, 14]` 举例，原本 13 个点拆完只需要 5 块：

$$[2, 14] \;=\; [2, 2] \;\cup\; [3, 4] \;\cup\; [5, 8] \;\cup\; [9, 12] \;\cup\; [13, 14]$$

把这至多 \(2\log_2 n\) 个块的单侧估值加起来，总过估计正好稳稳控制在 \(2\log_2 n \cdot \epsilon' \|a\|_1 = \epsilon \|a\|_1\) 以内。能用 \(\epsilon \|a\|_1\) 精度算任意前缀和 \([1, x]\) 之后，在值域上做 \(\log_2 n\) 步二分找第一个跨过 \(\phi \|a\|_1\) 的位置，就能在增删流里算出 \(\epsilon\)-近似分位数。

- **高频重尾项（\(\phi\)-Heavy Hitters）**：在纯增流里配一个总计数 \(N\) 和容量 \(O(1/\phi)\) 的最小堆，新元素更新完 `CMS` 只要估值 \(\hat{a}_i \ge \phi N\) 就进堆。到了增删流，直接复用上面的二进区间树自顶向下剪枝搜索，块估值低于 \(\phi \|a\|_1\) 的整棵子树直接跳过。

论文 `Table 1`（PDF p. 15）把 `CMS` 和既有最优流式算法的空间复杂度摆在了一起，\(1/\epsilon\) 降次带来的差距非常直观：

| 流式近似统计问题 | 既有 Sketch 最优空间（AMS / Count Sketch 等） | Count-Min Sketch 空间复杂度 | 关键突破点 |
| :--- | :--- | :--- | :--- |
| **点频数与内积估计** | \(O\big(\frac{1}{\epsilon^2}\log\frac{1}{\delta}\big)\)（双侧误差） | **\(O\big(\frac{1}{\epsilon}\log\frac{1}{\delta}\big)\)**（单侧误差） | \(1/\epsilon\) 从二次方降至一次方，常数因子 `< 3` |
| **一维范围和与 \(\epsilon\)-分位数** | \(O\big(\frac{1}{\epsilon^2}\log^2 n \log\frac{\log n}{\delta}\big)\) 或仅支持纯增流 | **\(O\big(\frac{1}{\epsilon}\log^2 n \log\frac{\log n}{\delta}\big)\)** | 原生支持增删流（Strict Turnstile）分位数二分定位 |
| **增删流 \(\phi\)-Heavy Hitters** | \(O\big(\frac{1}{\phi^2}\log n \log\frac{\log n}{\delta}\big)\) | **\(O\big(\frac{1}{\phi}\log n \log\frac{n}{\phi\delta}\big)\)** | 二进树剪枝将对阈值 \(\phi\) 的依赖压回线性反比 |

同时也要记清 `CMS` 的软肋：它的误差尺子始终系在总流长 \(\epsilon \|a\|_1\) 上。假设总流长 \(\|a\|_1 = 10^8\)、\(\epsilon = 10^{-4}\)，加性容差就有 `10,000`。这个宽容度对出现几十万次的热键不算事，可要是去查一个真实频数只有 `5` 的冷门长尾键，真值早就被碰撞噪声埋掉了。

### Gibbons (VLDB 2001)：Distinct Sampling——哈希层级协调准入与带谓词条件去重采样 {#paper-49}

- **论文来源**：Phillip B. Gibbons, *Distinct Sampling for Highly-Accurate Answers to Distinct Values Queries and Event Reports*, VLDB 2001 · [原始 PDF（共 10 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/distinct-sampling-for-highly-accurate-answers-to-distinct-values-queries-and-event-reports.pdf)（精度与误差对比见 `Figure 5–10` & `Table 1` PDF p. 7–8；呼叫中心实测见 `Table 2` PDF p. 9）。

看到这里，一个很现实的业务缺口就露出来了。真实报表里很少跑光秃秃的全表 `SELECT COUNT(DISTINCT customer_id) FROM orders`，分析师写得最多的往往带着临时拼接的过滤条件：

```sql
SELECT COUNT(DISTINCT customer_id)
FROM   orders
WHERE  region = 'APAC'
  AND  order_date >= '2026-10-01'
  AND  discount > 0.20;
```

难就难在，提前建离线摘要或者维护流式样本时，我们根本不知道未来用户会在 `WHERE` 里挑哪几列做组合过滤。回头看前面的工具箱，两头都不太顺手：
- `FM / PCSA / HyperLogLog` 在哈希入桶那一刻就已经把 `region`、`order_date`、`discount` 等其他列扔干净了，总不能给指数级组合的每个过滤条件各建一个 Sketch。
- 均匀行采样倒确实留着完整元组列，可开篇反例一已经算过账了：高频大客户会把样本塞满，只下过一单的长尾客户几乎全被漏掉。

贝尔实验室的 Phillip Gibbons 在 VLDB 2001 提出的 **Distinct Sampling（去重协调采样）**，用一套双层协调蓄水池同时解开了这两头死结。它的思路像把 `FM` 位图和水塘采样拼在了一起：决定“留不留”时按不同键值均匀抽样（不受重复频数偏斜干扰），真正存下来的是每个入选键的原始数据行，留待查询时随便套 `WHERE` 条件。

在给定最大行槽位预算 \(B\) 下，单遍扫描全表维护样本池 `S` 与全局准入门槛 \(\ell\)（初始 \(\ell = 0\)），分两层配合（PDF p. 3–5）：

1. **第一层：基于确定性 `die-hash` 的键值协调准入**。和逐行乱抛硬币不同，这里把硬币绑在键值 \(v\) 上：借用 `FM` 的几何哈希思路，定义一个只看目标列键值 \(v\) 的确定性哈希函数 \(\text{die-hash}(v) \in \{0, 1, \dots\}\)，让任意不同键命中层级 \(\ge k\) 的概率恰好为 \(2^{-k}\)。扫描到某一行元组 \(r\)（目标列取值为 \(v\)）时：
   - 如果 \(\text{die-hash}(v) < \ell\)，直接跳过；
   - 如果 \(\text{die-hash}(v) \ge \ell\)，该键就拿到准入资格。因为 `die-hash(v)` 只依赖键 \(v\)，同一个客户 `cust_42` 在表里出现 1 次还是 10,000 次，算出的层级分毫不差。他的订单要么一起有资格进池子，要么一次都不进。
   - **批量升级淘汰**：只要样本池占用的总槽位数超过预算 \(B\)，就把当前处于最低层级 `die-hash(v) == ℓ` 的键连同关联行整批踢出去，再把门槛抬高一层 \(\ell \leftarrow \ell + 1\)。这样在任何时刻都能守住一条干净的不变量：

> "The invariant we maintain throughout is that S contains all the distinct values appearing in the scanned portion of the table whose die-level is at least l, and no other distinct values. Because levels for distinct values are chosen at random, S contains a uniform sample of the distinct values in the scanned portion." *(PDF p. 4)*

2. **第二层：每键定长水塘 `valSampSize = t` 与 `dummy` 计数行**。只有第一层还拦不住一个麻烦：万一某个幸运跨过门槛 \(\ell\) 的批发大客户名下有 `500,000` 条订单，把他的行全塞进来很快就会把预算 \(B\) 撑爆，把门槛 \(\ell\) 逼高、把其他键全挤出局。Gibbons 因此给每个入选键 \(v\) 设了单键上限 `valSampSize`（记作 \(t\)）：
   - 当键 \(v\) 累计出现次数 \(c_v \le t\) 时，原样留下它的全部 \(c_v\) 条完整元组，单次长尾键一行不丢；
   - 一旦出现第 \(t+1\) 次（\(c_v > t\)），这个键就切到容量为 \(t\) 的键内水塘采样（第 \(c_v\) 次到达时以 \(t / c_v\) 概率随机替换已存的 \(t\) 行之一）。同时在池子里多占 1 个槽位放一条不参与查询的 `dummy` 元数据行，专门记下精确累计数 \(c_v\)，好让后续还能算准替换概率 \(t / c_v\)（`dummy` 行同样计入总预算 \(B\)）。

查询解码非常直白：扫描 `S` 中所有非 `dummy` 真实元组，照常执行用户的任意 `WHERE P(...)` 过滤条件，数出通过过滤的不同键值个数 \(d_{\text{pass}}\)，最后乘上层级放大因子，给出无偏估计：

$$\widehat{\text{NDV}}(P) = d_{\text{pass}} \cdot 2^{\ell}$$

拿总预算 \(B = 4\) 槽、单键水塘上限 \(t = 2\) 走一遍 5 步追踪表，就能把这套状态机看透（设确定性哈希给出 \(\text{die-hash}(u_1) = 1\)、\(\text{die-hash}(u_2) = 0\)、\(\text{die-hash}(u_3) = 2\)）：

| 到达记录 | 准入门槛 \(\ell\) | 协调动作与槽位变化 | 当前样本池 `S`（最多 \(B=4\) 槽） |
| :--- | :--- | :--- | :--- |
| **`(u1, 'APAC')`** | `ℓ = 0` | `level(u1)=1 >= 0`，接纳第 1 行 | `{(u1, 'APAC')}`（1 槽） |
| **`(u1, 'EMEA')`** | `ℓ = 0` | `u1` 第 2 行，`c_u1 = 2 <= t`，直接接纳 | `{(u1,'APAC'), (u1,'EMEA')}`（2 槽） |
| **`(u1, 'APAC')`** | `ℓ = 0` | `u1` 第 3 行（`c_u1=3 > t`）！以 `2/3` 概率水塘替换，并挂入 `dummy` 计数槽 | `{(u1,'APAC'), (u1,'APAC'), dummy(u1, cnt=3)}`（3 槽） |
| **`(u2, 'APAC')`** | `ℓ = 0` | `level(u2)=0 >= 0`，接纳后恰满 4 槽 | 上述 3 槽 `+ {(u2, 'APAC')}`（4 槽满） |
| **`(u3, 'APAC')`** | `ℓ = 0 → 1` | `level(u3)=2 >= 0` 触发溢出！整批驱逐所有 `level==0` 的键（`u2` 出局），门槛升为 **`ℓ = 1`** | `u1` 的 3 槽 `+ {(u3, 'APAC')}`（4 槽） |

这时如果来一条查询 `SELECT COUNT(DISTINCT user) FROM orders WHERE region = 'APAC'`，引擎跳过 `dummy(u1, cnt=3)`，在真实行里数出 `u1` 和 `u3` 两个满足条件的键（\(d_{\text{pass}} = 2\)），再乘以 \(2^{\ell} = 2^1 = 2\) 输出 `4`。既没让连下 3 单的热户 `u1` 挤掉罕见键 `u3`，又把 `region` 列完整留到了查询期。

单键上限 \(t\) 该设多大，取决于查询会不会按其他列过滤。如果提前确定查询没有过滤谓词，或者条件只写在目标列自己身上，那直接把 \(t\) 设成 `1` 最划算，可以把所有槽位全拿来装更多不同键：

> "For queries without predicates, or queries with predicates only on the target attribute, the valSampSize t could be set to 1, resulting in the best performance for distinct sampling on such queries, because the available storage would be devoted entirely to distinct values (and not to multiple rows with the same value)." *(PDF p. 5)*

反过来，一旦查询带上非目标列条件 `P`，误差就会受两层选择率夹击（`Theorem 2`，PDF p. 5–6）：
- **键间目标选择率 \(q_{\text{tar}}\)**：真实满足谓词的不同键占总 `NDV` 的比例；
- **键内行选择率 \(q_{\text{val}}(v)\)**：某个真实合规的键 \(v\) 名下，满足 `P` 的行占该键总行数 \(c_v\) 的比例。

拿个具体场景算一笔账就知道键内漏检有多容易发生。假设某位大客户一共下了 `100` 单，其中只有 `1` 单用了八折优惠券（\(q_{\text{val}}(v) = 0.01\)），而单键水塘只留了 \(t = 5\) 行。那么样本里恰好漏掉这唯一一张优惠订单、把这位合规客户错判为“不满足条件”的概率高达 \(1 - 5/100 = 95\%\)。

定理因此给出了明确的配额公式：针对关心的最低选择率下限 \((q_{\text{tar}}^*, q_{\text{val}}^*)\)，只要取单键水塘容量 \(t = \Theta\big(\ln(1/\delta) / q_{\text{val}}^*\big)\)、总预算 \(B = \Theta\big(t \ln(1/\delta) / (q_{\text{tar}}^* \epsilon^2)\big)\)，就能以 \(1 - \delta\) 置信度把相对误差压在 \(\epsilon\) 以内。工程上常用的经验值是 \(t = \min(\lceil 2/q \rceil, B/50)\)，比如要支撑最低 `2%` 的谓词选择率，就取 \(t = 100\)。

实验数据很扎实地兑现了这套理论（PDF p. 7–9）。在合成偏斜数据和百万级电信呼叫中心日志上，传统 `GEE`、`AE` 均匀行样本估计器的相对误差动辄飙到 `70%–3,000%`，而 Distinct Sampling 全程把误差控在 `0%–10%`。在复杂的多属性会话报表（Event Reports）上，仅用 `1%` 样本就把查询时间从 `216` 秒降到了 `2` 秒。更极端的场景里，内存受限导致原表精确排序发生严重磁盘颠簸，耗时拉长到 `5 小时 26 分钟`；当 \(t = 25\) 覆盖单个客户的最大会话长度后，`5%` 的去重样本只花 `10` 秒就交出了几乎零误差的结果。日常维护时只需注意高频删除：增量插入能直接在线过双层准入，可要是大量删除把池子掏空变稀疏，就得触发后台重扫，把准入门槛 \(\ell\) 降回来。

---

## 全景对比：六篇经典文献的选型坐标与误差契约

把这六篇横跨二十六年的代表作放进同一张表里，每种摘要是用什么代价换取哪条统计不变量，一眼就能看清：

| 论文与结构 | 核心空间复杂度 | 单次更新 / 构造代价 | 最擅长的目标算子 | 误差契约形式 | 关键失效机制与工程边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **[#10](#paper-10) Ioannidis (2003)**<br>直方图五维谱系 `p(s,u)` | \(\beta\) 个桶（通常百字节至数 KB） | 离线排序扫描；1D V-Optimal 为 \(O(D^2\beta)\)，MaxDiff 为 \(O(N\log N)\) | 单列范围选择率、点查与代价优化器基数传递 | 等深范围误差 \(\le 2N/\beta\)；多连接最坏误差随连接数指数放大 | 多维最优划分 NP-Hard；静态直方图无法在无落盘单遍流上直接构造 |
| **[#11](#paper-11) Ioannidis (1993)**<br>串行直方图 `Serial` | \(\beta\) 个频数桶 + 显式键值归属映射 | 需按频数 `F` 排序聚类（工业常退化为 `end-biased` / `compressed`） | 任意树状多表等值连接基数上下界与均方误差 | 主化偏序证明最大化 \(S\)（无论独立与否）及独立最小化 \(S\) 全局最优 | 破坏值域区间连续性，纯串行结构无法直接插值范围谓词；期望零偏掩盖高方差 |
| **[#09](#paper-09) Cormode et al. (2011)**<br>四大摘要统一综述 | 样本 \(O(n)\)；小波 \(O(B)\)；Count/AMS \(O(\epsilon^{-2}\log\frac{1}{\delta})\) | 水塘/Sketch 单遍流式更新；Haar 小波分解 \(O(M)\) | 覆盖聚合和、范围和、\(F_2\) 内积与流式近似查询 (AQP) | HT 依赖联合包含概率 \(\pi_{ij}\)；Count/AMS 达 \(\epsilon\|a\|_2\) 级双侧界 | 独立行样本直接做 Join 因共享基表元组破坏独立性；小波全局 \(L_2\) 最优不保单点精度 |
| **[#52](#paper-52) Flajolet & Martin (1985)**<br>`FM` / `PCSA` 位图 | \(m\) 个 \(L\) 比特位图（滑动窗极限 \(O(m\log\log N)\) 比特） | 每次仅 1 次哈希分桶置位，\(O(1)\) 时间，支持按位 `OR` 并行合并 | 全表或单维度超大规模去重计数 `COUNT(DISTINCT)` (\(F_0\)) | 渐近相对标准误 \(\approx 0.78/\sqrt{m}\)，偏置 \(1 + 0.31/m\) | 丢弃非目标列故不支持事后任意 `WHERE` 过滤；\(n/m \lesssim 20\) 需小基数非线性修正；原生不支持删除 |
| **[#47](#paper-47) Cormode & Muthukrishnan (2005)**<br>`Count-Min Sketch` | \(w=\lceil e/\epsilon\rceil, d=\lceil\ln\frac{1}{\delta}\rceil\)，总计 \(O(\epsilon^{-1}\log\frac{1}{\delta})\) 计数器 | \(d\) 次两两独立哈希累加，\(O(\log\frac{1}{\delta})\)，原生支持线性加减合并 | 高频点查、Heavy Hitters、内积、二进区间范围和与流式分位数 | 非负向量下 `Min` 单侧保证 \(a_i \le \hat{a}_i \le a_i + \epsilon\|a\|_1\)（概率 \(\ge 1-\delta\)） | 误差正比于总流长 \(\|a\|_1\)，长尾低频键易被碰撞噪声淹没；出现负分量时须改用 `Median` 双侧界 |
| **[#49](#paper-49) Gibbons (2001)**<br>`Distinct Sampling` | 固定行槽位预算 \(B = \Theta\big(\frac{t\ln(1/\delta)}{q_{\text{tar}}^*\epsilon^2}\big)\) | 单遍扫描协调 `die-hash` 层级准入 + 键内水塘替换 | **带事后未知 `WHERE` 谓词的条件 `COUNT(DISTINCT)`** 与复杂会话报表 | 以 \(1-\delta\) 概率达相对误差 \(\le \epsilon\)（需 \(t = \Theta(\ln(1/\delta)/q_{\text{val}}^*)\)） | 若键内满足谓词的行占比极低（\(q_{\text{val}} \ll 1/t\)）会产生漏检低估；大量删除后需重扫回降层级 \(\ell\) |

对照今天的数据库内核，这六篇论文沉淀下来的分工路线其实相当清晰：
- **优化器编目层（Catalog Statistics）**：PostgreSQL、MySQL 8.0、Oracle、SQL Server 和 DuckDB 普遍沿用 `#10` 与 `#11` 揉出来的混合结构。头部用一张高频单值列表（MCV / Top-\(N\) Singletons）充当轻量串行桶锁住连接方差，平滑尾部交给等深或 MaxDiff 直方图估范围选择率，再配一个仅占 `1–2 KB`、脱胎于 `#52` 的 HyperLogLog 寄存器阵列，在单遍 `ANALYZE` 里算出毫秒级全列 `NDV`。
- **流处理、自适应算子与监控层**：`#47` 的 Count-Min Sketch 靠着 `<3` 的极小常数因子和单侧不低估的特性，成了实时抓倾斜连接热键（Skewed Join Heavy Hitters）与缓存准入（TinyLFU）的常用件。
- **交互式 BI 近似分析（AQP）与预计算层**：一旦业务需要多维下钻后再算去重指标，`#49` 的哈希层级协调去重采样（以及后来演化出的 Theta Sketch / Tuple Sketch）依然是绕开均匀行采样失真的正路。

不过单表摘要做到这里，故事只走了一半。哪怕把每张表的直方图、MCV 和 HLL 全做到极限，只要查询里带着跨表相关谓词，或者一连串五张以上的大表连接，静态单表统计还是会撞上 `#10` 警告过的多连接误差指数放大墙。怎么拿查询执行时的真实行数反馈去修优化器模型，甚至用深度自回归与图神经网络直接学习多表联合分布，就是下一篇（第 5/10 篇：执行反馈与深度基数估计）要展开的问题了。

---

## 参考文献与阅读基线

这次精读的六篇论文均对齐开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`，其中 `#52` 同步对齐作者公开归档原版 PDF），文中引用的页码均为对应文件内的 PDF 物理页码：

1. `#10`：Yannis Ioannidis. *The History of Histograms (abridged)*. VLDB 2003, pp. 19–30. [PDF (12 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/the-history-of-histograms.pdf)
2. `#11`：Yannis E. Ioannidis. *Universality of Serial Histograms*. VLDB 1993, pp. 256–267. [PDF (12 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/universality-of-serial-histograms.pdf)
3. `#09`：Graham Cormode, Minos Garofalakis, Peter J. Haas, Chris Jermaine. *Synopses for Massive Data: Samples, Histograms, Wavelets, Sketches*. Foundations and Trends in Databases, 4(1–3): 1–294, 2011 (© 2012). [PDF (296 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/statistics/synopses-for-massive-data%3A-samples%2C-histograms%2C-wavelets%2C-sketches.pdf)
4. `#52`：Philippe Flajolet, G. Nigel Martin. *Probabilistic Counting Algorithms for Data Base Applications*. Journal of Computer and System Sciences, 31(2): 182–209, 1985. [PDF (28 页)](https://algo.inria.fr/flajolet/Publications/FlMa85.pdf)
5. `#47`：Graham Cormode, S. Muthukrishnan. *An Improved Data Stream Summary: The Count-Min Sketch and its Applications*. Journal of Algorithms, 55(1): 58–75, 2005. [PDF (18 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/an-improved-data-stream-summary%3A-the-count-min-sketch-and-its-applications%2C-journal-of-algorithms.pdf)
6. `#49`：Phillip B. Gibbons. *Distinct Sampling for Highly-Accurate Answers to Distinct Values Queries and Event Reports*. VLDB 2001, pp. 541–550. [PDF (10 页)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/probabilistic-counting/distinct-sampling-for-highly-accurate-answers-to-distinct-values-queries-and-event-reports.pdf)
