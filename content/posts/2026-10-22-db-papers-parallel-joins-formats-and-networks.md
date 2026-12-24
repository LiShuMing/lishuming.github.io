---
title: "多核并行、主存连接与数据表示精读：Morsel 调度、硬件哈希连接、LIP、开放列存与高速网络"
slug: "db-papers-parallel-joins-formats-and-networks"
date: 2026-10-22T13:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
description: "从跨 NUMA 插槽带宽塌缩、2MiB 大页 TLB 抖动、星型连接基数估错、列存解码墙到微秒级 RDMA 网络协议税，深度拆解 Morsel 驱动并行、硬件感知主存哈希连接、LIP 前瞻过滤、开放列存内嵌执行与高速网络数据库重设计。"
toc: true
math: true
categories: ["数据库"]
tags:
  - 论文精读
  - 执行引擎
  - Hash Join
  - 列式存储
  - RDMA
series: ["数据库经典论文精读"]
---

> 本系列第 7/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：查询执行范式演进]({{< relref "2026-10-22-db-papers-query-execution-vectorization-and-jit.md" >}}) · [下一篇：存储结构与缓冲管理演进]({{< relref "2026-10-22-db-papers-lsm-rum-and-modern-buffer-managers.md" >}})

上一篇顺着向量化批处理和即时编译（JIT）两条路，把火山模型逐行调用虚函数的 CPU 指令开销压了下来。可单核流水线不再空转之后，我发现执行引擎很快会撞上另一堵更难察觉的墙：数据在内存插槽、各级缓存、文件编码和网卡之间来回搬运的开销。

不妨在白板上放一条最常见的分析查询。一台 4 插槽、64 硬件线程的服务器，要从 Parquet 文件扫出 1 亿行事实表，连上几张维表或另一张亿级大表，再经由 100GbE 或 InfiniBand 网络汇总状态。只要沿用教科书里的朴素做法，每往下一层都会掉进一个硬件坑里。

往内存里看，静态分片跨插槽读写会让 4 路机器的有效内存带宽从 `121 GB/s` 跌到 `41 GB/s`，哈希桶少对齐十几个字节就会白背 50% 的缓存缺失。往查询计划里看，星型连接只要估错一张维表的选择率，最坏计划能比最优计划慢出十几倍。往存储和网络两侧看，直接读 Parquet 转 Arrow 时超过 90% 的时间都花在加载和解码上；而把分布式数据库搬上微秒级 RDMA 之后，传统两阶段提交的控制消息税反而吃光了扩容算力。

这次精读的五篇论文正好串起数据的完整物理旅程。前两篇看 `#25`（Morsel 调度）和 `#23`（主存哈希连接），接着看 `#22`（LIP 前瞻过滤），最后由 `#45`（开放列存）和 `#46`（高速 RDMA 网络）收尾。它们依次回答多核 NUMA 调度、缓存与 TLB 哈希连接、跨算子早筛、开放列存解码和 RDMA 协议重构。

---

## 多核 NUMA 与主存哈希连接：从静态 Exchange 到细粒度硬件协同

放到多核主存机器上，三个看似分开的问题其实绑在同一组硬件约束上：连接输入要不要物理重分区、倾斜和并发干扰下怎么喂饱所有核心、以及怎么防住一次基数估错拖垮整条星型流水线。先通过下面这张图看清 `#25`、`#23` 和 `#22` 在执行引擎里是怎么咬合的：

![多核主存连接流水线：NUMA Morsel 调度、LIP 前瞻过滤与硬件感知哈希连接](/images/diagrams/paper-par-morsel-radix-lip.svg)

### Morsel-Driven Parallelism：用十万行细粒度工作窃取统一 NUMA 亲和与多核弹性 {#paper-25}

> **论文信息**：Viktor Leis, Peter Boncz, Alfons Kemper, Thomas Neumann. *Morsel-Driven Parallelism: A NUMA-Aware Query Evaluation Framework for the Many-Core Age*. SIGMOD 2014, pp. 743–754. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/morsel-driven-parallelism-a-numa-aware-query-evaluation-framework-for-the-many-core-age.pdf)（核心图示见 p. 1 `Figure 1` 流水线切分、p. 4 `Figure 4–5` 调度器状态机、p. 5 `Figure 6` Morsel 粒度曲线与 p. 6 `Figure 7` 带标签哈希表指针）。

从 Volcano 时代开始，传统并行数据库习惯采用计划驱动并行（Plan-Driven Parallelism）。优化器在编译期往计划树里塞进 `Exchange` 算子，把并行度 \(p\) 写死成 \(p\) 条独立克隆的流水线，靠哈希或轮询队列在线程间推数据。

这套做法在磁盘是瓶颈的年代很好用，可一搬到 4 插槽、32 核、64 硬件线程的主存服务器上，三个结构问题立刻暴露出来。这里先补一句硬件背景：多插槽服务器采用非一致内存访问（NUMA），每个 CPU 插槽连着自己的本地内存条，读隔壁插槽的内存必须走跨插槽互连总线（如 QPI），不仅延迟翻倍，总带宽也会被总线堵死。

- **编译期静态分片扛不住运行时倾斜和干扰**：就算把输入表按行数严格均分成 \(n/t\) 份，各分片过了 `WHERE` 之后剩下的行数也可能差出百倍。哪怕数据绝对均匀，只要另一个并发查询临时占走 1 个核，拖慢其中一条子计划，其余 63 个线程就得在屏障处干等。
- **跨插槽 `Exchange` 洗牌把 QPI 互连打满**：每次跨线程哈希重分区，都要把整批数据写出再跨插槽读走。论文在 4 路机器上实测过，Nehalem EX 全本地带宽有 `93 GB/s`（延迟 `161 ns`），混进 75% 远端访问就降到 `60 GB/s`。换到内存控制器更强的 Sandy Bridge EP 上，全本地 `121 GB/s`（`101 ns`）会直接跌到 `41 GB/s`（`257 ns`），本地和远端的差距随硬件升级越拉越大。
- **并行度没法按负载随时伸缩**：\(p\) 条子计划一旦启动并攒下本地状态，中途既腾不出线程让给新来的高优短查询，短查询跑完后也没法立刻接管空出来的核。

HyPer 团队提出的 Morsel 驱动并行（Morsel-Driven Parallelism）干脆砍掉了编译期的 `Exchange` 算子。引擎给每个硬件线程死绑（Pin）唯一一个工作线程，省去操作系统迁线程和上下文切换。关系表在物理内存里按插槽交错切分成许多小块，叫做 **Morsel（碎块，默认约 \(100{,}000\) 行）**。编译器只在物化边界处把查询树切成若干并行流水线段（比如先扫 \(S\) 建表、再扫 \(T\) 建表、最后流式扫 \(R\) 连续探测 \(S\) 和 \(T\)），交由 `QEPobject` 跟踪段间依赖：

> "A task that is assigned to such a worker thread consists of a pipeline job and a particular morsel on which the pipeline has to be executed." *(PDF p. 4)*

无锁调度器（Dispatcher）只在 Morsel 边界派活，把弹性和局部性一次做齐。每个线程先领自己所在 NUMA 插槽上的本地 Morsel，算出的中间结果和最终输出也一律写回本插槽内存。只有本插槽的 Morsel 干完了，线程才会跨插槽“窃取（Work Stealing）”慢核没干完的碎块，而且窃取算出的输出依然落在自己本地插槽，不给下一阶段留远端读写的债。

