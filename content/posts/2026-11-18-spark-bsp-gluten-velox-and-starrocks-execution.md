---
title: "从 BSP 到 MPP 与列式卸载：Spark、Gluten/Velox 与 StarRocks 的内核权衡"
slug: "spark-bsp-gluten-velox-and-starrocks-execution"
date: 2026-11-18T10:30:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - 分布式系统
tags:
  - Apache Spark
  - Velox
  - Apache Gluten
  - StarRocks
  - 向量化执行
  - 查询优化器
description: "从跨 Shuffle 的 LIMIT 短路实验与超长 ETL 容错边界出发，拆解 Spark BSP 与 StarRocks MPP Pipeline 的调度分野，深入剖析 UnsafeShuffleWriter 重定位、FetchFailed 与 INDETERMINATE 静默错数陷阱、LLC/TLB/L1i 缓存缺失、Substrait 列式卸载、Runtime Filter 阶段代价，以及纯列式矢量化在 BSP 模型下的真实物理边界。"
draft: false
toc: true
math: true
---

假设手头有两张百亿行的事实表 `big_a` 和 `big_b`，在禁用广播连接的前提下提交这样一条 SQL：

```sql
SELECT /*+ SHUFFLE_JOIN(a, b) */ a.id, b.val
FROM big_a a
JOIN big_b b ON a.id = b.id
LIMIT 10;
```

把同一条查询分别交给 StarRocks 和 Apache Spark，两边跑出来的轨迹几乎完全相反。

在 StarRocks 里，查询一启动，所有负责扫描和连接的执行分片（`PlanFragment`）就在全集群同时就位，彼此连好内存网络通道。上游 `ScanNode` 刚读出前几千行推入 `ExchangeSink`，下游 `HashJoin` 很快就能凑齐 10 条匹配记录送往根节点。协调器（Coordinator）拿到这 10 行后立刻向全集群广播 `Cancel` 信号，整条百亿行大表查询在几十毫秒内就能收工。

换成原生 Spark，情况就大不一样了。上游两个扫描阶段（`ShuffleMapStage`）压根不知道下游凑够 10 条就会停，引擎只能老老实实把两张百亿大表全量扫完、切分、排序，写满本地磁盘上的 Shuffle 文件。等这道全局同步屏障跨过去，下游的 `Reduce Stage` 才会拉起来，从堆积如山的中间文件里取走前 10 行。

反过来换个场景，结论又会掉个头。假设集群缩减到只有 100 个 CPU 核，却要硬啃一条持续 4 小时、洗牌 50 TB 数据的超宽 ETL 作业，偏偏跑到第 99 分钟时有一台机器掉了网线。全内存流水的 MPP 引擎因为中间状态早已流过管道、没留下可重放的落盘记录，只能整条 SQL 报错重头再来。而 Spark 把作业切成了 50,000 个小分片轮流调度，此时只需回头重算丢失的那几十个分片，稳稳跑完全程。

这两个极端场景，正好划出了两种调度模型的底层分野：一边是 **BSP（Bulk Synchronous Parallel，批量同步并行）**，另一边是 **MPP（Massively Parallel Processing，大规模并行处理）**。前者像接力赛配驿站存包，靠阶段间的磁盘屏障换取分时复用（Time-sharing）和局部容错。后者像全自动工厂流水线，靠全员同时在线（Gang Scheduling）和端到端内存反压（Backpressure）去博取低延迟与高吞吐。

近几年，湖仓一体架构把这两条路线撞到了一起。Spark 社区借助 Apache Gluten 接上 Meta Velox，把每个 Stage 内部改造成了微缩版 C++ 列式流水线。StarRocks 等 MPP 引擎也在陆续补齐算子级落盘（Spill）与存算分离容错。顺着数据在内存、缓存、磁盘与网络里的真实流动路径，把这三套内核放在一起对照，平时看似孤立的调优经验与线上事故，其实都能串成一条线。

![Spark BSP、Gluten/Velox 列式卸载与 StarRocks MPP 流水线执行架构对比](/images/diagrams/db-bsp-mpp-gluten-starrocks-arch.svg)

---

## 一、BSP 屏障背后的精密账本：Shuffle 写入器与 `INDETERMINATE` 容错深坑

既然 BSP 必须在宽依赖边界切断流水线并把数据落盘，Shuffle 自然成了 Spark 内核打磨最深、也最容易藏住隐患的地方。

### 1.1 为什么 Spark SQL 永远不走 Shuffle 层的 `mapSideCombine`？

