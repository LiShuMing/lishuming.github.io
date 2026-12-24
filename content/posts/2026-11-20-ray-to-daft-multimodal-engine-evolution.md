---
title: "从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进，以及与 Spark、StarRocks 的深层分水岭"
date: 2026-11-20T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "ray-to-daft-multimodal-engine-evolution"
categories:
  - 分布式系统
  - 数据库
tags:
  - Ray
  - Ray Data
  - Daft
  - Apache Spark
  - StarRocks
  - 多模态
  - AI Infra
  - 调研
description: "基于 Ray、Daft、Spark 与 StarRocks 本地源码，系统拆解从 Ray Data 到 Daft（Swordfish + Flotilla + Arrow Flight Shuffle）的架构跃迁，横向对照四类引擎的底层分水岭，并梳理开源与商业多模态 AI 数据栈的四代演进脉络。"
toc: true
math: true
---

> 关联阅读：[Ray：把对象当货币]({{< relref "2026-11-10-ray-object-as-currency-source-notes.md" >}}) · [StarRocks 架构与源码]({{< relref "2026-08-09-starrocks-architecture-and-internals.md" >}}) · [查询并行度的三次决策]({{< relref "2026-09-12-dive-dop.md" >}}) · [深入 Hash Join（含 Spark 附录）]({{< relref "2026-08-26-dive-hash-join.md" >}})

设想一条如今多模态大模型团队每天都在跑的流水线。先从 S3 扫描 100 万条 Parquet 索引，每行只带一个对象存储 URL。接着并发拉取原始图片、音频或 PDF，在 CPU 上做解码、缩放、抽帧或分词。随后送进 GPU 集群跑 Whisper 转写、ResNet/CLIP 打 Embedding 或 vLLM 批量标注。最后做一次 MinHash 去重、关联业务元数据表，写回 Iceberg 或 Lance。

如果把这条流水线直接丢进跑了十余年的 Apache Spark，或者交给以速度著称的 StarRocks，往往还没谈到慢不慢，执行模型先会在三个位置拧巴起来。

第一是内存膨胀方向完全反了。传统结构化分析做扫描、过滤和聚合，数据通常是越算越小（选择率 \(< 1\)）。多模态解码恰恰相反：一张 100 KiB 的压缩 JPEG 解成 RGB 张量要胀大 20 倍左右，一段 10 MiB 的视频抽帧更是放大上百倍。如果引擎还沿用阶段级全量物化，把 100 万张图先全部解完落盘再喂给 GPU，内存和本地盘很快会被解码态张量撑满。

第二是阶段内同构资源的假设失灵了。一条流水线里同时揉进了三种不同的硬件瓶颈：高并发异步网络 I/O（64\~256 个并发连接拉 S3）、CPU 密集型解码与分词，以及昂贵的 GPU 矩阵推理。像 Spark 那样把整个 `Stage` 绑死在单一 `ResourceProfile` 上，把 CPU 解码和 GPU 推理塞进同一阶段会让每条 CPU 任务空占一张 GPU。硬拆成两个 Stage 走磁盘 Shuffle，又丢了流式重叠（Overlap），还把胀大 20 倍的张量往磁盘和网络里多倒腾一遍。

第三则是跨语言序列化墙与控制面失速。AI 生态（PyTorch、Transformers、vLLM、SGLang、Pydantic）全长在 Python 上。可高吞吐 I/O、列式计算和分布式调度，又必须跑在原生系统语言（Rust/C++）里。PySpark 要把 JVM 里的 `InternalRow` 编成 Arrow IPC，经 Socket 传给外部 `pyspark.worker` 进程再传回。反过来，早期纯 Python 写的调度和数据胶水层，一旦碰到千万级分块和 PB 级 Shuffle，单线程控制面和对象存储元数据很快就会成为瓶颈。

在上一篇 [《Ray：把对象当货币，从任务提交、对象生命周期到扩容预算》]({{< relref "2026-11-10-ray-object-as-currency-source-notes.md" >}}) 中，我拆解过 Ray Core 怎样用资源租约和对象所有权接住异构 AI 负载。沿着这个脉络往下追问，问题就很具体了。既然 Ray 已经成了分布式 AI 底座、上面也长出了 Ray Data，社区为什么还要另起炉灶？Daft（Swordfish + Flotilla）直接把调度、执行和 Shuffle 全量用 Rust 重写，它和 Spark、StarRocks 真正的架构分水岭在哪里？整个开源与商业 AI 数据栈又在朝哪个方向收拢？

---

## 一、Ray 与 Ray Data 的架构剖面：它解决了什么，又卡在了哪里？

Ray Core 的立身之本，是把固定阶段 DAG 拆成了三样东西：无状态细粒度 Task、有状态常驻 Actor，以及允许同机进程零拷贝共享大对象的 Plasma 共享内存对象存储。核心提交、租约四闸门与所有权链路可对照 [《Ray：把对象当货币》]({{< relref "2026-11-10-ray-object-as-currency-source-notes.md" >}})。长在这层底座上的 Ray Data，最关键的贡献就是用算子级流式执行和异构资源池，打通了数据预处理到 GPU 推理或训练的最后一公里。

### 1.1 Ray Data 的核心强项：算子级异构流水线与原生 `ray.data.llm`

