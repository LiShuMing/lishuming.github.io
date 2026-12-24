---
title: "CPU/GPU 异构计算中的 SQL/ETL 加速陷阱、算子设计与调度抉择"
slug: "cpu-gpu-heterogeneous-sql-etl-survey"
date: 2026-11-17T22:30:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - AI Infra
tags:
  - GPU
  - RAPIDS cuDF
  - Sirius
  - DuckDB
  - 执行引擎
  - 调度与优化
description: "从第一性原理拆解为什么 SQL/ETL 上 GPU 往往跑不过 CPU，打通 CPU SIMD 到 GPU SIMT 映射、RMM 流序显存池、锁页内存与 NUMA 亲和、Hash Join/GroupBy 算子设计，以及混合引擎调度与商业云数仓 TCO 账本。"
draft: false
toc: true
math: true
---

把一套 SQL 或 ETL 流水线从 CPU 搬到 GPU，直觉上应该快上一个数量级。账面参数确实诱人：现代数据中心 GPU 拥有数 TB/s 的 HBM 显存带宽（H100、GH200 约 3 TB/s）和上万个 CUDA 核心。相比之下，多核服务器 CPU 的 DDR5 内存带宽通常只有 200–400 GB/s。

可真到工程落地时，不少团队把 Pandas、Spark 或 DuckDB 的作业接上 GPU，跑完一测却大失所望：端到端耗时几乎没降，有些查询甚至比纯 CPU 还慢。

出现这种反差，是因为决定 SQL 跑多快的从来不只是 GPU Kernel 的峰值算力。这笔账得从头算清楚：先看物理搬运和硬件执行模型在哪里吃掉了红利，再拆解 cuDF、Sirius 这些 GPU 引擎的算子与显存底座。最后结合商业云数仓的真实账本，看看 GPU 这么贵的今天到底哪些场景算得过账。

---

## 一、为什么很多 SQL/ETL 上 GPU 反而更慢？

### 1.1 先算一笔物理账：算术强度与 PCIe 税

深度学习里的矩阵乘法（GEMM）在 GPU 上很容易拿到几十倍加速，核心在于它的**算术强度（Arithmetic Intensity）**极高。每从显存读进一个字节，会被反复拿去做上百次乘加，瓶颈稳稳落在算力（Compute-bound）上。

关系代数和 ETL 算子正好相反。拿一条最常见的过滤聚合 SQL 来算：

```sql
SELECT dept, SUM(salary)
FROM employees
WHERE age > 30
GROUP BY dept;
```

每读进一行数据（假设 16 字节），GPU 只做一次比较和一次加法，算术强度连 0.2 FLOP/Byte 都不到。这是一道典型的 **Memory-bound（内存带宽受限）** 负载。此时决定上限的不再是 CUDA 核心有多少，而是数据原本停在哪里、要经过哪条总线。

假设这批数据最初躺在主机内存（Host RAM）里，大小是 1 GB，直接把三段耗时摆上台面：

- PCIe 传输耗时：PCIe 4.0 x16 的理论双向峰值约 32 GB/s，实际有效吞吐大多落在 20–26 GB/s。光把 1 GB 数据从 Host 拷到 Device（H2D）就要约 40 ms；如果算完还要把结果或中间表拷回 Host（D2H），又得再付一笔拷贝时间。
- GPU 计算耗时：在 3 TB/s 带宽的 HBM 上扫完并聚合 1 GB 数据，Kernel 本身只需要 0.3–1 ms。
- CPU 对比耗时：现代向量化引擎（如 DuckDB、Polars）直接在 300 GB/s 的 DDR5 上原地算完，不跨总线拷贝，整条查询往往 5–10 ms 就收工了。

这笔账一目了然：**只要数据必须经由 PCIe 往返搬运，而留在显存里的计算流水线又不够长，GPU 省下来的几毫秒算力，根本填不平 40 ms 的总线传输税。**

### 1.2 四个最常见的“负加速”陷阱

跨过 PCIe 带宽这道门槛后，SQL/ETL 上 GPU 跑输 CPU，还经常栽在另外四个硬件约束上：

| 陷阱类型 | 底层硬件/执行约束 | 典型症状 |
| :--- | :--- | :--- |
| **小数据集与启动延迟** | CUDA Kernel 启动延迟约 5–20 μs；RMM 内存池初始化、Python/JVM 到 Arrow/C++ 的桥接开销不可忽略 | 几万到几百万行的数据在 CPU 上全在 L2/L3 Cache 内完成；GPU 大量线程束（Warp）处于空转状态 |
| **变长字符串与嵌套类型** | GPU 采用 SIMT（单指令多线程）模型，要求同一 Warp 内 32 个线程执行相同路径、连续访存 | 正则匹配、长短不一的 `VARCHAR` 拼接、`List`/`Struct` 嵌套列引发严重的**线程束分化**（Warp Divergence）与非合并访存 |
| **数据倾斜与原子争用** | 多个线程并发更新同一聚合桶时，必须依赖全局显存上的 `atomicAdd` / `atomicCAS` | 低基数（Low Cardinality）或严重倾斜的 `GROUP BY` 键导致大量线程在同一个显存地址上排队串行化 |
| **CPU↔GPU 频繁横跳** | 算子覆盖率不足或显存 OOM 触发回退（Fallback），导致中间表在 Host 与 Device 之间反复拷贝 | 一次查询包含 1 个不支持的 UDF，前 3 个算子在 GPU 省了 5 ms，回退拷贝赔掉 50 ms |

除此之外，端到端 ETL 还有一层绕不开的木桶效应（Amdahl's Law）。如果上游 Parquet/CSV 解压、网络拉取或下游写盘仍卡在单机 CPU 或磁盘 I/O 上，哪怕你把中间算子加速 20 倍，整体耗时也只能压下去一小半。

---

## 二、cuDF、Sirius 与自研算子是如何打通 GPU 加速底座的？

