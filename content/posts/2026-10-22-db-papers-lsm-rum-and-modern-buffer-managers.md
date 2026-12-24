---
title: "存储结构与缓冲管理演进精读：五分钟法则、RUM 猜想、LSM 家族与 LeanStore/Umbra"
slug: "db-papers-lsm-rum-and-modern-buffer-managers"
date: 2026-10-22T13:10:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
description: "从五分钟法则三十年硬件经济学与 RUM 放大率猜想出发，系统拆解 LSM-Tree 异位写演进谱系（经典滚动合并、Leveling/Tiering 综述、Fractal Tree、SuRF 前缀过滤、Bourbon 学习索引、CaaS-LSM 近存卸载）以及现代 NVMe 页式缓冲管理革命（LeanStore 指针混洗到 Umbra 变长页零页回收）。"
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "存储引擎", "LSM-Tree", "Buffer Pool", "LeanStore", "Umbra"]
series: ["数据库经典论文精读"]
---

> 本系列第 8/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：多核并行、主存连接与高速网络]({{< relref "2026-10-22-db-papers-parallel-joins-formats-and-networks.md" >}}) · [下一篇：事务隔离与分布式存储]({{< relref "2026-10-22-db-papers-isolation-concurrency-and-distributed-transactions.md" >}})

数据库内核里，存储引擎最讲物理账。没有任何数据结构能让随机写入只落盘一次、让点查和范围扫描只读目标字节，还同时不占额外辅助空间。更麻烦的是，底层硬件的读写价格比每隔十年还会大翻身一次，上一代觉得理所当然的设计，换一代介质可能就成了瓶颈。

翻开这十篇横跨三十年的经典论文前，先看两笔隔着三十年的实际开销账，就能明白传统原位更新的 B+-Tree 为什么两头挨打。

第一笔账算在上世纪九十年代的机械硬盘上。假设业务每秒插入 `1,000` 条 16 字节的账户流水索引项 `AcctID || Timestamp`，攒满 20 个工作日大约 `9.2 GB`。由于 `AcctID` 随机散开，每次插入都会落进 B+-Tree 几十万个叶子页里的任意一页。为了塞进区区 16 字节，引擎不得不先把整张 `4 KB`（或 `8 KB`）的旧叶子页随机读进内存，改完再随机写回磁盘。字节级写放大超过 250 倍，两块机械盘的随机磁臂 IOPS 很快就被打满。正是这笔账，逼出了异位写（Out-of-Place Update）和日志结构合并树（LSM-Tree）的整条演进脉络。

第二笔账算在三十年后的高速闪存时代。如今一块企业级 PCIe NVMe SSD 就能跑出几十万甚至上百万随机读 IOPS，大内存服务器更能把 90% 以上的工作集留在 DRAM 里。照理说 B+-Tree 该翻身了，可实测结果却大出意料。BerkeleyDB、WiredTiger 这类传统页式存储引擎，在 10 核机器上跑全内存命中的 TPC-C，只能维持 `10K~18K TPS`，比纯内存指针树慢了 30 多倍。慢的早就不是磁盘，而是传统 `Buffer Manager` 自己——每沿 B+-Tree 往下走一层，都要去全局 `PageID` 哈希表抢锁翻译地址、改共享 LRU 链表缓存行，再加解读页锁。这又催生了 LeanStore 和 Umbra 对页式缓冲池的重新设计。

顺着这两笔账，下面把十篇论文拆成三幕来读。第一幕（`#55`, `#58`）先立起硬件经济学盈亏公式和 RUM 三轴放大率坐标。第二幕（`#63`, `#61`, `#56`, `#62`, `#59`, `#57`）看 LSM 家族怎样用顺序合并压低随机写，又借消息缓冲、紧凑前缀树、学习索引和近存卸载一步步修补读放大与合并抖动。第三幕（`#60`, `#64`）则回到页式引擎，看 LeanStore 和 Umbra 如何凭指针混洗（Pointer Swizzling）与虚拟内存零页映射，在超内存 NVMe 上追平裸内存吞吐。

---

## 第一幕：经济学与数学边界——五分钟法则与 RUM 三角

### 五分钟法则三十年：当 DRAM 与 NVMe 的盈亏平衡跌破一分钟 {#paper-55}

> 论文信息：Raja Appuswamy, Renata Borovica-Gajic, Goetz Graefe, Anastasia Ailamaki. *The Five-Minute Rule Thirty Years Later and Its Impact on the Storage Hierarchy*. ADMS@VLDB 2017（29 页技术报告讲义）. [原始 PDF（共 29 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-media/the-five-minute-rule-thirty-years-later-and-its-impact-on-the-storage-hierarchy.pdf)（核心页面见 p. 2–4 1987 原始推导、p. 8–12 DRAM-HDD/SSD 对比、p. 16–17 PCIe NVMe / Optane 收缩及 p. 22–29 冷热分层重构）。

一个数据页多久被访问一次，才值得花钱把它常驻在更快的上层介质（比如 DRAM）里，而不是每次要用时再从慢速磁盘或闪存现读？1987 年，Jim Gray 和 Gianfranco Putzolu 给出了著名的**五分钟法则（The Five-Minute Rule）**：

> "Pages referenced every 5 minutes should be memory resident" *(PDF p. 2)*

这条口诀背后不是拍脑袋，而是一道很朴素的租用成本算术题。假设一个页面每隔 \(t\) 秒被随机访问一次。如果不缓存它，它每秒就要占用慢盘 \(\frac{1}{t}\) 个 IOPS，分摊的硬件成本是 \(\frac{1}{t} \times \$/\text{IOPS}_{\text{slow}}\)。如果把它留在快介质里，它占住一页内存，成本是 \(\frac{\$/\text{MB}_{\text{fast}}}{\text{PagesPerMB}}\)。让两边花销相等，就能解出**盈亏平衡重访间隔（Break-Even Interval）**：

$$\text{Break-even Interval } t = \frac{\text{PagesPerMB} \times \$/\text{IOPS}}{\$/\text{MB}_{\text{RAM}}} = \frac{\text{PagesPerMB}}{\text{IOPS}_{\text{slow}}} \times \frac{\text{PricePerDevice}_{\text{slow}}}{\text{PricePerMB}_{\text{fast}}}$$

把 1987 年的真实硬件价目代入进去：`1 KiB` 页对应 \(\text{PagesPerMB}=1024\)，一块 `15 IOPS` 的磁盘连控制器要 `$30,000`，而 1 MB 内存卖到 `$5,000`：

$$t_{1987} = \frac{1024}{15} \times \frac{30000}{5000} \approx 409.6 \text{ 秒} \approx 6.8 \text{ 分钟（经验口诀记作 5 分钟）}$$

三十年过去，硬件各个维度的进步步调严重失衡。DRAM 每 MB 价格降了近六个数量级，可机械硬盘（HDD）只是容量翻了几万倍，磁臂随机 IOPS 却只涨了十来倍。与此同时，夹在 DRAM 和 HDD 中间的 SATA SSD、PCIe NVMe SSD 和字节寻址持久内存（SCM / Optane）先后补位。Appuswamy 等人把 2017 年的真实目录价重新代进同一公式（按 `4 KB` 页、即 \(\text{PagesPerMB}=256\) 计算，见 PDF p. 8–17），结果分化得非常鲜明：

| 快速层 ↔ 慢速层配对 | 1987 年盈亏间隔 | 2007 年（20 周年） | 2017 年（30 周年，4KB 页口径） | 架构演进含义 |
| :--- | :--- | :--- | :--- | :--- |
| **DRAM ↔ HDD** | `~5 分钟` (1KB 页) | `~1.5 小时` | **`~4 ~ 5 小时`** | HDD 沦为纯容量层，靠加大内存吸收随机 I/O |
| **DRAM ↔ SATA SSD** | — | `~15 分钟` | **读 `~7 分钟` / 写 `~24 分钟`** | 闪存读写不对称使写密集页更值得留驻内存 |
| **SATA SSD ↔ HDD** | — | — | **`~1 天`** | 一天内会被再碰一次的温数据都该放进 SSD |
| **DRAM ↔ PCIe NVMe / Optane** | — | — | **`~41 秒 ~ 1.5 分钟`**（Optane 约 `47s~52s`） | 百万级低价随机 IOPS 倒逼引擎从纯内存退回快闪存 |
| **HDD ↔ 磁带（Tape）** | — | — | 随机指标荒谬达 `~300 年`；按扫描带宽 `$/TBscan` 差 `10×` | 冷层不能按随机 `$/IOPS` 计价，顺序批处理可合并归档层 |

顺着这张表往下推，能得出两条直接影响今天存储架构的结论。

第一，**DRAM 和高速 NVMe / SCM 之间的盈亏间隔跌破了 1 分钟**：

> "DRAM-NVM break-even interval is shrinking ... Impending shift from DRAM to NVM-based data management engines" *(PDF p. 17)*

一块几百美元的 NVMe 盘就能顶出几十万随机 IOPS，只有每隔几十秒就被碰一次的极热页，才值得住进昂贵的 DRAM。把整库全塞进纯内存数据库的性价比大幅收窄，反过来催生了刚需：我们需要一种像操作内存一样轻、又能驾驭 NVMe 页面换入换出的新型缓冲引擎（也就是第三幕的 LeanStore 和 Umbra）。原文幻灯片 p. 16–17 个别算例带点四舍五入尾差，但跌进数十秒到一两分钟的量级趋势很扎实。

