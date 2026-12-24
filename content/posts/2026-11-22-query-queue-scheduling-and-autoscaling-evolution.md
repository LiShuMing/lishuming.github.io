---
title: "查询队列、资源调度与 AutoScaling 深度推演：如何驯服突发大 Query 并跨越 CPU/GPU 异构边界"
slug: "query-queue-scheduling-and-autoscaling-evolution"
date: 2026-11-22T17:55:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 分布式系统
  - 数据库
  - AI Infra
tags:
  - 资源调度
  - AutoScaling
  - StarRocks
  - Snowflake
  - Databricks
  - Kubernetes
  - Ray
  - Daft
description: "从生产集群中突发大 Query 拖垮高并发小查询的典型故障出发，系统剖析 StarRocks V2、ClickHouse、Trino/Velox、Snowflake QAS、BigQuery 无损抢占、Databricks IWM 以及 Ray/Daft/K8s Kueue+Volcano 的资源调度与弹性架构，归纳应对混合负载的四道纵深防线与异构演进路径。"
draft: false
toc: true
math: true
---

周一早上九点半，一套共享分析集群正平稳扛着每秒 2,000 次、平均耗时 30 毫秒的 BI 看板查询。突然，有位分析师敲下了一条忘了加分区过滤条件的五表关联 SQL，直接扫向 10 TB 的历史明细表。

接下来不到十秒钟，缺乏深度资源治理的集群往往会像多米诺骨牌一样接连倒下。最轻的症状是队头阻塞（Head-of-Line Blocking）：2,000 QPS 的小查询全被堵在大查询身后，P99 延迟拉高 50 倍。更糟的情况下，大查询很快吃光共享内存池，触发节点 OOM，顺手把同机正在跑的几十条在线查询一起带走。至于监控告警拉起的 AutoScaling，忙活两三分钟才把新机器准备好，那时早高峰已经过去了。冷节点没帮上忙，账单倒是实打实多了一笔。

要把“查询排队、突发大 Query 隔离与弹性伸缩”这笔账理清，光翻某个产品的配置手册远远不够。得先看明白底层究竟卡着哪三道系统矛盾。

---

## 一、第一性原理：为什么单靠“排队”永远治不好突发大 Query？

如果顺着直觉修上面那次故障，多数人第一反应是加两条规则：前端设一个“最大并发数队列”，后端配一条“CPU > 70% 就自动扩容”。可真把这套办法推上线，往往第一周就会频频失灵，背后卡着三道绕不开的矛盾。

第一道矛盾是静态估算和运行时现实的鸿沟（Planning vs. Runtime Gap）。准入队列必须在查询开始跑之前就拍板放不放行、扣多少配额，可优化器（CBO）手里只有静态统计信息。只要表统计过期、连接键出现极端数据倾斜，或者下游碰上多模态 PDF、视频解码（内存动辄放大 10–20 倍），一条事前估成 1 个槽位的“小查询”，跑起来照样吃掉 80% 内存。只靠事前静态准入，总会漏放黑天鹅。

第二道矛盾是高并发扩容和单查扩容的方向冲突。扛住 5,000 QPS 的短查询，靠的是水平加独立副本（Scale-out），把每条查询锁在小规模节点组里闭环跑完，防止跨节点 Shuffle 扇出随机器数平方级恶化。可消化一条扫 10 TB 的突发大查询，需要的却是更大的单次内存池和更高并行度（Scale-up 或临时借算力）。单一维度的弹性怎么调都会顾此失彼。

第三道矛盾则是隔离与利用率的拉扯，而且跨进 AI 集群后方向还会反转。给每条业务线划死独立物理集群当然互不打扰，代价是波谷期超过 60% 的算力都在空转；全扔进共享池利用率高了，缺少细粒度抢占和降级手段时又会一颗大雷炸全盘。等负载从纯 SQL 延伸到多卡 GPU 训练和多模态管线，连“谁饿死谁”都会倒过来：不仅大任务会打爆内存，源源不断的小作业还会见缝插针占满机器碎片，把需要连续 64 张 GPU 拓扑的大作业活活饿死。