既然跨总线搬运太贵、线程分化太伤吞吐，真正能在真实查询里跑赢 CPU 的 GPU 分析引擎都得绕开这些坑。以 RAPIDS `libcudf`、UW-Madison 与 NVIDIA 联合推出的 Sirius 以及各类自研 CUDA/Triton 算子为例，它们的核心都在四件事上：减少搬运、对齐硬件并行模型、融合内核、管好分级显存。

### 2.1 显存驻留、压缩态直传与多流时间轴重叠

PCIe Gen4/Gen5 单向吞吐在 `25–50 GB/s`，GPU 片上 HBM 则是 `2,000–3,350 GB/s`，中间隔着近百倍的带宽鸿沟。想把 HBM 红利真正兑现出来，头一条原则就是让整段计算管线尽可能驻留在显存里（GPU-Resident），同时在数据进出总线时把传输税尽量压平：

- 管道级驻留：从 `Scan -> Filter -> Join -> Aggregate -> Sort` 全程靠 Device 显存指针接力（比如通过 Substrait 一次性卸载整棵连续子计划）。只有经过过滤与聚合、体积缩小几个数量级的最终结果，才回传给 Host。
- 压缩页直传与卡上解压（GPUDirect + `nvCOMP`）：扫 Parquet 或 ORC 时，别先在 CPU 上把 ZSTD、Snappy 或 LZ4 解压膨胀 4 倍再去挤 PCIe 总线。更省带宽的做法，是把紧凑压缩字节流直接经 DMA 送上 GPU，或走 GPUDirect Storage（`cuFile`）绕过系统 Page Cache 从 NVMe 直注显存。接着调 `nvCOMP` 在卡上以数百 GB/s 并行解压，相当于把物理 PCIe 有效带宽拓宽了 3 到 5 倍。
- Multi-Stream 三缓冲时间轴重叠：把大表切成 `32–64 MB` 的流式分块，开出多条独立 `cudaStream_t` 队列并行推进。当 `Stream 1` 走 DMA 搬运第 \(i+1\) 批输入（H2D）时，SM 计算核心在 `Stream 2` 上全速处理第 \(i\) 批算子，反向拷贝通道则在 `Stream 3` 上回传第 \(i-1\) 批结果（D2H），让总线传输被计算窗口盖住。
- 统一内存架构的物理红利：NVIDIA Grace Hopper（GH200）和 Grace Blackwell（GB200）这类平台引入了 NVLink-C2C 互联。CPU 与 GPU 共享高达 900 GB/s 的一致性互联带宽，传统 PCIe 的传输墙被明显削薄了。

### 2.2 从 CPU SIMD 到 GPU SIMT：列式布局与算子映射

熟悉 StarRocks、DuckDB 或 Velox 等 CPU 列式向量化引擎的工程师，再去翻 Sirius 或 `libcudf` 源码，往往会觉得很亲切。**GPU 分析引擎不是推倒重来的外星物种，而是把 CPU 列式向量化顺着硬件并发度放大一千倍后的自然延伸。** 抓住下面四个微架构差异，就能把熟悉的 CPU 算子对应到 GPU 上：

| 内核设计维度 | CPU 向量化内核（StarRocks / DuckDB / Velox） | GPU SIMT 内核（Sirius / `libcudf`） | 跨越硬件边界的底层原因 |
| :--- | :--- | :--- | :--- |
| **最佳批次规模（Batch Size）** | **`1,024 ~ 4,096` 行**（几十 KB 至几百 KB） | **`100,000 ~ 数百万` 行**（数十 MB 至数百 MB） | CPU 靠小批次常驻 **L1/L2 Cache** 保低延迟；GPU 靠海量活跃线程束切换掩盖 400+ 周期的 HBM 显存延迟 |
| **数据并行单元** | 单核 **SIMD 寄存器**（一条 AVX-512 指令算 16 个 `int32`） | **Warp 锁步执行**（32 个硬件线程锁步同跑一条指令） | 列存（SoA）在两端都是刚需：CPU 喂满连续向量寄存器，GPU 实现 `128B` 合并访存 |
| **过滤与条件裁剪（Filter）** | 维护 `SelectivityVector` 有效位图/下标延迟物化 | **无分支算位图 → 并行前缀和 → 流紧缩重排** | 规避 GPU **Warp 分支发散（Divergence）**，并保持后续算子的连续合并访存 |
| **哈希探测（Hash Join）** | `RowContainer` 紧凑行 + `__builtin_prefetch` 批量预取 | `cuco` 开放寻址 + **Cooperative Groups 协同探测** | CPU 靠软件预取榨取有限 MLP；GPU 靠数万并发在途请求喂饱 `2–3 TB/s` HBM 带宽 |

在这四个映射里，最值得吃透的是两条硬件铁律：**合并访存（Coalesced Memory Access）**和**前缀和流紧缩（Stream Compaction）**。

先看为什么列式布局（Apache Arrow / `libcudf`）在 GPU 上几乎没有替代品。GPU 不会把线程一个个单独派发，而是把 32 个线程绑成一个锁步执行的队伍（Warp），在同一拍发出内存读取指令。采用与 Apache Arrow 兼容的列存布局后，定长列是连续值数组配独立 `Validity Bitmask`，变长字符串则拆成定长 `offsets` 偏移数组加紧凑拼接的 `chars` 字节区（不存显存指针数组）。此时 32 个线程去读连续 32 个 `int32`，恰好落在对齐的 128 字节区间里，显存控制器合并成 1 次硬件内存事务就能全员交付。如果换成 `128 字节` 宽的行存（AoS），32 个线程跨步挑字段会被撕成 32 次独立内存事务，有效 HBM 吞吐当场跌到原来的三十二分之一。这也是 Arrow、DuckDB、Velox 的内存列只需递出裸指针，就能零格式转换对接 GPU 的原因。