第二，到了存储金字塔最底层，继续拿随机 IOPS 衡量磁带或叠瓦磁记录（SMR）盘毫无意义。它们每千次随机访问的成本比 SSD 贵 \(1.6 \times 10^6\) 倍，算出的 300 年缓存周期纯属荒诞。换成顺序扫描带宽指标 `$/TBscan` 才看得清全貌。现代分层存储正在收拢成两极：上层是“DRAM + 快闪存性能层（Performance Tier）”，下层是“面向顺序批扫描的高密度冷数据湖层（Cold Batch Tier）”。

---

### RUM 猜想：读放大、写放大与空间放大的三轴守恒账本 {#paper-58}

> 论文信息：Manos Athanassoulis, Michael S. Kester, Lukas M. Maas, Radu Stoica, Stratos Idreos, Anastasia Ailamaki, Mark Callaghan. *Designing Access Methods: The RUM Conjecture*. EDBT 2016, 共 6 页. [原始 PDF（共 6 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/designing-access-methods%3A-the-rum-conjecture.pdf)（核心图示见 p. 2 `Figure 1` RUM 三角、p. 4 `Table 1` 与 `Figure 2` 经典索引复杂度与层级转移、p. 5 `Figure 3` 自适应可调索引愿景）。

五分钟法则回答了数据该住在哪一层介质；接下来，在这层介质上怎么摆索引、怎么定访问方法（Access Method），还有一套绕不开的约束。哈佛、EPFL 与 Facebook RocksDB 团队一起提出 **RUM 猜想（The RUM Conjecture）**。它把各种索引结构的开销，全归一化到同一个分母——基础业务数据（Base Data）上：

1. **读开销（Read Overhead, `RO`）**：查目标数据时读出的总字节数（含辅助索引和基础数据），除以实际取回的基础数据字节数：
   > "We refer to RO as the read amplification: the ratio between the total amount of data read including auxiliary and base data, divided by the amount of retrieved data." *(PDF p. 2)*
2. **更新开销（Update Overhead, `UO`）**：一次逻辑更新引发的物理写入总字节数（含原位页重写、索引维护或后台合并摊销），除以逻辑更新的字节量。
3. **存储/内存开销（Memory / Storage Overhead, `MO`）**：基础数据加上所有辅助结构（索引树、Bloom 位图、未合并旧版本与墓碑）的总字节数，除以纯基础数据字节数。

因为分子里都包进了基础数据本身，这三个比值的理论下界都是 \(1.0\) 而不是 \(0\)。比如额外多占 25% 辅助索引空间，就记作 \(\text{MO} = 1.25\)。

为了讲清为什么把其中一两项按死、另一头就必定鼓包，论文第 2 节拿三个推向极端的玩具结构做了演示（PDF p. 3）：
- **只压读开销（直接值寻址数组）**：让物理槽号直接等于整数键值 `blkID = value`。假设集合里只有 `{1, 17}` 两个数，点查一步到位，\(\text{RO} = 1.0\)。可为了放进 `17`，必须开出 `1..17` 共 17 个槽（\(\text{MO} = 17/2 = 8.5\)，随值域膨胀趋向 \(\infty\)）；而且把 `17` 改成 `18` 时，既要清旧槽又要写新槽，单次修改触发两次物理块写（\(\text{UO} = 2.0\)）。
- **只压写开销（纯追加日志 Append-Only Log）**：每次增删改都只往文件末尾追加一条，\(\text{UO} = 1.0\)。但只要不做后台垃圾回收，失效旧版本就无限堆积推高 \(\text{MO}\)，点查也只能倒序扫整条日志推高 \(\text{RO}\)。一旦打开后台合并回收空间，\(\text{UO}\) 又立刻大于 \(1.0\)。
- **零辅助结构的稠密无序数组**：不建任何索引，\(\text{MO} = 1.0\)。已知槽位原地改写时 \(\text{UO} = 1.0\)，可任何按值查找或定位更新在最坏情况下都得全表扫 \(N\) 条记录，\(\text{RO} = O(N)\)。

放大到工业界常用的四大访问方法——B+-Tree、哈希索引、稀疏分区统计（ZoneMaps）与分层 LSM-Tree——规律同样成立，谁也通吃不了所有负载：

> "The I/O cost [2] (time and space complexity) of four representative access methods (B+-Trees, Hash Indexes, ZoneMaps, and levelled LSM) illustrates that there is no single winner." *(PDF p. 4)*

作者据此总结出 RUM 猜想：设计访问方法时，只要给 `R`、`U`、`M` 里的任意两项划了上界，就必然为第三项锁死一个下界。不过拿这套框架做工程判断时，有两个边界必须记牢：
- **它是猜想而非死板的守恒等式，CPU 和数据分布先验是隐藏的第四轴**：原文特意命名为 *Conjecture*，把严格形式化证明留作开放问题。对于还没贴近帕累托前沿（Pareto Frontier）的粗糙基线，引入字典压缩、前缀压缩或键分布模型，确实可能同时压低 `RO`、`UO` 和 `MO` 的字节比。只不过代价没有凭空消失，而是转嫁给了三轴之外的 CPU 解压与模型计算开销（后面的 `#62` SuRF 和 `#59` Bourbon 就是活例子）。
- **跨层对比必须先对齐口径**：在多层存储里，往 DRAM 多放一层 Bloom 过滤器（抬高内存层的 `MO`），是为了挡掉 SSD 上的无效随机读（压低闪存层的 `RO`）。另外，这篇论文按字节比定义 `RO`，而另一些文献（比如 `#56` Fractal Tree 白皮书）按磁盘 I/O 次数定义读放大，脱离页大小、返回行数和缓存命中率硬比数字没有意义。

---

## 第二幕：异位写优化的演进谱系——从经典 LSM-Tree 到云原生近存合并

站在 RUM 三角往下看，LSM-Tree 家族二十多年的演进就很好串联了。先是用内存缓冲加顺序批量归并把随机写的 `UO` 压下来（`#63`），接着在 `Leveling`、`Tiering` 和单树内节点消息缓冲（`#56`）之间调配写、空间与读的比例（`#61`）。再针对不可变 SSTable 造出保序前缀过滤器 `SuRF`（`#62`）和分段线性学习索引 `Bourbon`（`#59`），把多段查找的 `RO` 拉回去。最后到了云原生存算分离架构里，把吃掉 90% I/O 的后台合并拆成近存无状态服务 `CaaS-LSM`（`#57`）。

![RUM 权衡与 LSM 家族演进：合并拓扑、消息树、范围/学习过滤与存算分离卸载](/images/diagrams/paper-store-rum-and-lsm-lineage.svg)

### 经典 LSM-Tree (1996)：温数据磁盘臂瓶颈、滚动合并与等比层比证明 {#paper-63}

> 论文信息：Patrick O'Neil, Edward Cheng, Dieter Gawlick, Elizabeth O'Neil. *The Log-Structured Merge-Tree (LSM-Tree)*. Acta Informatica 33(4): 351–385, 1996（单行本共 32 页）. [原始 PDF（共 32 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/the-log-structured-merge-tree-%28lsm-tree%29.pdf)（核心图示见 p. 5 `Figure 2.2` \(C_0/C_1\) 滚动合并游标、p. 11 `Figure 3.1` 温冷热数据成本折线及 p. 18–25 硬件成本算例与并发恢复）。

回到开头那个每秒插 `1,000` 条 16 字节 `AcctID || Timestamp` 流水的 TPC-A 场景（Example 3.1 & 3.3，PDF p. 18–19）。O'Neil 等人先把五分钟法则推广成连续的**访问温度成本函数**（温度 \(T = H / S\)，即每秒 I/O 率除以数据兆字节数）：

> "COST-TOT = min(max(S.COSTd, H.COSTP), S.COSTm + S.COSTd)" *(PDF p. 10)*

式子里 \(\text{COST}_d\) 是每 MB 磁盘容量价，\(\text{COST}_P\) 是撑起 1 IOPS 的磁臂价，\(\text{COST}_m\) 是每 MB 内存价。数据极冷时（\(H/S\) 很小），花钱大头是磁盘容量 \(S \cdot \text{COST}_d\)；数据极热时，不如干脆花 \(S \cdot \text{COST}_m\) 全放进内存。真正卡脖子的是**温数据（Warm Data）**：`9.2 GB` 塞进九十年代的内存买不起，留在磁盘 B-Tree 上又因为每秒 `1,000` 次随机叶页读写（`2,000 IOPS`），把磁臂开销 \(H \cdot \text{COST}_P\) 推到了天上：

> "Using a B-tree to support the index, the disk I/O will be the limiting factor as we saw in Example 3.1 — the leaf-level data is warm." *(PDF p. 19)*

按当时的硬件报价核算，撑起这棵 B-Tree 需要 `$56,400` 的磁盘阵列来凑随机磁臂；换成两层 LSM-Tree 后，总硬件成本降到 `$11,400`，省了近八成。这笔省下来的钱，来自两层相互叠加的物理摊销：

1. **多页块顺序 I/O 替代单页随机寻道（\(\text{COST}_\pi \ll \text{COST}_P\)）**：新写入先落在内存组件 \(C_0\)（不用迁就磁盘页格式，用紧凑的 AVL 或 2-3 树就行）。等 \(C_0\) 攒到阈值，后台推着一个**滚动合并游标（Rolling Merge Cursor，`Figure 2.2`）**像拉拉链一样往前走：每次从磁盘组件 \(C_1\) 顺序读入包含几十个连续页面的多页块（Multi-Page Block），把 \(C_0\) 里落在同一键域的新项归并进去，再以满载多页块顺序写回磁盘空闲区。顺序流式读写每页的代价 \(\text{COST}_\pi\) 只有随机磁臂寻道 \(\text{COST}_P\) 的大约十分之一。
2. **一次叶页读写顺手捎带多条新记录（批量因子 \(M\)）**：设磁盘页大小 \(S_p\)、单条索引项大小 \(S_e\)（比如一页装 \(S_p / S_e = 200\) 条），内存 \(C_0\) 容量为 \(S_0\)，磁盘 \(C_1\) 容量为 \(S_1\)。滚动游标每扫过 \(C_1\) 的一个叶页，平均能从 \(C_0\) 顺带合并进来的新记录数是：

