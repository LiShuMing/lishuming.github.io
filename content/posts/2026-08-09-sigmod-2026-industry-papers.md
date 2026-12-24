---
title: "论文｜SIGMOD 2026 工业界论文：29 篇系统取舍全景"
slug: "sigmod-2026-industry-papers"
date: 2026-08-09T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
tags:
  - SIGMOD
  - 数据库
  - 论文精读
description: "SIGMOD 2026 工业界 29 篇论文全景阅读笔记：从云原生分层存储、分布式 OLTP、AISQL 与学习型优化器，到弹性 Shuffle、并行共识与 Code-to-SQL 可观测闭环，拆解生产约束下的真实系统取舍。"
draft: false
toc: true
math: true
---

> 本系列第 2/3 篇 · 论文雷达 · [上一篇]({{< relref "2026-09-19-database-research-frontiers.md" >}}) · [下一篇]({{< relref "2026-08-23-database-paper-reading-notes.md" >}})

2026 年 5 月 31 日至 6 月 5 日，[SIGMOD 2026](https://2026.sigmod.org/) 在印度班加罗尔（Bengaluru）举行。每年刷顶会论文目录时，我都习惯先把工业界赛道（Industry Track）单独拎出来通读一遍。学术论文擅长在受控前提下把单个算子或算法推向极致，工业界论文更有意思的地方，在于它绕不开真实生产里的“开销守恒”。

一旦动手改造线上系统，省下来的代价往往不会凭空消失，只是换了个地方冒出来。把热冷数据拆到多层存储后，磁盘账单降了，远端读页的延迟会顶上来。把单机事务拆成多机分片后，吞吐上限打开了，跨节点的协调成本也跟着涨起来。把大模型塞进 SQL 算子后，非结构化分析变得顺手，可单次调用的推理费用很快就会盖过传统磁盘 I/O。读这些论文时，我最关心的是两个问题：被挪走的开销究竟落到了哪条链路？工程团队又靠什么兜住慢查询尾延迟（也就是最慢那 1% 请求的耗时，Tail Latency）和云账单？

今年 Industry Track 共录用 29 篇论文。海外团队覆盖 AWS、Microsoft、Google、Snowflake、Databricks、Oracle、IBM、Adobe、Dynatrace 与 Neo4j。国内也有阿里巴巴、字节跳动、腾讯和美团等一线工程部门入选。如果按公司名字挨个看，很容易散成一份流水账。我试着把这 29 篇工作顺着现代数据平台的数据流与控制流摆进同一张系统图，发现它们刚好落在了七个彼此咬合的演化界面上。

![SIGMOD 2026 工业界 29 篇论文系统版图：生产级数据栈的七大演进界面](/images/diagrams/aug-dbpaper-sigmod2026-landscape.svg)

| **主题方向** | **篇数** | **代表系统与论文** | **核心工程矛盾** |
|---|---:|---|---|
| 1. 云原生数据库、分层存储与扩展 OLTP | 7 | CloudJump III、Aurora Limitless、Hyperscale、TDSQL-Boundless、Bigtable 20 年 | 打破单机容量与单写者上限后，如何压住远端页延迟、租约风暴与跨分片提交代价 |
| 2. 查询引擎、云数仓、硬件加速与 AISQL | 6 | LOAM、Cortex AISQL、ByteHouse、Enzyme、Fabric Bitmap / CoddSpeed | 在缺统计、多租户抖动与昂贵 LLM 推理约束下，守住计划稳定性与增量刷新总账 |
| 3. 推荐特征计算、训推存储与弹性 Shuffle | 3 | TokaDB、NebulaSQL、FuxiShuffle | 弥合离线大吞吐训练与在线低延迟特征服务裂痕，让中间数据交换具备细粒度容错 |
| 4. 一体化图引擎、并行共识与受监管账本 | 4 | Poseidon、G2+D、RIOT、Fabric-X | 兼顾图遍历局部性与并发更新，打破单 Leader 全序复制对无冲突事务的串行束缚 |
| 5. 分布式向量检索、企业 AI 助手与交互评测 | 3 | LindormVector、Adobe Enterprise AI、ConDABench | 把向量检索融入多模过滤与权限治理，评估多轮模糊意图下的真实分析能力 |
| 6. Code-to-SQL 归因、AIOps 诊断与迁移 | 3 | SQLens、美团根因 SQL 排序、JSON-to-Duality 迁移 | 穿透 ORM 抽象找回代码与慢 SQL 的因果链，在全实例资源争用中定位真凶 |
| 7. 解耦内存缓存、接入池化与时序压缩 | 3 | LakeMem、CLAPS、Dynatrace 浮点压缩 | 区分共享基表与私有中间态语义，用负载感知池化与轻量无损压缩削减冗余水位 |

接下来，我就顺着这七条生产主线，逐组梳理每篇论文的下载入口、核心机制和阅读切入点。

---

## 一、云原生数据库、分层存储与横向扩展 OLTP

先从最直接的数据库扩容动作说起。单机磁盘装不下，最自然的做法是挂更便宜的远程存储；单机写不动，就按哈希把数据拆成多个分片。这套拆分在白板上很干净，真搬到线上，三个隐性代价会立刻冒出来。

第一，操作系统块层只看得到冷冰冰的 8KB 数据页，根本不知道哪一页是每次点查必经的索引节点，哪一页只是刚被全表扫描带过一遍的冷数据。第二，单台机器承载上百万个共识分片时，为了不让每次读都找多数派确认，主副本得定期续签租约（Leader Lease）。光是续租心跳，就可能先占满 CPU。第三，一旦跨分片事务挂上中心协调器来统一判提交，这个中心节点自己就会变成新的单点瓶颈。这一组 7 篇论文，看的正是各大厂拆完之后如何收拾这些副作用。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 1 | **ByteGraph-Dione: An Adaptive Dual-Format Graph Engine with Hotspot Awareness and Transaction Efficiency for Production-Scale Workloads** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803073) / [ACM DOI](https://dl.acm.org/doi/10.1145/3788853.3803073) | 字节跳动面向超大规模生产负载的双格式（Dual-Format）图引擎：针对紧凑邻接数组读快写难与动态结构写快读差的经典矛盾，引入热点感知的双格式自适应存储以兼顾遍历效率与事务更新。（仅公开摘要） |
| 9 | **Scalable Leader Leases For Multi Consensus Groups in CockroachDB** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803081) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803081) | CockroachDB 解决单节点承载海量 Multi-Raft Range 时的 Leader Lease 续租与迁移风暴，在避免每次读都走 Quorum 的同时严守故障切换期的防陈旧读安全边界。（仅公开摘要） |
| 11 | **Scalable and Resilient Storage Tier for Azure SQL Hyperscale** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803083) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803083) | 微软系统复盘 Azure SQL Hyperscale 存储底座（独立 Log Service + 弹性分片 Page Server + 远端持久存储）在超大规模生产下的补页尾延迟控制、副本追赶与局部失联韧性。（仅公开摘要） |
| 12 | **CloudJump III: Optimizing Cloud Databases for Tiered Storage** | [作者版 PDF](https://desert0616.github.io/pdf/CloudjumpIII.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803084) | 阿里云 CloudJump 第三代架构：核心突破在于把冷热分层从语义盲目的块设备层上提到 **Buffer Manager 内核**，在页面淘汰（Eviction）与刷盘（Flush）时综合页类型（B+ 树内节点 vs 叶页）、页龄、表身份与快照语义，在本地 NVMe、远程块存储与对象存储间动态调度，兼顾低存储成本与近本地 SSD 吞吐。 |
| 18 | **Aurora PostgreSQL Limitless Database: Building a Highly Scalable OLTP Database** | [作者版 PDF](https://software.imdea.org/~gotsman/papers/limitless-sigmod26.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803089) | AWS Aurora PostgreSQL 横向扩展架构：通过无状态 Router Fleet + 挂载 Aurora 共享存储的 Shard Fleet 打破单 Writer 上限，借 Amazon Time Sync 有界时钟实现标量时间戳 MVCC，并由参与分片自举 Lead-Shard 非阻塞 2PC 消除全局中心事务管理器瓶颈。 |
| 19 | **TDSQL-Boundless: A Distributed Database System for Large-scale Heterogeneous Multi-Table Workloads** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803090) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803090) | 腾讯 TDSQL 面向真实企业异构多表混合负载（高频短事务、跨多表复杂关联与热点倾斜并存）的分布式架构实践，重点围绕分片共置路由、跨分片事务与多表查询下推展开。（仅公开摘要） |
| 24 | **Twenty Years of Bigtable** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803095) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803095) | Google Bigtable 二十年工业演进复盘：在保持上层宽表接口契约二十年不变的前提下，顺应闪存与高速网络代际更替持续重构元数据管理、Compaction 调度、跨地域复制与多租户隔离。（仅公开摘要） |

