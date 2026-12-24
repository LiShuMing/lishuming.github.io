---
title: "从 Fuxi 到现代开源调度器：增量资源协议与透明容错的演进对照"
slug: "fuxi-and-open-source-schedulers-evolution"
date: 2026-11-17T23:15:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 分布式系统
  - 数据库
tags:
  - Fuxi
  - YARN
  - Kubernetes
  - Flink
  - Apache Spark
  - Ray
  - 资源调度
description: "以 VLDB 2014 Fuxi 论文中的增量资源管理协议、Hard/Soft State 分离与 JobMaster 透明容错为坐标，对照剖析 Apache YARN 3.x、Kubernetes（KEP-1287、Volcano、YuniKorn、Kueue、Koordinator）以及 Flink、Spark、Ray 引擎内调度器的演进路径与底层取舍。"
draft: false
toc: true
math: true
---

把一个调度系统放到一万台机器构成的共享集群上，同时扛几十万个并发 Task Instance，最朴素的集中式设计很快会在两个地方露底。

先扛不住的是资源协商与装箱。假设中心调度器只发固定规格的“黑盒容器”（比如 4 核 16 GB，拉起后生命周期内不准改配），又要求每个作业主控每次心跳都上报全量任务需求表。很快，中心节点就会被序列化、锁竞争和资源碎片拖慢。更头疼的是运行时变化：作业算到一半撞上数据倾斜、急需多给一点内存，容器却不能原地扩容，唯一的出路就是杀掉进程重头再算，前面的中间进度跟着一起报废。

另一处硬伤在故障恢复半径。在万级节点集群上，机器掉线、进程 OOM 和网络抖动不是罕见事故，而是每分钟都在发生的日常。如果单台 Worker 挂掉就把整条作业打回原点，长耗时作业的完成概率就会大幅滑坡。要是作业主控（ApplicationMaster / Driver）重启一下，连带杀光几千台健康节点上还在跑的任务，集群更是寸步难行。

早在 2014 年发表的 Fuxi 论文（*Fuxi: a Fault-Tolerant Resource Management and Job Scheduling System at Internet Scale*, PVLDB 2014）里，阿里巴巴已经拆清了这套病根。**中心化粗粒度装箱之所以跑不远，核心是缺少增量动态协商协议，以及主控闪断后的轻量级收编机制。** 有意思的是，把时间拉到 2026 年回头看，开源底座（YARN 3.x、Kubernetes KEP-1287 及批调度器家族）与计算引擎内核（Apache Flink、Apache Spark、Ray）恰好走过了一段漫长的“分治演进”。它们用完全不同的架构拼出了对等解法，也暴露出了依然难跨的工程壁垒。

![Fuxi 增量协议与透明恢复 vs. 开源两级调度架构对应关系](/images/diagrams/sys-fuxi-vs-oss-schedulers.svg)

---

## 一、回到坐标原点：Fuxi（VLDB 2014）的两条内核机制

在和开源栈一一对表之前，得先把 Fuxi 原论文里的机制落回到具体协议和状态所有权上，免得把不同层次的容错混成一团。

### 1.1 增量资源管理协议与动态运行时调整

Fuxi 的角色划分很清晰，共分三层。中心主控是 FuxiMaster（双活热备，靠飞天分布式锁互斥），每个作业配一个独立主控 JobMaster（对应 YARN 的 ApplicationMaster），每台机器上则驻留守护进程 FuxiAgent。

为了撑住数十万并发实例，三方之间不传全量全局快照，而是走一套**增量资源管理协议（Incremental Resource Management Protocol）**。通信时只交换资源变化量（Delta-based Updates），同时在同一个协议里原生表达 CPU、内存、IO 多维资源约束，以及三级数据本地性偏好（`Machine Queue -> Rack Queue -> Cluster Queue`）。顺着这条底子，Fuxi 体系后来又演进出 DAG 2.0（Bubble 模式）、Fangorn（VLDB 2021）与 IPA（VLDB 2022）。这几代扩展让资源配额和并发粒度能照着运行时统计，在阶段边界动态重构。

