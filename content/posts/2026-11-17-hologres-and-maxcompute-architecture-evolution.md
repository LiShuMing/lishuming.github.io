---
title: "从 HSAP 到 AI-Native Lakehouse：Hologres 与 MaxCompute 架构演化与设计抉择"
slug: "hologres-and-maxcompute-architecture-evolution"
date: 2026-11-17T23:10:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - 分布式系统
tags:
  - Hologres
  - MaxCompute
  - 湖仓一体
  - 查询优化器
  - 向量化执行
  - 多模态检索
description: "从在线服务、交互分析与 EB 级批处理之间的物理冲突出发，梳理 Hologres（1.0 到 4.0 HSAP 2.0）与 MaxCompute（Fuxi/DAG 2.0 到 MaxQA/Delta Live MV/LOAM）的技术演化路径，拆解存算分离、混合负载调度、学习型优化器与多模态检索背后的关键取舍。"
draft: false
toc: true
math: true
---

设想一个很常见的数据平台现场：上游每秒涌入几十万条用户行为事件和订单变更，下游却同时挂着三类脾气相反的查询。推荐服务要按主键在几毫秒内查出用户画像，扛住每秒 \(10^5\) 级 QPS。运营看板和 RAG 知识库则要亚秒级返回带标量权限过滤的向量与全文混合召回。到了每天凌晨，还有离线任务把百 TB 级全量历史日志和商品表做大宽表关联，顺便给大模型微调清洗多模态语料。

早年的做法几乎清一色是拆成四套系统：KV 点查放 HBase 或 Redis，搜索进 Elasticsearch，交互报表交给 ClickHouse，海量加工丢给 Hive 或 ODPS。维护多份存储，硬件账单翻倍还是次要的，更折磨人的是多条同步链路之间的延迟与一致性裂缝。刚写进来的新样本在向量库里已经搜得到，回表查结构化属性却落空；或者后台一次全量重刷，直接把线上点查拖到超时。

既然拆开维护这么痛苦，能不能干脆把它们全塞进同一套引擎？顺着硬件和执行模型往下想，朴素的“一统江湖”很快会在几个地方互相扯后腿。

先看容错与延迟这对死结。扫 500 TB 数据跑两小时的大 Shuffle，只要赶上万分之一概率的节点宕机，如果像交互式 MPP 引擎那样整条查询从头重跑，作业几乎永远跑不完。可反过来，如果每个 Stage 都把中间结果落盘来做局部重试，在线点查的毫秒级延迟也就无从谈起。线程模型和编译成本也是同样的两难。存算分离架构下，传统“每查询一线程（Thread-per-Query）”一碰上远程 I/O 就会挂起阻塞。少数复杂聚合很容易占满工作线程池，引发队头阻塞（Head-of-Line Blocking）。全功能的基于代价优化器（Cost-Based Optimizer, CBO）做逻辑重写、拿统计信息、搜物理计划，动辄花掉几毫秒到几十毫秒 CPU。这对跑 10 秒的报表不算什么，却会把原本耗时 0.3 毫秒的主键点查拖慢上百倍。

落到底层存储和检索上，冲突同样尖锐。数据库里有条经典的 RUM 猜想，说的是读开销、更新开销和空间占用三者没法兼得。纯列存加块级压缩最省空间、扫描最快，但改写或删除单行要重写整块。纯行存适合点查和高频更新，一做宽表十列聚合又会产生几十倍的 I/O 放大。到了多模态场景，带结构化条件过滤的向量近似最近邻搜索（Filtered ANN）如果在两个孤立进程间硬拼，同样两头为难。先搜向量再回表过滤，遇到高选择率条件容易凑不够 Top-K（空集问题）；先全量过滤再暴力算距离，又会退化成全表扫。