再看为什么过滤算子要放弃稀疏下标视图，改用三步流紧缩。CPU 引擎执行 `WHERE a > 10` 时，喜欢给存活行套一层 `SelectionVector` 往下传，省一次数据拷贝。可放到 GPU 上，一旦让 Warp 里 32 个线程直接进 `if (cond)` 分支，锁步硬件只能把真假两条路径串行各跑一遍；后续算子按稀疏下标跳跃访存，又会破坏合并访存。

所以 GPU 引擎普遍采用无分支的两阶段流紧缩（Two-Pass Stream Compaction）。第一步，先用极简 Kernel 并行算出全列 `0/1` 布尔掩码。第二步，调 `CUB::DeviceScan` 跑一遍**并行前缀和（Parallel Prefix Sum）**，也就是算出每个元素前面累计有多少个 `1`。这样每个存活行就能直接拿到在新数组里的连续目标下标，引擎顺势一次性分配好输出显存。第三步并行拷贝，拼出紧凑新列。表面上多写了一遍数据，实际上是用富余的顺序显存带宽，换回了下游算子零分支发散的满速执行。

### 2.3 并行原语与算子融合（CUB / cuCollections + NVRTC JIT）

在工程落地上，无论是 `libcudf` 还是构建在其上的 Sirius，都没有从零手搓所有算法，而是踩在 NVIDIA CUDA-X 并行原语与动态编译生态之上。

基础并行原语主要依托 CUB / Thrust 与 `cuCollections`（`cuco`）。除了流紧缩用的 `CUB::DeviceScan`，排序的核心是 `CUB::DeviceRadixSort`：它纯靠访存驱动、没有比较分支，是 GPU 上吞吐最高的排序原语。并发哈希连接则交给 `cuco` 并发容器。

再往上一层是内核融合与即时编译（Kernel Fusion & JIT）。假设查询里有一串复杂表达式 `WHERE (a + b) * c > 10 AND d < 5`，如果拆成 4 个独立 Kernel 去跑，中间结果得反复写回 HBM 再读出来，白白烧掉 3–4 倍显存带宽。`libcudf` 借助 NVRTC（NVIDIA Runtime Compilation）和 AST 表达式求值器，把多个逐元素算子（Filter + Project）动态融合成单个 CUDA Kernel，让中间值全程留在寄存器里。自研算子也常用 CUDA C++ 模板融合，或借 OpenAI Triton / PTX 代码生成来省掉中间物化。

### 2.4 跨异构边界的内存底座：RMM 流序池、锁页内存与 NUMA 亲和

算子单点跑通之后，真正的系统硬仗往往打在“显存装不下”和“跨总线拷贝太慢”这两关。Sirius（CIDR 2026）结合 RAPIDS Memory Manager（RMM）与分层框架 `cucascade` 的实践很有代表性。一套抗压的异构内存底座，必须扣紧三个硬件环扣（CPU 侧分配器与 `intrusive_ptr` 底座设计，可参考 [资深 C++ 与计算引擎内核底座]({{< relref "2026-11-19-cpp-systems-core-data-structures-and-kernel-design.md" >}})）。

第一环是禁用原生 `cudaMalloc`，切到 RMM 流序异步显存池。原生的 `cudaMalloc` 和 `cudaFree` 是重量级设备同步操作，每次调用不仅要花数百微秒，还会隐式卡停当前 GPU 上所有并发 Stream 流水线。SQL 引擎每秒要分配释放上千次临时列缓冲，直接调原生接口等于把并发打死。因此 `libcudf` 与 Sirius 都会在启动时通过 RMM 划出大块显存池。借助 CUDA Stream-ordered 分配器 `rmm::mr::cuda_async_memory_resource`（或 `pool_memory_resource`），分配与释放直接绑到具体的 `cudaStream_t` 上。前一个 Kernel 还没算完，后续代码就能把它的显存块异步排进同一条流的释放队列，紧接着的算子在同一流上免锁、免等待地复用同一块物理显存。

第二环是三级溢出（Spill）与锁页主机内存（Pinned Memory）铁律。面对动辄数百 GB 的离线宽表关联，单卡显存根本装不下。Sirius 在 RMM 之上搭出了三级内存管理器：**GPU Tier（高速 HBM）→ Host Tier（主机大内存降级池）→ Disk Tier（`idisk_io_backend` 本地 NVMe 兜底）**。而在 `GPU HBM <-> Host RAM` 溢写通道上，主机缓冲池必须显式分配锁页内存（Pinned Memory / `cudaMallocHost`）。

原因出在操作系统虚拟内存机制上。C++ 普通 `malloc` 或 `new` 拿到的内存页属于可换页内存（Pageable Memory），操作系统随时可能换出或挪动其物理页框。但 GPU 硬件 DMA 引擎要求物理地址绝对锁定，根本没法直接发起 DMA。一旦把普通堆指针塞进 `cudaMemcpyAsync`，CUDA 驱动只能在背后偷偷申请一块临时锁页 Staging Buffer。驱动还得拉上宝贵的 CPU 核心先用 `memcpy` 把数据拷进锁页区，最后才通知 GPU DMA 来拉。这一绕，PCIe 实际吞吐直接腰斩，CPU 周期白烧，原本异步的拷贝在主机端还退化成了同步阻塞。

第三环是双路服务器上的 PCIe Root Complex 与 NUMA 亲和性。一台双路 CPU 插多张 GPU 的机器上，`GPU 0` 物理挂在 `CPU Socket 0` 的 PCIe 根复合体下，`GPU 1` 挂在 `Socket 1` 下。要是 `GPU 0` 溢写时拿到的是 `Socket 1` 远端内存控制器上的锁页内存，麻烦就来了。每一次 H2D / D2H 拷贝都得横穿两颗 CPU 之间的互联总线（Intel UPI 或 AMD Infinity Fabric），延迟升高还会挤占另一路 CPU 带宽。因此 Sirius 初始化 Host Tier 时，会严格按硬件拓扑给每张 GPU 绑定本地 NUMA 节点的锁页内存池。多卡协同洗牌时，则优先走卡间高速 NVLink P2P DMA，直接绕开主机内存。

---

## 三、核心算子深度拆解：Join 与 Aggregate 如何在 GPU 上加速？