---

## 二、查询引擎、云数仓、硬件加速与 AISQL

把数据存稳、扩开之后，账单的另一大头很快就会挪到分析查询引擎身上。在传统列存数仓里，单核向量化扫描能榨出来的红利已经差不多见顶，如今真正烧钱的地方正在往两头偏移。

一头是计划与维护开销。线上很多表缺少新鲜的列统计信息，多租户共享集群又时刻在抖动，优化器一不小心选错 Join 顺序，查询耗时就会成倍放大。另一边，大批定时 ETL 管道每天把整张底表推倒重算，也烧掉了成倍算力。另一头则是异构算子的代价。一旦把 GPU 等硬件加速器或者大模型推理原语直接嵌进 SQL，PCIe 数据搬运税和按 Token 计费的推理账单，随时可能把原本省下来的那点 CPU 时间吃干抹净。

| **#** | **Paper** | **下载链接** | **主要内容与核心看点** |
|---:|---|---|---|
| 2 | **Learned Query Optimizer in Alibaba MaxCompute: Challenges, Analysis, and Solutions** | [arXiv PDF](https://arxiv.org/pdf/2602.07336) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803074) | 强烈推荐查询优化器工程师精读的阿里巴巴 MaxCompute 学习型优化器 **LOAM**。论文坦诚摊开了学术界 LQO 在超大规模共享数仓落地的四堵墙：五千台规模资源池动态波动导致同计划耗时方差极大、海量表缺失新鲜统计信息、线上绝不允许为攒训练样本而试跑高危烂计划、十万级 Project 收益分化悬殊。LOAM 用不依赖显式直方图的算子语义编码、Stage 运行环境建模、梯度反转领域自适应（免在线试跑评估候选）以及事前 Project ROI 筛选器打通了生产闭环，在高潜项目回放中最高节省约 30% CPU 开销。 |
| 3 | **Bitmap Filtering in the Fabric Data Warehouse** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803075) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803075) | 微软 Fabric 云数仓中的位图运行时过滤（Bitmap Filtering）工程化剖析。原理上看，在 Join 的 Build 侧构造紧凑位图并尽早下推到 Probe 侧列存扫描，是削减网络 Shuffle 与无效解压的利器；但在分布式 MPP 引擎里，魔鬼全在细节：优化器怎样预判过滤率以防“构造与广播位图的开销倒挂”？位图如何跨交换算子低延迟汇聚并与 SIMD 向量化扫描无缝啮合？这篇给出了完整的工业界实现拆解。 |
| 5 | **CoddSpeed: Hardware Accelerated Query Processing in Microsoft Fabric** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803077) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803077) | 微软 Fabric 的硬件加速查询执行系统。在生产多租户云数仓里引入异构硬件加速，最怕掉进“单算子跑分飞快、端到端查询更慢”的陷阱。阅读重点在于系统层面的四道护栏：优化器代价模型如何计入 Host–Device 内存搬运税、哪些算子与数据类型允许部分卸载、显存或加速器饱和时如何无感回退（Fallback）到常规 CPU 路径，以及多租户共享硬件时的配额隔离。 |
| 8 | **ByteHouse: ByteDance’s Cloud-Native Data Warehouse for Real-Time Multimodal Data Analytics** | [arXiv PDF](https://arxiv.org/pdf/2602.08226) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803080) | 字节跳动云原生实时多模态数仓 **ByteHouse** 全景架构。面对结构化标量、高维向量与多模态检索日益频繁的同查询混跑需求，ByteHouse 构建了统一表引擎与物理一致布局，底层配有集群级 SSD 缓存 **CrossCache** 与虚拟文件系统 **NexusFS**，执行层打通批处理与增量计算模式，针对分层向量索引定制了运行时过滤（Runtime Filtering），并在优化器侧融合历史执行轨迹与 AI 辅助计划选择。 |
| 22 | **Cortex AISQL: A Production SQL Engine for Unstructured Data** | [arXiv PDF](https://arxiv.org/pdf/2511.07663) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803093) | Snowflake 生产级语义 SQL 引擎 **Cortex AISQL**，今年最值得细读的 AI + DB 系统论文之一。一旦把 LLM 过滤、提取和关联提升为原生 SQL 算子，传统优化器“I/O 最贵、表达式求值近乎免费”的假设就不再成立：一次大模型调用比普通谓词贵出好几个数量级，且选择率在编译期完全未知。论文祭出三招破局：把 Token/推理成本纳入一等优化目标、用**自适应模型级联（Adaptive Model Cascades）**让廉价小模型先筛掉绝大多数确定样本、再通过**语义连接改写（Semantic Join Rewriting）**把原本 \(O(|L|\times|R|)\) 的两表逐对提示词调用转化为多类分类映射，在对应实验场景下取得了 2–8×、2–6× 乃至 15–70× 的显著提速。 |
| 27 | **Enzyme: Incremental View Maintenance With Spark Declarative Pipelines** | [arXiv PDF](https://arxiv.org/pdf/2603.27775) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803098) | Databricks 声明式数据管道背后的增量视图维护（IVM）引擎 **Enzyme**。企业数仓里大量 T+1 或小时级 ETL 管道每天都在把整张底表重算一遍，而手写增量合并逻辑又极易在复杂窗口、外连接或非单调聚合上写出错数 Bug。Enzyme 把物化视图刷新变成一个**基于代价的全局规划问题**：自动分析算子可增量性，在行级 Delta 合并、分区级局部重算与退回全量刷新之间算清总账，并沿管道 DAG 协同上下游策略。 |

---

## 三、推荐特征计算、训推存储与弹性 Shuffle

如果说通用数仓还在跟计划选择和昂贵算子较劲，大规模推荐和机器学习基础设施面对的则是另一笔隐性账：数据管道被生生劈成了两半。

最常见的一处割裂发生在训练与推理之间。离线训练需要高带宽顺序扫完海量历史样本，在线推理（Serving）却要在几毫秒内点查出某个用户的最新特征与 Embedding。为了同时伺候这两种访问模式，团队往往被迫维护两套存储和两套加工代码，不仅存储成本翻倍，还经常冒出线上线下特征口径对不上的事故（也就是常说的特征穿越）。

另一处痛点藏在分布式作业的中间数据交换（Shuffle）里。成千上万个上游任务把中间结果切碎写盘、再由下游拉走，一旦碰上密集的小块随机 I/O 或者单台机器宕机，往往会引发整批上游连环重算。下面这 3 篇论文，就在尝试把这两处裂痕缝上。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 6 | **TokaDB: A Unified Storage Engine for Training-Serving Data Management in Large Recommendation Models** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803078) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803078) | 字节跳动与华中科技大学提出的推荐大模型训推一体存储引擎 **TokaDB**：在一套引擎内同时承接离线高吞吐快照训练读与在线低延迟高频特征读写，缓解双套存储成本与特征不一致问题。（仅公开摘要） |
| 7 | **NebulaSQL: A Large-scale Feature Computation System for Online Recommendation** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803079) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803079) | 阿里巴巴面向在线推荐的大规模特征计算系统 **NebulaSQL**：用类 SQL 声明式编译框架统一离线与在线特征逻辑（滑动窗口、序列交叉与自定义算子），满足在线毫秒级 SLA。（仅公开摘要） |
| 14 | **FuxiShuffle: An Adaptive and Resilient Shuffle Service for Distributed Data Processing on Alibaba Cloud** | [arXiv PDF](https://arxiv.org/pdf/2602.22580) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803085) | 阿里云 MaxCompute/Fuxi 生产级远程 Shuffle 服务 **FuxiShuffle**：基于实时遥测在内存与盘古磁盘间动态切换，用 **Progressive Scheduling** 在上游越过阈值时提前拉起下游边产边读，按重建代价按需挂载双副本，并借版本与校验和实现**不丢弃下游已读进度的增量故障恢复**。 |

---

## 四、一体化图引擎、并行共识与受监管账本

把视线从批流管道再往下挪一层，会碰到两类更硬的并发与访问极限。这一组的 4 篇论文，分别落在图引擎和分布式共识账本上，表面看属于两个不相干的子领域，其实都在跟传统通用结构的扩展天花板较劲。

在图计算和图挖掘里，数据不像关系表那样可以规整地按列扫过去。顺着边跳几步找多跳路径或子图模式时，内存访问满是不规则的指针跳转，中间候选状态也会按组合规模迅速膨胀。而在共识和账本系统里，瓶颈长在另一处：传统 Paxos 或 Raft 习惯让单个主节点（Leader）给所有日志排成一条全局单队。哪怕两条事务改的是毫无干系的两行记录，也得先排在同一个队列里等主节点挨个盖章，并发吞吐自然就卡死了。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 4 | **Poseidon: A OneGraph Engine** | [作者版 PDF](https://olafhartig.de/files/BebeeEtAl_SIGMOD2026_CameraReadyVersion.pdf) / [arXiv PDF](https://arxiv.org/pdf/2510.11166) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803076) | AWS Neptune Analytics 核心图引擎 **Poseidon**：扩展 openCypher 打通属性图（LPG）与 RDF 互操作（OneGraph），在内核层以**无锁邻接表、简洁二级索引（Succinct Indices）、分区堆内存与逻辑日志**统一支撑事务更新、路径查询与全图分析。 |
| 15 | **G2+D: A High Performance Distributed Graph Mining System** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803086) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803086) | 字节跳动面向风控、反欺诈与社区发现的高性能分布式图挖掘系统，应对高阶子图模式枚举中的组合状态爆炸与超级节点倾斜挑战。（仅公开摘要） |
| 21 | **Fabric-X: Scaling Hyperledger Fabric for Asset Exchange** | [IACR ePrint](https://eprint.iacr.org/2023/1717) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803092) | IBM Research 针对受监管金融资产交换重构的 **Fabric-X**：解耦背书、排序与并行状态验证流水线，在突破传统账本串行校验瓶颈的同时守住防双花可串行化与合规边界。 |
| 23 | **RIOT: Replicated Independently-Ordered Transactions** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803094?download=true) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803094) | Neo4j、NVIDIA 与 UC Berkeley 联合提出的去中心化事务复制协议 **RIOT**：改在 DAG 日志条目上协调，让互不冲突的事务绕开单 Leader 全局槽位独立定序并并行提交，同时保持可串行化等价。 |