同时，只要新查询到来或优先级变了，工作线程跑完手头这十万行（微秒到毫秒级），就能零锁切去帮新查询的 `QEPobject` 干活。论文 `Figure 6`（PDF p. 5）在 64 线程上扫过 Morsel 大小：超过约 \(10{,}000\) 行后，无锁原子队列的调度开销就淹没在噪声里了。因为 HyPer 用 LLVM JIT 把同段算子编成了寄存器紧耦合循环，Morsel 不必像向量化 Vector 那样缩得很小去硬塞 L1 Cache。定在 \(100{,}000\) 行，刚好兼顾低调度频率和抗倾斜弹性。

砍掉 `Exchange` 之后，所有线程得直接共享连接、聚合和排序状态，这就要求算子本身配合硬件原语做改造：

1. **两阶段定容分配 + 16-bit Tag 无锁哈希连接**：如果边扫构建表边往全局哈希表扩容插入，不是抢锁就是估错容量白占内存。HyPer 把构建拆成两步。第一步各线程把过滤后的构建行收进 NUMA 本地私有缓冲，屏障处一加总就得到精确行数（Perfect Sizing），随即用 `mmap` 分配不少于 \(2\times\) 指针数的桶槽数组（按插槽交错并用首次触碰映射 `2 MB` 大页）。第二步所有线程并发用单条原子 `CAS` 把元组指针挂到桶头链表。之所以这么轻，是因为哈希连接的写读阶段天然分离：

   > "For low-cost synchronization we exploit the fact that in a join the hash table is insert-only and lookups occur only after all inserts are completed." *(PDF p. 6)*

更有巧思的是桶头指针的布局。x86-64 的虚拟地址实际上只用低 48 位，高 16 位平时空着。HyPer 顺手把这 **16 位改造成微型标签 Bloom 过滤器**（按哈希高比特置 1~3 个 bit，见 `Figure 7`）。看下面这段精简的 C++ 核心循环，无锁插入和早筛的意图一目了然：

   ```cpp
   // 64 位桶头条目：[63..48: 16-bit Bloom Tag] | [47..0: 48-bit Tuple Pointer]
   static constexpr uint64_t PTR_MASK = (1ULL << 48) - 1;

   // 构建阶段（Insert-Only）：无锁原子 CAS 挂入链表并累积 16 位标签位图
   void insertTagged(std::atomic<uint64_t>& head, Tuple* t, uint64_t hash) {
       uint64_t tagBit = 1ULL << (48 + (hash >> 58 & 0xF)); // 取高位映射 1-bit 标签
       uint64_t oldHead = head.load(std::memory_order_relaxed);
       uint64_t newHead;
       do {
           t->next = reinterpret_cast<Tuple*>(oldHead & PTR_MASK);
           newHead = reinterpret_cast<uint64_t>(t) | (oldHead & ~PTR_MASK) | tagBit;
       } while (!head.compare_exchange_weak(oldHead, newHead, std::memory_order_release));
   }

   // 探测阶段（只读免锁）：高 16 位未命中即当场淘汰，省去跨 NUMA 追逐元组指针
   inline Tuple* probeFirst(const std::atomic<uint64_t>& head, uint64_t hash) {
       uint64_t entry = head.load(std::memory_order_relaxed);
       uint64_t probeTag = 1ULL << (48 + (hash >> 58 & 0xF));
       if ((entry & probeTag) == 0) return nullptr; // 零指针解引用早筛！
       return reinterpret_cast<Tuple*>(entry & PTR_MASK);
   }
   ```

大事实表来探测时，如果很多行本来就配不上，光比一下桶头 64 位字的高 16 位就能直接拒绝，连跨插槽去追构建元组的那次缓存缺失都省了。统计 TPC-H 和星型基准 SSB 会发现，最大探测表分别占到连接总输入行数的 **97.4%** 和 **99.5%**。把小维表的哈希表放全局、让探测端留在本地流式扫完，比把百倍体量的探测表拿去哈希洗牌划算得多。

2. **两级抗倾斜聚合与精确分隔符归并排序**：`GROUP BY` 经常同时混着少数占总行数 80% 的热键（比如默认国家码 `'US'`）和几百万个长尾冷键。纯共享哈希表会在热键槽上抢锁抢死，纯线程私有全量哈希表又会把内存撑大 \(64\times\)、拖垮收尾合并。HyPer 的折中非常实用：每个工作线程先在 L1/L2 里放一张几千槽的定容私有小表，把高频热键就地累加消化掉；槽满溢出的元组，就按哈希高比特写进本插槽的溢出分区缓冲，等扫描屏障一过，各线程按分区无锁认领汇总。

类似的思路也用在 `ORDER BY` 并行归并排序上。各线程先各自把本地块排好序，再在所有有序段上做跨段二分查找，精确切出 \(t\) 个等体积分位边界（Exact Separators），保证归并阶段零锁、零倾斜：

   ```cpp
   // 精确分隔符并行归并：在 p 个已排序本地段 runs[0..p-1] 中二分定位全局排名 targetRank
   // 使第 k 号工作线程独占归并 [sep[k], sep[k+1]) 区间，全程零锁、零负载倾斜
   Key findExactGlobalQuantile(const SortedRun* runs, int p, size_t targetRank) {
       Key lo = minKeyAllRuns(runs, p), hi = maxKeyAllRuns(runs, p);
       while (lo < hi) {
           Key mid = midpoint(lo, hi);
           size_t rankSum = 0;
           for (int i = 0; i < p; ++i) {
               rankSum += runs[i].lowerBoundIndex(mid); // 每段 O(log N_i) 二分计数
           }
           if (rankSum < targetRank) lo = nextKey(mid);
           else                      hi = mid;
       }
       return lo;
   }
   ```

把论文在两代 4 插槽硬件上的实测放进同一张表里（PDF p. 2, 9–10），NUMA 局部性和细粒度弹性的收益看得很清楚：

| 评测维度 | 4 路 Nehalem EX（32 核 / 64 线程） | 4 路 Sandy Bridge EP（32 核 / 64 线程） | 关键物理原因 |
| :--- | :--- | :--- | :--- |
| **全本地内存带宽 / 延迟** | `93 GB/s` / `161 ns` | `121 GB/s` / `101 ns` | 每插槽独立内存控制器就近喂数 |
| **25% 本地 + 75% 远端混合** | `60 GB/s` / `186 ns` | `41 GB/s` / `257 ns` | QPI 跨插槽链路拥塞随单路带宽提升而恶化 |
| **NUMA 感知 vs OS 默认放置** | 平均快 **`1.57×`**（最高 `4.95×`） | 平均快 **`2.40×`**（最高 `5.81×`） | 优先本地消费 Morsel + 中间态必写本地插槽 |
| **TPC-H SF100 / 单核受扰降幅** | 均耗 **`0.45s`**（`28.1×`）；受扰仅跌 **`4.7%`** | 静态 \(n/t\) 均分受单核干扰暴跌 **`36.8%`** | 十万行粒度无锁工作窃取抹平长尾慢核 |

---

### Main-Memory Hash Joins：无分区直探与多趟 Radix 在 TLB 及缓存行上的真实较量 {#paper-23}

> **论文信息**：Cagri Balkesen, Jens Teubner, Gustavo Alonso, M. Tamer Özsu. *Main-Memory Hash Joins on Modern Processor Architectures*. IEEE TKDE（扩展自 ICDE 2013）, 共 14 页. [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/main-memory-hash-joins-on-modern-processor-architectures.pdf)（核心图示见 p. 2 `Figure 1–2` 两大家族框架、p. 5 `Figure 5–7` 桶锁同置与对齐、p. 7–9 `Figure 10–13` 六平台吞吐对比与 p. 12–13 `Figure 19` 大页 TLB 崩塌分析）。