看清这三道矛盾，就能明白为什么 2025–2026 年的开源 OLAP、闭源云数仓和云原生 AI 调度器，最后都不约而同地收束到了四道纵深防线上：

![现代数据引擎应对突发大 Query 与高并发混合负载的四道纵深防线](/images/diagrams/sys-query-queue-four-layer-defense.svg)

下面沿着这四道防线，看看三大阵营各自是怎么出招的。

---

## 二、开源 OLAP 阵营：前端全局准入与执行内核仲裁的两条路线

在开源与 BYOC 存算分离世界里，计算节点大多由用户自己维护或跑在云 VPC 里，没有公有云那样近乎无限的多租户共享池。因此开源引擎把主要功夫下在两条互补的路上：一条做前端全局准入队列，另一条把资源仲裁直接沉进执行内核。

### 2.1 StarRocks Query Queue V2：用 `LogicalSlot` + 全局 `SlotManager` 根治惊群

早期 StarRocks（V1）的查询队列有两个典型毛病。一是排队分散在各个 FE 节点本地，靠后端 BE/CN 定期心跳上报的 CPU、内存水位和单 FE 并发数做判断。心跳天然有秒级延迟，高并发突发流量同时打到多个 Follower FE 时，各 FE 都误以为后端还有余量而一起放行，很快引发惊群效应（Thundering Herd）把后端打到 OOM。二是按简单“并发条数”一刀切，10 毫秒点查和 10 TB 扫描在队列里占一样的名额，大查询很容易堵死小查询。

从 v3.3 演进到 v3.5 的 Query Queue V2，把控制面改造成了**标准化槽位抽象加 Leader 全局强一致收口**。

先看资源抽象：`LogicalSlot`。每个 Warehouse（CNGroup）的算力被折算成固定总量的逻辑槽位（`MAX_SLOTS` / `REMAIN_SLOTS`）。每条 SQL 在规划阶段，根据估算代价、扫描量和所属 Resource Group 属性算出需要申请多少个 `LogicalSlot`。重查询多占槽位、轻查询少占槽位，打破了过去按条数计数的盲区。

再看调度收口：全局唯一的 `SlotManager` 驻留在 Leader FE 上，按 Warehouse / CNGroup 统一掌管已分配槽位和全局 `Pending Queue`。任意 Follower FE 完成解析和优化后，通过异步 RPC 向 Leader 申请槽位。有余量就直接放行下发 Fragment；不够就进全局队列排队。唤醒策略支持 SWRR（平滑加权轮询，保障多租户公平）和 SJF + Aging（短查询优先，同时给久等的大查询随时间提权，既解队头阻塞，又不让大查询永久饿死）。

落地时的一个精巧之处在于软状态（Soft State）设计。Slot 分配和释放属于微秒到毫秒级的高频变更，绝不能写进 BDBJE/Raft 持久化日志引发元数据写放大，所以只留在纯内存里。为了防泄漏，Leader 会给各个 Follower 持有的 Slot 维护租约和心跳活性检查；某台 Follower 失联或查询超时，Slot 会被自动 GC 回收。遇到 Leader 切主时，新 Leader 先重置软状态，很快就能随在途查询的心跳和释放请求自然收敛，短暂的切换窗口则由 CN 端硬内存水位兜住。

前端队列之外，StarRocks 还叠了一层 Resource Group 做 CPU 硬限制和 Big Query 门禁（对单查扫描行数、CPU 时间和内存设阈值拦截）。就算某条查询因为估算偏差被放进去了、跑着跑着内存冲高，执行层还有 Operator Spill（Hash Join / Agg / Sort 落盘）和 Load Spill 托底保命。

当然，集中式 Leader 全局队列也有明确代价。集群一旦扛起数万 QPS 的 5 毫秒极轻点查，每条查询都跨网找 Leader 做一次 `Acquire` 和一次 `Release`（两次 RPC 叠加锁竞争），P99 延迟很快会被抬高。工程上常用的破局办法是轻重分离（Fast-path）配合 Follower 本地批量 Slot Lease 预借。极轻点查走本地预借配额或无锁快通道，余额耗尽再找 Leader 批量续租。只有重查询和高水位状态，才走 Leader 全局串行仲裁。

