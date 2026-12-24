---
title: "资深 C++ 与计算引擎内核底座：内存分配器、句柄布局与核心数据结构"
slug: "cpp-systems-core-data-structures-and-kernel-design"
date: 2026-11-19T09:42:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
aliases:
  - "/2026/11/19/modern-memory-allocators-and-compute-engines/"
  - "/2026/11/18/vectorized-engine-cpp-memory-and-gpu-mapping/"
categories:
  - 操作系统与内核
  - 数据库
tags:
  - C++
  - 内存分配器
  - 向量化执行
  - Velox
  - LSM-Tree
  - 性能优化
description: "自底向上打通资深 C++ 与计算引擎内核底座：从 ptmalloc2 到 jemalloc/tcmalloc/mimalloc 的分配器演进与 ClickHouse/Doris/StarRocks/Velox 内存治理，到 intrusive_ptr 句柄布局、内存池与两阶段多态，再到无锁队列、排序归并、无分支二分、位图、概率过滤器、存储树与扁平化字符串匹配。"
draft: false
toc: true
math: true
---

在一台 64 核服务器上跑高并发 C++ 计算引擎，很快就会撞上几件和教科书不太一样的事。线程数刚拉到 32，`perf top` 排在最前面的往往不是业务算子，而是 `glibc` 里的 `__lll_lock_wait` 和 `_int_malloc`。一波大 SQL 跑完，逻辑上还活着的对象只剩 2 GB，容器的 RSS 却死死停在 40 GB，直到触发 `OOMKilled`。真去翻 Meta Velox、ClickHouse 或 DuckDB 的源码，还会发现核心热路径几乎一致放弃了 `std::shared_ptr`、`std::unordered_map`、`std::list`、`std::sort` 以及全局 `new`/`malloc`。

这些取舍很少是在纠结渐近时间复杂度 \(O(N \log N)\) 还是 \(O(1)\)，而是被现代硬件的四把物理标尺逼出来的。具体就是多核锁竞争与 64B 缓存行一致性（Cache Coherency）、TLB 覆盖率与核间 Shootdown、不可预测分支带来的流水线冲刷，以及随机小块写造成的存储放大。下面从底往上顺一遍：先看用户态内存分配器与引擎级内存治理，再拆数据面句柄与两阶段多态，最后沿着一条查询的完整路径，把内核最常用的几类数据结构理清楚。

---

## 一、现代 CPU 下的用户态内存分配器与双层治理

内存分配器本质上是“应用程序与操作系统虚拟内存之间的翻译官”。从 `dlmalloc` 到 `ptmalloc2`，再到 `jemalloc`、`tcmalloc` 与 `mimalloc`，它的每一次架构换代，都在应付四个绕不开的物理麻烦：多核锁竞争、空间局部性、TLB Shootdown，以及跨线程释放带来的碎片。

### 1.1 为什么 `dlmalloc` 与 `glibc ptmalloc2` 在现代 CPU 上会崩？

1990 年代的 `dlmalloc` 是为单核机器设计的。它先通过 `brk`/`sbrk` 向内核申请一大段连续虚拟地址，再按任意大小切分并用双向空闲链表分桶管理。同时它在每个对象头尾紧贴着写上内联边界标签（Inline Boundary Tags），方便释放时合并相邻空闲块。搬到现代多核服务器上，这套机制会立刻暴露两个原生缺陷。第一是 `brk` 堆顶钉死效应：只要堆顶附近还挂着哪怕一个 64 字节的长生命周期对象，下面空出来的 20 GB 碎片就没法收缩还给内核。第二是内联元数据污染缓存行，反复切分合并会把同一循环里连续分配的对象打散到不同的 4 KB 页上，拖垮 L1/L2 Cache 和 TLB。

Linux 默认的 `glibc malloc`（`ptmalloc2`）为了适配多核，在 `dlmalloc` 外面套了一层 Multi-Arena（最多创建 `8 × CPU 核数` 个独立持锁堆区），glibc 2.26 之后又补上了每线程私有 `tcache`。可放进高并发分析引擎里，这套补丁架构还是频频踩坑：

1. **跨线程释放与 Arena 锁竞争**：OLAP 引擎里到处都是生产者-消费者模型，I/O 线程负责分配 Buffer，Worker 线程消费完再释放。`ptmalloc2` 要求释放的内存必须还给当初分配它的那个 Arena，结果 Worker 线程被迫跨核去抢另一个 Arena 的互斥锁。线程频繁创建销毁时，大量空洞滞留在互不相通的 Arena 里，容器 RSS 就越积越高。
2. **高频 `mmap`/`munmap` 引发 TLB Shootdown 风暴**：超过 `M_MMAP_THRESHOLD`（动态调整，初始 128 KB）的分配会直接走 `mmap`，释放时立刻 `munmap`。在 64–128 核服务器上，每次 `munmap` 或 `madvise(MADV_DONTNEED)` 修改页表，内核都得发核间中断（IPI），通知所有运行该进程的 CPU 核心刷新各自的地址翻译缓存，这就是 TLB Shootdown。高并发下，多核很快就会被内核态软中断打满。
3. **缺乏在线可观测性**：`ptmalloc2` 没有内置低开销的堆采样机制，也没法精细调节脏页衰减周期，线上 RSS 缓慢爬升时很难抓到凶手。

### 1.2 现代三大分配器范式：`jemalloc`、`tcmalloc` 与 `mimalloc`

面对 `ptmalloc2` 的这三处软肋，工业界演化出了三种主流方案。

- **`jemalloc`：Size Class、两阶段衰减与可观测性**
  `jemalloc`（Jason Evans 为 FreeBSD 设计，后来在 Meta 打磨成熟）的思路很干脆：宁可接受可控的一点内部碎片，也要把不可控的外部碎片和锁竞争压下来。
  - 小对象全部向上对齐到几何级数的 Size Class（内部碎片锁在 ~12.5%–20%），同一块 Slab 只服务单一档位。元数据完全外置在全局基数树 `emap` 里，既不污染用户数据的缓存行，又能让同档位对象紧紧挨在一起。
  - 小对象分配和释放先走每线程私有的无锁 `tcache`，只有耗尽或溢满时才批量跟所属 Arena 结算。
  - 面对 TLB Shootdown，它采用两阶段惰性回收：释放的整页先进入 `dirty` 态，页表映射保留着、TLB 还是热的，下次直接零缺页复用；超过 `dirty_decay_ms` 后降级为 `muzzy` 态（`MADV_FREE`），内核内存吃紧时随时能拿走、不吃紧就不刷 TLB；再超过 `muzzy_decay_ms` 才真正调 `MADV_DONTNEED` 归还物理页（进入 `retained`）。
  - 它还内置了低开销采样剖析器（`prof:true` / `jeprof`），线上 24×7 运行的数据库不用重启就能直接抓堆火焰图查泄漏。

- **`tcmalloc`（现代版）：Linux `rseq` Per-CPU 缓存与大页感知（HPAA）**
  Google 的现代 `tcmalloc` 针对超多核云服务器做了两项关键重构：
  - 基于 Linux 4.18+ **Restartable Sequences（`rseq`）** 的 Per-CPU Cache。如果一台 64 核机器上跑着 2,000 个线程，传统 Per-Thread Cache 的缓存体积会按 `O(N_threads)` 膨胀。`tcmalloc` 把前端缓存改按物理核切分，内存锁定在 `O(N_cores)`。而且快路径读写当前核心的本地缓存，连一条原子 CAS（`lock cmpxchg`）都不需要：万一临界区中途被内核抢占或切核，内核会自动把指令指针回滚到 Abort Handler 重来一次。
  - `HugePageAwareAllocator`（HPAA）。直接开全局 `THP=always` 很容易把容器内存撑爆，HPAA 则在后端用 `huge_page_filler` 主动感知 2 MB 大页边界，把大量小对象紧挨着塞进同一张大页，归还时优先凑空整张大页再还给内核，既吃到了大页 TLB 红利，又避开了全局 THP 的内存膨胀。

