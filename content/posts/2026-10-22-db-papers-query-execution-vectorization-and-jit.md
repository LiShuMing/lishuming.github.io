---
title: "查询执行范式演进精读：从 Volcano 迭代器、MonetDB/X100 向量化到松弛算子融合与自适应编译"
slug: "db-papers-query-execution-vectorization-and-jit"
date: 2026-10-22T12:50:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
toc: true
math: true
categories: ["数据库"]
tags: ["论文精读", "执行引擎", "向量化执行", "JIT编译"]
series: ["数据库经典论文精读"]
description: "从超标量 CPU 流水线与缓存层次出发，剖析 Volcano 逐行迭代器的指令税，对比 MonetDB/X100 向量化、HyPer LLVM JIT 编译、ROF 松弛算子融合与自适应字节码编译的真实胜负手。"
---

> 本系列第 6/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：执行反馈与深度基数估计]({{< relref "2026-10-22-db-papers-adaptive-tuning-and-learned-cardinality.md" >}}) · [下一篇：多核并行、主存连接与高速网络]({{< relref "2026-10-22-db-papers-parallel-joins-formats-and-networks.md" >}})

优化器辛辛苦苦选出一条合理的物理计划后，接力棒就交给了查询执行引擎（Query Execution Engine）。它要做的事很朴素：把过滤、投影、连接和聚合这些算子，真正变成跑在 CPU 上的机器指令。

在很长一段时间里，教科书几乎都把这一层当成定论。每个算子只要实现 `open() / next() / close()` 三个接口，父算子调一次 `next()` 就往上拉一行数据，模块边界清晰，写起来也很干净。

可到了 2000 年代，这套统治了二十多年的接口却成了单核性能的头号拖累。拿同一条全内存常驻的 TPC-H Q1 来说，跑在同一块现代多核 CPU 上，传统逐行解释引擎和新一代执行引擎的耗时能差出一到两个数量级。

问题到底出在哪里？沿着从 `Volcano` 到 `MonetDB/X100`，再到 `HyPer`、`Peloton (ROF)` 和 `Umbra` 的六篇经典论文往回翻，会发现这三十年的每一次范式切换，其实都在回应底层硬件账本的变化。

---

## 一、从磁盘寻道墙到超标量 CPU 流水线墙：为什么 Volcano next() 会烧掉 90% 的无用指令？

把时钟拨回 1990 年，账本和今天完全不同。那时机械硬盘做一次随机寻道加旋转等待大约要花 \(25\text{ ms}\)，而一颗 20 MIPS 的处理器在 \(25\text{ ms}\) 里够跑 50 万条指令。只要数据还躺在磁盘上，执行引擎每传一行多跑 300 条函数跳转和字段解析指令，摊在慢吞吞的磁盘 I/O 面前连 \(0.1\%\) 的水花都溅不起来。当时的核心矛盾只有一个：怎样用有限的内存少做几次磁盘随机读写。

进入 2005 到 2020 年代，大内存服务器和列存压缩把热数据稳稳装进了主存（DRAM）甚至三级缓存（L3 Cache）。磁盘瓶颈退居幕后之后，CPU 自身的两个物理脾气立刻浮出水面。

第一个脾气，是现代处理器特别怕“猜错下一步去哪”。今天一颗 x86 或 ARM 核心属于超标量乱序架构，单周期就能并行发射 \(4\sim 6\) 条微指令，但它的执行流水线往往深达 \(14\sim 20\) 级。为了不让流水线停着等结果，硬件会提前猜测跳转方向；一旦遇上难以预测的间接虚函数调用（比如 `child->next()`），或者与数据强相关的 `if (val > const)` 分支猜错了，整条流水线就得清空重来，白白赔掉 \(15\sim 20\) 个时钟周期。

第二个脾气，是主存访问成了新的“慢磁盘”。CPU 读一次 L1 数据缓存大概只要 \(\sim 4\) 个周期，可一旦穿透末级缓存（LLC）去 DRAM 里做随机读取，往往要等 \(\sim 50\sim 70\text{ ns}\)。换算到 3.6 GHz 的主频上，这就是约 \(180\sim 250\) 个时钟周期。如果程序总是老老实实等上一次内存读取回来再发下一次，算术单元就会长期停着空转；只有同时挂起多个互不依赖的内存请求，把等待时间重叠起来，硬件才能跑得动。这种能力叫做内存级并行度（Memory-Level Parallelism, MLP）。

带着这两个尺度，我们回头看 Boncz 等人在 MySQL 4.1（典型的 Volcano 逐行引擎）上测出的 TPC-H Q1 硬件计数器账单。表达式里一次普通的定点数乘法 `l_extendedprice * (1 - l_discount)`，CPU 居然平均花掉了 49 个时钟周期。

如果把整条 Q1 跑完的机器指令拆开看，真正拿来做算术求值和业务比较的指令还不到 \(10\%\)。大约 \(62\%\) 的指令消耗在逐字段定位定长/变长行槽位与内存拷贝上，另有 \(28\%\) 耗在哈希聚合桶链寻址和函数调用栈帧进出上，单核每周期指令数（IPC）被死死压在 `0.8`。

围绕“怎么砍掉逐行解释税，同时盖住主存延迟、吃满 SIMD 与寄存器带宽”，数据库执行引擎先后走出了四代设计。

![四代查询执行引擎范式微架构对比](/images/diagrams/paper-exec-volcano-vectorized-jit-rof.svg)

下面这张表先把这一篇要精读的六篇论文摆在一起，方便后面边读边对照它们在微架构上的取舍。

| 论文与代表系统 | 执行范式 | 算子间数据粒度 | 分派开销 | 缓存局部性与寄存器复用 | SIMD 与隐藏内存延迟能力 | 编译启动延迟 |
| :--- | :--- | :--- | :---: | :--- | :--- | :---: |
| **#28 Volcano** (TKDE'94) | 拉模型逐行迭代 + `Exchange` | 单行元组指针 | 极高（每行虚调） | 差（指令缓存与分支预测双抖动） | 无法利用 SIMD；串行等锁/等缓存 | 零（纯解释） |
| **#26 Graefe Survey** (CSUR'93) | 外存物理算子对偶体系 | 页簇（Cluster）与元组流 | 高 | 聚焦内存页缓冲分配与多路归并/分区深度 | 依靠大块连续页簇摊薄磁盘寻道 | 零 |
| **#24 MonetDB/X100** (CIDR'05) | 驻缓存列块**向量化执行** | 约 `1,000` 行列向量 | 极低（摊薄千倍） | 活跃向量常驻 L1/L2，避免全列写爆 DRAM | 紧凑数组循环天然亲和 SIMD 与乱序预取 | 零（预编译原语） |
| **#21 Typer vs Tectorwise** (PVLDB'18) | **编译融合 vs 向量化**同台实测 | 寄存器元组 vs 千行向量 | 零 vs 极低 | `Typer` 计算密集省指令；`Tectorwise` 连接密集高 MLP | 揭示满查询 SIMD 常被内存停顿吞噬 | 毫秒至百毫秒 vs 零 |
| **#27 Peloton ROF** (PVLDB'17) | **松弛算子融合**（分段编译） | 阶段内寄存器 + 阶段间小批 `TID` | 零 | L1 小缓冲解耦长流水线，兼得融合与批处理 | AVX2 查表压缩 + `GP=16` 软件组预取 | 数十毫秒（LLVM） |
| **#20 HyPer Adaptive** (ICDE'18) | **字节码 VM → 后台渐进 JIT** | Pipeline Morsel（约 \(10^4\) 行） | 极低 \(\to\) 零 | 支配树压缩虚拟寄存器至 `6 KB` 常驻 L1 | 短流免编译秒回，长流无栈帧热切机器码 | **亚毫秒（\(\sim 0.4\text{ ms}\)）** |