过去六年里，阿里云生态内的两款核心自研引擎 Hologres 与 MaxCompute，正是分别从光谱的两端出发去解这些约束。Hologres 从在线服务与分析一体化（Hybrid Serving/Analytical Processing, HSAP）向右伸展，在 4.0 阶段补齐了实时湖仓与多模态检索。MaxCompute 则从 EB 级存算分离离线大仓向左进化，长出了分钟级增量计算、交互式加速和生产级学习型优化器。随着 DLF 统一元数据与零拷贝通道打通，两者呈现出一种很清晰的“双内核相向演进”格局。

![Hologres 与 MaxCompute 双引擎架构演化与湖仓协同边界](/images/diagrams/db-hologres-maxcompute-bridge.svg)

---

## 一、Hologres：如何在一套引擎里同时扛住 \(10^5\) QPS 点查与 PB 级分析？

Hologres 最早发表于 VLDB 2020（*Alibaba Hologres: A Cloud-Native Service for Hybrid Serving/Analytical Processing*）。随后的 3.0 与 4.0 版本又先后补齐了实时湖仓（Dynamic Table / Paimon 协同 / Serverless）和多模态检索（HSAP 2.0）。虽然它在接入层兼容 PostgreSQL 协议和部分系统表生态，但真正决定其性能边界的，是全 C++ 自研的优化器、调度框架与存储内核。

### 1.1 双路径优化：HQO 与 Fixed Plan 的分流

Hologres 的无状态前端（Frontend, FE）拿到一条 SQL 后，并不会让所有请求都走同一条编译管线，而是先看这条查询有多重。

面对复杂的多维聚合、多表关联或混合检索，SQL 会进入分布式查询优化器 HQO（Hologres Query Optimizer）。HQO 采用类似 Cascades / Orca 的自顶向下代价搜索框架，把 SQL 拆成由 Read / Write / Query Fragment 组成的分布式有向无环图（DAG）。搜索过程中还会叠加分片裁剪（Shard Pruning）和动态过滤（Runtime Filter）。如果常做关联的几张表事先划在同一个 Table Group 里，它们会按相同的分发键哈希落盘、物理共置在同一台 Worker 上。关联时就能直接走 Colocate Join，省掉跨机器网络 Shuffle。

但遇到高频主键点查（`SELECT ... WHERE pk = ?`），或者单行、小批的 `INSERT ... ON CONFLICT`，拉统计信息、枚举代价计划的开销反而比执行本身重得多。Hologres 为此开了条名为 Fixed Plan 的短路径：前端识别出固定点查或点写模式后直接绕开 HQO，拿主键哈希算出目标分片（Shard）位置，以极轻量的 RPC 直达存储引擎。正是这道分流阀，让同一个接入层既能啃深度 CBO 规划，也能把单键读写压进亚毫秒级，撑起十万级以上的在线 QPS。

### 1.2 HOS 与 Execution Context：存算分离下的混合负载调度

过了编译分流，请求紧接着要面对存算分离带来的网络等待。Hologres 把存储放在远端分布式文件系统盘古（Pangu）上，计算节点（HoloWorker）每次本地 Cache Miss 都得跨网发起远端读取。如果沿用操作系统线程绑定查询的模型，百并发分析扫盘叠加上千并发点查一起涌入，光内核态线程上下文切换（Context Switch）就能把 CPU 耗干。

Hologres 的调度底座 HOS（Hologres Operating Scheduler）把任务和物理线程拆开了。它在系统线程之上引入了一层类似无栈协程的轻量级执行抽象，叫 Execution Context（执行上下文, EC）。读写请求被拆成细粒度的异步工作单元挂到 EC 上。每当算子发起远端盘古读取，或者等待跨节点 Shuffle 网络包时，EC 主动让出物理线程，切换开销几乎为零，从而把远端存储的网络延迟掩盖在大量并发流水线里。同时，HOS 通过调度组（Scheduling Groups）给低延迟在线点查与重型分析分配不同的时间片配额和优先级，防止后台突发的全表扫把在线 Serving 请求饿死。