$$M = \frac{S_p}{S_e} \cdot \frac{S_0}{S_0 + S_1}$$

哪怕磁盘 \(C_1\) 比内存 \(C_0\) 大 40 倍（\(S_1 = 40 S_0\)），算出来 \(M = 200 \times \frac{1}{41} \approx \mathbf{4.88}\)。过去在 B-Tree 里每插 1 条记录都要付 2 次随机页 I/O，换成 LSM-Tree 后，每读写 1 个顺序页能一次摊销近 5 条记录。

如果数据继续长大，两层之间 \(S_1 / S_0\) 悬殊过大、导致 \(M < 1\) 怎么办？自然扩成 \(K+1\) 层组件 \(C_0, C_1, \dots, C_K\)。设稳定纯插入负载下各层容量为 \(S_0 < S_1 < \dots < S_K\)，相邻层容量比为 \(r_i = S_i / S_{i-1}\)。总倍率 \(\prod_{i=1}^K r_i = S_K / S_0\) 已经固定，而每条记录从 \(C_{i-1}\) 滚进 \(C_i\) 时摊到的磁盘读写量正比于 \((r_i + 1)\)，所以跨全部 \(K\) 层的总合并 I/O 正比于 \(\sum_{i=1}^K r_i\)。套上均值不等式（AM-GM Inequality）：

$$\frac{1}{K} \sum_{i=1}^{K} r_i \ge \left(\prod_{i=1}^{K} r_i\right)^{1/K} = \left(\frac{S_K}{S_0}\right)^{1/K}$$

当且仅当 **\(r_1 = r_2 = \dots = r_K = r\)** 时取等号。今天 LevelDB、RocksDB、Pebble 默认让各层容量按**等比数列（Geometric Progression）**增长，数学根基就来自这里。论文第 5–6 节还给出了节点级短物理锁的并发滚动游标和不阻塞长合并的检查点恢复方案（短暂暂停新写入、刷空 \(C_0\)、记下 `LSN0` 与各层游标位置），给后来的工业实现搭好了脚手架。

---

### LSM 存储技术综述：不可变 SSTable、Leveling/Tiering 谱系与次级索引防复活陷阱 {#paper-61}

> 论文信息：Chen Luo, Michael J. Carey. *LSM-Based Storage Techniques: A Survey*. The VLDB Journal 29: 393–418, 2020（arXiv 预印本共 25 页）. [原始 PDF（共 25 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/lsm-based-storage-techniques%3A-a-survey.pdf)（核心图表见 p. 4–5 `Figure 3–6` 分区合并拓扑、p. 6 `Table 1` 复杂度矩阵、p. 10 `Table 2–3` 代表系统分类与 p. 16–19 次级索引及过滤一致性）。

从 1996 年的论文原型走到 Bigtable、LevelDB、RocksDB、Cassandra 和 AsterixDB，工业界先做了一项极其省心的工程化改造。它抛弃了复杂的原地滚动游标，全面改用**不可变有序字符串表（Immutable SSTable）**。内存 `MemTable` 写满后冻结刷成只读 SSTable；后台 Compaction 也是读若干旧 SSTable 顺序写出新文件，最后原子切一下版本清单（`Manifest / VersionSet`）。

不可变性把并发控制和崩溃恢复简化了一大截。具体做法是守住 **`no-steal` 策略**：没提交的事务修改绝不提前刷进磁盘 SST 文件，或者等活跃写事务排空再落盘。这样崩溃重启时，就不用像传统 ARIES 那样费劲撤销盘页上的半拉子脏数据，只重放预写日志（WAL）做 REDO 就够了：

> "During recovery for an LSM-tree, the transaction log is replayed to redo all successful transactions, but no undo is needed due to the no-steal policy." *(PDF p. 6)*

Luo 与 Carey 把五花八门的 LSM 变体统一收进**层间合并策略（Merge Policy）**的坐标系里。设层间容量倍率（Size Ratio）为 \(T\)，总层数 \(L \approx \lceil \log_T (N / M_{\text{mem}}) \rceil\)，每页装 \(B\) 条记录：

| 合并拓扑与代表变体 | 每层有序运行段数（Runs） | 摊销写开销（I/O 页数/项） | 无 Bloom 点查最坏读 | 稳态空间放大（SA） | 核心适用倾向与代表系统 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Leveling（分层合并）** | 每层严格 **1 个**全局有序段（常按细粒度 SST 分区） | \(O\left(\frac{T \cdot L}{B}\right)\)（单层反复被重合并约 \(T\) 次） | \(O(L)\) | \(O\left(1 + \frac{1}{T}\right)\)（最底一统天下，约 `1.11×` @ \(T=10\)） | 偏点查、范围扫描与省磁盘空间（LevelDB, RocksDB 默认） |
| **Tiering（大小分阶合并）** | 每层攒满 **\(T\) 个**有序段才一次性合并推入下一层 | \(O\left(\frac{L}{B}\right)\)（每层每项仅被合并 **1 次**！） | \(O(T \cdot L)\) | \(O(T)\)（大量重复旧版本并存） | 偏极致写吞吐，容忍空间与多路读（Cassandra STCS, ScyllaDB） |
| **Monkey（非均匀 Bloom）** | 适用 Leveling / Tiering | 不变 | 将点查假阳性期望压至指数级更低 | 固定总内存预算 | 高层组件体积指数级更小，给高层分更多 bits/key 收益远胜平均分配 |
| **Dostoevsky（惰性分层）** | 上层 `1..L-1` 用 Tiering，最底层 `L` 用 Leveling | \(O\left(\frac{L + T}{B}\right)\) | 混合受控 + Monkey 过滤 | \(O\left(1 + \frac{1}{T}\right)\)（90% 数据在最底层！） | 同时拿走 Tiering 的低写放与 Leveling 的低空间放大及单段底层读 |

除了这张复杂度账本，综述里还有两条实战警示，我读的时候特意画了重点。

第一条是**次级索引与组件过滤器的“旧值复活”陷阱**（PDF p. 18）。如果一张表带主键 `k` 和可更新属性 `ts`（比如时间戳），引擎常给每个不可变 SST 组件记一个 `[min_ts, max_ts]` 区间过滤器，好让时间范围查询直接跳过无关组件：

> "Thus, a component can be pruned by a query if the search condition is disjoint with the minimum and maximum values of its filter." *(PDF p. 18)*

看着顺理成章，可跑个更新就会露馅。假设旧磁盘组件 \(C_1\) 里存着 `(k1, valA, ts = T1)`，后来用户把 `k1` 改成 `(k1, valB, ts = T4)` 写进内存新组件 \(C_0\)。如果 \(C_0\) 的过滤器只记了新值 `[T4, T4]`，等一条查询带着 `WHERE ts <= T2` 进来时，执行器一看 `[T4, T4]` 跟 `<= T2` 不沾边，顺手就把含更新记录的 \(C_0\) 整个跳过了。接着查旧组件 \(C_1\)，早已作废的 `(k1, valA, T1)` 就这么重新冒了出来。想堵死这个 Bug，写入新值或墓碑（Antimatter / Tombstone）时，新组件的过滤器区间必须同时覆盖被覆写的旧属性值 `T1` 和新值 `T4`（或者额外做主键可见性校验）。

第二条是提醒读者小心**论文评测里的“未调优 RocksDB 稻草人”**（PDF p. 20–21）。不少新索引论文拿默认 `T=10` Leveling 的 RocksDB 跑纯写重负载，宣称自己写吞吐高几倍、读性能差不多。却绝口不提只要把 RocksDB 调成 Tiering 或调小 \(T\)、再配上 Monkey 非均匀 Bloom 分配，在原本那条 RUM 曲线上也能换出同等写吞吐。公正的横向对比，必须在相同缓存预算和空间上限下比整条帕累托曲线。

---

### Fractal Tree 对比 LSM-Tree：用内节点消息缓冲保住单树范围扫描 {#paper-56}

> 论文信息：Bradley C. Kuszmaul. *A Comparison of Fractal Trees to Log-Structured Merge (LSM) Trees*. Tokutek White Paper, 2014, 共 15 页. [原始 PDF（共 15 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/a-comparison-of-fractal-trees-to-log-structured-merge-%28lsm-tree%29-trees.pdf)（核心图示见 p. 6–7 `Figure 2–3` 内节点消息缓冲级联刷盘与 p. 12 `Figure 8` 10 TB 数据库渐近及具象模型对比）。

LSM-Tree 读放大偏高的根源其实很直白：同一个键域分散在 \(L\) 层甚至 \(T \cdot L\) 个互不统属的有序运行段（Runs）里，短范围扫描靠 Bloom 过滤器挡不住，只能把所有段拉出来多路归并。那有没有办法只维持一棵全局有序树，却照样享受批量顺序写的摊销红利？

源自缓存无关外存理论 **\(B^\epsilon\)-Tree**、由 Tokutek（TokuDB / TokuMX）落地的**分形树（Fractal Tree）**走的就是这条路。普通 B+-Tree 的内节点只放路由分隔键和子节点指针。Fractal Tree 则把每个树节点放大成几 MB 的大块 \(B\)（写块 `4 MB`，读时按 `64 KB` 压缩子块 `Basement Node` 解压），同时把内节点扇出收小到 \(k\)（如 \(k = \sqrt{B}\)，工程常取 \(k \approx 10 \sim 16\)）。节点里剩下的大片空间全拿来做**消息缓冲区（Message Buffer）**，像在每个路口摆了个大信箱。