---

## 二、可扩展迭代器的奠基时代：Volcano 协议、Exchange 元算子与外存对偶律

在挑剔 `Volcano` 的单核指令开销之前，有必要先回到 1990 年代初看看 Goetz Graefe 面对的真实困境。那会儿数据库只要加一种新数据类型、添一种新连接算法，或者打算把单机引擎搬上多核机器，往往就得把执行器大动干戈地重写一遍。Volcano 用不到 15,000 行 C 代码，立住了一套沿用至今的可扩展关系执行骨架。

### 1. Volcano 执行引擎：open/next/close 迭代器协议与正交并行的 Exchange 抽象 {#paper-28}

Volcano 的思路很干脆：把“算子之间怎么流转数据、怎么跨核并行”跟“单条记录里面装什么类型、按什么规则比大小”完全拆开。

- **论文信息**：Goetz Graefe, *Volcano—An Extensible and Parallel Query Evaluation System*, IEEE TKDE 6(1): 120–135, 1994 · [原始 PDF（共 16 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/volcano---an-extensible-and-parallel-query-evaluation-system.pdf)（状态记录与迭代器结构见 PDF p. 5，通用一比一匹配见 p. 7 `Figure 3`，`Exchange` 并行拓扑与 `Interchange` 见 p. 11–12 `Figure 6–7`）。

在单线程控制流里，所有物理算子对外只暴露三个标准入口。`open()` 递归初始化子树，并为每个算子实例分配专属的状态记录（State Record），哪怕一条查询里同时挂着三四个哈希连接，彼此也不会串扰。`next()` 采用按需驱动（Demand-driven）的方式，每次被父算子拉一下就吐出一行元组指针，直到返回流结束符 `End-of-Stream`。`close()` 负责递归清理。

至于元组里装的是整数、变长字符串还是科学计算里的自定义结构，算子本身一概不管。所有的键比较、哈希计算和投影拷贝，全通过状态记录里的函数指针，委托给编译期或解释期注入的支持函数（Support Functions）。

```c
// Volcano 算子统一描述符与实例状态隔离示意
typedef struct OperatorNode {
    ErrCode (*open)(void *state);
    ErrCode (*next)(void *state, Record **out_rec);
    ErrCode (*close)(void *state);
    void    *state;               // 含左右子算子句柄、哈希桶/游标状态与类型无关支持函数指针
} OperatorNode;
```

翻到源码级细节，有两处工程处理非常见功力。

第一处，是阻塞操作和磁盘溢出的边界划分。拿哈希连接来说，`open()` 负责把整棵 Build 子树抽干，在内存里建好哈希表。之后的 Probe 探测，以及内存不够时把溢出分区写盘再递归读回来的状态机，全藏在 `next()` 内部，`close()` 只管收尾释放。内存吃紧时，Volcano 也没有一股脑急着落盘，而是划分了两道阈值。它先触发轻量的紧凑化阈值（Packing Threshold），把零散固定（Pinned）在缓冲池页里的冷清分区记录抽出来，挤进共享缓冲页里腾地方。直到实在塞不下，才跨过溢出阈值（Spilling Threshold），真正解固定（Unfix）刷到临时磁盘文件里。

第二处，则是传世的 `Exchange` 元算子。试想一台 16 核共享内存机器，如果为了并行执行，得把 `Scan`、`Hash Join`、`Sort` 等几十个算子统统改写成多线程并发版本，锁顺序和死锁排查很快就会失控。

Graefe 的做法是让所有普通算子继续安安心心写单线程代码，对并发一无所知；只在查询计划树里插一个专门的 `Exchange` 算子包办全部并行逻辑。`Exchange` 的下半截（Producer）跑在子进程或子线程里，不停调下层 `next()` 抽数据，攒成 `1 ~ 32,000` 行的紧凑数据包（Packet），再按哈希或范围分区推入共享内存队列。上半截（Consumer）留在父进程侧，从队列里拆包，对外依然伪装成一个普通的单线程 `next()`。

> "The exchange meta-operator supports intra-operator parallelism on partitioned datasets and both vertical and horizontal inter-operator parallelism, translating between demand-driven dataflow within processes and data-driven dataflow between processes." *(PDF p. 1)*

> "To parallelize a new operator, it only has to be combined with the exchange operator in a query evaluation plan. To port all Volcano operators to a new parallel machine, only the exchange operator requires appropriate modifications." *(PDF p. 15)*

把两端的伪代码摆在一起看，就能直观感受到 `Exchange` 是怎么把“进程内按需拉取（Pull）”和“进程间数据驱动推送（Push）”无缝接起来的：

```c
// 子进程/线程侧（Exchange Producer）：主动抽干下层单线程迭代器，打包推入分区队列
void exchange_producer_loop(OperatorNode *child, Port *out_ports, int num_parts) {
    Record *rec;
    child->open(child->state);
    while (child->next(child->state, &rec) != END_OF_STREAM) {
        int p = part_func(rec) % num_parts;
        append_to_packet(&out_ports[p], rec);      // 攒够 1 ~ 32,000 行再发包，摊薄同步锁开销
        if (packet_full(&out_ports[p]))
            push_packet_with_flow_control(&out_ports[p]); // 信号量反压防止打爆慢消费者内存
    }
    flush_all_eos_packets(out_ports, num_parts);
    child->close(child->state);
}

// 父进程/上游侧（Exchange Consumer）：对外伪装成普通单线程 next() 迭代器！
ErrCode exchange_consumer_next(ExchangeState *st, Record **out_rec) {
    while (st->cur_pkt == NULL || st->pkt_idx >= st->cur_pkt->count) {
        if (st->active_producers == 0) return END_OF_STREAM;
        st->cur_pkt = wait_next_packet(st->in_port); // Merge 变体在此改用最小堆按序归并各路队头
        st->pkt_idx = 0;
    }
    *out_rec = st->cur_pkt->records[st->pkt_idx++];
    return OK;
}
```

这套抽象还有一个巧妙的变体。假如一条查询里有两层连续连接，先按 `partkey` 重分区，紧接着又要按 `suppkey` 重分区，上下硬插两个普通 `Exchange` 会白白多 `fork` 一倍进程。Volcano 为此在 `Exchange` 内置了 `Interchange`（中间交换）模式，让同一批工作进程在消化下层包的同时，直接按新键横向把数据洗牌发给对等伙伴。

在 16 颗 CPU 的 Sequent Symmetry 机器上，这套机制把并行外部排序跑出了 14.9 倍的加速比。再配上 `choose-plan` 元算子，引擎还能在 `open()` 阶段根据实际绑定参数和空闲内存动态挑一条子计划。这套设计几乎预演了后来 Greenplum、Impala 和 Spark Exchange 等 MPP 引擎的核心骨架。

### 2. Graefe 1993 经典综述：排序—哈希对偶律、混合哈希与外存 I/O 簇大小博弈 {#paper-26}

Volcano 论文交代了算子外壳的搭法。而 Graefe 前一年发表在 *ACM Computing Surveys* 上长达 98 页的综述，则深入算子内部，把排序（Sorting）与哈希（Hashing）两大流派的外存缓冲边界推演到了底。

- **论文信息**：Goetz Graefe, *Query Evaluation Techniques for Large Databases*, ACM Computing Surveys 25(2): 73–170, 1993 · [原始 PDF（共 98 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/query-evaluation-techniquesfor-large-databases.pdf)（排序—哈希对偶表见 PDF p. 13 `Table 2`，外部排序簇大小实测见 p. 17–18 `Table 4 & Figure 7`，聚合与双输入连接对比见 p. 30 `Figure 11` 与 p. 38 `Figure 15`）。

> "Another significant difference between logical and physical algebras is the fact that specific algorithms and therefore cost functions are associated only with physical operators, not with logical algebra operators." *(PDF p. 6)*

