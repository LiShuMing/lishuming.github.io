---
title: "解剖 DeepSeek 开源技术栈：从训练推理软硬协同到 Data Infra 视角的利弊反思"
slug: "deepseek-open-source-infra-and-data-infra-perspective"
date: 2026-11-22T12:15:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - AI Infra
  - 数据库
tags:
  - DeepSeek
  - 3FS
  - Smallpond
  - DeepEP
  - DeepGEMM
  - FlashMLA
  - DualPipe
  - Data Infra
  - LLM
description: "从硬件物理约束切入，系统拆解 DeepSeek 开源周全套训练、推理与存储数据栈（FlashMLA、DeepEP、DeepGEMM、DualPipe、EPLB、3FS、Smallpond），对比其与其他 AI 大厂及通用开源生态的差异，并从 Data Infra 视角深度剖析其锋利优势与落地短板。"
draft: false
toc: true
---

先算一笔最直观的硬件账。DeepSeek-V3 总参数量是 671B，哪怕全部压到 FP8 精度，光模型权重也要占约 671 GB。再看当时能拿到的主力机器：一台 8 卡 NVIDIA H800 节点，单卡 HBM 只有 80 GB，整机加起来 640 GB，连一份完整权重都塞不下。更棘手的是，H800 的机内 NVLink 带宽相比 H100 直接腰斩，只剩 400 GB/s。

在这样的物理边界下，如果套用常规分布式框架，让多层通信抽象和冗余内存拷贝吃掉带宽，GPU 一大半时间都会耗在空等网络和显存上。DeepSeek 给出的回应很直接：一路下潜到 PTX 汇编、GPU 直连 RDMA（IBGDA）与 NVMe 裸盘，把算法、内核、通信和存储拧成一整条垂直协同的链路。

2025 年初的 DeepSeek Open Source Week（开源周）里，团队连续六天开源了支撑 671B DeepSeek-V3 / R1 训练与推理的核心组件。这套清单涵盖 `FlashMLA`、`DeepEP`、`DeepGEMM`、`DualPipe`、`EPLB`、`3FS`、`Smallpond`，以及完整的在线推理架构。很多人第一眼把它们当成几个跑分很高的开源仓库，但顺着上面那笔硬件账往里看，这些组件背后其实连着同一套取舍逻辑。

反过来，这套栈紧贴着特定硬件（Hopper GPU + 200G/400G InfiniBand + 全闪 NVMe）压榨到了极限。普通企业和 Data Infra 团队因此面对一道很现实的判断：哪些底层原语可以马上吸收进通用数据平台，哪些又是离开专属硬件就会反噬 TCO 的“F1 赛车底盘”？

![DeepSeek 开源全栈软硬协同架构与云原生 Data Infra 边界对比](/images/diagrams/ai-deepseek-infra-vs-lakehouse.svg)

---

## 一、训练侧技术栈：在“半血 NVLink”的物理限制下压榨极限 MFU

DeepSeek-V3/R1 是一套典型的超大规模稀疏混合专家模型（Mixture of Experts, MoE）。它的总参数量有 671B，但处理单个 Token 时只路由并激活其中约 37B 参数。这种稀疏结构省下了大量算力，可放进真实硬件集群训练时，立刻会撞上三类工程难题。一是 FP8 低精度矩阵乘法的数值漂移，二是跨节点专家并行（Expert Parallelism, EP）带来的 All-to-All 通信拥堵，三是流水线气泡和热点专家负载倾斜。

针对这三类问题，DeepSeek 没有在通用框架外面打补丁，而是逐一写出了贴合 Hopper 架构的专用组件。

### 1.1 `DeepGEMM`：300 行 JIT FP8 GEMM 破解细粒度缩放与累加漂移

在大模型训练和推理里，通用矩阵乘法（GEMM）通常吃掉 80%–90% 的计算时间。既然 NVIDIA 早就提供了高度优化的 cuBLAS，为什么 DeepSeek 还要自己重造一个 FP8 矩阵乘库？