翻开 `SortShuffleManager` 源码，能看到三条写入分支：`BypassMergeSortShuffleWriter`、`UnsafeShuffleWriter`（Tungsten 指针排序）以及兜底的 `SortShuffleWriter`。很多教材会写“需要 Map 端预聚合时走第三种 `SortShuffleWriter`”。可真去抓任意一条 Spark SQL 的物理计划，哪怕是最标准的 `SELECT k, SUM(v) FROM t GROUP BY k`，都会发现底层 `ShuffleDependency.mapSideCombine` 永远是 `false`。

背后其实是 RDD 时代与 SQL 时代的职责切分。早期的 `rdd.reduceByKey` 没有独立的聚合算子，只能把“先在本地预聚合再发数据”的逻辑塞进 Shuffle 框架。这样一来，`ExternalSorter` 被迫用堆内 Java 对象哈希表（`PartitionedAppendOnlyMap`）边收数据边合并，跑得慢，GC 压力也重。到了 Spark SQL，Catalyst 优化器直接把 `GROUP BY` 拆成算子层的两步：

```text
Scan -> HashAggregateExec(partial_sum) -> ShuffleExchangeExec -> HashAggregateExec(final_sum)
```

这样一来，Map 端的局部预聚合在进 Shuffle 之前就做完了。`HashAggregateExec` 用堆外紧凑哈希表 `BytesToBytesMap` 配合代码生成把聚合压得很薄，等数据流进 `ShuffleExchangeExec`，Shuffle 层只管老老实实按分区搬运 `UnsafeRow` 字节块。整个 Spark SQL 体系里，对象级的 `SortShuffleWriter` 实际上已经被架空，真正的较量只发生在 `BypassMergeSort`（默认分区数 \(\le 200\)）与 `UnsafeShuffleWriter`（分区数 \(> 200\)）之间。

### 1.2 “可重定位序列化对象”契约：为什么 `Unsafe` 比 `Bypass` 稳得多

想启用 `UnsafeShuffleWriter`，序列化器必须满足一个听起来颇为拗口的条件：`supportsRelocationOfSerializedObjects == true`（支持重定位序列化对象）。初看容易纳闷：序列化完不就是一串 `byte[]` 吗，剪下来换个位置贴上去还会坏掉？

拿 Java 原生的 `ObjectOutputStream`（`JavaSerializer`）走一遍两条记录的写出，问题就显出来了。假设一个 Map 任务先后收到两条记录：第 1 条去分区 1（`Person("Hangzhou")`），第 2 条去分区 0（`Person("Shanghai")`）。为了省空间，`ObjectOutputStream` 会在字节流开头写上魔数 `0xACED0005`，同时在内部维护一张跨对象的引用句柄表（Wire Handle Table），避免把同一个类的定义重复写两遍：

```text
[StreamHeader: 0xACED0005]
├── 记录 1 (Partition 1): [完整写入 Person 类结构元数据 ClassDesc，分配句柄 #1] + ["Hangzhou"]
└── 记录 2 (Partition 0): [仅写 5 字节反向引用标记: TC_REFERENCE #1] + ["Shanghai"]
```

如果排序器按分区号重排，把属于分区 0 的“记录 2”原始字节切片直接挪到前面、单独发给下游 Reducer，麻烦就来了。Reducer 一上来读到的就是无头无尾的 `TC_REFERENCE #1`，而 `#1` 对应的类定义还留在分区 1 的字节流里，当场就会抛出 `StreamCorruptedException`。反观 Spark SQL 的 `UnsafeRowSerializer`，每条记录都是 `[4B 长度 + Null 位图 + 8B 定长槽位区 + 变长数据区]` 的 100% 自包含字节块，不依赖任何上下文状态。`KryoSerializer` 默认每次写完都会自动 `reset()` 清空引用表，因此同样满足这份自包含契约。

只要字节块允许自由剪贴，`UnsafeShuffleWriter` 在生产常见的大分区场景（如 `partitions = 4000`）下就能拉出四项实打实的物理优势：