看完 `#25` 用无分区全局哈希表在 TPC-H 上跑出好成绩，我当时马上有个疑问。如果连接的不是“小维表 × 大事实表”，而是两张双双过亿、远超 L3 Cache 和 TLB 覆盖范围的大表呢？这种场景下，无分区直探（Hardware-Oblivious）还能赢过多趟基数分区连接（Hardware-Conscious Radix Join）吗？

之前 Blanas 等人在 SIGMOD 2011 给出过一个流传很广的结论：现代 CPU 的乱序执行和超线程已经足以掩盖缓存缺失，所以简单的无分区连接能胜过复杂的 Radix 连接。ETH Zurich 的 Balkesen 团队没有轻信这个说法。他们找来 **6 套异构服务器平台**做横向对照。一边是 Intel Nehalem、Sandy Bridge、4 路 Xeon E5-4640 和 AMD Bulldozer，另一边是高硬件线程的 Sun UltraSPARC Niagara T2 和 256 线程 SPARC T4。负载也分两组对照：模拟主外键不对称的 **Workload A**（\(|R| = 16 \times 10^6, |S| = 256 \times 10^6\)，16B 元组），以及模拟双大表对称连接的 **Workload B**（\(|R| = |S| = 128 \times 10^6\)，8B 元组）。等两边都调优到微架构极限，结论完全翻了盘。

先看无分区连接（No-Partitioning Join, `NP`）自己藏着的两个硬件坑。Blanas 原版拿一块独立锁数组去保护哈希桶，每次加解锁都得多摸一次远离桶数据的内存。团队只是把 1 字节自旋锁塞进 8 字节桶头、和键值放进同一条缓存行（Co-located Latch，`Figure 5`），构建吞吐就翻了 **3 倍**。

第二个坑藏在缓存行边界里。一个桶紧凑塞 3 个键值槽再加 8 字节头，总长刚好 **48 字节**。可硬件缓存行宽 64 字节，每 4 个连续桶占 \(4 \times 48 = 192 = 3 \times 64\) 字节，意味着**一半的桶横跨了两条缓存行**，平均每访问一个桶得摸 \(1.5\) 条缓存行。硬件计数器印证了这个账（PDF p. 6）：对齐之前，构建和探测每次分别触发 `1.56` 和 `1.39` 次 L2/L3 缺失。

把桶填充对齐到 **64 字节**，再配上软件预取环形队列（Software Prefetching Ring Buffer，提前 `PDIST` 步发 `_mm_prefetch` 盖住约 `200` 周期的 DRAM 延迟）。缺失随即回落到理论极限 `1.01 / 1.00`，在 Intel 和 AMD 上多榨出 **40% 以上**吞吐：

```c
// 64B 严格缓存行对齐哈希桶（Figure 5）：1B 自旋锁同置于 8B 桶头，杜绝跨缓存行分裂访问
struct alignas(64) AlignedBucket64B {
    uint8_t  latch;              // 同置 1 字节桶锁，构建吞吐较独立锁数组提升 3x
    uint8_t  count;              // 当前桶内已填充元组数 (0..2)
    uint16_t flags;
    uint32_t paddingHdr;
    Tuple16B tuples[3];          // 3 * 16B = 48B 键值槽
    struct AlignedBucket64B* next; // 8B 溢出桶指针 -> 8 + 48 + 8 = 刚好 64 字节！
};

// 软件预取环形缓冲探测：提前 PDIST (如 10~16) 步发起非阻塞预取，掩盖 LLC/DRAM 缺失延迟
size_t probeNPPrefetch(const AlignedBucket64B* ht, uint32_t mask,
                       const Tuple16B* s, size_t n) {
    size_t matches = 0;
    for (size_t i = 0; i < n; ++i) {
        if (i + PDIST < n) {
            uint32_t pfIdx = hashKey(s[i + PDIST].key) & mask;
            __builtin_prefetch(&ht[pfIdx], 0, 0); // 提前把未来要摸的 64B 桶拉向缓存
        }
        const AlignedBucket64B* b = &ht[hashKey(s[i].key) & mask];
        matches += scanBucketChain(b, s[i].key);
    }
    return matches;
}
```

不过调到这里，所谓的“硬件无关算法”其实也已经绑定在缓存行宽度和预取距离参数上了。

再看硬件感知阵营的并行基数连接（Parallel Radix Join, `PRO`）。它的思路很直白：拿相同的哈希前缀把 \(R\) 和 \(S\) 物理拆成几千个很小的分区 \(R_i, S_i\)，让每个 \(R_i\) 的哈希表都能稳稳留在 L1/L2 Cache 里，建完立刻拿对应的 \(S_i\) 去探。为了多线程写分区时不加锁，`PRO` 每趟跑两遍：第一遍统计每线程每分区的直方图（Histogram），做前缀和给每个线程划好独占写入区间；第二遍各线程无锁散列写。

听起来顺理成章，那为什么不干脆一趟切成 \(2^{14} = 16{,}384\) 个分区？卡脖子的是**页表缓存（TLB）**——CPU 用来缓存虚拟地址到物理地址翻译表项的小高速表：

> "With now only 32 TLB entries available, conventional radix partitioning seriously suffers from TLB misses even for five radix bits" *(PDF p. 13)*

在 Xeon L5520 上开启 `2 MiB` 操作系统大页后，数据 TLB（DTLB）只剩 **32 个有效表项**。单趟扇出只要超过 \(2^5 = 32\)，并发活跃写目标页超过 32 个，几乎每次写元组都得触发昂贵的硬件页表遍历（Page Walk）。而且扇出要是踩在 2 的幂次步长上，还会撞出剧烈的 L1 组相联冲突缺失。`PRO` 用两手配合化掉了这个问题：

1. **多趟低扇出分解（Multi-Pass Radix）**：把 14 位基数拆成 **2 趟 × 7 位**（每趟只有 128 个活跃输出流，再加少量页填充错开缓存组冲突）。多花一次顺序读写，换来全程稳稳待在 TLB 覆盖圈里。
2. **64 字节软件写组合缓冲（Software-Managed Buffers）**：在 L1 Cache 里给每个活跃分区留一条刚好 64 字节的小缓冲（能装 4 个 16B 元组或 8 个 8B 元组）。先在 L1 里攒满一整条缓存行，再一次性整块刷向主存（或走非临时流式写绕过回读），把散落的页级随机写变成了缓存行级的整块写：

   ```c
   // 单趟无锁 Radix 散列核心（以 8B 元组 Workload B 为例：每缓存行 N = 8 个槽位）
   union alignas(64) CacheLineBuffer {
       Tuple8B tuples[8];
       struct { Tuple8B data[7]; uint64_t dstOffset; } meta; // 复用末槽暂存写出游标
   };

   void radixClusterPass(const Tuple8B* in, size_t n, Tuple8B* out,
                         uint32_t* threadOffsets, CacheLineBuffer buf[FANOUT]) {
       // 1. 初始化每分区 L1 驻留缓存行槽位与由前缀和算出的独占目标偏移
       for (int p = 0; p < FANOUT; ++p) buf[p].meta.dstOffset = threadOffsets[p];

       // 2. 扫描输入，在 L1 内凑满 64B 整缓存行后再整块刷向对应输出分区
       for (size_t i = 0; i < n; ++i) {
           uint32_t p = radixBits(in[i].key);
           uint64_t dst = buf[p].meta.dstOffset;
           uint32_t slot = dst & 7U;            // 当前缓存行内槽下标 0..7
           buf[p].tuples[slot] = in[i];
           if (slot == 7U) {                    // 凑满 64 字节：整条缓存行顺序刷出！
               storeCacheLine(&out[dst - 7U], &buf[p]);
           }
           buf[p].meta.dstOffset = dst + 1;
       }
       // 3. 尾部残余不满 8 个元组的部分补刷写回
   }
   ```