- **`mimalloc`：Free List Sharding 与确定性心跳**
  Microsoft Research（APLAS 2019）推出的 `mimalloc` 代码不足一万行 C，元数据开销只有 ~0.2%，核心做法是 Free List Sharding（把空闲链表打散到页级）：
  - 先向系统申请按 4 MB（或 32 MB）严格对齐的 Segment，再切成 64 KB Page。拿到任意指针 `ptr`，做一次位运算 `ptr & ~(SEGMENT_SIZE - 1)` 就能 `O(1)` 算出所属 Segment 的元数据地址，连基数树都不用查。
  - 空闲链表直接下沉到每个 64 KB Page 内部，每页维护三条链：`free` 供归属线程直接弹出，`local_free` 暂存本线程刚释放的对象，`thread_free` 则用无锁原子头插法承接跨线程释放，避开跨核抢锁。
  - 每当 `free` 链耗尽，触发一次轻量“确定性心跳”，整批接管 `local_free` 并用一次原子交换收编 `thread_free`。连续分配出来的对象几乎全挤在同一张 64 KB 页里，空间局部性很好，极端跨线程释放下空页也能及时回收。

| 维度 | `glibc ptmalloc2` | `jemalloc` | `tcmalloc`（现代版） | `mimalloc` |
| :--- | :--- | :--- | :--- | :--- |
| **前端无锁机制** | Multi-Arena + `tcache`（跨线程释放抢锁） | Per-Thread `tcache` + Multi-Arena | **Per-CPU Cache（基于 Linux `rseq`，无原子指令）** | 线程本地 Page `free` 链 + `thread_free` 原子链 |
| **元数据寻址** | 对象内联边界标签（污染缓存行） | 外置全局基数树 `emap` | 外置 PageMap 基数树 | **对齐 Segment 位掩码 `O(1)` 寻址**（~0.2% 开销） |
| **局部性与碎片控制** | 任意切分合并，碎片与 `brk` 堆顶钉死严重 | 固定 Size Class + Slab，抗长周期碎片极强 | Size Class + **HPAA 2MB 大页紧凑打包** | **Page 级 Free List Sharding**，极强空间局部性 |
| **物理页归还策略** | 阈值触发 `munmap` / `trim`，易发 TLB Shootdown | **两阶段衰减（`dirty` → `muzzy` → `retained`）** | 后台 Release 线程配合 HPAA 按大页精准归还 | 确定性心跳及时回收空 Page，支持延迟 purge |
| **运维与可观测性** | 弱（无内置在线 Profiling） | **极强**（内置低开销 `jeprof` 采样火焰图） | 强（Google 生态 Heap Profiler / 指标丰富） | 轻量简洁，但生产级在线采样工具链不如 `jemalloc` |

### 1.3 计算引擎的双层内存治理与生产调优 Checklist

把视线抬高一层，会发现 ClickHouse、Apache Doris、StarRocks 和 Meta Velox 不约而同都用了双层内存治理。它们在底层拿 `jemalloc`（或 `tcmalloc`）兜住通用堆分配，上层则坚决自建内存池和 Arena。之所以不把一切都交给通用分配器，是因为计算引擎有三个它接不住的硬需求。一是查询级精准记账与超限 Spill 仲裁，不能让单条大 SQL 拖垮整机。二是算子级批量生命周期，数百万个聚合字符串 Key 适合用 Bump Allocator 顺序切分，算子结束时 `O(1)` 整块丢掉。三是显式 64B 对齐、`MADV_HUGEPAGE` 与 `mremap` 零拷贝扩容。

| 计算引擎 | 底层默认通用分配器 | 上层自研内存治理与核心定制机制 | 选型背后的核心考量 |
| :--- | :--- | :--- | :--- |
| **ClickHouse** | **`jemalloc`**（静态链接，拦截 `operator new` 接入 `MemoryTracker`） | 核心列与 Hash Table 使用自研 **`Allocator<clear_memory>`**：大块内存（≥ 64 MB）绕过 `jemalloc` 直接走 `mmap` + **`mremap` 零拷贝扩容**；聚合状态与变长字符串全部写入按页递增的 **`Arena`** | 用 `jemalloc` 稳住通用小对象碎片与在线 Profiling；用 `mremap` 消除超大 Hash Table Rehash 时的双倍内存峰值与拷贝开销 |
| **Apache Doris** | **`jemalloc`**（支持编译切换 `tcmalloc`，生产默认 `jemalloc`） | 多层 **`MemTracker`** 结合 `jemalloc` 的 `stats.allocated` / `dirty` 指标与线程钩子双重校准 RSS，防容器 OOM；算子内部使用 `Arena` / `ObjectPool` | 早期从 `tcmalloc` 切向 `jemalloc` 的核心动因：长周期混合负载下更低的外部碎片、通过 `dirty_decay_ms` 可控释放 RSS，以及线上 `jeprof` 排查泄漏 |
| **StarRocks** | **`jemalloc`** | 通过 `jemalloc` + 全局 `operator new/delete` 钩子将所有分配纳入分层 **`MemTracker`**（Process → QueryPool → Query → Operator），配合 `MemPool` / `Chunk` 复用与 `percpu_arena` 调优 | 高并发 MPP 节点线程数多，开启 `percpu_arena` 压低跨核锁争用，并用较激进的 decay 参数防止容器 RSS 虚高 |
| **Meta Velox** | **`jemalloc`**（Meta 内部标配）或 **`MmapAllocator`** | 上层 **`MemoryPool` 树 + `MemoryArbitrator`**（支持跨查询动态抢占内存并回调算子触发 Spill）；底层支持 **`MmapAllocator`** 管理 4 KB–2 MB 分级页池，算子内专设 **`HashStringAllocator`** 与 **`StreamArena`** | 作为嵌入式执行底座（服务 Prestissimo、Spark Gluten 等），必须把内存上限、Spill 回调与大页分配完全控制在引擎内部 |

工程选型和生产调优时，可以记住四条经验：

1. **通用 C++ 数据库与长生命周期后台服务优先选 `jemalloc`**，生产环境建议显式配置按核分片与衰减周期。千万别把 `dirty_decay_ms` 设为 `0`，否则高并发短查询会反复触发 TLB Shootdown 和缺页中断，`2000–10000` ms 通常是吞吐和容器 RSS 水位之间比较舒服的平衡点：
   ```bash
   export MALLOC_CONF="percpu_arena:percpu,background_thread:true,dirty_decay_ms:5000,muzzy_decay_ms:5000,metadata_thp:auto"
   ```
2. **超多核万级并发、重度 TLB 敏感的服务重点评估现代 `tcmalloc`**（Linux 4.18+ `rseq` 加 HPAA）。
3. **高频短命小对象、重度跨线程生产-消费释放的场景优先看 `mimalloc`**。
4. **热路径尽量别直接撞通用 `malloc`**：聚合 Key 和中间列都收口到查询级 `Arena` 与受控 `MemoryPool` 里。

---

## 二、数据面内存句柄与执行底座：`intrusive_ptr`、对齐池与两阶段多态

跨过内存分配器进入向量化引擎的数据面，C++ 基本功会集中在三处高频设计上：侵入式智能指针句柄、生命周期对齐的内存池与伪共享防御，以及按 Batch 边界切开的“外虚内实”两阶段多态。

![向量化引擎 C++ 侵入式内存底座与 CPU-GPU 三级异构流水线映射](/images/diagrams/db-cpp-intrusive-and-gpu-tiering.svg)

### 2.1 数据面为何弃用 `std::shared_ptr` 而选 `intrusive_ptr`？