调度稳住之后，主力向量化执行引擎 HQE 又在后续的 QE V2 迭代里，解开了分布式 MPP 架构的另一块常见短板：计算并行度强绑定物理分片（Shard）数。过去如果某张历史表只切了 16 个 Shard，哪怕集群扩到 128 核，单表复杂聚合还是只能跑 16 路并行，剩下的算力只能闲置。QE V2 重构了算子流水线并加入文件内并行扫描（Parallel File Scan）。不用增加额外的网络 Shuffle，引擎就能在单文件内部动态拉高 Scan、Hash Join 与 Aggregate 等 CPU 密集算子的并行度，消除了“大实例小分片”的木桶效应。

### 1.3 存储、MVCC 与实时可变的代价

再往下落到存储层，Hologres 要同时接住高频写入、实时可见和低延迟扫描。在盘古之上，同一 Table Group 内的表被水平切分为自包含的 Shard，每个 Shard 内部用 Tablet 组织数据。写入和并发控制则借用了日志结构合并树（LSM-like）与多版本并发控制（MVCC）机制：

1. **写入即刻可见**：写入请求先追加到盘古上的预写日志（WAL）确保持久化，随即写进 Worker 内存中的 MemTable 就向客户端返回成功，实现亚秒级数据可见性。MemTable 写满后再异步刷盘为不可变的列存或行存文件，交给后台线程做 Compaction 合并。
2. **无锁快照读与逻辑删除**：Tablet 采用单写者多读者（Single-Writer, Multi-Reader）加 MVCC 快照读，分析扫描和并发写入互不阻塞。高频更新与删除不会原地改写大文件，而是通过一张叫 DeleteMap 的墓碑位图把旧行标记为失效，等后台 Compaction 时再做物理回收。
3. **行存、列存与行列共存的权衡**：建表时可以通过 `orientation` 按负载挑布局。纯列存压缩高，支持稀疏索引和 Roaring Bitmap 人群圈选；纯行存适合主键点查，免得一次翻几十个列文件造成读放大；行列共存则从同一份 WAL 事务版本号派生出两份物理表示，保持事务级同步可见。它的代价同样直白：约双倍的存储空间，外加后台 Flush 和 Compaction 的同步维护开销，因此官方文档建议行列共存表尽量控制在 300 列以内。

### 1.4 从 3.0 实时湖仓到 4.0 多模态检索：Dynamic Table、Serverless 与 HGraph

2024 至 2026 年间，Hologres 的演进重心不再只是把内表跑快，而是顺着简化实时数仓链路与融合 AI 多模态两条线继续往外扩。

- **用声明式 Dynamic Table 取代繁琐流计算**：过去靠 Hologres Binlog 配 Flink 搭实时数仓，虽然省掉了 Kafka，仍要维护庞大的 Flink RocksDB 状态。3.0 引入的 Dynamic Table 允许直接用一条标准 SQL 声明衍生表和刷新策略。3.1 版本默认把基表变更捕获从 Binlog 切到无额外存储开销的原生 Stream 模式，增量刷新作业也默认卸载到 Serverless 资源池运行。4.0 进一步推出 External Dynamic Table，可以直接对湖上 Apache Paimon 数据加工再写回湖表。
- **三级弹性与 Query Queue**：早期扩缩容只能按整个实例来，后来 Hologres 先用 Virtual Warehouse（计算组）做到“一份盘古存储挂载多个主/只读计算组”，实现读写与业务的物理隔离。3.x–4.0 阶段进一步落地 Serverless 实例与 Query Queue。拦截到大查询或触发动态表后台刷新时，引擎会自动导流至最高可弹性至 512 CU 的共享 Serverless Computing 资源池按查询计费，保住核心主实例的 P99 延迟。
- **HGraph + RabitQ + Tantivy（HSAP 2.0 多模态内核）**：做 RAG 与智能检索时，同时运维向量库和 Elasticsearch 很繁琐。Hologres 4.0 干脆把自研层次图向量索引 HGraph、高压缩二值量化 RabitQ，以及基于 Rust 全文引擎 Tantivy 的 BM25 倒排索引一起做进了存储和执行内核。传统的 HNSW 全内存索引在百亿规模下内存成本容易失控。HGraph 改用冷热分层，内存里只驻留低精度导航图，高精度原始向量落盘到盘古，内存占用最高减少约 80%。为压低分布式存储上的随机 I/O，它还配合了点聚合图（PAG），并用 Elias-Fano 编码把图邻接表压到原体积约 1/3。RabitQ 则把高维归一化浮点向量投影到超立方体顶点（低至 1-bit/维），将浮点内积转换成 CPU SIMD 位运算。最关键的是，标量索引、倒排索引与图索引共享同一份存储和 HQO 优化器，引擎能按过滤条件的选择率统一算代价，避免了外置向量库在 Filtered ANN 上的精度或性能塌缩。