### 2.2 ClickHouse：把资源仲裁沉入执行内核的树形调度器

和 StarRocks 重兵布防前端 FE 队列不同，ClickHouse 走的是执行层内核调度路线，直接把操作系统级别的资源仲裁器搬进了数据库内部。

管理员可以用原生 SQL 声明底层物理资源（Master/Worker CPU 线程、指定磁盘的 Read/Write I/O 带宽），再把业务编排成树形工作负载并标上优先级和权重：

```sql
CREATE RESOURCE cpu (MASTER THREAD, WORKER THREAD);
CREATE RESOURCE io (READ DISK `default`, WRITE DISK `default`);

CREATE WORKLOAD all SETTINGS max_speed = 1073741824; -- 全局磁盘上限 1 GB/s
CREATE WORKLOAD interactive IN all SETTINGS priority = 0, weight = 80;
CREATE WORKLOAD batch       IN all SETTINGS priority = 10, weight = 20;
```

运行起来之后，执行期调度器（可在 `system.scheduler` 实时审计）对 CPU 线程和磁盘吞吐实施 Max-Min Fair Sharing 加优先级抢占。集群空闲时，`batch` 大查询可以吃满 100% 核数和磁盘带宽；只要 `interactive` 小查询一进来，内核马上按权重把 80% 算力和 I/O 抢回给高优交互查询，从执行层直接打断大查询的垄断。

内存吃紧时，ClickHouse 则靠 `MemoryOvercommitTracker` 做过载保护。当并发内存逼近节点上限，它不再让先触线的无辜小查询随机 OOM，而是按优先级和内存占用动态限流、暂停，必要时精准牺牲低优先级或最吃内存的大查询，保住整机和高优业务。

到了云端托管版 ClickHouse Cloud，它又补齐了三块很有意思的弹性拼图。一是 Two-Window Lookback Recommender：短窗口快速扩容、双窗口果断缩容，既防抖动又避免缩容太慢白烧云费。二是 Scheduled Scaling，针对可预测的潮汐高峰定时预扩。三是专门对付偶发巨型查询的 On-Demand Compute：遇上突发超大 ad-hoc 查询，临时从托管池借额外 Worker 节点挂过来算，算完立刻归还，不用拉高常驻规格。

### 2.3 Trino 与 Velox 补齐的两块拼图

在开源生态里，还有两套设计很值得补进全景图。

第一块是 Trino / Presto 的 Resource Groups。除了常见的树形多租户并发和排队上限，它引入了滑动时间窗内的累计 CPU 和内存软硬配额。线上很多时候拖垮集群的并不是 1 条超大查询，而是某个脚本每分钟打进来 1,000 条中等查询“蚂蚁搬家”。时间窗累计配额配合动态降权，正好专治这种持续性资源刷屏。

第二块是 Meta Velox 的 `Memory Arbitrator`。它在执行内核底层搭了一层跨 Query 的统一内存仲裁器。当高优查询申请内存受阻时，仲裁器会跨 Query 挑出低优或占内存最大的查询，主动触发其 Hash、Agg 算子做 Spill-to-Disk 并精准回收（Reclaim）内存。过去动辄报错重试的 OOM 事故，就这样被降级成了“大查询落盘变慢、小查询毫秒无感”。

---

## 三、闭源云数仓三巨头：如何从架构上“消解”离群大 Query？

和自建开源集群相比，Snowflake、BigQuery 与 Databricks Serverless 背后站着庞大的公有云多租户算力池。在离群大查询隔离和秒级弹性这两件事上，三家走出了三种风格鲜明的解法。

### 3.1 Snowflake：双轴解耦 → QAS 离群卸载 → Adaptive Warehouses

Snowflake 早期最漂亮的一步棋，是把“扛并发”和“扛单查复杂度”两条轴拆开了。高并发 BI 靠 Multi-Cluster Warehouse 水平增加同构独立小 Cluster，并提供 Standard（排队即扩保延迟）和 Economy（攒够负载再扩省成本）两套策略。单条重查询则靠改虚拟仓的 T-shirt 规格（XS 到 6XL）做垂直扩容。