传统引擎习惯让整段 Stage 共享同一套并行度和资源模板，Ray Data 打破了这个限制。它的 `StreamingExecutor` 允许上游读取算子、中游 CPU `TaskPoolMapOperator` 和下游 GPU `ActorPoolMapOperator` 各自独立配置并发数与资源配额。同时，`ResourceManager`（[`resource_manager.py:650-1126`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/execution/resource_manager.py#L650-L1126)）统一管住 Plasma 对象存储配额，默认上限设为总容量的 50%。里面的 `ReservationOpResourceAllocator` 会先给每个活跃算子预留输出配额防止死锁，再按“下游优先”分配剩余共享预算，叠加并发上限、资源预算和下游容量三重反压，把流式解码的峰值内存稳在可控水位。

在较新的代码基线（`3fb778d3`）里，Ray Data 把这套异构流水线最拿手的场景打磨得很成熟，也就是 `ray.data.llm` 大规模离线批量大模型推理（入口 `build_processor`，[`llm.py:562-725`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/llm.py#L562-L725)）。配置好 `vLLMEngineProcessorConfig` 或 `SGLangEngineProcessorConfig` 后，[`vllm_engine_proc.py:116-360`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/llm/_internal/batch/processor/vllm_engine_proc.py#L116-L360) 会自动把一次推理拆成前后解耦的三段异构流水线：

- **前置 CPU 阶段**（独立 `batch_size` / `concurrency` / `num_cpus`）：`PrepareMultimodalStage` → `ChatTemplateStage` → `TokenizerStage`；
- **核心 GPU 阶段**（`vLLMEngineStage` / `SGLangEngineStage`）：跑在 `ActorPoolStrategy` 常驻权重进程池上，开启 `zero_copy_batch=True` 与 `max_concurrent_batches` 让多个批次同时压进 vLLM/SGLang 内部的 Continuous Batching 队列，原生支持张量/流水线并行（TP/PP）`PlacementGroup`（跨卡打包预留槽位）、Prefix Caching 与动态 LoRA；
- **后置 CPU 阶段**：`DetokenizeStage` 异步反分词输出。

如果你的核心负载是把海量样本流式喂进 Ray Train（PyTorch DDP/FSDP），或在百卡集群上跑 vLLM/SGLang 离线批推理，Ray Data 的生态贴合度很难找到对手。

### 1.2 源码里清晰可见的三道结构性天花板

可只要工作负载往旁边迈一步，从“纯 Map 加模型推理”延伸到复杂多模态 ETL 和关系型查询，情况就变了。面对多表 Join、窗口聚合、大规模 Shuffle 和高吞吐对象存储扫描，Ray Data 源码里的三道结构瓶颈会立刻露出来：

1. **单线程 Python 控制面 + 块级 Ray Core 调度开销**：
   `StreamingExecutor._scheduling_loop_step`（[`streaming_executor.py:504-594`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/execution/streaming_executor.py#L504-L594)）跑在 Driver 的单条 Python 线程里。每轮迭代要对全部活跃任务执行 `ray.wait(..., fetch_local=False)`，每派发一个任务还要重算全图 `ResourceManager.update_usages()`。更要紧的是，算子按块粒度向 Ray Core 提交远程任务，每个输出块默认产出 2 个 `ObjectRef`（数据块本体和元数据对象）。其中元数据对象由后台 `MetadataFetcher` 异步 `ray.wait` + `ray.get` 拉回 Driver（[`task_pool_map_operator.py:183-188`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/execution/operators/task_pool_map_operator.py#L183-L188)）。数据一涨到几十万分块，头节点的引用跟踪、raylet RPC 和 Python 循环开销就会变得非常明显。
2. **Plasma 共享内存穿越与 Shuffle RSS 膨胀**：
   只要算子链被融合规则打断（比如改了 `batch_size` 或遇到 Shuffle），中间块就得写进 Plasma 对象存储，再由下游拉出。即便在新的 HashShuffle V2（[`hash_shuffle_v2.py:11-15`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/execution/operators/hash_shuffle_v2.py#L11-L15)）里，开发团队还是专门给 Shuffle Map 任务配了 `_SHUFFLE_MAP_RUNTIME_ENV` 隔离 Worker 进程。代码注释写得很直白：`combine_chunks` 产生的 Plasma `mmap` 内存页会在常驻 Worker 里不断堆积，慢慢把进程常驻物理内存（RSS）撑爆。
3. **薄弱的关系优化器与缺失原生系统内核**：
   - **优化器极简**：[`optimizers.py:31-88`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/logical/optimizers.py#L31-L88) 只有 6 条核心逻辑规则（Limit/Projection/Predicate 下推、CombineShuffles、CombineDownloads、PushdownCountFiles）加 CSE 和 4 条物理规则，没有代价模型、连接重排或广播连接选择。
   - **关系算子短板明显**：源码里完全没有 Window 窗口算子。`JoinOperator`（[`join.py:169-314, 415-562`](https://github.com/ray-project/ray/blob/3fb778d3/python/ray/data/_internal/execution/operators/join.py#L415-L562)）遇到任意等值连接一律双侧 Hash Shuffle（不支持 Broadcast Join、Sort-Merge Join 或 ASOF Join），分区内委托给单线程 `pa.Table.join`（按 2 倍堆内存估算）。因为 PyArrow Join 不支持嵌套和扩展类型，遇到复杂列还得先剥离列、拼人工索引连接，再用 `take + hstack` 拼回，也完全不支持按嵌套列连接。
   - **Worker 内缺融合执行核**：`_map_task` 在 Worker 里由 Python `MapTransformer` 逐块串联 PyArrow/Pandas/UDF，缺一层把异步 S3 I/O、多模态解码和向量化 SQL 算子揉到一起的 Rust/C++ 原生执行核。

看清这三道天花板，再去看 Daft 为什么从 Ray 生态里长出来、又为什么在 2025\~2026 年做完“Swordfish + Flotilla”内核重构，整条因果链就全顺了。

---

## 二、Daft 架构深潜：把 Ray 降维成节点底座，把调度与执行全面收回 Rust

早期 Daft 也曾把每个分区任务交给 Ray Core 调度，结果很快撞上了和 Ray Data 一模一样的头节点对象压力、细粒度调度开销与 Plasma Shuffle 墙。Eventual 团队换了思路：不再让 Ray Core 调度每一个数据微批，而是把 Ray 降级成纯粹的集群节点与异构硬件容器（Cluster Substrate）。在这层底座之上，他们用 Rust 写了两层垂直整合的原生内核：单机流式执行核 Swordfish，以及分布式调度层 Flotilla。

![Ray Data 与 Daft (Flotilla + Swordfish) 双轨分布式架构对比](/images/diagrams/exec-ray-vs-daft-architecture.svg)

### 2.1 单机内核 Swordfish：纯 Tokio 三池隔离与 `channel(1)` 零延迟背压

翻开 `src/daft-local-execution/` 会注意到一个很有意思的事实。虽然 Cargo 工作区里声明了 `rayon`，但 Swordfish 执行核压根没用 Rayon，而是全部建在三套隔离的 Tokio 异步运行时之上（[`common/runtime/src/lib.rs:25-44`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/common/runtime/src/lib.rs#L25-L44)，[`run.rs:63-93`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/run.rs#L63-L93)）：

1. **`GLOBAL_RUNTIME`**：单线程事件循环，专跑 `run_execution_loop` 和各 `PipelineNode` 的轻量协程协调器，免去多线程协调锁争用；
2. **`COMPUTE_RUNTIME`**：`NUM_CPUS` 条 `DAFTCPU` 线程，专跑哈希连接、分组聚合、排序、图像解码与分词等 CPU 密集型微批任务；
3. **`THREADED_IO_RUNTIME`**：`min(8, NUM_CPUS)` 条 `DAFTIO` 线程，专跑 S3/HTTP 异步拉取、Parquet 预取与 Flight Shuffle 读写，避免慢网络请求饿死 CPU 算子。

为了守住多模态解码的内存红线，Swordfish 在所有相邻 `PipelineNode` 之间全线用了容量仅为 1 的有界通道 `tokio::sync::mpsc::channel(1)`（[`channel.rs:30-33`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/channel.rs#L30-L33)）。在统一事件循环 `next_event`（[`pipeline.rs:111-146`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/pipeline.rs#L111-L146)）里，节点只有在 `task_set.len() < max_concurrency` 时才去上游 `recv()`。下游 GPU 推理或写盘只要一变慢，`output_sender.send().await` 就会立刻挂起，背压逐跳顶回 `SourceNode`，马上停掉 S3 新文件拉取。微批粒度 `MorselSizeRequirement`（默认 `default_morsel_size = 131,072` 行）则自顶向下传播，还支持 `LatencyConstrainedBatchingStrategy` 按 5s SLA 动态二分探测合适批大小。

再看 Python UDF 和全局解释器锁（GIL）的处理，Swordfish 分了两层来解：

- **异步协程 UDF（`async def`，调外部 LLM API 或异步服务）**：下沉成 `AsyncUdfSink`（[`async_udf.rs:147-410`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/streaming_sink/async_udf.rs#L147-L410)），单节点内部用 `JoinSet` 维持默认 64 路在途协程，经 `pyo3_async_runtimes` 桥接后台 Python 事件循环，在 `.await` 等网络返回期间完全释放 GIL；
- **同步 CPU/模型 UDF（`@daft.cls` 或 `use_process=True`）**：走 `UdfHandle::Process` 拉起独立 `daft.execution.udf_worker` 子进程，通过 Unix Domain Socket 加 POSIX `SharedMemoryTransport` 传递 Arrow IPC（[`udf.rs:391-393`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/intermediate_ops/udf.rs#L391-L393)），既绕开 GIL，也省掉普通 Socket 的全量字节拷贝；
- **完整的关系型本地算子**：Swordfish 原生内置了 `HashJoin`、`SortMergeJoin`、`AsofJoin`、`CrossJoin`、`TopNSink` 和四种 `Window*Sink`（按分区键哈希切分后并行排序评估）。它的 `GroupedAggregateSink`（[`grouped_aggregate.rs:177-217`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-local-execution/src/sinks/grouped_aggregate.rs#L177-L217)）还会在首个微批动态采样基数比率（阈值 `0.8`），在 `AggThenPartition` 和 `PartitionThenAgg` 之间自动切换。

### 2.2 分布式层 Flotilla：每节点单 Actor、深度优先调度与 Arrow Flight Shuffle

把单机的 Swordfish 扩到百节点集群，靠的是跑在头节点单例 Actor（`RemoteFlotillaRunner`）里的 Rust 调度层 Flotilla（`src/daft-distributed/` + [`daft/runners/flotilla.py`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/daft/runners/flotilla.py#L139-L290)）。它对 Ray 的用法很值得细看：

1. **每节点只启一个常驻 `RaySwordfishActor`（`num_cpus=0`）**：
   `start_ray_workers`（[`flotilla.py:430-566`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/daft/runners/flotilla.py#L430-L566)）给集群里每台带 CPU/内存的 Ray 节点硬亲和绑定唯一一个异步 `RaySwordfishActor`。它故意不向 Ray Core 申请 CPU 槽位，而是直接把整机 `num_cpus` 交给节点内常驻的 Rust `NativeExecutor`，同时在节点上拉起内嵌的 Arrow Flight 服务 `ShuffleFlightServer`。之后所有子计划都由 Flotilla 经 `actor_handle.run_plan.remote(...)` 直接投进 Swordfish，绕开了 Ray Core 的逐任务调度与 Worker 拉起开销。同一节点里相同 `plan_fingerprint` 的多条任务，还会靠 `InputId` 多路复用同一条活的 Swordfish 流水线。
2. **深度优先调度 + 自动压低头节点 ObjectRef 压力**：
   Flotilla 的 Rust `SchedulerLoop`（[`scheduler_actor.rs:38-232`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-distributed/src/scheduling/scheduler/scheduler_actor.rs#L38-L232)）每秒滴答一次，每 5 秒发现新节点。它内部 `BinaryHeap` 的优先级规则写得很讲究：`(query_idx 升序, node_id 降序, task_id 升序)`（[`task.rs:203-237`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-distributed/src/scheduling/task.rs#L203-L237)）。`node_id` 越高（越靠近下游算子）优先级越高，这种深度优先策略能优先把已产出的中间数据消化落盘、腾出集群内存，不让上游把集群塞满。同时，非 Shuffle 产出会在 Worker 侧先合并到 64 MiB（[`flotilla.py:245-275`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/daft/runners/flotilla.py#L245-L275)）才向头节点 yield 一个 `ObjectRef`，大幅减轻头节点的引用表压力。
3. **双轨 Shuffle：小规模 Pre-Shuffle Merge，大规模 Arrow Flight 直传**：
   - 默认小规模走 Ray Object Store，在 \(\sqrt{M \times N} > 200\) 时自动插入 `PreShuffleMergeNode` 按 1 GiB 预合并；
   - 估算 Shuffle 超过 `10 GiB` 或 \(M \times N \ge 500{,}000\) 时，系统会提示并支持切到 `flight_shuffle`（[`translate_shuffle.rs:17-35`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-distributed/src/pipeline_node/shuffles/translate_shuffle.rs#L17-L35)）。Map 端在 Tokio I/O 池一次性把所有输出分区写成本地 NVMe 上单个 LZ4 压缩 Arrow IPC 文件（4 MiB 块，[`oneshot_writer.rs:58-100`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-shuffles/src/oneshot_writer.rs#L58-L100)），Reduce 端通过 `ShuffleFlightClient` 走基于 gRPC 的 Arrow Flight 点对点直拉（同节点读取直接调 `get_partition_local` 走零 gRPC 旁路）。更巧的是元数据折叠（[`backends/flight.rs:42-85`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-distributed/src/pipeline_node/shuffles/backends/flight.rs#L42-L85)）：头节点不再存 \(O(M \times N)\) 矩阵，而是折成 \(O(M)\) 的 `BTreeMap<server_address, Vec<input_id>>`，Reduce 侧用 `(input_id << 32) | partition_idx` 自己拼出分区 ID。

### 2.3 优化器、多模态类型、高吞吐 I/O 与 Key 级断点续跑

除了执行层，Daft 还有四项直指多模态与 AI 工程痛点的设计：

- **面向 AI 算子特化的逻辑优化器**：除了常规的谓词/投影/Limit/分区裁剪/计数下推和连接重排（默认 7 表以内 `BruteForceJoinOrderer`，可选 12 表以内基于动态规划的 Moerkotte-Neumann `DpCcpJoinOrderer`，广播连接阈值 `10 MiB`），Daft 还专门写了 `SplitUDFs` 和 `SplitVLLM`（[`optimizer.rs:124-240`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-logical-plan/src/optimization/optimizer.rs#L124-L240)），把混在同一个 `Project` 里的多个 UDF 或 `vllm-prefix-caching` 调用拆成独立的 `UDFProject` / `VLLMProject` 节点，让每个模型独立分配 Actor 池、GPU 份额与 Prefix Routing 负载均衡。
- **一等公民的多模态类型与原生 Rust 预处理库**：[`dtype.rs:124-152, 361-435`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-schema/src/dtype.rs#L124-L152) 把 `Image`、`FixedShapeImage`、`Tensor`、`FixedShapeTensor`、`SparseTensor`、`Embedding` 和 `File(MediaType)`（延迟字节区间子文件引用 `{url, io_config, position, size}`）编成可经 Arrow/Parquet 往返的物理类型（`daft.super_extension`）。Rust 层还原生实现了图像编解码/缩放/裁剪（`daft-image`）、Common Crawl 流式 WARC 解析（`daft-warc`）、8 路 Portable SIMD 梅森素数 MinHash 去重（`daft-minhash`）、`tiktoken-rs` BPE 分词（`daft-functions-tokenize`）以及 Tokio `buffer_unordered` 高并发 `UrlDownload`（每核 32 并发）。
- **面向云对象存储调优的异步 I/O**：`RemoteChunkSource`（[`chunk_source.rs:520-660`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-parquet/src/reader/chunk_source.rs#L520-L660)）在 Parquet Row Group 剪枝后，会把间隔 \(\le 1\text{ MiB}\) 的零散列区间合并成一次请求（Range Coalescing），把超过 `24 MiB` 的大区间拆成 \(\le 16\text{ MiB}\) 的并行请求在 `THREADED_IO_RUNTIME` 上并发预取，并靠 `ResumableByteStream`（[`object_io.rs:147-239`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-io/src/object_io.rs#L147-L239)）记下已传字节，网络闪断时用 HTTP `Range` 续传。湖仓生态原生对接 Parquet、Iceberg、Delta Lake、Hudi、Paimon 与 Lance（支持标量索引、点查与列合并）。
- **面向长耗时 GPU 作业的 Key 级断点续跑（`daft-checkpoint`）**：在上一篇 [《Ray：把对象当货币》]({{< relref "2026-11-10-ray-object-as-currency-source-notes.md" >}}) 里我得出过一条结论：任务重试本身不能保证容错，真正的容错靠算子幂等。如果一条多模态作业已经跑了 8 个小时 GPU 推理，到第 90% 时节点被抢占，就算调度器支持血缘重算也烧不起重跑成本。Daft 内置了基于 S3/文件系统的三态 `CheckpointStore`（`Staged → Checkpointed → Committed`，[`store.rs:21-38, 54-154`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-checkpoint/src/store.rs#L21-L38)）：每写完一个分区就原子封存已处理的主键 Parquet 和文件清单；作业重启时，规划器自动注入 `BlobStoreCheckpointedKeysScanOperator` 做一次 Key 级 Anti-Join，直接跳过已经算完的样本。

---

## 三、横向深度对决：Ray Data vs Daft vs Apache Spark vs StarRocks

把这四套开源引擎放到同一张桌上对比，就能看清它们并不是简单的“谁取代谁”，而是沿着不同硬件瓶颈和业务契约长出来的四个物种：

![Spark、StarRocks、Ray Data 与 Daft 四类引擎执行范式分水岭](/images/diagrams/exec-four-engines-paradigm-map.svg)

| 对比维度 | Apache Spark (`5d491f62`) | StarRocks (`f977b53c`) | Ray Data (`3fb778d3`) | Daft (`1e7eef89`) |
| --- | --- | --- | --- | --- |
| **核心定位** | 企业级 PB 结构化批处理/湖仓 ETL | 亚秒级高并发实时 OLAP / 湖仓分析 | 分布式 ML 数据喂入与批量 LLM 推理 | 多模态 AI 数据引擎（Python + SQL） |
| **执行内核** | JVM Tungsten（商业/扩展有 Photon/Gluten） | C++ 向量化 + Pipeline 协作式用户态调度 | Python `MapTransformer` + PyArrow + vLLM/SGLang | Rust Swordfish（Tokio 三池 + `mpsc(1)` 背压） |
| **分布式调度与并行度** | `DAGScheduler` 按 Shuffle 切 Stage；**单 Stage 同构 `ResourceProfile`** | FE 生成固定 Fragment + Pipeline DOP（详见[DOP 三次决策]({{< relref "2026-09-12-dive-dop.md" >}})） | Python `StreamingExecutor` 块级调度 Ray Task / ActorPool，**算子级并行** | Rust Flotilla 调度每节点单 `RaySwordfishActor`，**深度优先异构微批** |
| **优化器深度** | Catalyst + **AQE 运行期动态合桶/广播/倾斜拆分** | **完整 Cascades CBO**（列统计/直方图/属性 Enforcer/MV 改写） | 6 条基础规则下推 + 融合，**无 CBO / 无连接重排** | 完整规则下推 + `SplitUDFs/VLLM` + 轻量 `BruteForce/DP-ccp` 重排（尚无列级 NDV） |
| **关系算子完备度** | 极高（全套 SQL、Window、复杂 Join + AQE） | 极高（全套 SQL、物化视图、L3 感知两级哈希表与协程预取） | 弱（**无 Window**；Join 仅双侧 Hash Shuffle + 单线程 `pa.Table.join`） | 高（完整 SQL、Hash/SMJ/ASOF Join、4 种 Window、自适应聚合） |
| **多模态与 Python 融合** | 弱（`ArrowEvalPythonExec` 跨 OS 进程 Socket IPC 往返拷贝） | 极弱（纯 CPU SQL 引擎，非 Python/GPU 原生） | 强（Python 原生、常驻 `ActorPool`、原生 vLLM/SGLang 连续批） | 极强（原生多模态类型 + Rust 图像/WARC/MinHash/分词 + 异步/进程 GIL 旁路 + 原生 `VLLMProject`） |
| **Shuffle 与容错** | 磁盘 Shuffle / External Shuffle + 完整血缘重算 + 成熟 Spill | 内存流水交换 + 算子级 Radix Spill，面向低延迟查询重试 | Plasma 对象存储（`N×R` pull / push / V2）+ 任务重试 | 默认 Ray Object Store（Pre-Shuffle Merge）+ 大规模 **Arrow Flight NVMe Shuffle** + **Key 级 S3 断点续跑** |

把这张对照表翻过来，顺着四个最常被问到的架构边界追下去，就能少走很多选型弯路。

### 3.1 为什么 Daft 与 Ray Data 取代不了 StarRocks？

此前我在 [《StarRocks 实现原理与源码深度分析》]({{< relref "2026-08-09-starrocks-architecture-and-internals.md" >}})、[《深入 StarRocks Optimizer》]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}}) 和 [《OLAP 引擎里的 Hash Table》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}}) 里做过拆解。StarRocks 为了把十表星型关联压进亚秒级，在优化和执行两侧叠了一整套底层功夫。其中包括基于列级直方图与 NDV 的 Cascades CBO 全局搜索、物理属性 Enforcer 协商和物化视图透明改写。执行侧还叠了 L3 缓存自适应两级哈希表、C++20 协程交错预取 Join，以及 Shared-Data 本地盘缓存和千并发短查询调度。

再反过来看 Daft：源码 [`stats.rs:23-24`](https://github.com/Eventual-Inc/Daft/blob/1e7eef89/src/daft-logical-plan/src/stats.rs#L23-L24) 坦承目前的 `PlanStats` 只有表级行数和字节数，还没有列级 NDV 和直方图。Swordfish 的本地阻塞算子（Sort/HashJoin/Agg）也还没补齐通用的外存磁盘 Spill。Flotilla 基于 Ray Actor 通信，定位是长吞吐批处理，而不是千并发 50 ms 点查 BI。只要主战场仍是高并发交互式 SQL 和复杂星型/雪花数仓查询，StarRocks、ClickHouse、Doris 这类 C++ MPP OLAP 引擎依然领先整整一代。

### 3.2 为什么 Spark 在结构化 PB 级 ETL 里依然难被全面淘汰？

把 Spark 源码（`5d491f62`）里最核心的两面摊开来看，它的短板和护城河同样清晰：

- **软肋在硬件与语言边界**：
  - 在 [`Stage.scala:56-64`](https://github.com/apache/spark/blob/5d491f62/core/src/main/scala/org/apache/spark/scheduler/Stage.scala#L56-L64) 和 [`DAGScheduler.scala:591-650`](https://github.com/apache/spark/blob/5d491f62/core/src/main/scala/org/apache/spark/scheduler/DAGScheduler.scala#L591-L650) 里，每个 Stage 只能绑定一个 `resourceProfileId`。同阶段内如果不同 RDD 要了不同资源，Spark 要么抛 `IllegalArgumentException`，要么逐项取 `max` 合并，结果高并发 CPU 预处理和 GPU 推理没法在同一条流式管线里各自按最佳配比并行。
  - 在 [`ArrowEvalPythonExec.scala:77-220`](https://github.com/apache/spark/blob/5d491f62/sql/core/src/main/scala/org/apache/spark/sql/execution/python/ArrowEvalPythonExec.scala#L77-L220) 和 [`PythonWorkerFactory.scala:163-255`](https://github.com/apache/spark/blob/5d491f62/core/src/main/scala/org/apache/spark/api/python/PythonWorkerFactory.scala#L163-L255) 里，PySpark UDF 必须通过 Loopback TCP 或 Unix Domain Socket 和外部 Python 进程对话，每批数据都要走完 `InternalRow → ArrowWriter → IPC 序列化 → Socket 写入 → Python 反序列化 → 计算 → Socket 回传 → ArrowStreamReader → InternalRow` 整套来回折腾。
- **护城河在运行期自愈与超大规模稳健性**：
  - [`AdaptiveSparkPlanExec.scala:69-384`](https://github.com/apache/spark/blob/5d491f62/sql/core/src/main/scala/org/apache/spark/sql/execution/adaptive/AdaptiveSparkPlanExec.scala#L69-L384) 靠 Shuffle 阶段屏障拿到的真实分区统计（`MapOutputStatistics`），在运行期动态做小分区合并（`CoalesceShufflePartitions`）、倾斜连接切分复制（`OptimizeSkewedJoin`）以及 Sort-Merge Join 转 Broadcast Hash Join（`DynamicJoinSelection`，另见[《深入 Hash Join》Spark 附录]({{< relref "2026-08-26-dive-hash-join.md" >}})）。加上全算子磁盘 Spill、External Shuffle / Celeborn 解耦和十余年的企业治理安全生态，跑 PB 级强倾斜纯表格数仓 ETL 时，Spark（尤其搭上 Photon 或 Gluten/Velox 原生加速）依然是最稳的底座。

### 3.3 Ray Data vs Daft：站在同一片 AI 主场，分水岭在哪里？

如果业务已经明确落在“异构 CPU+GPU 多模态/AI 数据处理”，Ray Data 和 Daft 怎么选？其实边界很好画：

- **Ray Data 更像面向训练与推理集群的流式数据管道**：核心链路如果是“读取样本 → 轻度预处理 → 喂给 Ray Train 做多机多卡训练”，或者跑大规模 vLLM / SGLang 离线批量 LLM 推理（需要成熟的 TP/PP 放置组、动态 LoRA、Continuous Batching 多批重叠与 Ray Serve 复用），Ray Data 跟 Ray 全家桶的贴合能省下大量胶水代码。
- **Daft 更像长在 Ray 底座上的原生多模态查询引擎**：只要流水线里混着海量云端小文件/WARC/Parquet 高速并发读取、图像解码/MinHash 去重/BPE 分词、多表 Join/Window/SQL 清洗、异步 API 或多模态 GPU 打标，再加断点续跑写回 Iceberg/Lance，Daft 的 Rust Swordfish 核、Flotilla 调度、Arrow Flight Shuffle 和完整查询优化器就能拉开数量级的吞吐与内存稳定性差距。更省心的是，你在笔记本单机（Native Swordfish）和千核集群（Flotilla on Ray）上跑的是同一套 Rust 引擎，本地调通就能直接上集群。

### 3.4 控制面扩展墙：Ray Driver/GCS 与 Spark Driver 的同构瓶颈、工程取舍与业界解法

把规模再往千级节点、十万级分块并发推，Ray 和 Spark 都会撞上同一条分布式铁律。数据面容易水平扩展，可只要控制面还有“单一所有权（Single Owner）”或“全局一致视图（Global State）”，元数据扇入、内存膨胀和单点故障就一定会先于算力触顶。

#### 1. Ray 的双重控制面瓶颈：Driver（Owner）与 GCS

Ray 1.0 的 Ownership（所有权）模型把普通 Task 调度和 `ObjectRef` 追踪从中心化 GCS 下放给了调用方——谁提交任务，谁就成了返回对象的记账人和房东。看似去中心化，但在真实大作业里，反而成了“Driver 扛高频任务、GCS 扛全局状态”的两道压力墙：

- **Ray Driver（默认 Owner）的四重过载**：绝大多数脚本还是单 Python Driver 循环调 `.remote()`，这一个进程成了几十万任务和对象的唯一 Owner：
  1. **小对象内联（Inlining）撑爆堆内存**：Ray 默认把小于 100 KB 的返回值直接内联进 Owner（Driver）堆内存，不放分布式 Plasma 对象存储。一旦 Driver 扇出 100 万个各返回 50 KB 字典的任务，50 GB 数据就会直灌单机 Driver 引发 OOM；
  2. **引用表、血缘与 gRPC 扇出瓶颈**：每个 `ObjectRef` 的位置表和容错 Lineage 都留在 Driver 内存里（如 1.2 节源码所见，Ray Data 每块默认产 2 个 `ObjectRef`），高频提交毫秒级短任务很快会把 Python GIL、CoreWorker gRPC 线程和单机网卡打满；
  3. **`ray.get()` 汇聚单点带宽墙**；
  4. **Fate Sharing 单点故障（SPOF）**：Owner 一旦崩溃或 OOM，名下所有对象与派生任务都会连带失效。
- **Ray GCS（Global Control Service）的三重上限**：跑在 Head Node 上的单进程 C++ 元数据中心，仍管着全集群所有全局可见状态：
  1. **海量 Actor 生命周期风暴**：和普通 Task 不同，每个 Actor 的创建调度、名字注册/发现（`ray.get_actor`）、死亡通知与 Placement Group 分配全都必须串行过 GCS。数万 Actor 并发启停（比如 RL Rollout 或 Agent 沙箱）很容易堵死 GCS RPC 队列；
  2. **千节点级资源视图广播（`O(N²)` 同步压力）**：各节点守护进程 `Raylet` 上报心跳与剩余资源、GCS 再把全集群资源视图广播出去，到了千到万节点规模，很容易打满 Head Node CPU 和网络带宽；
  3. **Task/Job 可观测性事件堆积**：Dashboard 和 State API 汇聚千万级任务事件时，如果淘汰不及时，也会把 Head Node 内存打满，拖垮整个集群控制面。

#### 2. Spark 的同构瓶颈：更中心化的 Driver 与 Cluster Manager

Spark 不仅有高度同构的控制面瓶颈，因为没有 Ownership 下放，单作业 Driver 的中心化程度甚至比 Ray 更高：

- **Spark Driver（JVM）过载与 Full GC 雪崩**：整条作业哪怕十万级 Task，也全由单个 JVM Driver 序列化闭包、下发并汇总状态。更棘手的是 `MapOutputTrackerMaster`：碰到超大 Shuffle（比如 `10,000 Map × 10,000 Reduce`），Driver 要汇聚并广播 `M × R` 规模的 `MapStatus` 位置矩阵，很容易把堆塞满，触发几十秒的 Full GC Stop-the-World，连带导致 Executor 心跳超时失联。此外，`collect()` / `toPandas()` 和估算失真的 Broadcast Join 也是常见 Driver OOM 诱因；经典 Py4J 模式下用户 Python 脚本还和 Driver 共享宿主机内存。
- **Cluster Manager（类 GCS 角色）的集群上限**：Spark on YARN 里，ResourceManager（RM）扛着全局心跳和容器装箱，高并发短作业下容易出现分配排队毛刺；Spark on K8s 里，K8s API Server + etcd 就扮演了 GCS 的角色，万级 Executor Pod 集中启停很容易把 API Server Watch 队列和 etcd 写入压垮。

#### 3. 核心工程取舍与业界的四条破局路径

撞上控制面扩展墙后没有银弹，本质都是在“全局视图与细粒度容错”和“控制面去中心化与低元数据开销”之间做取舍。业界由此走出四条很清晰的解法：

| 破局思路 | 代表体系与核心机制 | 解决的核心瓶颈 | 付出的工程取舍（Trade-off） |
| :--- | :--- | :--- | :--- |
| **1. 控制面粒度粗化（节点级常驻内核架空底座）** | **Daft Flotilla**：每节点仅启 **1 个** `RaySwordfishActor`（压平 GCS Actor 数）；Worker 侧合并到 **64 MiB** 再上报 `ObjectRef`；Arrow Flight Shuffle 把 `O(M×N)` 矩阵折叠为 **`O(M)` 节点映射** | 同时给 Ray Driver（引用表/RPC）与 GCS（Actor/调度风暴）大幅减负，保留 Rust 层全局深度优先背压 | 放弃了 Ray Core 单 Task 粒度的细粒度弹性抢占与血缘重算，需额外自研 **Key 级 S3 Checkpoint** 补齐长作业容错 |
| **2. 层级所有权下放（Hierarchical Ownership）** | **Ray 生态最佳实践**：Driver 只拉起几十个顶层调度 Actor，将子任务提交与对象所有权分散到多层子 Actor，辅以 `ray.wait()` 限流；GCS 侧引入增量资源同步、广播节流、多线程化与多集群联邦 | 打破单进程 Driver 的内存内联与提交扇出上限，避免单集群突破千节点 GCS 同步红线 | 丧失了单点全局视图，跨多层 Actor 协同做全局内存背压与大规模 Shuffle 的复杂度陡增 |
| **3. 用户代码与重元数据外置卸载** | **Spark 现代栈**：**Spark Connect**（gRPC+Protobuf）剥离用户 Python 出 Driver；**AQE** 动态合并小分区压缩 `M×R`；**Apache Celeborn / Uniffle（RSS）** 将 Shuffle 元数据彻底移出 Driver；K8s 侧引入 **Volcano / YuniKorn** 与 Pod 池复用 | 根治用户脚本拖垮共享 Driver、Shuffle 元数据引发 Driver Full GC 与 K8s API Server 过载 | 平台组件链路变长，新增独立 RSS 集群与批调度插件的运维成本及跨跳网络开销 |
| **4. 无状态多前端水平切分（MPP 范式）** | **StarRocks 等 OLAP 引擎**：多 **FE（Follower/Observer）** 水平分担高并发短查询解析规划，**BE** 节点内用 C++ Pipeline 协作式用户态微调度 | 消除单点控制面 QPS 上限，支撑千级并发亚秒点查 | 放弃长耗时批处理的中间落盘与 Task 级局部重算，单节点故障直接整条查询秒级重试 |

回到这条演进主线，脉络就豁然开朗了。Daft 能从 Ray 生态里突围，不只因为 Rust 比 Python 快。更关键的是，Flotilla 靠“每节点单 Actor + 64 MiB 块聚合 + `O(M)` Flight 元数据折叠”，精准绕开了 Ray Driver 和 GCS 的控制面扩展墙。这跟 Spark 生态长出 `Spark Connect + Celeborn` 背后其实是同一套逻辑：把最沉重的细粒度元数据与执行状态，从脆弱的单点控制面剥离出去。

#### 4. Daft 究竟解决到什么程度？还剩哪三道硬边界？

不过也得客观划清边界：Daft 绕开了 Ray 90% 的数据面调度痛点，但只要它还跑在 Ray 底座上，就没法从物理根源消灭全部控制面天花板：

1. **Flotilla 自身仍是单例 Rust 头调度器**：虽然 `RemoteFlotillaRunner` 基于 Rust + Tokio 实现，吞吐与内存紧凑度甩开 Ray Data 单线程 Python 控制面 1–2 个数量级，但它本质上依然是一个单例 Head Actor。在极端多租户高并发短查询下仍受单点控制面限制，Head Node 宕机时当前查询也会中断（靠自研 S3 Key 级 Checkpoint 断点续跑兜底）。
2. **底层仍受限于 Ray GCS 的物理节点数上限**：只要 Flotilla 还借 Ray 做集群底座（定期通过 Ray 发现节点与资源），集群真胀到 5,000–10,000 台物理节点时，Raylet 心跳与 GCS 节点维护天花板依然属于 Ray 自身（除非未来演进出脱离 Ray、直连 Kubernetes 的原生 Flotilla 调度层）。
3. **有状态 GPU 模型池仍需注册为 Ray Actor**：运行 `@daft.cls` 或 `VLLMProject` 时仍会经由 GCS 注册 GPU Actor。好在它的数量受限于物理 GPU 卡数（百到千级），远小于按数据分块膨胀的 Task 量级。

---

## 四、演进脉络与生态全景：从 Ray → Daft 看 AI 数据栈的四代演化

跳出单个仓库的代码细节，把视线拉长到 2015\~2026 年整个开源与商业数据基础设施的演变，能看清 Ray → Daft 并不是一次孤立的框架更替。它是 AI 工作负载倒逼数据底座走过四代演化的一个必然切面：

![AI 多模态数据引擎四代演进脉络与商业生态格局](/images/diagrams/exec-ai-data-engine-evolution.svg)

### 第一代：结构化大数据与 MPP 分析引擎（Spark / Hive / StarRocks / ClickHouse）
这一代引擎围绕“规整标量表 + CPU 集群 + 顺序扫描”建起了完整的理论和工程高峰。代表技术包括 Catalyst/Cascades 优化器、阶段级 AQE、向量化列存与 C++ Pipeline。今天它们依然撑着企业 90% 的传统数仓与 BI 场景，但资源模型和存储格式都默认数据在内存里紧凑且越算越小。

### 第二代：打破阶段屏障的异构分布式底座（Ray Core / Ray Data / Dask）
深度强化学习、分布式训练与在线大模型服务率先击穿了 Spark 的静态 DAG 假设。UC Berkeley RISELab 孵化出的 Ray（商业化主体 Anyscale）用“对象即货币、算子级租约、常驻 Actor”重构了分布式计算。Ray Data 随之长出来，承接 ML 数据预处理与批量推理。它的历史意义在于证明了异构 CPU+GPU 算子必须解耦并行并以流式反压串联；但它的原生基因是通用分布式计算框架，而不是数据库内核。

### 第三代：用 Rust/C++ 数据库内核重构多模态数据面（Daft / Polars / NeMo Curator）
多模态预训练、合成数据清洗和大规模 Embedding 流水线进入百 TB 甚至 PB 规模后，业界很快发现纯 Python 调度加通用对象存储扛不住数据面吞吐与复杂查询。第三代引擎于是出现了明显的系统级内核回归：

- **Daft（商业化主体 Eventual）**：直接把数据库内核技术（逻辑优化器、morsel-driven 流式管道、Arrow Flight Shuffle、Zone-Map 剪枝、Key 级 Checkpoint）用 Rust 重写，又聪明地借 Ray 做跨节点集群和 GPU 资源底座，做到“站在 Ray 的肩膀上，绕开 Ray 的数据面瓶颈”。
- **Polars / Polars Cloud**：从单机 Rust DataFrame 霸主向云端分布式延伸，切入轻量高吞吐表格分析与对象存储批处理。
- **NVIDIA NeMo Curator**：站在 GPU 厂商视角，深耕超大模型预训练语料的去重、过滤与多模态清洗，底层同样广泛跑在 Ray 集群之上。

### 第四代：存算格式协同与商业平台的双峰分化
进入 2025\~2026 年，计算引擎的演化反过来推动存储格式和商业云平台同步重构。相关硬件与 AI Infra 演进另见[《2026 AI Infra 与现代系统技术雷达》]({{< relref "2026-09-10-system-ai-infra-hardware-distributed-systems.md" >}}) 与 [《seekdb：AI-Native 数据库源码笔记》]({{< relref "2026-08-26-seekdb-ai-native-source-notes.md" >}})：

- **存储格式突破 Parquet 局限**：Parquet 为顺序扫描标量列而生，面对千万级随机抽样（训练 DataLoader 随机访问）、单行数十 MB 的多模态 Blob 和高维向量索引力不从心。Lance / LanceDB 顺势补位，以面向随机访问与向量检索的新一代列式格式填上多模态湖仓的短板（Daft 已将其作为一等数据源整合）。应用层则长出了 Pixeltable 这类声明式多模态计算表，把模型推理与向量索引做成类似物化视图的增量计算列。
- **商业化版图分化为“专精性能派”与“一体化云平台派”**：
  - **专精性能派（Anyscale / Eventual / Polars Cloud）**：面向 AI 基础设施团队、大模型研发和重度多模态工程。Anyscale 押注 Ray 全栈统一训练、推理与数据，Eventual（Daft）押注多模态 ETL 与批处理的极致吞吐和成本比。这类平台给足了细粒度 Python 自由度、自定义 CUDA/vLLM 编排与异构集群利用率。
  - **一体化云湖仓派（Databricks / Snowflake / BigQuery）**：面向看重统一安全、血缘审计与低运维门槛的企业客户。Databricks 靠 Spark + Photon 原生向量化 + Unity Catalog + Databricks AI Runtime（AIR，支持 Serverless GPU、NeMo 与 Ray on Spark）把 AI 流水线拉回湖仓内部；Snowflake 则靠 Snowflake Cortex AI（如 `Cortex AI COMPLETE Multimodal`）和 Snowpark Container Services，让分析师用一条 SQL 就能直接分析表里的文本、图像和音频。

两条商业路线正在 Apache Iceberg、Delta Lake 和 Lance 这些开放表格式上交汇。企业不再被迫把数据锁死在单一引擎的私有存储里，同一份湖上数据可以按负载分流。交互式报表走 StarRocks/Snowflake，传统数仓 ETL 走 Spark，多模态语料清洗与大模型批推理走 Daft 或 Ray Data。

### 生态博弈与大厂真实落地：Ray 会因为 Daft 失去用户吗？头部 AI 公司怎么选？

看完 Daft 对 Ray 数据面多项短板的补位，一个自然会被追问的问题是：既然 Daft 解决了 Ray Data 的这么多瓶颈，Ray 会不会因为 Daft 失去用户？大家都在往 Daft 迁移吗？

回答之前得先剥开一个常见误区：别把“Ray”等同于“Ray Data”。

- **Ray 的真正护城河是“AI 分布式操作系统”底座**：它的核心壁垒在于 Ray Core + Ray Train + Ray Serve + KubeRay + 强化学习后训练编排（如 veRL / OpenRLHF）。Daft 根本不和这些层竞争，Daft 自己就跑在 Ray 底座之上。
- **真实发生的迁移路径是 `PySpark / Ray Data → Daft on Ray`**：确实有不少 AI 团队把重度多模态清洗、去重与湖仓 ETL，从容易 OOM 的 Ray Data 或笨重的 PySpark 迁到了 Daft on Ray。但他们并没有离开 Ray，而是继续保留 Ray / KubeRay 当统一异构 GPU 集群底座：上游用 Daft 做多模态加工，下游还在同一套 Ray 集群上跑 Ray Train / veRL / Ray Serve。因此 Ray 不会因为 Daft 丢掉底座用户，反而因为 Daft 补齐了多模态 SQL/ETL 短板更有生态黏性。真正被分流走的，只是拿纯 Ray Data 硬扛复杂多模态 ETL、或者拿传统 JVM Spark 硬扛图片视频解码的存量场景。

把视线投向大厂公开披露（严格基于公开演讲、开源项目与官方技术博客，不臆测未公开的内部闭源栈），能看到前沿基模实验室与大型互联网/企业平台的清晰分化：

| 公司 / 阵营 | 对 Ray 的公开采用情况 | 对 Daft 的公开采用情况 | 基础设施路线特征 |
| :--- | :--- | :--- | :--- |
| **OpenAI** | **早期深度采用并公开背书**（Ray Summit 2022 公开分享在 ChatGPT 时代依托 Ray 编排分布式训练与大规模 RLHF 探索，并参与 Alpa 生态） | **无公开生产案例** | 演进至万卡级前沿模型后，核心预训练与内部编排高度闭源自研 |
| **Anthropic** | **无公开核心训练采用记录**（外部生态网关 / Ray Serve 广泛兼容 Anthropic API） | **无公开生产案例** | 高度闭源，围绕 AWS Trainium / Google TPU / NVIDIA GPU 自研定制编排 |
| **DeepSeek** | **未作为核心训练底座** | **无公开生产案例** | 极致贴近裸金属硬件的 C++/CUDA/PTX 全自研路线（开源了 3FS 分布式文件系统、DualPipe、DeepEP、FlashMLA 等底层基础设施） |
| **字节跳动（ByteDance）** | **重度深度采用**：开源顶流 LLM 后训练框架 **`veRL`** 基于 Ray 混合控制面构建；公开过用 **Ray + KubeRay** 跑 200 TB 级多模态 LLM 离线推理 | **公开评估与生产实践**：分享过在百万级图像分类与大规模多模态流水线上对比并应用 **Daft on Ray** | 典型的“统一 Ray / KubeRay 异构底座 + 多引擎混用（Ray Data / Daft / veRL）”大厂范式 |
| **Amazon / Essential AI / Together AI / CloudKitchens** | 多数同样依托 Ray / Kubernetes 集群底座运行 | **官方公开的生产标杆用户**（Eventual 披露用于 PB 级多模态清洗、基础模型训练语料构建与非结构化 ETL） | 开放云湖仓（S3 + Iceberg / Delta / Lance）上的 AI-Native 多模态栈 |
| **Uber / Pinterest / 蚂蚁集团 / Shopify** | **超大规模企业级 Ray 标杆**（统一异构调度、推荐特征、大规模 RL 与在线推理） | 处于评估或局部多模态管线试点阶段 | 存量大数据（Spark / Flink）与 AI（Ray）双轨并存的平台级架构 |

总体来看，DeepSeek、Anthropic 和如今的 OpenAI 这类超一线前沿实验室，为了压榨万卡集群最后 5% 的硬件算力利用率（MFU），大多绕开通用高层框架走裸金属全栈自研。而绝大多数头部互联网公司、AI 独角兽与企业团队，则正收敛到一套性价比更高的开源组合。KubeRay / Ray 做统一异构底座，Daft 承接重度多模态 ETL 与湖仓处理，veRL / vLLM 承接后训练与推理。

---

## 五、工程选型决策矩阵

面对真实业务需求，可以直接按以下维度对号入座：

| 业务场景 | 首选引擎 | 关键原因与避坑提示 |
| --- | --- | --- |
| **高并发亚秒级 BI / 复杂十表星型 SQL** | **StarRocks**（或 ClickHouse / Doris） | Cascades CBO + C++ 向量化 + 物化视图 + 低延迟并发队列；切忌拿 Ray Data / Daft 顶高并发点查 |
| **PB 级纯结构化数仓 ETL / 高倾斜宽表关联** | **Apache Spark**（配合 Photon / Gluten 更佳） | AQE 动态纠偏 + 全算子磁盘 Spill + 成熟企业治理；避免在热路径里写高开销逐行 Python UDF |
| **多模态数据清洗 + SQL 关联 + 特征提取写湖仓** | **Daft（Swordfish + Flotilla）** | Rust 原生图像/WARC/MinHash/分词 + 1 MiB 合并 S3 预取 + Flight Shuffle + Key 级 S3 断点续跑；大 Shuffle 记得开启 `flight_shuffle` |
| **百卡集群 vLLM / SGLang 离线批推理 / 喂数给 Ray Train** | **Ray Data**（`ray.data.llm`） | 原生连续批、TP/PP PlacementGroup、动态 LoRA 与 Ray Train 零缝隙衔接；避免把宽多模态列直接丢进 Shuffle（先做列裁剪） |
| **单机百 GB 以内快速探索与原型验证** | **Daft (Native)** 或 **Polars / DuckDB** | 零集群运维开销；若后续要无缝扩到 Ray 集群且含多模态/UDF，Daft 的单机与分布式语义最一致 |
| **强合规企业内的轻度文档/图片 AI 标注分析** | **Snowflake Cortex / Databricks AIR** | 零异构集群运维，直接在统一权限治理下用 SQL 调用托管模型，避免自建 GPU 调度团队 |

---

## 六、单机实测印证：Daft 跨语言批大小 81× 鸿沟与 Ray Plasma 溢写回读

前文从源码拆解了两道直接影响吞吐与稳定性的边界：Rust/Python 跨语言边界税，以及 Ray Plasma 对象存储水位与溢写落盘。在 [`xlab/labs/daft`](https://github.com/LiShuMing/xlab/tree/main/labs/daft) 与 [`xlab/labs/raylab`](https://github.com/LiShuMing/xlab/tree/main/labs/raylab)（commit `3c52e7b`）里，我在 Intel Xeon Platinum 8163 服务器上对这两道边界跑了一组受控实测：

![Daft 10 万行跨语言 UDF 与状态生命周期实测，以及 Ray Exp-12 Plasma 80 MiB 溢出落盘与透明回读](/images/diagrams/sys-daft-udf-and-ray-spill-bench.svg)

先看 Daft 0.7.26（10 万行 4 分区 Parquet，`RAYON_NUM_THREADS=4` 绑核，24/24 timing 变体全绿）的实测数据：

| 实验维度 | 变体 | 中位耗时 (ms) | 吞吐 (rows/s) | 峰值 PSS (MiB) | 相对 Rust `builtin` |
| :--- | :--- | ---: | ---: | ---: | ---: |
| 表达式 vs UDF | **`builtin`（Rust 原生）** | **`13.65`** | **`7,327,248`** | `108.6` | **`1.00×`** |
| 表达式 vs UDF | `row`（逐行 Python `@daft.func`） | `533.77` | `187,348` | `116.7` | 慢 **`39.1×`** |
| 批大小敏感度 | `batch-64` | `1,202.61` | `83,152` | `124.1` | 慢 **`88.1×`**（比 `batch-16384` 慢 `81.1×`） |
| 批大小敏感度 | `batch-1024` | `100.12` | `998,793` | `119.3` | 慢 `7.3×` |
| 批大小敏感度 | **`batch-16384`** | **`14.84`** | **`6,739,744`** | **`108.9`** | **仅 `1.09×`（逼近原生 Rust）** |
| 状态与进程隔离 | `stateless-thread`（每批重复初始化） | `1,406.07` | `71,120` | `119.2` | 慢 `103.0×` |
| 状态与进程隔离 | **`stateful-thread`（复用状态）** | **`139.75`** | **`715,582`** | `119.8` | 较无状态快 **`10.06×`** |
| 状态与进程隔离 | `stateful-process`（子进程隔离） | `969.68` | `103,127` | **`317.8`** | 跨进程 IPC 慢 `6.9×`，峰值内存 **`2.65×`** |

这组数字把 Daft 生产调优最关键的三条红线标得很清楚。第一，能下推到 Rust 原生表达式就绝不写 Python UDF。第二，必须写 Python UDF（比如调 PyTorch 或分词器）时，批大小不能太碎。`batch-64` 甚至比逐行 UDF 还慢，因为高频跨 FFI 调度开销反超了逐行解释。把批大小拉到 `16,384` 后，Python Arrow 零拷贝批处理直接追到了原生 Rust 的 `1.09×`。第三，带模型或连接池初始化的 UDF，用线程内有状态复用能立刻换回 `10.06×` 提速，贸然切子进程则会把峰值 PSS（按共享内存比例分摊后的物理内存）推高 `2.65×`。

再看 Ray `3.0.0.dev0`（`labs/raylab/experiments/12_object_spilling.py`，单机配额 `object_store_memory=80 MiB`）的对象落盘闭环。向 80 MiB Plasma 连续写入 16 个 8 MiB `float64` 对象（逻辑总量 `128 MiB`）时，占用一到 80% 高水位（`64.0 MiB`）就自动触发后台落盘。溢出对象被融合写进本地磁盘的 4 个 spill 文件（实测 `88.004 MiB`）。

随后全量调用 `ray.get()` 透明回读，16/16 字节校验全部通过，耗时 `730.39 ms`（有效回读校验吞吐 `175.25 MiB/s`）；释放全部 `ObjectRef` 并触发 GC 后，Plasma 占用干净回落到 `8.0 MiB`。这和前面源码剖析的判断完全吻合：Ray 的 Plasma 溢写确实能兜住 OOM，可只要工作集跨过 80% 水位，读写吞吐就会从内存带宽掉回百 MB/s 级的本地磁盘 I/O。

---

## 七、源码基线与核验索引

上面所有的架构论断、调度策略、阈值常量与算子边界，都对照以下本地开源仓库逐项核验过：

| 仓库 | 本地核验基线（短 Commit） | 核心源码索引 |
| --- | --- | --- |
| **Daft** (`Eventual-Inc/Daft`) | `1e7eef89` | `daft/runners/flotilla.py`（`RaySwordfishActor`、`64 MiB` 合并）、`src/daft-local-execution/src/{run.rs, pipeline.rs, channel.rs, intermediate_ops/udf.rs, streaming_sink/async_udf.rs, sinks/grouped_aggregate.rs}`、`src/daft-distributed/src/{scheduling/scheduler/default.rs, scheduling/scheduler/scheduler_actor.rs, pipeline_node/shuffles/translate_shuffle.rs, pipeline_node/vllm.rs}`、`src/daft-shuffles/src/{oneshot_writer.rs, shuffle_cache.rs}`、`src/daft-checkpoint/src/{store.rs, scan.rs}`、`src/daft-logical-plan/src/optimization/optimizer.rs`、`src/daft-schema/src/dtype.rs`、`src/daft-parquet/src/reader/chunk_source.rs` |
| **Ray** (`ray-project/ray`) | `3fb778d3` | `python/ray/data/llm.py`、`python/ray/llm/_internal/batch/processor/vllm_engine_proc.py`、`python/ray/data/_internal/execution/{streaming_executor.py, resource_manager.py, operators/join.py, operators/hash_shuffle_v2.py, operators/task_pool_map_operator.py}`、`python/ray/data/_internal/logical/optimizers.py` |
| **Apache Spark** (`apache/spark`) | `5d491f62` | `sql/core/src/main/scala/org/apache/spark/sql/execution/adaptive/{AdaptiveSparkPlanExec.scala, CoalesceShufflePartitions.scala, OptimizeSkewedJoin.scala, DynamicJoinSelection.scala}`、`sql/core/src/main/scala/org/apache/spark/sql/execution/python/ArrowEvalPythonExec.scala`、`core/src/main/scala/org/apache/spark/api/python/{PythonRunner.scala, PythonWorkerFactory.scala}`、`core/src/main/scala/org/apache/spark/scheduler/{Stage.scala, DAGScheduler.scala}` |
| **StarRocks** (`StarRocks/starrocks`) | `f977b53c` | 结合本站已核验系列：[架构与源码]({{< relref "2026-08-09-starrocks-architecture-and-internals.md" >}})、[CBO 优化器]({{< relref "2026-09-01-dive-starrocks-optimizer.md" >}})、[OLAP Hash Table 调优]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}}) |
| **xlab 实测实验台** | `3c52e7b` | `labs/daft/RESULTS.md`（复现：`cd labs/daft && ./env.sh python lab.py run --case all --mode timing --repeats 2 --threads 4`）、`labs/raylab/experiments/12_object_spilling.py` 与 `labs/raylab/RESULTS.md` |