增删改不再一口气穿透到叶子页，而是包成一条轻量消息塞进根节点信箱就返回（配合 WAL 持久化）。等某个内节点的信箱塞满容量 \(B\)，它挑名下积压消息最多的那个子节点，一次性往下至少冲刷（Flush）\(B / k\) 条消息：

> "Moving B/k objects down the tree incurs the write cost of B, for write amplification per level of k, and a total write amplification of O(klogk N/B)." *(PDF p. 7)*

这笔写放大账算起来很清楚：往下一层推 \(B / k\) 个对象需要重写大小为 \(B\) 的子节点块，所以每下推一层，每字节承担的写放大恰好是 \(\frac{B}{B / k} = k\)。走完树高 \(\log_k(N / B)\) 层落到叶子，总字节写放大是 \(\Theta\left(k \log_k \frac{N}{B}\right)\)，在渐近量级上跟容量比 \(k\) 的 Leveled LSM-Tree 一致。要是遇到局部顺序或热点倾斜写，最满的那个子分支一次能捎带远超 \(B/k\) 条消息，写放大还会自动往 \(\Theta(\log_k(N/B))\) 靠。

省下来的功夫全回报在了**短范围查询（Short Range Scan）**上。全库始终只有一棵树，所有在途更新消息都老老实实挂在根到目标叶子的唯一路径上。只要内节点（大约占总库体积的 \(1/k\)，或热路径上层内节点）常驻内存，查一段局部键域只需顺着这条路径把沿途消息在内存里合并，最后只做 **1 次叶子子块 I/O** 就能出结果。白皮书用 `10 TB` 库配 `64 GB` 内存算了笔账，指出为了压写放大而选 Size-Tiered LSM 会让短范围扫描去磁盘摸十几个运行段：

> "In my experience, it is an unusual application that is so short on write bandwidth that it can gladly give up a factor of 13 on read amplification." *(PDF p. 12)*

但也要看清白皮书立场背后的另一面——这也是为什么今天开源生态里依然是 RocksDB 系 LSM 占大头。首先，白皮书对比表里把字节写放大和 **I/O 次数读放大** 混在了一起，而 Fractal Tree 一次叶读拉起的是 `64 KB` 甚至更大的块，小点查实际搬运的闪存字节数高于 4 KB 页引擎。其次，每次满缓冲级联下推都要原地读改写数 MB 内节点、还要维护树级锁与日志。一旦多核高并发查进来，或者冷内节点超出内存预算，路径消息解码和大块锁同步的 CPU 开销比不可变 SSTable 的无锁只读扫描重得多。

---

### SuRF：用紧凑双层前缀树填补短范围查询的过滤盲区 {#paper-62}

> 论文信息：Huanchen Zhang, Hyeontaek Lim, Viktor Leis, David G. Andersen, Michael Kaminsky, Kimberly Keeton, Andrew Pavlo. *SuRF: Practical Range Query Filtering with Fast Succinct Tries*. SIGMOD 2018, pp. 323–336. [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/surf-practical-range-query-filtering-with-fast-succinct-tries.pdf)（核心图示见 p. 2–4 `Figure 1–3` LOUDS-DS 双层位图编码、p. 5 `Figure 4` 最小区分前缀与混合后缀变体及 p. 10–11 `Figure 12–13` RocksDB 100 GB 实测）。

不想换掉简洁的不可变 SSTable，又想补上短范围扫描的过滤短板，能不能造出一种新过滤器：像 Bloom 一样只占十几个 bit/key，还能回答“这个区间里有没有键”？

CMU 和慕尼黑工大联手做的 **SuRF（Succinct Range Filter）** 正是冲着传统 LSM 的这块软肋去的：

> "Although Bloom filters are useful for single-key lookups (“Is key 42 in the SSTable?”), they cannot handle range queries (“Are there keys between 42 and 1000 in the SSTable?”)." *(PDF p. 1)*

Bloom 答不上范围查询，是因为哈希函数天生把键的字典序（Lexicographical Order）打碎了。RocksDB 的 Prefix Bloom 虽能过滤固定长度前缀，却管不了任意开闭区间或变长范围边界。要保留顺序，最顺手的是字典树（Trie）。可传统指针字典树光指针就能把内存撑大十倍以上；学术界已有的紧凑位图字典树（比如纯 `LOUDS-Sparse` 的 `tx-trie`）每往下走一层都要在大位图上跑二分或 `rank/select` 计数，比 Bloom 慢一个数量级。

SuRF 的第一手绝活，是把底层**快速紧凑字典树（Fast Succinct Trie, `FST`）**拆成上下两层混合编码（`LOUDS-DS`，见 `Figure 2`，PDF p. 3）。它把“高频少节点”和“低频多节点”区别对待：
- **上层热节点用 `LOUDS-Dense`（每节点 3 组 256-bit 位图）**：靠近树根的前几层节点没几个、扇出大，却扛着 100% 的查询流量。`LOUDS-Dense` 给每个节点配 `D-Labels`（哪些字节分支存在）、`D-HasChild`（分支通向内节点还是叶子）和 `D-IsPrefixKey` 三个定长位图。查某字节分支只需要 1 次位测试，加常数表加速的 `rank1` 算子节点号，快得跟数组直访差不多。
- **下层海量稀疏节点切到 `LOUDS-Sparse`（每分支仅 `10 bits`）**：一旦层规模跨过阈值（默认上下层大小比 \(R = 64\)），就换成紧凑字节数组 `S-Labels`（8b）+ `S-HasChild`（1b）+ `S-Louds`（1b 节点边界标志），配合 `select` 采样表压住每键平均体积。兼顾上层速度和下层体积，正是 `FST` 甩开前人的关键：

  > "Although tx-trie shares the LOUDS-Sparse design with FST, it is slower without the performance boost from LOUDS-Dense and other optimizations." *(PDF p. 7)*

扫一眼 `LOUDS-Dense` 在热层往下走一步的无指针位运算，就能看出它比传统压缩字典树快 4~15 倍的原因：

```cpp
// LOUDS-Dense 热层单步下探：每个节点占 256 bits (4 个 uint64_t)，零指针解引用
struct LoudsDense {
    const uint64_t *dLabels, *dHasChild, *dIsPrefixKey;

    // 在第 nodeNum 号节点查找字节 label (0..255)
    bool moveToChild(uint32_t& nodeNum, uint8_t label, bool& isLeaf) const {
        uint64_t bitPos = (uint64_t(nodeNum) << 8) + label; // 256 * nodeNum + label
        if (!testBit(dLabels, bitPos)) return false;        // 1 次位测试即判不存在！
        if (!testBit(dHasChild, bitPos)) {
            isLeaf = true;                                  // 命中截断前缀叶分支
            return true;
        }
        // 预计算 64-entry popcount 查找表在 O(1) 时间内算出目标子节点编号
        nodeNum = rank1Fast(dHasChild, bitPos);
        isLeaf  = false;
        return true;
    }
};
```

不过把 64 字节 URL 这类长键完整塞进 `FST` 还是太占地方。SuRF 的第二手设计是**最小区分前缀截断（Minimum Distinguishing Prefix）配可控后缀位**（`Figure 4`，PDF p. 5）：
1. **`SuRF-Base`（零假阴性保证）**：建不可变 SSTable 时，所有键本来就排好序了。SuRF 只给每个键留**刚好能跟紧邻左右两键区分开的最短前缀**（例如在 `... "sigmod", "sigops", "vldb" ...` 里，`"sigops"` 截成 `"sigo"` 就够）。只要 SSTable 里真有落在查询区间 \([l_k, h_k]\) 内的完整键 \(k\)，它截断后的路径肯定落在对应边界子树里，因此 SuRF 严格保证 0% 假阴性，绝不会错放掉真正有数据的 SSTable。
2. **后缀位按需加码（`SuRF-Hash` / `SuRF-Real` / `SuRF-Mixed`）**：截断前缀虽然不漏检，但查询刚好落在截断键附近时容易出假阳性（False Positive）。为此，SuRF 允许在每个叶子后多贴 \(n\) 比特：贴 \(n\) 位键哈希（`SuRF-Hash`）压点查假阳性很有效，帮不上范围比对；贴 \(n\) 位截断处后面的真实键比特（`SuRF-Real`）则能收紧范围上下界判定；`SuRF-Mixed` 各拿一半。

在 `100 GB` RocksDB 数据集上（压缩后落盘 `52 GB` SSD，内存只够缓三分之一热块，统一给过滤器分约 `14 bits/key` 预算），实测边界非常明确：
- 跑开放短范围扫描（`Seek` 后取若干条）和 99% 为空的闭合区间探测时，把 Bloom 换成 4-bit `SuRF-Real`，总吞吐分别涨了 **1.57×**（`1.97 → 3.10 Kops/s`）和最高 **5×**，大量原本躲不开的底层 SSTable 随机读直接被挡在内存里。
- 可换到**纯不存在键的单点查询（Negative Point Lookup）**，字典树没法像多重哈希 Bloom 那样把碰撞均匀摊平，SuRF 吞吐比同预算的 14-BPK Bloom 慢了约 **40%~50%**（`19.8 / 16.4 Kops/s` vs Bloom `32.9 Kops/s`）。

所以 SuRF 不是要取代 Bloom，而是专门给范围 `Seek` 密集型 LSM 负载配的趁手工具。