可这套双轴模型一直留着一道经典痛点。假如一座 Small 仓 95% 的时间都在跑 200ms 报表，偶尔混进来 2 条扫 10 TB 的离群大查询（Outlier Query），运维就很难办。为了这 5% 的查询把整座仓升到 2XL 太烧钱，不升级又会把同仓报表堵死。

Snowflake 的破局招数是 **Query Acceleration Service（QAS）**，并且从 2026 年起在新建 Gen2 与多集群仓里默认打开。当优化器识别出大表扫描或重 DML（`MERGE`/`UPDATE`/`DELETE`）这类离群查询时，既不动主仓规格，也不放任它占着主仓卡死小查询，而是把扫描和过滤切片动态卸载到后台共享 Serverless 算力池里并行吃完。按官方聚合实测，合格负载的平均提速超过 40%。

顺着这个方向再往前走一步，就是 Snowflake 推出的 Adaptive Compute 与 Adaptive Warehouses。它干脆把“人工选 T-shirt 规格、配多集群上限、调 QAS 系数”全收进黑盒。单一自适应算力池会按每条查询的复杂度和并发压力自动路由、伸缩，再逐步过渡到按查询算力计费。

### 3.2 Google BigQuery：打破虚拟仓边界的动态公平切分与“无损抢占”

BigQuery 走了和 Snowflake“虚拟仓 + 独立小集群”截然相反的路。它依托底层 Borg 和 Dremel 计算与持久化内存 Shuffle 解耦的架构，干脆抹掉了租户可见的节点与集群边界，把算力抽象成全局池化的 Slot。

落到调度上，最醒目的是两项能力。第一项是动态 DAG 公平切分（Fair Scheduling）。BigQuery 不让大查询像大石头一样卡死在 FIFO 队头。同一个 Reservation 里，调度器会随着各查询所处 DAG Stage 的实时形态按比例重分可用 Slot。集群空闲时，一条大查询能吃满数千 Slot 飞速收尾；只要几十条小查询一进来，调度器立刻切出份额给它们。

第二项是闲置借用与**无损抢占（Idle Slot Sharing & Preemption）**。业务线 A 买的 Baseline Slot 在波谷期会自动免费借给繁忙的业务线 B 跑批处理；一旦业务线 A 的交互查询唤醒，BigQuery 会在毫秒级把借出去的 Slot 抢回来。这里最关键的设计在于存储边界：因为大查询的中间 Shuffle 数据稳稳躺在独立的持久化内存 Shuffle 层里，失去 Slot 后它不会失败重算，只是平滑缩减并行度、慢一点跑完。

至于云账单风险，BigQuery 用 `Baseline Commitments + Fluid Autoscaling（秒级按需计费）+ Max Reservation Cap` 的组合来兜底：既接得住突发大查询，又用 Max Cap 锁死了失控 SQL 的账单上限。

### 3.3 Databricks Serverless SQL：用 ML 预测击穿估算盲区，用热池打穿冷启动

Databricks Serverless SQL 盯上的则是传统调度器最疼的两块软肋：“静态规则估不准”和“云机拉起要几分钟”。

针对估不准，它引入了 Intelligent Workload Management（IWM）。查询刚进门时，机器学习模型会实时预测它真实的内存、CPU 和 I/O 画像，取代滞后的 CPU 水位阈值和死板并发上限。靠这套预测，IWM 能提前认出高内存大查询，把它和轻查询分流或送进智能队列，再配合 Photon 引擎的内存管理与自动磁盘 Spill 守住稳定底线。

针对冷启动，底层维护了一套跨租户共享的预热计算池（Warm Pool）。它把 Serverless SQL Warehouse 的启动和水平扩 Cluster 时间，从 Classic 仓的约 4 分钟压到了 2–6 秒。突发 BI 高峰往往刚在队列里冒个头，新集群就已经接上来了。

---

## 四、第四道防线：生产级 AutoScaling 的四个隐蔽工程坑