---

## 二、MaxCompute：EB 级批处理底座的“近实时化”与学习型优化突围

Hologres 是在毫秒延迟的紧箍咒下往大模型和湖仓伸手，MaxCompute（原 ODPS）面对的则是另一套极端物理条件。单集群数万台节点、超十万个多租户企业项目，单条作业动辄扫过 PB 级数据与百 TB 级 Shuffle。在这个量级上，哪怕多出一点资源碎片，或执行计划选偏一步，都会在账单上放大成数千核时的直接成本。

### 2.1 执行与调度底座：Fuxi、DAG 2.0 Bubble 模式与 MaxQA

MaxCompute 最早用自研分布式调度器 Fuxi（伏羲，VLDB 2014）甩掉了早期 Hadoop 体系的扩展性瓶颈。凭借增量资源协议与 Task 级容错，它在机器故障常态化的大集群里稳住了长耗时批作业（关于 Fuxi 与现代开源调度器的源码级对应关系，可见姊妹篇 [从 Fuxi 到现代开源调度器]({{< relref "2026-11-17-fuxi-and-open-source-schedulers-evolution.md" >}})）。但随着负载向交互式和异构混部扩展，每个 Stage 都落盘的老路子显得太重，驱动执行层完成了三次跃迁。

1. **DAG 2.0 的气泡执行模式（Bubble Execution Mode）**：纯离线模式在每个 Stage 之间把中间结果写盘，容错粒度细、资源利用率高，但磁盘和调度延迟都大。另一头的纯 MPP 流式全包模式（Gang Scheduling）一次性拉起全部 Stage 并全走内存管道，延迟虽低，只要遇上一个慢节点或数据倾斜就会空占整张计算图资源，任意实例故障都要整图重来。DAG 2.0 给出了折中方案：编译器把大 DAG 切分成若干受控规模的 Bubble 子图，子图内部走内存与网络流水线紧耦合加速，子图边界则通过持久化 Shuffle 落盘切开故障域与生命周期。公开的 TPC-H 1TB 评测显示，Bubble 模式比纯离线模式提速 200%，资源开销只增加 17%；相比全图 Gang 模式，则用 40% 的资源消耗换取了 85% 的执行速度。
2. **异构混部与智能配额（Fangorn & IPA）**：共享大集群上各色作业混跑，静态拍脑袋配资源很容易顾此失彼。Fangorn（VLDB 2021）根据运行时真实统计动态调整调度粒度。IPA（VLDB 2022）则用多目标机器学习模型，在亚秒级内决策作业的分片数、容器 CPU/内存配比与放置策略，压低多租户混部下的尾延迟和算力成本。
3. **C++ Native 向量化与 MaxQA（MCQA 2.0）**：针对 BI 即席查询，MaxCompute 划出了隔离加速资源池 MaxQA（MCQA 2.0）。它不用搬迁底层盘古表，而是在专用计算环境里叠上一层多层本地 SSD 缓存，把元数据、执行计划、Shuffle 中间结果与最终结果都留住。再配合面向延迟优化的执行计划和 C++ 代码生成与向量化引擎，原本几十秒的常规离线查询能压进秒级或亚秒级。超出加速池容量的超重型查询，则会平滑回退给离线引擎。