在数据库里，Scan 和 Filter 都是逐行独立的，上 GPU 并不难。真正拉开执行引擎差距的，是需要跨行数据重组和并发写冲突协调的两个重算子：Join 与 GroupBy Aggregate。

### 3.1 Hash Join：`cuco::static_multimap`、Cooperative Groups 与延迟物化

在 `libcudf`（以及调用它的 Sirius、`cudf-polars`）中，非排序输入的等值连接主要依托 `cuCollections`（`cuco`）并发容器，整条链路分三步走。

第一步是 Build 阶段，挑出较小的那张表作为 Build 侧，把 Join Key 列的哈希值和行号（Row Index）写进显存里的定长并发哈希表 `cuco::static_multimap`。之所以必须用 Multimap，是因为数据库 Join 普遍存在一对多或多对多匹配，同一个 Key 往往对应好几个行号。它底层采用开放寻址（Open Addressing）配线性或双重哈希探测，把所有 Key-Index 对紧凑铺在连续显存里，避免链表指针追逐。

第二步是 Probe 阶段，这里有个很容易踩的坑。传统写法是让 1 个 CUDA 线程负责 1 行数据的哈希与探测，可一碰到多列复合 Key、变长字符串 Key 或高冲突桶，单线程就要反复做跨列比较，极易扯出严重的 Warp 分化。`cuCollections` 引入了 **CUDA Cooperative Groups**（如 `cg::thread_block_tile<32>` 或更小的 Sub-warp Tile）来破局。它不再让线程单打独斗，而是把 4 个或 8 个线程编成小分队，协同完成同一行的哈希计算、开放寻址槽位加载与多列比较。队内线程按统一步调读取相邻槽位，既吃满了合并访存，也明显压低了分支分化。

第三步是两阶段 Gather Map 与延迟物化（Late Materialization）。Probe 阶段不急着拷贝整行 Payload 数据，而是先用前缀和算出匹配总数，只输出两列存 `int32` 行号的 Gather Maps（`left_indices`, `right_indices`）。最后再调一次高度优化的并行 `gather` Kernel，照着索引表把左右表的 Payload 列一次性拼装出来。这样做让核心哈希表里每条记录只占 8–16 字节的 Key/Hash 与 Row ID，大幅压低了 HBM 占用和随机写带宽压力。

> 当 Hash Join 撞上显存局部性瓶颈或输入本身有序时，策略也会跟着切。如果 Build 表极大、随机探测超出了 GPU L2 Cache 容量，自研引擎常会转向 Radix Partitioned Hash Join，先按基数分区把左右表切进共享内存或 L2 友好的小分区，再局部 Build/Probe；要是输入已经有序，或者显存紧到容不下哈希表的负载因子（Load Factor），则会改走 Sort-Merge Join（`CUB::DeviceRadixSort` 配并行 Merge-Path 或二分查找）。

### 3.2 GroupBy Aggregate：Hash-Based vs Sort-Based 与原子争用治理

GPU 上的 `GROUP BY` 聚合主要有两条路线，各自守着完全不同的工作负载边界：

| 维度 | Hash-Based GroupBy | Sort-Based GroupBy |
| :--- | :--- | :--- |
| **底层机制** | 对 Group Key 哈希并写入并发哈希表，通过 `atomicAdd` / `atomicMin` / `atomicCAS` 累加聚合状态 | 先用 `CUB::DeviceRadixSort` 按 Key 排序使相同组相邻，再执行 `reduce_by_key` 分段归约 |
| **访存特征** | 随机显存访问 + 硬件原子指令 | 100% 顺序合并访存（Coalesced），无原子写冲突 |
| **计算复杂度** | `O(N)` | `O(N log N)`（基数排序为 `O(N · k)`，`k` 为 Key 比特位宽） |
| **适用与退化边界** | 适合中等基数、数值型聚合；**低基数或重度倾斜时因原子争用严重退化** | 适合高基数、**嵌套/变长复杂类型**（如 `List`/`Struct`）、或需要有序输出（如窗口函数、`NUNIQUE`）的场景 |

直觉上，分组越少（基数越低），聚合好像应该越快；可到了 GPU Hash-Based GroupBy 里，偏偏会出现反过来的“基数悖论”。想象一下，几千万行数据全落在 10 个分组里，成千上万个线程同时往全局显存的那 10 个地址发 `atomicAdd`，硬件原子单元只能把并发请求硬生生排成单列，吞吐会立刻掉进谷底。

为了化开这堵原子争用墙，`libcudf` 和自研 GPU 算子普遍采用**三级归约（Block/Warp-Local Pre-aggregation）**。第一级在 Warp 内部，用 `__shfl_down_sync` 洗牌指令直接在寄存器里合并相同 Key 的增量。第二级落到 Thread-Block 的片上 `__shared__` 共享内存（延迟比全局 HBM 低两个数量级），先建局部哈希表或计数器，把几百个线程的更新折成少数几次写回。最后每个 Block 才向全局显存发一次 `atomicAdd`，把全局原子争用压低 1–2 个数量级。如果遇到 Key 类型复杂或基数极高，引擎就干脆切回 Sort-Based 路径。

---

## 四、CPU 与 GPU 之间是如何做调度与回退抉择的？

真把 GPU 引擎放进生产环境就会发现，没有任何一套 GPU 算子库能 100% 覆盖 SQL 标准或 Pandas API 的所有边角。因此异构系统的成败，很多时候不取决于单个 Kernel 多快，而在于怎么拿捏“谁来算”以及“算不了怎么安全退回来”。业界目前沉淀出了四种主流调度范式。

### 4.1 透明代理与试错回退：`cudf.pandas`

`cudf.pandas` 瞄准的是“零代码改动加速现有 Pandas 脚本”。它把所有 `DataFrame` 和 `Series` 都包进了一层动态代理对象（Proxy Object）里。