不少团队以为接上 K8s HPA 或云厂商 ASG 就算有了 AutoScaling，可真把弹性放进生产 OLAP 集群，90% 的故障都栽在下面四个细节里。

### 1. 触发信号陷阱：为什么绝对不能只看 CPU 利用率？

在数据库负载里，CPU 利用率往往是最会骗人的指标。一条大查询可能已经占满 85% 内存或耗尽了全部 `LogicalSlot`，队列里积压了 60 条等待查询，可因为它正卡在对象存储 I/O 或锁等待上，节点 CPU 曲线只有 30%。只盯 CPU 一定会漏扩。

生产级扩缩容得坚持一套组合拳：**队列背压为主信号、资源水位为辅信号、不对称双窗口防抖**。

扩容要快，才能保住尾延迟。主信号紧盯全局队列的 `Pending Depth` 与 `Queue Wait Time`（比如排队超过 2 秒，或排队数持续大于 0 达 15–30 秒立刻触发扩容），辅信号再叠加 `Slot 使用率 > 80%`、`MemUsedPct > 80%` 或 `Spill 率陡增`。

缩容则要稳且别太浪费。必须同时满足 `Pending Queue == 0`、活跃资源持续低于低水位（如 `< 20%`）并跨过冷却期（Cooldown）。这里很适合借鉴 ClickHouse 的 Two-Window Recommender：既防周期性小波峰引发频繁启停震荡（Thrashing），又避免固定超长冷却窗白烧云费。再把不同尺度的波动分层削峰：1 分钟以内的毛刺让 Query Queue 自己吞掉，1–5 分钟突发交给 Warm Pool 秒级承接，早高峰报表这类可预测潮汐走 Scheduled Scaling 提前预热。

### 2. 拓扑陷阱：为什么高并发不能靠把单个 Cluster 从 8 节点扩到 64 节点？

面对高并发短查询，把同一个计算组从 8 节点拉大到 64 节点往往帮倒忙。单查询的 Fragment 调度开销变大，跨节点 Shuffle 通信按 \(O(N^2)\) 膨胀，而且每次增删节点还会大面积扰动本地缓存映射。因此，面向高并发的弹性应该水平增减独立的同构副本（比如 StarRocks CNGroup、Snowflake Multi-Cluster），让每条查询在单个小集群内闭环跑完。只有重型大 ETL 确实需要更大单次内存池时，才去扩大单组节点数（Scale-up）。

### 3. 冷启动与缓存击穿陷阱：新节点上线顺手把对象存储打崩

在存算分离架构下，刚拉起来的计算节点本地 SSD 和内存缓存都是空的。如果刚一注册就立刻切过去 100% 流量，首查延迟不仅会大幅拉高，并发回源甚至能把 S3/OSS 的前缀 QPS 限流直接打穿。

行业里通用的解法是两件套。先用一致性哈希（Consistent Hashing）把扩缩容时的分片/Tablet 迁移范围压到最小，保住存量节点上的热缓存。再给新节点或新 CNGroup 套上 Slow Start 渐进放量（比如按 `10% → 50% → 100%` 慢慢切流），同时后台异步预热热点表元数据和字典。

### 4. 缩容杀查陷阱：Graceful Drain 闭环

在 BYOC 或云原生 K8s 环境里，缩容绝不能对着计算节点直接发 `SIGKILL`，必须走完四步优雅排空：

1. **标记 `Draining`**：控制面通知调度器把目标节点或 CNGroup 置为排空态。
2. **摘除新流**：全局 `SlotManager` 立刻停止向它分配新查询槽位。
3. **等待排空与超时保护**：等在途 Fragment 自然跑完，同时设最大 Drain 超时上限，防止死循环或僵尸长查询把节点回收永远卡死。
4. **回收算力**：确认活跃查询归零后，把节点还给 Warm Pool 或调底层云 API 销毁实例。

---

## 五、跨越异构边界：从 SQL 调度跃迁到 CPU/GPU AI 集群