### 1.2 两层故障域与 Hard/Soft State 剥离

Fuxi 论文里提到的“用户透明容错（User-Transparent Failover）”，并不是一个大而化之的魔法，而是由两套边界清晰、各管一段的机制配合出来的。

第一层针对 Worker 或 Agent 故障。单台机器或 `FuxiAgent` 异常时，`JobMaster` 依托与 `FuxiMaster` 共享的多级黑名单（Machine / Rack / Cluster Multi-level Blacklisting）迅速摘除故障域。随后它只在健康节点上局部重调度受损的 Task Instance，作业主体和 `JobMaster` 自己安然无恙。

第二层才是最见功力的部分：Master 或 `JobMaster` 崩溃时的**活体收编（Live Adoption）**。`FuxiMaster` 绝不把瞬息万变的调度映射表往持久化存储里塞，而是把状态硬劈成两半。需要落盘的叫 **Hard State**，只放作业描述、用户配置和机器黑名单这类低频变化的数据，在作业提交与结束时做轻量检查点。高频跳变的活跃资源分配和实例映射则叫 **Soft State**，完全留在内存里。主备切换时，新 `FuxiMaster` 读完 Hard State，再由各 `JobMaster` 重传 `ScheduleUnit` 与偏好配置、各 `FuxiAgent` 反向汇报本机当前活着的实例列表，在线拼回完整的 Soft State 视图。

同样的思路也落在了 `JobMaster` 上。一旦 `JobMaster` 自己崩了，`FuxiMaster` 会立刻拉起新实例。新 `JobMaster` 先从轻量检查点恢复已完成任务的状态，再直接接管健康节点上还在跑的 Task Instance，既不用重启整条作业，也没浪费健康节点的计算进度。

---

## 二、开源调度生态的四层映射全景

如果去开源世界里找“Fuxi 的替代品”，会发现没有哪一个单品能直接画等号。开源生态把 Fuxi 的能力劈进了两层架构：底层是通用资源调度基座（YARN / Kubernetes + Batch 插件），上层则是 Flink、Spark、Ray 各自维护的计算引擎主控。

| Fuxi 内核机制 | Apache YARN (2.x \(\rightarrow\) 3.x) | Kubernetes 批调度生态 | 计算引擎调度内核 (Flink / Spark / Ray) |
| :--- | :--- | :--- | :--- |
| **中心调度器 (`FuxiMaster`)** | `ResourceManager` (`CapacityScheduler` / `FairScheduler`) | `kube-scheduler` + `Volcano` / `YuniKorn` / `Kueue` | 依赖外部 RM，或由 **Ray GCS** + 节点 `Raylet` 协同 |
| **增量协商与动态调整** | 2.x 固定离散 `Container`；3.x 补齐 **Container Resizing** 与 **Opportunistic Containers** | Pod 长期不可变；**K8s 1.35 GA 的 KEP-1287** 实现容器原地垂直扩缩；**Koordinator** 做节点级超卖 | **Flink `DefaultDeclarativeSlotPool` + `AdaptiveScheduler`**；**Spark `ExecutorAllocationManager`**；**Ray `RequestWorkerLease`** |
| **Task 级局部恢复** | AM 内重调度容器；单 Container 内多 Task 仍会互相牵连 | `Volcano` 声明式 `RestartTask` / `RestartJob` 生命周期策略 | **Flink `RestartPipelinedRegionFailoverStrategy`**；**Spark `TaskSetManager` + Celeborn**；**Ray Lineage 重建** |
| **Master / AM 崩溃接管** | `WorkPreservingAMRestart` 保活容器进程，但应用 AM 难重建在途内存状态 | K8s Controller 重建 Pod，无内建应用态活体收编 | **Flink HA** 回滚至最近 Checkpoint；**Spark Driver** 崩溃通常触发在途 Stage 重算；**Ray Owner** 绑定局部任务 |

顺着这张映射表，下面把“资源动态调配”和“容错收编”这两条主线分别展开，看看开源界十年来是怎么一路补课的。