1. **压住并发文件句柄与压缩缓冲区膨胀**：`Bypass` 会给每个分区同时打开一个临时文件。如果单个 Executor 并发跑 32 个 Task、分区数为 4,000，单机同时打开的文件描述符就会达到 \(32 \times 4000 = 128,000\) 个。更要命的是，每个文件流外层套着的 LZ4/ZSTD 压缩器各自占用 `64–256 KB` 滑窗缓冲，光空缓冲区就能吃掉超过 `12 GB` 不受控内存。而 `UnsafeShuffleWriter` 无论下游是 201 个还是 100 万个分区，同一时刻最多只写 1 个 Spill 文件，仅持有一份压缩流。
2. **内存充足时少写整整一遍磁盘**：`Bypass` 哪怕只处理 `10 MB` 数据、机器空着 `50 GB` 内存，也会机械地先写进 \(P\) 个临时小文件（第一次落盘），最后再全部读出来拼接成最终 `.data` 文件（第二次落盘）。`UnsafeShuffleWriter` 只要数据装得进 `TaskMemoryManager` 分配的内存页，全程零临时文件（Zero-Spill），在内存排完指针后一次性顺序写出最终文件，省掉一半磁盘写入和数千次 VFS 元数据系统调用。
3. **小块随机碎写变连续大块顺序写**：消除了几十个线程同时向几万个文件每次刷几十 KB 带来的磁盘磁头抖动与 SSD FTL 写放大。
4. **\(O(N)\) 基数排序让排序开销很轻**：`ShuffleInMemorySorter` 排的不是整条行内容，而是每条记录仅占 8 字节的紧凑长整型指针（`[24-bit partitionId | 13-bit pageNumber | 27-bit offset]`）。底层针对 24 位分区号手写了 LSD Radix Sort（最低位优先基数排序），顺序扫描连续 `long[]` 数组，L1/L2 Cache 命中率很高，排一千万条记录只需要几十毫秒。

### 1.3 `FetchFailed` 状态机与 `INDETERMINATE` 静默丢数悬案

Shuffle 文件写完后，下游 Reduce Task 会通过 `ShuffleBlockFetcherIterator` 去拉取数据块。一旦拉取失败，Executor 会抛出携带坏节点坐标的 `FetchFailedException`。它和普通代码报错的处理完全不同：`TaskSetManager` 不会把它算作 Task 重试 4 次就挂掉的常规失败，而是立刻将当前 `TaskSet` 标为僵尸态（`isZombie = true`），把现场移交给 Driver 端的 `DAGScheduler.handleTaskCompletion`。Driver 会先去 `MapOutputTrackerMaster` 注销坏节点上的失效输出；如果整台机器失联，则连带注销该 Host 上的全部历史输出。接着它刻意等一个 `200 ms` 窗口，把同一波宕机触发的几百次异常并作一笔，再调用 `resubmitFailedStages` 只补跑父 Stage 缺失的那几个分片。

这套局部补跑机制看起来滴水不漏，却在社区引发过著名的静默错数事故（SPARK-23207 / SPARK-23243 / SPARK-25341）。想看明白根因，只需推演一条非常常见的三阶段流水线：`Stage 0 -> Shuffle -> Stage 1 (执行 df.repartition(2)) -> Stage 2`。

Spark 给每个 RDD 定义了三种确定性级别。`DETERMINATE` 表示重算后的内容和行顺序完全一致。`UNORDERED` 表示重算后的元素集合不变，但行到达顺序可能打乱，所有跨网络拉取多节点数据块的 `ShuffledRDD` 天然属于这一类。最危险的是 `INDETERMINATE`，重算后连落入某个分区的元素集合本身都可能改变。当 `Stage 1` 异步拉取 `Stage 0` 的网络包时，输入顺序本来就是 `UNORDERED`。偏偏它紧接着执行无参 `repartition(2)`，底层用的是按到达先后轮流发牌的 `RoundRobinPartitioning`。无序的输入撞上依赖位置顺序的轮询发牌，输出立刻就裂变成了 `INDETERMINATE`。

顺着这个状态往下推演，局部重算会酿出很隐蔽的错数：

1. `Stage 1` 的 `Task 1.0` 第一次执行时，网络包到达顺序是 `[A, B]`，轮询发牌把 `A` 分进分区 0，`B` 分进分区 1。
2. 进入 `Stage 2`：读分区 0 的 `Reduce 2.0` 跑得很快，顺利拿走 `A` 并落盘结束；此时 `Task 1.0` 所在机器掉线，读分区 1 的 `Reduce 2.1` 撞上 `FetchFailed`。
3. 如果 `DAGScheduler` 只回头补跑丢失的 `Task 1.0 (Attempt 1)`，这次网络到达顺序变成了 `[B, A]`，轮询发牌随之反转：`B` 进了分区 0，`A` 进了分区 1。
4. 随后补跑的 `Reduce 2.1` 去分区 1 读走了 `A`。最终结果里，`Reduce 2.0` 和 `Reduce 2.1` 各自输出了一份 `A`，而 `B` 凭空消失，整条作业却依然绿灯显示 `SUCCEEDED`。

