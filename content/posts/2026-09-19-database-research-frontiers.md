---
title: "2026 数据库内核研究进展：从因子化执行到自适应优化与增量维护"
date: 2026-09-19T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "database-research-frontiers-2026"
categories:
  - 数据库
tags:
  - 论文精读
  - 执行引擎
  - 查询优化器
  - 存储引擎
  - 增量计算
  - VLDB
  - SIGMOD
description: "当向量化与 JIT 编译已把单算子吞吐推近硬件极限，数据库内核还能去哪找数量级收益？从 SIGMOD/VLDB/OSDI/FAST 2026 的代表工作出发，拆解中间表示、分片计划、反馈预算、存储债务与增量维护这笔系统总账。"
draft: false
toc: true
math: true
---

> 本系列第 1/3 篇 · 论文雷达 · [下一篇]({{< relref "2026-08-09-sigmod-2026-industry-papers.md" >}}) · 对照阅读：[Umbra 研究路线]({{< relref "2026-09-04-dive-umbra.md" >}}) · [现代硬件]({{< relref "2026-11-19-hardware-evolution-and-database-programming-paradigms.md" >}}) · [经典论文精读]({{< relref "2026-08-23-database-paper-reading-notes.md" >}})

过去十几年里，分析型数据库内核有一条非常清晰的军备竞赛路线：让单个算子每秒吞掉更多元组。列式内存布局、SIMD 向量化批处理、基于 LLVM 的查询编译（JIT），一路把单核 CPU 的指令流水线压到了内存带宽的边缘。

可当算子循环本身已经快到逼近硬件上限，再多抠几条指令很难换来数量级的变化。这时候去翻真实复杂查询的 Profile，或者看一套在线数仓的月度账单，往往会发现大头耗在别处。Hash 探测算得飞快，结果大半力气花在了复制上游本不必展开的中间行上。为了找个好计划投入了不少搜索开销，还没跑回本，数据分布先变了。白班为了护住查询尾延迟手动限了后台压实，傍晚重叠文件越攒越多，读放大反过来把延迟拖垮。上游物化视图图省事做了一次全量重算，下游跟着把整张表重新吃了一遍。

翻开 2026 年 SIGMOD、VLDB、OSDI、FAST 和 CIDR 的数据库内核论文，一个很一致的转向浮了出来：大家不再只盯着单算子的局部吞吐，而是开始算跨阶段、跨时间的系统总账。下面我顺着查询执行、优化器反馈、存储分层与调度、以及增量维护与数据布局四条线，把这些新机制摊开聊聊，看看它们各自换了什么、又藏着哪笔账。

---

## 一、查询执行：与其搬运得更快，不如一开始就少生成中间数据

一条多表连接跑得慢，第一反应往往是“Hash 表探测不够快”或者“上 GPU 加速”。但在不少真实负载里，尤其是图分析、社交关系或带多值标签的分析查询，CPU 忙活半天，其实是在反复复制同一份数据。

### 1.1 FFX：把多对多连接的“乘法膨胀”留在紧凑表示里

拿一个最简单的三表关联就能看清这件事。假设同一个用户 `a` 命中了 3 条浏览记录 `{b1, b2, b3}`，同时又命中了 3 张优惠券 `{c1, c2, c3}`，而且这两组条件彼此独立。在传统的平坦元组（Flat Tuple）模型里，连接算子必须老老实实把结果摊开成 3 × 3 = 9 行：

```text
传统向量化展开（立刻生成 9 行）：     因子化紧凑表示（保留乘法结构）：
(a, b1, c1)                         a ──→ B = {b1, b2, b3}
(a, b1, c2)                           └─→ C = {c1, c2, c3}
...                                 （语义上仍代表 B × C 共 9 个组合）
(a, b3, c3)
```

如果下游算子只是按 `a` 做聚合、过滤，或者把关联上下文喂给大模型做语义判断，先把 `a` 复制九遍纯属白干活。这里容易混淆的一点是，不展开绝不等于 `DISTINCT` 去重。SQL 要求的多重集基数（Multiplicity，也就是每个值实际出现几次）一分都不能丢，只是换了一种省内存的树状编码来记录它。

