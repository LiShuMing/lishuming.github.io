---
title: "从芯片到数据中心：2026 AI Infra 与现代系统技术雷达"
date: 2026-09-10T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "system-ai-infra-hardware-distributed-systems-2026"
categories:
  - 分布式系统
tags:
  - AI Infra
  - 系统架构
  - CXL
  - GPU
  - 分布式系统
  - LLM Serving
  - 数据库
description: "从芯片算力、HBM 带宽、机架互连与供电散热的增速剪刀差出发，串联 2026 年先进封装、CXL 池化、集合通信编译、微秒级存储 I/O、LLM Serving 与异构数据库执行引擎的底层演进脉络。"
draft: false
toc: true
math: true
---

拿一块最新一代的加速卡跑混合专家模型（MoE）在线推理，或者跑一条分布式分析查询，盯一眼监控面板，常会看到一个反直觉的画面。卡上的矩阵计算单元每毫秒能吞吐数万亿次低精度乘加，可在真实的墙钟时间（Wall-Clock Time）里，核心却有大半段在空等。

它在等什么？逐字自回归解码（Decode）的时候，卡在显存上，等着 HBM 把历史 KV Cache 喂进寄存器。跨机专家路由（`All-to-All`）的时候，卡在网卡队列里，等着拥塞链路上的长尾分片传回来。一旦显存水位告急触发换出（Spill），还得退到慢上几个数量级的 PCIe、CXL 或远端 NVMe-oF，等状态一趟趟搬回来。

这种“算得飞快，却喂不进嘴边”的错位，根源在于过去十年硬件演进拉出的物理剪刀差。芯片的张量算力（FLOPS）翻了几个数量级，片上高带宽显存（HBM）的容量与带宽增速远远落后。再往外走，跨卡 Scale-up（NVLink/PCIe/CXL）与跨机 Scale-out（RDMA/Ethernet/IB）互连带宽又慢了一截，机架级供电与液冷散热更是撞上了硬天花板。

当“算得多快”让位于“数据能不能按时送到”，过去那种把硬件当成均质黑盒、上层软件只管写逻辑的分层方式就兜不住了。现代系统软件正在围绕**数据位置与搬运半径**重新组织。上层的 Query Engine、AI Runtime 与 Data Runtime 不再各自盲跑，而是经由统一的 Scheduler、Compiler 与 Memory Manager 协同调度。它们直接看懂整座机架的物理拓扑：里面由 `CPU`、`GPU`、`DPU/NIC`、`CXL` 与 `NVMe` 经 `PCIe / NVLink / Ethernet / InfiniBand` 互联而成。

整理 2026 年芯片封装、CXL 内存池化、拓扑感知集合通信，以及 Prefill/Decode 分离、动态存储轮询与异构数据库计划器这几批代表工作时，我注意到一个共通点。大家看似各攻一摊，其实都在不同的物理半径上修补同一组约束，也就是带宽与延迟比值（Bandwidth-Latency Ratio）。下面顺着“芯片与封装 → 内存层次 → 互连网络 → 存储与内核 → AI 与数据库运行时 → 技术评估闭环”这条线，把这张跨层账本完整串起来。

---

## 一、物理瓶颈总账：从先进封装到机架的时延域与供数上限

现代数据中心里早就没有一块均质的“内存”，也没有一张透明的“网络”，有的是一层层嵌套的**时延域（Latency Domain）与带宽墙**。从紧贴计算核、带宽达数十 TB/s 的寄存器和片上 SRAM 往外走，每跨出一道封装或机箱边界，供数速度都会往下掉一截。

具体看这条逐级下降的台阶。最靠里的是板载 `HBM3e`（约 3–8 TB/s），往外是机内 `NVLink` 与 `CXL` 内存池（百 GB/s 至 ~900 GB/s）。再跨出节点进入 `RDMA RoCEv2 / InfiniBand`（约 50–100 GB/s），最后退到微秒级的本地 `NVMe` 与远端解耦存储。套用衡量计算与访存平衡的 Roofline 模型来看，只要工作集被挤出更靠里的层级，瓶颈就会顺次切换。负载会先后跨过算力受限（Compute-Bound）、显存带宽受限（Memory-Bound）和跨网受限（Network-Bound）三道拐点：

![从芯片片上 SRAM 到数据中心存储的带宽与时延层级](/images/diagrams/sys-ai-infra-bandwidth-hierarchy.svg)

同样一份中间状态，不管是数据库的 Hash Table 分区，还是大模型的 KV Cache 块，最后落在哪一级台阶，直接决定了算法在物理上能不能跑通：

| 数据驻留位置 | 核心物理优势 | 核心物理代价 | 上层运行时必须感知的属性 |
| --- | --- | --- | --- |
| **CPU Cache（L1/L2/LLC）** | 纳秒级超低时延 | 容量极小、并发流极易冲刷 | 缓存行局部性、分支可预测性与硬件预取 |
| **Local DRAM** | 百 GB 至 TB 级通用容量 | 跨 Socket NUMA 惩罚与通道争用 | NUMA 归属、大页（Hugepage）放置与并发访存带宽 |
| **GPU HBM** | TB/s 级超高带宽、紧贴算力核 | 昂贵且单卡容量受限 | Batch 大小、权重精度与 Tensor / KV 生命周期 |
| **Peer GPU Memory** | 借高速互连扩展可用显存池 | 受限于跨卡拓扑跳数与集合争用 | NVLink / NVSwitch 物理路径与张量/专家并行切分 |
| **CXL Memory** | 突破单机内存插槽上限、可池化 | 时延约为本地 DRAM 的数倍 | 冷热页识别、跨主机共享边界与链路故障域 |
| **RDMA Remote Memory** | 跨机内存直通、绕过远端 CPU | 微秒级基线时延与网络拥塞抖动 | 路由轨道（Rail）、内存注册（Pinning）、流控与重试 |
| **Local NVMe** | TB 级低成本持久化容量 | 微秒级介质时延与内核栈固定开销 | 队列深度、轮询（Polling）与中断动态切换 |
| **NVMe-oF / 对象存储** | 存算彻底解耦、弹性扩缩容 | 尾延迟放大、API/链路争用 | 数据局部性缓存、攒批粒度与端到端反压（Backpressure） |