过去两年，数据平台最明显的变化在于：同一套底座不再只跑结构化 SQL，还得同时扛起文档解析、视频抽帧、Embedding 编码、VLM 批量推理和分布式模型训练。顺手把前面打磨成熟的 SQL 调度与 AutoScaling 搬进 CPU/GPU 异构多模态集群时，很快就会撞上四个结构性差异：

![从传统 SQL 一维槽位调度到 AI 时代多维 CPU/GPU 异构调度的范式跃迁](/images/diagrams/sys-sql-to-ai-heterogeneous-scheduling.svg)

正是为了应付这四道新题，云原生批调度栈和分布式多模态执行引擎分化出了非常清晰的分工。

### 1. 集群层多租户调度：Kubernetes + Kueue / Volcano + Karpenter

在集群资源层，三个开源项目各自补上了一块短板。

先看 Kueue，它作为非侵入式准入队列层卡在标准 `kube-scheduler` 之前。没拿到配额的 `Job`、`PyTorchJob`、`RayJob` 全都保持 `Suspended`，不会在集群里撒出一堆碎片 Pod。它靠 `ClusterQueue` 与 `Cohort` 实现跨团队共享和配额借用，并用 `borrowingLimit` / `lendingLimit` 防止激进的小作业团队长期霸占大作业预留资源。面对“碎片小作业饿死多卡大作业”的难题，Kueue 引入了拓扑感知碎片整理抢占：当大作业急需连续 NVLink 或机架拓扑时，主动驱逐占着关键空隙的碎片小作业。

再看 Volcano，它直接替换了批调度内核，原生内置 DRF（Dominant Resource Fairness，主导资源公平）。在 `[CPU, Mem, GPU, VRAM]` 这种多维强耦合资源里，一维 Slot 根本刻画不出异构失衡；DRF 按每个作业占比最高的那一维“主导资源”来算公平份额，把多维账算平了。同时它还提供 `PodGroup` Gang Scheduling（全有或全无的原子准入），避免两个 32-GPU 作业各占 16 张卡后互相死锁。

基础设施弹性层则交给了 Karpenter。它通过 `ProvisioningRequest` 与 Kueue 联动，直接读取 Pending 作业需要的精确卡型（如 H100/B200）、高速互联（InfiniBand/EFA）和 Spot 策略。绕开笨重的传统节点组模板后，能秒级拉起规格刚好匹配的节点。

### 2. 管线内异构流控：Ray Data 与 Daft

K8s 管的是 Pod/Job 级的秒到分钟调度。钻进单条多模态管线内部，真正挡住“快上游把慢 GPU 撑爆 OOM”的，是执行引擎级的细粒度流式背压。关于两者内核的详细对比，可以看 [从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进](/2026/11/20/ray-to-daft-multimodal-engine-evolution/) 和 [LLM 时代的非结构化数据基座：从 Object Table 到 BlobRef](/2026/11/22/object-table-and-blobref-in-llm-era/)。

Ray Data 为每个算子显式维护四维资源预算：`data_cpu_budget`、`data_gpu_budget`、`data_memory_budget` 和 `data_object_store_memory_budget`。再通过细粒度 Generator Backpressure RPC 控流，防止上游对象存储拉取和 CPU 预处理把 Ray 共享内存 Object Store 写爆。

Daft（Swordfish + Flotilla）则用每节点单个常驻 Worker Actor 压平分布式控制面开销。节点内部借助 Rust Push-based 执行器做深度优先（Depth-First）流式调度，叠加严格字节上限和 Out-of-Core Spill。这样一条重型多模态任务就不会同时摊开几百个解码后的巨型中间分区，把同节点其他查询挤死。

### 3. 从 SQL 弹性迁移到 AI 异构弹性的四项必须重塑

如果要在同一个平台上同时承接 OLAP 和多模态 AI 管线，AutoScaling 本身也得完成四项升级。

第一是算力池解耦独立伸缩。绝不能把 CPU 解码清洗池和 GPU 推理池绑在同一组同构节点里等比扩缩，必须按上游字节积压队列和 GPU SM、KV-Cache 水位各自独立弹性，动态对齐两边的吞吐比。