原因出在硬件底层的累加精度上。NVIDIA Hopper（H800/H100）的 FP8 Tensor Core（`WGMMA` 指令）在内部做长向量累加时，有效尾数精度偏低。如果像常规做法那样给整张张量只配一个粗粒度缩放因子（Tensor-wise Scaling），跑 FP8 训练很容易出现梯度数值发散。与此同时，MoE 层每次路由到不同专家的 Token 数量并不均匀，需要大量形状各异的分组矩阵乘法（Grouped GEMM），通用库很难把这类不规则形状跑满。

`DeepGEMM` 的解法非常克制，核心代码只有约 300 行，主要做了三件事：

- **细粒度分块缩放（Fine-Grained Scaling）**：把激活值按 `1×128` 切块，权重按 `128×128` 切块，每一小块各自维护独立的缩放因子。这样局部极大值不会把整张张量的有效精度挤扁，稳住了 FP8 训练的数值边界。
- **定期升精度回写 CUDA Core**：每执行若干步 `WGMMA` 低精度累加，就把局部和提回 FP32 CUDA Core 做一次高精度累加。它既吃到了 Hopper Tensor Core 的吞吐，又抹平了长向量累加漂移。
- **轻量 JIT 编译与 TMA 异步搬运**：传统矩阵库为了覆盖各种维度，不得不提前编出庞大的静态模板。DeepGEMM 改为按实际矩阵形状即时编译（JIT），并配合 Hopper 的 TMA（Tensor Memory Accelerator）做异步数据加载，同时原生支持稠密 GEMM 以及 MoE 所需的连续/掩码分组 GEMM。

### 1.2 `DeepEP` + `DualPipe` + `EPLB`：把 MoE 跨节点通信藏进计算缝隙

单卡算得快只是第一步，真正容易把训练拖垮的是卡与卡之间的通信。再算一笔 H800 节点的带宽账。一台 8 卡 H800 的机内 NVLink 总带宽为 400 GB/s（约 200 GB/s 单向）。机间配 8 张 400 Gbps InfiniBand 网卡，整机单向总带宽约 400 GB/s，摊到每张卡是 50 GB/s。

在 MoE 层里，每个 Token 要激活 8 个分布在不同节点上的专家。前向需要先按路由把 Token 分发给对应专家（`Dispatch`），算完后再把结果回收拼回原位置（`Combine`）。如果按常规框架把这一来一回的 All-to-All 通信直接暴露在主计算路径上干等，再叠加机内张量并行（TP）一起抢夺半血 NVLink，GPU 利用率很快就会掉破 30%。DeepSeek 用三套组件把这条通信开销一层层藏进了计算窗口里。

第一件是 **DeepEP**（MoE 专家并行通信库）。它绕开了通用集合通信库（NCCL）偏重的封装层，针对 `Dispatch` 和 `Combine` 写了两条完全不同的内核路径：

1. **高吞吐模式（服务训练与 Prefill）**：实测机内 NVLink 单向带宽约 160 GB/s，单卡 IB RDMA 约 50 GB/s，两者天然差出约 3.2:1。DeepEP 让跨机发来的 Token 先由中继卡经 RDMA 接下，再经机内 NVLink 扇出给本机目标专家卡，同时规定每个 Token 最多路由到 4 个节点，把跨机流量压在确定上限内。这样机内与机间两条链路能同时吃满，不会彼此拖累。
2. **超低延迟模式（服务在线 Decode）**：推理逐字生成阶段单步数据很小，最怕 CPU 介入带来的微秒级延迟。DeepEP 借助 IBGDA（InfiniBand GPUDirect Async）与 NVSHMEM，让 GPU 直接操控网卡发起纯 RDMA 传输，再通过基于 Hook 的背景通信机制，在后台收发数据时不占用 SM 计算核心。

第二件是 **DualPipe**（双向流水线并行）。传统的 1F1B 流水线并行在首尾阶段总有明显气泡（Pipeline Bubble），而且单向排布很难把跨节点 All-to-All 全额盖住。DualPipe 改为从流水线两端同时向中间喂入微批次，让一条微批次的 Forward（含 Attention/MLP）和另一条微批次的 Backward 在同一时刻对称并行。把前向与反向的计算时间捆在一起，就凑出了足够宽的窗口来掩盖跨机 `Dispatch`/`Combine`，让暴露在外的通信时间逼近零。当然这不是免费午餐：节点显存里必须持有两端对称层的双份模型权重，说到底是拿显存空间换零通信暴露。