学数据库时，大家习惯把 `Merge-Join` 和 `Hash-Join` 当成两套各不相干的算法分开背。Graefe 点出了它们背后严格对称的分治结构：基于排序的算法和基于哈希的算法互为对偶（Dual）。

具体来看，假设输入数据远大于可用内存 \(M\) 页，为了减少磁盘寻道，每次连续读写一个包含 \(C\) 页的页簇（Cluster）。扣掉一个缓冲页簇，内存里最多能同时撑起 \(F \approx \lfloor M / C \rfloor - 1\) 路归并（扇入度）或 \(F\) 个哈希分区（扇出度）。按这个尺度把两派摆在一起对照，优劣立刻明朗。

| 对比维度 | 基于外部排序（Sort-Based） | 基于分区哈希（Hash-Based） |
| :--- | :--- | :--- |
| **分阶段方向** | 先做**物理切分**（生成初始顺串 \(W = \lceil R/M \rceil\)，用堆置换选择期望减半至 \(\approx R/(2M)\)），再按值做**逻辑归并** | 先按哈希函数做**逻辑切分**（写出 \(F\) 个溢出分区文件），再逐分区回读做**物理拼接** |
| **递归深度决定者** | 双输入排序连接需分别排左右两表，深度分别受 \(\lceil \log_F(R/M)\rceil\) 与 \(\lceil \log_F(S/M)\rceil\) 支配 | **非对称红利**：递归分区深度**仅由较小的 Build 表 \(R\) 决定** \(\lceil \log_F(R/M) \rceil\)，但每层探针表 \(S\) 也要跟着做同构哈希落盘，总分区 I/O 约为 \(2\cdot\lceil \log_F(R/M)\rceil\cdot(R+S)\) |
| **分组聚合内存边界** | 内存消耗取决于输入全量规模 \(R\) | **输出敏感红利**：哈希聚合内存仅取决于**去重后的分组数 \(O\)**——哪怕输入 \(10\text{ TB}\)，只要分组只有 \(1{,}000\) 个就能全程零落盘！ |
| **偏斜与保序特性** | 天然抗数据偏斜（顺串长度不受重复键影响），且产出有趣的有序属性（Interesting Order）供上层复用 | 遇到极端重复哈希键会导致单个分区突破 \(M\) 而退化，需递归改换哈希种子或回退嵌套循环/排序 |

在工程现场，还有一种很常见的灰色地带：内存 \(M\) 放不下整张 Build 表 \(R\)，但又没小到需要多轮递归（即 \(M < R \le F \cdot M\)）。此时如果走纯 `Grace Hash Join`，把所有分区统统写回磁盘再读一遍，手里剩下的大片内存就全浪费了。

论文给出的解法是混合哈希连接（Hybrid Hash Join）。思路很直观：只划出 \(K\) 个落盘分区，给每个落盘分区在内存里留 \(1\) 个输出页簇（共 \(K \cdot C\) 页，另留 \(1\) 个输入页簇 \(C\)），剩下全部 \(M - (K+1)C\) 页都留给常驻内存的 0 号分区，直接边读边匹配。只要其余 \(K\) 个落盘分区的平均体积不超过 \(M - C\)，所需的最小落盘分区数就是：

$$K = \left\lceil \frac{R - M + C}{M - C} \right\rceil$$

代一组小数字算一遍就明白它能省多少活。假设 Build 表 \(R = 240\) 页，Probe 表 \(S = 240\) 页，可用内存 \(M = 80\) 页，页簇 \(C = 8\) 页。纯 `Grace Hash` 要把两张表全部写盘再读回，一共产生 \(2 \times (240 + 240) = 960\) 页临时 I/O（单侧 \(480\) 页）。

换成混合哈希，代入公式得 \(K = \lceil (240 - 80 + 8)/(80 - 8)\rceil = \lceil 168/72\rceil = 3\) 个落盘分区。这样内存里还能腾出 \(80 - 4 \times 8 = 48\) 页留给 0 号常驻分区，占了整张表的 \(20\%\)。这部分数据免于落盘后，两表总临时读写降到 \(960 \times 0.8 = 768\) 页（单侧 \(384\) 页），并且当 \(M\) 逐步逼近 \(R\) 时，它会平滑过渡到零落盘的内存哈希。

除了算子选择，这篇综述里还有一组非常反直觉的实测数据（PDF p. 17–18 `Table 4`），拆解了页簇大小 \(C\) 和归并扇入度 \(F\) 之间的权衡。给定固定内存 \(M = 40\) 页，对 \(100{,}000\) 条 100 字节记录（约 \(10\text{ MB}\)）做外部归并排序，按“每次寻道加旋转 \(25\text{ ms}\)、每页传输 \(2\text{ ms}\)”的磁盘账本，拉出不同页簇大小的账单：

| 页簇大小 \(C\)（页） | 最大归并扇入度 \(F = M/C\) | 平均归并轮数 | 累计读写总页数 | 累计磁盘 I/O 次数 | 端到端总 I/O 耗时 |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **\(C = 1\)**（课本最小轮数） | `40` | `1.376` | `6,874` 页 | `6,874` 次 | **`185.598 s`** |
| **\(C = 2\)** | `20` | `2.000` | `10,000` 页 | `5,000` 次 | `145.000 s` |
| **\(C = 5\)** | `8` | `2.525` | `12,624` 页 | `2,525` 次 | `88.373 s` |
| **\(C = 10\)**（大簇顺序读写） | `4` | `3.000` | **`14,900` 页（\(2.17\times\)）** | **`1,490` 次** | **`67.050 s`（快 \(2.77\times\)）** |

如果照着算法课本死抠“最小归并轮数”，选 \(C = 1\) 确实让总传输页数最少，可 `6,874` 次随机寻道把总耗时拖到了 `185.6 s`。反过来把页簇放大到 \(C = 10\) 页，归并轮数涨到 3 轮，总搬运数据量翻了一倍多，但随机寻道次数砍掉了将近五分之四，总耗时反而降到了 `67.050 s`。把磁盘换成今天的 NVMe SSD 或云对象存储分块读写（Multipart Read/Write），这条“宁可多搬一倍顺序字节，也要大幅压缩 I/O 次数”的经验依然成立。

> "We counted the number of I/O operations and the transferred pages for all run files, and calculated the total I/O cost by charging 25 ms per I/O operation (for seek and rotational latency) and 2 ms for each transferred page (assuming 2 MB/sec transfer rate)." *(PDF p. 17)*

文章末尾还顺带提醒了一个并行引擎至今常踩的坑：保序流控死锁。设想四个条件同时成立：生产者按某种顺序发数据，下游的保序归并消费者（`Merge Exchange`）必须死等特定上游通道吐出下一行才能推进。同时中间的重分区破坏了原有排序键单调性（比如改用哈希分发），且进程间队列容量有界。一旦生产者因为往通道 A 写满而被反压卡住，消费者却恰恰卡在等它往空着的通道 B 发数据，两端就会立刻咬死成环路死锁。

---

## 三、冲破解释开销与内存带宽的双重夹击：向量化与代码生成的正面交锋

随着服务器内存越做越大，上面那套为磁盘寻道量身定做的架构，在纯内存分析场景里开始显得格格不入。数据库社区沿着两条截然不同的路发起了反攻：一条是阿姆斯特丹 CWI 团队的列块向量化，另一条是慕尼黑工大的 JIT 编译融合。

### 3. MonetDB/X100：为什么全列物化会撞上内存带宽墙，而千行驻缓存 Vector 刚刚好？ {#paper-24}