每次调方法时，代理层默认走 GPU-First Fast Path：先在 GPU 上尝试调 `cuDF` 实现；如果数据还停在 CPU，就透明做一次 H2D 拷贝。一旦撞上 `cuDF` 还没支持的 API、参数签名对不上，或者触发 GPU OOM，代理层捕获异常切进 Slow Path，把状态同步回 Host（D2H），再交回标准 `pandas` 重放一遍。

这种“先试再退”的兼容性确实极佳，却藏着一个很隐蔽的性能杀手：**试错税（Trial-and-Error Penalty）与 PCIe 乒乓**。只要循环热路径里反复调到一个不支持的 Pandas 方法，每一轮都会经历“进 GPU -> 抛异常 -> D2H 拷回 -> CPU 跑 -> 下一句再 H2D”的折腾。真要线上用好它，必须开 `LOG_FAST_FALLBACK=True` 把隐藏回退点挖出来，或者用 `.as_gpu_object()` 显式脱离代理层。

### 4.2 算子级计划改写与边界代价：`spark-rapids` 与 `cudf-polars`

到了具备明确逻辑与物理执行计划（IR / Catalyst Plan）的引擎里，调度决策就能前移到计划编译期，不用在运行时盲试。

RAPIDS Accelerator for Apache Spark（`spark-rapids`）扩展了 Spark Catalyst 优化器规则。它会遍历物理计划树，把支持的算子换成 `GpuFileScan`、`GpuHashJoin`、`GpuHashAggregate` 等，不支持的则留在 CPU。在 CPU 和 GPU 算子的交界处，它自动插入 `HostColumnarToGpu` 或 `GpuColumnarToHost` 转换节点。节点间 Shuffle 则交由 RAPIDS Shuffle Manager 结合 UCX / RDMA 实现 GPU-to-GPU 直传，绕开主机内存。为了防止作业盲目上卡亏本，它还配了离线工具 Qualification Tool，专门读历史 Event Log 预估 PCIe 拷贝与加速收益（ROI）。

`cudf-polars`（Polars GPU Engine）走的是更轻快的路子。用户调用 `.collect(engine="gpu")` 时，引擎扫描优化后的 LazyFrame IR 图，核查所有节点、表达式和类型是否都受 `libcudf` 支持。早期版本只要碰见一个不支持的节点，整条查询就会直接回退到 Polars CPU。新版本结合 RapidsMPF 流式运行时（以及 `RayEngine`、`DaskEngine`、`SPMDEngine`），已经能够支持更大规模的流式切分和多卡并行。

### 4.3 GPU-Native 可组合引擎与“CPU 优化器错配”：`Sirius`

和逐算子拼接不同，Sirius 选择了 **GPU-Native Composable** 路线。它不重写 SQL 解析器和优化器，而是直接复用 DuckDB（或 Apache Doris）前端，借开源计划中间表示 Substrait 接管整段物理计划。底层执行则交由 `libcudf` 配合三级内存管理器统一完成。

![Sirius：DuckDB 内嵌 GPU 原生分析执行与自动回退链路](/images/diagrams/dbres-sirius-gpu-execution.svg)

这套路线的调度原则很干脆：整段管线优先下推，遇到边界安全回退。只要 Substrait 计划里的算子、类型和标量函数都受 GPU 支持，整条查询就全程留在 GPU HBM（必要时经三级缓冲池溢出）里跑完，省去算子间 PCIe 往返。要是撞上复杂嵌套类型、特定正则回溯或未实现算子，就把子计划或整条查询透明交还 DuckDB 原生 CPU 引擎。

但 Sirius 在工程与论文里都撞出了一个更有意思的深层问题：**继承 CPU 代价模型的错配（Inherited CPU Cost Model Mismatch）**。DuckDB 算出来的 Join 顺序、Build/Probe 侧选择和物化策略，都是照着 CPU 缓存局部性、分支预测和单核指令吞吐估算出来的。把这份“CPU 最优计划”直接喂给拥有几万并发线程和 TB/s 显存带宽的 GPU，往往不是最佳走法（比如 CPU 习惯推迟某些极小过滤，或挑出不同的 Join 树形）。给异构查询优化器装上原生的 GPU-Aware Cost Model，把 HBM 容量、Kernel 启动与溢出代价显式算进计划选择，正是当下最活跃的研究方向之一。

### 4.4 自研异构调度器的四条实用决策准绳

如果团队正在自研 CPU/GPU 混合执行引擎，调度器在拍板“要不要把这段子计划扔给 GPU”前，心里要过一遍下面这条代价不等式：

$$T_{\text{gpu}} = T_{\text{H2D}} + T_{\text{launch}} + T_{\text{kernel}} + T_{\text{D2H}} < T_{\text{cpu}}$$

把不等式拆成落地的工程守则，大致收束为四条硬约束：

1. 规模与驻留阈值（Amortization Guard）：单次调用数据量太小（例如低于数百万行或几十 MB），且进显存后没法被后续算子继续复用时，直接留给 CPU。这样能避免 PCIe 和 Kernel 启动开销反噬。
2. 管线级切分优于算子级微调度（Pipeline-Level Offloading）：尽量按连续 Pipeline 甚至整个 Stage 划分，杜绝单算子“乒乓回退（Ping-Pong Fallback）”。只要边界上插进来的 `D2H + H2D` 往返时间加上 `5–20 μs` Kernel 启动税吞掉了加速红利，就把整段子计划完整留在 CPU 向量化管道里原地算完。
3. 算子与数据类型亲和性（Affinity Routing）：定长数值型的大表 Scan、等值 Hash Join、高基数 GroupBy 和全局 Radix Sort 优先派给 GPU。重度依赖复杂正则、非结构化 JSON 解析、高分支 UDF 或极小批量的运算，则直接路由给 CPU。
4. 显存水位与倾斜熔断（Headroom & Skew Guard）：下发前先结合统计信息估算 Hash Table 膨胀系数与输出基数。一旦预估显存逼近上限，或者识别出极端低基数、高倾斜键，就主动切到 Sort-Based 路径、触发分级 Spill，或者直接回退 CPU，别让一条慢查询把整张卡拖垮。