---

### From WiscKey to Bourbon：为什么不可变 SSTable 是学习索引的理想载体 {#paper-59}

> 论文信息：Yifan Dai, Yien Xu, Aishwarya Ganesan, Ramnatthan Alagappan, Brian Kroth, Andrea C. Arpaci-Dusseau, Remzi H. Arpaci-Dusseau. *From WiscKey to Bourbon: A Learned Index for Log-Structured Merge Trees*. OSDI 2020, pp. 155–171. [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/from-wisckey-to-bourbon%3A-a-learned-index-for-log-structured-merge-trees.pdf)（核心图表见 p. 5 `Figure 2` 快介质下索引查找占比、p. 6–7 `Figure 3` 与 `Table 1` SST 寿命分析、p. 10 `Figure 6` 七步查找流水线及 p. 15 `Figure 17` 误差界消融）。

靠 SuRF 或 Bloom 挡掉无关文件之后，引擎还得面对那张真正可能含目标键的 SSTable。传统做法要走两步：先二分查文件级索引块（Index Block）定位数据块，从 SSD 拉出整个 4 KB 数据块，再在块里做第二次二分。在慢速机械盘或早期 SATA SSD 上，这点内存二分时间可以忽略。可换到超低延迟 Optane SSD 或缓存命中路径上（`Figure 2`，PDF p. 5），索引查找加上过宽的整块读取，居然占到单次点查总耗时的近一半。

另一边，Kraska 等人在 2018 年提出的学习型索引（Learned Index）可以把有序数组画成折线图，用几段简单直线 \(pos = f(key)\) 一步猜出键大概在第几行。但它一直有个老大难：原地插入会不断挪动数组下标，逼着模型反复重训。威斯康星大学团队把这两块拼图对上了——LSM-Tree 虽然是写密集引擎，可它落盘后的基本单元 SSTable 却是绝对只读、永不修改的静态有序数组：

> "We also realize that the immutable nature of sstable files makes them an ideal unit for learning. Once learned, these files are never updated and thus a model can be useful until the file is replaced." *(PDF p. 5)*

更顺手的是，Bourbon 搭在键值分离的 **WiscKey** 之上。变长大 Value 已经单独存进追加写 `vLog` 了，SSTable 里齐刷刷摆的都是严格定长的 `(Key, vLog_Pointer)`（比如 `16B + 8B = 24B`）。只要模型把键的位置猜在 \([pos - \delta, pos + \delta]\) 范围内，乘上 24 字节就能直接算出目标条目在文件里的精确字节偏移，连 4 KB 整块加载都缩成了只读几百字节的 `LoadChunk`（`Figure 6`，PDF p. 10）：

```cpp
// Bourbon 在单个已学习定长 SSTable（每项 ENTRY_SZ = 24B，最大误差 δ = 8）上的点查流程
bool bourbonLookupSST(const LearnedSST& sst, uint64_t key, VlogPtr* outPtr) {
    if (!sst.bloomFilter.mayContain(key)) return false;     // 1. Bloom 先挡绝大部分负查找

    // 2. 在分段线性回归模型（Greedy-PLR）中二分定位所属直线段 seg: pos ≈ slope * key + intercept
    const PlrSegment& seg = sst.findSegment(key);
    int64_t pred = std::clamp<int64_t>(seg.predict(key), 0, sst.numEntries - 1);
    size_t  lo   = (pred > 8) ? (pred - 8) : 0;
    size_t  hi   = std::min<size_t>(pred + 8, sst.numEntries - 1);

    // 3. 定长条目使槽位区间直接映射为精确文件字节偏移（至多 17 * 24B = 408B，远小于 4KB 块！）
    Entry24B chunk[17];
    size_t cnt = hi - lo + 1;
    pread(sst.fd, chunk, cnt * sizeof(Entry24B), lo * sizeof(Entry24B));

    // 4. 仅在 <= 17 个局部条目内做微型二分确认，命中后再去 vLog 读真实 Value
    return binarySearchChunk(chunk, cnt, key, outPtr);
}
```

这套模型只让总库空间多占 `0% ~ 2.05%`，却同时省掉了二级索引块查找和整块冗余读。

真正考验系统设计的问题紧随其后：**该按整层（Level）训练，还是按单个 SSTable 文件训练？什么时候才值当花 CPU 去训？**
1. **整层学习在写负载下跑不通**：`L0` 文件键域互相重叠本来就无序；哪怕是有序的 `L1..Ln`，后台做一次局部 Compaction 换掉几百个文件里的两三个，整层全局下标就会跟着平移：
   > "Level learning cannot be applied at L0 because it is unsorted: files in L0 can have overlapping key ranges. Once a level is learned, any change to the level causes a re-learning." *(PDF p. 7)*
   实测 50% 写入负载下，`L4` 整层平均每 `25 秒` 就变一次结构（论文里整层学习试了 66 次、废了 66 次），而单个 `L4` SSTable 文件的平均寿命却长达 **约 60 分钟**。所以文件级粒度（File-Granularity Learning）才是唯一站得住的选择。
2. **50ms 等待窗口 + 成本收益分析器（Cost-Benefit Analyzer, `CBA`）**：高层（`L0/L1`）不少短命 SSTable 刚落地几十毫秒就被合并清掉了，而训一个 PLR 模型大约要花 \(T_{\text{build}} \approx 40\text{ ms}\)，见一个训一个只会白烧后台 CPU。Bourbon 先让新 SSTable 静静等上 \(T_{\text{wait}} = 50\text{ ms}\)（在线竞争分析中相对离线神谕 2-competitive 的等待策略），过滤掉夭折文件。熬过 50ms 之后，再由 `CBA` 参照同层历史文件的存活期负查找次数 \(N_n\) 和正查找次数 \(N_p\)，拿基线路径（`.b`）和模型路径（`.m`）的实测微秒耗时算笔回本账，只有预期累计省下的时间大于构建成本才放行后台异步训练（训练好之前查询照旧走原生二分回退）：

$$B_{\text{model}} = (T_{n.b} - T_{n.m}) \cdot N_n + (T_{p.b} - T_{p.m}) \cdot N_p > C_{\text{model}} = T_{\text{build}}$$

实测结果很扎实（PDF p. 11–16）。在只读和真实数据集（Amazon、OSM 经纬度、YCSB）上，Bourbon 把查找吞吐拉升了 **1.23× 至 1.78×**。即便换到超快 Optane SSD，也能稳拿 **1.25×~1.28×** 的端到端增益。而在 50% 读写混合压测里，`CBA` 把后台学习总 CPU 时间从盲目全训的 `134 秒` 压到了 `13.9 秒`（省下近 10 倍），前台写吞吐没有退化。

---

### CaaS-LSM：存算分离架构下的无状态近存合并与源端原子提交 {#paper-57}

> 论文信息：Qiaolin Yu, Chang Guo, Jay Zhuang, Viraj Thakkar, Jianguo Wang, Zhichao Cao. *CaaS-LSM: Compaction-as-a-Service for LSM-based Key-Value Stores in Storage Disaggregated Infrastructure*. PACMMOD (SIGMOD 2024), 2(3): 124, 共 28 页. [原始 PDF（共 28 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/caas-lsm%3A-compaction-as-a-service-for-lsm-based-key-value-stores-in-storage-disaggregated-infrastructure.pdf)（核心图示见 p. 4 `Figure 2` 存算分离写停顿、p. 10–11 `Figure 6–7` 控制面/无状态 CSA 架构与源端安装协议及 p. 14–15 混合回退调度）。

把单机 LSM-Tree 搬上云厂商标配的**存算分离（Storage Disaggregation）**底座，又一个新麻烦冒了出来。前台计算节点通过网络挂载远端共享存储，而 LSM 后台 Compaction 是个十足的 I/O 大户：

> "Since compaction creates most of the I/Os from LSM-KVS (e.g., can be as high as 90% [70]), achieving near- or in-storage compaction is the main focus of related studies" *(PDF p. 2)*

如果不卸载，计算节点为了做一次多路归并，得先把几十 GB 旧 SSTable 跨网拖回来解压归并，再把新文件跨网写回远端存储。双倍网络带宽争抢很快卡住前台 `MemTable` 刷盘，拉出明显的写停顿（Write Stall）和 P99 尾延迟毛刺（`Figure 2` 在 Apache Kvrocks 上测得非常清楚）。早期一些远程 Compaction 方案静态绑定远端 Worker、每次都要远程 `Open DB` 加载整套元数据，不仅准备慢（`Figure 5`），远端 Worker 一过载或宕机还会拖死前台实例。

**CaaS-LSM** 给出了一套职责划分非常克制的架构，也和 RocksDB 的 `CompactionService` 演进路线高度吻合：

1. **自包含无状态执行面（Stateless CSA）与源端独占原子安装**：谁握着数据库版本一致性的印章？永远只有源端 LSM-KVS 实例自己。源实例选出待合并的输入 SST 后，把本次归并需要的列族选项（Options）、活跃快照列表（Snapshots，决定哪些旧版本和墓碑能删）以及自定义 `MergeOperator` / `CompactionFilter` 打成一份自包含任务包 `CompactionServiceInput`，丢给贴近存储池部署的无状态合并代理（Compaction Service Agent, `CSA`）。`CSA` 不用跑沉重的 `Open DB`，直接在近存端流式读输入 SST、完成 CPU 密集解压归并压缩、把临时输出写进共享存储，然后只把轻量的输出元数据 `CompactionServiceResult` 传回源实例。最后的结果校验、原子重命名、向 `Manifest` 注册新版本集和清理旧 SST，全部留在源实例串行完成。这样就算 `CSA` 半路崩了或断网，顶多留几个没人引用的孤儿临时文件，绝不会污染数据库状态。
2. **基于 EWMA 的混合本地/远程自适应回退（Hybrid Local-Remote Fallback）**：全局控制面按优先级（手动 > `L0/L1` 防停顿 > 高分深层任务）派活，并靠 2 秒内轻量心跳踢掉 CPU 或内存超 `80%` 水位的过载 `CSA`。同时它用指数加权移动平均（EWMA）持续估算每兆字节 SST 的处理耗时：