既然 Volcano 逐行调 `next()` 在内存里把 90% 的指令都花在了函数分派和字段定位上，CWI 团队最早开出的药方非常激进。在上一代 **MonetDB/MIL** 中，他们采用了一次一列（Column-at-a-Time）模型。每列存成紧凑数组 `BAT`，算 `a * (1 - b)` 时直接调一个写死的 C 循环扫完整列几百万个元素，再吐出一根全新的结果数组交给下一步。

这套做法把解释分派开销压到了接近零。可真拿 1 GB 内存常驻的 TPC-H Q1 一跑，MonetDB/MIL 依然用了 `3.72 s`，比手写 C 程序（`0.22 s`）慢了将近 17 倍。

2005 年，Peter Boncz、Marcin Zukowski 和 Niels Nes 借着 **MonetDB/X100**（后来商业化为 VectorWise）把病根查清楚了。MIL 确实干掉了解释器，却把主存带宽写爆了。

- **论文信息**：Peter Boncz, Marcin Zukowski, Niels Nes, *MonetDB/X100: Hyper-Pipelining Query Execution*, CIDR 2005 · [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/monetdn-x100-hyper-pipelining-query-execution.pdf)（分支预测惩罚见 PDF p. 4 `Figure 2`，MySQL/MIL/X100 指令拆解见 p. 5–6 `Table 1–3`，向量化代数与缓存窗口见 p. 9 & p. 12）。

把 TPC-H Q1（SF1 约 600 万行）的算术和聚合表达式树展开，中间会冒出十几个临时结果列。`MonetDB/MIL` 每算完一步，都把几千万字节的临时列整根写穿 CPU 缓存落回慢速 DRAM，下一步再从 DRAM 重新拉进缓存。算下来，整条查询有超过 \(80\%\) 的时间都在空等内存总线搬运中间数组。

> "However, its policy of full column materialization causes it to generate large data streams during query execution. On our decision support workload, we found MonetDB/MIL to become heavily constrained by memory bandwidth, causing its CPU efficiency to drop sharply." *(PDF p. 2)*

看清“一次一行太碎烧指令，一次一列太大爆内存”这两个极端之后，X100 的解法就显得顺理成章了。它保留了 Volcano 按需拉取的流水线结构，只是把每次 `next()` 传递的粒度，从单行改成了一小块刚好能塞进 L1/L2 数据缓存的垂直列切片——Vector（向量，默认约 `1,000` 行）。

> "Therefore, we propose to strike a balance between the Volcano and MonetDB execution models. This leads to pipelined operators that pass to each other small, cache-resident, vertical data fragments called vectors." *(PDF p. 14)*

为什么甜点正好落在 `1,000` 行附近（论文实测区间为 `128 ~ 8,192` 行）？算一笔很简单的账：一条流水线上通常同时活跃着 6 到 8 根 8 字节的列向量，每根 `1,000` 行就是 `8 KB`，全部加起来不过 `48 ~ 64 KB`。这点体积能稳稳呆在高速 L1/L2 缓存里流转完整个生命周期，中间结果一行也不用落回主存；与此同时，原本每行承受一次的 `next()` 虚调用和状态切换，被 `1,000` 行整批摊薄了一千倍。

光把块切小还不够，为了让底层 C 循环真正跑满超标量流水线和 SIMD 寄存器，X100 还配套了三项具体的微架构手法。

- **无别名紧凑循环与复合原语（Compound Primitives）**：预编译的类型化原语全部给指针标上 C99 `restrict`。这明确告诉编译器数组之间没有内存重叠，可以放手做循环展开和软件流水线（Software Pipelining）。对于高频出现的多步算术组合，干脆合成复合原语，让中间结果直接留在物理寄存器里，连 L1 读写都省一层。
- **延迟拷贝的选择向量（Selection Vector `sel[]`）**：过滤算子跑完谓词后，并不急着把存活的列数据搬家压缩，而是只记录一个紧凑的下标数组 `sel = [0, 3, 7, ...]`。下游的算术或哈希原语顺着 `col[sel[i]]` 原地处理存活行，省掉了中间列的搬运拷贝。
- **无分支谓词化（Branchless Predication）**：当过滤条件的选择率落在 \(10\% \sim 90\%\) 之间时，CPU 很难猜中某一行能不能通过，传统 `if` 跳转会频繁触发分支预测冲刷。X100 用算术推进写指针，把控制流依赖转化成了纯数据流：

```c
// 传统分支写法：选择率 ~50% 时每行约损失 15~20 个分支预测失败周期
int map_select_lt_col_val_branched(int n, double * restrict x, double v, int * restrict sel) {
    int k = 0;
    for (int i = 0; i < n; i++)
        if (x[i] < v) sel[k++] = i;
    return k;
}

// X100 无分支谓词化原语：零分支跳转，超标量流水线满速吞吐
int map_select_lt_col_val_predicated(int n, double * restrict x, double v, int * restrict sel) {
    int k = 0;
    for (int i = 0; i < n; i++) {
        sel[k] = i;          // 无条件预写当前下标（未命中时会被下一轮覆写）
        k += (x[i] < v);     // 布尔结果 0/1 直接推进有效写指针
    }
    return k;
}
```

这套组合拳在内存常驻的 TPC-H Q1（SF1，约 600 万行）上拉出了非常清楚的微架构代差（PDF p. 5–6 `Table 1–3` 与 p. 11）。

| 被测系统与执行模型 | 算子间传递对象 | 单次乘法平均周期 | 有效算术指令占比 | 主要微架构瓶颈 | TPC-H Q1 (SF1) 耗时 |
| :--- | :--- | :---: | :---: | :--- | :---: |
| **MySQL 4.1**（`Volcano` 逐行） | 单行记录指针 | `~49 cycles` | `< 10%` | 62% 字段槽位导航拷贝 + 28% 哈希桶链寻址，IPC 仅 `0.8` | `~27.8 s` |
| **MonetDB/MIL**（全列物化） | 整列百万行 `BAT` | 低（但等内存） | 高 | 中间列冲破缓存反复读写主存，80%+ 时间卡在 DRAM 带宽 | `3.72 s` |
| **MonetDB/X100**（千行向量化） | `~1,000` 行驻缓存列块 | **`~2.2 cycles`** | **主导（近似手写 C）** | 活跃向量常驻 L1/L2（内部吞吐 `7.5 GB/s`），逼近硬件算力天花板 | **`0.50 s`（Itanium2 `0.31 s`）** |
| *参照基线：手写融合 C 循环* | *CPU 物理寄存器* | *`~1.5 cycles`* | *接近 100%* | *受限于 CPU 浮点/定点发射端口上限* | *`0.22 s`* |

### 4. Kersten 等人微架构实证：Typer 编译融合与 Tectorwise 向量化究竟谁更快？ {#paper-21}

X100 把向量化推向主流才过了六年，Thomas Neumann 在 2011 年带着 **HyPer** 提出了另一条路：以数据为中心的查询编译（Data-Centric JIT Compilation）。

它的思路正好和按需拉取相反。只要两个算子之间不需要把数据全部攒齐再往下走（即没遇到排序、哈希建表这类流水线断点，Pipeline Breaker），编译器就借着 `produce() / consume()` 接口把它们反向融合。一整串过滤、投影、探测和累加会合并成一段紧凑循环，直接交给 LLVM 编成本机机器码。这样一来，一行数据的各个字段从头到尾留在 CPU 物理寄存器里，连 X100 读写 L1 缓存向量的指令都省了。

于是社区里吵了整整七年：到底是 `X100` 风格的向量化快，还是 `HyPer` 风格的编译融合快？早年拿 VectorWise 和 HyPer 直接比跑分其实说不清，因为两套系统的哈希表布局、并行调度、字符串编码甚至生成的物理计划都不一样。