SIGMOD 2026 的 [FFX（Factorized and Vectorized Execution）](https://amine.io/papers/2026-sigmod-ffx.pdf) 解决的就是“因子化执行怎样跟现代列式向量化引擎合体”。它设计了紧凑的打包因子化向量（Packed Factorized Vectors），让批量算子直接在未展开的共享块上计算，并用级联更新（Cascade Update）把上层过滤同步回各分支。遇到消费不了因子化结构的算子，再按需退回常规平坦向量。同期的 VLDB 2026 上，Lehner 与 Neumann 的 [《The Data World Is Not Flat》](https://www.vldb.org/pvldb/vol19/p3006-lehner.pdf) 则从编译型引擎一侧走出了另一条因子化路线。FFX 论文还顺手验证了一个有意思的副产品：在关系数据上跑 LLM 语义查询时，把因子化后的紧凑结构序列化喂给模型，Prompt 长度也能跟着明显压下来。

从内核工程看，因子化是一笔很实在的交换：花一点维护树状表示的固定开销，换掉多对多连接里的笛卡尔拷贝。放在高重复度的星型扩展或图连接里，收益很可观；但如果跑的是常规一对一主外键关联，或者最外层 `SELECT *` 马上就要把所有组合原样吐给客户端，额外维护这套树状向量就未必划得来。

### 1.2 SplitJoin：既然热点键和长尾键脾气相反，为什么强迫它们走同一个连接顺序？

把重复值压紧是一条路，另一条路则直接挑战了一个延续几十年的默认假设：整条 SQL 查询，真的只能选唯一一个连接顺序（Join Order）吗？

传统优化器算选择率，看的是全表统计均值。可真实数据里，连接键的度数往往高度倾斜。99% 的普通用户只有几条邻居边，先连哪张表都很轻巧；唯独 1% 的超级大 V 挂着几十万条边，按“全局平均最优”的顺序先连，转眼就会膨胀出几亿行中间结果。以前引擎撞上倾斜，只能在执行期打补丁，比如把大 V 的数据切碎分给更多线程，但“先连 A 还是先连 B”的计划早就被写死了。

VLDB 2026 的 [SplitJoin（One Join Order Does Not Fit All）](https://arxiv.org/html/2510.25684v1) 拆开了这个捆绑。它按连接键的度数把输入切成重度（Heavy）和轻度（Light）等分片，让不同数据子集各自走最适合自己的二元连接顺序。更讨巧的是，底层依然复用成熟的常规 Hash Join 算子，不用推倒重写执行引擎。在论文测试的社交网络倾斜负载上，合入 DuckDB 的原型把平均执行时间压低了约 2.1 倍，中间结果行数更是缩减了 7.9 倍。

把 ZoneMap 与 Runtime Filter（动态过滤）、SplitJoin、FFX，连同出口处的延迟物化串成一条流水线，就能看清现代执行引擎怎么在 `Prune → Split → Factorize → Expand` 四步里逐级减负：

![现代查询执行引擎四阶减负流水线：Prune → Split → Factorize → Expand](/images/diagrams/dbres-prune-split-factorize.svg)

对照这四把手术刀的切入位置和回本边界，工程取舍会更清楚：

| 机制动作 | 动手脚的对象 | 省下了什么开销 | 什么时候赚不回票价 |
| --- | --- | --- | --- |
| **Prune（动态裁剪）** | 输入数据源 | 提前丢掉注定连不上的死数据 | 数据全都连得上、且存在多对多膨胀时无能为力 |
| **Split（分片异构计划）** | 连接顺序本身 | 不再让少数热点键绑架全局连接次序 | 数据分布均匀时，统计度数和切分调度的额外扫描纯属倒贴 |
| **Factorize（因子化表示）** | 算子间物理编码 | 推迟甚至免除有效匹配的笛卡尔复制 | 主外键稀疏连接或下游立刻要求平坦展开时，结构转换得不偿失 |
| **Expand（延迟物化/展开）** | 最终输出时机 | 让宽列搬运只发生在真正存活的行上 | 若上游已把中间行放大了十倍，晚展开也救不回前面烧掉的内存 |

### 1.3 Sirius：上 GPU 加速，不能只量中间那几毫秒 Kernel

中间数据剪完之后，硬件加速该怎么接进来？CIDR 2026 的 [Sirius](https://www.cidrdb.org/cidr2026/papers/p12-yogatama.pdf) 走了一条很务实的路。它不从零重写 SQL 解析器和优化器，而是复用 DuckDB 这类成熟前端，经由开源计划中间表示 Substrait（前端与执行后端之间的通用计划协议），把物理计划交给底层 GPU 算子库执行。论文在 TPC-H SF100 单机测试（按跨云同等小时租金折算性价比）和分布式 Q1/Q3/Q6 原型上，都拿到了亮眼的吞吐表现。

但评估这类 GPU 分析后端时，切忌只盯着 GPU Kernel 那几毫秒的算力峰值。一条真实查询经 Substrait 交接给 Sirius 后，还要过好几关。显存缓冲池（GPU Buffer Manager）驻留检查、PCIe 冷块传输，以及撞上显存溢出或未支持算子/类型时退回主机 CPU 执行，都在这条链路上：

![Sirius：DuckDB 内嵌 GPU 原生分析执行与自动回退链路](/images/diagrams/dbres-sirius-gpu-execution.svg)

只要复杂 SQL 里夹了一个 GPU 算子库还没支持的字符串函数或窗口逻辑，整批中间数据就得在主机内存和显存之间来回搬运。PCIe 传输耗时很快就会把 GPU 算力省出来的红利吃干净。这和 FFX 背后的道理其实一脉相承：先少搬字节，再谈每秒能刷多少字节。

---

## 二、查询优化器：把“找更好的计划”当成一笔需要回本的投资

执行引擎准备了再多巧思，只要优化器的基数估计（Cardinality Estimation，也就是猜每个算子大概要吐出多少行）偏出几个数量级，照样会选出慢得离谱的计划。这两年学术界把贝叶斯优化、深度学习和大模型都搬进了优化器，可拨开这些模型名词看底色，核心矛盾其实很朴素：试探新计划要花真金白银，这笔探索费最后由谁买单？

### 2.1 OBELISK 与 APQO：离线搜索与动态计划池的回本账

PVLDB 2026 的 [OBELISK](https://www.vldb.org/pvldb/vol19/p1674-pan.pdf) 选了一条稳当的工程路线。它不让大模型凭空捏造物理计划，因为那样极易产出语法非法或语义走样的野生计划。相反，它保留数据库原有的代价优化器（CBO），靠调节“成本缩放旋钮”诱导 CBO 吐出不同的合法候选，再结合贝叶斯优化、LLM 推理和历史反馈，用更少实跑锁定好计划。同期 SIGMOD 2026 的 [GenJoin](https://arxiv.org/abs/2411.04525) 则尝试用条件生成模型输出子计划 Hint 来收缩搜索空间。

读这类离线或反馈式规划工作时，看到“无需专门预训练（Training-free）”，很容易误以为它是免费的。实际上，每次拉起数据库试跑候选计划、每次调大模型推理、包括踩中烂计划跑超时的等待，全都是实打实的账单。一套反馈优化方案能不能在生产环境立住，逃不过下面这条朴素的回本不等式：

$$\text{未来重复执行次数} \times \text{单次省下的时间} > \text{候选试跑开销} + \text{模型推理开销} + \text{数据漂移后的重验成本}$$

账算到这里，适用边界自然就浮出来了：它天然适合定时报表和高频参数化查询模板，放到跑一次就扔的即席查询（Ad-hoc Query）上则根本划不来。

可一旦走进高频参数化查询，又会撞上第二个麻烦：候选计划池本身是活的。早期参数化查询优化（PQO）常把问题当成固定分类任务，输入绑定参数，从已知的 `K` 个计划里挑一个。但线上跑久了，DBA 或反馈回路往缓存里塞进了第 `K + 1` 个新计划，固定分类头就懵了。SIGMOD 2026 的 [APQO](https://doi.org/10.1145/3769761)（这里依据出版方摘要定位其问题域）正是瞄着这个痛点。它把“查询参数特征”和“计划自身的结构表示”联合编码，再配合离线预训练与轻量在线校准，去适配动态增减的计划缓存。

以后评审任何“AI 赋能优化器”的方案，不妨顺着四个独立环节逐个追问：好计划进得了候选集吗？打分器扛得住参数倾斜吗？攒够反馈样本要烧多少机器？表结构或数据分布变了之后，昨天的冠军计划怎么体面退场？四环里断了任何一环，预测准确率再高也很难真落地。

---

## 三、存储与日志引擎：卸载与限流，往往只是把债挪了地方

存算分离和云原生存储已经是现代数据库的标配。不过硬件解耦之后，团队很容易产生一种幻觉：“把最吃 CPU 的那一段挪到远端，系统吞吐就该原地起飞了。”今年几篇系统顶会论文正好给这种乐观泼了盆冷水。

### 3.1 O3-LSM 与 HATS：写路径的木桶效应与后台压实的“高利贷”

在基于 LSM-Tree 的存算分离引擎里，常规做法是把最吃 CPU 和 I/O 的后台压实（Compaction，也就是把多层散落文件归并去重）卸载到远端节点。但 SIGMOD 2026 的 [O3-LSM](https://cs.purdue.edu/homes/csjgwang/pubs/SIGMOD26_O3LSM.pdf) 指出，Compaction 挪走之后，计算节点本地的 MemTable 写入、刷盘（Flush）以及跨网协调立刻顶上来成了新短板。于是 O3-LSM 干脆把 MemTable、Flush 和 Compaction 三层一起纳入卸载视野，按 Key 范围切分分片来释放并行度，再配套补上读委托和缓存机制。借鉴这类方案前，最好先问清持久性确认（ACK）边界：客户端收到“写入成功”那一刻，数据究竟落在远端易失内存还是持久存储上？网络一抖，反压（Backpressure）怎么传回前台？

如果说 O3-LSM 面对的是空间上的瓶颈转移，FAST 2026 的 [HATS](https://www.usenix.org/system/files/fast26-ren.pdf) 面对的就是时间上的债务转移。

管过 Cassandra 或 RocksDB 集群的工程师多半见过这幕：白天业务高峰怕 Compaction 抢磁盘带宽影响读 P99，于是手动把后台压实限速。头两个小时曲线确实好看了，可底层 SSTable 层级和重叠文件越攒越多，一次点查被迫扫十几个文件，读放大（Read Amplification）反过来把傍晚的尾延迟拖垮。上午省下来的后台 I/O，全成了晚上连本带利要还的高利贷。

HATS 的巧思在于把“前台读请求路由给哪个副本”和“后台每个节点以多大速率做 Compaction”拧进同一个调度闭环：正忙着还压实债的节点少接点读流量，腾出手的副本趁机加速消纳积压。这也顺手给存储评测立了条规矩：别只截前 10 分钟的 P99 延迟报喜，必须把前台延迟、后台资源占用、未合并文件积压量和读放大系数四条曲线画在同一张图里。只有积压不发散的低延迟，才算真稳住了。

### 3.2 LogDrive 与 Mantle：拆开捆绑职责，别为不需要的语义付云账单

放到云基础设施上看，省钱的门道常常在于把过去绑在一起的两件事拆开：

- **把“字节不丢”和“全局定序”拆开**：OSDI 2026 的 [LogDrive](https://www.usenix.org/system/files/osdi26-vickers.pdf)（落用于 Confluent 元数据底座）没有拿一个沉重的单体分布式日志包揽全部职责。底层 `LogDrive` 专心组合廉价云存储做高吞吐持久性（Durability），上层再叠一层 `AtomicLog` 管全局严格定序，最后拼出复制状态机 `Conflux`。看这类云上日志设计时要留心账单结构：对象存储每 GB 存量便宜，可高频小请求的 PUT/GET API 计费往往贵得吓人，攒批（Batching）策略才是控制总成本的命门。
- **把“权威元数据存储”和“目录树快路径”拆开**：在对象存储上模拟分层文件系统（比如 `rename` 一个挂着十万文件的目录），最怕每次路径解析都跑去分布式 KV 里做几轮事务。SOSP 2025 的 [Mantle](https://madsys.cs.tsinghua.edu.cn/publication/mantle-efficient-hierarchical-metadata-management-for-cloud-object-storage-services/SOSP25-Li.pdf) 把分片化的权威存储 `TafDB` 和每个命名空间轻量的内存目录索引 `IndexNode` 拆开，让高频目录遍历走紧凑快路径。至于故障切换与跨目录 `rename` 的精确一致性恢复细节，还需要对照完整协议章节再细看。

---

## 四、增量维护与数据布局：局部贪心为什么会害惨全局？

走到现代湖仓架构里，表不再是写完就冻住的冷归档。上面常挂着一串层层派生的物化视图（Materialized View，MV），底下则是不断追加和重排的微分区（Micro-partitions）。一旦进入这种持续演进的场景，只顾眼前一步省钱的贪心决策就会频频吃亏。

### 4.1 Enzyme 与 Semirings：上游图省事全量重算，下游可能跟着陪葬

拿一条两级物化视图链路算笔小账：`基表 → 视图 V1 → 视图 V2`。今天基表来了大批更新，优化器单独给 `V1` 算账：做增量维护（IVM）要翻历史状态，成本是 10；干脆推倒全量重算只要 8。按单节点贪心，选全量重算似乎天经地义。

可麻烦出在下游。`V1` 整表重写之后，细粒度的变更集（Delta）没了，依赖它的 `V2` 被迫把整张表规模的输入重新咽一遍，刷新成本直接涨到 20，整条链路总账变成 8 + 20 = 28。反过来，如果上游多花一点力气走增量刷新（成本 10），吐给下游的只是很小的真实净变更，`V2` 花 3 就能收工，总账只有 10 + 3 = 13。

SIGMOD 2026 工业界论文 [Enzyme](https://arxiv.org/html/2603.27775v2) 正是把这个线上痛点摆了出来。在数据工程的物化视图有向无环图（DAG）里，上游怎么刷新，直接决定了下游吃进去什么输入。因此成本估算得沿着整张依赖图全局寻优，再靠历史执行反馈持续校准（论文在 TPC-DI 的 8 个典型场景中选对了 7 个）。这也顺带提了个醒：评估增量维护千万别只看“本次变更只有 1000 行”。如果这 1000 行夹着大量删除，或者正好撞上大表高扇出 Join 的热点键，增量翻查历史状态的开销照样可能反超全量扫描。

再往理论深处迈一步，预印本 [《The Role of Semirings in Incremental View Maintenance》](https://arxiv.org/abs/2606.07795v2) 从代数角度点破了一个常被忽略的前提。同样叫“增量维护”，底层到底在维护集合存在性（有还是没有）、多重集计数（出现了几次），还是完整的数据血缘注释（Provenance）？这三者对应着不同的半环（Semiring）代数结构。在集合语义下幂等的操作，换到计数语义下就得精确追踪每一行的重数，算法复杂度边界也会跟着改变。

### 4.2 WAIR 与 AutoLiquid：别为了“强迫症式的整齐”去重写根本没人查的文件

除了物化视图，湖仓后台另一项烧钱的家务活是数据重聚簇（Reclustering / Compaction）。数据流式写进去之后，不同微分区（比如 Parquet 文件）的最小/最大值区间会叠在一起，导致查询时的 Min/Max 范围过滤失效。可如果为了“把全表按时间列排得整整齐齐”而把所有重叠文件全重写一遍，计算账单会非常肉疼。

SIGMOD 2026 的 [WAIR（Workload-Aware Incremental Reclustering）](https://arxiv.org/html/2602.23289v2) 算了一笔很精明的账。假设线上高频查询的过滤区间集中在 `[40, 60]`，看看表里四个微分区各自是什么处境：

| 微分区值域范围 | 与高频查询 `[40, 60]` 的关系 | 值不值得花钱重排？ |
| --- | --- | --- |
| `[0, 30]` | 完全在外部（Min/Max 直接跳过） | 不值得（反正本来就不读） |
| `[25, 55]` | 跨左边界相交（含大量陪读废数据） | **最值得优先拆开重排** |
| `[50, 80]` | 跨右边界相交（含大量陪读废数据） | **最值得优先拆开重排** |
| `[42, 58]` | 完全落在查询内部（读出来全是干货） | 不值得（重排了也省不下扫描量） |

一眼看过去就明白了：文件排得整不整齐本身不值一分钱，未来查询因此少扫了多少字节才是真金白银。完全落在热区外面的文件和完全落在里面的文件，不管内部多乱，对 `[40, 60]` 这类查询几乎没有多余的陪读；真正让系统白扫冤枉数据的，恰恰是卡在查询边界上“半截有用、半截陪葬”的跨界文件。

把上层的 `Enzyme` 和底层的 `WAIR` 放进同一张数据流图里，能看到两者都在拿全局账单拦住局部盲动。前者沿着物化视图 DAG 按需选增量或重算，挡住下游级联放大；后者只挑跨热区边界的重叠微分区动手术，把重写预算花在刀刃上。

![增量维护与数据布局全局账单：Enzyme 视图图寻优与 WAIR 按需局部重排](/images/diagrams/dbres-mv-refresh-and-wair.svg)

把 Databricks 发在 VLDB 2026 工业界的 [AutoLiquid](https://www.vldb.org/pvldb/vol19/p4023-liang.pdf) 摆到旁边对照，两者的分工就很清楚了。AutoLiquid 盯着历史负载做抽样，决定“表应该按哪些列（Clustering Keys）来排”。WAIR 则在定好方向之后精打细算，决定“每次只挑哪几个跨界文件重排、分几步赚回重写成本”。当然，它们共有一块软肋：都在赌明天的查询分布跟昨天差不多。业务查询风向一变，按旧热点排出来的布局就可能白忙一场。

---

## 五、一张总账单：读新论文时该盯住的四个死角

把上面十几篇工作摆到一块，其实都在改写我们对数据库成本（Cost）的算法。过去习惯只盯单次查询的算子耗时，现在则必须在单次执行全链路和长周期系统债两个维度上同时记账：

```text
单次查询的真实账单 = 读取解码与跨设备搬运 + 算子计算 + 中间表示维护/展开 + 未覆盖回退开销
长周期运行的系统账单 = 前台查询总耗时 + 候选计划探索与校准费 + 后台压实/重排开销 + 下游视图级联放大
```

以后无论在组会读顶会论文，还是评审自家内核的新优化，顺着下面四句话追问一遍，往往就能穿透漂亮的加速比曲线：它在什么数据分布下会倒贴钱？退回常规路径的保底开销多大？攒出来的历史经验多久失效？时间拉长到一周后，后台积压稳得住吗？把几条演进方向按这把尺子排开，边界一目了然：

| 演进方向 | 代表工作 | 新增的调度自由度 | 最核心的隐性账单 | 什么场景下反而亏钱 |
| --- | --- | --- | --- | --- |
| **紧凑表示与分片计划** | FFX、SplitJoin | 压缩笛卡尔中间块；按倾斜度分片换连接顺序 | 树状向量维护、度数统计与分片调度 | 主外键均匀关联、无多对多膨胀，或下游立刻全量展开 |
| **异构硬件加速** | Sirius | 借 Substrait 复用 SQL 前端，对接 GPU 算子库 | PCIe 搬运、显存溢出回退、CPU/GPU 横跳 | 算子覆盖率不足引发频繁回退，或高并发显存争用 |
| **反馈与参数化优化** | OBELISK、APQO | 用旋钮诱导 CBO 探索候选；动态适配新增计划池 | 候选实跑试错费、在线校准与旧计划淘汰 | 只跑一次的即席查询，或表结构与数据分布剧烈漂移 |
| **存算分离与联合限流** | O3-LSM、HATS | 三层写路径全卸载；前台路由与后台压实联动 | 跨网持久性确认延迟、压实积压引发的读放大 | 网络带宽受限环境，或只顾压低眼前延迟导致积压雪崩 |
| **云上日志与目录解耦** | LogDrive、Mantle | 持久层与定序层分离；权威存储与内存目录树分离 | 云存储高频 API 请求费、故障恢复与重命名协议 | 小请求未做攒批导致 API 账单失控，或元数据强一致写密集 |
| **全局视图与按需重排** | Enzyme、WAIR、AutoLiquid | 沿依赖图全局选刷新策略；只重排跨查询边界文件 | 历史状态查找、文件重写 I/O 与负载预测偏差 | 单层简单视图，或查询过滤范围随机游走、毫无历史规律 |

如果想把手头这些思路变成可验证的小实验，可以按由易到难排个顺序。先在本地 DuckDB 上拿倾斜数据对比 SplitJoin 与 FFX 对中间行数和峰值内存的压制效果。接着搭一个两层物化视图 DAG，验一遍 Enzyme 里“上游全量 vs 增量”的级联账单。最后再去碰需要长周期观测的 OBELISK 回本线和 HATS 压实尾延迟曲线。

---

## 附录：近期开源引擎与湖仓正确性动态速记

除了上面的顶会论文，截至 2026-10-18 跟踪开源社区主干时，还有三处紧贴“语义与状态边界”的工业界动态值得顺手记下来：

1. **A.1 Apache Iceberg 单调快照时间戳（已合入主干）**：规范与实现现在要求同一分支上新 Snapshot 的 `timestamp-ms` 严格大于父快照。这样时间旅行（Time Travel）和增量消费有了单调递增的逻辑序保证，不怕机器时钟轻微回拨导致增量读漏数据。
2. **A.2 Iceberg V4 自适应元数据树（AMT）基线合仓**：AMT 相关基线 PR 已陆续合入主干（公开讨论口径 18+1），眼下处于底层实现与测试基线推进阶段，尚未正式发布启用 V4 格式。
3. **A.3 DuckDB 外部 Hash Join 落盘后的过滤丢行修复（#25702 → #25718 / #26959）**：此前外部 Hash Join 内存不足触发 Spill 分轮处理时，如果构建的 Bloom Filter 只覆盖了第一轮 Build 分区的值域，就会把后续分区原本能连上的行静默滤掉。这正好再次印证了 [Dynamic Filter 穿越 Outer Join]({{< relref "2026-08-24-dynamic-filter-outer-join.md" >}}) 里的底线：运行时过滤器的值域必须完整覆盖全部 Build 数据，任何假阴性（False Negative）都会直接酿成静默错数。
4. **持续跟踪备忘**：Spark External Lookup Join 提案、Trino Iceberg `MERGE` 隔离性边界、ClickHouse Iceberg 读路径最新提交可见性等议题还在演进，等社区定稿后再单独拆篇聊。

---

## 参考文献与检索说明

> **文献范围说明**：本文主线检索覆盖 [SIGMOD 2026](https://2026.sigmod.org/sigmod_papers.shtml)、[VLDB 2026](https://vldb.org/2026/program.html)、[OSDI 2026](https://www.usenix.org/conference/osdi26/technical-sessions)、[FAST 2026](https://www.usenix.org/conference/fast26/technical-sessions)、[CIDR 2026](https://www.cidrdb.org/cidr2026/program.html) 与 [SOSP 2025](https://sigops.org/s/conferences/sosp/2025/accepted.html) 官方目录（初稿检索截至 2026-09-19，2026-10-18 完成一轮增补核查）。其中 FFX、SplitJoin、Sirius、OBELISK、O3-LSM、HATS、LogDrive、Enzyme、WAIR 对照了论文正文与实验设计；APQO、Mantle、AutoLiquid、Semirings 分别依据出版方摘要、架构章节或预印本定理陈述整理问题边界，文中未运行各论文复现实验包（Artifact）。

1. FFX — *Factorized and Vectorized Execution: Optimizing Analytical and Semantic Queries over Relations*. [SIGMOD 2026](https://doi.org/10.1145/3802055) ([PDF](https://amine.io/papers/2026-sigmod-ffx.pdf)).
2. SplitJoin — *One Join Order Does Not Fit All: Reducing Intermediate Results with Per-Split Query Plans*. [VLDB 2026](https://arxiv.org/abs/2510.25684).
3. Sirius — *Rethinking Analytical Processing in the GPU Era*. [CIDR 2026](https://www.cidrdb.org/cidr2026/papers/p12-yogatama.pdf).
4. OBELISK — *Efficient Offline Query Planning with Bayesian Optimization-Informed Language Model Reasoning*. [PVLDB 19(7), 2026](https://www.vldb.org/pvldb/vol19/p1674-pan.pdf).
5. APQO — *An Adaptive Framework for Parametric Query Optimization*. [PACMMOD 3(6) / SIGMOD 2026](https://doi.org/10.1145/3769761).
6. O3-LSM — *Maximizing Disaggregated LSM Write Performance via Three-Layer Offloading*. [SIGMOD 2026](https://doi.org/10.1145/3802093) ([PDF](https://cs.purdue.edu/homes/csjgwang/pubs/SIGMOD26_O3LSM.pdf)).
7. HATS — *Holistic and Automated Task Scheduling for Distributed LSM-tree-based Storage*. [FAST 2026](https://www.usenix.org/system/files/fast26-ren.pdf).
8. LogDrive — *The LogDrive: Composable Durability for Cloud-Based Shared Logs*. [OSDI 2026](https://www.usenix.org/system/files/osdi26-vickers.pdf).
9. Mantle — *Efficient Hierarchical Metadata Management for Cloud Object Storage Services*. [SOSP 2025](https://doi.org/10.1145/3731569.3764824).
10. Enzyme — *Incremental View Maintenance for Data Engineering*. [SIGMOD 2026 Industry](https://arxiv.org/abs/2603.27775).
11. WAIR — *Workload-Aware Incremental Reclustering in Cloud Data Warehouses*. [SIGMOD 2026](https://doi.org/10.1145/3802127) ([HTML](https://arxiv.org/html/2602.23289v2)).
12. AutoLiquid — *Autonomic Data Layout Optimization for the Databricks Lakehouse*. [VLDB 2026 Industry](https://www.vldb.org/pvldb/vol19/p4023-liang.pdf).
13. Semirings IVM — *The Role of Semirings in Incremental View Maintenance*. [arXiv:2606.07795v2](https://arxiv.org/abs/2606.07795v2) (2026-09-12).
14. 对照文献 — Lehner & Neumann, *The Data World Is Not Flat: Efficient Factorized Execution for Relational Systems* ([PVLDB 19(11), 2026](https://www.vldb.org/pvldb/vol19/p3006-lehner.pdf))；*GenJoin: Conditional Generative Plan-to-Plan Query Optimizer that Learns from Subplan Hints* ([arXiv:2411.04525](https://arxiv.org/abs/2411.04525), SIGMOD 2026)；*Porting Balsa to DuckDB* ([AIDB@VLDB 2026 Workshop](https://vldb.org/2026/Workshops/VLDB-Workshops-2026/AIDB/aidb26_9.pdf)).