列式引擎里，切片（Slice）、字典包装（Dictionary Wrap）和跨算子投影每时每刻都在共享同一块不可变字节区，想做零拷贝视图（Zero-Copy View），引用计数就是刚需。`std::shared_ptr<Buffer>` 和 `boost::intrusive_ptr<Buffer>` 的分水岭其实只有一句话：引用计数器放在对象外面，还是直接嵌在对象身体里面。

`std::shared_ptr<T>` 为了兼容没法改源码的第三方类型，走了非侵入式路线。它不得不在对象外单独开一块控制块，用来存 `strong_count`、`weak_count`、虚表指针和删除器；每个句柄因此变成占 16 字节的双指针胖结构（`{T* ptr, ControlBlock* ctrl}`）。而 `intrusive_ptr<T>` 要求类 `T` 自己内嵌一个 `std::atomic<int32_t> referenceCount_`，外面不需要控制块，句柄退化成和裸指针一样大小的 8 字节单指针（`{T* ptr}`）。

这时候常有人追问：C++11 不是有 `std::make_shared<T>()` 能把控制块和对象合并成一次分配吗，为什么 Velox 的 `BufferPtr` 和 ClickHouse 的 `ColumnPtr` 还是不用？只要亲手写一次列存 `Buffer` 分配，就会撞上 `std::make_shared` 绕不开的五道限制：

1. **撑不起“定长头部 + 变长连续数据区”的自定义内存池分配**：向量化引擎的 `64 KB` 列缓冲区通常把头部 `Buffer` 元数据和尾随的裸字节 Payload 拼在同一块内存里。做法是先向受配额管控的 `MemoryPool` 一次切出 `sizeof(Buffer) + 64KB` 对齐内存，再用 Placement `new` 在头部原地构造 `Buffer`。`std::make_shared<Buffer>()` 只能按编译期固定大小 `sizeof(Buffer)` 分配，捎带不了尾随数据区。如果改用 `MemoryPool` 拿到 `Buffer* raw` 再塞给 `std::shared_ptr<Buffer>(raw, pool_deleter)`，`shared_ptr` 构造函数会在后台悄悄调用全局 `operator new` 单独分配 24–32 字节控制块，直接打破“数据面不碰全局堆”的约束。反观 `intrusive_ptr`，计数器本就在 `Buffer` 头部结构体里，真正做到 0 次额外堆分配。
2. **缓存行密度翻倍与 ABI 传参更轻**：200 列宽表传递 `std::vector<BufferPtr>` 时，8 字节 `intrusive_ptr` 能让一条 `64B` Cache Line 装下 8 个列句柄，16 字节 `shared_ptr` 只能装 4 个，栈拷贝和寄存器传参开销同步减半。
3. **归零后挂回空闲链原地复活（Object Pool Recycling）**：临时 `Buffer` 计数归零时，在 `intrusive_ptr_release(Buffer* p)` 钩子里只需把 `p` 挂回 `MemoryPool` 空闲链，下次取出来把体内的 `referenceCount_` 复位成 `1` 就能继续用。`std::shared_ptr` 的外部控制块一旦强引用归零就不可逆销毁，复用对象还得重新分配控制块。
4. **从裸指针 `this` 零成本安全恢复**：计数器跟着对象走，任何成员函数或 C 回调里拿到 `Buffer*` 都能直接构造 `intrusive_ptr<Buffer>(this)`。`std::shared_ptr` 直接包裸指针会造出两份控制块并触发 Double Free；继承 `std::enable_shared_from_this<T>` 又得在每个对象里白塞进 16 字节 `std::weak_ptr`。
5. **砍掉多余的 `weak_count` 并定制原子内存序**：高频数据缓冲几乎不需要弱引用，自研侵入式计数只需留一个 `int32_t`。递增用最轻量的 `memory_order_relaxed`，递减用 `memory_order_acq_rel`；明确由单个 `PipelineDriver` 线程独占的局部结构，甚至能换成普通非原子整数，连硬件 `lock xadd` 指令都省下来。

当然，这不意味着全盘抛弃 `std::shared_ptr`。在低频创建的查询控制面（如 `PlanNode`、`QueryCtx`，以及需要 `std::weak_ptr` 打破父子循环引用的 `MemoryPool` 树节点）上，`std::shared_ptr` 依然兼顾了安全性与可读性。控制面重安全用 `shared_ptr`，数据面抠字节用 `intrusive_ptr` 配轻量 `span`/`string_view`，这是现代 C++ 引擎非常清晰的边界。

### 2.2 生命周期对齐的内存池与“外虚内实”两阶段多态

除了内存句柄，向量化内核还靠两套机制守住 L1i/L1d 缓存和多核扩展性。

首先是生命周期对齐和伪共享防御。大量短命的中间字符串和哈希节点，都交由绑定批次或查询生命周期的线性 `Arena` 与页级 Slab / Buddy Pool 统一接管。多线程并发写的局部统计结构，则严格加上 `alignas(64)`，防止相邻线程改写同一条 `64B` Cache Line 引起 MESI 失效风暴。

其次是“外层虚函数 + 内层模板特化”的两阶段多态。数据库算子既要动态拼出任意执行计划树，又要面对十几种物理数据类型。如果逐行调虚函数 `Value eval(Row)`，间接跳转会把 CPU 周期吃光；反过来把整棵计划树全用 C++ 模板实例化，膨胀出来的机器码又会撑爆 `32 KB` 的一级指令缓存（`L1i`）。标准解法是按 Batch 边界切开两层多态：算子之间维持 `Operator::getOutput()` 虚接口，每次吐出 `4,096` 行，把虚调用开销摊薄四千倍。进入算子内部后，马上用一层 `TypeSwitch` 跳进具体类型的紧凑模板循环 `evalTyped<int64_t>(const int64_t* __restrict__ in, ...)`，去掉分支和指针别名顾虑，编译器就能顺利生成满载的 AVX2、AVX-512 或 NEON 向量指令。（如果想继续看这套列式内存底座如何映射到 GPU SIMT 合并访存、RMM 流序池与锁页 NUMA 传输，可以对照读 [CPU/GPU 异构计算中的 SQL/ETL 加速陷阱、算子设计与调度抉择]({{< relref "2026-11-17-cpu-gpu-heterogeneous-sql-etl-survey.md" >}})。）

---

## 三、内核核心数据结构全景与缓存淘汰架构

打好了分配器和零额外分配句柄这两层地基，就可以沿着数据进入计算与存储内核的完整路线，逐一拆解 C++ 和数据库研发最常打磨的八类核心数据结构。

![数据库与系统内核中的八大核心数据结构协同执行流水线](/images/diagrams/sys-core-data-structures-pipeline.svg)

先从最贴近内存池边界的缓存淘汰结构说起。教科书标准答案 `std::unordered_map` 配 `std::list` 放进高并发 Buffer Pool，会同时撞上两堵墙。第一，每次插入都要分别分配哈希节点和链表节点，指针追来追去，单次 `get()` 就能串行吃下 4–5 次 LLC Cache Miss。第二，严格 LRU 要求每次读命中都把节点挪到链表头，结果 100% 纯读流量退化成了抢排他写锁，多核还会把头节点所在的那条 `64B` Cache Line 打废。生产级内核（RocksDB `HyperClockCache`、Meta CacheLib、Dragonfly）在物理布局上做过一整套手术，包括侵入式单块结构体合一、32 位下标压缩、SIMD SwissTable、2 MB 大页 Slab，以及用原子 `ref_bit` 替代链表移动的无锁 Clock / SIEVE 淘汰。这些细节我在专题 [生产级 C++ 缓存的侵入式布局与大模型 KV Cache 淘汰演进]({{< relref "2026-11-18-intrusive-cpp-cache-and-llm-kvcache-evolution.md" >}}) 里已经逐行拆过，这里重点看抗扫描污染策略和引擎级生命周期约束：