到了 2018 年，慕尼黑工大（HyPer）、CMU（Peloton）和 CWI（VectorWise）的原班作者干脆坐到一起做了次控制变量实证。他们在同一个代码库里共用完全一样的物理计划、带 16-bit 指针标签摘要的链式哈希表、两阶段聚合和 Morsel-driven 并行调度器。在此之上，一边实现纯编译融合的 **`Typer`**，一边实现千行向量化的 **`Tectorwise`**，然后在支持 AVX-512 的 Intel Skylake-X（i9-7900X）上逐项核对硬件性能计数器。

- **论文信息**：Timo Kersten, Viktor Leis, Alfons Kemper, Thomas Neumann, Andrew Pavlo, Peter Boncz, *Everything You Always Wanted to Know About Compiled and Vectorized Queries But Were Afraid to Ask*, PVLDB 11(13): 2209–2222, 2018 · [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/everything-you-always-wanted-to-know-about-compiled-and-cectorized-queries-but-were-afraid-to-ask.pdf)（单线程微架构硬件计数器总表见 PDF p. 4 `Table 1 & Figure 3`，内存停顿与向量大小见 p. 5 `Figure 4–5`，AVX-512 实测见 p. 7 `Figure 6–8`）。

先把 PDF p. 4 `Table 1`（TPC-H SF1 单线程，所有指标均按每处理一行输入元组归一化）里这组颇反直觉的实测账单摆出来：

| 查询与负载特征 | 引擎 | Cycles / tuple | Instructions / tuple | IPC | L1 Misses | LLC Misses | Branch Misses | 胜出方与底层物理机制 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`Q1`**（纯算术与小表聚合，计算密集） | `Typer` (编译)<br>`Tectorwise` (向量) | **`34`**<br>`59` | **`68`**<br>`162` | `2.0`<br>**`2.8`** | `0.15`<br>`0.64` | `0.02`<br>`0.02` | `0.02`<br>`0.03` | **`Typer` 快 \(1.7\times\)**：寄存器直传砍掉近 60% 读写 L1 向量的搬运指令 |
| **`Q6`**（纯扫描过滤累加） | `Typer`<br>`Tectorwise` | **`6.0`**<br>`7.7` | **`15`**<br>`18` | `2.5`<br>`2.3` | `0.11`<br>`0.13` | `0.02`<br>`0.02` | `0.04`<br>`0.01` | **`Typer` 略胜**：短路求值直接跳过后续列读取 |
| **`Q3`**（中等哈希连接与聚合） | `Typer`<br>`Tectorwise` | `15`<br>**`14`** | **`21`**<br>`30` | `1.5`<br>`2.2` | `0.36`<br>`0.40` | `0.11`<br>`0.11` | `0.09`<br>`0.05` | **基本打平**：连接缓存未命中开始抵消编译省下的指令 |
| **`Q9`**（多表大哈希连接，随机访存密集） | `Typer`<br>`Tectorwise` | `74`<br>**`56`** | **`42`**<br>`76` | `0.6`<br>`1.3` | `1.39`<br>`1.75` | `0.47`<br>`0.46` | `0.36`<br>`0.20` | **`Tectorwise` 反超快 \(1.3\times\)**：小循环激发乱序窗口并发挂起更多 DRAM 读取！ |
| **`Q18`**（重度大分组哈希聚合） | `Typer`<br>`Tectorwise` | `30`<br>**`23`** | **`33`**<br>`56` | `1.1`<br>`2.4` | `0.73`<br>`0.99` | `0.21`<br>`0.21` | `0.11`<br>`0.05` | **`Tectorwise` 胜出**：分步向量循环隐藏哈希桶链缺页停顿 |

顺着这张表细看，能读出两条非常扎实的微架构规律。

第一条看 `Q1`：高 IPC 并不等于跑得快。在纯计算密集的 `Q1` 里，`Tectorwise` 的 IPC 冲到了 `2.8`，比 `Typer`（`2.0`）好看不少。可算总账，`Typer` 每行只花 `34` 个周期，比 `Tectorwise`（`59` 个周期）快了 `1.7` 倍。原因很简单：向量化引擎每一步算完都要把千行结果写进 L1 数组、下一步再读出来，整整多跑了一大截搬运指令（`162` 条 vs `68` 条）。这些规整的 L1 读写特别容易并行，把 IPC 刷得很高，但做的其实是编译融合直接用寄存器省掉的额外活。

> "Note that for these simple operators the Tectorwise implementation must already change the structure of the algorithms and deviate from the Typer data access patterns. The resulting materialization of intermediates makes fast caches very important for vectorized engines." *(PDF p. 2)*

第二条看 `Q9` 和 `Q18`：一旦遇上大哈希表的末级缓存未命中，向量化小循环反而靠内存级并行反超了大融合循环。盯住 `Q9` 的数字看：`Typer` 的指令数仍然只有 `Tectorwise` 的一半出头（`42` vs `76`），两边的 LLC Miss 也几乎一样（`0.47` vs `0.46` 次/行）。指令更少、缺页相同，`Typer` 怎么反而慢了 `18` 个周期？

症结出在现代 CPU 的重排序缓冲区（Reorder Buffer, ROB）上。你可以把 ROB 想象成处理器的前瞻窗口，在 Skylake 上它最多能同时容纳 224 条在飞的微指令。只要前面的指令还没填满这 224 个槽位，CPU 就能继续往后扫描代码，提前把后面循环里互不依赖的内存加载请求发出去。

把两套引擎在多表哈希连接里的核心循环摆在一起，就能一眼看清它们怎么占用这个窗口：

```cpp
// [Typer 编译融合] 单条巨型紧耦合循环：算术省指令，但循环体膨胀超百条机器指令！
for (size_t i = 0; i < morsel_n; i++) {
    if (pred(col_a[i])) {
        Entry *e1 = ht1_lookup(key1[i]);     // <-- 一旦此处穿透 LLC 等 DRAM 200 周期，
        while (e1) {                         //     下方连环分支与长指令序列迅速填满 224 项 ROB，
            if (e1->k == key1[i]) {          //     CPU 无法跨迭代提前挂起 i+1, i+2 的内存读取！
                Entry *e2 = ht2_lookup(e1->fk2);
                while (e2) { /* 继续嵌套探测 ht3, ht4 并累加聚合寄存器... */ }
            }
            e1 = e1->next;
        }
    }
}

// [Tectorwise 向量化] 拆成多个微型独立原语循环：多出 L1 数组读写，但单步循环仅数条指令！
vec_hash_u64(n, key1_vec, hash_vec);                     // Step 1: 纯计算，满速 SIMD/超标量
vec_lookup_initial_buckets(n, ht1, hash_vec, bkt_vec);   // Step 2: 极小循环！224 项 ROB 一次横跨十余行，
vec_check_keys_and_advance(n, key1_vec, bkt_vec, match); //         并发向内存控制器发射 10 个独立 DRAM 请求！
```

在 `Typer` 里，6 张表的哈希探测、键值比对和算术求值全揉进了一个上百条指令的大循环。第 `i` 行在 `0.47` 次 LLC Miss 上停等主存 200 周期时，CPU 往后预读不了两圈就会把 224 项 ROB 塞满；大循环里夹杂的嵌套分支一旦猜错，还得整段回滚。结果同一时刻只能串行挂着 1 到 2 个主存请求，IPC 跌到了 `0.6`。

反过来，`Tectorwise` 把一次哈希连接拆成了几个只有寥寥数条指令的小循环。第 \(k\) 个元素发生 LLC Miss 时，224 项 ROB 能轻松横跨后面十来轮迭代，一口气向内存控制器并发投出大批互不依赖的哈希桶读请求，把多次 200 周期的等待叠在了同一个时间窗口里。

至于常被寄予厚望的 AVX-512 显式向量化，论文也给出了很冷静的实测账本。在 L1 常驻的孤立单列密集过滤基准上，手写 AVX-512 确实能跑出 `8.4x` 的加速；可只要接上第二道带 `40%` 选择向量的稀疏过滤，加速比就掉到了 `2.7x`。放回完整的端到端查询里，`Q6` 只快了 `1.4x`，而卡在随机访存 `Gather` 停顿上的 `Q3` 和 `Q9` 只快了约 `1.1x`。