### 2.2 查询优化器四重奏：为什么生产云数仓必须引入 HBO、Tempura 与 LOAM？

执行与调度打好底子之后，省算力的大头落在了查询优化器上。MaxCompute 过去几年在这一方向的学术与工程沉淀很有代表性，因为每一步都在补“学术假设”与“十万级多租户云生产环境”之间的缝隙：

| 优化器层级 | 核心机制与公开文献 | 解决的真实痛点 |
| :--- | :--- | :--- |
| **经典 CBO** | 基于 Apache Calcite 扩展（Join Reorder / 动态分区裁剪） | 依赖 `ANALYZE` 统计信息做代数变换，但在多级 Join 与复杂 UDF 之后基数估计极易失真 |
| **HBO（基于历史优化）** | 自动记录周期性作业历史运行的真实行数、偏斜度与耗时，反馈给下次编译 | 云上大量 T+1 / 小时级 ETL 模板每天重复运行，昨日真实统计远比静态直方图准确 |
| **Tempura（增量代价优化）** | **VLDB 2021**：提出 **Time-Varying Relations (TVR)** 与 TIP 模型，将全量与增量维护纳入统一代价空间 | 传统增量物化视图规则僵化——当 Delta 占比过大（尤其双流 Outer Join）时，增量算比全量重算更慢。Tempura 按代价动态挑选最优全/增混合计划，支撑起生产级 **Delta Live MV** |
| **LOAM（学习型优化器）** | **SIGMOD / arXiv 2026 (`2602.07336`)**：专为云端多租户打造的 Learned Query Optimizer | 突破学术界 Neo/Bao/Balsa 无法上生产的四大限制（详述如下），在生产验证集上最高节省 **30% CPU 成本** |

这四层里，最新的 LOAM（2026）最直白地摊开了学习型优化器（Learned Optimizer）上生产的真实门槛。学术界不少漂亮方案一上云端就翻车，背后卡着四个结构性难题：

1. **执行环境剧烈波动**：在多租户共享集群上，同一条执行计划赶上不同负载时段，耗时方差极大。LOAM 采用 Environment-aware Cost Learning，训练时显式把集群运行环境特征编入模型；在线推理面对未知未来环境时，给出带理论上界的鲁棒平滑预测。
2. **输入统计信息大面积缺失**：云上大量临时表、外部表和 UDF 中间结果压根没有最新直方图。LOAM 引入 Statistics-free Plan Encoding，不强依赖目录统计信息，而是通过算子语义结构与历史执行轨迹隐式推断数据分布。
3. **严禁在线试错探索**：工业界绝不允许用在线强化学习（RL Exploration）拿真实客户作业去“试跑烂计划”，那样会直接推高客户账单。LOAM 用 Domain Adaptation（域自适应）增强模型对未见在线计划的泛化能力，直接砍掉了高风险的在线重训探索环路。
4. **不同项目收益高度不均**：面对超 10 万个企业项目，并不是每条作业都值得模型插手。LOAM 加上了轻量级的 Project Selector，自动挑出工作负载匹配、潜在收益高的项目开启干预；没把握或已近最优的作业直接放行给原生优化器，死守“零 Plan Regression”红线。

### 2.3 存储、开放湖仓与 AI 原生：Delta Table、Object Table 与 Storage API

算得快、规划准之外，存储格式与生态边界也在同步松绑。2024–2026 年间，MaxCompute 在“打磨内功”和“对外开放”两个方向上做了三项改造。