| 算法 | 核心机制 | 工程优势 | 代价与局限 |
| :--- | :--- | :--- | :--- |
| **LRU-K（如 LRU-2）** | 记录倒数第 \(K\) 次访问时间；未满 \(K\) 次留在历史队列，满 \(K\) 次才进主缓存 | 精准过滤单次顺序全表扫描 | 需额外维护 Ghost History Map，堆维护淘汰需 \(O(\log N)\) |
| **2Q / InnoDB Midpoint** | 拆分为 Young 区（5/8）与 Old 区（3/8），新页插入交界处，驻留超冷却时间再访问才晋升 | 严格 \(O(1)\)，实现极简，有效防大表扫描 | 比例与冷却窗口依赖静态配置，无法感知长期频次分布 |
| **传统 LFU** | 按精确访问频次分桶淘汰（双层双向链表可做到 \(O(1)\)） | 稳态热点命中率极高 | 存在**历史包袱（Aging）**：旧热点即便彻底变冷也长期占坑 |
| **W-TinyLFU** | 1% Window LRU + Count-Min Sketch 准入过滤器 + 99% 分段 LRU（Probation 20% + Protected 80%） | 兼顾突发流量与长期频次，元数据极省 | 需要周期性衰减 Sketch，并维护动态调参逻辑 |

W-TinyLFU 讨巧的地方在于拿 Count-Min Sketch（CMS）当准入门卫。所谓 Count-Min Sketch，是用几个小哈希数组近似记录每个键访问频次的概率结构。Window LRU 挤出来的候选者，必须跟主缓存 Probation 区的 Victim 比一次频次，只有 \(Freq(\text{Candidate}) > Freq(\text{Victim})\) 才放行替换。实现上非常省内存：每个计数器只占 4 bits（上限 15），一个 `uint64_t` 就能塞下 16 个计数器。每当总采样数走到阈值 \(W\)，一条位运算 `word = (word >> 1) & 0x7777777777777777ULL` 就能让整字里的 16 个频次同时折半衰减（Aging），极低成本清退过气热点。

真正把缓存塞进存储引擎 Buffer Pool 或 LLM 推理底座后，淘汰逻辑还得服从两条硬约束：

1. **Pin Count 保护与异步刷盘解耦**：算子正在扫描的页会保持 `pin_count > 0`，绝不能被驱逐。淘汰脏页前必须确认对应 WAL 先落了盘（WAL-before-Data），而且绝不能攥着缓存分片锁去写磁盘；标准做法是先把页标成 `IO_IN_PROGRESS` 并摘出候选链，放开锁之后再异步刷盘。
2. **前缀树叶到根级联淘汰（RadixAttention / Prefix Cache）**：大模型推理里共享 System Prompt 或多轮对话会形成一棵前缀树，子节点的 KV Block 强依赖父节点，节点可驱逐条件收紧为 `ref_count == 0 && children.empty()`。工程上让侵入式 LRU 只挂当前能驱逐的叶子节点；每次 `Evict()` 摘掉叶子时顺带看一眼父节点是不是变成了空壳，若是就马上推入 LRU 队列，全程保持严格 \(O(1)\) 级联回收（`xlab` 仓库的 `prefix_cache_lru.h` 实现了这一套机制）。

---

## 四、并发队列：Ring Buffer、Vyukov MPMC 与任务调度

多线程之间传数据，最顺手的写法是 `std::mutex` 套 `std::queue`。但在微秒级任务高频流转的 Pipeline 执行引擎里，每次入队出队都要抢锁、动态分配节点，并发一上来，大量 CPU 周期就浪费在上下文切换里了。无锁环形队列（Ring Buffer）改用预分配的连续数组替代链表，不过在并发模型上，SPSC（单生产单消费）与 MPMC（多生产多消费）的复杂度完全不在一个量级。

### 4.1 SPSC 的极简优化 vs Vyukov MPMC 的槽位序号同步

在 SPSC 队列里，`write_idx_` 只归生产者改，`read_idx_` 只归消费者改，根本不需要任何 CAS（Compare-And-Swap）原子交换指令。生产者只需 `load(read_idx_, acquire)` 判断队列没满，写完数据后 `store(write_idx_ + 1, release)`；在 x86 架构上，`acquire/release` 甚至不额外吐出内存栅栏指令。再往前优化一步叫 Shadow Index（本地索引缓存）：生产者自己在本地留一份 `cached_read_idx_`，只要估算空间还够，连跨核读 `read_idx_` 都省了，直到看起来快写满时才去同步一次最新的消费者进度。

可一换成 MPMC 场景，光靠全局 `head` 和 `tail` 两个原子索引就会直接出事故。假设生产者 \(P_1\) 和 \(P_2\) 同时用 `fetch_add` 抢到了槽位 `0` 和 `1`，\(P_2\) 飞快写完了槽位 `1`，而 \(P_1\) 刚好被操作系统切走还没动槽位 `0`。如果消费者看见 `tail` 已经推到 `2` 就跑去读槽位 `0`，读出来的就是还没初始化的脏内存。

工业界最经典的解法是 **Dmitry Vyukov 有界 MPMC 队列**（`xlab` 仓库里的 `cc/cclab/src/common/queue/mpmc_queue.h` 采用的就是这个设计）。它的巧思在于给每个槽位 `cell_t` 配一个单调递增的原子序号 `std::atomic<size_t> sequence_`，初始化时设为 `buffer_[i].sequence_ = i`：

```cpp
// 入队核心：先对比槽位 sequence_ 与当前 pos 的差值，再 CAS 抢占 enqueue_pos_
size_t pos = enqueue_pos_.load(std::memory_order_relaxed);
while (true) {
    cell_t* cell = &buffer_[pos & buffer_mask_];
    size_t seq = cell->sequence_.load(std::memory_order_acquire);
    intptr_t diff = static_cast<intptr_t>(seq) - static_cast<intptr_t>(pos);
    if (diff == 0) {
        if (enqueue_pos_.compare_exchange_weak(pos, pos + 1, std::memory_order_relaxed)) {
            break; // 抢槽成功
        }
    } else if (diff < 0) {
        return false; // 上一圈数据还没被消费完，队列已满
    } else {
        pos = enqueue_pos_.load(std::memory_order_relaxed); // 被其他生产者抢先，刷新进度
    }
}
cell->data_ = data;
cell->sequence_.store(pos + 1, std::memory_order_release); // 发布数据就绪
```

这套结构有三处非常漂亮的设计。第一，`sequence_` 单调递增不回绕模长，顺手消掉了 ABA 问题。第二，全局 `enqueue_pos_` 只当领号器用，CAS 可以用最轻量的 `memory_order_relaxed`，真正的 Happens-Before 同步边建立在单槽位 `cell->sequence_` 的 `release` 写与消费者的 `acquire` 读之间。第三，出队完成后把 `sequence_` 写成 `pos + buffer_mask_ + 1`（也就是 `pos + capacity`），刚好为下一圈复用这个物理槽位解锁。

### 4.2 两级伪共享（False Sharing）与 `EventCount` 防丢唤醒

自己手写无锁队列时，最容易漏掉两级伪共享：

1. **控制头伪共享**：`enqueue_pos_`、`dequeue_pos_` 和只读的 `buffer_` 必须用 `alignas(64)`（或 `std::hardware_destructive_interference_size`）隔开，否则所有生产者和消费者会在同一条 64 字节缓存行上剧烈乒乓。
2. **数组相邻槽位伪共享**：如果 `sizeof(cell_t)` 只有 16 字节，逻辑上相邻的 `buffer_[0..3]` 会挤进同一条 Cache Line，4 个核心同时操作相邻槽位照样触发失效风暴。工程上要么直接给 `cell_t` 补上 `alignas(64)`，要么用 Index Shuffling（缓存行步长重映射），把逻辑相邻的序号错开到不同的物理缓存行里。