---

## 三、资源协商与动态调配：开源界如何打破“静态黑盒装箱”？

### 3.1 Apache YARN：从刚性 `ResourceRequest` 到 3.x 的艰难补课

早期 YARN 2.x 一直被诟病为“粗粒度静态分配”，根源就藏在协议和运行时里。`ApplicationMaster` 靠 `AMRMClient` 周期性调 `allocate(float progressIndicator)` 心跳向 `ResourceManager` 要资源，所有配额都被按集群配置的步长（`yarn.scheduler.minimum-allocation-mb` 与 `-vcores`）切成离散方块。容器一旦发下去，内存和核数就被锁死；更现实的是，Java 大数据引擎拿到容器后，通常会在里面起一个固定 `-Xmx` 堆大小的 JVM 进程，物理上也很难再把内存缩回去。

到了 YARN 3.x，社区其实针对性补进了两项很像 Fuxi 思路的特性。一是 **Container Resizing**，允许 AM 通过 `AMRMClient` 发动态扩缩容更新，由 RM 审批后通知 `NodeManager` 在不杀容器的前提下调整配额。二是 **Opportunistic Containers（机会型容器）**，它在 `ContainerRequest` 里把执行类型拆成有稳定保障的 `GUARANTEED` 和见缝插针的 `OPPORTUNISTIC`。节点暂时没空闲承诺配额时，允许先把机会型容器排到 `NodeManager` 本地队列里，尽量吃干碎片算力。

可这两项能力在开源生产里一直叫好不叫座，卡在两处现实约束上。一方面，JVM 堆收缩本就面临棘手的 GC 与内存归还问题。另一方面，`AMRMClient.allocate()` 把心跳、资源申请、状态反馈和容器调整全塞在了同一个 RPC 里。一旦 RM 发生主备切换，在途的 Resize 或 ExecutionType 升级请求很容易和客户端状态机错位，抛出 `InvalidApplicationMasterRequest` 异常，迫使 AM 扔掉追踪状态。

### 3.2 Kubernetes 批生态：用十年拆掉“Pod 不可变”的墙

比起 YARN Container，早期 Kubernetes Pod 的刚性只强不弱：Pod Spec 里的 `resources.requests/limits` 只要完成调度绑定，就是不可变字段。一直走到 2025–2026 年，云原生调度栈靠三个层次的配合，才把动态调配这块拼图补齐。

最关键的突破是 **KEP-1287（In-Place Pod Vertical Scaling）** 落地。历经多个大版本打磨，原位 Pod 垂直伸缩在 Kubernetes v1.33 晋升 Beta，并在 v1.35 正式进入 Stable（GA）。沿着一次真实的数据倾斜扩容看，就能体会它跨出了多大一步。一个跑着 16 GB 内存的计算 Pod 半路撞上倾斜、急需扩到 32 GB 时，控制器不用再删 Pod 重建，而是向 `/pods/<name>/resize` 子资源发一个 PATCH。`kubelet` 核对节点剩余水位够用后，直接调底层 `containerd` 改写容器的 Linux cgroup v2 `memory.max` 上限，再把生效配额写回 `status.containerStatuses[*].resources`。容器里的进程毫秒级拿到新额度，前序状态完好无损。不过最后半公里的约束依然存在：向上扩容易，向下缩难。自带固定 `-Xmx` 堆的 JVM，或者不主动归还缓存的 C++ 分配器，如果进程自己不吐出物理页，底层 cgroup 照样硬压不回去。

在集群编排与队列层，Volcano、YuniKorn 与 Kueue 分工也逐渐清晰。批处理和 AI 训练作业常要多个进程同时就位才能开跑，否则各占一半资源就会互相死锁。Volcano 用 `PodGroup` 补上了这种“要么全给、要么先不给”的 Gang Scheduling 和队列抢占。Apache YuniKorn 把 YARN 式的层级弹性队列和公平性算法搬进了 K8s。Kueue 则把“队列准入控制（`ClusterQueue` / `Workload`）”从 Pod 放置阶段剥离出来。等 KEP-1287 就绪后，它还能盯住容器实际资源变化实时回吐配额，免得因为阶段性波动把整组作业推倒重建。

