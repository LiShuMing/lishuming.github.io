---
title: "Umbra 研究路线全景：从 SSD 数据库到编译器、优化器与云端 HTAP"
date: 2026-09-04T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-umbra"
categories:
  - 数据库
tags:
  - Umbra
  - HyPer
  - 查询编译
  - 查询优化器
  - HTAP
  - 云原生数据库
description: "从 HyPer 纯内存与全量 LLVM 编译撞上的两堵物理高墙出发，串联慕尼黑工业大学 19 篇核心论文，拆解 Umbra 如何用指针混写、German Strings、Flying Start 单遍编译、解关联大连接优化、菱形硬化连接与冷热变形存储一步步重塑现代数据库内核。"
draft: false
toc: true
math: true
---

2010 年代初，慕尼黑工业大学（TUM）做出的 HyPer 系统走了一条非常干净的技术路线。它假设全部数据都常驻在 DRAM 里，去掉了传统数据库的缓冲池（Buffer Pool）和火山模型迭代器，直接用 LLVM 把整条 SQL 流水线编译成紧凑的原生机器码。只要数据塞得进内存，这套设计在分析基准测试上几乎贴着单机硬件极限在跑。

可把这套设计搬进真实生产环境，很快就会碰上两件躲不开的麻烦。

第一件是内存容量。现代企业级 NVMe SSD 阵列已经能跑到每秒数千万次 IOPS、几十 GB 吞吐，单字节价格却只有 DRAM 的零头。数据集一旦涨破内存上限，引擎就必须重新管理磁盘页。但如果在编译执行引擎底下原样塞回传统缓冲池，麻烦就来了：每次碰页面都要查全局哈希表、加锁、增减引用计数（`pin/unpin`），还要把大列块硬切进 8 KiB 的定长小页。CPU 光在缓冲池记账上花掉的周期，就能把 JIT 编译省出来的红利消耗殆尽。

第二件是编译启动延迟。LLVM 全量优化后端（`-O3`）在跑十秒钟的大表扫描时很值回票价，但它自己做指令选择、循环展开和寄存器分配就要花几十毫秒，碰上几百行的复杂 TPC-DS 查询甚至接近 1 秒。可线上大量点查、元数据查询和短事务，真正执行时间还不到 1 毫秒。磨刀一秒钟、砍柴半毫秒，编译本身反倒成了最显眼的响应延迟。

顺着这两个起点往下走，还会连带冒出另外三串问题。TUM 拿手的通用子查询解关联（Subquery Unnesting）会把层层嵌套的相关子查询拍平为连接图。展开后，优化器动辄面对几十上百张表、混着外连接和半连接的搜索爆炸，还有多对多菱形连接带来的中间结果膨胀。当存储底座进一步伸向云端对象存储（S3），客户端 CPU 往往在喂饱网卡之前就先被协议栈耗光。等到团队尝试把数组、流处理乃至神经网络训练也塞进 SQL 引擎，“万物皆元组”的物理表示又会撞上内存开销的硬墙。

把 TUM 团队在 2018 到 2024 年发表的 19 篇一手论文拼回同一张图，就能看出 **Umbra** 并不是一堆零散的顶会技巧，而是围绕这些物理约束一环扣一环长出来的完整演化树：

```text
HyPer 起点：全量常驻 DRAM + 全量 LLVM 编译执行
  │
  ├─ 撞上内存容量墙 ────→ Umbra 缓冲池（可变长页 + Swip 指针混写 + German Strings）
  │                        ├─ Memory-Optimized MVCC：页局部内存版本链补齐磁盘态 OLTP
  │                        └─ AnyBlob → Colibri：打满对象存储带宽，热 PAX 页与冷列文件随温度变形
  │
  ├─ 撞上编译延迟墙 ────→ Adaptive Execution（先解释 LLVM IR 再按需切 JIT）
  │                        └─ Tidy Tuples + Umbra IR + Flying Start（毫秒级单遍原生码 + 后台 LLVM）
  │                             ├─ Dynamic Blocks：预埋多路机器码分支实现免重编自适应
  │                             └─ FireARM：验证分层 IR 向 AArch64 的低成本移植
  │
  ├─ 撞上连接搜索与膨胀 ─→ JOB 归因诊断 → Adaptive Very Large Join → LinDP++ 语义守门
  │                        ├─ Indexed Algebra：用动态树索引把计划树列分析压回 O(n log n)
  │                        └─ Unchained 哈希表 + Diamond Hardened Join（拆开 Lookup 与 Expand）
  │
  └─ 试探关系模型外延 ──→ ArrayQL / Recursive SQL + GPU / LLVM 自动微分优化
                           ├─ Relation-Based Streaming：环形缓冲关系复用编译执行器
                           └─ The Duck's Brain：用实测内存鸿沟证伪“物理表示大一统”
```

下面顺着这五条脉络走一遍，看看每一项机制是被哪道边界逼出来的、靠什么数据结构落地，又在哪儿把接力棒交给了下一篇论文。

---

## 一、存储与事务底座：在 NVMe 与云对象存储上保住内存级热路径

要支撑超过内存容量的数据，同时守住接近纯内存系统的吞吐，核心原则很明确：在占 99% 的缓存命中（Cache Hit）快路径上，不能出现全局哈希查表和重量级锁竞争。

### 1.1 可变长页、Swip 指针混写与 German Strings（CIDR 2020）