为了堵住这个正确性漏洞，现代 Spark 内核立下了非常严格的规矩。只要失效的父 `ShuffleMapStage` 被判定为 `INDETERMINATE`，不仅父 Stage 所有分片必须全量作废重算，下游已经跑完 9,999 个任务的活跃子 Stage 也必须全部回滚重来。如果下游已经是正在往 HDFS 或对象存储提交文件的最终 `ResultStage`，且部分任务已经落盘，外部副作用没法撤回，`DAGScheduler` 只能当场调用 `abortStage` 杀死整条作业。Spark 3.4+ 虽然对确定性数据源上的 `RoundRobin` 增加了局部排序兜底，但只要链路里混入 `rand()`、UUID 或非确定性 UDF，这道限制依然随时生效。这也解释了为什么大规模集群引入远程 Shuffle 服务（如具备主从双副本和 `Revive` 机制的 Apache Celeborn）后，能消除大量整夜重算的事故。只要把节点故障拦截在存储层、不让 `FetchFailed` 冒到调度器，整条回滚链就根本不会被触发。

---

## 二、跨越硬件缓存墙：Tungsten 编译执行与列式向量化的正面交锋

理清了跨节点的 Stage 调度，再把镜头拉近到单个 CPU 核心内部。Spark 2.x 引入堆外 `UnsafeRow` 和全阶段代码生成（Whole-Stage CodeGen）之后，已经拿掉了传统火山模型逐行 `Iterator.next()` 的虚函数跳转和 JVM 对象头开销。既然如此，为什么换上 Gluten + Velox 或者切到 StarRocks，纯 CPU 算子还是经常能跑出 2 到 5 倍的提速？

答案不在语法层，而在现代处理器的多级缓存和乱序执行窗口里。

### 2.1 数据库内核视角下的六类硬件缓存缺失（Cache Miss）

用 `perf stat` 剖析一条慢查询时，笼统地说“Cache 不友好”没法指导改代码。做内核研发时，通常会把缓存缺失按物理成因拆成经典的 **4Cs 模型**，再加上指令缓存和页表缓存两类特殊缺失：

| 缺失类别 | 物理成因 | 计算引擎典型触发点与内核解法 |
| :--- | :--- | :--- |
| **强制缺失（Compulsory / Cold Miss）** | 某个 `64B` Cache Line 首次被加载进缓存 | 顺序扫描冷列页；依靠连续内存布局（`FlatVector`）唤醒硬件流式预取器即可克制 |
| **容量缺失（Capacity Miss）** | 活跃工作集超出各级缓存物理容量（L1d 约 `32–48KB`，L2 约 `0.5–2MB`，共享 L3/LLC 约数十 MB） | 百 MB 至数 GB 级大表 `HashJoin` 探测；靠 Radix 分区切小块、Runtime Filter 削减构建侧、紧凑行容器压缩体积 |
| **冲突缺失（Conflict Miss）** | 组相联映射（Set-Associative）下，相隔 `2` 的幂次跨度的地址反复映射到同一组互相驱逐 | 列存数组按固定 `4096B` 对齐步长跨列跳跃读取；通过槽位 Padding 或错开哈希桶对齐规避 |
| **一致性缺失（Coherency Miss / 伪共享）** | 多核并发修改同一 `64B` 缓存行内的不同变量，MESI 协议频繁使对端核心缓存行失效 | 多线程共享统计计数器或相邻状态槽；采用线程局部预聚合，共享原子变量强制 `alignas(64)` 独占缓存行 |
| **指令缓存缺失（L1i Cache Miss）** | 机器码体积撑爆仅 `32–64KB` 的一级指令缓存，导致 CPU 前端取指停顿 | Whole-Stage CodeGen 融合超大宽表生成巨型函数；需拆分算子边界或改用向量化紧凑算子循环 |
| **页表缓存缺失（dTLB Miss）** | 大内存随机跳转超出默认 `4KB` 页的 TLB 覆盖半径，触发昂贵的多级页表遍历（Page Walk） | 数十 GB 哈希表随机探测；在内存池上启用 `2MB` **HugePages**（如 `madvise(MADV_HUGEPAGE)`） |

在这六类缺失里，决定大表关联生死的是 **LLC Cache Miss**（末级缓存缺失，通常也就是 L3 Miss）。CPU 访问 L1 大约只要 `~1 ns`，L2 约 `~4 ns`，L3/LLC 约 `~15 ns`。一旦三层全部未命中，就必须跨内存控制器去读主存 DRAM，延迟一下拉高到 `70–100+ ns`，相当于干等 200 到 300 多个时钟周期。

### 2.2 为什么 `UnsafeRow` + CodeGen 扛不住 LLC Miss 与宽表退化？

Spark 的 Whole-Stage CodeGen 把一串窄依赖算子揉成一个大 `for` 循环，逐行把字段装在寄存器里往下传。这套写法跑简单过滤加窄表聚合很利索，可一旦碰上大哈希表和几百列宽表，就会撞上三处物理短板：