此外，无锁队列只管非阻塞的 `try_enqueue` / `try_dequeue`，队列空了之后，消费者总不能一直空转烧 CPU。为了不退回沉重的 `std::mutex + condition_variable`，现代运行时普遍采用 **Two-Phase Wait + `EventCount`**。消费者先短时间自旋吸收微秒级抖动；准备睡觉前，先递增原子等待计数并加一道 `seq_cst` 屏障，接着必须再 Double-Check 一次 `queue.dequeue()`，确认依然为空才调 `futex_wait` 或 `std::atomic::wait` 进入内核休眠。生产者入队并 `release` 之后，同样先过屏障再看等待计数，只有真有线程在睡才触发 `futex_wake`。正常高吞吐路径全程零系统调用，也从数学上堵死了唤醒信号在消费者入睡前擦肩而过的 Lost Wakeup 漏洞。

### 4.3 从全局 MPMC 到 Work-Stealing Deque 与 Pipeline 背压

即便把内存序和缓存行对齐全做足，到了 32 核以上的任务调度器（比如向量化执行引擎或异步运行时），所有 Worker 线程挤在同一个全局 MPMC 队列上抢 `enqueue_pos_`，照样会撞上硬件扩展墙。

所以高性能调度器（Tokio、Go Runtime、`labs/runtime/pool/`）大多采用“每个 Worker 私有 Chase-Lev Work-Stealing Deque + 全局注入队列”的混合方案：

- **本地队列分离两端热点**：Worker 自己从队列底部（`bottom_`）按 LIFO 顺序压入和弹出子任务，99% 的情况完全没有跨核竞争，只有队列剩最后 1 个元素时才需要一次 CAS 跟窃取者决胜负。空闲的 Thief 线程则从别的核顶部（`top_`）按 FIFO 顺序偷任务。这样既保住了本地数据在 Cache 里的热度（LIFO），又优先偷走大粒度的父任务来减少窃取频次（FIFO）。
- **有界队列驱动 Pipeline 背压（Backpressure）**：在 Push-based 执行引擎里，上游算子往 Exchange Ring Buffer 写批次时，如果队列满了，绝不能在 Worker 线程里阻塞或自旋死等。不然一旦所有线程都被上游占满，下游消费算子永远拿不到 CPU，整台机器就会死锁。正确做法是上游把自己标成 `BLOCKED_ON_SINK`，立刻让出线程去跑下游，等下游把队列水位消费下来，再把上游重新推回就绪队列。

---

## 五、排序与外部归并：PDQSort、Radix Sort 与败者树

常有人问：DuckDB、Velox、ClickHouse 这些现代列式数据库的 `ORDER BY` 算子，为什么能比直接调 `std::sort` 快出一个数量级？拉开差距的并不是什么神秘的新渐近复杂度，而是分支预测和内存布局转换。

### 5.1 Introsort 的瓶颈与 PDQSort / Radix Sort 的突围

GCC 标准库的 `std::sort` 底层是 Introsort：以快排为主，递归深度超过 \(2\log_2 N\) 就切堆排序兜底，小数组切插入排序。它在数据库场景里有两个明显短板。一是遇到大量重复值（比如低基数维度列）时，二路分区依然会做很多无用交换；二是经典快排内层循环的 `if (a[i] < pivot)` 在随机数据下有一半概率预测失败，每次猜错都会把现代 CPU 十几级深的指令流水线整个冲空。

为了绕开这两个瓶颈，现代引擎走了两条路：

- **PDQSort（Pattern-Defeating Quicksort）**：它引入了 BlockQuicksort 无分支分区——先用无条件算术逻辑批量比较 64 个元素，把需要交换的下标写进栈上一个定长偏移数组，随后再成对交换，把分支预测惩罚压平。同时一旦检测到连续相等的 Pivot 就自动切三路分区，遇到全相等列能在线性时间内收敛。
- **Radix Sort（基数排序）与保序编码（Order-Preserving Normalization）**：比较排序的理论下界是 \(\Omega(N \log N)\)，而按 8-bit 或 11-bit 分桶的 LSD/MSD Radix Sort 复杂度是 \(O(W \cdot N)\)。为了让任意数据类型都能直接按无符号字节序走基数排序，数据库内核会先对 Key 做保序位变换：
  - 有符号整数 `int64_t` 把最高位（符号位）异或 `1`（`u ^ (1ULL << 63)`），负数就自然排到了正数前面；
  - IEEE-754 浮点数 `double` 如果符号位为 `1`（负数）就按位全部取反，符号位为 `0`（正数）则只翻转最高位（并提前统一 `-0.0` 和 `NaN` 的位置），于是所有浮点数都能直接按无符号整数甚至字节序比较；
  - 多列混合排序（例如 `ORDER BY c1 ASC, c2 DESC NULLS LAST`）根本不会拿着行号数组 `perm[i]` 去各列里做随机 Gather 比较。引擎会先把排序键拼成定长的 Normalized Prefix Key：带上 `NULL` 标记位、大端序翻转整数以及字符串前 8~12 字节截断，降序字段整体按位取反。复杂的多列比较就这样降维成了紧凑连续数组上的定长整数比较与 MSD 基数排序，只有固定前缀完全撞车时，才顺着尾随指针去比完整字符串后缀。

不过写高基数 Radix Sort（比如 256 个桶同时散射写入）时，很容易踩进一个隐蔽的硬件坑：**L1 dTLB 抖动**。256 个目标桶往往横跨 256 张不同的 4KB 内存页，远远超出了 CPU L1 dTLB（通常只有 64–96 项）的容量。工程上通常在栈或连续内存里给每个桶配一个 64 字节（正好 1 条 Cache Line）的软件写合并缓冲区（Write-Combining Buffer）。凑满 64 字节再整行刷进目标页，就能把 TLB Miss 压低几十倍。

### 5.2 外部归并排序（External Merge Sort）的极致压榨

当数据量撑爆内存预算、必须溢写磁盘归并多路有序文件（Runs）时，优化重心就转向了减少比较次数和掩盖磁盘 I/O 延迟：

1. **为什么 \(K\)-路归并用败者树（Loser Tree）不用小顶堆？**  
   在装了 \(K\) 路输入的 `std::priority_queue` 里，每次弹出最小值再塞进新元素做下滤（Sift-Down），每往下一层都要先比左右两个子节点谁更小，再拿胜出者跟父节点比，一趟共需 \(2 \log_2 K\) 次比较。败者树反过来把每一轮的败者留在内部节点，胜者一路向上只跟父节点里存的败者单挑，精确只需 \(\log_2 K\) 次比较。当排序键是较长的字符串或复合结构时，比较次数直接减半，而且树节点数组大小固定，Cache 局部性也更好。
2. **扇入比 \(K\) 的 I/O 权衡与 Block-Max 异步预读**：  
   给定可用缓冲内存 \(M\)，同时归并 \(K\) 路时，每路只能分到 \(M/K\) 的 Read Buffer。扇入太大，单次读盘粒度碎成随机 I/O；扇入太小，总归并趟数 \(\lceil \log_K(N/M) \rceil\) 上升，写盘量跟着放大。在 NVMe SSD 上，工程经验一般取 \(K \in [64, 256]\)，确保单次异步预读块在 \(256\text{KB} \sim 1\text{MB}\) 以上。更细致的调度甚至不平均轮询这 \(K\) 路，而是比较这 \(K\) 路当前内存块末尾的最大元素（Run Max-Key Prediction）。谁当前块的最大键最小，谁的缓冲区就一定最先见底，调度器优先给它发双缓冲异步 `io_uring` 预读。

---

## 六、二分查找与边界不变量：从无分支查找到谓词下推

二分查找看起来是算法入门第一课，却在系统代码里贡献了最多的 Off-by-one Bug。而在硬件层面，教科书式二分又恰恰对 CPU Cache 和分支预测非常不友好。