$$\text{Rate}_{\text{new}} = \alpha \cdot \text{Rate}_{\text{old}} + (1 - \alpha) \cdot \frac{T_{\text{actual}}}{\text{SstSize}}, \qquad T_{\text{estimated}} = \text{Rate}_{\text{current}} \times \text{CurrentSstSize}$$

这套调度最务实的地方在于从不迷信“远程一定比本地快”，而是把本地线程池和远程 `CSA` 放进同一套闭环判据里动态二选一：

> "1) If the local thread pool utilization is too high (e.g., more than 95%), execute the job remotely; 2) If a message indicating a lack of CSA resources is received, execute the job locally; 3) If the estimated execution time of the local compaction execution is shorter than remote execution, execute the job in its LSM-KVS instance." *(PDF p. 15)*

在多租户 RocksDB `db_bench` 和真实分布式 Redis 兼容引擎 Apache Kvrocks 压测中，这套混合闭环把多实例总吞吐提升了 **45% 至 61%**。到了跨数据中心或远端 `CSA` 短暂拥塞场景下，纯远程卸载会因排队反被拖慢，而 CaaS-LSM 混合调度在拉高 **56% OPS** 的同时把 P99 写尾延迟压低了 **76%**。

---

## 第三幕：夺回纯内存速度——面向高速 NVMe 的页式缓冲管理革命

看完了异位写 LSM 家族，现在转回原位更新页式引擎（B+-Tree）的主战场。第一幕的 `#55` 已经算明白：面对百万 IOPS 的现代 PCIe NVMe SSD，DRAM 和闪存的盈亏间隔已经缩到一分钟左右。慕尼黑工大 Viktor Leis 与 Thomas Neumann 团队连发两篇重磅工作：**LeanStore (`#60`)** 和 **Umbra (`#64`)**。它们直指沿用了四十年的教科书级 `Buffer Pool Manager`：只要热页已经在内存里，页式存储引擎凭什么不能跑得跟纯内存数据库一样快？

![现代 NVMe 缓冲管理器演进：从 LeanStore 指针混洗到 Umbra 变长页零页回收](/images/diagrams/paper-store-leanstore-to-umbra.svg)

### LeanStore：用指针混洗、冷却队列与乐观版本锁拆掉全局缓冲池哈希表 {#paper-60}

> 论文信息：Viktor Leis, Michael Haubenschild, Alfons Kemper, Thomas Neumann. *LeanStore: In-Memory Data Management Beyond Main Memory*. ICDE 2018, 共 12 页. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/leanstore%3A-in-memory-data-management-beyond-main-memory.pdf)（核心图示见 p. 3 `Figure 2` Swip 混洗格式、p. 5 `Figure 4` 热/冷却/冷三态流转、p. 7 `Figure 6` Epoch 内存回收及 p. 9 `Figure 7` 10 核至 60 核逐项消融曲线）。

整库 100% 缓在内存里时，传统磁盘引擎为什么还比纯内存引擎慢几十倍？论文第一页就点破了病灶：

> "In the canonical buffer pool implementation [1], each page access requires a hash table lookup in order to translate a logical page identifier into an in-memory pointer. Even worse, in typical implementations the data structures involved are synchronized using multiple latches, which does not scale on modern multi-core CPUs." *(PDF p. 1)*

走一遍 4 层高的 B+-Tree 下探就能感受到那笔开销。纯内存树只需要解引用 4 次裸指针；传统缓冲池却要连续做 4 次全局哈希表查找、4 次引用计数或页锁原子写，外加 4 次 LRU 链表或时钟位更新。放上 60 核多插槽机器，根页和上层内节点的锁字与 LRU 元数据缓存行会在几十个核心之间来回失效乒乓（Cache-Line Ping-Pong）。

LeanStore 用三项环环相扣的设计，把热路径上的哈希表、LRU 追踪和悲观读锁全撤掉了：

1. **单拥有者树形指针混洗（Tree-Structured Pointer Swizzling, `Swip`）**：把磁盘 `PageID` 原地换成内存裸指针（指针混洗）并不是新概念，早年面向对象数据库就试过，只是落地极其别扭。难点在于任意图状引用（包括经典 B+-Tree 叶子间的**左右兄弟指针**）会让同一页被多处指向，淘汰时不得不反向找遍全图去解混洗（Unswizzle）。LeanStore 立了条硬规矩：砍掉 B+-Tree 的横向兄弟指针（范围扫描改靠父节点下发的 Fence Keys 导航）。于是除全局根之外，内存里每个页面有且只有一个父节点握着指向它的 64 位 `Swip`，而且只要内节点还连着已混洗的子页，父节点就不能先于子页淘汰。64 位 `Swip` 只借 1 个标志位区分冷热：当 `tag == 0`（热态），它本身就是 64 位内存裸指针。热路径下探简化成一次极易预测的位测试加直接解引用，全局哈希表从热路径上消失了。
2. **投机解混洗与 10% 冷却 FIFO 队列（Speculative Unswizzling & Cooling Stage）**：热页访问连缓冲池代码都不沾，引擎怎么知道哪页变冷了该淘汰？难道读一次还要改个访问位？LeanStore 的回答干脆利落：**热页访问什么统计都不记。** 后台或工作线程缺空间时，直接随机挑热页，把父节点里的 `Swip` 原子改回未混洗的逻辑 `PageID`（投机解混洗，先不写盘也不释放帧），顺手送进占总缓冲池约 **10%** 容量的冷却 FIFO 队列（配一张只索引这 10% 页面的小 `PageID` 哈希表）。如果错挑中了高频热页，几微秒后就会有查询踩到这个刚变回 `PageID` 的 `Swip`，顺着小哈希表零磁盘 I/O 救回来重新混洗回热态。真正没人碰的冷页才会老老实实漂到 FIFO 队尾（脏页刷盘后）被驱逐。轨迹模拟显示（PDF p. 11），10% 冷却窗口的命中率达到 `92.8%`，紧贴完美全局 LRU（`93.1%`），却省掉了 99% 以上每次读写的统计争用。
3. **乐观版本锁 + In-Flight 缺页合并 + Epoch 帧回收**：为了消掉上层内节点的读锁写争用，LeanStore 换上乐观锁耦合（Optimistic Lock Coupling）。读者下探时不写任何锁字，只读页面 64 位版本头，用完再核对版本号没变就行（撞上并发写或分裂就重头再试）。万一顺着未混洗 `Swip` 撞上真冷页缺页，也不能让十几个线程对同一 `PageID` 重复发 `pread`：

> "we maintain a hash table for all pages currently being loaded from disk (P3 in the figure). The hash table maps page identifiers to I/O frames, which contain an operating system mutex and a pointer to a newly allocated page." *(PDF p. 6)*

并发缺页者挂在同一个 `I/O frame` 互斥锁上合并等待，读完混洗后再轻量重试。最后还得防一处悬垂指针风险：乐观读者不加锁就解引用裸指针，要是某页刚被驱逐、物理帧马上挪给别的新页，慢半拍的读者岂不读串了？LeanStore 引入线程局部 **Epoch（纪元）** 回收机制：退役的 `16 KB` 页面帧打上当前全局纪元放进待回收链，等所有活跃工作线程的局部纪元都跨过这个纪元后，物理帧才允许重新分配。

把 `Swip` 和乐观锁耦合拼起来，B+-Tree 热路径下探短得像一段纯内存代码：

```cpp
// LeanStore 热路径无锁乐观下探：零哈希表查找、零 LRU 更新、零缓存行原子写！
Page* traverseToLeafOptimistic(Swip<Page> rootSwip, Key k) {
restart:
    EnterEpochGuard epochGuard;                  // 仅更新线程本地纪元，防止活跃帧被提前复用
    Page* parent = rootSwip.asHotPtr();
    uint64_t pVer = parent->readOptimisticOrRestart(); // 读版本号，若正被排他写则自旋/重启

    while (parent->isInner()) {
        Swip<Page> childSwip = parent->lookupChildSwip(k);
        if (UNLIKELY(!childSwip.isHot())) {      // 罕见慢路径：命中冷却 FIFO 或合并 pread
            parent->checkVersionOrRestart(pVer); // 先确认刚才读出的 childSwip 不是脏垃圾
            resolveColdOrCoolingSwip(parent, childSwip);
            goto restart;
        }
        Page* child = childSwip.asHotPtr();      // 热路径：单条位判断后直接拿到裸内存指针！
        uint64_t cVer = child->readOptimisticOrRestart();
        parent->checkVersionOrRestart(pVer);     // 乐观锁耦合交接：校验父节点在读取期间未分裂修改
        parent = child;
        pVer   = cVer;
    }
    return parent;
}
```

论文 `Figure 7`（PDF p. 9）在 10 核机器上跑内存驻留 TPC-C（聚焦存储层，关掉跨事务日志瓶颈），一层层拆解了每项优化的涨幅。传统哈希表缓冲池只有 `18K TPS`，单加指针混洗微涨到 `23K TPS`（还被 LRU 锁死）。换上冷却队列淘汰后跃升到 `109K TPS`（还被悲观读写锁拖住），最后换上乐观版本锁直接跑到 `597K TPS`。单线程 `67K` 对比纯内存基线 `69K`，已经追平裸内存 **97%** 的速度；放到 60 核 NUMA 机器上线性冲到 `2.56M TPS`，外存超内存配置接 4 块 NVMe RAID0 也能把设备带宽跑满。