1. **内存级并行度（MLP）吃不满，DRAM 延迟无处可藏**：现代 CPU 的内存控制器允许同时在途挂起多条主存读请求，这叫内存级并行度（MLP）。但在逐行流水线里，当前行走到 `HashJoin` 去探测大哈希表、触发一次 LLC Miss 时，后面所有算子都卡着等这一行的结果，CPU 乱序执行窗口很快被堵满，原地停顿 200 多个周期。Velox 和 StarRocks 按 `1,024–4,096` 行为一批处理，探测前先扫一遍数组，批量发出几十条 `__builtin_prefetch` 软件预取指令。多笔 DRAM 请求并发在途，两百多个周期的等待就被重叠藏起来了。
2. **8 字节槽位浪费与 SIMD 难以施展**：`UnsafeRow` 规定所有定长列一律占满 8 字节槽位，哪怕只是 `boolean`、`int8` 或 `int32`，有效内存带宽先白白丢掉一半。更麻烦的是，同一行的不同列交错排在一起（AoS 布局），即便 HotSpot 带有 SuperWord 自动向量化，也几乎生成不了 AVX2/AVX-512 单指令多数据流代码。列式引擎把同一列的 `int32` 紧挨着排在连续内存里，一条 `512-bit` 指令就能同时算完 16 行的过滤或哈希，还能直接在字典编码（`DictionaryVector`）和常量向量上跳过解压直接求值。
3. **Janino `64KB` 字节码天花板与 JIT 退化**：碰上几百列的大宽表或几十层 `CASE WHEN`，CodeGen 拼出来的单个 Java 方法很容易顶穿 HotSpot C2 编译器的编译上限（`HugeMethodLimit = 8000B`）。一旦退化回字节码解释执行，或者逼近 JVM `64KB` 方法长度硬限制被迫切碎，吞吐就会直接掉下去一个数量级，同时伴随严重的 `L1i` 指令缓存抖动。

### 2.3 Gluten + Velox 的卸载闭环：Substrait、统一内存桥与语义鸿沟

如果既想保住 Spark BSP 的容错壳，又想换掉底层的 JVM 计算核，Apache Gluten 给出的路线是把算子卸载到 C++。它从 Spark 的 `ColumnarRule` 物理计划扩展点切入，先逐个校验算子、数据类型、函数签名和配置模式，把能连续卸载的最大子树翻译成跨语言标准中间表示 **Substrait Protobuf**。接着通过 JNI 下发到 C++ 侧，组装成 `velox::core::PlanNode` 管道，交给 `velox::exec::Driver` 执行。

这种“JVM 壳套 C++ 核”的混血架构，要在生产站稳，必须跨过三道边界关：

- **用统一内存仲裁替代静态切分**：如果简单把内存一分为二，一半给 JVM、一半给 C++，线上很快就会出现一边闲着、另一边 OOM 的窘境。Gluten 通过 `ReservationListener` 把 Velox 的 `MemoryPool` 桥接到 Spark 的 `TaskMemoryManager`，按 `8MB` 等步长向堆外执行内存池动态申领。配额见底时，回调会唤醒 Velox 的 `SharedArbitrator`，让同节点上的 `HashBuild`、`OrderBy`、`Aggregation` 等算子把状态溢写（Spill）到磁盘，把两个运行时的水位合到同一本账上算。
- **严防碎片化回退（Fallback）带来的转置税**：假设一条十算子流水线中间夹了一个不支持的 Hive UDF 或冷门窗口函数，整段 C++ 管道就会被拦腰截断，被迫塞进 `VeloxColumnarToRowExec` 和 `RowToColumnarExec`。几千万行数据在列存向量和 `UnsafeRow` 之间反复做矩阵转置、重算 Null 位图、跨 JNI 拷贝，消耗的时间常常比两侧加速省下来的还要多。
- **填平非标准 SQL 的历史语义鸿沟**：Velox 源自遵循严格 ANSI SQL 的 Meta Presto，Spark SQL 则背着不少宽松语义包袱。比如非 ANSI 模式下，Spark 规定 `1 / 0 = NULL`、`CAST('abc' AS INT) = NULL`，Presto 默认直接抛异常。更棘手的是浮点数语义：Spark 偏离 IEEE 754 标准，规定 `NaN == NaN` 为真且 `NaN > Double.PositiveInfinity`。这导致 C++ 侧底层的 SIMD 浮点比较指令和哈希分桶逻辑不能直接套用，必须在 Velox 里专门维护一套对齐 Spark 行为的函数注册表与特殊分支补丁。

---

## 三、优化器视野与运行时过滤：多跑两个 Stage 与“顺手捎带”的代差