---

## 五、商业云数仓的真实账本：Snowflake、Databricks、BigQuery 为什么不拿 GPU 跑主体 SQL？

聊到这里，自然会冒出一个很现实的问题。GPU 在大表 Join 和聚合上确实能跑出几倍甚至十倍吞吐，那为什么 Snowflake、Databricks、Google BigQuery 这三大现代商业云数仓，核心 SQL 引擎依然清一色跑在通用 CPU 集群上？

答案不是云厂商写不出 CUDA 算子。一旦把视角从单机算子微基准（Micro-benchmark）拉到多租户云数仓的总拥有成本（TCO），GPU 会立刻撞上三笔绕不开的经济账。

### 5.1 云原生数仓的三道经济边界：对象存储 I/O、内存单价与潮汐空转

第一笔账出在存算分离架构的瓶颈位置上。现代云数仓都把冷热数据存在 S3、GCS 或 ADLS 对象存储里。一条典型的商业 BI 查询，有 60%–80% 的时间花在通过 25–100 Gbps 网卡拉取 Parquet 分片、解码字符串和跨节点网络 Shuffle 上。如果在计算节点插上租金高昂的 A100/H100，GPU 大多数时间只是在干等网卡和磁盘喂数据——花最贵的算力租金，去等最慢的远程 I/O。

第二笔账是每美元内存容量（`GB/$`）差得太远。分析型查询动不动就是宽表 Join、大窗口函数和高基数聚合，非常吃内存。在公有云上，同样每小时租金的通用内存型 CPU 实例（尤其是 AWS Graviton、Google Axion 等自研 ARM 实例），能买到的系统内存通常是 GPU 显存（VRAM）的 8 到 16 倍。为了凑齐 1 TB 显存装一张大表的中间状态，租多卡 GPU 节点的账单会很快击穿客户预算。

第三笔账是潮汐负载和 Serverless 弹性（Scale-to-Zero）的冲突。企业 SQL 报表与交互式查询的脉冲极强，早高峰密集刷新，夜里常常空置。CPU 虚拟仓库（比如 Snowflake Virtual Warehouse）可以在秒级拉起、扩容和自动休眠（Auto-suspend），闲置几乎不花钱。高端 GPU 实例不但基线租金贵、云端库存紧，待机功耗和容器冷启动、上下文初始化开销也大，在按量付费（Pay-as-you-go）的零碎 SQL 负载里很难摊平成本。

因此，几家头部云厂商在核心 SQL 引擎上的选择高度一致：**宁可用软件工程压榨廉价 CPU 的极限，也不让客户为昂贵的 GPU 买单。** Databricks 投入重兵打造了基于 C++ 与 AVX-512 SIMD 的向量化引擎 Photon。Snowflake 持续打磨自研 C++ 列式向量化引擎，并大举迁往 Graviton ARM 处理器。BigQuery 则靠 Dremel 引擎配合 Borg 多租户 CPU 池、Colossus 文件系统和 Jupiter 高速网络，用成千上万个廉价 CPU 核的瞬时并发吃掉 PB 级扫描。

### 5.2 三大云厂商与独立 GPU 数据库的真实分工版图

但这并不意味着云数仓排斥 GPU，而是它们把边界画得很克制：**关系代数归 CPU，张量和非结构化重算归 GPU。**

| 厂商 / 体系 | 主体 SQL / BI 引擎策略 | GPU 在平台内的真实定位与切入场景 |
| :--- | :--- | :--- |
| **Snowflake** | Virtual Warehouse 100% 运行在 CPU（Graviton / x86）向量化引擎上，不提供 GPU 加速标准 SQL 选项 | 仅在 **Snowpark Container Services (SPCS)** 与 **Cortex AI** 中挂载 GPU，专门用于 LLM 推理/微调、非结构化文档（PDF/图片/音频）解析与向量 Embedding 生成 |
| **Databricks** | 交互式数仓（Databricks SQL）默认依靠 **Photon（纯 CPU C++ 向量化引擎）** 提速降本 | 一方面在 **Mosaic AI** 中将 GPU 用于模型训练与推理；另一方面通过 **Spark RAPIDS** 插件，允许用户在超大规模批处理 ETL 与特征工程管线中按需挂载 T4/L4/A100 集群 |
| **Google BigQuery** | Dremel 引擎全程在多租户 CPU 池与 Jupiter 网络上完成扫描、Join 与 Shuffle | 当 SQL 中调用 `BQML`、`AI.GENERATE` 或多模态向量检索时，通过远程联邦调用将重算部分卸载至 **Vertex AI（GPU/TPU）**，算完再把结果列拼回 CPU 关系计划 |
| **独立 GPU 数据库**（HeavyDB / Kinetica / Theseus） | 早期试图正面取代通用 CPU 数仓的方案（如 BlazingSQL）多已退场或转型 | 存活者分化为两条窄路：一是 **HeavyDB / Kinetica** 死磕电信/军工/地理空间（Geospatial）毫秒级原位渲染与实时流分析；二是 **Voltron Data（Theseus）** 聚焦多机 NVLink + RDMA 上的百 TB 级超大规模 ETL Shuffle |

---

## 六、学术界十五年演进：从“片上算子炫技”到“TCO 归一化与软硬协同”

有意思的是，如果翻看过去十五年 SIGMOD、VLDB 与 CIDR 上的 GPU 数据库论文，会发现学术界和工业界的克制正好遥相呼应，大致走过了三代转向。

### 6.1 第一代（算子原语与片上编译融合，~2020）：把显存带宽压榨到极致

早期工作大多带着一个理想前提——假设整张数据集已经稳稳躺在 GPU 显存里，重心全放在怎么消除算子间物化和 SIMT 分支分化上。