---

### Umbra：变长尺寸类、MADV_DONTNEED 零页回收与 16 字节德式字符串 {#paper-64}

> 论文信息：Thomas Neumann, Michael Freitag. *Umbra: A Disk-Based System with In-Memory Performance*. CIDR 2020, 共 7 页. [原始 PDF（共 7 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/umbra%3A-a-disk-based-system-with-in-memory-performance.pdf)（核心图示见 p. 2–3 `Figure 1–2` 变长尺寸类匿名 `mmap` 与 Swip 编码、p. 4 `Figure 3` 混合版本锁、p. 5 `Figure 4–5` 16B German String 与自适应编译及 p. 6 `Figure 6` JOB/TPC-H 实测）。

LeanStore 把定长 `16 KB` 页面的 OLTP 负载照顾得很好。可当 Neumann 团队着手做接替纯内存引擎 HyPer 的新一代盘基分析系统 **Umbra** 时，定长小页马上撞上了 OLAP 的硬伤。分析查询里到处是长 JSON、长文本、几十 KB 的列式字典和超宽元组，全拆成 `16 KB` 溢出链表页会让扫描性能大打折扣。

可要是在同一块内存池里混放 `64 KiB`、`128 KiB`、`256 KiB`、`512 KiB` 这类按指数递增的**变长尺寸类页面（Variable-Size Page Classes, \(64\text{ KiB} \cdot 2^c\)）**，老问题又跳了出来。淘汰掉两个不相邻的 `64 KiB` 页，拼不出一个连续的 `128 KiB` 槽位。外部内存碎片（External Fragmentation）直接把 LeanStore 那套定长帧 Epoch 池逼进了死胡同。

既然操作系统页表本来就能把离散的 `4 KiB` 物理页拼成连续虚拟地址，为什么不直接对数据库文件调 `mmap`？Andy Pavlo 和 Viktor Leis 之前已经把直接文件 `mmap` 的坑翻过一遍了。操作系统会趁数据库不注意偷偷刷未写 WAL 的脏页、破坏事务原子性，缺页中断还会把工作线程卡死在内核里无法调度 Morsel。

Umbra 走出了一条很聪明的中间路线：**向操作系统借“虚拟地址翻译与零页”，但把“磁盘 I/O 与淘汰控制权”百分百留在数据库自己手里。**

设物理内存预算是 \(M = 32\text{ GiB}\)，系统一共开 \(K\) 个指数尺寸类（从 `64 KiB`、`128 KiB` 一直到单页数 MB）。启动时，Umbra 给**每个尺寸类各调一次私有匿名映射 `mmap(MAP_PRIVATE | MAP_ANONYMOUS)`，每个区都直接预留整整 \(M = 32\text{ GiB}\) 虚拟地址空间**。在 64 位 Linux 上，`256 TiB` 用户态虚拟地址空间几乎白拿，只要没触碰，这 \(K \times 32\text{ GiB}\) 虚拟区实际占用的物理内存是 `0` 字节。未混洗 64 位 `Swip` 编成 `[63..7: 57-bit PageID | 6..1: 6-bit SizeClass | 0: Tag=1]`，混洗后最低位 `Tag=0` 就是 8 字节对齐的真实虚拟地址：

```cpp
// Umbra 变长页缓冲池核心生命周期：私有匿名虚拟地址区 + 显式 I/O + MADV_DONTNEED 零页归还
struct UmbraBufferPool {
    char* regions[NUM_CLASSES]; // 每个尺寸类 c 独立 mmap(nullptr, budgetM, ..., MAP_PRIVATE|MAP_ANONYMOUS)

    void* loadPage(uint64_t pid, uint8_t sizeClass, size_t slotIdx) {
        size_t pageBytes = (64ULL << 10) << sizeClass;   // 64 KiB * 2^sizeClass
        char*  vaddr     = regions[sizeClass] + slotIdx * pageBytes;
        pread(dbFd, vaddr, pageBytes, diskOffset(pid));  // 内核按需分配物理 4KiB 帧，零外碎片
        return vaddr;                                    // 最低位必为 0，直接写入父节点 Swip！
    }

    void evictPage(void* vaddr, uint64_t pid, uint8_t sizeClass, bool isDirty) {
        size_t pageBytes = (64ULL << 10) << sizeClass;
        if (isDirty) pwrite(dbFd, vaddr, pageBytes, diskOffset(pid)); // 数据库严格掌控 WAL 与刷盘时机
        // 归还物理页帧给 OS，同时保持 vaddr 合法并自动指向全局只读零页（Zero Page）！
        madvise(vaddr, pageBytes, MADV_DONTNEED);
    }
};
```

这个设计一次解决了三个棘手问题，顺带还把 LeanStore 的全局 Epoch 回收停顿也省掉了：

1. **消除变长页外部物理碎片**：调用 `MADV_DONTNEED` 会立刻把那张 `64 KiB` 页背后的 16 个 `4 KiB` 物理帧还给 Linux 内核空闲池。紧接着在 `256 KiB` 虚拟区调 `pread` 时，内核随时能把散落的物理帧重新拼成连续的 `256 KiB` 虚拟槽，全程不需要搬数据紧缩。
2. **共享零页（Zero Page）兜底，迟到乐观读者不会触发段错误**：在私有匿名映射上调 `MADV_DONTNEED`，并不会像 `munmap` 那样撤掉虚拟映射导致 `SIGSEGV`，而是把这段虚拟地址重新指到内核全局只读的共享零页上：
   > "read accesses to a memory region that was marked with the MADV_DONTNEED flag simply result in zero bytes. No additional physical memory is allocated in this case, as all such accesses are mapped to the same zero page." *(PDF p. 4)*
   如果有个慢半拍的乐观读者还拿着刚被淘汰的旧指针去读，它只会稳稳读出一串全零（锁头版本号也变成 0，且不会新分配物理内存）。紧接着在乐观版本校验那一步发现版本号对不上，干脆丢掉这次脏读回父节点重试就行。
3. **混合共享/乐观版本锁与同尺寸类 ARIES 恢复防线**：纯乐观异常重启适合简单的 B+-Tree 点查，可要让整条分析型连接和聚合流水线处处支持半路抛异常回滚，编译器会非常痛苦。Umbra 把 64 位页面锁扩成 `[59-bit Version | 5-bit State (Exclusive + Shared Reader Count)]`，允许复杂扫描算子退一步加轻量共享计数锁钉住页面。同时在磁盘空闲块管理上，Umbra 严禁把淘汰释放的 `128 KiB` 磁盘块拆成两个 `64 KiB` 新页复用。原因很隐蔽：崩溃后跑 ARIES 重放日志时，旧 `128 KiB` 页残留在 `64 KiB` 偏移处的业务数据，可能碰巧被当成第二个 `64 KiB` 页的头部 `LSN` 误读，破坏恢复幂等性。

在记录布局与执行层，Umbra 还留下了一个如今被 DuckDB、Velox、Polars 和 Apache Arrow `StringView` 广泛采用的结构。这就是 **16 字节德式字符串（16-Byte German Strings）**：

```cpp
// Umbra 16 字节定长字符串描述符（现已演化为 DuckDB string_t / Arrow StringView）
struct GermanString {
    uint32_t length;                  // 0..3 字节：字符串精确字节长度
    union {
        char inlined[12];             // 情况 A (length <= 12)：全文直接内联，零指针跳转！
        struct {                      // 情况 B (length >  12)：
            char     prefix[4];       //   4..7  字节：前 4 字节前缀，寄存器一条整数比较快筛！
            uint64_t ptrWithTag;      //   8..15 字节：指向页内/缓冲池/临时堆 + 2-bit 生命周期标签
        } ref;
    };
};
```

> "Short strings that contain 12 or fewer characters are stored directly within the remaining 12 bytes of the string header, thus avoiding an expensive pointer indirection." *(PDF p. 5)*

长度 `<= 12` 字节的常见短串直接嵌在 16 字节槽位里，直接免掉指针跳转。哪怕碰到上百字节长串，等值判断、前缀过滤（如 `WHERE url LIKE 'https://...'`）或排序比对，也能先在 CPU 寄存器里拿 4 字节 `prefix` 快筛，95% 以上不匹配的项不用去追远端内存。指针里还捎带了 2 位生命周期标签（持久化页 / 算子暂态缓冲 / 表达式临时串），在编译期直接告诉执行器什么时候可以零拷贝传引用、什么时候出锁作用域前必须深拷贝。

再叠上页内列簇布局（PAX）和自适应两阶段编译——小查询用零编译延迟的字节码虚拟机 Flying Start 立刻起跑，大表热点循环无缝切到 LLVM 机器码——性能又上了一层。Umbra 把整套变长缓冲管理相比裸 `mmap` 的平均开销压进 `< 6%`，冷缓存 SSD 扫描聚合跑到 `1.13 GiB/s`（紧挨 `1.15 GiB/s` 裸盘极限）。在复杂连接基准 JOB 和 TPC-H 上，它还以几何平均 **3.0×** 和 **1.8×** 超过了纯内存前辈 HyPer。

---

## 横向对比：十篇存储与缓冲管理经典论文的设计权衡全景

把这十篇横跨硬件经济学、理论猜想、异位写 LSM 演进与原位页式缓冲重构的论文放到同一张表里，现代存储引擎设计空间的每一处取舍都很清楚：