换掉单机执行核，只能把单核指令效率拉平。等查询复杂到 TPC-DS 那样十几张表的星型或雪花关联，Spark Catalyst 和 StarRocks Cascades CBO 在全局规划与运行时反馈上的代差就会露出来。

Spark Catalyst 的核心是一套按批次顺序跑的规则重写引擎（Rule-based Batches）。逻辑优化阶段能做谓词下推、列裁剪，后面也配了基于动态规划的 `CostBasedJoinReorder`。但后者强依赖外部手动跑 `ANALYZE TABLE` 收集统计信息，而且规则改写（RBO）和代价择优（CBO）彼此割裂，很难在同一个搜索空间里同时权衡“提前部分聚合、交换 Join 顺序、还是直接命中异步物化视图”。

StarRocks 走的则是经典的 **Cascades / Memo** 全功能 CBO 路线。所谓 Memo，本质上是把语义等价的子计划收进同一个等价组（`Group` 与 `GroupExpression`），不用把相同的子树反复展开。借助自动采集的多桶直方图（Histogram）和多列联合基数估算，它能在同一次自顶向下搜索里统一敲定最优连接树形与 SPJG 透明物化视图改写。数据分布策略也会一并纳入权衡，包括 Colocate 无网络本地连接、只移动右表的 Bucket Shuffle、Broadcast 或全局 Shuffle。

这两套架构的差别，看 **Runtime Filter（运行时动态过滤）** 的底层实现最直观。Runtime Filter 的想法本身很朴素：做大表关联小表时，先把小表里实际出现的连接键压成一张轻巧的过滤器，提前交给大表扫描端，把肯定连不上的行在读盘阶段就筛掉。

很多人知道 Spark 3.3+（一路演进到 Spark 3.5 / 4.0）也支持了基于布隆过滤器的 `InjectRuntimeFilter`（注入 `BloomFilterMightContain`），便以为它和 StarRocks 干的是同一件事。可只要拆开物理执行图数一数多出来几个 Stage，就能看清 BSP 屏障有多沉重。

在 StarRocks 的 MPP 管道里，生成和投递 Runtime Filter 不需要增加任何额外 Stage，也不会重扫小表。主查询里唯一的 `HashJoinBuild` 算子，在消费右表构建内存哈希表的同一个循环里，顺手就把连接键塞进了 `In-Filter`、`MinMax` 或 `BloomFilter`，毫秒级异步发给同机左表扫描算子，或经协调器合并后广播给远端 `ScanNode`。左表 `ScanNode` 不光能拿它直接裁剪底层分片索引、ZoneMap 和延迟物化字典页，还带了一套自适应等待超时机制：右表建得快就稍等几十毫秒吃满过滤红利，建得慢就直接放行先扫，绝不死等。

放到 Spark 的 BSP 模型里，算子之间没有点对点内存通道，Driver 也伸不进 Executor 的内存去捞刚建好的哈希表。为了凑出这张全局布隆过滤器，`InjectRuntimeFilter` 只能在大表扫描上方硬塞进一棵完整的聚合标量子查询（`ScalarSubquery` → `SubqueryExec`）：

```text
SubqueryExec (将最终合并出的唯一 byte[] 拉回 Driver 再下发给大表任务)
 └─ ObjectHashAggregateExec (Final Merge：单点合并所有局部过滤器)
     └─ ShuffleExchangeExec (SinglePartition！强行把所有分区汇集到 1 个 Task)
         └─ ObjectHashAggregateExec (Partial Update：各分区构造局部 BloomFilter)
             └─ ReusedExchangeExec (若未命中 Exchange 复用，则直接把构建侧小表重扫一遍)
```

这笔调度账算下来并不便宜。如果构建侧在主查询里恰好有可复用的 `ShuffleExchange`，命中 `ReuseExchange` 后仍要多跑 1 个 `SinglePartition` 汇总 Stage。如果构建侧原本只是简单的 `Scan -> Filter`，没法复用交换节点，就得多跑整整 2 个 Stage，还得把小表重新扫一遍。更关键的是，`SubqueryExec` 是一道硬阻塞屏障：必须等这 1 到 2 个额外 Stage 全部跑完、把字节数组传回 Driver，大表扫描的 Stage 才允许启动。而且过滤主要停留在扫描上方的 `FilterExec` 行级筛查（用来削减大表后续的 Shuffle 体积），很难深入存储格式内部裁剪数据页。正因为链路太重，Spark 默认把构建侧阈值死死卡在 `10MB`（`creationSideThreshold`）以内；一旦统计信息失真导致误注入，多出来的 Stage 调度延迟反而会把整条查询拖慢。

---