第三件是 **EPLB**（Expert Parallelism Load Balancer）。真实语料里，不同专家被选中的频率很不均匀。假如 256 个路由专家里有 10 个高频语法或代码专家吃掉了 30% 的 Token，整组 All-to-All 同步就只能集体干等最忙的那张卡。EPLB 会统计历史路由热度，通过分层和全局放置算法，把热点专家动态复制到多张冗余 GPU 上分摊流量，把慢节点的长尾压平。

---

## 二、推理侧技术栈：MLA 算法协同、超大跨节点 EP 与磁盘 KV Cache

如果说训练比拼的是 MFU（模型算力利用率），那么在线推理盯紧的则是显存容量、HBM 带宽和单位 Token 成本。顺着硬件账往下看，DeepSeek 推理侧最值得琢磨的一点，是它在设计模型结构之初就把系统层的显存开销算了进去。

### 2.1 `MLA` + `FlashMLA`：先从数学上把 KV Cache 压薄，再贴着 Hopper 写内核

在长上下文和高并发推理里，模型每生成一个新 Token，都要回头读前面所有 Token 缓存下来的 Key 和 Value（KV Cache）。传统多头注意力（MHA）甚至分组查询注意力（GQA）下，KV Cache 体积动辄占满几十 GB 显存，解码阶段几乎全耗在从 HBM 搬运 KV 数据上。

DeepSeek 没有只靠量化或缓存驱逐去硬扛，而是从算法和内核两头同时下手。

在算法层，**MLA（Multi-Head Latent Attention）**先给 KV Cache 做了一次瘦身。它把原本庞大的 Key 和 Value 投影压缩进一个很小的低秩潜在向量（Latent Vector），只存这个紧凑向量，计算注意力时再按需还原。单 Token 显存占用因此缩小了一个数量级，单张卡立刻能塞进大得多的并发 Batch Size。

在内核层，团队为 Hopper（H800/H100）专门写了 **FlashMLA** 解码内核。它原生支持 Paged KV Cache（Block Size 64）与 BF16/FP8 精度。内核在片上共享内存的使用上抠得极细，单个 SM 的 228 KB 用到了约 224 KB，实测把 H800 显存带宽利用率推到了 ~3,000 GB/s 级别。

### 2.2 大规模跨节点 EP（EP32 / EP144+）+ PD 分离 + 双微批重叠

把 KV Cache 压薄之后，在线部署还有另一道坎：如何在不浪费算力的前提下，把 671B 参数放进集群并撑起高并发？官方公开的 DeepSeek-V3/R1 推理架构里，有四个环环相扣的设计。

首先是 **Prefill 与 Decode 物理分离（PD Disaggregation）**。处理输入提示词的 Prefill 阶段一次算完整个序列，属于算力密集型（Compute-bound）；逐字输出的 Decode 阶段每步只算一个 Token，属于显存带宽密集型（Memory-bound）。两者混跑在同一批机器上，很容易互相制造队头阻塞，导致首字延迟（TTFT）和每字输出间隔（TPOT）一起恶化。物理拆开后，两边各自按自己的瓶颈配比资源和并行度。

其次是 **激进的超大跨节点专家并行**（Prefill 走到 EP32，Decode 走到 EP144 甚至更高）。这里再算一笔显存与算术强度账就明白了：671B FP8 权重约 671 GB，哪怕塞进 2 台 8 卡 H800（16 卡共 1.28 TB 显存），每张卡也要被权重吃掉约 42 GB。再扣掉框架开销和激活值，留给 KV Cache 的空间所剩无几。更糟糕的是，并发 Batch 上不去，Decode 时每个专家每步只服务三五个 Token，矩阵乘法退化成纯读权重的访存操作，Tensor Core 大多在空转。借助 `DeepEP` 的微秒级 IBGDA 跨机 RDMA，DeepSeek 把 Decode 阶段的专家直接摊到 144 张卡上（配合 Attention 层的 DP 数据并行）。单卡权重占用降到个位数 GB，省出的大片 HBM 用来塞进超大并发 Batch，让每个专家每步都能凑够足够多的 Token，把 Decode 推回算力密集区间。