- **从 AliORC 到自研 Delta Table + Delta Live MV**：列存格式先从 CFile1 \(\rightarrow\) CFile2 走到 AliORC（约 6.5 倍平均压缩比，支持自适应字典与热温冷分层存储）。之后又引入了基于 Merge-On-Read（`BaseFile + DeltaFile`）的自研 Delta Table，补齐主键 Upsert/Delete、Read Committed 事务与 Time Travel 时间旅行。底层由托管的 Storage Service 自动合并小文件和做聚簇排序。顺着这个底座，从 Tempura 演化而来的 Delta Live MV（动态物化视图）可自动捕获源 Delta 表的 CDC 增量。它只重算变化部分，把双流 Join、Aggregate、Window 等算子推进分钟级近实时加工。
- **OpenLake 与 Storage API**：为了打破闭源接口，MaxCompute 一边通过 DLF（Data Lake Formation）统一纳管 OSS 上的 Paimon、Iceberg 和 Parquet 外部表。另一边，它开放了基于 Apache Arrow 的高性能列式 Storage API。列裁剪和谓词下推在服务端就地完成，再高吞吐吐给 Spark、Flink、Hologres 或 StarRocks，替掉了早期序列化开销偏重的 HTTP Tunnel。
- **MaxFrame 与 Object Table**：面向 AI 场景，分布式 Python 计算框架 MaxFrame 接替了早期要单独运维集群的 Mars。它把 Pandas 和 Scikit-learn 计算图直接交给 MaxCompute Serverless 池执行。另一边，自动驾驶与具身智能会在 OSS 里存下海量图片、视频和 PDF，传统外部表既感知不到文件大小没法均匀切分，每次查询远程 List 目录又极慢。Object Table（对象表）把这些非结构化对象的路径、大小和修改时间版本化缓存成结构化元数据表。SQL 优化器便能直接做谓词下推与分布式并发切分，再调度自定义容器镜像 UDF 或内置 `AI Function`、`VECTOR_SEARCH` 完成清洗与特征向量化。

---

## 三、关键设计抉择的底层权衡：两套引擎为什么不会合成一个内核？

看完两边的能力图谱，一个自然的问题会冒出来。Hologres 在做动态表、湖表镜像和 Serverless 计算，MaxCompute 也在做 Delta Live MV、MaxQA 秒级交互查询与向量函数。它们未来会不会合并成一套引擎？

把两条真实业务请求放进两套引擎的内部路径走一遍，答案其实非常清楚。

先看**请求 A（在线 0.3 ms 主键点查 + 5 ms 混合检索）**。推荐服务查 `SELECT user_tags FROM profile WHERE uid = 10086`，或者做一次带租户权限过滤的 Top-10 向量召回。进到 Hologres 里，前端认出主键点查就立刻切入 Fixed Plan，绕开耗时的 CBO 搜索，一次哈希直达对应 Shard。接着 HOS 协程在本地 NVMe Block Cache、MemTable 行存，或内存常驻的 HGraph + RabitQ 导航图里零切换拿回结果。这条路径连 2 毫秒的优化器编译税，或者一次磁盘 Shuffle 落盘都付不起。

再看**请求 B（凌晨 500 TB 多表关联 ETL）**。全量 `store_sales` 关联商品与用户维表做宽表聚合。在 MaxCompute 里，优化器完全愿意花几百毫秒跑完 CBO、HBO 历史统计和 LOAM 模型——只要执行计划算准，就能省下 30% 的上万核时账单。执行层再通过 Fuxi DAG 2.0 Bubble 切开故障域，中途哪怕坏掉几台机器，也只重算受损 Bubble 边界内的局部任务。如果把这条作业硬塞进查询级全图重跑的交互 MPP 内核里，在万机规模的常态故障率下，它大概率永远收敛不了。

正因为这两类负载在物理边界上针锋相对，用户心智与湖仓元数据（DLF）正在加速统一，但底层运行时内核几乎不可能合二为一。双方在四条底线问题上做出了截然相反的架构选择：