把这张层级表写成端到端执行账单，任何算子或推理步骤的开销都由六笔账构成。当计算与通信能通过流水线重叠时，总耗时取决于没被掩盖住的那条关键路径：

$$C_{\text{op}} = C_{\text{compute}} + C_{\text{move}} + C_{\text{queue}} + C_{\text{sync}} + C_{\text{spill}} + C_{\text{recovery}}$$

这六项里，跨边界数据搬运项 \(C_{\text{move}}\) 最不能拿静态平均值糊弄过去。它必须顺着数据真实经过的每一段物理链路 \(e\)，把固定时延 \(L_e\) 和有效带宽耗时一段段累加上去：

$$C_{\text{move}} = \sum_{e \in \text{path}} \left(L_e + \frac{\text{Bytes}_e}{\text{BW}_e \cdot \text{Util}_e}\right)$$

这两条式子正好解释了近两年芯片设计的一个明显转向：边界已经从“单颗裸片（Compute Die）”外扩到了**整机乃至整机架协同**。翻开 [Hot Chips 2026 官方议程](https://hc2026.hotchips.org/)，各家硬件厂商给出的思路都很一致。从 NVIDIA Vera CPU 与 Rubin GPU、AMD MI400 系列、Intel Diamond Rapids，到 Fujitsu MONAKA、Arm Chiplet 服务器 SoC，再到 AI/HPC 定制智能网卡，大家都没有指望单靠缩微晶体管去喂算力单元。现代加速器交付的其实是一个整机架系统，打包了 `Compute Die + HBM 堆叠 + I/O Die + 硅中介层先进封装 + Scale-up 高速域 + 供电液冷包络`。

所以在架构评审里拿到新一代 CPU 或 GPU 的规格表时，千万别只盯着发布会上的峰值算力（Peak FLOPS）。系统真正能兑现的有效吞吐，永远受制于最短的那块木板：

```text
Useful Throughput = min(算子有效计算吞吐, HBM 供数带宽, 集合通信推进速率, 调度器组批效率, 机架供电与散热上限)
```

把纸面算力落到工程地面上，通常要把七个具体问题逐一问清。先看算力与显存：支持哪些低精度格式、真实 Kernel 利用率多少，HBM 的容量与带宽比装不装得下目标上下文，Chiplet 封装有没有切碎访存一致性域。再看互连与能耗：单机架高速 Scale-up 域能装多少张卡，跨机 Scale-out 配几张网卡，每生成百万 Token 或跑完复杂查询烧多少焦耳电能。最后还要确认工具链：编译器与 Profiler 能不能把这些硬件特性真正暴露给上层软件。

---

## 二、内存墙与 CXL 语义：当容量池化改变访存时延、线程调度与机架拓扑

算力一路往上走，最先撞上的硬边界是内存容量与成本。GPU 上的 HBM 带宽极高，但单价贵、容量紧。通用服务器里的本地 DDR5 DRAM 又常被插槽上限和固定配比锁死，结果一边是节点内存撑爆 OOM，另一边隔壁节点却空着一半内存用不上。

Compute Express Link（CXL）就是为了拆掉这堵单机容量围墙而设计的。它在物理层上复用了 PCIe 通道，并构建出 `CXL.io`、`CXL.cache` 与 `CXL.mem` 三套子协议。按照 [CXL 3.0 规范](https://computeexpresslink.org/wp-content/uploads/2024/02/CXL-3.0-Specification.pdf)，CXL 不仅能在单机上挂内存扩展卡，还能通过交换机（Switch）把多台机器的内存做成共享池（Memory Pooling），并提供硬件一致性共享。[Linux CXL 驱动子系统](https://docs.kernel.org/driver-api/cxl/linux/cxl-driver.html)也已经把 CXL Memory Device、Decoder、Region 与 DAX 设备接进了内核管理模型。

不过，要是上层软件把 CXL 内存当成“插上就能走普通 `malloc` 的便宜本地 DRAM”，一上生产就会吃亏。因为访问 CXL 要穿过 PCIe 物理层与控制器队列，**它的随机访存延迟通常是本地 DRAM 的 3 倍甚至更高**。此外，跨主机借用容量还带来了多机隔离问题，以及交换链路断连后的故障爆炸半径。因此，清醒的内存分配接口不能藏着底层差异，得把物理契约直接暴露给运行时：

```text
allocate(size, latency_class, bandwidth_class, sharing_scope, durability, migration_policy)
```

既想吃到 CXL 的容量红利，又想压住高时延和交换机成本，该怎么办？2026 年两篇系统顶会论文分别从软件调度和物理布线两条路给出了很有意思的解法。

第一条路是用**极细粒度的线程调度**把访存停顿藏起来。[LiteSwitch（OSDI 2026）](https://www.usenix.org/conference/osdi26/presentation/li-nanqinqin)直面 CXL 延迟超过本地内存 3 倍以上的现实。单线程死等一条远端缓存行返回，CPU 流水线往往白等几百纳秒。与其干等，不如通过软硬件协同实时识别出 CXL 远端访存造成的停顿（Stall），在 20 纳秒以内切去跑同核上的另一个就绪线程。论文实验显示，当单核有充足的可运行并发任务时，这套切换最多能挽回 80% 因 CXL 额外延迟损失的吞吐。这也改写了我们对调度器的老印象：未来操作系统和协程调度器不能只懂“时间片用完”或“I/O 阻塞”，还要看得出当前线程卡在哪一层内存墙上。当然，这套机制也有前提：如果业务缺乏并发就绪任务、频繁切换把 L1 Cache 冲干净，或者链路带宽本身已经打满，光靠切线程是救不回来的。

第二条路则直接动到了**机架物理连线拓扑**，目标是省掉昂贵的全互连 CXL 交换机。[Octopus（NSDI 2026）](https://www.usenix.org/conference/nsdi26/presentation/zhong)质疑了一个默认前提：做内存池真的非得买高端口数的 CXL Switch 把所有服务器连成全网吗？他们换用低端口数的 CXL 内存设备，把服务器直连成稀疏拓扑（Sparse Topology），让紧耦合节点聚成几个低时延通信岛（Island），在共享率和直连低延迟之间取折中。在三节点硬件原型和 96 台服务器模拟中，这种拓扑上的机架内 RPC 比同机架 RDMA 快 3.2 倍，比经 CXL Switch 转发快 2.4 倍，整机群净成本还能省下 3%–5.4%。背后的道理很清楚：一旦内存成了跨节点的网络化资源，“哪台机器和哪块内存池直连、跨岛要跳几跳”就不再只是机房布线图，而成了运行时决定数据放哪儿、算子迁去哪儿的核心输入。

把 HBM、本地 DRAM、CXL 与 NVMe 摆在同一张表里对照，一个趋势很明显。现代数据库 Buffer Manager 和大模型 KV Cache Manager，正在收敛成同一套按热度与复用率驱动的状态分层模型：

| 核心状态对象 | 契合的物理层级 | 背后的带宽与时延权衡机制 |
| --- | --- | --- |
| **高频探测 Hash 表 / 活跃 Attention 热块** | GPU HBM 或 Local DRAM | 随机与高并发访存极度敏感，3 倍延迟惩罚会直接击穿关键路径 |
| **温冷数据库分区 / 低频二级索引页** | CXL Memory | 容量需求大、命中频次低，省下的本地 DRAM 可让位给热算子 |
| **长会话历史 KV Cache 温冷块** | Host DRAM 或 CXL Memory | 随多轮对话或 Agent 思考步骤呈阶段性唤醒，可提前异步预取回 HBM |
| **训练 Checkpoint / 不可变列存段（Parquet/SST）** | Local NVMe / NVMe-oF | 顺序大块吞吐与断电持久性优先，无需占用字节寻址内存总线 |
| **跨机共享协调元数据 / 分布式锁表** | CXL 共享岛或 RDMA 内存 | 视共享主机跨度与硬件一致性开销在直连 CXL 与 RDMA 间权衡 |

---

## 三、互连墙与集合通信编译：从静态带宽公式到倾斜与拓扑协同

算清了单机与内存池里的分层账，只要负载跨出单机边界，系统马上会撞上第二道硬约束：多机多卡之间的互连带宽落差与流量倾斜。

过去给分布式数据系统写代价模型，大家习惯用一条极简的线性公式估算网络开销：

$$C_{\text{network}} = \text{latency} + \frac{\text{bytes}}{\text{bandwidth}}$$

放到今天的 AI 集群和并行分析引擎里，这条静态公式几乎处处失准。问题首先出在两级物理拓扑的落差上。机内 8 张（或机架内数十张）GPU 之间走的是数百 GB/s 的 NVLink / NVSwitch 全互连高速域。可一旦跨出节点走 RoCE 或 InfiniBand，单卡分到的网卡出口带宽往往掉下一个数量级。

更麻烦的是，跑在这两级拓扑上的流量往往很不均匀。在 MoE 模型的专家分发（Dispatch）与合并（Combine）阶段，或者分布式数据库的倾斜大表 `Shuffle / Exchange` 阶段，动态路由都会制造热点。大量发送方同时涌向少数热门专家或热点分区的网卡队列，形成多对一打满（Incast）。队列一堵，就容易撞上等价多路径路由（ECMP）的哈希碰撞，甚至把无损网络里的优先流控（PFC）反压一路传回去。结果几百张早就算完的 GPU 集体停下来，干等最慢的那条链路。

在这样的环境下，集合通信（Collective Communication）没法再靠写死的 Ring 或 Tree 静态模板通吃天下。它正在演变成一门结合实时消息矩阵与物理拓扑的**通信编译**技术。

[FAST（NSDI 2026）](https://www.usenix.org/conference/nsdi26/technical-sessions) 在 H200 与 MI300X 集群上优化 MoE `All-to-All(v)` 通信，就是一个很直观的例子。面对动态 Token 路由倾斜、两级带宽差和跨机 Incast，它没有让每张 GPU 各自往跨机网卡硬发。相反，它先借着机内充裕的高速互连做一轮本地再平衡（Intra-server Rebalancing）。把出节点的流量削峰填谷整理成均衡的一对一调度之后，跨机长尾等待就被压平了。细想一下，这和分布式数据库执行引擎在线重平衡倾斜 `Exchange` 分区是一回事，只是搬运的包裹一个叫 Token，一个叫 Tuple Batch。

放到千卡级分布式训练里，经典的 3D 并行切分也严格卡在这两级拓扑上。每层都要高频同步的张量并行（TP `AllReduce`）必须留在机内 NVLink 高速岛里。跨节点链路只承载两类通信：一类是流水线并行（PP）在微批次边界的点对点传递，另一类是能和反向计算重叠的数据并行或分片优化器同步（DP / ZeRO / FSDP 的 `ReduceScatter` 与 `AllGather`）。

容错设计也跟着内存层次一起变了。为了避免单张卡掉线就拖停全集群、干等冷存储重新加载，训练快照会先以毫秒级异步拷贝写进主机 DRAM 或 CXL，再后台慢慢刷盘；一旦出故障，接管节点直接从存活对等节点的内存里拉回状态：

![分布式 3D 并行通信拓扑映射与异步内存容错恢复](/images/diagrams/sys-distributed-parallelism-faults.svg)

这也解释了为什么选型集群网络（InfiniBand、RoCEv2 还是新一代增强型 AI 以太网）时，光比交换机端口线速远远不够。工程团队必须把整条数据路径放进下面七个维度里联合实测：

| 评估维度 | 必须用目标负载实测回答的工程问题 |
| --- | --- |
| **端到端时延分布** | 几十字节的控制信令、几十 KB 的稀疏专家包与上百 MB 的全量同步各自延迟如何？ |
| **多流并发有效吞吐** | 在真实 `AllReduce / All-to-All` 并发冲击下，有效带宽利用率（Goodput）能剩多少？ |
| **拥塞控制与抗倾斜** | 遭遇突发多对一 Incast、热点路由与长短流混跑时，尾部完成时间会不会雪崩？ |
| **无损依赖与故障爆炸半径** | 若依赖 PFC / ECN 无损配置，单张故障网卡死锁或参数失配会不会引发全网头阻塞（HoL Blocking）？ |
| **轨道（Rail）与收敛比** | GPU 与 NIC 比例如何配对？叶脊网络（Leaf-Spine）超额订阅比（Oversubscription）如何影响跨轨任务？ |
| **运维可观测性** | 出现微突发丢包或链路降速时，能否在秒级定位到具体队列、光模块与受影响的通信组？ |
| **上层生态耦合度** | 主流集合通信库（NCCL/RCCL）、RDMA 动词接口与分布式存储栈能否开箱跑满？ |

---

## 四、存储供数与 Linux 内核落地：当微秒级介质撞上软件栈与网络流控

沿着数据供给链再往外退一步，到了持久化存储和操作系统层，上演的其实还是同一出戏。当 NVMe SSD 乃至 CXL SSD 把底层介质的访问延迟压进个位数微秒之后，过去藏在水面下的 Linux 内核软件栈开销和存储网络争用，一下子浮上来成了主要耗时。

先看单机内核 I/O 完成路径的两难选择：

```text
传统中断模式（Interrupt）：提交请求 → 线程休眠让出 CPU → 硬件完成后发硬中断 → 唤醒调度 → 完成处理
纯忙轮询模式（Polling）  ：提交请求 → 线程独占 CPU 死循环轮询完成队列 → 零唤醒延迟立刻返回
混合自适应模式（Hybrid） ：提交请求 → 先短暂休眠或短轮询 → 结合负载压力动态切换中断与轮询
```

走中断省了 CPU，可一次睡眠唤醒加上中断上下文切换，动辄花掉好几微秒，把高速 SSD 的延迟优势吃掉一大半。改用纯忙轮询能把尾延迟压下来，可只要机器 CPU 忙起来，轮询线程就会跟前台计算抢核。[UnICom（FAST 2026）](https://www.usenix.org/conference/fast26/presentation/pan) 的实测结果很直接：在高性能 SSD 与 CXL SSD 上，内核 I/O 软件栈开销最高能占到总延迟的 50% 左右。为此，论文设计了 `TagSched`、`TagPoll` 与 `SKIP` 机制，把“中断还是轮询”从写死的启动参数改成了动态策略，随时根据 CPU 压力、队列深度和延迟目标（SLO）切换。放到数据库和 AI 数据加载里，道理完全一样。前台在线点查值得花一点短轮询来保住 P99。后台大批量的 LSM Compaction 或 Checkpoint 刷盘，则应该退回中断批处理，把 CPU 留给主业。

当存储再跨过网络，做成存算分离的 **NVMe-oF（NVMe over Fabrics）** 之后，存储队列就和网络流控紧紧绑在了一起。[Co-Designing Traffic Control with NVMe-oF（NSDI 2026）](https://www.usenix.org/conference/nsdi26/presentation/wang-chendong) 对比了带交换机的 Switched SAN 与无交换机直连的 Switchless SAN。作者把解耦存储的流量控制拆成多路径选择、带宽分配和队列调度三件事来联合设计。论文的结论很实用：哪怕省掉昂贵的高端口存储交换机，只要配上负载感知的多路径 I/O 调度，同样能压住读写干扰，拿到接近交换网的吞吐和更低的延迟。

说到底，任何硬件新特性要从论文原型变成生产里可控的能力，都得过 Linux 内核与系统软件层的三道关：

1. **异构内存拓扑与热度感知**：持续跟踪 [Linux CXL 驱动框架](https://docs.kernel.org/driver-api/cxl/)和数据访问监控工具 [DAMON](https://docs.kernel.org/mm/damon/) 的进展。核心是看清内核暴露了哪些物理距离（Locality）信息，以及页冷热晋升/降级（Page Promotion/Demotion）、大页拆分、显存与主存的一致性锁页（Pinning），究竟该由内核自动兜底，还是交给用户态自己管。
2. **多租户隔离与压力反压信号**：在混部环境里，除了看 `cgroup v2` 给 CPU、内存和块 I/O 划的配额，更要看压力失速信息（PSI，Pressure Stall Information）能不能实时喂给上层的准入控制器（Admission Control）。至于 GPU、RDMA 网卡与 CXL 通道，目前仍需持续观察它们何时能补齐与 CPU 对等的细粒度隔离原语。
3. **内核旁路（Kernel Bypass）的全生命周期总账**：评估 `io_uring`、XDP/DPDK、RDMA 或 GPUDirect Storage 时，不能只看热循环微基准的漂亮数字。内存提前注册与锁页耗时、容器安全边界、网卡重置时的慢路径回退，以及进程崩溃后的物理资源回收，才是决定生产可用性的隐性大账。

---

## 五、LLM Serving：受限于显存与带宽比的“状态密集型执行引擎”

如果把前面四节聊过的算力/显存剪刀差、多级内存墙、跨机互连倾斜与内核调度放进同一个放大镜里看，2026 年最集中的试验场就是大模型在线推理引擎（LLM Serving）。

很多人一开始觉得推理服务无非是“包一层 HTTP 接口调一次 GPU 矩阵乘”。真上线扛高并发后才会发现，一次请求要走过一条很长的状态流水线。它先过准入控制、分词和前缀缓存匹配，再做计算密集的预填充（Prefill）并分配 KV 显存块。随后进入吃显存带宽的逐词解码（Decode）和采样流式返回，显存不够时还得抢占换出。全程都压着首字延迟（TTFT）与字间延迟（ITL）两条尾延迟 SLO 红线。把它和我们熟悉的数据库内核摆在一起，对应的几乎全是同一批调度难题：

| LLM Serving 推理运行时 | 现代数据库执行引擎 | 底层同构的系统调度难题 |
| --- | --- | --- |
| 在线推理请求（Request） | SQL 查询（Query） | 准入控制（Admission Control）、多租户配额与超时取消 |
| 动态 Token 组批（Batch） | 向量化批处理（VectorBatch） | 攒大批量提硬件利用率 vs 控制排队等待保延迟 |
| **KV Cache 显存池** | **Buffer Pool / 算子状态存储** | 容量封顶下的块映射、命中复用、冷热淘汰与跨层换出 |
| 共享前缀缓存（Prefix Cache） | 物化视图 / 公共子表达式缓存 | 跨请求等价匹配、命中省算力收益 vs 占用宝贵缓存配额 |
| **Prefill（预填充阶段）** | 全表扫描 / Hash Build / JIT 编译 | 算力密集（Compute-Bound），高并行但易阻塞短任务 |
| **Decode（自回归解码阶段）** | 依赖前序状态的流式迭代算子 | **显存带宽受限（Memory-Bandwidth-Bound）**，输出长度事先未知 |
| Continuous Batching | Morsel-Driven 动态任务窃取 | 消除短请求干等长请求的填充气泡，让计算单元持续满载 |
| 张量 / 流水线 / 专家并行 | 分布式物理执行计划（MPP Plan） | 算子切分收益 vs 跨卡/跨机集合通信与倾斜同步代价 |
| 请求抢占换出（Preemption） | 大查询挂起落盘（Spill / Suspend） | 显存撑爆时如何以最低代价保全已算出的中间进度 |
| SLO 约束下的有效吞吐（Goodput） | P99 延迟红线下的最大 QPS | 违背 TTFT/ITL 红线的废吞吐毫无商业价值 |

顺着“HBM 容量紧张、Decode 阶段卡在显存带宽”这两条硬约束往下推，推理架构近年连迈的三步其实都非常顺理成章。

第一步，是**把连续显存切碎做虚拟化寻址**。推理开始前，谁也不知道这条请求最后会吐出多少个 Token。早期做法是按最大上下文长度提前占住一大块连续显存，结果大量空间闲置，还会留下一堆用不上的外部碎片。vLLM 提出的 [PagedAttention](https://arxiv.org/abs/2309.06180)（及[项目架构解析](https://vllm-project.github.io/2023/06/20/vllm.html)）借用了操作系统的页表思路：把逻辑上连续的 KV 序列切成固定大小的块（Block），离散映射到物理显存池里的任意空位上：

```text
请求 A 的逻辑 KV 块：  [A0] [A1] [A2] [A3]
                        │    │    │    │
                        ▼    ▼    ▼    ▼
GPU 物理显存块池：     [A2] [B0] [A0] [空闲] [A3] [A1]
```

切块映射解决碎片只是起点。一旦有了块级页表，多轮对话的公共系统提示词，或者 Agent 反复读取的代码库上下文，就能靠写时复制（Copy-on-Write）零拷贝共享物理块。等长上下文和多轮 Agent 普及起来，单卡 HBM 还是装不下海量历史会话，KV Cache 便自然外溢成一条六层存储瀑布：`GPU HBM → 同机/同轨对等 GPU 显存 → Host DRAM → CXL 内存池 → 本地 NVMe → 远端分布式 KV / 对象存储`。到了这一步，淘汰策略不能再靠简单的 LRU 拍脑袋，每一层都要算一笔比价账：把旧 KV 块从远端拉回 HBM 的耗时，跟干脆重跑一遍 Prefill 算出来的耗时比，到底谁更划算？搬运过程又能不能和上一层的矩阵计算重叠（Overlap）起来？

第二步，是**把性格相反的 Prefill 和 Decode 拆开部署（P/D 分离）**。长 Prompt 进来做 Prefill 时会一下吃满算力核，如果和正在平稳吐字的几十个 Decode 请求挤在同一张卡上，Decode 的字间延迟（ITL）很快会被拉爆。把两者拆到独立计算池后，各自可以按需扩缩容，也能选不同的并行策略。就像 [NVIDIA Dynamo 解耦推理架构文档](https://docs.nvidia.com/dynamo/dev/kubernetes/disaggregated-serving/overview)展示的那样，Prefill 节点算完首轮后，会经零拷贝高速通道把 KV Cache 推入 Decode 节点的 HBM 块表。机内走 NVLink 或 CUDA IPC，跨机走 RDMA。这套传输同时接通了下层的 `Host DRAM / CXL → 本地 NVMe → 远端共享 KV 池`，把全局前缀命中与冷热换出连成一体：

![Prefill / Decode 解耦推理与多级 KV Cache 状态瀑布](/images/diagrams/sys-pd-disaggregation-kvcache.svg)

不过 P/D 分离绝不是开了就赚的免费午餐，它受制于一条很硬的收支不等式：

$$\text{Benefit}_{\text{阶段解耦消除干扰与异构扩缩容}} > \text{Cost}_{\text{KV 跨网传输}} + \text{Cost}_{\text{二级路由开销}} + \text{Cost}_{\text{双池负载失衡空转}}$$

如果面对的是短 Prompt、小模型、低并发，或者集群本来就没有 RDMA 高速互连，搬运整份 KV Cache 的网络耗时加上双池配比失衡带来的空转，很容易反超解耦收益。在这些场景里，老老实实单池混跑（Aggregated Serving）反而更快更省。

第三步，则是往更细的死角里抠：细粒度抢占、冷启动供数，以及同底座微调模型之间的状态共享。NSDI 2026 上的三篇工作恰好各补了一块拼图：

- [FastServe（NSDI 2026）](https://www.usenix.org/conference/nsdi26/presentation/wu-bingyang) 解决长请求霸占队列、饿死短请求的问题：它把抢占粒度压到单步迭代（Token 级），用跳级多级反馈队列（Skip-Join MLFQ）做调度，并把挂起请求的 KV 状态在 GPU 与主机内存之间异步流水换出换入，用计算掩盖 PCIe 搬运，在论文负载下拿到最高 6.1 倍的有效吞吐提升。
- [HydraServe（NSDI 2026）](https://www.usenix.org/conference/nsdi26/presentation/lou) 针对 Serverless 大模型拉起时的“供数风暴”：通过提前将权重分片分散到多台服务器、流水重叠 Worker 初始化步骤，再配合网络感知的 GPU 放置避免多实例同抢一张网卡，把冷启动耗时压低了 1.7–4.7 倍。
- [DroidSpeak（NSDI 2026）](https://www.usenix.org/conference/nsdi26/presentation/liu-yuhan) 探索同底座微调（Fine-tuned）模型变体之间的 KV 复用：当多个专精 Agent 共享同一底座架构和上下文时，无需从头重算全部 KV，只选择性重算少数敏感层，其余层跨模型复用并流水加载，在保住生成质量的前提下实现最高 4 倍吞吐和约 3.1 倍的 Prefill 加速。

---

## 六、反哺数据库执行引擎：驻留边界、非线性硬约束与状态汇合

看完 AI Infra 如何被硬件边界倒逼着重构，再回头看我们熟悉的分析型与事务型数据库内核，就会发现传统查询优化器的几个老假设也该刷新了。

之前我在[《Hash 还是 Sort：从优化器决策到运行时自适应》]({{< relref "2026-09-10-dive-hash-sort-strategy.md" >}})里拆过，在单机和常规分布式环境下怎么权衡数据有序性与分区属性。可一旦数据库接进 GPU 协处理、CXL 扩展内存或 NVMe-oF 存算分离等异构硬件，原来的属性就不够用了。优化器跟踪的**物理属性（Physical Property）**不能只记分布和排序，必须扩成包含设备驻留与故障边界的多维向量：

```text
PhysicalProperty {
  distribution,      // 哈希分片 / 范围分片 / 广播
  ordering,          // 局部或全局排序键
  device,            // CPU / GPU / SmartNIC
  memory_tier,       // HBM / Local DRAM / CXL / NVMe
  data_residency,    // 编码格式（字典/Selection Vector）是否已就绪驻留于目标设备
  network_domain,    // 同 NUMA / 同 NVLink 岛 / 跨机架 RDMA
  fault_domain,      // 池化设备或远端节点失效时的重算边界
  latency_slo        // 在线交互查询 vs 后台批处理报表
}
```

举个最容易踩的坑。单测一个 GPU Hash Join 算子，内核跑得能比 CPU 快十倍。可放进真实的复杂 SQL 里，上游字符串正则过滤不支持 GPU，下游自定义窗口聚合也不支持 GPU。于是数据得先走 PCIe 拷进显存建表探测，算完再走 PCIe 拷回主存并重新解码字典列。来回两趟总线搬运加上 Kernel 启动开销，把算子省下的几毫秒吃得一干二净，端到端反而不如留在 CPU 本地跑一套紧凑的向量化 Radix Join。所以异构加速真正的胜负手，从来不是给单个算子打上 `GPU=true` 标签，而是拉长数据在同一高带宽域里连续驻留（Pipeline Residency）的算子链条。

与此同时，优化器沿用了几十年的线性加权标量代价模型（\(Cost = w_c C_{\text{cpu}} + w_i C_{\text{io}} + w_n C_{\text{network}}\)），在现代硬件的悬崖效应面前也越来越不顺手。HBM 只要差 10 MB 没装下就会触发 Spill，网卡利用率一过拐点队列就开始雪崩，首包响应一跨过 SLO 红线体验就垮了。这些都不是平滑涨一点分数，而是执行模式直接跳变。更务实的规划方式，是**先用硬容量和安全带宽卡死可行域，再在可行计划里权衡延迟、成本与能耗**：

$$
\begin{aligned}
\min\quad & (\text{Latency}_{p99},\ \text{Cost},\ \text{Energy}) \\
\text{s.t.}\quad
& \text{HBM}(\text{plan}) \le \text{HBM}_{\text{budget}} \\
& \text{BW}_e(\text{plan}) \le \text{BW}_e^{\text{safe}},\quad \forall e \in \text{path} \\
& \text{TTFT} \le \text{SLO}_{\text{ttft}},\quad \text{ITL} \le \text{SLO}_{\text{itl}} \\
& \text{FaultDomain}(\text{plan}) \le \text{RiskBudget}
\end{aligned}
$$

翻一下 [VLDB 2026 官方获奖论文名单](https://vldb.org/2026/conference-awards.html)，数据库与 AI 系统的双向汇合已经非常明显。最佳工业界论文 `OmniTable` 做的是 PB 级大模型预训练数据的治理与探索底座。最佳研究论文荣誉提名里，一边是分析型数据库标量函数的 GPU 加速，一边是深挖闪存写特性的 *How to Write to SSDs*。`FastCompose` 则专门解决编译型查询引擎的 JIT 编译冷启动问题。数据库攒了几十年的代价估算、内存准入、落盘降级与事务恢复经验，正在不断输血给 AI Runtime。反过来，AI Infra 在显存块虚拟化、跨层异步预取与拓扑感知通信上趟出的路，也在倒逼下一代数据库执行引擎改写底层。

---

## 七、2026 技术评估雷达、十二问检查单与证据闭环

面对铺天盖地的顶会新词和硬件发布参数，工程团队最怕走向两个极端：要么盲目追新，把尚未成熟的研究原型塞进核心链路；要么抱着旧经验不放，没意识到硬件边界已经挪了位。按当前软硬件生态的成熟度与落地条件，我把前文串起来的十二个方向放进了一张四级行动雷达（`Adopt / Trial / Assess / Watch`）：

| 评估象限 | 技术方向 | 2026 工程成熟度判断 | 引入前必须实测验证的前提问题 |
| --- | --- | --- | --- |
| **Adopt（优先采用）** | HBM 容量感知组批与显存预算治理 | 已成现代推理与异构计算底座标配 | 碎片率、突发长序列 OOM 与尾延迟 SLO 是否已纳入统一准入闭环？ |
| **Adopt（优先采用）** | 拓扑感知的集合通信调度 | 多机多卡且存在跨层带宽差时收益确定 | 实际通信矩阵是否与机内高速域 / 跨机多网卡轨道（Rail）严格对齐？ |
| **Adopt（优先采用）** | NVMe 异步 I/O 与多级热冷缓存 | 云原生数据库与存储引擎成熟主力路径 | 在压低 P99 尾延迟的同时，内核提交/完成路径的 CPU 占比是否可控？ |
| **Trial（小规模试点）** | Prefill / Decode 分离部署 | 在长上下文、高并发在线推理场景潜力突出 | 跨网搬运 KV Cache 的延迟与双池木桶失衡成本，是否小于解耦收益？ |
| **Trial（小规模试点）** | 前缀缓存（Prefix Cache）与亲和路由 | 多轮对话、RAG 与 Agent 工具循环命中率高 | 带状态路由引入的负载倾斜、多租户缓存隔离与失效一致性如何兜底？ |
| **Trial（小规模试点）** | GPU 驻留型数据库分析算子链 | 契合高算术强度且能连续驻留显存的查询子图 | PCIe 往返搬运、冷启动编译与未覆盖算子回退 CPU 的开销能否摊平？ |
| **Assess（原型评估）** | CXL 本机内存冷热分层（Tiering） | 硬件与 Linux 内核支持快速成型 | 冷热页识别准确度、后台页迁移带宽开销与尾延迟毛刺是否可控？ |
| **Assess（原型评估）** | CXL 跨节点内存池化（Pooling） | 消除单机内存孤岛、提升机架利用率潜力显著 | 交换机/稀疏拓扑硬件成本、跨机故障隔离爆炸半径与恢复协议如何闭合？ |
| **Assess（原型评估）** | DPU / SmartNIC 数据面卸载 | 虚拟网络、存储转发与安全加密持续下沉 | 卸载进固件/硬件后，线上排障可观测性、热升级与研发调试成本如何？ |
| **Assess（原型评估）** | 无交换机多路径解耦存储（Switchless SAN） | 兼顾省除高端存储交换机与多路径低延迟 | 机架物理布线复杂度、多跳路由算法与节点扩缩容运维难度如何？ |
| **Watch（长期跟踪）** | 光互连（Optical Interconnect / CPO） | 有望重构机架间高带宽 Scale-up 物理半径 | 光电转换功耗、模块失效率（MTBF）、成本曲线与大规模量产节奏如何？ |
| **Watch（长期跟踪）** | 存内计算 / 近数据处理（PIM / Near-Data） | 从物理根源削减跨总线字节搬运 | 编程模型碎片化、地址一致性、低精度局限与多租户复用难题如何解？ |

以后在架构评审会上遇到上面哪一项方案，只要拿下面这份十二问检查单挨条过一遍，通常就能很快剥掉宣传水分，把真实的系统账算清楚：

1. 当前工作集到底卡在算力、容量、带宽，还是单次往返时延上？
2. 输入数据此刻驻留在哪一层，算完之后下一步又要送去哪里？
3. 整条链路上最昂贵的一次跨层搬运是什么？能不能提前过滤掉，或者与计算流水重叠？
4. 宣传的峰值吞吐绑死了什么数据精度、多大的 Batch Size 和怎样的并行度？
5. P50 平均耗时变好看，是不是拿恶化 P99 尾延迟、牺牲有效吞吐（Goodput）或烧满额外 CPU 换来的？
6. 一旦遇到连接键倾斜、MoE 专家热点或长短请求混跑，静态计划会不会很快退化？
7. 中间状态能不能低成本迁移、跨请求共享或干脆丢弃重算？各自代价几何？
8. 该方案是不是暗中假设“单核永远有足够多的并发就绪任务来掩盖访存停顿”？
9. 当底层物理链路拥塞、降速或交换机局部故障时，系统能否在线感知并动态绕行？
10. 多租户配额、权限校验与安全隔离放进快路径后，吃掉了多少性能红利？
11. 把局部算子加速 10 倍之后，按阿姆达尔定律折算回端到端全链路还剩百分之几的收益？
12. 快路径一旦踩空（显存满、硬件表满、远端断连），有没有经过实战演练的降级回退与恢复慢路径？

想长期保持不被营销口号带偏的技术判断力，关键在于分清不同一手材料的证据边界，并跑通自己的验证闭环：

| 证据层级 | 代表性信息源 | 最适合用来回答什么问题 | 阅读时需警惕的局限 |
| --- | --- | --- | --- |
| **硬件规范与内核/项目源码** | CXL 规范、Linux 文档、vLLM / Dynamo 源码 | 硬件与系统接口到底承诺了什么精确语义 | 细节浩瀚，缺乏跨方案横向性价比视角 |
| **系统与数据库顶会论文** | OSDI、NSDI、FAST、MLSys、VLDB、SIGMOD | 瓶颈成因拆解、新机制设计与受控实验边界 | 原型简化假设较多，未必覆盖全量生产长尾 |
| **一线大规模工程博客** | Cloudflare、主流云厂商与数据库内核团队博客 | 真实规模下的诡异故障、运维踩坑与折中取舍 | 高度绑定特定业务形态与历史基础设施包袱 |
| **微架构实测与整机拆解** | Chips and Cheese、ServeTheHome | 真实的缓存/TLB/互连微基准表现与服务器物理形态 | 结论强依赖微基准构造方式 |
| **半导体与供应链深度分析** | SemiAnalysis、The Next Platform | 晶圆制程、先进封装产能、机架供电与商业成本账 | 需自行剥离市场预测与确定性工程事实 |

比起每天刷碎片资讯，更省心也更扎实的做法，是围绕具体瓶颈问题去建一套固定节奏，比如“为什么同一张 Hash 表换代后性能迥异”，或者“为什么开了 P/D 分离后 TTFT 反而变慢”。顺着问题走完“日常筛选信号 → 每周精读一手源码/论文 → 提炼成本公式与失效边界 → 每季度用自有负载跑一次最小复现实验”的闭环，结论自然踏实得多。毕竟，再漂亮的雷达图，也替代不了在自己机器上亲手量出的那条延迟与带宽曲线。

### 延伸资料与长期追踪索引

- **规范、内核与开源运行时**：[CXL 3.0 Specification](https://computeexpresslink.org/wp-content/uploads/2024/02/CXL-3.0-Specification.pdf) · [Linux Kernel CXL Documentation](https://docs.kernel.org/driver-api/cxl/) · [Linux DAMON Documentation](https://docs.kernel.org/mm/damon/) · [vLLM & PagedAttention Introduction](https://vllm-project.github.io/2023/06/20/vllm.html) · [NVIDIA Dynamo Disaggregated Serving](https://docs.nvidia.com/dynamo/dev/kubernetes/disaggregated-serving/overview)
- **核心论文与顶会议程**：[PagedAttention (SOSP 2023 / arXiv)](https://arxiv.org/abs/2309.06180) · [Hot Chips 2026 Program](https://hc2026.hotchips.org/) · [LiteSwitch (OSDI 2026)](https://www.usenix.org/conference/osdi26/presentation/li-nanqinqin) · [Octopus (NSDI 2026)](https://www.usenix.org/conference/nsdi26/presentation/zhong) · [NSDI 2026 Technical Sessions (FAST MoE Collective)](https://www.usenix.org/conference/nsdi26/technical-sessions) · [FastServe (NSDI 2026)](https://www.usenix.org/conference/nsdi26/presentation/wu-bingyang) · [HydraServe (NSDI 2026)](https://www.usenix.org/conference/nsdi26/presentation/lou) · [DroidSpeak (NSDI 2026)](https://www.usenix.org/conference/nsdi26/presentation/liu-yuhan) · [UnICom (FAST 2026)](https://www.usenix.org/conference/fast26/presentation/pan) · [Co-Designing Traffic Control with NVMe-oF (NSDI 2026)](https://www.usenix.org/conference/nsdi26/presentation/wang-chendong) · [VLDB 2026 Conference Awards](https://vldb.org/2026/conference-awards.html)
- **长期技术追踪站点**：[Chips and Cheese](https://chipsandcheese.com/) · [ServeTheHome](https://www.servethehome.com/) · [SemiAnalysis](https://semianalysis.com/) · [The Next Platform](https://www.nextplatform.com/) · [Cloudflare Blog](https://blog.cloudflare.com/) · [LWN.net](https://lwn.net/) · [USENIX Conferences](https://www.usenix.org/conferences) · [MLSys](https://mlsys.org/) · [PVLDB](https://www.vldb.org/pvldb/) · [ACM SIGMOD](https://sigmod.org/) · [arXiv](https://arxiv.org/)

---

> **文献与检索基线说明**：本文初稿整理于 2026-09-10，并于 2026-10-07 完成增补核对，检索范围覆盖 Hot Chips 2026、OSDI 2026、NSDI 2026、FAST 2026、VLDB 2026 官方议程与获奖目录，以及 CXL 3.0、Linux Kernel、vLLM 和 NVIDIA Dynamo 公开文档；文中引用的加速比与成本比例均对应原论文实验配置与负载条件，落地选型时需结合目标集群拓扑与真实业务流量独立定标。