### 6.1 用“单调布尔谓词 + 半开区间 `[L, R)`”消灭边界 Bug

想把二分查找写得不再出错，最好的习惯是从“找等于 `target` 的下标”，改抽象成寻找单调布尔序列 `[False, False, ..., True, True]` 里的第一个 `True` 分界点：

- 维护左闭右开区间 `[left, right)`，初始为 `[0, n]`。
- 循环不变量非常干净：任何时刻，所有 `i < left` 都严格满足 `P(a[i]) == false`，所有 `i >= right` 都严格满足 `P(a[i]) == true`。
- 只要 `left < right`，取 `mid = left + ((right - left) >> 1)`（严格保证 `left <= mid < right`）。若 `P(a[mid])` 为真，令 `right = mid`；否则令 `left = mid + 1`。循环结束时 `left == right`，这就是第一个 `True` 的位置（`lower_bound` 对应 `a[mid] >= target`，`upper_bound` 对应 `a[mid] > target`）。

### 6.2 突破二分硬件瓶颈：Branchless、Eytzinger 布局与页内 SIMD

标准二分的前 \(\log_2 N - 4\) 步跳跃跨度很大，几乎步步 L3 Cache Miss，同时 `if (arr[mid] < target)` 有一半概率猜错分支。工程上有三层逐级递进的硬件加速手法。第一层是把条件跳转改写成编译为单条 `cmov` 指令的无分支二分，并顺手加上双路硬件预取：

```cpp
// 无分支二分 + 双路硬件预取（编译为单条 cmov 指令）
const T* base = arr;
size_t len = n;
while (len > 1) {
    size_t half = len >> 1;
    __builtin_prefetch(base + (half >> 1), 0, 0);
    __builtin_prefetch(base + half + (half >> 1), 0, 0);
    base += (base[half - 1] < target) ? half : 0; // 条件传送，无分支跳转
    len -= half;
}
return (base - arr) + (*base < target);
```

如果数组是静态只读索引，第二层还能把它重排成 **Eytzinger Layout**，也就是按完全二叉树的广度优先顺序存成 1-based 数组。根节点放 `b[1]`，节点 `k` 的左右子节点分别落在 `2*k` 和 `2*k + 1`。这么一排，树的前 4 层（共 15 个节点）恰好全挤在同一条 64 字节 Cache Line 里，下一步要访问的左右孩子也在内存里紧挨着。只要一句 `__builtin_prefetch(&b[k * 16])`，就能提前 4 层把整条子树的缓存行一次性拉进 L1 Cache，实测吞吐比 `std::lower_bound` 高 2 到 4 倍。

到了第三层，也就是 B+ 树节点或 Parquet 页索引这种固定宽度块内部，通常会用 AVX2 指令一次加载 8 个分割键，配合 `_mm256_movemask_ps` 与 `__builtin_ctz`，在单周期内完成多路定位。

### 6.3 谓词下推（Predicate Pushdown）与索引裁剪中的工程陷阱

存储引擎拿二分查找去定位文件块（ZoneMap / SSTable Index Block）时，有三个边界条件很容易踩坑：

1. **寻址区间块边界**：面对有序块索引，查询 `col >= L` 不能直接二分找 `first_key >= L` 的块，因为 `L` 很可能落在前一个块的 `[first_key, last_key]` 中间。正确做法是找第一个满足 `last_key >= L` 的块，或者找第一个 `first_key > L` 的块再回退一格。
2. **跨类型常量下推严禁直接强转**：假设列类型是 `int32_t`，查询条件是 `col <= 2.7` 或 `col >= 2.3`。绝不能把浮点数直接 `static_cast<int32_t>` 截断成 `2`：`col <= 2.7` 应向下取整为 `col <= 2`，`col >= 2.3` 则必须向上取整为 `col >= 3`。如果常量直接超出 `int32_t` 的表示范围，应该在计划期直接折叠成常量布尔值，免得整数溢出后再去做二分。
3. **IEEE-754 全序破坏**：`NaN` 跟任何值比较都返回 `false`，会直接破坏二分与排序依赖的严格弱序（Strict Weak Ordering）传递性。建索引和做裁剪前，必须显式把 `-0.0` 规范成 `+0.0`，并把 `NaN` 固定归位到序列末尾。

---

## 七、位图结构：Roaring Bitmap、向量化选择与 Rank/Select

位图是列式分析引擎、倒排索引和集合运算的骨架，核心问题一直很明确：怎么在稀疏场景省内存，同时又不丢掉批量位运算的吞吐？

### 7.1 Roaring Bitmap 的二级分桶与自适应容器

传统纯 `Bitset` 哪怕只存一个大整数 `100,000,000`，也要先铺开 12MB 内存。早期的 WAH/EWAH 游程压缩位图虽然省空间，却丢了 \(O(1)\) 随机定位能力，集合求交只能从头流式解码。

**Roaring Bitmap** 用二级分桶化解了这个矛盾。它把 32 位无符号整数拆成高 16 位和低 16 位：高 16 位作一级有序桶索引，每个桶覆盖 \([0, 65535]\) 的范围，再按桶内实际元素个数 \(C\) 自动切换三种容器：

- `ArrayContainer`（\(C \le 4096\)）：有序 `uint16_t` 数组。4096 这个阈值算得刚刚好，\(4096 \times 2\text{B} = 8\text{KB}\)，正好跟覆盖 65536 个比特位的完整位图体积一样大。
- `BitmapContainer`（\(C > 4096\)）：定长 `uint64_t[1024]`（恒占 8KB），数据再稠密也不会继续膨胀。
- `RunContainer`（连续区间压缩）：用 `{ uint16_t start, uint16_t len }` 记下连续 `1` 的区间，特别适合自增主键或局部聚类列。

做集合求交（`AND`）时，先在一级高 16 位索引上做双指针或跳跃（Galloping）对齐，对不上的 65536 范围直接整块跳过。桶内再按容器类型走不同快路径：`Bitmap & Bitmap` 直接跑 AVX2 按位与，顺手用硬件 `popcnt` 统计新基数，低于 4096 就自动降级回 `ArrayContainer`；`Array & Bitmap` 只需 \(O(|Array|)\) 次查表，全程不用解压。

### 7.2 列存执行：Bitmap 转 Selection Vector 与 O(1) Rank/Select

向量化算子之间传递过滤结果，组合多个过滤条件时用 Validity Bitmap（每行 1 bit）最爽快，一条按位与就能算完 64 行。可一旦过滤后只剩千分之几的存活行，再遍历满是 `0` 的字就划不来了，得把存活行号提取成紧凑数组 Selection Vector。

这一步千万别逐 bit 写 `if (word & (1ULL << b))`。正确写法是借用硬件 BMI1 指令集的 `tzcnt`（数尾随零）和 `blsr`（清掉最低位的 1），让内层循环次数严格等于 `1` 的个数：

```cpp
size_t out_idx = 0;
for (size_t w = 0; w < num_words; ++w) {
    uint64_t word = bitmap[w];
    uint32_t base = static_cast<uint32_t>(w * 64);
    while (word != 0) {
        uint32_t tz = static_cast<uint32_t>(__builtin_ctzll(word));
        sel_vec[out_idx++] = base + tz;
        word &= (word - 1); // 清除最低位的 1
    }
}
```

如果某一列 `NULL` 值极多（比如 95% 为空），还能借用紧凑数据结构（Succinct Data Structure）里的 \(O(1)\) `Rank1(i)` 查询，在常数时间内算出位图前 \(i\) 行里有几个 `1`（非空值）。具体做法是给位图套两级 Poppy 索引：每 2048 bits 建一级 Superblock，用来存全局前缀 Popcount。再往下每 512 bits（正好一条 64B Cache Line）建一级 Basic Block，存相对局部 Popcount。只多花约 3%~6% 的空间，就能直接凭 `CompactValues[Rank1(row_id)]` 定位非空值，把所有 `NULL` 占位内存全部压掉。