> "We observe that most of the time is spent waiting for data. Thus the memory subsystem becomes the bottleneck of the selection operation and the positive effect of utilizing SIMD instructions disappears." *(PDF p. 7)*

论文最后还基于最高 60 硬件线程的扩展实验，整理了一张很有统摄力的 `3 × 3` 分类矩阵（PDF p. 12 `Table 6`），把“流水线传递粒度”和“表达式求值方式”两个正交维度拆开了：

| 控制流与缓存粒度 \ 表达式求值机制 | 通用解释求值（Interpreted） | 预编译类型化原语（Precompiled Primitives） | 查询专属 JIT 机器码（Compiled Code） |
| :--- | :--- | :--- | :--- |
| **全算子物化（Operator-at-a-Time）** | 早期教学原型 | `MonetDB/MIL`（全列 `BAT` 落回主存） | `HIQUE`（整算子代码生成并物化中间表） |
| **向量块流水线（Vector-at-a-Time）** | 列块解释表达式树 | **`VectorWise` / `Tectorwise` / `DuckDB`** | 向量化 + 融合表达式 JIT（如 `Photon` 部分路径） |
| **元组寄存器流水线（Tuple-at-a-Time）** | 传统 **`Volcano`**（MySQL / PG） | 模板化算子组合 | **`HyPer` / `Typer`**（严格算子融合）与 **`Peloton ROF`**（分段融合） |

这张表把社区多年的概念误区理清了。“向量化”和“JIT 编译”根本不是互斥的反义词。前者管的是算子间按多大块切分控制流，以配合缓存和 ROB；后者管的是单个阶段内部查函数表还是生成专属机器码，用来消灭解释分派。两条路天然可以合在一起走。

---

## 四、融合两条路线的终极形态：算子内松弛缓冲与亚毫秒自适应编译

理清 `Typer` 和 `Tectorwise` 各自的胜负手之后，一个很自然的想法就会冒出来。既然寄存器融合在纯算术流水线上最省指令，而小批向量在过滤压缩和随机哈希探测上更利于 SIMD 与内存级并行，那谁规定一条流水线非得从头融到尾呢？能不能在编译出来的机器码中间，只在需要跨元组并行的关节处轻轻切一刀？

### 5. Relaxed Operator Fusion (ROF)：在编译流水线内精准切入暂存边界，协同 SIMD 与组预取 {#paper-27}

CMU 的 Prashanth Menon、Todd C. Mowry 与 Andrew Pavlo 把这个想法落成了严谨的编译器机制。他们在 **Peloton** 内存数据库里提出了松弛算子融合（Relaxed Operator Fusion, `ROF`）。

- **论文信息**：Prashanth Menon, Todd C. Mowry, Andrew Pavlo, *Relaxed Operator Fusion for In-Memory Databases: Making Compilation, Vectorization, and Prefetching Work Together At Last*, PVLDB 11(1): 1–13, 2017 · [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/relaxed-operator-fusion-for-in-memory-databases-making-compilation-vectorization-and-prefetching-work-together-at-last.pdf)（Q19 编译 vs 向量化动机见 PDF p. 2 `Figure 1–3`，阶段切分、AVX2 压缩与 `GP` 状态机见 p. 4–6，消融与灵敏度实验见 p. 8–10 `Figure 9–15`）。

> "Because in-memory DBMSs are designed such that the bulk of the working dataset fits in memory, disk accesses are no longer the main bottleneck in query execution. Instead, cache misses to memory and computational throughput are much more important factors in the performance of in-memory DBMSs." *(PDF p. 1)*

先看严格算子融合（Strict Operator Fusion）卡在哪里。在这种模式下，一行元组只要过了过滤条件，马上顺着同一层 `for` 循环扎进上面的哈希探测和算术求值。这么写有两个麻烦：一是存活下来的行零零散散，凑不满 8 路 SIMD 通道做批量操作；二是软件预取（`__builtin_prefetch`）会完全失效。你刚对当前行的哈希桶发完预取，下一句代码马上就去解引用，预取距离等于零，根本盖不住 200 个周期的 DRAM 延迟。

`ROF` 的改法是在编译期对 Pipeline 图做选择性切分。每个阶段（Stage）内部的纯算术和投影照旧走 LLVM 寄存器融合。但每遇到两类关节——（a）适合 SIMD 的过滤扫描出口，或（b）哈希表大于缓存容量的随机探测入口——编译器就插进一道驻留在 L1 缓存里的轻量暂存边界（Stage Boundary）。这块缓冲只占几 KB（容纳几百到几千项），里面也不复制整行数据，只攒紧凑的元组下标向量（`TID[]`）和按需附带的指针向量。

有了这道边界，两项依赖批处理的优化马上就能配合起来。

第一项，是用 AVX2 查表压缩攒出满格稠密批次。扫描阶段每次用 256-bit AVX2 寄存器同时比较 8 行列值，用 `movemask` 抽出 8-bit 存活位图，再去查一张预建好的 `2 KB` 置换表（Permutation LUT，\(256 \times 8 \times 1\text{B}\)）。借助 `permutevar8x32`，这 8 行里存活的 `TID` 会被无分支地挤到最左侧，随后用 `popcnt` 累加写出计数。外层循环一直攒满整批（比如 1,024 个百分之百存活的有效 `TID`）再移交下一阶段，下游拿到的永远是规整的稠密输入。

```cpp
// ROF Stage 1 出口：AVX2 8 路并行过滤 + 2KB 查表紧缩，攒满 1024 个有效 TID 再刷给下一阶段
__m256i v_tids = _mm256_setr_epi32(row, row+1, row+2, row+3, row+4, row+5, row+6, row+7);
__m256i v_mask = _mm256_cmpgt_epi32(v_threshold, _mm256_loadu_si256((__m256i*)&col[row]));
int mask8      = _mm256_movemask_ps(_mm256_castsi256_ps(v_mask));       // 抽出 8-bit 存活位图 (0..255)
__m256i v_perm = _mm256_cvtepu8_epi32(_mm_loadl_epi64((__m128i*)&PERM_LUT_2KB[mask8]));
__m256i packed = _mm256_permutevar8x32_epi32(v_tids, v_perm);           // 存活 TID 全部左对齐紧缩
_mm256_storeu_si256((__m256i*)&tid_stage_buf[out_cnt], packed);
out_cnt       += __builtin_popcount(mask8);                             // 无分支推进有效缓冲计数
```

第二项，是对齐硬件行填充缓冲区（Line Fill Buffer, LFB）的软件组预取（Group Prefetching, `GP`）。LFB 是 CPU 核心里用来跟踪在途缓存未命中的硬件槽位，在论文测试用的 Xeon E5-2630v4 上，每个核心有 10 个 LFB。进入跨主存的开放寻址哈希探测阶段时，`ROF` 每次从 `TID` 缓冲里抓出一组固定大小的元组（实测甜点组大小是 `GP = 16`），拆成两拍推进。第一拍一口气算出 16 个哈希槽位并发出预取，第二拍再回头挨个真正探测。

```c
// ROF 哈希探测组预取（GP = 16）核心时序示意
for (int base = 0; base < batch_size; base += 16) {
    // 第 1 拍：批量算出 16 个元组的哈希槽位，一次性发射 16 条非阻塞软件预取！
    for (int k = 0; k < 16; k++) {
        slots[k] = hash(key[tids[base + k]]) & mask;
        __builtin_prefetch(&ht_buckets[slots[k]], 0, 1);
    }
    // 第 2 拍：当第 0 号元组回头读取 ht_buckets[slots[0]] 时，前面 15 轮循环与哈希计算
    // 已经替它垫付了宝贵的内存往返时间，10 个硬件 LFB 满载并发拉回缓存行！
    for (int k = 0; k < 16; k++) {
        probe_and_advance_state(&ht_buckets[slots[k]], tids[base + k]);
    }
}
```

