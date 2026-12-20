---
title: "SIGMOD 2026 Industry Papers"
date: 2026-08-09T00:00:00+08:00
lastmod: 2026-11-12T00:00:00+08:00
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

[SIGMOD 2026](https://2026.sigmod.org/) 于 2026 年 5 月 31 日至 6 月 5 日在印度班加罗尔（Bengaluru）举行。每年读顶会论文时，我都会把工业界赛道（Industry Track）单独拎出来通读一遍——学术论文擅长在受控假设下把单一算子或算法推向极致，而工业界论文最迷人的地方，在于它不得不摊开**生产环境里的守恒定律**：当你把存储拆成冷热多层、把单机事务拆成跨节点分片、或者把大模型塞进 SQL 算子时，被挪走的那部分开销究竟转移到了哪条链路，尾延迟（Tail Latency）和云账单靠什么兜底？

今年 Industry Track 共录用 **29 篇**论文，来自 AWS、Microsoft、Google、Snowflake、Databricks、Oracle、IBM、Adobe、Dynatrace、Neo4j，以及阿里巴巴、字节跳动、腾讯、美团等一线工程团队。如果按公司名字罗列，很容易看成一盘散沙；但只要顺着现代数据平台的数据流与控制流把它们摆进同一张系统架构图，就会发现这 29 篇工作全都围绕着七个紧耦合的演化界面展开：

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

下面按这七组生产主线逐一拆解每篇论文的下载入口、核心机制与阅读抓手。

---

## 一、云原生数据库、分层存储与横向扩展 OLTP

如果用最朴素的方式给生产数据库扩容，无非两条路：存储装不下就挂更便宜的远程盘，单机写不动就按哈希切分片。但一旦动手拆分，三个隐性代价就会立刻冒头：**操作系统块层根本不知道哪个 8KB 页马上还要被访问、上百万个共识分片光是续租心跳就能把 CPU 打满、跨分片事务一旦引入中心协调器又会变成新的单点瓶颈。** 本组 7 篇论文正是各大厂针对这些拆解副作用交出的工程答卷。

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

在分析型引擎里，单核向量化扫描的红利已经接近饱和，真正的生产账单开始向两头转移：一头是**计划与维护成本**——缺统计信息或集群资源抖动导致选错计划，或者每天全量重算 ETL 管道烧掉成倍算力；另一头是**异构算子成本**——把硬件加速器或大模型推理原语直接嵌进 SQL 后，PCIe 数据搬运和每秒几美分的 Token 账单随时可能吞掉全部优化收益。

| **#** | **Paper** | **下载链接** | **主要内容与核心看点** |
|---:|---|---|---|
| 2 | **Learned Query Optimizer in Alibaba MaxCompute: Challenges, Analysis, and Solutions** | [arXiv PDF](https://arxiv.org/pdf/2602.07336) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803074) | 强烈推荐查询优化器工程师精读的阿里巴巴 MaxCompute 学习型优化器 **LOAM**。论文坦诚摊开了学术界 LQO 在超大规模共享数仓落地的四堵墙：五千台规模资源池动态波动导致同计划耗时方差极大、海量表缺失新鲜统计信息、线上绝不允许为攒训练样本而试跑高危烂计划、十万级 Project 收益分化悬殊。LOAM 用不依赖显式直方图的算子语义编码、Stage 运行环境建模、梯度反转领域自适应（免在线试跑评估候选）以及事前 Project ROI 筛选器打通了生产闭环，在高潜项目回放中最高节省约 30% CPU 开销。 |
| 3 | **Bitmap Filtering in the Fabric Data Warehouse** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803075) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803075) | 微软 Fabric 云数仓中的位图运行时过滤（Bitmap Filtering）工程化剖析。原理上看，在 Join 的 Build 侧构造紧凑位图并尽早下推到 Probe 侧列存扫描，是削减网络 Shuffle 与无效解压的利器；但在分布式 MPP 引擎里，魔鬼全在细节：优化器怎样预判过滤率以防“构造与广播位图的开销倒挂”？位图如何跨交换算子低延迟汇聚并与 SIMD 向量化扫描无缝啮合？这篇给出了完整的工业界实现拆解。 |
| 5 | **CoddSpeed: Hardware Accelerated Query Processing in Microsoft Fabric** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803077) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803077) | 微软 Fabric 的硬件加速查询执行系统。在生产多租户云数仓里引入异构硬件加速，最怕掉进“单算子跑分飞快、端到端查询更慢”的陷阱。阅读重点在于系统层面的四道护栏：优化器代价模型如何计入 Host–Device 内存搬运税、哪些算子与数据类型允许部分卸载、显存或加速器饱和时如何无感回退（Fallback）到常规 CPU 路径，以及多租户共享硬件时的配额隔离。 |
| 8 | **ByteHouse: ByteDance’s Cloud-Native Data Warehouse for Real-Time Multimodal Data Analytics** | [arXiv PDF](https://arxiv.org/pdf/2602.08226) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803080) | 字节跳动云原生实时多模态数仓 **ByteHouse** 全景架构。面对结构化标量、高维向量与多模态检索日益频繁的同查询混跑需求，ByteHouse 构建了统一表引擎与物理一致布局，底层配有集群级 SSD 缓存 **CrossCache** 与虚拟文件系统 **NexusFS**，执行层打通批处理与增量计算模式，针对分层向量索引定制了运行时过滤（Runtime Filtering），并在优化器侧融合历史执行轨迹与 AI 辅助计划选择。 |
| 22 | **Cortex AISQL: A Production SQL Engine for Unstructured Data** | [arXiv PDF](https://arxiv.org/pdf/2511.07663) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803093) | Snowflake 生产级语义 SQL 引擎 **Cortex AISQL**，今年最值得细读的 AI + DB 系统论文之一。一旦把 LLM 过滤、提取和关联提升为原生 SQL 算子，传统优化器“I/O 最贵、表达式求值近乎免费”的假设瞬间倒塌——一次大模型调用比普通谓词贵出好几个数量级，且选择率在编译期完全未知。论文祭出三招破局：把 Token/推理成本纳入一等优化目标、用**自适应模型级联（Adaptive Model Cascades）**让廉价小模型先筛掉绝大多数确定样本、再通过**语义连接改写（Semantic Join Rewriting）**把原本 \(O(|L|\times|R|)\) 的两表逐对提示词调用转化为多类分类映射，在对应实验场景下取得了 2–8×、2–6× 乃至 15–70× 的显著提速。 |
| 27 | **Enzyme: Incremental View Maintenance With Spark Declarative Pipelines** | [arXiv PDF](https://arxiv.org/pdf/2603.27775) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803098) | Databricks 声明式数据管道背后的增量视图维护（IVM）引擎 **Enzyme**。企业数仓里大量 T+1 或小时级 ETL 管道每天都在把整张底表重算一遍，而手写增量合并逻辑又极易在复杂窗口、外连接或非单调聚合上写出错数 Bug。Enzyme 把物化视图刷新变成一个**基于代价的全局规划问题**：自动分析算子可增量性，在行级 Delta 合并、分区级局部重算与退回全量刷新之间算清总账，并沿管道 DAG 协同上下游策略。 |

---

## 三、推荐特征计算、训推存储与弹性 Shuffle

大规模推荐与机器学习基础设施长期忍受着两处高昂的“管道割裂税”：一是**训推数据割裂**——离线训练追求高带宽顺序吞吐历史样本，在线推理（Serving）追求毫秒级点查最新特征与 Embedding，维护两套存储既翻倍烧钱又常闹特征穿越/不一致；二是**Shuffle 中间态脆弱**——超大规模分布式作业卡在细碎随机 I/O 与单节点故障引发的连环重算上。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 6 | **TokaDB: A Unified Storage Engine for Training-Serving Data Management in Large Recommendation Models** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803078) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803078) | 字节跳动与华中科技大学提出的推荐大模型训推一体存储引擎 **TokaDB**：在一套引擎内同时承接离线高吞吐快照训练读与在线低延迟高频特征读写，缓解双套存储成本与特征不一致问题。（仅公开摘要） |
| 7 | **NebulaSQL: A Large-scale Feature Computation System for Online Recommendation** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803079) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803079) | 阿里巴巴面向在线推荐的大规模特征计算系统 **NebulaSQL**：用类 SQL 声明式编译框架统一离线与在线特征逻辑（滑动窗口、序列交叉与自定义算子），满足在线毫秒级 SLA。（仅公开摘要） |
| 14 | **FuxiShuffle: An Adaptive and Resilient Shuffle Service for Distributed Data Processing on Alibaba Cloud** | [arXiv PDF](https://arxiv.org/pdf/2602.22580) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803085) | 阿里云 MaxCompute/Fuxi 生产级远程 Shuffle 服务 **FuxiShuffle**：基于实时遥测在内存与盘古磁盘间动态切换，用 **Progressive Scheduling** 在上游越过阈值时提前拉起下游边产边读，按重建代价按需挂载双副本，并借版本与校验和实现**不丢弃下游已读进度的增量故障恢复**。 |

---

## 四、一体化图引擎、并行共识与受监管账本

这一组 4 篇论文分别落脚在**图计算/图挖掘**与**分布式共识/状态机复制**。看似分属两个子领域，底层搏斗的其实是两类经典的系统扩展极限：图负载挑战的是**非规则指针跳转与高阶子图枚举带来的组合中间态爆炸**；而新型共识与账本引擎挑战的则是 **Paxos/Raft 单 Leader 全序日志在无冲突并发事务面前的中心化排队瓶颈**。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 4 | **Poseidon: A OneGraph Engine** | [作者版 PDF](https://olafhartig.de/files/BebeeEtAl_SIGMOD2026_CameraReadyVersion.pdf) / [arXiv PDF](https://arxiv.org/pdf/2510.11166) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803076) | AWS Neptune Analytics 核心图引擎 **Poseidon**：扩展 openCypher 打通属性图（LPG）与 RDF 互操作（OneGraph），在内核层以**无锁邻接表、简洁二级索引（Succinct Indices）、分区堆内存与逻辑日志**统一支撑事务更新、路径查询与全图分析。 |
| 15 | **G2+D: A High Performance Distributed Graph Mining System** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803086) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803086) | 字节跳动面向风控、反欺诈与社区发现的高性能分布式图挖掘系统，应对高阶子图模式枚举中的组合状态爆炸与超级节点倾斜挑战。（仅公开摘要） |
| 21 | **Fabric-X: Scaling Hyperledger Fabric for Asset Exchange** | [IACR ePrint](https://eprint.iacr.org/2023/1717) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803092) | IBM Research 针对受监管金融资产交换重构的 **Fabric-X**：解耦背书、排序与并行状态验证流水线，在突破传统账本串行校验瓶颈的同时守住防双花可串行化与合规边界。 |
| 23 | **RIOT: Replicated Independently-Ordered Transactions** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803094?download=true) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803094) | Neo4j、NVIDIA 与 UC Berkeley 联合提出的去中心化事务复制协议 **RIOT**：改在 DAG 日志条目上协调，让互不冲突的事务绕开单 Leader 全局槽位独立定序并并行提交，同时保持可串行化等价。 |