---

## 八、概率数据结构：Blocked Bloom、Xor/Ribbon Filter 与 HyperLogLog

在海量数据的过滤和基数统计里，只要业务允许一点可控误差（比如 1% 假阳性或不到 1% 的基数误差），内存和 I/O 开销就能往下压一到两个数量级。

### 8.1 从标准 Bloom Filter 到 Blocked Bloom 与 Ribbon Filter

标准 Bloom Filter 要把假阳性率控在 1%，需要 \(m/n \approx 9.6\text{ bits/key}\) 和 \(k=7\) 个哈希位置。工业界早就用 Kirsch-Mitzenmacher 双哈希定理（\(g_i(x) = h_1 + i \cdot h_2 \pmod m\)）把 7 次哈希降成了只算 1 次 128-bit 哈希。可真正的瓶颈还卡在访存上：这 7 个 bit 随机撒在几百 MB 位图里，查一次就会触发 7 次独立的 DRAM 随机读（7 次 L3 Cache Miss）。

为了干掉这 7 次随机访存，同时把空间继续压紧，工程上发展出两代改进：

- **Blocked Bloom Filter（Split-Block Bloom Filter）**：Parquet、DuckDB 和 Velox 的标配。它把整张位图切成 32 字节（256 bits，正好一个 AVX2 寄存器）或 64 字节（一条 Cache Line）的小块。查询时先用高 32 位哈希定位到唯一一个 Block，整次查询最多只读 1 次内存。再用低 32 位哈希在 AVX2 寄存器里乘上 8 个奇数常数，一次造出 8 路探测掩码，单条 `_mm256_testc_si256` 指令一个周期就能判出是否命中，吞吐能抬高 5~10 倍。
- **Xor Filter 与 RocksDB Ribbon Filter**：标准 Bloom Filter 离信息论理论下界 \(\log_2(1/p)\) 还有 44% 的空间冗余。如果集合建完后只读不改（例如 SSTable 落盘或 Hash Join Build 结束），就能用超图剥离（Xor Filter）或高斯消元解稀疏线性方程组（Ribbon Filter），只需 7.0~7.7 bits/key 就能做到同样的 1% 假阳性率，省下近三成内存，且每次查询固定只访存 3 次。

把 Blocked Bloom Filter 用作向量化引擎的 Hash Join Runtime Filter 时（Build 端顺手造好下推给大表 Scan 算子），工程上还得配两道自适应熔断。如果 Build 端表太大、Filter 体积撑爆 L3 Cache，就直接不生成。如果 Scan 端跑过几个 Morsel 后发现拦截掉的行数不到 10%，就立刻关掉，省得为几乎全命中的表白交哈希计算税。

### 8.2 HyperLogLog（HLL）基数估算的核心直觉

HyperLogLog 用来解决“拿极小内存估算亿级不同元素个数（NDV）”的问题。它的数学直觉其实很朴素：把元素均匀哈希成二进制串后，碰上“连续 \(k\) 个前导 `0`”的概率是 \(2^{-(k+1)}\)。你见过的最长前导零越长，说明背后独立元素的规模大概率越大。

单看一次极值很容易撞大运拉偏，所以 HLL 取哈希的高 \(p\) 位（比如 \(p=14\)）把数据随机分进 \(m = 2^{14} = 16384\) 个桶。每个桶只花 6 bits 记下见过的最大前导零位数，总内存恒定为 12KB，标准误差只有 \(\approx 1.04/\sqrt{m} \approx 0.81\%\)。汇总各个桶时，千万不能取算术平均数，因为 \(2^{M[j]}\) 属于重尾分布，一两个偶然偏大的桶就会把均值整个带歪。HLL 改用调和平均数 \(E = \alpha_m m^2 (\sum 2^{-M[j]})^{-1}\)，取倒数后天然压住了异常大值的权重。而当真实基数很小、大量桶还是 `0`（空桶数 \(V\) 偏高）时，就无缝切到基于泊松分布的 Linear Counting 公式 \(m \ln(m/V)\) 来修正小基数偏差。

---

## 九、存储引擎核心：B+ Tree 与 LSM Tree 的读写放大与并发演进

如果拿 **RUM 猜想**（Read、Update、Memory-Space 三种开销不可能同时压到最低）来看存储引擎，B+ 树和 LSM 树刚好站在光谱的两头。

- **B+ 树的隐性写放大**：B+ 树主打读优化，点查稳定在 \(O(\log_B N)\)。但原地更新（In-place Update）碰上随机写时，代价非常沉重：就算只改一行 100 字节的记录，也得把整张 16KB 数据页刷盘。为了防断电写半页损坏（Torn Page），还得先写 Redo Log 再写 16KB Doublewrite Buffer，实际随机写放大常常超过 300 倍，页分裂也让平均空间填充率停在 \(\ln 2 \approx 69\%\) 左右。
- **LSM 树的 Compaction 权衡**：LSM 树用 `WAL + MemTable (SkipList)` 把随机写全转成内存写和顺序追加，把整理成本后移给后台 Compaction，主流策略在读写与空间放大之间各自站队：
  - **Leveled Compaction（RocksDB 默认）**：每层内部 SSTable 范围互不重叠，相邻两层容量呈 \(T=10\) 倍增长。点查每层最多看 1 个文件、空间放大很低（约 10%），代价是同一条数据下沉时每层都要反复重写归并，写放大典型值在 10~30 倍。
  - **Size-Tiered / Universal Compaction**：同量级文件攒够就合并，每层只写 1 次，写放大压到 2~5 倍；代价是同层文件范围大量重叠拉高读放大，而且 Major Compaction 期间需要预留 50%~100% 的额外磁盘空间。

### 9.1 高并发 B+ 树的并发控制演进：从 Crabbing 到 OLC

传统悲观锁蟹行（Latch Crabbing）往下遍历时得同时锁住父子节点，哪怕纯读操作也要在根节点上对 `RWLatch` 做原子引用计数修改（`fetch_add`/`sub`）。放到 64 核 CPU 上，根节点的 Cache Line 很快就会被一致性流量打满。现代内核顺着两条路拆掉了这把锁：

- **B-link Tree（PostgreSQL 采用）**：每个节点多带一个 `right_sibling` 指针和最大边界 `high_key`，把“节点分裂”和“往父节点插分隔键”解耦。并发读线程顺着旧指针掉进刚分裂完的节点时，只要发现 `search_key > high_key`，顺着右兄弟指针往右挪一步就行，不需要同时锁住父子两层。
- **Optimistic Lock Coupling（OLC，LeanStore / Umbra 标配）**：每个节点只留一个 64-bit `version_lock`。读线程向下遍历时不做任何原子写内存操作：先读父节点版本号 \(v_p\)，拿到子节点指针并读子节点版本号 \(v_c\)，再回头核对父节点版本号是不是还等于 \(v_p\)。没变就安全放行，变了就乐观重试。读路径零共享内存写入，多核读扩展性几乎呈线性。

### 9.2 大 Value 下的 KV 分离（WiscKey / Integrated BlobDB）

一旦 Value 体积超过 1KB，让 LSM Compaction 反复搬运庞大的 Value 就会把磁盘带宽吃穿。WiscKey 和 RocksDB BlobDB 的解法很直接，就是把 Key 和 Value 拆开存。大 Value 直接顺序追加写进独立的 Blob 文件，LSM 树里只留 `Key -> {blob_file_id, offset, size}` 指针，LSM 本身立刻瘦身几十倍。

拆开之后，工程上主要还得解决两个衍生麻烦。一是 Blob 垃圾回收（GC）。RocksDB Integrated BlobDB 把 Blob 生命周期和 SSTable Level 绑在一起，Compaction 时按废弃率顺带流式重写，避开了独立 GC 反向查 LSM 的高昂开销。二是 Range Scan 容易退化成随机读：做法是吃满 NVMe SSD 的高队列深度，配合 `io_uring` 对接下来一批相邻 Key 指向的离散 Blob Offset 发起批量异步并行预读。