最具代表性的是 Crystal（Shanbhag et al., SIGMOD 2020）。论文从微架构对比出发，明确指出 GPU 跑 OLAP 的瓶颈几乎全在显存带宽而非算力，并提出了 Tile-based（分块）执行模型。它不再按算子全列读写 HBM，而是以 Thread Block 为单位把切片装进片上 Shared Memory 和寄存器，在片上一次性跑完 `Filter -> Probe -> Aggregate` 整段管线。

同一时期还有 DogQC（Funke & Teubner, VLDB 2020）和 HetExchange（Chrysogelos et al., VLDB 2019）。DogQC 盯着非均匀数据过滤与 Join 展开后的 Warp 分化，在 JIT 生成的 CUDA 管线里插入基于共享内存的动态负载均衡器（Divergence Buffer）。HetExchange 则在 EPFL 的 JIT 引擎中设计了统一的异构交换算子，让同一条流水线能同时调度多核 CPU 与多块 GPU 并行跑批。

### 6.2 第二代（打破 PCIe 与显存容量墙，2020–2024）：快互联、SSD 直通与借用张量核

等视角回到“真实数据库远大于显存容量”后，研究重心开始转向硬件拓扑突破和新型计算单元借用。

在高速互联方面，Lutz et al.（*"Pump Up the Volume"*, SIGMOD 2020）挑战了“数据溢出显存后 GPU 必输 CPU”的旧定论。他们在带 NVLink 2.0 双向高带宽一致性互联的平台上，重新设计了核外（Out-of-Core）无分区 Hash Join。实验证明，只要主机到显存的通道够宽，大表留在主机内存流式喂给 GPU，照样能比 PCIe 3.0 快 18 倍、比多核 CPU 快 7.3 倍。

另一条线瞄准 SSD 直通与语义缓存。GOLAP（SIGMOD 2023）提出 *GPU-in-data-path* 架构，用 GPUDirect 把压缩列块从 NVMe SSD 阵列直接流式推进显存，边扫描边由 GPU 内核实时解压和裁剪。Mordred（PVLDB）则在 CPU-GPU 混合引擎里引入语义感知缓存（Semantic-aware Caching）与分片级协同执行，用细粒度流水把 PCIe 传输藏起来。

还有更巧的思路是向 AI 硬件借算力。现代 GPU 芯片面积和算力的大头都给了深度学习用的 Tensor Core Units（TCU），传统 SQL 只能用旁边的普通 CUDA 核心。TCUDB（SIGMOD 2022）干脆把关系型自然连接（Natural Join）和分组聚合重写成稀疏或稠密矩阵乘法（GEMM），把闲置的 Tensor Core 也拉过来跑关系代数。

### 6.3 第三代（可组合引擎与单位成本对决，2025–2026）：Sirius 与 Maximus 的反思

走到最近两年，学术界终于直面了工业界最关心的两件事：不重写现有数据库怎么接 GPU？算上云主机差价，到底省不省钱？

以 Maximus（PVLDB）和 Sirius（CIDR 2026）为代表的新一代工作，干脆放弃了从头造一座封闭 GPU 数据库的执念。Sirius 通过 Substrait 挂进 DuckDB 等成熟系统，还在评测方法上做了一次关键纠偏。它不再只比绝对延时，而是按公有云**相同每小时租金（Normalized Cost / `$/Query`）**拉齐对比。只要管住频繁回退，并用三级内存管理跑通中大型分析查询（如 TPC-H SF100），结论就很明朗。1 块中端数据中心 GPU（L4 / A10G / A100）换来的单查询耗时缩减，已经足以盖过它相比同租金 CPU 节点的单价劣势。

---

## 七、架构师判断：在 GPU 如此昂贵的今天，如何决策“GPU 与数据库的融合”？

把前面的技术细账和云成本模型合到一起，最后落回一个很实际的决策问题：硬件尤其是高端 GPU 和 HBM 这么贵，设计或演进数据系统时，到底该怎么看待 GPU 与数据库的融合？

我的判断很明确：**在通用数仓里用 GPU 全面替代 CPU 是伪命题；但在特定数据链路和新一代硬件拓扑下，按需局部融合正在从赔钱货变成高 ROI 工具。**

### 7.1 为什么说“全面替代”是伪命题，而“三个交汇点”是真需求？

如果你的目标是加速日常企业 BI 报表、高并发点查，或者满是脏字符串清洗与小表 Join 的常规数仓负载，就别急着买卡。把预算花在 CPU 向量化（吸收 Velox / DuckDB / Photon 的设计）、更好的列存编码（字典下推、延迟物化）和本地 SSD 缓存上，回报高得多。把 GPU 买进这类场景，90% 的经费最终都会耗在等远程存储 I/O、PCIe 搬运和长尾函数回退上。

真正算得过来经济账的，其实是下面三个交汇点：

1. AI-Data 同域流水线（AI-Adjacent Data Processing，当下确定性最高）：如果 SQL/ETL 的下游本来就是 GPU 上的大模型微调、批量推理（如 `SELECT AI_EXTRACT(...) JOIN ...`）、多模态预处理或向量索引（IVF-PQ / CAGRA）构建，数据终究是要上卡的。此时直接用 `cuDF`、`cudf-polars` 或 Sirius 在显存里就地做完特征过滤、宽表 Join 和窗口聚合。省下的不只是算力时间，还有“CPU 内存 -> 序列化 -> PCIe -> GPU 显存”这套双份机器开销。
2. 重算子弹性卸载池（Disaggregated Heavy-Stage Offloading）：别给整个数仓集群的每台机器都绑上 GPU，更别拿昂贵的 H100 训练卡去跑普通 SQL。更合理的做法，是借 Substrait 和可组合 GPU Worker（如 Sirius 或 Velox-cuDF），在纯 CPU 数仓旁挂一个小规模的高性价比推理卡池（如 NVIDIA L4 或 L40S）。优化器只在识别出“百 GB 级纯数值大表多路 Hash Join、全局重排序或超高基数聚合”且计算密度达标时，才把这一 Stage 弹性切给 GPU 池，算完毫秒级释放，把卡的利用率打满。
3. 统一内存架构（GH200 / CXL / APU）下的“零拷贝借带宽”：过去十年异构调度之所以别扭，病根就在 PCIe 这道窄门。等 NVIDIA Grace Hopper（GH200，900 GB/s NVLink-C2C）或 AMD MI300A 这类紧耦合架构普及，GPU 就能以远超 PCIe 的带宽直读主机大内存。没了显式 H2D/D2H 拷贝税，数据库完全可以把主存当容量层、把 GPU 当片上高带宽协处理器，按算子亲和性微秒级切换。