再落到单机混部场景，Alibaba Koordinator 给出了一套很接地气的解法。企业往往希望把延迟敏感的在线微服务（Latency-Critical, LC）和离线批/AI 作业（Best-Effort, BE）混跑在同一批机器上以提高利用率。Koordinator 在节点侧部署了 DaemonSet 代理 `koordlet`（定位很接近 `FuxiAgent`），持续采样每条指令周期数（CPI）和系统资源停顿指标（PSI）等微架构干扰信号。它把 LC 作业申请了却没用满的资源动态超卖放大（Resource Amplification）给 BE 作业。只要嗅到在线服务有延迟干扰，节点侧就会毫秒级收紧 BE 的 cgroup 配额。

### 3.3 计算引擎层的三种补偿哲学：Flink、Spark 与 Ray

在底层基础设施还做不到细粒度弹性的很长一段岁月里，上层计算引擎只能各显神通，摸索出了三种截然不同的协商模式。

Apache Flink 在理念上最贴近 Fuxi 的增量声明。早期 Flink 也用命令式槽位请求，凑不齐槽位就干等卡死；现代 Flink 转向了**声明式资源管理（Declarative Resource Management）**。`JobMaster` 里的 `DefaultDeclarativeSlotPool` 维护期望槽位池，通过 `ResourceRequirements` 持续向集群管理器申报理想并发与资源范围，再由 `AdaptiveScheduler` 照着实际到位的 Slot 数量动态伸缩作业并行度。这种“声明期望范围、按需异步增量收敛”的节奏，和 Fuxi 增量协议非常投缘。

Apache Spark 走的则是粗粒度 Executor 增减路线。Spark Driver 里的 `ExecutorAllocationManager` 盯着 `TaskSetManager` 的积压时间（`schedulerBacklogTimeout`）和空闲时间（`executorIdleTimeout`），按指数步长向 YARN 或 K8s 增减整颗 Executor 容器。不同阶段如需不同规格的隔离 Executor，再靠 Stage 级的 `ResourceProfile` 来声明。它能很好地承接作业级潮汐伸缩，却没法在同一批进程里原地平滑变形。

到了面向 AI 训练、强化学习和高频动态任务图的 Ray，设计思路干脆跳出了“中心 Master 逐一装箱”的老框架。每台节点上的 `Raylet` 同时管本地调度和 Plasma 对象存储。调用方（Caller）直接给目标 `Raylet` 发 `RequestWorkerLease` 租约请求，优先挑已经持有上游数据对象的节点换取数据局部性；本机没空余时再通过 `Spillback` 溢出到其他节点。租约有效期内，同一个 Worker 进程可以零序列化开销连续吞吐大量微任务。

---

## 四、Failover 的真正分水岭：局部重启易得，无感“活体收编”难求

聊调度器容错时，常能听到一句笼统评价：“某某调度器支持任务级容错，不用重启主控（AM）。”真把这句话放到故障现场掰开看，就会发现“Worker 挂了保 AM”和“AM 挂了保运行中的 Task”，难度完全不在一个量级上。

### 4.1 节点/任务挂了：开源引擎同样无需重启 AM，但隔离粒度有别

在今天的开源引擎里，单个 Worker 或 Task 崩溃早就不会拖垮 AM 或 Driver，真正拉开体验差距的是故障波及面，以及计算与中间状态的耦合程度。

拿 Apache Spark 来说，`TaskSetManager` 遇到单个 Task 失败会自动重调度，Driver 纹丝不动。但传统 Spark 身上背着两处结构耦合。第一，一个 Executor 容器里通常塞着多个并发 Task Slot，单个 Task 触发 JVM OOM 会连坐杀光同容器里其他健康的 Task。第二，Shuffle 中间文件落在计算节点本地盘，只要 Executor 丢失，就会牵连上游 Stage 级联重算（Lineage Recomputation）。直到近年 Apache Celeborn 和 Apache Uniffle 把 Shuffle 外置解耦出来，局面才改观。从那以后，Spark 的任务级 Failover 才算逼近 MaxCompute / Fuxi 依托盘古或独立 Shuffle Service 的低恢复代价。