---

## 五、分布式向量检索、企业 AI 助手与交互评测

把向量检索与大模型助手搬进真实企业生产环境后，早年围绕“纯内存静态数据集裸跑 ANN QPS”的比拼迅速退居次席。真正决定系统生死的变成了三件事：**带复杂标量过滤与实时增删改时的召回率/成本曲线、细粒度企业权限与审计隔离，以及面对人类含糊不清的数据问题时能否多轮追问对齐意图。**

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 17 | **LindormVector: A Distributed Vector Engine on a Cloud-Native Multi-Model NoSQL Database** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803088) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803088) | 阿里云 Lindorm 云原生多模 NoSQL 上的分布式向量引擎，支撑租户/时间/BM25/向量混合过滤、实时增量更新以及向量检索与常规 KV 点查的资源隔离。（仅公开摘要） |
| 13 | **Building, Serving, and Growing a Conversational AI Assistant for Enterprise** | [作者版 PDF](https://www.sumitbhatia.net/papers/sigmod26.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3801880) | Adobe 企业对话式 AI 助手的全链路工程复盘，详述异构知识接入、文档/行级访问控制透传、线上防越权护栏以及离线/在线双轨评估反馈飞轮。 |
| 28 | **ConDABench: Interactive Evaluation of Language Models for Data Analysis** | [arXiv PDF](https://arxiv.org/pdf/2510.13835) / [Microsoft PDF](https://www.microsoft.com/en-us/research/wp-content/uploads/2026/05/3788853.3803099-1.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803099) | 微软交互式数据分析评测基准 **ConDABench**：包含 1,420 个含脏数据与口径模糊的多轮交互任务，揭示**单轮解题高分模型在长程多轮澄清与数据探索中未必更稳**。 |

---

## 六、Code-to-SQL 归因、AIOps 诊断与迁移

数据库内核团队常有一种无力感：线上出了故障，监控大盘满屏飘红，几百条 SQL 同时变慢，DBA 既分不清谁是引发雪崩的始作俑者、谁只是被锁和 I/O 连累的受害者；好不容易抓到那条烂 SQL，转身去微服务代码库里一搜，却发现它早已被三层 ORM 框架动态拼接得面目全非。本组 3 篇论文精准切中了数据库与业务研发交界处的治理痛点。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 16 | **Learned Root-Cause SQL Prioritization and Diagnosis for Complex Database Performance Issues** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803087) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803087) | 美团与华东师范大学提出的复杂数据库性能异常根因 SQL 排序与诊断系统，在全实例锁等待与多维资源争用信号中区分“受害 SQL”与“始作俑者”。（仅公开摘要） |
| 20 | **SQLens: Continuous Code–to–SQL Visibility in the Wild** | [作者版 PDF](https://desert0616.github.io/pdf/SQLens.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803091) | 阿里巴巴 **SQLens**：不让大模型盲猜整个代码仓，而是以**静态程序分析锚定数据库调用点 → 多智能体沿控制流/数据流还原 SQL 模板 → 拿线上真实 SQL 日志反向交叉验真**，构建持续演进的 Code-to-SQL 双向归因层。 |
| 25 | **From JSON to Duality: Automated Application Migration from Document to Relational Databases** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803096) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803096) | Oracle 基于 JSON Relational Duality Views（关系—文档对偶视图）的应用自动化迁移实践，将文档数据库负载平滑迁移到底层规范化关系表同时保留上层 JSON 读写接口。（仅公开摘要） |