六大异构平台的实测对决（`Figure 10–13`，PDF p. 7–10）把两类算法的适用边界画得很明白：

| 处理器架构 | 硬件并发与缓存特征 | Workload A（\(16\text{M} \bowtie 256\text{M}\)） | Workload B（\(128\text{M} \bowtie 128\text{M}\)） | 核心微架构胜负手 |
| :--- | :--- | :--- | :--- | :--- |
| **Intel Nehalem / Sandy Bridge** | 乱序超标量，32 KiB L1，256 KiB L2，32 项大页 TLB | `PRO` 快约 **`25%`** | `PRO` 快 **`3.5×`**（单路达 `1.96 亿/s`） | 2 趟 7-bit + 64B 写缓冲彻底消灭 TLB 与 LLC 缺失 |
| **4 路 Xeon E5-4640** | 32 核 64 线程，多插槽大内存带宽 | `PRO` 稳居领先 | 总吞吐冲至 **`4~6.5 亿元组/s`** | 分区后子任务独立常驻各核私有 L1/L2 |
| **AMD Bulldozer** | 模块化共享前端，大页 TLB 容量较宽裕 | `PRO` 领先 | `PRO` 快约 **`2.5×`** | 11-bit 单趟即可避开 TLB 断崖，省去二次读写 |
| **Sun Niagara T2** | 顺序核，每核 8 硬线程隐藏访存延迟 | `NP` 略快（省构建重排） | `PRO` 快约 **`2.5×`** | 双大表下随机探测缺失仍超过线程轮转掩盖能力 |
| **4 路 SPARC T4（256 线程）** | 每核 8 线程共争 **16 KiB** 4 路 L1（仅 512 行） | `NP` 反超 | 256 线程 `PRO` **慢于 32 线程**，`NP` 扩 >`4×` | 8 线程同核挤爆 16 KiB L1，彻底摧毁 Radix 局部性 |

最耐人寻味的是最后那行 SPARC T4 反例：

> "Surprisingly, using more threads ruins the hardware-consciousness of radix join making it slower than the 32-thread case." *(PDF p. 10)*

SPARC T4 是极窄核心配大量硬件线程，每个核只有 16 KiB 的 L1 却挤着 8 条线程，本来就靠线程轮转盖住访存延迟，而不是靠大块每核私有缓存。这也把 `#25` 和 `#23` 拼到了一起：两套做法并不是谁取代谁，现代引擎完全可以按两侧基数和缓存容量动态切换——小维表连大事实表时不分区直探，双巨表对称连接时再切多趟 Radix 分区。

---

### Looking Ahead Makes Query Plans Robust (LIP)：用前瞻位图自适应重排熨平星型连接顺序风险 {#paper-22}

> **论文信息**：Jianqiao Zhu, Navneet Potti, Saket Saurabh, Jignesh M. Patel. *Looking Ahead Makes Query Plans Robust: Making the Initial Case with In-Memory Star Schema Data Warehouse Workloads*. PVLDB 2017, 10(8): 889–900. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/looking-ahead%20-makes-query-plans-robust.pdf)（核心图示见 p. 1–2 `Figure 1–2` SSB 24 种连接序分布、p. 6 `Algorithm 1` 自适应批采样与 p. 9–11 `Figure 4–10` SSB/TPC-H 鲁棒性剖析）。

就算单次哈希连接已经抠到了缓存行级别，放进数仓里最常见的星型流水线——一张大事实表 \(F\) 连续连接 \(n\) 张维表 \(D_1, \dots, D_n\)——优化器依然很脆弱。维表上只要带点复杂 `LIKE`、UDF 或者多列关联条件，编译期基数估计就很容易估偏。

论文开篇在单插槽 20 核 Xeon E5-2660 v3 上测出了一组扎眼的数字（`Figure 1` / `Figure 4`）。星型基准 SSB `Q4.3` 有 4 张维表，左深连接树共有 \(4! = 24\) 种顺序，朴素流水线耗时从 `1.1s` 摆到 `2.7s`。换到 SF100 的 `Q4.1`，最优计划 `2.9s`，最坏计划飙到 **`18.1s`**，差了 **6.2 倍**。再看拓扑更复杂的 TPC-H `Q8`，675 个合法计划耗时横跨 **`2.1s` 到 `58s`**。

拆开慢计划的 CPU 剖面（`Figure 10`，PDF p. 11），账算得很清楚：**63%** 的时间花在中间结果列复制和物化上，**37%** 花在昂贵的哈希表探测上。根因其实很冤：本来能被最后那张苛刻维表挡掉的 99% 事实表行，被迫先穿过前面三张宽松维表，白白跑了三轮重型探测和列拷贝。

威斯康星大学 Quickstep 团队提出了**前瞻信息传递（Lookahead Information Passing, `LIP`）**，思路非常干净。构建每张维表 \(D_i\) 哈希表时，顺手攒一张极小的常驻缓存 Bloom 过滤器，把全部 \(n\) 张维表的半连接摘要前推到最底层的事实表扫描端先过筛：

> "a lookahead filter can be forwarded from the build tables involved in downstream joins to the probe table, where they can be applied prior to performing the hash table probe." *(PDF p. 5)*

光把 \(n\) 张过滤器推下去还差一口气。如果扫描端仍然按优化器挑错的顺序依次探测这些过滤器，最宽松的筛子还是排在最前面。`LIP` 最妙的一步在于看穿了一个不对称性：物理连接算子树的拓扑编好以后很难在运行期改顺序，但下推到扫描端的 \(n\) 个无状态 Bloom 过滤器只是纯集合求交，运行期随时可以零代价换序。