---

## 五、分布式向量检索、企业 AI 助手与交互评测

聊完底层存储与共识，再把镜头拉近到离终端业务最近的 AI 检索和交互层。前几年大家比拼向量数据库，多半是在纯内存、静态数据集上裸跑近似最近邻检索（ANN）的 QPS。

真把向量检索和大模型助手搬进企业生产环境后，那套跑分很快退到了次要位置。更决定系统能不能用下去的，是三件很琐碎却躲不开的事。第一，一边扛着实时增删改和复杂的标量条件过滤，还能不能守住召回率与成本曲线。第二，不同员工和部门看到的文档权限完全不同，检索与生成链路怎么保证不越权。第三，当业务人员抛出一句口径含糊的提问时，助手有没有能力通过多轮追问把真实意图对准。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 17 | **LindormVector: A Distributed Vector Engine on a Cloud-Native Multi-Model NoSQL Database** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803088) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803088) | 阿里云 Lindorm 云原生多模 NoSQL 上的分布式向量引擎，支撑租户/时间/BM25/向量混合过滤、实时增量更新以及向量检索与常规 KV 点查的资源隔离。（仅公开摘要） |
| 13 | **Building, Serving, and Growing a Conversational AI Assistant for Enterprise** | [作者版 PDF](https://www.sumitbhatia.net/papers/sigmod26.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3801880) | Adobe 企业对话式 AI 助手的全链路工程复盘，详述异构知识接入、文档/行级访问控制透传、线上防越权护栏以及离线/在线双轨评估反馈飞轮。 |
| 28 | **ConDABench: Interactive Evaluation of Language Models for Data Analysis** | [arXiv PDF](https://arxiv.org/pdf/2510.13835) / [Microsoft PDF](https://www.microsoft.com/en-us/research/wp-content/uploads/2026/05/3788853.3803099-1.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803099) | 微软交互式数据分析评测基准 **ConDABench**：包含 1,420 个含脏数据与口径模糊的多轮交互任务，揭示**单轮解题高分模型在长程多轮澄清与数据探索中未必更稳**。 |

---

## 六、Code-to-SQL 归因、AIOps 诊断与迁移

系统真在线上跑起来以后，另一个常让数据库内核团队感到无力的现场，出现在半夜排障的时候。监控大盘突然一片红，几百条 SQL 同时变慢，值班 DBA 首先要面对的是一团乱麻：到底哪一条 SQL 才是引发锁等待和 I/O 堆积的始作俑者，哪些只是被池鱼之殃拖慢的受害者？

就算费劲揪出了那条问题 SQL，麻烦往往还没结束。DBA 拿着脱敏后的语句模板回到业务微服务代码仓里搜索，却发现这条 SQL 早就被几层 ORM 框架动态拼接得认不出原样，半天找不到该通知哪个研发来改。这一组 3 篇论文，盯住的正是数据库运维与业务代码交界处这段常年断裂的链路。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 16 | **Learned Root-Cause SQL Prioritization and Diagnosis for Complex Database Performance Issues** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803087) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803087) | 美团与华东师范大学提出的复杂数据库性能异常根因 SQL 排序与诊断系统，在全实例锁等待与多维资源争用信号中区分“受害 SQL”与“始作俑者”。（仅公开摘要） |
| 20 | **SQLens: Continuous Code–to–SQL Visibility in the Wild** | [作者版 PDF](https://desert0616.github.io/pdf/SQLens.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803091) | 阿里巴巴 **SQLens**：不让大模型盲猜整个代码仓，而是以**静态程序分析锚定数据库调用点 → 多智能体沿控制流/数据流还原 SQL 模板 → 拿线上真实 SQL 日志反向交叉验真**，构建持续演进的 Code-to-SQL 双向归因层。 |
| 25 | **From JSON to Duality: Automated Application Migration from Document to Relational Databases** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803096) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803096) | Oracle 基于 JSON Relational Duality Views（关系—文档对偶视图）的应用自动化迁移实践，将文档数据库负载平滑迁移到底层规范化关系表同时保留上层 JSON 读写接口。（仅公开摘要） |