第三是 **双微批重叠（Two-Microbatch Overlap）**。跨 144 张卡做路由通信，哪怕单次延迟只有微秒级，串行干等依然可惜。系统在单个推理步里把 Batch 拆成微批 A 和微批 B 交替推进：微批 A 跑 Attention/MLP 计算时，微批 B 在后台跑 `DeepEP` 的跨机 `Dispatch`/`Combine`，把计算与网络间隙互相填满。

最后是 **基于 3FS 的磁盘 KV Cache 卸载**。因为 MLA 已经把 KV Cache 压得很小，把历史多轮对话和长系统 Prompt 的前缀 KV 存到高速 SSD 存储池（3FS）里，在网络和磁盘带宽上都变得划算。官方披露，线上推理系统靠磁盘前缀缓存拿到了超过 56% 的命中率，直接省掉一半以上的重复 Prefill 算力。

---

## 三、存储与数据侧：`3FS` 与 `Smallpond` 的反传统极简设计

前面提到的磁盘前缀 KV 缓存，底层落的就是开源周第 5 天放出的存储与数据底座：**3FS（Fire-Flyer File System）** 和 **Smallpond**。如果说前面几项主要在 AI 内核圈引起讨论，这一层对 Data Infra 工程师的触动反而更直接。

### 3.1 `3FS`：反直觉的“去客户端读缓存 + 强一致随机读”

HDFS、Ceph、Lustre 这些经典分布式文件系统，大多长在机械硬盘与传统数仓时代。它们默认负载是“大块顺序扫描”，因此都在客户端配了厚重的页缓存（Page Cache）。

可大模型集群的 I/O 行为几乎反着来。训练时为了打乱样本顺序，DataLoader 发起的是海量跨文件的完全随机读，客户端缓存几乎没有复用机会，反而白占宿主机内存并带来锁竞争。每隔几十分钟，成千上万张 GPU 又会同时把 TB 级权重刷盘保存 Checkpoint，把元数据和写吞吐同时打满。到了在线推理阶段，KV Cache 卸载又要求亚毫秒到毫秒级的高并发点查。

面对这三种负载，3FS 做了一套非常贴近硬件的减法。它直接砍掉客户端读缓存，改用 Linux 异步 I/O（`io_uring` / AIO）叠加 InfiniBand / RoCE RDMA 网络，并暴露用户态零拷贝接口 `hf3fs_usrbio`。全集群成百上千块本地 NVMe SSD 就此聚合成了一个纯高吞吐随机读存储池。一致性上采用 **CRAQ（Chain Replication with Apportioned Queries）** 链式复制，既保证强一致，又允许任意副本分担读流量，把所有盘的读带宽一起榨出来。

按官方公开的实测数据，3FS 在 180 个存储节点上跑出了 6.6 TiB/s 的聚合读吞吐。一套存储同时扛住了训练数据加载、Checkpoint 读写、推理 KV Cache 卸载和离线数据 Shuffle 四种负载。

### 3.2 `Smallpond`：`DuckDB + 3FS + Ray Core` 的极简批处理范式

这里有一个经常被传偏的细节：DeepSeek 在核心 GPU 训练和在线推理层确实不用 Ray，但在离线数据预处理层（`Smallpond`）里，却很务实地借用了 `Ray Core`。

背后的逻辑很简单。为了清洗 PB 级预训练语料，专门去养一套常驻的 Hadoop/YARN/Spark 集群，运维和调优负担太重。`Smallpond` 把这件事拆成了三个轻量模块：