具体做法叫**倍增批自适应采样**。每扫到一个几 MB 大小的存储块（Storage Block），`LIP` 先取前 `64` 行事实表外键引用。它让这批引用依次穿过各张 Bloom 过滤器，记下各自实测通过率（Passing Selectivity）。接着立刻把通过率 \(\sigma'\) 最低（也就是淘汰率最高）的过滤器挪到最前面，并把下一轮采样窗口翻倍（`64 → 128 → 256 ...`）。既在块头几百行内锁定了局部最优顺序，又能在新数据块边界重置统计，适应按时间或地域聚簇的数据倾斜。（读原文 p. 6 `Algorithm 1` 第 18 行时留意一个小笔误：伪代码把 `miss/count` 标成了升序，实际物理机制以同页正文 §4.1.3 按通过选择率升序、即拒绝率降序排列为准。）

进公式前，拿 **1,000 万行事实表连 4 张维表** 算笔直观的账。设 4 张维表的真实选择率分别是 \(\sigma_1 = 0.8\)、\(\sigma_2 = 0.5\)、\(\sigma_3 = 0.2\)、\(\sigma_4 = 0.01\)，而优化器估错把最严的 \(D_4\) 排在了最后：

- **朴素最坏连接序 \((D_1 \to D_2 \to D_3 \to D_4)\)**：事实表要依次做 \(10\text{M} + 8\text{M} + 4\text{M} + 0.8\text{M} = \mathbf{22.8\text{M}}\) 次重型哈希查找，前三层之间还要搬运物化 **\(12.8\text{M}\) 行**中间元组，忙活半天最后只剩 \(8{,}000\) 行存活。
- **LIP 自适应重排后**：首块前 `64` 行一跑完，过滤器链立刻调成 \((\text{BF}_4 \to \text{BF}_3 \to \text{BF}_2 \to \text{BF}_1)\)（设 8-bit Bloom 假阳性率 \(\epsilon \approx 0.02\)）。1,000 万行在第一道 \(\text{BF}_4\) 就被挡掉 97%，只剩约 \(30\text{ 万}\) 行进 \(\text{BF}_3\)。全程一共只做约 **\(10.37\text{M}\) 次极轻的缓存内位运算**，最后送进上层物理哈希树的幸存行缩到约 **1 万行**。就算上层哈希连接树照样维持糟糕的 \((D_1 \to D_2 \to D_3 \to D_4)\) 顺序不动，重型探测和列物化也已经砍掉了 **99.9%**。

```python
# LIP 单存储块（Storage Block）内的倍增批自适应过滤器重排核心逻辑
def lip_filter_block(fact_block_refs, bloom_filters):
    batch_size = 64                       # 新存储块重置起始采样窗口，适应局部数据分布倾斜
    offset = 0
    order = list(range(len(bloom_filters)))
    survivors = []

    while offset < len(fact_block_refs):
        cur = fact_block_refs[offset : offset + batch_size]
        offset += batch_size
        stats = []                        # 记录当前轮每个过滤器的实测通过率 pass_ratio
        for idx in order:
            bf = bloom_filters[idx]
            in_len = len(cur)
            if in_len == 0:
                stats.append((1.0, idx))
                continue
            cur = [r for r in cur if bf.contains(r.fk[idx])]
            stats.append((len(cur) / in_len, idx))
        survivors.extend(cur)
        # 按实测通过选择率升序（即拒绝率最高者最先执行）重排后续批次的位图探测序
        stats.sort(key=lambda x: x[0])
        order = [idx for _, idx in stats]
        batch_size *= 2                   # 采样窗口指数倍增，摊薄统计与排序开销
    return survivors                      # 仅极少数幸存引用进入下游固定顺序的 Hash Join 树
```

顺着这个例子，论文的代价模型和 **\(\Theta\)-鲁棒性** 推导就很顺滑了。记各维表真实选择率为 \(\sigma_1, \dots, \sigma_n\)（递增排序后记为 \(\sigma'_1 \le \sigma'_2 \le \dots \le \sigma'_n\)），单次哈希探测记为单位代价 \(1\)，单次驻留 L1/L2 的 Bloom 探测代价记为 \(\beta \ll 1\)，假阳性率记为 \(\epsilon\)。默认每元组给 8 bits、对连续整数代理键取 \(k=1\) 恒等映射时，各线程局部建位图再按位 `OR` 无锁合并，\(\beta\) 只占完整哈希探测加物化的几十分之一。

对朴素流水线来说，给定任意连接序 \((1, \dots, n)\)，总探测成本正比于 \(|F| \sum_{i=1}^n \prod_{j=1}^{i-1} \sigma_j\)。把最坏计划 \(E_w\) 和最优计划 \(E_b\) 的差按 \(|F|(\sigma_{\max} - \sigma_{\min})\) 归一化，就得到脆弱度指标（当 \(\sigma_{\max} \neq \sigma_{\min}\) 时，见 p. 4 Eq. 9）：

$$R = \frac{T(E_w) - T(E_b)}{(\sigma_{\max} - \sigma_{\min})|F|}$$

朴素计划直接吃满维表选择率跨度的常数倍惩罚。换到 LIP 流水线后，所有事实表行都先按自适应锁定的最优序 \((1', \dots, n')\) 过一遍廉价 Bloom 链，只有约 \(|F| \prod_{i=1}^n (\sigma_i + \epsilon)\) 行真正进到上层哈希连接树：

$$\text{Cost}_{\text{filter}} \approx \beta |F| \left(1 + \sum_{i=1}^{n-1} \prod_{j=1}^{i} (\sigma'_j + \epsilon)\right)$$

注意等式右边只由最优排序 \(\sigma'_j\) 决定，已经和优化器选定的物理连接次序 \((1, \dots, n)\) 完全无关：

> "Note that this cost has the optimal selectivity order 1', 2', ..., n' on the right hand side, but is independent of the selected join order 1, 2, ..., n." *(PDF p. 7)*

上层哈希树在不同顺序间的残留差别，只剩假阳性漏网行带来的那一点一阶余量，归一化最大计划散度收敛到（PDF p. 8 Eq. 17）：

$$\Theta = \frac{1}{2} \frac{\prod_{i=1}^n \sigma_i}{\sigma_{\min}\sigma_{\max}} \epsilon n(n+1)$$

式子里 \(\epsilon\) 和 \(\beta\) 形成一对很清楚的缓存权衡：位图开得越大，\(\epsilon\) 越小、上层残留差越接近 0，可一旦撑出 L2/L3 Cache 把 \(\beta\) 拉高，扫位图本身就会变慢。实测下来 8 bits/tuple 正好踩在甜点区。

实测数字也很硬气。在 SSB SF100 的所有 24 种左深计划里，`LIP` 把 `Q4.1` 的计划极差压进了 **5% 以内**。整个基准上，最坏连接序的 `LIP` 总耗时（`17.4s`）甚至快过朴素引擎挑出来的最优连接序（`17.6s`，而最坏朴素要 `90.9s`），中间物化占比从 63% 掉到 **4%**。在 10 GB、12 张维表的合成压测上，最坏和最优的平均极差从 `14 秒` 缩到了 **`150 毫秒`**。

当然它也有适用边界：如果查询不是星型等值内连接，或者维表几乎不筛行（\(\sigma_i \to 1\)），多扫一遍位图反而是纯开销。现代引擎（如 DuckDB、StarRocks、Spark）会把 `#25` 和 `#22` 合起来用，先盯住前几个 Morsel 的实际拦截率，发现没收益就动态旁路掉这个过滤器。

---

## 列存编码与高速 RDMA 网络：打破解码转码与分布式协调的 CPU 新高墙

单机内存里的多核连接跑快了，接下来自然要问两头的事：数据怎么从文件进到内存，又怎么跨机器传出去？云原生湖仓普及了开放列式格式（Parquet / ORC / Arrow），数据中心网络也进化到了百吉比特 RDMA。

但 `#45` 和 `#46` 两篇论文共同指出了一个很反直觉的现象：慢磁盘和慢以太网退场以后，要是照搬旧软件栈，绝大部分时间反而会耗在 CPU 解码转码和双边控制消息上：

![开放列存与高速 RDMA 网络：绕开解码转码与双边协议的 CPU 新高墙](/images/diagrams/paper-par-formats-and-fast-network.svg)

### Open Formats Deep Dive：为什么直接把 Parquet/ORC/Arrow 塞进分析引擎会撞上转码墙 {#paper-45}

> **论文信息**：Chunwei Liu, Anna Pavlenko, Matteo Interlandi, Brandon Haynes. *A Deep Dive into Common Open Formats for Analytical DBMSs*. PVLDB 2023, 16(11): 3044–3056. [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/formats/a-deep-dive-into-common-open-formats-for-analytical-dbmss.pdf)（核心图表见 p. 3 `Table 1–2` 与 `Figure 2–3` 物理布局对齐、p. 5 `Table 5–6` 3.1 万真实列压缩率、p. 7–9 `Figure 9–18` 转码与投影锁剖析及 p. 12 `Figure 22` 原位字典 SIMD 加速）。

在湖仓一体架构里，数据本来就以 Apache Parquet 或 Apache ORC 躺在对象存储上，内存交换又有 Apache Arrow 标准。那分析引擎能不能干脆放弃私有内部格式，直接把这些开放格式原样当原生底座（Direct Subsumption）来用？

微软 Gray Systems Lab 团队找来一套真实企业宽表语料（约 **31,000 个真实业务列**，原始 CSV 约 `489.7 GB`），又加上 TPC-H 和 TPC-DS。他们对 Arrow `5.0.0`、ORC `1.7.2` 和 Parquet（Java `1.9.0` / C++）做了细致解剖，翻出文件与寄存器之间的四道暗礁。

第一道是空间紧凑度和内存随机寻址之间的天然撕裂。先不叠 Zstd 或 Snappy 这类通用字节块压缩，单看列编码本身（`Table 5`，PDF p. 5），三种格式在真实企业数据上的体积差得很远：

| 维度 | Apache Parquet | Apache ORC | Apache Arrow (Feather) |
| :--- | :--- | :--- | :--- |
| **水平分批单元（Row Batch）** | Row Group（常按字节数切，默认数万~百万行） | Stripe（默认约 64 MB）+ 10,000 行索引步长 | Record Batch（内存零拷贝切片单元） |
| **核心轻量列编码** | 积极全类型字典 + `RLE_DICTIONARY` 混合位打包 + Delta | `RLEv2`（Short Repeat / Direct / Patched Base / Delta）+ 保守字符串字典 | 默认无编码扁平缓冲区（变长列带 4B 偏移数组）；可选字典 |
| **489.7 GB 真实 CSV 纯编码体积** | **`64.7 GB`（压缩比 `0.13`）** | **`133.9 GB`（压缩比 `0.27`）** | 默认 **`522.5 GB`（`1.07`）**；开字典 `237.4 GB`（`0.48`） |
| **嵌套类型表达与细粒度投影** | Dremel Repetition / Definition Level；列块独立寻址 | 显式 Length / Present 流；列条带投影严格线性缩放 | 嵌套偏移与 Validity 位图数组；评测读取器受整批解析与批锁拖累 |

默认配置的 Arrow Feather 竟然涨到了 **`522.5 GB`**，比原始 CSV 文本还大 7%。原因并不玄乎：真实业务表里有大量短字符串和空值列，Arrow 为了内存零反序列化随机寻址，每行都要带上 4 字节偏移头，还要补 8 或 64 字节对齐填充。顺带一提，通用字节压缩也别盲目拉高档位：Zstd 从 Level 5 调到 Level 9，体积只多省不到 `1.5%`，压缩 CPU 耗时却翻了 `2~3 倍`（PDF p. 6）。

第二道是跨格式桥接转码和投影锁开销。现在很多引擎流行一条管线：读 Parquet → 解压转成内存 Arrow Table → 在 Arrow 上跑向量化过滤。可实测火焰图拆出来的数字非常直白：

> "we found that the majority of the time (i.e., >90%) is spent on data loading and decoding, whereas the contribution of the execution of the filter condition is minimal." *(PDF p. 9)*

超过 **90%** 的时间都在把压缩页拆开、拷贝成完整的内存列数组，真正跑过滤条件的时间只占个零头。库实现里还藏着同步坑：在论文评测的 Arrow Feather 读取器上，从宽表里只投影 **1 列**，竟然只比读**全表所有列**快约 **2 倍**。它不仅把整块 `Record Batch` 全解析解压了，还有约 **80%** 的耗时卡在批次级锁获取（Lock Acquisition）上（`Figure 12–13`，PDF p. 8）。反观 ORC 的列条带（Stripe）独立寻址，耗时能严格按投影列数线性下降。

第三道是稀疏随机点查时块级元数据跳过（Chunk-Level Skipping, `CLS`）的概率失灵。Parquet 的 Row Group（动辄几十万到百万行）和 Page 靠 `Min/Max` 统计量跳块。假设过滤命中的行在全表均匀分布，单行选择率低到 \(s = 0.001\)（千分之一），但每个块装了 \(m = 10{,}000\) 行。那么这个块至少命中 1 行、导致**没法跳过**的概率是：

$$P(\text{hit}) = 1 - (1 - s)^m = 1 - (0.999)^{10000} \approx 99.9955\%$$

只要数据没按过滤列排过序，哪怕整表只中 `0.1%`，99.995% 的块也照样得老老实实拉进内存解码。

那紧凑的磁盘列存格式是不是注定跑不出内存引擎的速度？论文第 6 节做了一组很有说服力的受控改造（`Figure 22`，PDF p. 12）。团队把 Parquet 的紧凑页原位留在内存里（`P-IM`），砍掉面向行的流式物化和多余拷贝，把投影列留到最后按需映射。接着把等值和范围谓词直接推到**字典编码域（`+D`）**。引擎先在几百上千项的小字典上求值，把字符串条件翻成命中的整数码字区间，再用 **`AVX-512` SIMD** 直接扫紧密位打包（Bit-packed）的整数码流：

```cpp
// P-IM + D + AVX-512 核心机制：跳过整列字符串解码，直接在压缩字典码字上做 SIMD 过滤
void filterParquetDictPageSIMD(const DictPage& dict, const uint32_t* bitPackedCodes,
                               size_t numRows, const Predicate& pred, uint64_t* outSelMask) {
    // 1. 仅对几百/几千项的小字典求值一次，将昂贵字符串谓词编译为紧凑字典码命中集
    //    若有序字典满足单调范围，更可直接压缩为单个连续整数区间 [codeLo, codeHi]！
    auto [codeLo, codeHi] = dict.evalToContiguousCodeRange(pred);
    __m512i vLo = _mm512_set1_epi32(codeLo);
    __m512i vHi = _mm512_set1_epi32(codeHi);

    // 2. 单指令解包 16 个字典整数码字并生成 16-bit 选择掩码，零 Arrow 字符串物化拷贝！
    for (size_t i = 0; i < numRows; i += 16) {
        __m512i vCodes = unpack16CodesAVX512(bitPackedCodes, i);
        __mmask16 geLo = _mm512_cmpge_epu32_mask(vCodes, vLo);
        __mmask16 leHi = _mm512_cmple_epu32_mask(vCodes, vHi);
        appendMask16(outSelMask, i, geLo & leHi); // 仅对最终幸存行按需延迟解码投影列
    }
}
```

> "P-IM+D is up to 60× faster than the Parquet baseline. Finally, if we enable SIMD execution (AVX_512) we observe up to 100× speedup compared with the Parquet baseline." *(PDF p. 12)*

**60 倍到 100 倍**的端到端提速，把症结讲得很透。开放格式本身并不慢，慢的是“先把文件全量解码成扁平 Arrow 数组再交给算子”的硬分层。只有让执行引擎直接认得字典、RLE 和紧密位宽编码，把延迟物化（Late Materialization）做到列块里面，才能同时拿住 `0.13` 的压缩比和百倍的寄存器吞吐。这正是后来 Meta Velox、DuckDB 新版 Parquet 扫描器以及 Vortex、Lance 等新一代开放列存走的路。

---

### The End of Slow Networks：当 RDMA 追平内存带宽，分布式事务与连接必须如何重设计 {#paper-46}

> **论文信息**：Carsten Binnig, Andrew Crotty, Alex Galakatos, Tim Kraska, Erfan Zamanian. *The End of Slow Networks: It's Time for a Redesign*. PVLDB 2016, 9(7): 528–539（arXiv 预印本共 12 页）. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/network/the-end-of-slow-networks%3A-it%27s-time-for-a-redesign.pdf)（核心图示见 p. 1 `Figure 1` 网存带宽收敛、p. 3 `Figure 2–4` RDMA 延迟带宽与 NAM 架构、p. 7–8 `Figure 5–6` RSI 事务吞吐及 p. 10–11 `Figure 7–8` RRJ 连接对比）。

存储侧看完了解码墙，再把视线移到网络侧。过去三十年里，从早期的 Gamma、R\* 到后来的 NewSQL 与 MPP 数仓，几乎都建在同一条默认前提上：跨机网络比本机内存慢几个数量级。所以架构上采用无共享（Shared-Nothing）静态分片，事务能落单分区就绝不跨节点，连接宁可本机多扫几遍做半连接压缩也不愿多发一字节。

可随着 InfiniBand 和 RoCE（基于融合以太网的远程直接内存访问，RDMA）普及，这条前提被打破了。RDMA 允许一台机器的网卡绕过操作系统内核与远端 CPU，直接读写另一台机器的内存。论文第一页摆出一组很醒目的实测对比（`Figure 1`，PDF p. 1）。单通道 DDR3-1600 内存理论峰值是 `102.4 GB/s`（实测半双工约 `78.4 GB/s`）。而插满 4 张双端口 FDR 4× InfiniBand 网卡的服务器，聚合全双工理论网络带宽已达 **`109.1 GB/s`**（实测 **`78.0 GB/s`**）。跨节点网络总带宽第一次和单插槽本地内存站到了同一水平线上。单端口单边 RDMA 只要消息大于 `2 KB`，就能跑满 `~6.8 GB/s`，发送端只花约 `450` 个 CPU 周期，远端 CPU 零参与。

不过作者第一页也把边界划得很冷静：带宽追平不等于延迟归零，更不代表机器之间有了硬件缓存一致性：

> "Yet, we do not argue that the network latency will become as fast as the memory latency. Instead, cache- and memory-locality will play an even more important role" *(PDF p. 1)*

实测 `1 KB` 单边 RDMA 读延迟约 **`1 μs`**。这比传统 TCP/IP 快了几十倍，但比起本地 DRAM（`~0.08 μs = 80 ns`）依然慢 **12.5 倍**，比 L1/L2 Cache 更慢上百倍。

那么，如果保留传统 Shared-Nothing 架构不动，只把底层 Socket 换成 IPoIB，或者换成需要远端线程收发的双边 RDMA `SEND/RECV`，能白捡这波硬件红利吗？论文拆了一笔细账：答案是不行。

看一个没法静态分区的跨 \(n\) 节点分布式事务。标准两阶段提交（2PC）总共要发 **\(5 + 8n\) 条控制消息**；就算并行群发，客户端感知延迟也少不了 4 个单向网络跳，锁持有和可见性窗口更跨越 6~9 跳。走 TCP 或 IPoIB 时，内核协议栈拷贝、中断加上事务管理器锁表调度，每条消息要烧掉几千个 CPU 周期。就算换用绕过内核的双边 RDMA Verbs，远端工作线程仍得轮询收包、反序列化、抢本地锁表和写日志缓冲，平均每条消息还要吃掉约 `3,750` 个周期。

结果就是扩容反而不涨吞吐（`Figure 6`）：

> "the message overhead essentially consumes all the added CPU power, making the system inherently unscalable (if the workload cannot be partitioned)." *(PDF p. 7)*

在重跨机事务压测下，IPoIB 只有 `22k TPS`，IPoEth `32k TPS`。双边 RDMA 一度冲到 `1.1M TPS`，可客户端涨到 70 个以后，远端 CPU 被协调消息打满，吞吐反而跌回 `320k TPS`。

为了用满微秒级 RDMA 的带宽和单边优势，Binnig 等人提出了**网络附加内存架构（Network-Attached Memory, `NAM`）**。它在逻辑上把计算节点和几乎不跑事务逻辑的共享内存池拆开，再针对 OLTP 和 OLAP 重写了两个零远端 CPU 参与的协议：

1. **面向 OLTP 的单边 RDMA 快照隔离（`RSI`）**：既然双边消息堵死在远端 CPU 的锁管理器上，干脆让内存池节点不跑任何事务逻辑，全由计算端拿网卡硬件原子指令直接改远端内存。每条记录的版本槽头是一个 **64 位字：`[1-bit Lock | 63-bit Latest Commit ID]`**。顺着下面这段提交原语走一遍（PDF p. 8），就能看懂它为什么不再需要远端锁管理器：

   ```c
   // 远端 NAM 内存槽头：最高位 bit 63 为排他写锁，低 63 位为最新提交时间戳 CID
   static constexpr uint64_t LOCK_BIT = 1ULL << 63;

   bool rsiCommitRecord(RdmaQp* qp, RemoteAddr slotHdr, RemoteAddr slotData,
                        uint64_t readSnapshotTs, uint64_t commitId, const Row& newRow) {
       // 1. 单边硬件原子 CAS：仅当记录未加锁（bit63=0）且版本仍等于快照读到的 20003 时，
       //    一次网络往返同时完成“排他加锁 + 写写冲突校验”，远端 CPU 0 周期参与！
       uint64_t expected = readSnapshotTs;             // 例如 20003
       uint64_t desired  = LOCK_BIT | readSnapshotTs;  // (1ULL << 63) | 20003
       if (rdmaCompareAndSwap(qp, slotHdr, expected, desired) != expected) {
           return false; // 版本已推进或正被并发事务锁定 -> 立即回滚重试
       }

       // 2. 单边 RDMA WRITE 写入新记录体，并以新 commitId 覆盖头部同时原子清零锁位
       rdmaWriteUnsignaled(qp, slotData, &newRow, sizeof(Row));
       rdmaWriteSignaled(qp, slotHdr, &commitId, sizeof(uint64_t)); // bit63=0 解锁！
       return true;
   }
   ```

写完所有记录后，客户端用选择性信号（Selective Signaling，每隔若干次无信号写才要一次完成队列 CQE 通知，避免把网卡完成队列撑爆）去推进一张 60,000 位的提交完成位图。在 8 节点低冲突压测里，`RSI` 跑出了 **`1.8M TPS`**（180 万分布式 TPS），比双边 RDMA 快出数倍且随节点线性扩展。当然，论文原型也留了工程边界：每槽只存 \(n=1\) 个版本、撞见旧快照就回滚，客户端崩溃后远端遗留死锁的租约回收和持久化日志也留待后续工作（后来的 NAM-DB 和 FaRM 补上了这些部分）。

2. **面向 OLAP 的缓存驻留 RDMA 基数连接（`RRJ`）**：在分布式大表连接里，传统无共享 Grace Hash Join（`GHJ`）怕网络慢，宁愿在本机反复读写内存做分区或半连接过滤。设总输入字节数为 \(B = w_R |R| + w_S |S|\)，本机内存单字节访问代价为 \(c_{\text{mem}}\)，网络单字节传输代价为 \(c_{\text{net}}\)：

   $$\begin{aligned}
   \text{Cost}_{\text{GHJ}} &= B \cdot (4 c_{\text{mem}} + c_{\text{net}}) \\
   \text{Cost}_{\text{RRJ}} &\approx B \cdot \max(2 c_{\text{mem}},\; c_{\text{net}}) \xrightarrow{c_{\text{net}} \approx c_{\text{mem}}} 2 c_{\text{mem}} B
   \end{aligned}$$

等高速网络把 \(c_{\text{net}}\) 压到接近 \(c_{\text{mem}}\) 时，本机多做两次内存读写拷贝（\(2 c_{\text{mem}} B\)）反倒比直接发上网还贵。`RRJ` 借用了 `#23` 的软件写组合思路，在计算节点的 **L3 Cache** 里给每个远端目标分区备一块 \(\ge 2\text{ KB}\) 的输出缓冲。缓冲攒满后，直接发异步无信号单边 **`RDMA WRITE`** 写进远端偏移处，让本地扫描和跨网散列完全重叠。这样一趟均匀分区的总代价逼近 **\(2 c_{\text{mem}} B\)** 的物理下界，在 `Figure 8` 里压过了分布式 `GHJ` 和半连接变体。

---

## 横向对比：五篇经典论文背后的数据移动与 CPU 成本统一账本

把这五篇横跨多核调度、缓存与 TLB、计划鲁棒性、列存编码和高速网络的论文摆在同一张账本下对照，现代分析与混合负载引擎的拼图就合拢了：

| 论文与年份 | 所处硬件 / 系统边界 | 朴素方案的真实崩塌点 | 核心机制创新 | 关键量化收益（原文口径） | 适用前提与代价边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **[#25](#paper-25) Leis et al. *Morsel* (SIGMOD 2014)** | 多插槽 NUMA 多核调度与共享连接/聚合 | 静态 `Exchange` 受倾斜与慢核拖累；跨插槽洗牌令带宽从 `121` 跌至 `41 GB/s` | ~10 万行 Morsel 无锁工作窃取 + 本地写回 + 两阶段定容 16b-Tag `CAS` 哈希表 | TPC-H SF100 均耗 `0.45s`（64 线程 `28.1×`）；单核受扰仅跌 `4.7%` vs 静态 `36.8%` | 依赖探测表远大于构建表的星型偏态；极端双巨表超缓存时探测仍有随机缺失 |
| **[#23](#paper-23) Balkesen et al. *Hash Joins* (TKDE)** | 单/多路 CPU 的 L1/L2 Cache、缓存行与大页 DTLB | `NP` 48B 桶跨缓存行多 50% 缺失；单趟高扇出散列在 5 bit 即打穿 32 项大页 TLB | 64B 桶锁同置对齐 + 软件预取（`NP`）；多趟低扇出直方图散列 + 64B 写缓冲（`PRO`） | 双 1.28 亿行连接在 Intel 上 `PRO` 比调优 `NP` 快 **`3.5×`**（单路 `1.96 亿行/s`） | 在每核仅 16 KiB L1 却配 8 硬线程的 SPARC T4 上，满线程 `PRO` 因争抢 L1 反输给 `NP` |
| **[#22](#paper-22) Zhu et al. *LIP* (PVLDB 2017)** | 星型多表连接流水线与基数估计误差 | 估错连接序导致海量待淘汰事实表行做无效哈希探测与中间列复制（占时 63%+37%） | 全维表紧凑 Bloom 下推事实表扫描 + 块内 64 行起倍增采样**自适应过滤器重排** | SSB SF100 最坏 `LIP` (`17.4s`) 快于最优朴素 (`17.6s`)；12 维极差 `14s → 150ms` | 聚焦星型等值内连接；当维表几无选择性（\(\sigma_i \to 1\)）时需防纯过滤器探测负优化 |
| **[#45](#paper-45) Liu et al. *Open Formats* (PVLDB 2023)** | 开放列存文件（Parquet/ORC）与内存交换格式（Arrow） | 默认 Feather 膨胀至 CSV `1.07×`；过滤 `>90%` 耗时在加载解码；稀疏 `s=0.1%` 跳块失灵 | 原位内存列块按需延迟映射（`P-IM`）+ 字典码字域直接求值（`+D`）+ `AVX-512` SIMD | Parquet 编码达 CSV `0.13×`；`P-IM+D+SIMD` 比流式基线最高提速 **`60×~100×`** | 要求引擎算子打破分层黑盒、直接感知字典与位打包编码；高阶 Zstd 压缩写代价陡增 |
| **[#46](#paper-46) Binnig et al. *Slow Networks* (PVLDB 2016)** | 多口 FDR InfiniBand / RDMA 集群事务与分布式连接 | 仅换 IPoIB/双边 RDMA 仍困于 `5+8n` 条 2PC 消息（每条 `~3750` 周期），扩容不涨吞吐 | `NAM` 存算解耦 + 单边 `CAS` 64b 锁版本头 `RSI` + L3 驻留 `>=2KB` 异步写 `RRJ` | 8 节点 `RSI` 达 **`1.8M` 分布式 TPS**；`RRJ` 重叠网存带宽逼近 \(2 c_{\text{mem}} B\) | RDMA `1 μs` 仍比本地 DRAM 慢 `12.5×` 且无跨机缓存一致性；客户端死锁恢复与多版本留待完善 |

今天去看 DuckDB、Umbra、Velox 和新一代分布式引擎的源码，这五篇论文几乎拼成了它们的标准骨架。调度层普遍用 `#25` 的 Morsel 工作窃取取代静态线程绑定。哈希连接里则同时备着 `#25` 的带标签指针直探和 `#23` 的多趟分区溢出通道，扫描端再挂上 `#22` 的自适应 Bloom 下推。

再往存储与网络边界走，扫描器照着 `#45` 把字典谓词和延迟物化压进了 Parquet 页解码器内部。跨节点互连层则延续了 `#46` 的教训：硬件跑快以后，CPU 上的序列化和双边协调就会接棒成为头号瓶颈。今天设计 RDMA 或 CXL 内存池化数据库，避开的依然是这同一笔账。

---

## 参考文献与阅读基线

本篇精读的所有论文均对齐开源论文集 [`lonng/db-papers`](https://github.com/lonng/db-papers)（Git 基线提交 `4ff1331`），文中引用的页码均为对应文件内的 PDF 物理页码：

1. `#25`：Viktor Leis, Peter Boncz, Alfons Kemper, Thomas Neumann. *Morsel-Driven Parallelism: A NUMA-Aware Query Evaluation Framework for the Many-Core Age*. SIGMOD 2014, pp. 743–754. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/morsel-driven-parallelism-a-numa-aware-query-evaluation-framework-for-the-many-core-age.pdf)
2. `#23`：Cagri Balkesen, Jens Teubner, Gustavo Alonso, M. Tamer Özsu. *Main-Memory Hash Joins on Modern Processor Architectures*. IEEE TKDE, 14 pages. [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/main-memory-hash-joins-on-modern-processor-architectures.pdf)
3. `#22`：Jianqiao Zhu, Navneet Potti, Saket Saurabh, Jignesh M. Patel. *Looking Ahead Makes Query Plans Robust: Making the Initial Case with In-Memory Star Schema Data Warehouse Workloads*. PVLDB 2017, 10(8): 889–900. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/looking-ahead%20-makes-query-plans-robust.pdf)
4. `#45`：Chunwei Liu, Anna Pavlenko, Matteo Interlandi, Brandon Haynes. *A Deep Dive into Common Open Formats for Analytical DBMSs*. PVLDB 2023, 16(11): 3044–3056. [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/formats/a-deep-dive-into-common-open-formats-for-analytical-dbmss.pdf)
5. `#46`：Carsten Binnig, Andrew Crotty, Alex Galakatos, Tim Kraska, Erfan Zamanian. *The End of Slow Networks: It's Time for a Redesign*. PVLDB 2016 / arXiv:1504.01048v2, 12 pages. [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/network/the-end-of-slow-networks%3A-it%27s-time-for-a-redesign.pdf)