---

## 七、解耦内存缓存、接入池化与时序压缩

排障之外，云厂商每天还得算一笔底层的利润账。在超大规模集群里，很多浪费看起来不起眼，乘上机器规模就是惊人的开支。接入网关为了扛住突发流量峰值，平时大部分时候都在空转冗余。应用监控吐出来的时序浮点数，每秒都在吞掉 PB 级别的磁盘。湖仓分析引擎则夹在“本地 DRAM 太贵装不下”与“直接拉对象存储太慢”的夹缝里。

想把这笔冗余水位压下来，靠简单的硬件堆叠或者一刀切共享池往往行不通。关键前提在于，底层池化与缓存协议得先分清不同数据的生命周期和读写习惯，知道什么该共享、什么该隔离、什么压缩后还不拖慢解压。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 10 | **CLAPS: A Load-Aware Proxy Resource Pooling System for Reducing Resource Redundancy in Large-Scale Cloud Storage** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803082) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803082) | 字节跳动与浙江大学研发的大规模云存储 Proxy 负载感知资源池化系统 **CLAPS**：在多租户共享池中平衡削峰填谷、P99 尾延迟隔离与故障爆炸半径控制。（仅公开摘要） |
| 26 | **Analyzing and Improving Floating-Point Compression for Application Monitoring Time Series** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803097) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803097) | Dynatrace 基于真实 APM 监控流实证分析 Gorilla/Chimp 等无损浮点压缩的分布短板，并用轻量特征选择优化压缩比与解压吞吐平衡。（仅公开摘要） |
| 29 | **LakeMem: An Elastic Disaggregated-Memory Caching Layer for Analytical Processing Systems** | [作者版 PDF](https://cighao.com/papers/lakemem.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803100) | 阿里云与厦门大学研发的弹性解耦内存缓存层 **LakeMem**：区分跨节点共享只读底表块与单算子私有中间态（Hash 溢出/Shuffle），拆出服务端协调的 **SharedCache** 与客户端主导的 **PrivateCache** 双路径并动态再平衡配额，在 DuckDB + DuckLake/smallpond 内存受限场景下较 DRAM-SSD 混合缓存提速 2.0–5.9×。 |

---

## 八、四篇公开全文的机制深潜：工业界怎样把“系统税”压下去？

单看 29 篇的目录，很容易只留下一堆系统名字。我从公开全文里挑了机制最扎实的 4 篇细读了一遍。它们解决的虽是不同方向的问题，底层动作却出奇一致：把上层数据库的语义往基础设施下沉一层，换掉原本盲目通用的协调和缓存机制。

### CloudJump III：让冷热分层认得数据库页语义

如果把冷热数据分层交给操作系统块层去做，块设备只能靠最近最少使用（LRU）这类通用频次来猜哪页热。结果很常见：一条大查询刚顺序全表扫完一批冷数据叶页，把昂贵的本地 NVMe 缓存占满了。反倒是访问次数略少、但每次点查必经的 B+ 树内节点和活跃 Undo 页，被顺手踢到了对象存储里。

CloudJump III 的做法，是把页面放置决策拉回数据库内核的 Buffer Manager。在页淘汰和刷盘那一刻，引擎直接结合页类型、表身份和快照生命周期，把不同页分别导流到 NVMe、远程块盘或对象存储三层介质。用几十字节的内核元数据，就换回了一半以上的高价本地闪存空间。

### Aurora PostgreSQL Limitless：把中心协调器拆回各分片

传统分片 OLTP 数据库做跨分片事务，最头疼的是引入中心事务管理器（TM）。每笔跨分片写操作都要多绕中心节点一跳网络往返（RTT），吞吐一旦上去，这个中心节点自己又成了天花板。

Limitless 的思路是拿硬件能力和局部自举去拆掉这个中心点。它借助 Amazon Time Sync 提供的误差有界时钟，直接发放单个数字形式的**标量时间戳**来支撑分布式多版本并发控制（MVCC），省去了全局授时中心。到了写事务提交阶段，则由参与事务的分片之一直接自举担任 **Lead-Shard**，在参与分片之间跑完非阻塞两阶段提交（2PC），把原本集中的协调压力重新散回各分片里。

### Cortex AISQL：把平方级大模型连接压成线性分类

把大模型搬进 SQL 后，最直观的成本坑出在连接（Join）上。假设有一张 1 万条用户评论的表 `L`，要和 20 个故障类别的表 `R` 做语义关联 `AI_JOIN(L.text, R.desc)`。按朴素的嵌套循环逐对拼提示词，这一条查询就会触发 20 万次 LLM 调用，不管是延迟还是费用都根本没法在线上承受。

Cortex AISQL 用两步把这笔开销打回了可用区间。第一步是**语义连接改写**：引擎识别出右表是规模很小的固定维表，干脆把 20 个类别放进同一条提示词里。这样就把原本 \(O(|L|\times|R|)\) 的两表逐对判断改写成单表的多类分类，调用次数直接从 20 万次压到 1 万次。第二步再叠上**自适应模型级联**：先用便宜的小模型过一遍，把置信度很高的样本直接放行，只把拿不准的灰区样本交给旗舰大模型复核。关于这类语义算子的代价推演，也可以对照我另一篇[《SQL 与大模型融合内核设计》]({{< relref "2026-11-22-sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline.md" >}})。

### LakeMem：把共享底表和私有溢出内存分开管

解耦远端内存池听起来很美好，但分析引擎真把远端内存当成一套统一的键值存储（KV）来用时，性能往往不如预期。原因在于两类数据的性格完全不同。热 Parquet 列块需要跨计算节点共享，必须维护全局目录。而某个 Hash Join 算子内存不够时溢写出来的临时页，只归这一个算子自己读写，算子一结束就要整块扔掉。如果硬让私有溢出页也去走全局目录查找和一致性协议，等于白交了一笔元数据协调税。

LakeMem 干脆把同一块远端内存池切成了两条路径。面向算子临时中间态的是 **PrivateCache**，客户端直连、不走全局目录、算子完结后整块回收；面向热底表块的是 **SharedCache**，由服务端统一管元数据、让多节点共享复用。运行期间再按实际负载动态挪动两边的配额边界，避开了“一刀切解耦”带来的内耗。

---

## 横向收束：从 29 篇工业论文看生产系统的三笔硬账

合上这 29 篇论文的目录，把零散的细节往后退一步看，今年工业界在架构取舍上有三条脉络格外清楚。

第一，**资源越解耦，语义感知越要往底层沉**。早年聊存算分离时，大家偏爱完全隔离的分层透明：文件系统只管块，远端内存只管页，Shuffle 只管搬字节。到了 CloudJump III、LakeMem 和 FuxiShuffle 这一代，一线团队几乎异口同声地承认，对上层一无所知的通用层太贵了。分层存储需要认得数据库页类型和快照边界，远端内存需要分清共享底表和私有溢出态，Shuffle 服务需要知道上游算子是否阻塞才能决定何时提前拉起下游。解耦拆掉了硬件孤岛，而跨层递一点轻量语义提示（Hints），是目前把协调税压下去最实在的办法。

第二，**AI 进入数据栈正在分成控制面与数据面两条路**。在优化器、可观测和排障这些控制面上（比如 LOAM、ByteHouse、SQLens 和美团的根因诊断），没有哪家敢把线上稳定性直接交给黑盒模型裸奔。LOAM 靠领域自适应绕开高危的在线试跑，SQLens 先用静态分析圈出调用点再拿线上真实日志交叉验真，做的都是在给模型套上确定性护栏。到了数据执行面上（比如 Cortex AISQL），焦点则完全转向算总账：怎么靠关系代数改写和大小模型级联，把原本按行调用的天价推理压回企业付得起的账单。

第三，**新能力最后往往长进既有标准接口里，而不是另起一座孤岛**。Aurora Limitless 把分布式分片藏在标准 PostgreSQL 连接背后，Poseidon 在同一套内核里打通属性图、RDF 和事务。LindormVector 与 ByteHouse 把向量过滤做成数仓内生算子，Enzyme 则让普通 SQL 物化视图自动获得代价驱动的增量刷新。这些设计背后都是同一套用户心理：业务方永远希望少搬数据、少改接口。正如运行了二十年的 Bigtable 所证明的那样，把异构与演进的复杂性留在引擎内核自己消化，往往比造一个新概念系统更经得起时间检验。

---

## 检索与阅读说明

这篇文章整理自 [SIGMOD 2026 Industry Track](https://2026.sigmod.org/) 全部 29 篇录用论文目录，表内 `#1`–`#29` 保留了原始整理序号方便交叉检索。其中有 14 篇附带作者版或 arXiv 预印本，我都结合公开全文与实验章节提炼了核心机制。前 7 篇是 CloudJump III、Aurora Limitless、LOAM、ByteHouse、Cortex AISQL、Enzyme 与 FuxiShuffle。其余 7 篇是 Poseidon、Fabric-X、RIOT、Adobe Enterprise AI、ConDABench、SQLens 与 LakeMem。

仅公开 ACM DOI 或摘要页的条目，则依据官方元数据与对应生产场景梳理了看点和后续精读方向。文中提到的加速比和成本节省比例，均来自原论文在各自实验负载与基线下的报告值；如果准备拿来指导真实工程选型，建议回到原文核对具体的负载假设和失效边界。