- **单节点向量化执行核**：直接把 DuckDB（部分场景搭配 Polars）嵌进进程里，在分区内跑 Partial SQL 和高速列式转换，没有 JVM 与 GC 包袱。
- **无状态分布式编排**：用轻量的 `Ray Core` 按分区把任务弹出去算，算完即退，不用维护常驻服务。
- **共享高速存储与 Shuffle**：跳过传统大数据里复杂的本地磁盘 Shuffle 管理，直接把中间结果落到 3FS 这张 200G/400G RDMA 共享存储网上。

在经典的 GraySort 排序基准测试里，DeepSeek 用了 50 台计算节点（1×200Gb 网卡）加 25 台 3FS 存储节点（2×400Gb 网卡）。这套配置在 30 分 14 秒内排完了 110.5 TiB 数据，平均吞吐达到 3.66 TiB/min。这个数字说明，在有超高速 RDMA 存储兜底的前提下，“嵌入式 C++ 向量化核 + 无状态任务分发”在规整批处理上的效率非常高。

---

## 四、横向对比：DeepSeek 路线与其他大厂及开源生态的本质区别

把 DeepSeek 放进全球 AI Infra 的四股主要阵营里并排看，就能更清楚它为什么显得这么锋利，也能看到它的边界落在哪里。

| 对比维度 | DeepSeek 开源栈 | 硅谷前沿闭源实验室（OpenAI / Anthropic / Google） | 通用开源 AI 生态（Megatron + vLLM / SGLang + Ray） | 企业云湖仓派（Databricks / Snowflake / Spark / Daft） |
| :--- | :--- | :--- | :--- | :--- |
| **核心设计哲学** | **算法与硬件深度咬合**：为单一模型族（MLA+MoE）与特定硬件（Hopper+IB）做到极致 | 软硬一体或专用芯片协同（Google TPU+XLA、Anthropic 混用 Trainium/TPU/GPU） | **最大公约数通用性**：兼容 Dense/MoE/VLM、NVIDIA/AMD/昇腾多硬件与多业务场景 | **多租户治理与开放湖仓**：强 SQL CBO、ACID 事务、安全审计、运行在廉价公有云对象存储上 |
| **训练/推理通信与内核** | 自研极简 PTX/CUDA（`DeepGEMM`/`FlashMLA`/`DeepEP`/`DualPipe`） | 全栈闭源高度定制 | 社区快速吸收融合（**SGLang 与 vLLM 已在开源周后火速集成 DeepEP、DeepGEMM、FlashMLA 与 PD 分离**） | 侧重数据管线编排与模型托管调用（AI Functions / Ray on Spark） |
| **存储与数据基础设施** | **3FS（全闪 NVMe + IB RDMA）+ Smallpond（DuckDB + Ray）** | Google Colossus/Dremel；闭源高吞吐分布式对象/文件存储 | 对象存储（S3）+ Ray Data / Daft / Mooncake KV 池 | S3/OSS/GCS + Iceberg/Delta/Lance + Spark/StarRocks/Daft |
| **最大护城河** | 同等硬件下的极限 MFU、超低推理单价、零冗余抽象 | 万卡/十万卡超大规模容错与跨代专用芯片红利 | 生态兼容性极广、普通团队开箱即用、社区迭代极快 | 企业级数据安全、复杂多表 SQL 能力、云上弹性低 TCO |

表里有一个很有意思的生态走向。DeepSeek 开源周并没有挤死 vLLM 和 SGLang，反而给它们送上了现成的底层算子。开源后短短几个月，SGLang 和 vLLM 就把 `DeepEP`、`DeepGEMM`、`FlashMLA`、`DP-Attention` 和 PD 分离吸收进了主干代码。对没有专职内核团队的普通企业来说，这意味着不必自己维护 PTX 汇编，也能通过通用推理框架拿到接近的吞吐表现。

---

## 五、从 Data Infra 视角深度审视：DeepSeek 路线的利与弊

抛开对硬核底层代码的欣赏，如果站在企业级数据基础设施（Data Infra）架构师的立场冷静算账，DeepSeek 这套“3FS + Smallpond + 裸金属算子”呈现出非常分明的两面。

### 5.1 锋利的优势：给 Data Infra 带来的三条硬启发