第二是模型权重热池化。拉起一台 GPU 节点再下载加载几十 GB 多模态模型权重动辄几分钟，远慢于无状态 SQL 节点。因此必须配上 GPU Warm Pool 加权重 P2P/RDMA 局域网缓存，同时把 Embedding、OCR、常用 VLM 这些高频基础模型做成公共服务（共享常驻显存 + Continuous Batching）。

第三是字节级背压取代行数队列。多模态解码自带 10–20× 的内存膨胀，调度和流控全程都得以字节配额为准绳。

第四则是把 Graceful Drain 升级为 Checkpoint 抢占续跑。潮汐或 Spot GPU 回收往往只给几十秒通知窗口，没法像短 SQL 那样慢慢等 10 分钟排空。昂贵的 GPU 算子必须内置 Row-Key 级异步幂等 Checkpoint，被抢占后秒级换卡走 `Anti-Join` 续跑，不把 Token 和 GPU 账单重烧一遍。

---

## 六、全景横向对比矩阵与四条架构设计底线

把前面拆解的 9 类系统放进同一张对照表，各家在不同防线上的核心手段就很清楚了：

| 系统 | 准入与排队机制 | 突发大 Query / 异构隔离王牌 | 执行期防爆兜底 | AutoScaling 与冷启动治理 |
| :--- | :--- | :--- | :--- | :--- |
| **StarRocks (V2)** | Leader FE 全局 `SlotManager` + `LogicalSlot`（SWRR / SJF+Aging） | Resource Group CPU 硬限 + Big Query 阈值拦截 + 队列隔离 | Operator Spill + Load Spill + 内存水位熔断 | 队列驱动 CNGroup 水平副本 + Graceful Drain + 一致性哈希 |
| **ClickHouse** | 节点内 `CREATE WORKLOAD` 树形 Fair Sharing（CPU+IO 带宽） | 高低优先级权重抢占 + Cloud **On-Demand Compute 临时借节点** | `MemoryOvercommitTracker` 按优先级限流/牺牲大查 | **Two-Window Recommender**（快扩果断缩）+ 定时扩容 |
| **Snowflake** | 虚拟仓内部并发队列 + Adaptive 自动路由 | **QAS 离群大查旁路卸载至共享 Serverless 池**（Gen2 默认开） | 自动 Spill 至本地 SSD 再至远端对象存储 | Multi-Cluster（Standard/Economy）→ **Adaptive Warehouses** |
| **BigQuery** | 无 FIFO 死队列，**动态 DAG Stage 公平切分 Slot** | **Idle Slot Sharing + 毫秒级无损抢占（大查降速不失败）** | 独立持久化 Shuffle 内存层 + Spill + Max Slot Cap | Baseline + **Fluid Autoscaling** 秒级按需计费 |
| **Databricks Serverless** | **IWM（ML 实时预测内存/CPU/IO）** 智能准入与分流 | 预测分流 + 独立 Cluster 水平隔离 | Photon 内存管理 + 自动磁盘 Spill | **Warm Pool（2–6s 秒级拉起）** + 预测式扩缩 |
| **Trino / Presto** | 树形层级 Resource Groups（并发 + 滑动时间窗累计配额） | 按时间窗动态降权，防小查刷屏与大查霸占 | Memory Pool + Spill + 杀最大内存查询 | 依赖外部 K8s/HPA 联动，缺少原生秒级无损缩容 |
| **Velox (执行内核)** | 上层引擎负责 | 跨 Query 统一内存优先级仲裁 | **Memory Arbitrator 主动抢占 + Spill Reclaim** | 属于单机执行内核原语 |
| **Ray Data / Daft** | 四维预算（CPU/GPU/Mem/ObjStore）+ 深度优先流控 | 节点内有界流式背压 + 算力池物理隔离 | Out-of-Core Spill + Row-Key Checkpoint 续跑 | 依赖 Ray Autoscaler / K8s |
| **K8s (Kueue/Volcano/Karpenter)** | `ClusterQueue/Cohort` 借用 + **DRF** + **Gang 原子准入** | **拓扑碎片整理抢占** + `borrowing/lendingLimit` 防小作业饿死大作业 | Pod OOMKill / Eviction（粗粒度） | **Karpenter + ProvisioningRequest** 按精准卡型拉机 |