整条路线的奠基论文是 [《Umbra: A Disk-Based System with In-Memory Performance》](https://cidrdb.org/cidr2020/papers/p29-neumann-cidr20.pdf)（CIDR 2020）。它借鉴并扩展了 `vmcache` 的虚拟内存缓冲思路，从三个地方重做了存储底座。

第一处改的是延续几十年的固定大小磁盘页。传统的 8 KiB 定长页在分析列存和大字符串面前很尴尬：页太小，扫大列时 I/O 碎成一地，大对象也得拆成跨页链表；页太大，随机点查改一行却要跟着读写几兆字节。Umbra 改用**可变长页（Variable-Size Pages）**，从 `64 KiB` 起步按 `2^k` 倍增。它在操作系统的 64 位虚拟地址空间里，为每个尺寸档位（Size Class）预先划出独立的连续地址段。点查走小页避免读放大，大列块和大对象住进大页保住顺序吞吐。

第二处是用 64 位**混写指针 `Swip`（Swizzled Pointer）**省掉热页访问的全局查表开销。它的想法利用了一个硬件常识：内存页按字节对齐，地址的最低位天然是 `0`。于是热页在内存里时，`Swip` 直接存 64 位虚拟内存地址，最低位 `tag = 0`。冷页还在磁盘上时，最低位标成 `tag = 1`，高 57 位编码逻辑页号，中间 6 位记录尺寸档位。

这样一来，CPU 沿 B+-Tree 往下走只需要一条位测试指令。看到末位是 `0`，直接当原生 C++ 指针解引用过去，连 Buffer Manager 都不用进。只有看到末位是 `1`，才走慢路径把对应尺寸档位的页面从 SSD 读入预先 `mmap` 好的虚拟地址段。随后系统把父节点里的 `Swip` 原地改写成 `tag = 0` 的虚拟内存地址，也就是 Pointer Swizzling。等内存吃紧要换出冷页时，系统用原子 `CAS` 把父页的 `Swip` 改回 `tag = 1`（Unswizzle），再调 `madvise(MADV_DONTNEED)` 归还物理页帧，同时保留虚拟地址映射：

![Umbra vmcache 可变长虚拟内存缓冲池与 Swip 指针混写生命周期](/images/diagrams/exec-umbra-vmcache-swip.svg)

这套闭环依赖一个严格的拓扑前提：所有持久页必须构成单亲树，每个子页有且只有一个父页持有它的 Owning Swip。否则冷页被驱逐时，系统根本不知道该去哪儿把散落在外的裸指针改回磁盘页号。并发控制上，Umbra 用的是乐观版本闩锁（Versioned Latch）。读路径先记下版本号，无锁读完内容后再核对一次，没变就通过，碰上并发写就重试，只有写操作或缺页 I/O 才升级加锁。再把持久数据、瞬态状态和查询临时页的持久化职责拆开后，Umbra 在 64 GiB 内存配 Samsung 960 EVO SSD 上跑出了实测数据。热页缓冲管理税压在 **6% 以内**，冷数据顺序扫描达到 `1.13 GiB/s`，几乎贴着裸 `mmap` 的 `1.15 GiB/s`。

第三处设计后来被 DuckDB、Velox、Polars 和 Apache Arrow `StringView` 广泛吸收，就是叶页列存里的 **16 字节字符串描述符（German Strings）**。字符串长度 `≤ 12` 字节时，按 `4B 字节长度 + 12B 完整内容` 直接内联进槽位；长度 `> 12` 字节时，改存 `4B 字节长度 + 4B 首部前缀 + 8B 堆/数据块指针`。做等值匹配或 `ORDER BY` 时，大部分业务编码、国家代码、状态枚举都不超过 12 字节，在寄存器里就能直接比完。就算碰上几百字节的 URL 长文本，只要前 4 字节前缀对不上，CPU 当场就能判出不等或大小顺序，省掉一次跨页追外部指针的随机访存。

### 1.2 面向磁盘换出的内存态 MVCC（PVLDB 2022）

分析扫描跑顺了，要做 HTAP 还得过高频 OLTP 事务这一关。PVLDB 2022 的 [Memory-Optimized MVCC 论文](https://www.vldb.org/pvldb/vol15/p2797-freitag.pdf) 面对的就是个经典两难。学 PostgreSQL 把旧版本直接写进持久化数据页，页面很快膨胀，磁盘写放大也会跟着飙升。学纯内存的 HyPer 用裸指针串起 Undo 版本链，一旦数据页换出到 SSD 再加载回来，物理地址全变了，版本链立刻断成野指针。

Umbra 抓住了一个贴近现实的负载事实：日常在线写事务同一时刻活跃的未提交版本和历史版本总量很小，现代服务器内存完全装得下。于是它定了一条规矩：持久化数据页上永远只原地存最新状态，修改前的旧镜像（Before-Image）留在事务私有的内存版本缓冲区里。只要某个常驻内存页改出了多版本，就在页旁挂一张轻量的**页局部映射表（Page-Local Mapping Table）**，用页内稳定的逻辑槽位号连向内存版本链。

页面冷却被驱逐落盘时，那些只服务于并发快照读的历史版本根本不用写进数据文件，崩溃恢复由预写日志 WAL 兜底。真遇到超大批量导入把版本内存撑爆时，再退回页上的极简标记位保住并发只读隔离。把持久恢复和并发读隔离拆开记账后，它的事务吞吐比传统页内多版本磁盘引擎拉开了最高一个数量级的差距。

### 1.3 从 AnyBlob 到 Colibri：喂饱云端带宽与数据随温度变形（PVLDB 2023–2024）

存储底座从本地 NVMe 搬到云端对象存储（如 AWS S3）后，很多人以为瓶颈全在云存储延迟高。PVLDB 2023 的 **[AnyBlob](https://www.vldb.org/pvldb/vol16/p2769-durner.pdf)** 论文把云端下载通路逐段量了一遍，却找到了另一个瓶颈。开足并发拉取分块后，网卡带宽还没打满，客户端 CPU 就先被 TLS 加解密、HTTP 响应解析、内核态拷贝和线程切换吃光了。AnyBlob 用 `io_uring` 和低开销异步下载器重写了拉取层，在没有本地磁盘缓存的云主机上直扫对象存储，跑出了接近带本地 SSD 缓存云数仓的吞吐。

不过 AnyBlob 只管高吞吐冷读，不管在线点查更新和事务日志。紧接着 PVLDB 2024 的 **[Colibri](https://www.vldb.org/pvldb/vol17/p3290-schmidt.pdf)** 补齐了最后一块拼图。既然没有一种单一物理格式能同时讨好高频原地更新和压缩列扫，那就让同一张表的数据顺着冷热温度自动变形，再配合 16 字节 `German Strings` 的前缀快筛挡掉大部分跨层随机解引用：

![German Strings 16B 寄存器快筛与 Colibri 冷热变形 HTAP 存储](/images/diagrams/exec-umbra-colibri-strings.svg)

具体来说，新写入和热修改落在 Page Server 托管的未压缩 PAX 页里（页内按列排布，兼顾更新便利和局部扫描），并挂接内存版本链。数据冷却后，后台把它紧缩打包成不可变的高压缩 Mini-Page 列存块沉进廉价对象存储，在论文测试的 `12 GB/s` 对象存储带宽下，靠高压缩率和异步预取弥补与 `25–56 GB/s` 本地盘的差距。相关事务提交前确保对象持久化，并把叶页引用变更写进 Log Server。万一冷数据突然又被业务更新，系统直接把它解压迁回热页区，绝不在压缩列文件上硬做原地修补。从 2020 年让页面跨越内存与 SSD，到 2024 年让物理布局跨越热页与云端冷列，Umbra 的存储底座走完了一整套闭环。

---

## 二、查询编译演进：跨过 LLVM 的启动延迟悬崖

存储问题有了解法，再回头看开头提到的第二件事：一条执行只需 `0.5 ms` 的点查，为什么非要等 LLVM 花 `80 ms` 做重度优化？

### 2.1 从字节码自适应切换到 Flying Start 单遍原生后端（TKDE 2019 → VLDBJ 2021）

TUM 团队先在 TKDE 2019 的 [《Making Compiling Query Engines Practical》](https://db.in.tum.de/~leis/papers/adaptiveexecution.pdf) 里试了一步。这项工作扩展自 ICDE 2018 的自适应执行研究，Umbra 2020 早期论文沿用的也是这套字节码过渡方案。为了不同时维护一套火山解释器和一套代码生成器而引发语义分裂，他们让查询先生成统一 IR，交给专门写的字节码解释器立刻开跑。后台同时盯着各条流水线的进度，一旦发现某条流水线剩余元组还很多，就在运行途中热切换到后台刚编好的 LLVM 机器码。

字节码解释虽然绕开了启动卡顿，可解释器本身的指令派发开销还是偏高，构造庞大的 LLVM IR 也不算轻。能不能连解释器都省掉，几百微秒内就吐出第一版够用的原生机器码？

VLDB Journal 2021 的 **[Tidy Tuples and Flying Start](https://link.springer.com/content/pdf/10.1007/s00778-020-00643-4.pdf)** 给出了答案。他们把原本揉在一起的代码生成拆成了三层：约 2.2 万行的 `Tidy Tuples`，以及约 3,000 行的 `Umbra IR`（紧凑图式静态单赋值 SSA 与信息单元 `IU`）。最底下配双层后端，一边是约 4,200 行的 `Flying Start` 单遍机器码生成器，一边是后台异步跑的 `LLVM -O3`。执行时，数据按小块（Morsel，多线程并行调度的行块单元）切分，每跑完一块就在边界上替换函数指针完成无锁热切换（可查看[交互式双层编译与热切换流程图](/diagrams/exec-umbra-flying-start.html)）：

![Umbra 双层自适应编译与 Morsel 函数指针热切换](/images/diagrams/exec-umbra-flying-start.svg)

这套分层里的两笔账算得很克制：

- **上层 `Tidy Tuples` 隔开复杂度**：早期编译型引擎最难维护的是 C++ 代码里到处手拼零碎 IR 指令，改一个 `NULL` 语义像拆弹。`Tidy Tuples` 用强类型接口把 SQL 值语义包严实，下层 IR 不再关心数据库业务规则。
- **底层 `Flying Start` 只买高性价比优化**：它借鉴 WebAssembly 浏览器基线编译器，做单遍（Single-Pass）扫描直出 x86-64 机器码。论文消融测出了一组很干脆的数字：加上轻量级寄存器分配，生成代码的运行耗时就降了 **32%**，回报极高；可再往上堆复杂的线性扫描寄存器分配（Linear-Scan Allocation），编译耗时增加 **14%**，执行速度却只省出 **1%**，于是果断放弃。最终 `Flying Start` 产出的代码比起满血 LLVM，中位数多执行约 `2.3` 倍指令、多花 `1.6` 倍时钟周期（因指令级并行度 IPC 高出约 `1.4` 倍而抵消了一部分，代码体积约 `2.4` 倍），但编译耗时压进了毫秒甚至亚毫秒级，短查询不等 LLVM 编完就已经收工了。

### 2.2 编译期预埋自适应分支与跨指令集移植（Dynamic Blocks & FireARM）

首层机器码快起来之后，紧跟着冒出两个很现实的问题。

第一，机器码编好下发后，跑到一半发现过滤率或连接顺序估错了怎么办？如果停下来重走编译器，省出来的编译延迟又全赔进去了。ADMS 2022 的 **[Dynamic Blocks](https://db.in.tum.de/people/sites/schmidt/papers/dynamic-blocks.pdf)** 用“空间换时间”绕了过去。初次生成机器码时，就把几个备选的过滤次序或局部连接分支一并编进程序体，中间用可改写目标地址的间接跳转接起来。运行期根据前几批元组的实测选择率，直接拨动跳转指针切到更快的代码段，全程零重编译。在论文的自适应过滤和重排测试里，这招拿到了超 2 倍加速；代价是只能切换编译期提前埋好的有限分支，变不出全新的拓扑。

第二，手写 x86-64 后端跑得顺，可云厂商越来越多用 ARM（AArch64）服务器，换芯片架构岂不是要推倒重来？PVLDB 2023 的 **[FireARM](https://db.in.tum.de/people/sites/gruber/p791-gruber.pdf)**（*Bringing Compiling Databases to RISC Architectures*）专门拿 AArch64 检验了这套分层。上面的优化器、`Tidy Tuples` 和 `Umbra IR` 一行不动，只重写最底下那几千行指令选择和调用约定（ABI）就能跑通。四层编译栈各自管哪一摊，到这就很清楚了：

| 编译栈层级 | 掌控的核心上下文 | 最拿手的优化活儿 |
| --- | --- | --- |
| **数据库优化器** | 关系代数等价性、基数统计、有趣物理属性 | 连接重排、谓词下推、子查询解关联、物理算子选型 |
| **Tidy Tuples / Umbra IR** | `NULL` 语义、内存元组布局、算子流水线边界 | 紧凑物化、指针混写解引用、领域特化控制流降级 |
| **Flying Start / FireARM** | 目标 CPU 寄存器个数与指令集（x86-64 / AArch64） | 单遍极速指令映射、贪心寄存器分配，压住首行响应延迟 |
| **LLVM 后端** | 完整控制流图（CFG）、别名信息与微架构流水线模型 | 公共子表达式消除（CSE）、死代码删除、循环向量化与深度调度 |

---

## 三、优化器四部曲：当解关联遇上超大连接图

把底层机器码抠这么细的同时，TUM 团队为什么还在查询优化器上连发四篇论文？源头还是 HyPer/Umbra 的看家本领：**任意嵌套子查询的通用解关联（General Subquery Unnesting）**。相关子查询是指内层查询引用了外层当前行的列，很多传统引擎遇到复杂 `EXISTS` 或相关标量子查询时会退化成逐行嵌套循环。Umbra 则先把所有相关子查询改写成显式的关系连接，包含大量外连接、半连接和反连接。这招消掉了逐行循环，但也带来了一个直接副作用：哪怕业务只写了一条中等复杂的分析 SQL，展开后的逻辑计划树动辄连着二三十张甚至上百张表。

表一多，基数估不准、搜索空间爆炸、外连接顺序算错数、连遍历计划树本身的开销都开始拖后腿。四篇论文刚好挨个拆了这四个结。

### 3.1 JOB 归因诊断与查询图自适应枚举（VLDBJ 2018 & SIGMOD 2018）

优化器选出烂计划时，工程上最容易犯的错就是急着调成本系数。VLDBJ 2018 的 [JOB / Looking Glass 论文](https://db.in.tum.de/~leis/papers/lookingglass.pdf)（扩展自 PVLDB 2015 经典研究）做了一次很扎实的对照实验。他们拿真实世界数据偏斜且列间强相关的 IMDb 电影数据集（113 条多表查询），把**真实的中间结果精确基数**直接注入优化器，用来隔开检验基数估计（CE）、成本模型和计划枚举器到底谁在出问题。

结果很醒目。随着连接层数变深，独立性假设造成的基数低估动辄差出三四个数量级。在内存场景下，只要给准了基数，哪怕换上一个只把中间行数加起来的玩具成本公式 `C_mm`，挑出来的计划也能和精雕细琢的 PostgreSQL 成本模型打平。反过来，如果输入基数错了十万倍，再精细的 CPU 和 I/O 权重也只是在放大错误前提。不过在基数估计相同的情况下，完备的动态规划搜索还是明显好过过早剪枝的贪心启发式。

既然尽量搜完备更划算，真撞上 BI 工具自动生成的 80 张表甚至 4,000 张表连接怎么办？传统优化器常画一条死红线：12 张表以内跑精确动态规划 `DPHyp`，到 13 张表就切贪心。SIGMOD 2018 的 [《Adaptive Optimization of Very Large Join Queries》](https://db.in.tum.de/~radke/papers/hugejoins.pdf) 指出，真正决定搜索难度的不是表数，而是连接图的稠密度。一条首尾相连的 50 表链状图，连通子图（Connected Subgraphs）数量很少，精确搜索很快就能跑完；可一张两两相连的 16 表稠密团，状态数早就爆了。

于是 Umbra 把优化器做成盯紧“总等待时间 = 规划耗时 + 执行耗时”的分档器。规划前先估连通子图规模，简单图直接跑精确 `DPHyp`。中等图先用启发式排出一条线性表序，再只在这条序列的**连续子区间**上跑线性化动态规划（Linearized DP），把指数空间压成多项式级区间空间，同时留出局部纠错余地。超巨型图则进一步结合贪心与迭代动态规划，稳稳撑住超过 4,000 个关系的查询。

### 3.2 LinDP++ 语义守门与 Indexed Algebra 动态树索引（BTW 2019 & PVLDB 2023）

2018 年的线性化 DP 主要对付可以自由交换结合的内连接。可前面提过，子查询解关联吐出来的满地都是 `LEFT OUTER`、`SEMI` 和 `ANTI JOIN`，顺序换错了会直接算错空值和存在性语义。

BTW 2019 最佳论文 **[LinDP++](https://btw.informatik.uni-rostock.de/index.php/de/tagungsbaende/send/3-tagungsbaende/tagungsband.pdf)** 把外连接和半连接的保留侧约束编进了线性化区间枚举，保证先合法、再比价。它还打破了“永远禁止笛卡尔积（Cross Product）”的旧规矩。想象两张很小的维表 `u` 和 `w` 各自连着一张大事实表 `v`：虽然 `u` 和 `w` 之间没有连接条件，先算 `u × w` 合成复合键，反而能一次性滤掉 `v` 的绝大部分行。为防随意放开笛卡尔积引爆空间，`LinDP++` 只试探连接图上长度为 2 的二跳邻居 `(u, v, w)`，且要求严格满足基数不等式：

$$
|u \times w| < |u \bowtie v| \quad \text{且} \quad |u \times w| < |v \bowtie w|
$$

同时基数必须有可靠上界，才会补入这条人工笛卡尔边。论文里的示例靠这招把最优计划代价从 `1.84M` 降到了 `0.94M`。

百表查询配上上百条改写规则一起跑时，团队还揪出了优化器内部的一个隐蔽开销。这是 PVLDB 2023 的 **[Indexed Algebra](https://www.vldb.org/pvldb/vol16/p3018-fent.pdf)** 论文要解决的问题。规则每挪动一次算子，都要反复问三个问题：某个字段是下面哪个算子产出的？沿途被谁消费了？两个节点的最近公共祖先在哪儿？按传统做法，在每个节点上存整棵子树的自由变量集合，每次局部改动都一路往上刷新，在深链计划树上就退化成 `O(n^2)`。

要注意，论文名字里的 “Indexed” 和数据库的 B-Tree 索引没有关系。它是借用了算法里的动态树结构 **Link-Cut Tree（动态森林）**，直接给优化器内存里的代数计划树建了索引。树的切割、嫁接和路径列属性查询都降到了均摊 `O(log n)`，整棵树的优化维护从 `O(n^2)` 压回 `O(n log n)`。连常规的 TPC-H 和 TPC-DS，总编译优化耗时也跟着缩短了超 `1.8` 倍。

---

## 四、鲁棒连接执行：一手抓哈希表局部性，一手推迟笛卡尔展开

就算优化器很快挑出了一棵好树，真到运行期跑连接，还是有两颗地雷随时会响。一颗埋在单个 Hash Join 算子内部（键分布严重偏斜），另一颗埋在多表二元连接之间（多对多菱形膨胀）。2024 年的两篇论文刚好一边拆了一颗。

### 4.1 Unchained 哈希表：消除倾斜键的指针追逐税（DaMoN 2024）

写内存哈希连接时，工程上常在两种结构间犯难。开放寻址法（Open Addressing）在无重复的主外键 `1:n` 连接上紧凑又快，可 Build 侧一旦涌进大量相同键或哈希冲突，探测距离就会拉得很长。拉链法（Chaining）不怕重复键，但顺着链表跳指针会制造满屏随机 Cache Miss。

DaMoN 2024 的 **[Unchained Hash Table](https://db.in.tum.de/~birler/papers/hashtable.pdf)** 干脆去掉了指针链，换上一套紧凑的四步流水线：

1. **并行分区聚拢**：Build 阶段先用软件写合并缓冲区（Software Write-Combining Buffer）把元组按哈希前缀分桶归拢；
2. **连续邻接数组（Adjacency Array）**：落入同一槽位的匹配元组紧挨着排进连续内存数组，取代分散在堆里的链表节点；
3. **内嵌轻量级 Bloom Filter**：目录槽位里顺手压入标签位过滤器，绝大多数根本连不上的探测行在碰数据区前就被挡回；
4. **流水化预取探测**：同时挂起多个未决探测请求，利用现代 CPU 的内存级并行度（MLP，同时在途发多条访存请求）掩盖 DRAM 延迟。

这套结构把主外键快路径和重度倾斜的多对多路径揉在了一起。对比常规开放寻址哈希表，它平均提速约 2 倍；在高重复度的图分析连接上，差距拉到了最高约 20 倍。

### 4.2 Diamond Hardened Join：拆开 Lookup 与 Expand（PVLDB 2024）

可有些连接灾难，换再快的哈希表也救不了。设想在社交关系或商品标签上跑一条菱形（Diamond）或三角环路查询：`A` 连 `B`、`A` 连 `C`，最后 `B` 和 `C` 在下游汇合过滤。假设某个热点键在 `B` 里有 1,000 条匹配，在 `C` 里也有 1,000 条匹配，合拢核验后最终只活下来 2 条。按传统的二元连接（Binary Join）树，只要先连了高扇出分支，算子就会老老实实先把 `1,000 × 1,000 = 1,000,000` 行中间组合全物化出来，再交到下一步砍掉 99.999% 的废品。

PVLDB 2024 的 **[Diamond Hardened Joins](https://www.vldb.org/pvldb/vol17/p3215-birler.pdf)** 点出了病根：传统二元连接把两件性质相反的活死绑在了一起。一边是查表验证能不能连上（`Lookup`，只会收缩行数），另一边是把一对多匹配逐条复制吐出来（`Expand`，会成倍放大行数）。

```text
传统二元连接（过早耦合扩张）：
  Input ──→ BinaryJoin(同时查表 + 展开 100 万行中间元组) ──→ 下游连接过滤剩 2 行

Diamond Hardened Join（物理代数显式拆解）：
  Input ──→ Lookup(B) ──→ Lookup(C) ──→ 尽早做完半连接裁剪与预聚合 ──→ Expand / Expand3 按需展开存活行
```

要注意，它不是跑到中途发现行数爆炸才推倒重编，而是在物理代数层把一次连接拆成 `Lookup` 和 `Expand` 两个独立算子。优化器尽量把只做过滤定位的 `Lookup`、半连接裁剪和可提前聚合往前推，把引发数据膨胀的 `Expand` 压到流水线末尾。碰上三角闭合环路时，还用三路协同算子 `Expand3` 同时核验第三条边。这套拆解不需要推翻二元编译引擎去重写全套最坏情况最优连接（WCOJ，专为环路查询设计的多路连接算法）。在基数估计基准的恶劣菱形查询上，它依然拿到了最高约 **500 倍**加速，常规 TPC-H 与 JOB 上也几乎零回退。

---

## 五、关系模型的边界实验：数组、库内机器学习与流处理

存储、编译、优化和连接内核全部成型后，TUM 团队顺着往 SQL 之外试探：科学计算数组、库内机器学习（In-DB ML）和实时流处理。把这五篇探索论文连起来读，最有意思的不是“数据库无所不能”，而是团队用实测账单换来的清醒边界。

前三步走得很顺：

- **数组前端降级（EDBT 2022 [ArrayQL](https://db.in.tum.de/~schuele/data/arrayql.pdf)）**：不另起炉灶写数组引擎，而是把 `n` 维数组坐标和 `m` 个数值映射成 `n + m` 列的关系表。语义分析阶段直接把矩阵乘法等 9 类数组运算降级成标准 `Join + Projection + GroupBy`，顺手复用现成的优化器、MVCC 和代码生成器（过滤聚合很轻快，坐标平移和翻转仍需物化表函数买单）。
- **递归 SQL + 自动微分 + GPU 内核生成（DAPD 2022 [Recursive SQL and GPU-support](https://link.springer.com/article/10.1007/s10619-022-07417-7)）**：用递归 CTE 表承接模型参数迭代，新增 `derivation` 算子在代码生成期对 SQL Lambda 表达式做反向模式自动微分（Reverse-Mode AD）。再由充当流水线断点的梯度下降算子攒批物化，直接编译输出 NVPTX 代码丢给 GPU 执行，把数据清洗、训练和验证放进同一条查询。
- **编译器自动消冗余测试（DEEM 2022 [LLVM AD](https://db.in.tum.de/~schuele/data/forward.pdf)）**：对比前向自动微分（Forward AD，生成的导数冗余式更多）和反向自动微分时发现，只要在小规模静态计算图上标好指针无别名（`noalias`），LLVM 的公共子表达式消除（CSE）和死代码删除就能抹平大量冗余。两者最终生成的 PTX 核函数运行耗时相差无几，差距主要留在编译耗时和多输入单输出场景。

顺着这条路再往前一步，是不是连深度神经网络也能拆成关系元组来训练？2023–2024 年的 **[The Duck's Brain](https://arxiv.org/pdf/2312.17355)** 在 Umbra 和 DuckDB 里做了实测对照。他们分别用纯 SQL-92 坐标元组表示和原生数组（Array）类型跑神经网络训练与推理，拿 NumPy 当标尺。拉出来的内存账单差距非常扎眼：

- 在很小的 Iris 数据集上，关系元组路径每轮要吃 `10–20 MiB` 内存，数组路径只要 `1–1.6 MiB`；
- 换到稍大一点的 MNIST 手写数字数据集，把稠密权重矩阵拆成带坐标键的宽元组、挂进哈希表和分组状态后，关系路径的内存消耗涨到了约 **`25 GiB`**，保留连续张量布局的数组路径还不到 **`5 MiB`**，足足差出五千倍。哪怕换上 Umbra 原生数组，推理速度距离深度调优的 NumPy 矩阵库仍有约一个数量级差距。

几乎同一时期，CDMS@VLDB 2023 的 **[Relation-Based Streaming](https://ceur-ws.org/Vol-3462/CDMS7.pdf)** 把近期实时事件流封装成固定窗口的**环形缓冲关系（Ring-Buffered Relation）**。即席流表关联（Stream-Table Join）可以直接复用 Umbra 的编译执行器，省去跨系统倒腾历史维表的麻烦。但它只统一了近期窗口状态的可查询性，并没有补出分布式流引擎（如 Flink）里的全局 Checkpoint、Watermark 乱序水位线、端到端 Exactly-Once 和反压控制面。

这两次实测划出了一条清晰的架构界线：**逻辑接口的大一统（Logical Unification），不等于底层物理代数的大一统（Physical Unification）。**

![Umbra 统一编译内核：保留领域语义的多模态中间层与共享底座](/images/diagrams/db-umbra-unified-domain-ir.svg)

SQL 和关系模型是很好的声明式入口，但不能在优化器一开头就把稠密矩阵的维度步长（Shape/Stride）过早拍扁成一盘散沙般的 `(row_id, col_id, val)` 元组。共享编译和事务底座，同时尊重各负载原生的物理内存布局，才是库内多模计算的务实出路。

---

## 六、十九篇论文的全景总账与未竟问题

把这七年的 19 篇论文按“攻克了什么瓶颈 → 引出什么新问题”排进时间表，整条研究谱系的推进脉络就很清楚了：

| 年份 | 代表论文 | 攻克的核心系统瓶颈 | 自然引出的下一棒问题 |
| --- | --- | --- | --- |
| **2018** | Looking Glass / JOB | 用真实基数注入剥离 CE、成本与枚举器的误差责任 | 面对几十上百表连接图，完备搜索本身如何不超时？ |
| **2018** | Adaptive Very Large Join | 按连通子图复杂度从 `DPHyp` 平滑降级到线性化区间 DP | 外连接、半连接与受控笛卡尔积怎样保证语义合法？ |
| **2019** | LinDP++ | 在线性化 DP 中严守非内连接约束并安全引入二跳笛卡尔边 | 计划树与改写规则变庞大后，树属性分析本身变慢怎么办？ |
| **2019** | Making Compiling Engines Practical | 同一份 LLVM IR 先字节码解释再按进度热切 JIT | 解释器仍有开销，能不能亚毫秒级直接吐出原生机器码？ |
| **2020** | Umbra (CIDR) | 可变长页 + 64 位 `Swip` + 乐观锁 + German Strings 打通 SSD | 磁盘换页下如何跑高频 OLTP 多版本事务？编译能否更快？ |
| **2021** | Tidy Tuples & Flying Start | 三层代码生成 + 单遍原生后端把编译延迟压进毫秒内 | 机器码编好后撞上基数误判怎么改？换 ARM 芯片怎么移？ |
| **2022** | Memory-Optimized MVCC | 内存私有 Undo 链 + 页局部映射表兼顾换页与高吞吐事务 | 数据搬上云端对象存储后，冷热混合 HTAP 怎么存？ |
| **2022** | Dynamic Blocks | 编译期预埋多路机器码片段，运行期零重编拨动跳转指针 | 预埋分支仍受限于编译前能想到的有限候选集 |
| **2022** | ArrayQL | 数组语法降级为关系代数，验证编译器与事务层逻辑复用 | 关系坐标表示跑密集数值计算到底有多大物理代价？ |
| **2022** | Recursive SQL + GPU | 递归关系表 + 反向自动微分 + GPU NVPTX 核函数生成 | 自动微分吐出的大量冗余算式该由哪一层负责化简？ |
| **2022** | LLVM AD | 靠 `noalias` 别名标注借力 LLVM 消除前/反向微分冗余计算 | 真正的大规模张量运算靠标量编译器优化够用吗？ |
| **2023** | Indexed Algebra | 用 Link-Cut 动态树索引把计划树列传播从 `O(n^2)` 降到 `O(n log n)` | 静态代数维护快了，如何与运行期实测反馈闭环联动？ |
| **2023** | AnyBlob | `io_uring` 异步下载器解决客户端 CPU 先于云存储带宽饱和 | 只有高吞吐冷读还不够，在线热更新与日志如何协同？ |
| **2023** | FireARM (RISC) | 实证 `Umbra IR` 上层复用、仅替换薄后端即可迁往 AArch64 | 多指令集自研后端与通用编译器的长期维护边界在哪？ |
| **2023** | Relation-Based Streaming | 环形缓冲关系表让即席流表关联直接复用编译型执行内核 | 缺少分布式流处理的容错快照、乱序水位线与增量代数 |
| **2023/24** | The Duck's Brain | 实测揭露纯关系元组跑神经网络导致数千倍内存膨胀 | 多物理代数（关系/张量/流）如何共享同一个优化搜索器？ |
| **2024** | Unchained Hash Table | 分区邻接数组 + 内嵌 Bloom Filter + 流水探测免疫键值偏斜 | 单算子不退化了，多表菱形连接过早吐出天量中间行咋办？ |
| **2024** | Diamond Hardened Join | 拆开收缩型 `Lookup` 与膨胀型 `Expand`（含 `Expand3`）推迟展开 | 如何与运行期基数反馈及更多最坏情况最优算法深度融合？ |
| **2024** | Colibri | 热未压缩 PAX 页 + 冷压缩列文件 + 日志服务构成云端 HTAP | 跨可用区多写节点扩展、多租户隔离与云账单治理如何演进？ |

回头看这张表，Umbra 留给系统工程最有价值的启发，不是某一个哈希函数或位操作技巧，而是盯着性能悬崖做局部化拆解的习惯。不管是 `Swip` 里的最低标记位、页局部版本映射表、`German Strings` 的 4 字节前缀，还是 `Dynamic Blocks` 的间接跳转，都在做同一件事。让最常见的快路径只看手边几个字节就能拍板通过，把昂贵的全局协调、磁盘 I/O、LLVM 重度优化和笛卡尔展开都关进少见的慢路径里。

当然，这批论文是一系列各自验证的学术原型，而不是单一商业发行版的完整承诺。沿着这条线往下，依然留着五个很值得继续追的问题：

- 单次执行里 `Dynamic Blocks` 测出的选择率，如何沉淀成跨查询的统计和计划缓存闭环？
- 关系元组、稠密张量与流窗口三套异构物理代数，如何在同一个 Cascades Memo 里公平比价？
- `Colibri` 的云端冷热引擎，如何扩展到多写节点弹性部署？
- `Unchained`、`Lookup/Expand` 与因子化执行，怎样由优化器自动编排组合？
- 环形缓冲流关系，又该如何补齐增量视图维护（IVM）和精确一次语义？

这五个追问，差不多正好指着下一代数据库内核正在攻关的方向。

---

## 参考文献与谱系校准说明

> **文献核验与常见误读校准说明**：本文依据慕尼黑工业大学数据库组公开发表的 19 篇一手论文原文与实验章节整理（对照站内 [2026 数据库内核研究进展]({{< relref "2026-09-19-database-research-frontiers.md" >}}) 与 [经典数据库论文精读笔记]({{< relref "2026-08-23-database-paper-reading-notes.md" >}})）。阅读二手综述时需留意几处高频概念错位：其一，`Flying Start` 出自 2021 年 VLDBJ 论文，2019 年 TKDE 论文采用的是 LLVM IR 字节码解释过渡；其二，`Indexed Algebra` 是用 Link-Cut Tree 加速优化器内存计划树的路径属性分析，与数据库 B-Tree 物理索引无关；其三，`Unchained` 哈希表并非带标签的开放寻址法，而是分区构建加连续邻接数组；其四，`Diamond Hardened Join` 靠物理代数拆解 `Lookup` 与 `Expand` 在优化期推迟膨胀，并非运行中途推翻重编计划；其五，部分二手资料提及的所谓 CIDR 2023 *"Instead of Rewriting Everything: A Case for Compiler-Driven Database Engines"* 在 CIDR 官方论文集与作者主页均无此文，探讨编译引擎跨架构移植的一手文献实为 PVLDB 2023 的 *Bringing Compiling Databases to RISC Architectures*。

### 一、存储引擎、事务与云端 HTAP

1. Thomas Neumann, Michael J. Freitag, *Umbra: A Disk-Based System with In-Memory Performance*, [CIDR 2020](https://cidrdb.org/cidr2020/papers/p29-neumann-cidr20.pdf).
2. Michael J. Freitag et al., *Memory-Optimized Multi-Version Concurrency Control for Disk-Based Database Systems*, [PVLDB 15(11), 2022](https://www.vldb.org/pvldb/vol15/p2797-freitag.pdf).
3. Dominik Durner, Viktor Leis, Thomas Neumann, *Exploiting Cloud Object Storage for High-Performance Analytics (AnyBlob)*, [PVLDB 16(11), 2023](https://www.vldb.org/pvldb/vol16/p2769-durner.pdf).
4. Tobias Schmidt, Dominik Durner, Viktor Leis, Thomas Neumann, *Two Birds With One Stone: Designing a Hybrid Cloud Storage Engine for HTAP (Colibri)*, [PVLDB 17(11), 2024](https://www.vldb.org/pvldb/vol17/p3290-schmidt.pdf).

### 二、自适应查询编译与跨架构代码生成

5. André Kohn, Viktor Leis, Thomas Neumann, *Making Compiling Query Engines Practical*, [IEEE TKDE 2019](https://db.in.tum.de/~leis/papers/adaptiveexecution.pdf).
6. Timo Kersten, Viktor Leis, Thomas Neumann, *Tidy Tuples and Flying Start: Fast Compilation and Fast Execution of Relational Queries in Umbra*, [VLDB Journal 2021](https://link.springer.com/content/pdf/10.1007/s00778-020-00643-4.pdf).
7. Tobias Schmidt et al., *Efficiently Compiling Dynamic Code for Adaptive Query Processing (Dynamic Blocks)*, [ADMS @ VLDB 2022](https://db.in.tum.de/people/sites/schmidt/papers/dynamic-blocks.pdf).
8. Philipp Gruber et al., *Bringing Compiling Databases to RISC Architectures (FireARM)*, [PVLDB 16(4), 2023](https://db.in.tum.de/people/sites/gruber/p791-gruber.pdf).

### 三、查询优化器与鲁棒连接执行

9. Viktor Leis et al., *Query Optimization Through the Looking Glass, and What We Found Running the Join Order Benchmark*, [VLDB Journal 2018](https://db.in.tum.de/~leis/papers/lookingglass.pdf).
10. Bernhard Radke, Thomas Neumann, *Adaptive Optimization of Very Large Join Queries*, [SIGMOD 2018](https://db.in.tum.de/~radke/papers/hugejoins.pdf).
11. Bernhard Radke, Thomas Neumann, *LinDP++: Generalizing Linearized DP to Crossproducts and Non-Inner Joins*, [BTW 2019](https://btw.informatik.uni-rostock.de/index.php/de/tagungsbaende/send/3-tagungsbaende/tagungsband.pdf).
12. Philipp Fent, Thomas Neumann, *Asymptotically Better Query Optimization Using Indexed Algebra*, [PVLDB 16(11), 2023](https://www.vldb.org/pvldb/vol16/p3018-fent.pdf).
13. Altan Birler, Thomas Neumann, Viktor Leis, *Simple, Efficient and Robust Hash Tables for Join Processing (Unchained)*, [DaMoN 2024](https://db.in.tum.de/~birler/papers/hashtable.pdf).
14. Altan Birler, Alfons Kemper, Thomas Neumann, *Robust Join Processing with Diamond Hardened Joins*, [PVLDB 17(11), 2024](https://www.vldb.org/pvldb/vol17/p3215-birler.pdf).

### 四、多维数组、库内机器学习与流处理扩展

15. Maximilian E. Schüle et al., *ArrayQL Integration into Code-Generating Database Systems*, [EDBT 2022](https://db.in.tum.de/~schuele/data/arrayql.pdf).
16. Maximilian E. Schüle et al., *Recursive SQL and GPU-support for In-Database Machine Learning*, [Distributed and Parallel Databases 2022](https://link.springer.com/article/10.1007/s10619-022-07417-7).
17. Maximilian E. Schüle et al., *LLVM Code Optimisation for Automatic Differentiation*, [DEEM @ SIGMOD 2022](https://db.in.tum.de/~schuele/data/forward.pdf).
18. Maximilian E. Schüle et al., *Relation-Based In-Database Stream Processing*, [CDMS @ VLDB 2023](https://ceur-ws.org/Vol-3462/CDMS7.pdf).
19. Maximilian E. Schüle et al., *The Duck's Brain: Training and Inference of Neural Networks in Modern Database Engines*, [arXiv:2312.17355 / Datenbank-Spektrum 2024](https://arxiv.org/pdf/2312.17355).