> "It is still the case, however, that a DBMS needs to be careful not to launch too many prefetches in a short period of time, because the CPU is likely to drop them once the hardware buffer that tracks outstanding requests fills up." *(PDF p. 3)*

这篇论文难得的地方在于，它老老实实用消融实验划出了“什么时候打开反而亏本”的边界。

在过滤选择率只有 \(2\%\)、且后面跟着大表哈希连接的 `TPC-H Q14` 上，SIMD 过滤贡献了 `1.37x`，软件组预取贡献了 `1.45x`，两者叠加比严格算子融合快了约 `2.0x`（全套基准最高跑到 `2.2x`）。

可换到 `TPC-H Q1` 就完全反过来了。Q1 的过滤选择率高达 \(98\%\)，扫描本身只占总耗时的 \(4\%\)，而且分组聚合哈希表总共只有 4 个条目，从头到尾稳稳呆在 L1 缓存里。在这种场景下开 SIMD 只微增了 `1.04x`；如果还硬给这张 4 行小表套上组预取状态机，多出来的状态数组读写和预取指令反而会把执行时间拖慢。因此 `ROF` 生成代码时，会专门留一条按运行时表规模切换预取路径的动态分支，并在分支汇合处垫一层输出暂存边界，避免下游代码被迫复制成两份。

### 6. HyPer 自适应执行：线性时间 SSA 字节码虚拟机与零 OSR 的 Morsel 边界机器码切换 {#paper-20}

看到这里，内存大查询的单核吞吐似乎已经被压榨到头了。可慕尼黑工大团队把基于 LLVM JIT 的 `HyPer` 放进混合负载生产环境时，很快撞上了另一道让人头疼的墙：LLVM 编译本身太慢。

论文里举了两个很扎心的实测案例。第一个是前端管理工具 `pgAdmin` 连上数据库刷新元数据发来的轻量系统表查询。编出来的机器码真正跑完不到 `1 ms`，但开启优化的 LLVM 后端光编译就要 `54 ms`，整整 98% 的响应时间全耗在了等编译上。第二个是商业智能工具自动拼出来的超长报表 SQL，单条查询能膨胀出 160,000 条 LLVM IR 指令；就算关掉优化走 `LLVM -O0`，非线性复杂度的寄存器分配与指令选择也要卡住超过 `4 s`。可要是退回 LLVM 自带的通用解释器 `lli`，逐指令解释速度又比机器码慢 `800 倍`以上。

2018 年，André Kohn、Viktor Leis 与 Thomas Neumann 提出自适应编译执行（Adaptive Execution of Compiled Queries）。他们用一套共享同一份 IR 的三层架构，化解了“解释启动快”与“编译吞吐高”之间的两难。

- **论文信息**：André Kohn, Viktor Leis, Thomas Neumann, *Adaptive Execution of Compiled Queries*, ICDE 2018 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/adaptive-execution-of-compiled-queries.pdf)（编译延迟痛点见 PDF p. 1–2 `Figure 1–3`，Morsel 句柄与耗时外推公式见 p. 4–5 `Figure 4–7`，支配树线性寄存器分配见 p. 7 `Figure 10–12`，Q11 逐流水线时间轴见 p. 10 `Figure 14`）。

> "With optimizations enabled, LLVM takes 54ms to compile this query. In other words, compilation takes 50 times longer than execution. Assuming a workload where similar queries are executed frequently, 98% of the time will be wasted on compilation." *(PDF p. 1)*

![HyPer 自适应执行：从线性 SSA 字节码解释到 Morsel 边界机器码热切换](/images/diagrams/paper-exec-adaptive-vm-to-llvm.svg)

整套设计最务实的原则，是绝不维护两套彼此独立的执行引擎——否则光对齐语义和双写算子就会把团队拖垮。查询编译器依然先花 \(\sim 0.7\text{ ms}\) 生成同一份 LLVM IR，然后按单条流水线（Pipeline）的粒度，动态调度三档执行后端。

**第一档在第 0 毫秒立刻起跑：线性时间翻译的静态类型字节码虚拟机（`Bytecode VM`）。** 同样是解释 LLVM IR，为什么 `lli` 慢 800 倍，而 HyPer 新写的虚拟机却能比 PostgreSQL 9.6 的传统解释引擎还快 `2.1 倍`？这台虚拟机的主循环只有约 800 行 C++，包含约 500 个静态类型操作码。

关键在两步取巧。第一，翻译器利用输入已是合法 SSA（静态单赋值）形式的特点，只做严格线性时间 \(O(N)\) 的单遍翻译。在 TPC-H Q1 上翻译只需 `0.4 ms`，就算碰到前面那条 16 万条 IR 指令的巨型报表，也能在 `0.9 s` 内译完开跑。

第二，是省掉了昂贵的图着色寄存器分配。如果不复用寄存器，每个 SSA 临时变量各占一个槽位，会把 `TPC-DS Q55` 的虚拟寄存器文件撑到 `36 KB`，直接撑爆 `32 KB` 的 L1 数据缓存。作者借用了 SSA 支配树的性质：一个变量的定义点必然支配它所有的使用点，只要按支配树线性走一遍、遇到循环头节点时顺手延长活跃区间，就能把寄存器文件从 `36 KB` 压到 `6 KB`，稳稳锁进 L1 缓存。再把高频出现的 4 步溢出检查算术折叠成单条宏操作码，分派开销又少了一大截。

**第二档和第三档则交给后台异步编译：无优化机器码（`Unopt Native`）与全优化机器码（`Opt Native`）。** 查询一启动，所有 \(w\) 个工作线程就立刻在 `Bytecode VM` 下按 Morsel（每次约 \(10{,}000\) 行的数据分片）拉取执行。

才跑满 `1 ms`，其中一个线程会在 Morsel 间隙停下几微秒做一次外推算账。它手头握着四组现成数字：刚测出的单线程字节码真实吞吐 \(r_0\)（行/毫秒）、当前流水线剩余行数 \(n\)，以及按本条流水线 LLVM IR 指令数线性回归估算的两档后台编译耗时 \(c_1, c_2\) 和经验加速比 \(\text{speedup}_i\)。由预期机器码速率 \(r_i = r_0 \cdot \text{speedup}_i\)，即可代入下面这组公式比较剩余总耗时：

$$t_0 = \frac{n}{r_0 \cdot w}, \qquad t_i = c_i + \frac{\max\big(n - (w - 1)\cdot r_0 \cdot c_i,\; 0\big)}{r_i \cdot w} \quad (i \in \{1, 2\})$$

公式里最精妙的是分子上的减项 \((w - 1)\cdot r_0 \cdot c_i\)。挑出 1 个线程去后台花 \(c_i\) 时间做 LLVM 编译时，剩下的 \(w - 1\) 个线程并没闲着干等，而是继续全速跑着字节码消化数据。只有扣掉这段重叠期干完的活，再拿剩下的数据量除以加速后的全员吞吐 \(r_i \cdot w\)、加上编译时间 \(c_i\)，总耗时仍比纯解释的 \(t_0\) 短时，后台编译才会被触发。

后台编好机器码之后，最棘手的问题来了：怎么把正在跑着的线程切过去？在 Java HotSpot 或 V8 里，要在循环跑到一半时把解释栈帧换成 JIT 机器码，必须做一套极其复杂的栈上替换（On-Stack Replacement, OSR）来重构寄存器和调用栈。