顺着整条演进脉络回头看，要搭一套扛得住生产高压的查询调度与弹性系统，其实就守住四条底线。

第一，别把稳定性全押在单一防线上。事前准入最多挡住 80% 的常规过载，剩下 20% 的统计估偏和突发黑天鹅，得靠执行期 CPU/IO 权重树、内存 Spill 仲裁和离群大查旁路卸载联手兜底，把整机 OOM 降级成局部可控的减速。

第二，拿队列背压驱动弹性，用双窗口和热池平衡延迟与账单。CPU 利用率永远慢半拍，排队深度和等待时长才是扩容的真正风向标；同时把“高并发加独立副本（Scale-out）”和“离群大查借算力（QAS / On-Demand）”拆开治理。

第三，把控制面做成轻重分离的软状态。全局强一致队列能根治惊群，但绝不能让它拖慢万级点查的 RTT，也不能把高频 Slot 状态塞进持久化共识日志。吞吐靠 Fast-path 预借解决，容错靠租约心跳加后端硬水位兜住。

第四，跨进 AI 时代后，调度器要从单维槽位升维成“多维拓扑 + 字节背压 + 抢占续跑”。在 CPU/GPU 异构集群里，调度器既要防大任务打爆内存，更要防碎片小作业饿死多卡大作业；既要让不同算力池各自弹性，也要让昂贵的 GPU 算子随时能被抢占、换卡后无损续跑。

---

> **系列关联阅读**
> - 分布式调度器演进：[伏羲（Fuxi）与开源分布式调度器的架构演进](/2026/11/17/fuxi-and-open-source-schedulers-evolution/)
> - 多模态执行引擎：[从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进，以及与 Spark、StarRocks 的深层分水岭](/2026/11/20/ray-to-daft-multimodal-engine-evolution/)
> - 云数仓内核与语义算子：[AI Functions、LLM 数据管线与云数仓引擎内核横评](/2026/11/20/ai-functions-and-llm-data-pipelines/)
> - SQL × LLM 融合架构：[当 SQL 引擎遇上大模型：从黑盒 UDF 到语义融合内核的架构推演](/2026/11/22/sql-llm-fused-engine-architecture/)
> - 非结构化数据基座：[LLM 时代的非结构化数据基座：从 Object Table 到 BlobRef 的查询流转、成本权衡与生态融合](/2026/11/22/object-table-and-blobref-in-llm-era/)
>
> **参考与调研基线**
> - **开源 OLAP 与执行内核公开文档（2025–2026）**：StarRocks 官方文档（Query Queue V2 `SlotManager`/`LogicalSlot`、Resource Group、Operator/Load Spill 与 Shared-Data Warehouse 架构）；ClickHouse 官方文档（`CREATE RESOURCE` / `CREATE WORKLOAD` 调度树、`system.scheduler`、`MemoryOvercommitTracker` 与 ClickHouse Cloud Two-Window Autoscaling / On-Demand Compute 工程博客）；Trino Resource Groups 与 Meta Velox Memory Management / Arbitrator 设计文档。
> - **闭源云数仓公开资料（2025–2026）**：Snowflake（Multi-Cluster Warehouses、Query Acceleration Service 2026 默认开启公告、Adaptive Compute / Adaptive Warehouses）；Google Cloud BigQuery（Editions、Slot Autoscaler、Fair Scheduling、Idle Slot Sharing 与 Preemption 文档）；Databricks（Serverless SQL Warehouses 与 Intelligent Workload Management 架构博客）。
> - **云原生与 AI 异构调度规范**：Kubernetes SIG Scheduling **Kueue**（`ClusterQueue`、`Cohort`、Fair Sharing 与拓扑抢占）与 **Karpenter**（`ProvisioningRequest` / DRA）；CNCF **Volcano**（DRF 与 `PodGroup` Gang Scheduling）；Ray Data 流式执行器与 Daft `Swordfish`/`Flotilla` 公开架构资料。