| 幕次 | 论文与年份 | 核心解决矛盾 | 关键机制 / 数学支点 | 代表量化收益（原文口径） | 代价转移与工程边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **第一幕** | **[#55](#paper-55) *Five-Minute Rule 30Y* (2017)** | 异构介质间的驻留盈亏分界 | \(t = \frac{\text{PagesPerMB} \times \$/\text{IOPS}}{\$/\text{MB}_{\text{RAM}}}\) 与 `$/TBscan` | DRAM–HDD 拉长至 `~4~5h`；DRAM–NVMe/Optane 缩至 **`~41s~1.5m`** | 单纯随机 IOPS 指标不适用磁带/SMR 冷层；闪存读写寿命非对称 |
| **第一幕** | **[#58](#paper-58) *RUM Conjecture* (EDBT 2016)** | 读/写/空间开销无法三全 | 归一化比率 `RO / UO / MO >= 1.0` 帕累托约束 | 三极玩具构造与 B+-Tree/Hash/ZoneMap/LSM 分类账本 | 属设计猜想而非刚性等式；压缩与模型先验把字节代价转嫁给 CPU |
| **第二幕** | **[#63](#paper-63) O'Neil *LSM-Tree* (1996)** | 温数据随机叶更新打爆磁臂 | \(C_0/C_1\) 多页块滚动合并 + 批量因子 \(M\) + **等比层比 \(r\)** | TPC-A 20 天索引硬件成本从 B-Tree `$56,400` 降至 **`$11,400`** | 点查与范围扫描需跨多组件合并；原位滚动游标实现复杂 |
| **第二幕** | **[#61](#paper-61) Luo & Carey *LSM Survey* (2020)** | 合并拓扑与次级索引正确性 | 不可变 SST + `no-steal` 仅 REDO + Leveling/Tiering/Monkey | Tiering 写降至 \(O(L/B)\)；Dostoevsky 兼顾底层 \(O(1+1/T)\) 空间 | 次级属性更新若不扩组件过滤边界会导致旧值“死而复生” |
| **第二幕** | **[#56](#paper-56) Kuszmaul *Fractal Tree* (2014)** | 多段 LSM 短范围扫描读放大高 | 单树 \(B^\epsilon\) 内节点消息缓冲（每次向最满子推 \(\ge B/k\) 项） | 写放同为 \(\Theta(k \log_k(N/B))\)，热内节点下短范围仅 **1 次叶 I/O** | 读子块粒度偏大（如 64KB）；多核下内节点消息解码与大块锁更重 |
| **第二幕** | **[#62](#paper-62) Zhang et al. *SuRF* (SIGMOD 2018)** | Bloom 无法过滤短范围 `Seek` | `LOUDS-Dense/Sparse` 紧凑前缀树 + 最小区分前缀（零假阴性） | 100GB RocksDB 开放/空闭范围吞吐提升 **`1.57× ~ 5×`** | 同 14-BPK 内存预算下，纯不存在单点查找比 Bloom 慢约 `40%~50%` |
| **第二幕** | **[#59](#paper-59) *Bourbon* (OSDI 2020)** | 快闪存/缓存下 SST 内部二分贵 | KV 分离定长项 + 文件级 `Greedy-PLR` (\(\delta=8\)) + `50ms` `CBA` | 点查提速 **`1.23×~1.78×`**；混合写下 `CBA` 省 **`~10×`** 学习 CPU | 依赖定长记录或额外间接层；极高频覆写高层短命 SST 不宜强训 |
| **第二幕** | **[#57](#paper-57) *CaaS-LSM* (SIGMOD 2024)** | 存算分离下合并抢占 90% I/O | 自包含无状态近存 `CSA` + **源端独占 Manifest 安装** + EWMA 回退 | 多实例吞吐 **`+45%~61%`**；跨中心 Kvrocks 尾延迟 **`-76%`** | 远端资源满载时需靠 `UseLocal` 兜底；极小任务网络往返不划算 |
| **第三幕** | **[#60](#paper-60) *LeanStore* (ICDE 2018)** | 全局页表哈希与 LRU/读锁卡死多核 | 单拥有者 `Swip` 混洗 + **10% 冷却 FIFO** + 乐观版本锁 + Epoch | 10 核 TPC-C 从传统池 `18K` 跃至 **`597K TPS`**（达裸内存 `~97%`） | 定长 16KB 页难承载分析型大字符串与大字典；纯乐观异常侵入算子 |
| **第三幕** | **[#64](#paper-64) *Umbra* (CIDR 2020)** | 盘基引擎兼顾变长大页与分析吞吐 | \(64\text{KiB}\cdot 2^c\) 匿名 `mmap` + **`MADV_DONTNEED` 零页** + 16B 德式串 | 缓冲开销 **`< 6%`**；JOB 与 TPC-H 比纯内存 HyPer 快 **`3.0× / 1.8×`** | 磁盘空闲块禁止跨尺寸类拆分复用，以防 ARIES 恢复误读旧中部 LSN |

回头看这三幕演进，最有意思的地方是两大家族在硬件变化推动下的靠拢。异位写 LSM 阵营一直在用 `Dostoevsky`、`SuRF` 和 `Bourbon` 把多段读放大往单树和常数定位修补，到了云上再用 `CaaS-LSM` 把后台归并卸出去。另一边，原位页式阵营靠 `LeanStore` 和 `Umbra` 拆掉沉重的全局页表和悲观锁，让 NVMe 盘基引擎跑出了胜过早期纯内存库的速度。

记住五分钟法则的介质相对价差和 RUM 的三轴边界，以后再碰到任何新存储引擎，只用追问一句“它把哪一轴的随机字节代价转给了哪一层的顺序带宽或 CPU 指令”，骨架大概就看清了。

---

## 参考文献与阅读基线

这次精读的十篇论文均对齐开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`），文中引用的页码均为对应文件内的 PDF 物理页码：

1. `#55`：Raja Appuswamy, Renata Borovica-Gajic, Goetz Graefe, Anastasia Ailamaki. *The Five-Minute Rule Thirty Years Later and Its Impact on the Storage Hierarchy*. ADMS@VLDB 2017, 29 pages. [原始 PDF（共 29 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-media/the-five-minute-rule-thirty-years-later-and-its-impact-on-the-storage-hierarchy.pdf)
2. `#58`：Manos Athanassoulis, Michael S. Kester, Lukas M. Maas, Radu Stoica, Stratos Idreos, Anastasia Ailamaki, Mark Callaghan. *Designing Access Methods: The RUM Conjecture*. EDBT 2016, 6 pages. [原始 PDF（共 6 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/designing-access-methods%3A-the-rum-conjecture.pdf)
3. `#63`：Patrick O'Neil, Edward Cheng, Dieter Gawlick, Elizabeth O'Neil. *The Log-Structured Merge-Tree (LSM-Tree)*. Acta Informatica 33(4): 351–385, 1996 (32 pages). [原始 PDF（共 32 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/the-log-structured-merge-tree-%28lsm-tree%29.pdf)
4. `#61`：Chen Luo, Michael J. Carey. *LSM-Based Storage Techniques: A Survey*. The VLDB Journal 29: 393–418, 2020 (arXiv 25 pages). [原始 PDF（共 25 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/lsm-based-storage-techniques%3A-a-survey.pdf)
5. `#56`：Bradley C. Kuszmaul. *A Comparison of Fractal Trees to Log-Structured Merge (LSM) Trees*. Tokutek White Paper, 2014 (15 pages). [原始 PDF（共 15 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/a-comparison-of-fractal-trees-to-log-structured-merge-%28lsm-tree%29-trees.pdf)
6. `#62`：Huanchen Zhang, Hyeontaek Lim, Viktor Leis, David G. Andersen, Michael Kaminsky, Kimberly Keeton, Andrew Pavlo. *SuRF: Practical Range Query Filtering with Fast Succinct Tries*. SIGMOD 2018, pp. 323–336. [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/surf-practical-range-query-filtering-with-fast-succinct-tries.pdf)
7. `#59`：Yifan Dai, Yien Xu, Aishwarya Ganesan, Ramnatthan Alagappan, Brian Kroth, Andrea C. Arpaci-Dusseau, Remzi H. Arpaci-Dusseau. *From WiscKey to Bourbon: A Learned Index for Log-Structured Merge Trees*. OSDI 2020, pp. 155–171. [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/from-wisckey-to-bourbon%3A-a-learned-index-for-log-structured-merge-trees.pdf)
8. `#57`：Qiaolin Yu, Chang Guo, Jay Zhuang, Viraj Thakkar, Jianguo Wang, Zhichao Cao. *CaaS-LSM: Compaction-as-a-Service for LSM-based Key-Value Stores in Storage Disaggregated Infrastructure*. PACMMOD (SIGMOD 2024), 2(3): 124 (28 pages). [原始 PDF（共 28 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/caas-lsm%3A-compaction-as-a-service-for-lsm-based-key-value-stores-in-storage-disaggregated-infrastructure.pdf)
9. `#60`：Viktor Leis, Michael Haubenschild, Alfons Kemper, Thomas Neumann. *LeanStore: In-Memory Data Management Beyond Main Memory*. ICDE 2018, 12 pages. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/leanstore%3A-in-memory-data-management-beyond-main-memory.pdf)
10. `#64`：Thomas Neumann, Michael Freitag. *Umbra: A Disk-Based System with In-Memory Performance*. CIDR 2020, 7 pages. [原始 PDF（共 7 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/storage-structure/umbra%3A-a-disk-based-system-with-in-memory-performance.pdf)