第一条启发落在 **AI-Native 存储的假设重构**上。过去数据湖默认底层介质就是高延迟、低单价、面向大块顺序扫描的对象存储（S3/OSS）。3FS 用实测证明，热计算池里的主要矛盾已经变成高并发随机读带宽和统一状态承载。砍掉命中率极低的客户端读缓存之后，训练 DataLoader、Checkpoint、推理 KV Cache 和批处理 Shuffle 全部收口到了同一层 RDMA 全闪存储上。原本割裂在“大数据存储”和“AI 推理缓存”之间的墙就此打通了。

第二条启发，是**嵌入式向量化核加高速共享存储对重型大数据栈的冲击**。Smallpond 用几千行胶水代码把 DuckDB、Ray Core 和 3FS 串起来，就跑出了 3.66 TiB/min 的 GraySort。这给传统大数据团队抛出了一个现实问题。当底层网络来到 200G/400G RDMA、单机向量化引擎（DuckDB/Polars）又足够快时，为了离线批处理去养几十万行 Java 代码、常年调 JVM GC 的常驻 Hadoop/Spark 集群，还有多少场景是非它不可的？

第三条启发则是**前置减法**。系统工程里，最快的 I/O 永远是不发生的 I/O。DeepSeek 先在模型层用 MLA 把 KV Cache 压薄了一个数量级，才让 3FS 磁盘前缀缓存成为划算的生意。这和数据库里用字典编码、列裁剪先削减扫描量，再谈存储引擎优化，其实出自同一套思路。

### 5.2 现实的短板：为什么 95% 的企业 Data Infra 不能照搬 DeepSeek？

启发归启发，如果普通互联网或企业数仓团队直接把 3FS 和 Smallpond 原样搬回生产环境，很快会在五个地方卡住。

第一道坎是**昂贵的专属硬件前提**。3FS 的 6.6 TiB/s 吞吐和 Smallpond 的高速 Shuffle，离不开自建全闪 NVMe 集群与 200G/400G InfiniBand/RoCE RDMA 无损网络。拿一座典型的 10 PB 级企业湖仓算笔粗略的 TCO 账。如果把 10 PB 温冷历史表放进 CRAQ 多副本（通常 3 副本，即 30 PB 裸容量）的全闪 NVMe + InfiniBand 3FS 集群，硬件采购、机柜功耗和无损交换机投入非常高。相比公有云纠删码对象存储（S3/OSS 低频/归档分级）叠加热点本地盘缓存，成本会高出数倍乃至一个数量级。更现实的是，放进缺少 RDMA 裸金属互联的普通以太网云环境后，3FS 砍掉客户端读缓存的设计反而会放大网络 RTT。

第二道坎在于，**Smallpond 不是通用数仓，缺了企业级 Data Infra 的治理骨架**。它的定位很清晰，就是面向预训练语料的轻量分区级批处理工具（Partial SQL 加上显式手动分区），因此刻意舍弃了企业数据平台依赖的大部分上层能力。查询优化层面，它没有完整的全局代价优化器（Cascades / Catalyst CBO），不处理复杂十表星型 Join 重排、多列直方图估算和运行期 AQE 倾斜自愈。数据治理层面，它也缺少类似 Iceberg/Delta/Paimon 的 ACID 事务表、时间旅行、Schema 演进、多租户配额隔离、行/列级权限控制（RBAC/RLS）与血缘审计（Unity Catalog / DLF）。

第三道坎是**多模态非结构化管线能力**。面对公有云对象存储上十亿级零散的视频、图片和 PDF，Smallpond（DuckDB + 3FS）更擅长规整的 Parquet 和文本批处理。相比之下，Daft 这类新一代多模态引擎原生提供了 Rust 图像解码、S3 Range Coalescing 小文件合并、Swordfish 严格流式背压（防 20× 解码 OOM）以及 Key 级断点续跑。关于这条路线的细化对比，可以参考[《从 Ray 到 Daft：AI 多模态数据引擎的架构演进与技术横评》]({{< relref "2026-11-20-ray-to-daft-multimodal-engine-evolution.md" >}})，它明显更贴近公有云对象存储上的多模态清洗场景。