---

## 十、字符串匹配：SIMD 预过滤、Z-Algorithm 与扁平化 AC 自动机

面试算法题很爱考 KMP 的 `next` 数组，但真去翻 ClickHouse、Velox 或者高性能 `grep` 的源码，几乎看不到用标准 KMP 来跑 SQL `LIKE '%pattern%'`。

### 10.1 为什么工业界放弃纯 KMP，转向 SIMD Rare-Pair Filtering？

KMP 确实有严格的 \(O(N + M)\) 理论上界，可工程上它必须逐字节扫主串。内层失配回跳 `while (j > 0 && text[i] != pat[j]) j = next[j - 1];` 带着强数据依赖和频繁条件跳转，直接堵死了超标量 CPU 的指令级并行。

现代向量化引擎用的是 **SIMD 稀有字符对预过滤**（`memchr::memmem` 与 Volnitsky 都是同类思路）。做法是从模式串里挑出首尾字符（或者英文语料里最稀有的两个字符及其间距 \(\Delta\)），广播填满两个 256-bit AVX2 寄存器。扫主串时，每步直接跨 32 字节，并行检查位置 `i` 和 `i + delta` 有没有同时命中这两个字符：

```cpp
__m256i eq1 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const __m256i*)(text + i)), v_first);
__m256i eq2 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const __m256i*)(text + i + delta)), v_last);
uint32_t mask = _mm256_movemask_epi8(_mm256_and_si256(eq1, eq2));
```

99.9% 的时候 `mask == 0`，主循环连分支都不用走，直接 `i += 32` 跨过去。只有极少数 `mask != 0` 的位置，才用 `__builtin_ctz(mask)` 取出偏移量调一次 `memcmp` 核对中间字符，单核吞吐轻松跑到十余 GB/s。

### 10.2 Z-Algorithm 的对称性与 AC 自动机工程重构

除了单模式预过滤，还有两套字符串算法经常在解析器和多关键词过滤里出现：

- **Z-Algorithm vs KMP**：KMP 的 \(\pi[i]\) 定义为“以 \(i\) 结尾的最长匹配真前缀”；Z-Algorithm 的 \(Z[i]\) 则定义为“以 \(i\) 开头的后缀与原串的最长公共前缀（LCP）”。维护当前向右延伸最远的匹配窗口 \([L, R]\)（Z-Box），当 \(i \le R\) 时直接复用镜像 \(Z[i - L]\) 跳过已知相等的字符，超出 \(R\) 才向右扩展。算字符串周期和后缀前缀关系时，它往往比 KMP 更直观。
- **Aho-Corasick（AC 自动机）的扁平化重构**：做多模式匹配（如 `LIKE ANY` 关键词集合或敏感词过滤）时，如果按教科书写成 `struct Node { Node* next[256]; Node* fail; }`，单节点光指针就超过 2KB，缓存很快被撑爆，匹配时顺着 `fail` 链反复 `while` 回跳还会制造极不稳定的指针追逐延迟。工程重构一般分两步走：
  1. **补全为 DFA 状态转移表（Trie Graph）**：BFS 构建 `fail` 指针时，只要当前节点缺字符 `c` 的出边，就直接把 `trie[u].next[c] = trie[trie[u].fail].next[c]` 固化进转移表。主串匹配的内层循环马上缩成零分支、零回跳的一行查表：`state = dfa[state].next[byte]`。
  2. **字符集等价类压缩 + Double-Array Trie（双数组 DAT）**：先用 256 字节查找表把模式串里压根没出现过的字符全折成同一个 `class 0`，把转移表列宽压薄几倍；再用紧凑的 `base[]` 和 `check[]` 两个一维 `int32_t` 数组替掉二维稀疏矩阵，整个自动机就能稳稳装进 L2/L3 Cache。

---

## 十一、结语：把十类底层结构串回一条查询的生命线

回过头把这十个章节摊开来看，它们并不是一堆零散的算法词条，而是同一条现代分析查询从进门到落盘、逐跳经过的硬件协同链路：

1. 查询刚落到内存分配层，就由 Per-CPU 分配器（TCMalloc `rseq` / jemalloc）与 Arena 线性池兜住碎小对象的锁竞争和释放开销，列块本身则靠 COW 侵入式引用计数免去跨算子防御性拷贝（详参[《COW Column、多列 RF 与 Exact Count Distinct》]({{< relref "2026-11-22-cow-column-multicolumn-rf-and-exact-count-distinct.md" >}})）；
2. 扫描存储页时，无分支二分与 Eytzinger 索引快速切出 ZoneMap 边界，B+ 树 OLC 或 LSM + BlobDB 扛住多核并发读与写放大权衡；
3. 过滤与连接阶段，Blocked Bloom Filter 用单条 AVX2 指令挡掉 90% 无关行，SIMD 稀有字符对与扁平化 DFA 高速筛过字符串，存活行压进 Roaring Bitmap 与 `tzcnt` Selection Vector，再交给为 L1/L2/L3 缓存分层特化的 Hash Table（专项源码拆解见[《OLAP 查询引擎中的 Hash Table 深度调优》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}})）；
4. 遇到跨批排序或超内存 Spill，败者树 K 路归并与 `Run Max-Key` 异步预读吃满 NVMe 队列深度；而引擎运行期需要高频增删且保持指针稳定的内部对象池，则指向新一代分段连续结构（如[《C++26 `std::hive` 实现原理》]({{< relref "2025-07-17-std-hive-internals.md" >}})）。

说到底，教科书用大 O 符号压扁了所有常数因子，而 C++ 系统内核真正的胜负手恰恰全在常数因子里。一条 64 字节 Cache Line 塞进了几次有效探测，一次分支预测失误浪费了多少时钟周期，一次跨核原子写掀起了多大的缓存一致性流量。脑子里常挂着这把物理标尺，再看任何新数据结构，几分钟就能看清它在真实硅片上的上限与死穴。

---

> **参考资料与源码基线**
> - **内存分配器**：Jason Evans, *A Scalable Concurrent malloc(3) Implementation for FreeBSD* (BSDCan 2006) & `jemalloc` 调优文档 · Google TCMalloc Design Docs（[Restartable Sequence `rseq` Per-CPU Caching](https://github.com/google/tcmalloc/blob/master/docs/rseq.md) & `HugePageAwareAllocator`）· Daan Leijen et al., *Mimalloc: Free List Sharding in Action* (APLAS 2019)。
> - **计算引擎内存治理与数据面句柄**：Meta Velox `velox/buffer/Buffer.h`（`boost::intrusive_ptr<Buffer>`）与 `velox/common/memory/`（`MemoryPool`、`MemoryArbitrator`、`MmapAllocator`、`HashStringAllocator`）· ClickHouse `src/Common/Allocator.h`、`Arena.h`、`COW<IColumn>::intrusive_ptr` · DuckDB `DataChunk` / `ArenaAllocator` · Apache Doris / StarRocks `MemTracker` 实践。
> - **内核数据结构参考原型（`xlab` 仓库）**：缓存管理（[lru.hpp](https://github.com/LiShuMing/xlab/blob/main/cc/cclab/src/utils/lru.hpp)、[prefix_cache_lru.h](https://github.com/LiShuMing/xlab/blob/main/cc/cclab/src/utils/prefix_cache_lru.h)）、无锁队列（[mpmc_queue.h](https://github.com/LiShuMing/xlab/blob/main/cc/cclab/src/common/queue/mpmc_queue.h)）与 Work-Stealing 线程池（[labs/runtime/pool/](https://github.com/LiShuMing/xlab/tree/main/labs/runtime/pool)）。