## 四、反常识追问：纯列式矢量化在 BSP 模型下一定最优吗？

看到这里，很容易顺着推下去：既然 C++ 列式矢量化这么快，把所有算子和 Shuffle 全盘改成纯列存矢量化，不就能通吃一切负载了？

事实正好相反。VLDB 2018 上，慕尼黑工大（HyPer）与 CWI（VectorWise）联合发表过一篇评测名篇 *《Everything You Always Wanted to Know About Compiled and Vectorized Queries But Were Afraid to Ask》*。无论是这篇评测，还是 Meta Velox、Databricks Photon 与 Apache Gluten 在大规模离线集群交过的学费，都指向同一个结论：**纯列式矢量化在 BSP 模型下并非全场景最优。** 撞上几道特定的物理边界时，果断退回紧凑行存，或者引入轻量级编译执行（CodeGen），反而是保住吞吐与内存稳定的唯一办法。

### 4.1 万级分区宽表下的“列式 Shuffle 缓冲区矩阵爆炸”

StarRocks 的内存列式交换之所以轻快，是因为下游接收端通常只有几十个 BE 节点实例（扇出度 \(P \le 100\)）。一旦进到离线 BSP 数仓，单个 Stage 动辄切出 \(R = 10,000\) 个分区，上游清洗宽表又常带着 \(C = 300\) 个特征列。

如果坚持在 Map 端按纯列存结构把 `RowVector` 拆给各个分区，每个分区、每一列都得各自维护数据缓冲、空值位图（Validity Bitmap）和变长偏移数组：

$$\text{单 Task 并发列缓冲数} \approx R \times C \times 2 = 10,000 \times 300 \times 2 = 6,000,000\text{ 个 Buffer}$$

哪怕每个缓冲区只预分配区区 `4 KB`，单个 Task 一下就要向操作系统申请 `24 GB` 内存，容器很快就会 OOM。反过来，如果为了保命把每个缓冲压扁到只存三五行，向量化批处理的优势也就没了，几百万次碎块 `realloc` 和压缩率极低的微型 LZ4 块，反而会让 CPU 耗时超过原生 Spark。而在 `UnsafeRow` 行存模型下，300 列早已打包进连续字节切片，内存缓冲开销只跟行数 \(O(N)\) 线性相关，与 \(R \times C\) 脱了钩。所以现代 Velox 和 Gluten 检测到高扇出宽表洗牌时，都会主动放弃纯列式切分，切回 `CompactRow` 或 `UnsafeRow` 紧凑行格式去完成 Shuffle。

### 4.2 哈希连接与落盘内部的“列转行”妥协（`RowContainer`）

就算不看跨机洗牌，单看节点内部的 `HashJoin`、`HashAggregation` 和 `OrderBy`，纯列存也绕不开随机访存的物理约束。

列存天生是为顺序扫描设计的。可一旦进入哈希表冲突链探测，或者基于指针的归并排序，访存模式就会变成高度随机跳跃。设想一张聚合表带着 20 个分组键和聚合状态列，纯列式哈希表每核对一行，就得去 20 个相隔很远的列数组里各做一次随机偏移读取，实打实吃下 20 次 CPU Cache Miss。正因如此，Velox 在算子内核里专门设计了混合行存结构 `exec::RowContainer`。它把同一行的定长槽位紧挨着排进一条 `64B` Cache Line，变长字符串追加进旁路 Arena，只在向量化哈希探测入口保留列式提取接口。StarRocks 处理多列复合键聚合与 Spill 落盘时，同样会把多列打包序列化为紧凑行块。说到底就是顺应硬件：扫描过滤用列存吃满 SIMD，状态驻留与随机探测切回行存守住 Cache Line。

### 4.3 深层表达式物化税、多层字典退化与巨型字段稳定性

除了洗牌和哈希状态，在另外三类常见离线负载里，纯列式解释型矢量化同样有明显软肋：