第四道坎是**硬件和模型强绑定带来的维护税**。`DeepGEMM`、`FlashMLA`、`DeepEP` 大量依赖 Hopper 专属的 `WGMMA`、TMA、PTX 与 IBGDA 细节。等未来集群换代到 Blackwell B200、AMD MI300X 或国产 AI 加速卡，或者主流模型结构发生变化，这些缺少中间抽象层的裸金属代码都需要一支经验丰富的 CUDA 与 RDMA 内核团队跟着重写。对非头部基模公司来说，这笔长期人力成本往往高过省下来的硬件费。

第五道坎则是**场景边界**。无论 Smallpond 还是基于 Ray 的无状态调度，服务对象都是高吞吐离线批处理。它们天然无法替代 StarRocks、ClickHouse、Doris 这类面向数千并发、50 ms 亚秒响应的实时 OLAP 引擎。

---

## 六、总结：从 DeepSeek 技术栈里，我们该学什么、不该抄什么？

把整套 DeepSeek 开源栈拆完，它给我的感觉很像一台拆掉空调、座椅和隔音棉的 F1 赛车。在“有限 H800 算力 + 自建 IB 全闪集群 + 单一超大规模 MoE 模型”这条固定赛道上，它把单圈速度压到了极高水平。但如果你的真实需求是每天拉几千名业务乘客跑城市道路的公交系统（企业多租户 Data Infra），直接照搬 F1 底盘，维护成本和适配问题很快就会反过来拖累业务。

对绝大多数架构师与数据基础设施团队来说，比较务实的做法是“学它的减法思路，用社区已经吸收好的工程组件”。

具体到架构设计上，有三条原则可以直接落地：

1. **对着真实负载做减法**：先看清哪些传统模块已经成了历史包袱（比如 AI 随机读下的客户端读缓存、重型常驻批处理守护进程），再决定是否用 DuckDB、Polars、Rust 这类轻量向量化核重构热路径。
2. **算法、计算与存储联合算账**：规划数据管线和推理服务时，把数据压缩比、前缀缓存复用（KV Cache 分层存储）以及计算/通信重叠放在同一张账本里权衡。
3. **打通数据面与推理缓存**：借鉴 3FS 和 Mooncake 的分层理念，用高速 NVMe/DRAM 池承接长上下文 KV Cache 和热点特征，减少重复计算。

而在工程选型上，则不必急着自己造裸金属轮子。训练与推理层，直接复用已经合入 `DeepEP`、`FlashMLA`、`DeepGEMM` 的 SGLang、vLLM、Megatron、veRL 主干生态，把底层 PTX 与跨卡适配的维护工作留在开源社区。企业 Data Infra 层，依然应以对象存储（冷温事实源）加开放表格式（Iceberg / Delta / Lance）为底座。上层按场景分工：StarRocks 管 BI，Spark 管重治理结构化 ETL，Daft / Ray Data 管多模态 AI 清洗。只有当团队确实拥有自建 IB 全闪集群，且明确遇到了训练样本加载、Checkpoint 或 KV Cache 随机读瓶颈时，再把 3FS 作为热计算加速层精准接进来。

---

> **参考与公开资料说明**
> - **DeepSeek 开源周官方仓库与技术报告**：[FlashMLA](https://github.com/deepseek-ai/FlashMLA)、[DeepEP](https://github.com/deepseek-ai/DeepEP)、[DeepGEMM](https://github.com/deepseek-ai/DeepGEMM)、[DualPipe](https://github.com/deepseek-ai/DualPipe)、[EPLB](https://github.com/deepseek-ai/EPLB)、[3FS](https://github.com/deepseek-ai/3FS)、[smallpond](https://github.com/deepseek-ai/smallpond) 以及 *DeepSeek-V3 Technical Report* 与 *DeepSeek-V3/R1 Inference System Overview*。
> - **社区复现与生态集成**：LMSYS / SGLang 团队关于 DeepSeek-V3/R1 大规模跨节点 EP（EP32/EP144）与 DeepEP/PD 分离复现的技术博客；vLLM 官方 DeepSeek-V3/R1 与 PD 分离架构文档。