| 核心设计权衡 | Hologres 的取舍（低延迟与高并发优先） | MaxCompute 的取舍（吞吐、容错与 TCO 优先） | 不可合并的物理根源 |
| :--- | :--- | :--- | :--- |
| **存算分离延迟掩盖** | Worker 软亲和 + 本地 NVMe Block Cache + HOS 协程全异步切换 | AliORC 高压缩减网络量 + 聚簇表裁剪 + Bubble 子图内存复用（MaxQA 加局部 SSD Cache） | 为微秒级点查设计的内存结构与固定路由，无法承受单查询扫 500 TB 的内存膨胀 |
| **容错模型** | MPP Pipeline 快速失败重试（查询级秒级重跑） | Fuxi Task / Bubble 边界落盘容错（局部重算） | 万节点跑 2 小时的超大 Shuffle 若采用 MPP 全图重跑，在大规模节点故障率下将无法收敛 |
| **可变更新代价** | WAL + 常驻 MemTable + DeleteMap + 可选行列共存 | 面向批/微批追加，Merge-on-Read 异步后台 Compaction | 让冷历史 PB 级归档表常驻内存索引和行存副本是巨大的硬件浪费 |
| **查询优化策略** | Fixed Plan 零开销短路径 + HQO 毫秒级搜索 | CBO + HBO 历史反馈 + Tempura 增量代价 + LOAM 模型推理 | PB 级批作业值得花数百毫秒甚至数秒找更优计划（节省 30% CPU）；在线 Serving 连 2 毫秒编译税都付不起 |

落到日常架构选型上，这也划出了湖仓双内核协同的两条清晰边界。

需要上千到十万级 QPS、P99 小于 10 ms 主键点查（依赖行存与 Fixed Plan）的场景，数据应该进 Hologres 内表。高频核心模型要靠 Table Group Colocate Join 省掉 Shuffle，或者要求写入后亚秒级立即可见、在线跑 HGraph + Tantivy 混合检索，也属于这一类。反过来，TB/PB 级全量离线清洗与大宽表 Shuffle，适合留在 MaxCompute 或开放湖（Paimon / OSS）里。基于 Object Table + MaxFrame 的大批量非结构化数据离线预处理，以及低频温冷历史回溯分析也是如此。借助 C++ Native 直读 2.0 与 Arrow Storage API，交互式探索完全可以在零搬迁的前提下跑起来，没必要为冷数据支付双份存储和常驻计算资源账单。

---

> 参考资料与公开信息基线
> - Hologres 核心论文与文档：Xiaowei Jiang et al., *Alibaba Hologres: A Cloud-Native Service for Hybrid Serving/Analytical Processing* (PVLDB 2020, 13(12): 3272–3284) · 阿里云 Hologres 官方技术文档（V3.0/V3.1/V3.2/V4.0 发布说明、Dynamic Table、Serverless Computing / Query Queue、HGraph/RabitQ 向量索引与 Tantivy 全文检索文档）。
> - MaxCompute 核心论文与文档：Zhuo Zhang et al., *Fuxi: a Fault-Tolerant Resource Management and Job Scheduling System at Internet Scale* (PVLDB 2014) · *Fangorn: Adaptive Execution Framework for Heterogeneous Workloads on Shared Clusters* (PVLDB 2021) · Zuozhi Wang et al., *Tempura: A General Cost-Based Optimizer Framework for Incremental Data Processing* (PVLDB 2021) · Chenghao Lyu et al., *Fine-Grained Modeling and Optimization for Intelligent Resource Configuration in Big Data Processing* (PVLDB 2022) · Lianggui Weng et al., *Learned Query Optimizer in Alibaba MaxCompute: Challenges, Analysis, and Solutions* (SIGMOD / arXiv:2602.07336, 2026) · 阿里云 MaxCompute 官方技术文档（AliORC、DAG 2.0 Bubble 模式、Delta Table 与 Delta Live MV、MaxQA、Object Table、Storage API 及开源 `aliyun-odps-python-sdk` / `alibabacloud-odps-maxframe-client`）。