### 7.2 动手前的四步量化验算（Go / No-Go 清单）

在真拍板给某个数据库模块或业务流水线上 GPU 之前，不妨按顺序核完下面四道题。只要有一道答“否”，就别急着动手：

1. 看端到端 I/O 占比（Amdahl 过滤）：当前作业 Profile 里，等对象存储网络读取、CPU 解压和反序列化的时间是否低于总耗时的 40%？如果 70% 时间都在等 S3 网卡，GPU 把计算压到 0 秒也只能提速 30%，除非你能同步上马 GPUDirect Storage 和 `nvCOMP`。
2. 看显存驻留深度（Residency 过滤）：数据跨过 PCIe 进显存后，能不能在不回退 CPU 的前提下连续跑完至少 3 个重算子（比如 `Filter -> Hash Join -> GroupBy -> OrderBy`）？而且最好能在显存里把结果体积压小一个数量级以上。
3. 算云租用盈亏平衡点（`$/Query` 过滤）：设目标 GPU 实例（优先看 L4/A10G 等推理卡）每小时租金是当前 CPU 节点的 `K` 倍（通常 `K` 在 2.5 到 6 之间）。算上 PCIe 传输和回退开销，端到端加速比能不能稳稳超过 `K` 倍？只有满足 `Speedup > K`，单次查询的云账单（`$/Query`）才真的降了。
4. 看长尾维护税（Engineering Tax 过滤）：能不能通过 Substrait + `libcudf` 这类标准中间层复用社区算子，把长尾标量函数留给宿主 CPU 引擎（DuckDB / Spark / Velox）兜底？千万别在业务团队内部从零手写并维护一整套 SQL 标量函数 CUDA 库，那会变成一个永远填不完的兼容性坑。

### 7.3 全景选型对照表

| 评估维度 | 纯 CPU 向量化引擎（DuckDB / Polars / Photon） | 透明代理 / 混合插件（`cudf.pandas` / `spark-rapids`） | GPU-Native 可组合引擎（`Sirius` / `libcudf` 弹性池） |
| :--- | :--- | :--- | :--- |
| **核心优势** | 零传输开销、大内存单价极低、全 SQL 覆盖、弹性休眠友好 | 零代码或低侵入接入现有生态，兼容性兜底完善 | 全管线显存驻留、极致 HBM 吞吐、三级内存抗 OOM |
| **最容易踩的坑** | 超大规模数值 Join/Sort 受限于 DDR5 带宽上限 | 热路径回退引发 PCIe 乒乓与试错税；常驻挂载 GPU 账单贵 | 继承 CPU 代价模型导致计划次优；长尾函数仍需回退 CPU |
| **最佳甜蜜点** | 通用云数仓、日常 BI 报表、重字符串/JSON 清洗、脉冲负载 | 已有重度 Pandas/Spark 特征工程管线，与下游 GPU 训练同域 | 大规模数值型重算 Stage 卸载、AI-Data 同域预处理、紧耦合硬件 |

说到底，GPU 不是一块“插上就能降本增效”的通用数据库加速卡，而是一台高吞吐、高租金、高启动门槛，且极度依赖显存局部性的流式协处理器。看清 PCIe 和云存储 I/O 的物理边界，放下全面替代 CPU 的执念，才是硬件昂贵时代最清醒的起点。把 `libcudf` 和 Sirius 这类可组合底座用在 AI-Data 同域管线与弹性重算子卸载上，这笔账才真正算得过来。

---

> 参考资料与调研基线
> - 工业界架构与底层显存生态：Databricks *Photon: A Fast Query Engine for Lakehouse Systems* (SIGMOD 2022) · Snowflake Virtual Warehouses & Snowpark Container Services (SPCS) 架构文档 · Google BigQuery Dremel & Vertex AI 联邦推理架构 · NVIDIA RAPIDS（`libcudf` `cudf::column_view` / `apply_boolean_mask`、RMM `rmm::mr::cuda_async_memory_resource`、`cuCollections` `cuco::static_multimap`、`nvCOMP` / GPUDirect Storage `cuFile`、`cudf.pandas`、`spark-rapids`、`cudf-polars`）官方技术文档。
> - 学术界代表性论文：
>   - Sirius: *Rethinking Analytical Processing in the GPU Era* ([CIDR 2026](https://www.cidrdb.org/cidr2026/papers/p12-yogatama.pdf)) 及 `sirius-db/sirius`（Substrait 子计划拦截与基于 `cucascade` 的 GPU / NUMA-Local Pinned Host / Disk 三级内存管理）
>   - Crystal: Shanbhag et al., *A Study of the Fundamental Performance Characteristics of GPUs and CPUs for Database Analytics* (SIGMOD 2020)
>   - NVLink Out-of-Core Join: Lutz et al., *Pump Up the Volume: Processing Large Data on GPUs with Fast Interconnects* (SIGMOD 2020)
>   - HetExchange & DogQC: Chrysogelos et al., *HetExchange: Encapsulating Heterogeneous CPU-GPU Parallelism in JIT Compiled Engines* (VLDB 2019) · Funke & Teubner, *Data-Parallel Query Processing on Non-Uniform Data* (VLDB 2020)
>   - GOLAP / TCUDB / Mordred / Maximus: *GOLAP: A GPU-in-Data-Path Architecture for High-Speed OLAP* (SIGMOD) · *TCUDB: Accelerating Database with Tensor Processors* (SIGMOD 2022) · *Mordred* & *Maximus* (PVLDB).