1. **超深表达式树与多路短路求值**：风控或特征工程里常见带四五十个节点的复合算术表达式。解释型矢量化每算完一个子操作符，都要分配并写回一个 4,096 行的临时 `FlatVector`，中间向量在 L1/L2 缓存里来回倒腾，很快变成新瓶颈。遇到 20 层嵌套 `CASE WHEN` 且每个分支命中率只有 5% 时，纯矢量化层层构造 `SelectivityVector` 掩码再做散射合并（Scatter）的开销也很重。这时候，把中间变量留在寄存器里、又能顺手走 `if-else` 短路跳转的轻量级表达式 JIT 编译（LLVM 融合内核）显然更占便宜。
2. **多层字典包装的间接寻址惩罚（Indirection Penalty）**：列式引擎常用 `DictionaryVector(indices)` 包装过滤后剩下的行，省掉物理拷贝（延迟物化）。可经过几轮过滤和展开后，一旦叠出“字典套字典”，或者存活下标非常稀疏，下游算子每次按 `indices[i]` 查表就会退化成昂贵的硬件随机收集指令（如 `vpgatherdd`），有时比标量循环还慢。成熟的内核必须看存活率和唯一值占比，该调 `flatten()` 物化回连续扁平列时就果断物化。
3. **巨型变长列（Giant JSON / Array）下的内存尖峰**：矢量化引擎习惯固定按 `4,096` 行为一批流转。一旦业务日志里混进单行重达 `2 MB` 的原始 JSON 列，光是一个 `4,096` 行的 Batch 就会撑开 `8 GB` 连续堆外内存，内存仲裁器还没来得及触发 Spill，进程上限就已经被击穿了（必须靠按字节上限动态缩减行数的 Adaptive Batch Sizing 来缓解）。反观 Spark 原生的逐行流式迭代器，同一时刻内存里只留当前这一行（`2 MB`），在脏数据满天飞的长离线链路里，抗爆能力反而更强。

### 4.4 协作式流水线调度的反压与死锁边界

最后，把单机执行底座统一切到 StarRocks `PipelineDriver` 或 Velox `Driver` 这类架构后，并发模型也跟着变了。引擎不再给每个任务开一个操作系统线程，而是用与核数绑定的固定线程池，在用户态通过状态机协作轮转算子。这条路要跑稳，工程上必须守住三条底线：

- **严禁物理线程同步阻塞**：读对象存储、等网络回包、等 Runtime Filter 或等异步刷盘时，`Driver` 必须立刻挂起状态机并绑定 `Future` 交出物理核，绝不能在算子内部做同步系统调用。
- **隔离计算池与刷盘回收池**：假设节点内存耗尽，所有计算线程都在等内存释放；如果负责异步 Spill 写盘腾内存的任务排在同一个工作队列末尾、迟迟拿不到 CPU，整台机器就会假死。Compute Pool、I/O Pool 与 Spill/Arbitration Pool 必须在物理线程上严格分开。
- **破解“Spill 自身也需要内存”的悖论**：初始化 ZSTD 压缩器和多路归并输出缓冲，本身就要新申请几十 MB 内存。拖到内存用到 `100%` 才触发溢写，Spill 自己反而成了最后一根稻草，因此必须在全局内存池里硬划出一块不可挪用的预留逃生水位（Reserved Spill Buffer）。

回看这十年的架构演进，BSP 与 MPP、编译执行与列式矢量化、行存与列存，早就不是非此即彼的阵营之争了。外层用 BSP 配远程多副本 Shuffle 兜住万级分片的局部容错，Stage 内部在扫描过滤层跑满 SIMD 列式流水线。到了复杂表达式层再嵌入轻量 JIT 拿掉中间物化，而在宽表关联、溢写和高扇出洗牌的边界自适应切回紧凑行存。把每一项技术放在它最顺应硬件物理规律的位置上，正是当代数据密集型内核设计最有意思的地方。

---

> **参考资料与源码基线**
> - **Apache Spark 内核源码**：`org.apache.spark.scheduler.DAGScheduler`（`handleTaskCompletion`、`resubmitFailedStages` 与 `DeterministicLevel.INDETERMINATE` 回滚检查，参见 SPARK-23207 / SPARK-23243 / SPARK-25341）· `org.apache.spark.shuffle.sort.UnsafeShuffleWriter` / `BypassMergeSortShuffleWriter` · `org.apache.spark.sql.catalyst.optimizer.InjectRuntimeFilter` 与 `BloomFilterAggregate`（Spark 3.3–4.0）。
> - **Apache Gluten & Meta Velox**：Pedreira et al., *Velox: Meta's Unified Execution Engine* (VLDB 2022) · `velox::exec::RowContainer`、`SharedArbitrator` 与 `CompactRow` Shuffle 实现 · Apache Gluten `ColumnarRule` 与 Substrait 计划转换架构文档。
> - **StarRocks 与工业界向量化引擎**：StarRocks FE Cascades Optimizer、BE `PipelineDriver` 调度器与全局 Runtime Filter 技术文档 · Behm et al., *Photon: A Fast Query Engine for Lakehouse Systems* (SIGMOD 2022)。
> - **编译执行与列式矢量化经典文献**：Kersten et al., *Everything You Always Wanted to Know About Compiled and Vectorized Queries But Were Afraid to Ask* (VLDB 2018) · Abadi et al., *Column-Stores vs. Row-Stores: How Different Are They Really?* (SIGMOD 2008)。