再看 Apache Flink 的流水线区域恢复。流计算拓扑往往很长，但并不是所有算子都拧成一根绳。上下游之间如果通过阻塞边（Blocking Edge）落盘交接，这道边界就成了天然的故障防火墙。Flink 的 `RestartPipelinedRegionFailoverStrategy` 会先按阻塞边切出最小流水线区域（Pipelined Region）。单个 Subtask 挂掉时，只重启受波及的那一小块子图，无关分支照常运行，同样不必惊动 `JobMaster`。

而在 Kubernetes 控制面，Volcano 支持在作业声明里写精细的事件动作表。比如遇到 `PodFailed` 时，它可以触发 `RestartTask` 而不是 `RestartJob`，把原本只能靠应用层自己兜底的局部恢复下沉进了编排器策略。

### 4.2 主控（AM / JobMaster / Driver）挂了：开源为何很少敢做“活体收编”？

只有当故障直接砸在 JobMaster / ApplicationMaster 自己头上，Fuxi 和开源栈的分水岭才会真正浮出水面。

不妨把一个具体的生产场景搬上白板。一台 200 节点的批处理 Shuffle 作业已经跑完 78%（156 个 Task 完成，44 个正在算数据），就在这时，负责全局协调的 `JobMaster` / `Driver` 宿主机突然断电重启。接下来 30 秒内，四套系统会走出四条完全不同的恢复路径：

- Fuxi（真正的“活体收编”）：`FuxiMaster` 发现原 `JobMaster` 失联后马上拉起新实例。新 `JobMaster` 从轻量检查点读回已完成的那 156 个 Task 记录，同时 44 台健康节点上的 `FuxiAgent` 主动反向汇报本机仍在运行的 `Instance` 语义与进度。新 `JobMaster` 在线把这 44 个活体实例重新挂回状态机——跑完的 78% 和正在跑的 22% 统统保留，业务侧几乎察觉不到主控曾经闪断过。
- YARN `WorkPreservingAMRestart` + Spark（保得住进程壳，保不住内存账）：YARN 从 2.6+ 起就支持工作保留式 AM 重启。AM 崩溃时，RM 不会杀掉那 44 个底层 Container，等新 AM 注册后再把 `containersFromPreviousAttempt` 交还回来。问题在于，YARN 保住的只是操作系统进程壳，保不住应用框架内存里的运行时图状态。新拉起来的 Spark Driver 拿到一堆活着却“失忆”的 Executor，旧 Driver 内存里的 `MapOutputTracker` 分区映射、广播变量和 Stage Attempt 进度已经全丢，多半还是得作废在途 Stage 重算。
- Flink JobMaster HA（用回滚换数学干净）：接班的 Standby JobMaster 从最近一次成功的 Checkpoint 或 Savepoint 恢复状态图，再把所有 TaskManager 的执行进度回滚到检查点屏障。对于追求严格 Exactly-Once 语义的无限流计算来说，回滚重置最稳妥，代价就是放弃在途任务的无损延续。
- Ray（去中心化所有权的硬交换）：为了换取微秒级本地调度，Ray 把任务元数据和调度所有权（Ownership）下放给了发起调用的各个 `CoreWorker`。全局控制存储 GCS 重启不会打断正在跑的 Worker 通信；可如果故障刚好砸在握着这批任务 Ownership 的 Driver/Caller 进程上，它名下的任务子树还是会被连带清理。

把这四条路径排在一起看，原因其实很明白。Fuxi 能把“JobMaster 崩溃后无感收编在途 Task”做成生产常态，靠的是把调度和执行协议绑在同一套受控生态里。具体来说，`FuxiMaster` 只存不可变 Hard State，`FuxiAgent` 精准汇报存活 `Instance` 的业务语义而不是冷冰冰的 PID，`JobMaster` 则围绕批处理确定性 DAG 做轻量任务级检查点。三方咬合，正好跨过了开源世界里“通用底座不理解作业内部 Task 语义”的那道信息鸿沟。