---

## 七、解耦内存缓存、接入池化与时序压缩

最后一组聚焦于云基础设施最底层的**利润率工程**：在超大规模集群里，网关代理为了扛突发峰值往往常年空转冗余，监控时序浮点数每秒都在吞噬 PB 级磁盘，而湖仓一体分析引擎则夹在“本地 DRAM 太贵装不下”与“对象存储直接拉取太慢”之间。想把这笔冗余省下来，前提是**资源池化与缓存协议必须认清不同数据的生命周期与读写语义差异**。

| **#** | **Paper** | **下载链接** | **核心问题与机制看点** |
|---:|---|---|---|
| 10 | **CLAPS: A Load-Aware Proxy Resource Pooling System for Reducing Resource Redundancy in Large-Scale Cloud Storage** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803082) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803082) | 字节跳动与浙江大学研发的大规模云存储 Proxy 负载感知资源池化系统 **CLAPS**：在多租户共享池中平衡削峰填谷、P99 尾延迟隔离与故障爆炸半径控制。（仅公开摘要） |
| 26 | **Analyzing and Improving Floating-Point Compression for Application Monitoring Time Series** | [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803097) / [ACM DOI](https://dl.acm.org/doi/abs/10.1145/3788853.3803097) | Dynatrace 基于真实 APM 监控流实证分析 Gorilla/Chimp 等无损浮点压缩的分布短板，并用轻量特征选择优化压缩比与解压吞吐平衡。（仅公开摘要） |
| 29 | **LakeMem: An Elastic Disaggregated-Memory Caching Layer for Analytical Processing Systems** | [作者版 PDF](https://cighao.com/papers/lakemem.pdf) / [ACM PDF](https://dl.acm.org/doi/pdf/10.1145/3788853.3803100) | 阿里云与厦门大学研发的弹性解耦内存缓存层 **LakeMem**：区分跨节点共享只读底表块与单算子私有中间态（Hash 溢出/Shuffle），拆出服务端协调的 **SharedCache** 与客户端主导的 **PrivateCache** 双路径并动态再平衡配额，在 DuckDB + DuckLake/smallpond 内存受限场景下较 DRAM-SSD 混合缓存提速 2.0–5.9×。 |

---

## 八、四篇公开全文的机制深潜：工业界怎样把“系统税”压下去？

目录之外，真正能带回工程实践的是具体机制。从公开全文最扎实的 4 篇论文里，可以看到同一个核心动作——**把上层语义下沉一层，换掉昂贵的盲目通用机制**：

1. **CloudJump III（语义分层缓存）**：OS 块层只看 LRU 访问频次，经常把刚刚顺序全表扫完的冷叶页留进本地 NVMe，却把访问频次略低但每次点查必经的 B+ 树内节点或 Undo 活跃页踢到对象存储。CloudJump III 把放置决策拉回 Buffer Manager，在页淘汰与刷盘那一刻就结合**页类型、表身份与快照生命周期**分流到 NVMe / 远程块盘 / 对象存储三层，本质上是用几十字节的内核元数据省下了一半以上的高价本地闪存。
2. **Aurora PostgreSQL Limitless（去中心协调的横向扩展）**：经典分片 OLTP 最怕在每个跨分片事务里插一个中心协调器（TM），因为中心节点既添一跳 RTT 又成扩展瓶颈。Limitless 利用 Amazon Time Sync 硬件有界时钟发放**标量时间戳**支撑分布式 MVCC，写事务直接由参与分片之一自举担任 **Lead-Shard** 跑非阻塞 2PC——把“全局锁表与全局协调器”拆散回各分片与有界时钟里。
3. **Cortex AISQL（把 \(O(|L|\times|R|)\) 大模型连接压成线性分类）**：假设 1 万条用户评论表 `L` 与 20 个故障类别表 `R` 做 `AI_JOIN(L.text, R.desc)`，朴素嵌套循环会触发 **20 万次** LLM 调用；Cortex AISQL 一方面通过**语义连接改写**把固定小维表塞进单次提示词转为多类分类（调用数直接降到 1 万次），另一方面叠加**自适应模型级联**，先用便宜小模型过滤高置信度样本，仅把灰区交给旗舰模型，把单查询成本压回企业可承受区间（更多语义算子优化推演可对照[《SQL 与大模型融合内核设计》]({{< relref "2026-11-22-sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline.md" >}})）。
4. **LakeMem（共享只读 vs 私有溢出双路径解耦内存）**：分析引擎一旦把远端内存池当成统一 KV 使用，私有 Hash Table 溢出页也会被迫走全局目录查找与一致性协议，凭空多交一笔元数据税。LakeMem 直接把一块远端内存池切出 **PrivateCache（客户端直连、零全局目录、算子完结即整块回收）** 与 **SharedCache（服务端统一元数据、跨节点复用热 Parquet 列块）**，并按负载动态漂移水位边界，精准治住了“一刀切解耦”的性能内耗。

---

## 横向收束：从 29 篇工业论文看生产系统的三笔硬账

合上这 29 篇论文的目录，今年工业界在架构取舍上呈现出三条格外清晰的脉络：

1. **资源越解耦，“语义感知”越要往底层沉。** 早年存算分离讲究分层透明——文件系统只管块，远端内存只管页，Shuffle 只管搬字节。但到了 CloudJump III、LakeMem 和 FuxiShuffle 这里，大家异口同声地承认“语义盲目的通用层太贵了”：分层存储必须认得数据库页类型与快照边界，远端内存必须分清只读底表和私有溢出态，Shuffle 服务必须结合算子阻塞属性决定何时拉起下游。**解耦移除了硬件孤岛，而跨层传递轻量语义提示（Hints）则是把协调税重新压下去的唯一办法。**
2. **AI 进入数据栈正在分化为“严守底线的控制面”与“算清账单的数据面”。** 在优化器、可观测与运维控制面上（LOAM、ByteHouse、SQLens、美团根因诊断），工业界没有谁敢让黑盒模型裸奔接管线上决策——LOAM 靠领域自适应免除在线高危试跑，SQLens 靠静态分析框定范围再用真实日志验真；而在数据执行面上（Cortex AISQL），核心命题则是用关系代数改写和大小模型级联，把原本天价的大模型逐行推理压回企业付得起的成本区间。
3. **新能力的终极归宿往往是长进既有标准接口里，而不是再造一个孤岛系统。** 无论是 Aurora Limitless 把分布式分片藏在标准 PostgreSQL 连接背后、Poseidon 在一套引擎内弥合属性图与 RDF 并支持事务、LindormVector 与 ByteHouse 把向量过滤变成多模/数仓内生算子，还是 Enzyme 让普通 SQL 物化视图自动获得代价驱动的增量刷新——用户永远偏爱更少的数据搬迁、更稳定的接口契约（正如运行二十年的 Bigtable 所展示的那样），把异构复杂性留在内核内部消化，正是工业级数据库系统最深的护城河。

---

## 检索与阅读说明

本文整理自 [SIGMOD 2026 Industry Track](https://2026.sigmod.org/) 全部 29 篇录用论文目录（表内 `#1`–`#29` 保留原始整理序号以便交叉检索）。其中附有作者版或 arXiv 预印本的条目（如 CloudJump III、Aurora Limitless、LOAM、ByteHouse、Cortex AISQL、Enzyme、FuxiShuffle、Poseidon、Fabric-X、RIOT、Adobe Enterprise AI、ConDABench、SQLens、LakeMem 等）结合公开全文与实验章节提炼机制；仅公开 ACM DOI/摘要页面的条目则依据官方元数据与生产问题域梳理核心看点与精读追问方向。文中引述的性能加速比与成本节省比例均出自对应论文在特定工作负载与基线下的报告值，工程选型落地前建议对照原文复核负载特征与失效边界。