HyPer 借着 Morsel-driven 调度把整个 OSR 难题绕开了。无论是字节码入口还是 LLVM 编出的机器码，都共享完全一致的 C++ 算子状态内存布局和一模一样的函数签名（机器码为了对齐签名，顺带接一个不用的 `VMModule*` 尾参数）。

```cpp
// HyPer 自适应 Pipeline 共享句柄：解释器与机器码共享完全一致的签名与内存布局
using MorselWorkerFn = void (*)(ExecState *state, Morsel *morsel, BytecodeModule *vm_mod);

struct PipelineHandle {
    std::atomic<MorselWorkerFn> best_worker{&run_bytecode_vm}; // 初始指向亚毫秒启动的字节码 VM
    BytecodeModule             *vm_mod;
};

// 前台工作线程循环：无需任何 OSR 栈帧手术，Morsel 间隙自动无锁升级至机器码！
void worker_thread_loop(PipelineHandle *pipe, ExecState *thread_state) {
    Morsel morsel;
    while (scheduler_fetch_next_morsel(&morsel)) {             // 每次领取约 10,000 行分片
        MorselWorkerFn fn = pipe->best_worker.load(std::memory_order_relaxed);
        fn(thread_state, &morsel, pipe->vm_mod);               // 下一个分片即刻跑进新编译好的机器码
    }
}
```

后台编译一落地，只需调用 `best_worker.store(compiled_fn)` 原子替换这个共享指针。正在解释当前 Morsel 的工作线程不紧不慢把手里这一万行跑完，下一圈再伸手领新 Morsel 时，解引用拿到的自然就是刚编译好的本机机器码。

> "In this approach, all decisions are made at a pipeline granularity and are based on runtime feedback instead of having to decide up-front. We further proposed a bytecode interpreter that features a linear-time translation of LLVM IR into efficient bytecode." *(PDF p. 12)*

论文 PDF p. 10 `Figure 14` 对 `TPC-H Q11`（SF1，4 线程，共 7 条流水线）做的毫秒级拆解，最能说明按 Pipeline 粒度决策的价值：

| 执行策略 | 编译等待耗时 | 实际执行耗时 | 端到端总响应时间 | 7 条 Pipeline 的真实运行轨迹 |
| :--- | :---: | :---: | :---: | :--- |
| **静态全量优化编译（`LLVM -O3`）** | `103 ms` | `~9 ms` | `~112 ms` | 全部 7 条流水线不论轻重一律干等优化通道编完才起跑 |
| **静态无优化编译（`LLVM -O0`）** | `~28 ms` | `~16 ms` | `~44 ms` | 省掉大半编译耗时，但重负载连接流水线吞吐折损近半 |
| **纯字节码解释（`Bytecode VM`）** | `~1.5 ms`（IR+翻译） | `~39 ms` | `~41 ms` | 零等待起跑，5 条小流水线秒完，但 2 条大表流水线拖尾 |
| **HyPer 自适应混合执行（Adaptive）** | **后台完全重叠** | **`~23 ms`（含重叠期）** | **`~24 ms`（全场最快）** | **5 条轻量流 1ms 内字节码直接跑完；仅 2 条重负载流后台编完热切机器码！** |

这套机制没有一刀切地对待整条 SQL，而是让每条流水线按实测吞吐各自做决定。因此它从 `SF0.01`（几毫秒短查询）一直覆盖到 `SF30`（百 GB 大查询），在全部 22 条 TPC-H 查询上都贴住了甚至超过了各静态策略的最优包络线。

---

## 五、现代执行引擎设计收敛与参考文献基线

回头看这六篇跨越三十年的论文，早年针锋相对的“迭代器派”“向量化派”和“JIT 编译派”，在最新一代分析型数据库内核里已经慢慢融合成了两条非常务实的主线。

第一条主线以列块向量为骨架、局部融合表达式为血肉，代表系统是 DuckDB、Meta Velox、ClickHouse 和 Databricks Photon。在通用开源和云数仓底座里，维护整条查询级 LLVM 后端的工程复杂度和调试成本依然很高。因此 DuckDB 与 Velox 沿用了 `Volcano + Exchange` 的正交调度外壳和 `MonetDB/X100` 的驻缓存列块（通常 `1,024 ~ 2,048` 行，附带 `Selection Vector` 和紧凑空值位图）。同时它们也吸收了 `Kersten et al.` 和 `ROF` 的经验。在哈希探测与分区洗牌处，它们用多步紧凑小循环配合组预取吃满内存级并行（MLP）；而在复杂过滤与投影内部，则引入轻量字节码或原语链，减少 L1 中间向量的反复落盘。

第二条主线则是沿着 `#20` 继续深化的分层自适应编译，代表是 Umbra、SingleStore 和 HyPer 商业版。为了追求主存 OLTP + OLAP（HTAP）的混合吞吐，慕尼黑工大的下一代系统 `Umbra` 干脆连首轮生成 LLVM IR 的耗时也砍掉了。它先生成极简的自定义中间表示并一步直译成 x86-64 机器码（Flying Start），比字节码 VM 起跑吞吐更高。只有当某条流水线真的跑过数毫秒，才在后台拉起 LLVM 重度优化通道，编完后再在 Morsel 边界无感切换。

不管外壳叫向量化还是自适应编译，底下那套物理判据其实从没变过。小算术靠寄存器砍掉多余指令，大连接靠紧凑小循环与组预取喂饱乱序窗口和 LFB。外存溢出靠大页簇摊薄寻道开销，短查询靠分层起跑守住亚毫秒响应底线。

### 参考文献与阅读基线

这一篇精读的 6 篇论文均基于 [`lonng/db-papers`](https://github.com/lonng/db-papers/tree/4ff1331069c7cf52ac97dd769e5f484c1c35c200) 仓库基线（commit `4ff1331`）核对原始 PDF 页码、公式与实验图表：

| 序号 | 锚点 | 论文题目与作者 | 发表会议/期刊 | 原文链接 |
| :---: | :---: | :--- | :--- | :---: |
| 1 | `#paper-28` | *Volcano—An Extensible and Parallel Query Evaluation System* (Goetz Graefe) | IEEE TKDE 1994 | [PDF (16p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/volcano---an-extensible-and-parallel-query-evaluation-system.pdf) |
| 2 | `#paper-26` | *Query Evaluation Techniques for Large Databases* (Goetz Graefe) | ACM Computing Surveys 1993 | [PDF (98p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/query-evaluation-techniquesfor-large-databases.pdf) |
| 3 | `#paper-24` | *MonetDB/X100: Hyper-Pipelining Query Execution* (Peter Boncz, Marcin Zukowski, Niels Nes) | CIDR 2005 | [PDF (14p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/monetdn-x100-hyper-pipelining-query-execution.pdf) |
| 4 | `#paper-21` | *Everything You Always Wanted to Know About Compiled and Vectorized Queries But Were Afraid to Ask* (Timo Kersten, Viktor Leis, Alfons Kemper, Thomas Neumann, Andrew Pavlo, Peter Boncz) | PVLDB 2018 | [PDF (14p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/everything-you-always-wanted-to-know-about-compiled-and-cectorized-queries-but-were-afraid-to-ask.pdf) |
| 5 | `#paper-27` | *Relaxed Operator Fusion for In-Memory Databases: Making Compilation, Vectorization, and Prefetching Work Together At Last* (Prashanth Menon, Todd C. Mowry, Andrew Pavlo) | PVLDB 2017 | [PDF (13p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/relaxed-operator-fusion-for-in-memory-databases-making-compilation-vectorization-and-prefetching-work-together-at-last.pdf) |
| 6 | `#paper-20` | *Adaptive Execution of Compiled Queries* (André Kohn, Viktor Leis, Thomas Neumann) | ICDE 2018 | [PDF (12p)](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/execution-engine/adaptive-execution-of-compiled-queries.pdf) |