---

## 五、给现代调度系统设计者的四条架构启示

回看 Fuxi 与开源调度栈十余年的演化合流，我觉得有四条经验在今天搭大规模 Lakehouse 和 AI 训练平台时依然非常管用：

1. 把控制面状态劈成 Hard State 与 Soft State：千万别把高频跳变的运行时调度映射塞进 Etcd 或 Raft 这类强一致存储里，集群规模一上万台就会撞上共识写放大墙。静态配置和黑名单轻量落盘，瞬态分布由边缘 Agent 反向心跳实时拼回，是超大规模调度器兼顾高吞吐与秒级主备接管的务实解法。
2. 先把计算和 Shuffle/状态解耦，Failover 才有低成本：MaxCompute 依靠盘古和外部 Shuffle Service，Spark 搭配 Apache Celeborn，Flink 依靠分布式 Checkpoint，背后都是同一条铁律。只要计算容器本地盘还背着丢不得的中间数据，再精细的增量协议和局部恢复都会被级联重算打穿。
3. 基础设施原位弹性正在成熟，应用运行时也得跟上：Kubernetes KEP-1287（v1.35 GA）终于让通用容器跨出了原地垂直扩缩的第一步。但如果上层运行时（尤其是带静态内存池的 JVM 和早期 CUDA 显存分配器）不肯安全释放与重分配内存，底层的 `resize` 原语依然换不来集群利用率。在运行时补齐之前，配合 Koordinator 这类节点混部代理仍然是拉高算力水位的务实选择。
4. 接受分层调度，别再幻想一台全能调度器：今天的集群早就不是单一离线批处理，而是微秒级 AI Actor、分钟级迭代训练、秒级流管道和百 TB 宽表 Shuffle 混在一起跑。更健康的格局是各司其职：用 Kueue 或 YuniKorn 管住跨租户准入与公平配额，用 Volcano 守住 Gang 拓扑和硬件亲和，用 Koordinator 压实单机混部干扰。至于高频细粒度的执行决策，直接还给 Flink `AdaptiveScheduler` 或 `Raylet` 这类引擎内调度内核就好。

---

> 参考资料与公开信息基线
> - Fuxi 与 MaxCompute 演进：Zhuo Zhang et al., *Fuxi: a Fault-Tolerant Resource Management and Job Scheduling System at Internet Scale* (PVLDB 2014) · *Fangorn: Adaptive Execution Framework for Heterogeneous Workloads on Shared Clusters* (PVLDB 2021) · Chenghao Lyu et al., *Fine-Grained Modeling and Optimization for Intelligent Resource Configuration in Big Data Processing* (PVLDB 2022) · 本站 [maxcompute-deep-dive](https://github.com/LiShuMing/xlab/blob/main/docs/systems/maxcompute/maxcompute-deep-dive.md) 基础笔记。
> - 开源调度与计算内核官方文档及架构：Apache Hadoop YARN (`AMRMClient` `allocate()` 协议、Container Resizing、Opportunistic Containers `GUARANTEED`/`OPPORTUNISTIC`、Work-Preserving AM Restart) · Kubernetes KEP-1287 (*In-Place Pod Vertical Scaling*, Beta in v1.33 / GA in v1.35) · Volcano (`PodGroup`、`RestartTask`/`RestartJob`) · Apache YuniKorn · Kueue (`ClusterQueue`、`Workload`) · Koordinator (`koordlet`、Resource Amplification) · Apache Flink (`DefaultDeclarativeSlotPool`、`ResourceRequirements`、`AdaptiveScheduler`、`RestartPipelinedRegionFailoverStrategy`) · Apache Spark (`TaskSetManager`、`ExecutorAllocationManager`、`ResourceProfile`) · Ray (`Raylet`、`RequestWorkerLease`、Ownership Model & GCS HA)。
