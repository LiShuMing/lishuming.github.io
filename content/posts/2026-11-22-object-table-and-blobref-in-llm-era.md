---
title: "LLM 时代的非结构化数据基座：从 Object Table 到 BlobRef 的查询流转、成本权衡与生态融合"
slug: "object-table-and-blobref-in-llm-era"
date: 2026-11-22T16:15:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - AI Infra
  - 数据库
tags:
  - Object Table
  - BlobRef
  - 多模态
  - Lakehouse
  - SQL
  - Python
  - Lance
  - Paimon
  - BigQuery
  - Snowflake
  - Databricks
description: "从一条多模态查询的端到端物理流转出发，拆解为什么不能把大对象塞进传统列存与 Shuffle 通道，深入探讨 BlobRef 的生命周期与一致性、控制面瘦 Shuffle、大小文件倾斜治理、异步合并预取与多级缓存，以及主流商业云数仓、开源湖仓和 SQL/Python 生态的融合设计。"
draft: false
toc: true
math: true
---

设想一个在 LLM 与多模态时代再寻常不过的查询任务。业务库里躺着一张 5,000 万行的结构化合同与资产表，每一行都挂着存放在对象存储里的非结构化文件。这些文件大小悬殊，既有 10 KB 的票据缩略图，也有 20 MB 的扫描 PDF 合同，还有 2 GB 的现场巡检视频。现在你要按租户和时间做一次过滤，和客户主表做 `JOIN`，按主题簇重新分区，最后把筛出来的文件送进下游 GPU 集群，让视觉大模型（VLM）抽取关键风险项。

放到传统关系数据库里，这条 SQL 平平无奇。可只要每行背后挂着几十 MB 甚至数 GB 的非结构化大对象（Blob），我们习以为常的数据库底座——列式存储、哈希 Shuffle、按行切分调度、同步扫描拉取——往往在第一轮压测里就会接连卡死。

过去两年，BigQuery、Snowflake、Databricks、Apache Paimon 和 Lance 不约而同地围绕 Object Table 和 `BlobRef`（或 `FILE`）重写底层抽象。要想看清它们到底在解决什么问题，与其一上来背功能列表，不如顺着上面这条查询的物理流转走一遍，亲眼看看每一步最先坏掉的是什么。

---

## 一、第一性原理：为什么不能把大对象塞进原有列存与 Shuffle 通道？

面对“如何让数据库管住 PDF、图片和音视频”，工程师最先想到的通常是两种极端做法。这两种做法都很直觉，却会分别撞上绕不开的物理和治理约束。

### 1.1 把大对象直接塞进列存与 Shuffle，最先崩盘的是什么？

第一种直觉最省事：把文件内容当成 `BINARY` 或 `BYTES` 列直接写进 Parquet 或数仓内表，让它顺着原有执行引擎流转。在几千行的 Demo 里这样确实跑得通，可一旦规模上到 TB 或 PB，三处底层假设会同时失灵。

最先出问题的是列存布局与缓存局部性。Parquet、ORC 这类列存格式有一个隐含前提：单列数据紧凑、每个值都很短小，所以适合做高倍压缩。为此，每个 RowGroup 通常控制在 128–512 MB，每个 Data Page 约 1 MB。一旦把 20 MB 的扫描 PDF 或高清视频塞进数据页，一个 RowGroup 装不了几行，字典编码和位打包全部失效。传统数仓往往还会触发单行或单列 16 MB–100 MB 的硬上限；即便放行了，糟糕的物理局部性也会把 Buffer Pool 挤满，连带拖慢普通的标量查询。

紧接着会撞上 Compaction 写放大。业务表里的状态列几乎每天都在更新，比如改一个 4 字节的审核标记 `audit_status`。如果标量列和大对象绑在同一个数据文件里，每一次 Merge-On-Read 合并或 Copy-On-Write 重写，引擎都得被迫把旁边纹丝不动的 100 MB 视频字节重新读出、拷贝、落盘。改 4 个字节却搬动 100 MB，磁盘和网络成本根本扛不住。

第三处失控发生在 Shuffle 通道里。传统 OLAP 和 Spark Shuffle 的内存预算、序列化缓冲区、排序溢出（Spill）以及 \(O(M \times N)\) 分区扇出，全都是按 100 B–1 KB 级的窄行设计的。假设查询在 `Filter` 滤掉 80% 数据之前先按 `customer_id` 做 `JOIN` Shuffle，把 10 TB 的视频字节原样塞进 Shuffle 通道，网络带宽和本地 Spill 盘会很快打满。更糟的是，这些大字节还要一路经历“反序列化 → 拷进哈希表或排序缓冲 → 再序列化发往远端 → 落盘再读出”的多重拷贝税，单个大对象甚至会直接打爆 Worker 的预留内存池。

### 1.2 退回“裸 URI 字符串”，又会掉进另一口深坑

吃过内联存储的亏后，很多团队很快退回到第二种朴素办法：表里只存一串普通字符串 `'s3://bucket/contracts/001.pdf'`，让业务代码自己去对象存储拉取。这套折中躲开了存储和 Shuffle 灾难，代价却是把数据库辛苦建立起来的三根支柱拆掉了。

首先是事务与版本真空。对象存储没有跨对象 ACID 事务；外部文件被静默覆写或删除时，表里那串 URI 就成了“悬空指针”。模型训练和 RAG 知识库一旦遇到这种情况，就再也无法按历史快照精确复现。

其次是权限治理割裂。表里明明配好了严格的行级权限（RLS），可只要用户能查到 URI 且手上有底层 Bucket 权限，就能绕开数仓直拉敏感文件。反过来，如果不给用户发 Bucket 权限，SQL 引擎或 Python UDF 又拿不到真实字节。

最后是优化器失明。在优化器眼里，`'s3://.../video.mp4'` 只是一个 30 字节的 `VARCHAR`。它完全不知道背后指着 5 KB 的缩略图还是 4 GB 的视频，既没法按真实字节估算代价，也做不出均衡的任务切分。

### 1.3 必然的演进：控制面与数据面分离（Object Table → `BlobRef`）

大对象既塞不进列存页和常规 Shuffle，又不能退化成失控的裸字符串，剩下唯一合理的解法就是**控制面与数据面分离（Control Plane vs. Data Plane Separation）**。过去三年，业界沿着这条主线走出了两代抽象。

第一代是表级映射（Object Table / Directory Table / Volume）。做法是把对象存储里某个目录前缀缓存在数据库里，映射成一张只读元数据表，每行对应一个文件，暴露 `uri`、`size`、`etag`、`last_modified`、`content_type` 等字段。它解掉了远程 `ListObjects` 太慢、元数据无法下推过滤、任务没法按文件大小切分的燃眉之急。但短板也很快露了出来：文件引用能力绑在“整张表”上。一旦和业务结构化表做 `JOIN` 或 `CTAS` 派生新表，文件句柄和授权上下文就会丢掉，也没法在同一行里并排塞进“商品主图 + 说明书 PDF + 质检录音”多个非结构化列。

于是就有了第二代：列级一等引用（`BlobRef` / `FILE` / `ObjectRef`）。它把大对象指针升格为类型系统里的一等公民。主表列存页和整个查询控制面里，只紧凑存放一个 64–200 字节的轻量描述符结构体 `{uri, offset, length, version/etag, mime_type, storage_mode, authorizer}`。真正沉重的字节流留在独立的数据面分层存储中，直到查询末端的解码或模型算子真正消费时，再按需异步物化（Late Materialization）。

![非结构化数据入湖仓的架构演进：控制面与数据面分离及四级物理分层](/images/diagrams/sys-object-table-to-blobref-evolution.svg)

---

## 二、生命周期、一致性与物理分层：如何防止 `BlobRef` 退化成“悬空指针”？

控制面和数据面一拆开，马上会引出一个绕不开的问题：`BlobRef` 本质上只是个轻量指针，系统怎么保证它的元数据不过期、读到的字节版本一致，而且删改数据时既不留悬空引用，又不攒出一堆没人回收的孤儿文件？

在工程上，这个问题必须按“对象所有权归谁”切分成两种模式来看。把两种模式混成一套机制，上线后很容易踩坑。

### 2.1 模式一：外部非托管引用（External / Unmanaged Objects）

像 BigQuery `Object Table / ObjectRef`、Snowflake 外部 Stage `FILE`、MaxCompute `Object Table` 以及 Paimon `Descriptor-only` 模式，都属于这一类。原始文件仍留在企业既有的 S3、GCS 或 OSS 桶里，数据库不接管物理写入权。在这种边界下，系统靠三道机制兜住一致性与安全。

第一道是事件驱动的元数据刷新。每次查询都去远程跑 `ListObjects` 是不现实的，百万文件列一次目录动辄几十秒，还会带来高额 LIST API 费用。因此目录元数据要靠对象存储事件通知（S3 Event/SQS、GCS Pub/Sub、OSS EventBridge）做增量触发刷新，再配一个低频全量对账兜底。

第二道是读时版本锚定（Version / ETag Pinning）。`BlobRef` 里不只记路径，还把写入时的对象世代号（GCS `generation` 或 S3 `VersionId`）和 `ETag` 一并存下来。如果底层桶开了多版本（Object Versioning），读取始终锚定快照时刻的不可变版本。如果没开多版本而外部悄悄覆写或删了文件，引擎读取时一旦校验 `ETag` 失配，就会确定性报错或走显式降级策略，绝不静默把篡改后的新文件喂进老快照。

第三道是权限穿透与短生命周期凭据签发（Credential Vending）。`BlobRef` 内部带着 `authorizer`（比如 BigQuery Cloud Resource Connection 或 Snowflake Stage 绑定）。查询执行器评估完表级 RBAC 和行级权限（RLS）后，再动态给数据面或下游容器签发临时访问凭据。这些凭据都是只读、限定单对象或单卷且带时效（如数小时）的，例如 BigQuery `ObjectRefRuntime`、Snowflake Scoped URL 和 Databricks UC Credential Vending。这样一来，长期桶密钥从头到尾都不会暴露给用户 UDF。

### 2.2 模式二：托管侧车存储（Managed Sidecar Blobs）

当湖仓系统自己接管非结构化数据的写入权（典型如 Lance v2.2 Blob v2、Apache Paimon `.blob`），标量元数据和大对象就可以纳入同一套 ACID 事务快照，悬空指针的根源也就消掉了。

首先是原子快照绑定。主列存文件（`.parquet` 或 `.lance`）与侧车 `.blob` 文件在同一次 Table Commit 里原子写入 Manifest。不管并发读写还是做 Time Travel 历史回溯，读出来的永远是一致的 `(Row, Blob)` 视图。

其次是尺寸感知的四级物理分层（以 Lance Blob v2 为代表），因为 5 KB 缩略图和 4 GB 视频根本不适合用同一种方式落盘：

- **Inline（内联，通常 `< 64 KiB`）**：极小的载荷直接留在主数据页里，省得为了几 KB 缩略图专门发一次对象存储 GET 往返。
- **Packed（打包侧车，`64 KiB – 数 MB`）**：把成千上万张中小图或音频块顺序拼进共享 `.blob` 文件。这既挡住了对象存储小文件风暴，又为下游做 Range 合并读铺好了物理条件。
- **Dedicated（独立托管大文件，`数 MB – 百 GB`）**：高清视频、大模型权重这类巨型对象单独放进 `_blobs/{uuid}.blob`，不和常规列互相污染。
- **External / Blob View（外部零拷贝或跨表视图）**：既支持零拷贝挂载外部存量桶，也支持类似 Paimon `Blob View` 的跨表只读指针（记录上游 `(table_id, field_id, row_id)`），让 1 个视频派生出多张清洗子表时不用物理拷贝。

最后是跟快照生命周期绑在一起的垃圾回收（GC）。删改几行记录后，共享 Packed `.blob` 文件内部会留下“死洞”。如果仿照老办法另起一个后台扫描器反向查主表，I/O 开销太大。现代湖仓借用了 RocksDB Integrated BlobDB 的思路，把 Blob GC 直接绑进表级 Compaction、`VACUUM` 以及快照保留水位线里。只有当某个 `.blob` 文件不再被任何活跃 Time Travel 快照引用，且内部废弃字节比例越过阈值（例如 30%–50%）时，回收才会触发。此时 Compaction 会把存活字节流式重写进新 `.blob` 文件并原子提交，最后安全删掉旧文件。

---

## 三、端到端 Query 流转拆解：“独立 Shuffle”、倾斜治理与 GPU 喂料闭环

静态存储和一致性理清之后，把开头那条多模态查询真正丢进分布式执行引擎跑起来，很快就会看到：性能、吞吐和美元账单（Cost）真正的分水岭，其实藏在下面三个运行期难题里。

![BlobRef 端到端查询流转架构：瘦 Shuffle、倾斜治理、异步合并预取与 GPU 喂料闭环](/images/diagrams/sys-blobref-query-execution-dataflow.svg)

### 3.1 “独立 Shuffle”具体怎么路由和切分？

聊到多模态 Shuffle，很容易冒出一个误解，以为“大对象独立 Shuffle”是要另搭一套 Shuffle 集群，把几十 TB 原始视频搬来搬去。恰恰相反，这套设计的核心是：**95% 以上的关系算子都在控制面走“瘦 Shuffle”，只有极少数必须跨节点传派生大字节的环节，才启用旁路数据通道。**

在主路径上，`Filter`、`JOIN`、`GROUP BY`、`ORDER BY`、`Repartition` 这些结构化算子流过网络时，只带标量键和 64–200 B 的 `BlobRef` 描述符。单行体积从 20 MB 缩到 200 B，Shuffle 网络流量直接压低了 \(10^4\)–\(10^5\) 倍，哈希表和排序缓冲也不再被大字节撑爆。

不过到了消费 `BlobRef` 的前一站，路由和切分必须改掉“按行数均匀 Hash”的老习惯。第一项调整是字节加权切分（Byte-Weighted Split / Bin-Packing）。调度器直接读 `BlobRef.length`，按“目标负载字节数”（比如每个 Task 扛 256 MB–1 GB 的待拉取载荷）装箱，不再傻傻地按 `10,000 行/Task` 硬切。第二项调整是局部性亲和路由（Affinity Hashing / `StickyExchange`）：没有强制业务 Hash Key 约束时，优先按 `packed_blob_file_id`（同一侧车文件）或 LLM 共享的 `prompt_prefix_hash` 做一致性哈希。前者让落到同一 Worker 的行能合并成大块 Range 读、吃满本地 NVMe 缓存；后者让落到同一 GPU 节点的行直接命中 Prefix KV-Cache。关于 `PrefixLocality` 的展开，可以参考 [当 SQL 引擎遇上大模型：从黑盒 UDF 到语义融合内核的架构推演](/2026/11/22/sql-llm-fused-engine-architecture/)。

那什么时候才真需要走旁路通道（Out-of-Band Data Channel）跨节点传大字节？典型场景是上游 CPU 池刚解码出大批图片 Tensor 或视频抽帧图，要喂给独立的远端 GPU 推理池，而这些中间结果还没落回对象存储。这时绝不能混进关系引擎的小包 RPC 和 Shuffle Spill 盘。同机跨进程直接走 POSIX 共享内存（Arrow IPC 零拷贝）。跨机则走带宽独立的 Arrow Flight（支持 RDMA 和流式分块），或者暂存到高速对象存储及远端 Shuffle 服务（类似 Celeborn 的思路），再把新的临时句柄交到下游手里。

### 3.2 小文件倾斜与大文件倾斜（Skew）怎么双向治理？

多模态数据的体积分布往往极端长尾。同一张表里，90% 的行可能是 5 KB 的短图文，9% 是 5 MB 的文档，剩下 1% 却是 4 GB 的高清视频。这会同时造出两种方向相反的倾斜。

先看小文件倾斜：百万个 5 KB 碎文件加起来才 5 GB。可如果每个文件独立存成对象存储 Key 并逐条发 HTTP GET，100 万次请求很快会撞上 S3/OSS 单前缀约 5,500 GET/s 的限流线，光 API 请求费就可能超过计算集群本身。治这种倾斜要三管齐下。写入侧靠 Packed `.blob` 侧车打包先消灭碎对象；调度侧靠 Split Coalescing 把上万条小 `BlobRef` 装进少量 Task，挡住调度风暴。I/O 侧则靠 Range Coalescing 合并请求。它把同一 `.blob` 文件里间距小于阈值（如 `Gap <= 256 KiB`）的零散区间并成一次 4–16 MiB 的大块 HTTP Range GET，把对象存储 QPS 压低 10×–100×。

再看另一头的大文件倾斜：长尾的 2–10 GB 视频或超大 PDF。哪怕 999 个任务 10 秒就跑完了，只要 1 个 4 GB 视频和几百个普通文件混在同一个 Partition 里，这个长尾节点就能把整条作业拖慢 10 倍，甚至在整文件解码时直接 OOM。

对付大文件长尾，也要拆成三步走。第一步是大对象隔离：装箱切分时，凡是体积超过单 Task 预算（例如 `> 256 MB`）的 `BlobRef` 单独成 Split，不和别的普通行混跑。第二步是对象内部逻辑切片（Intra-Object Sub-Range Splitting）：利用 `BlobRef(uri, offset, length)` 自带区间语义的特点，对超大容器文件做二次逻辑切分。比如面对 4 GB 视频，先读几十 KB 的 `moov` 索引头，按关键帧 GOP 切成 64 个 64 MB 的子片段并发解码。面对 2,000 页超长 PDF，则按页码区间拆给多个子任务并行解析，把单文件长尾打散。第三步是禁绝整块加载：超过内存阈值（如 128 MB）的巨对象一律强制走流式分块句柄（如 Lance `BlobFile`），边拉边解边丢，绝不一次性读进堆内存。

### 3.3 跨越对象存储延迟鸿沟：如何既不打爆对象存储 QPS，又不让 GPU 饥饿？

把账算到硬件参数层面，就能看明白为什么下游一接 GPU 推理算子，集群常常在两个极端之间来回摆：要么把对象存储打到 503 限流，要么昂贵的 H100 利用率跌到 10%。

一边是对象存储的物理画像：单次 HTTP GET 的首字节延迟（TTFB）通常在 20–80 ms，单前缀有硬性并发 QPS 上限，而且按请求次数计费。另一边是下游 GPU 推理的胃口。一台 8×H100 节点跑视觉编码、Embedding 或多模态 VLM 批量推理时，吞吐轻松到每秒几百上千张图，单个 Micro-Batch 只花 50–200 ms，每空等 1 秒都在白烧卡费。

如果算子在每个 GPU Batch 循环里同步按 `BlobRef` 逐条发 GET，GPU 90% 的时间都在干等网络和解码。反过来，要是无脑开几千线程猛拉，很快就会撞上对象存储 `503 SlowDown`，解码内存也会跟着炸掉。Daft Swordfish、Lance 异步 Reader 和慕尼黑工大 AnyBlob 这些成熟系统，靠的是一套四级缓冲与流控闭环。

**第一级是源头削峰（Predicate Pushdown + Late Materialization）。** 所有标量过滤、去重和低成本代理筛选全部跑完后，只对最终幸存的那一小批 `BlobRef` 触发数据面拉取。能不发的 GET，一个都不发。

**第二级是独立异步预取池加 Range 合并与 QPS 整形。** 用与计算解耦的事件循环 I/O 池（如 Rust `tokio` / `io_uring`），顺着消费队列提前预取（Prefetch）未来 2–4 个 Batch 的 `BlobRef`。靠这种流水线重叠，就能藏住 20–80 ms 的对象存储 TTFB。拉取时对同源 Packed `.blob` 做 Range Coalescing 合并读，对视频和 PDF 只用 Partial Range Seek 抓需要的帧或页，省去整文件下载。出口再挂上令牌桶（Token Bucket）QPS 整形器和带抖动的指数退避，把突发尖刺压平在对象存储限流线以下。

**第三级是本地内存加 NVMe SSD 多级缓存，配合亲和调度。** 在多 Epoch 模型训练、RAG 参数反复调优，或“同一份 PDF 既走 OCR 解析、又要送给两个模型算 Embedding 和风险审核”这类扇出任务里，本地缓存收益很大。引擎可以把拉下来的热对象，甚至解码后的中间 Chunk/Tensor，直接留在 Worker 本地两级介质里。L1 Pinned RAM 环形缓冲负责零拷贝直喂解码和 GPU；L2 本地 NVMe SSD 缓存提供 2–7 GB/s 顺序带宽和 `< 0.2 ms` 延迟，比远端对象存储快出两个数量级。再叠加上面提到的文件亲和一致性哈希调度，二次访问会稳稳落回同一节点的本地 NVMe，省掉重复 GET 费用和跨 AZ 流量。

**第四级则是按字节配额的有界背压（Bounded Byte Backpressure）。** 这一步千万别拿“行数队列”（比如缓冲 2,000 行）当限流尺子：2,000 行文本只占 2 MB，2,000 行解码后的 4K 视频帧却能吃掉 48 GB 内存。更稳妥的做法是在 `Object-IO Pool → CPU Decode Pool → GPU Batch Queue` 每一跳之间设严格按字节计费的信号量配额，比如单 Worker 在途未消费字节封顶 4 GiB。一旦下游 GPU 因长文本 Prefill 变慢或排队拉长，背压信号就会逐跳反压，自动放慢 CPU 解码和对象存储 Prefetch。同时再把 GPU 池的 TTFT 与 KV-Cache 水位反馈回来，用类似 TCP AIMD 的方式动态收敛并发度，稳在“内存不越界、对象存储不限流、GPU 队列总有 2–4 批热数据待命”的平衡点上。

### 3.4 端到端账单拆解：性能、吞吐与美元成本（Cost）如何联动？

把一次千万级多模态查询的真实云账单摊开，控制面与数据面分离省下的钱分别来自哪里，一目了然：

| 真实成本项 | 朴素方案的烧钱黑洞 | `BlobRef` 融合引擎的降本杠杆 |
| --- | --- | --- |
| **对象存储 API 费**（LIST / GET / PUT） | 每次作业全目录 LIST + 百万小文件逐条 GET + 多次中间落盘 PUT | Object Table 事件缓存免 LIST + Packed `.blob` 与 Range Coalescing 把 GET 压低 10×–100× |
| **网络与 Shuffle 费**（跨节点 / 跨 AZ） | 原始大字节反复进出 Shuffle 与跨系统拷贝 | 控制面“瘦 Shuffle”只传 100 B Ref（流量降 \(10^4\)×）+ 亲和本地 NVMe 缓存减少重复拉取 |
| **CPU 解码与存储重写费** | 无用文件提前解码 + 更新标量触发大文件 Compaction 写放大 | 元数据谓词下推先裁 80% 无效行 + 侧车 `.blob` 分离免标量重写 + Partial Seek 按需解码 |
| **GPU 算力与 Token 账单** | 同步拉取导致 GPU 空转 + 乱序打碎 KV-Cache + Spot 抢占全量重跑 | 深度异步预取填满 GPU + 前缀粘性路由拉高 KV 命中 + Row-Key 级 Checkpoint 免疫抢占 |

---

## 四、业界商业方案与开源生态全景横评

沿着“元数据纳管 → 一等列级引用 → 物理分层与异步执行”这条坐标轴往外看，2025–2026 年主流商业云数仓和开源湖仓的格局已经相当分明。

### 4.1 商业云数仓与湖仓平台

| 维度 | Google BigQuery | Snowflake | Databricks | 阿里云 MaxCompute |
| --- | --- | --- | --- | --- |
| **核心抽象** | **Object Table** + 列级 **`ObjectRef`** + 运行时 **`ObjectRefRuntime`** | **Directory Table** + 列级 **`FILE`** 类型 | **Unity Catalog Volumes** + `READ_FILES('binaryFile')` | **Object Table**（OSS 目录元数据映射表） |
| **引用可携带性** | **最完整**：`ObjectRef` 为标准 `STRUCT` 列，跨 `JOIN`/`CTAS`/视图无损流转 | **强**：`FILE` 是一等数据类型，支持常规表列存与跨表流转 | **偏目录卷治理**：以 Volume 路径与二进制流读为主，配合 Delta `VARIANT` 存结构化解析输出 | **以表级映射为主**：缓存 OSS 元信息，配合 SQL 与 MaxFrame 消费 |
| **权限与凭据机制** | `authorizer` 绑定 Cloud Resource Connection；`OBJ.GET_ACCESS_URL` 签发临时 URL，继承 RLS/CLS | 绑定 Stage 权限；提供 **Scoped URL / File URL / Presigned URL**，受统一 RBAC 治理 | Unity Catalog 统一 `GRANT/REVOKE`；开放 **Credential Vending** 向外部引擎签发临时 STS 凭据 | 依托 RAM Role / DLF 统一授权访问 OSS，屏蔽明文密钥 |
| **多模态与 LLM 集成** | `AI.GENERATE`、`ML.GENERATE_TEXT`、`ML.GENERATE_EMBEDDING` 原生直连 Vertex AI（Gemini） | Cortex AI：`AI_PARSE_DOCUMENT`、`AI_COMPLETE`、`AI_TRANSCRIBE`、`AI_EXTRACT` | `ai_parse_document`、`ai_query`、`ai_extract` + Mosaic AI Vector Search | 内置 AI Functions、`VECTOR_SEARCH` + 自定义镜像 UDF |
| **Python 生态桥接** | **BigFrames**（`bigframes.pandas` + `ObjectRef`）对接 Vertex AI / Dataflow | **Snowpark Python** + **SPCS**（托管 GPU 容器跑自定义解码/模型） | **PySpark + Ray on Spark** + 开放 UC API 直连 Daft / DuckDB | **MaxFrame**（分布式 Python 引擎）按大小均衡分片流式读取 |

### 4.2 开源存储格式与多模态执行栈

开源社区则自然分出了“底层开放表格式”和“上层执行与应用编排”两层。如果对底层列存格式演进和多模态执行内核感兴趣，可以结合 [AI 时代的大数据列存基座：ORC、Parquet 与 Lance](/2026/11/17/columnar-formats-orc-parquet-lance-in-ai-era/) 和 [从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进](/2026/11/20/ray-to-daft-multimodal-engine-evolution/) 对照来看：

| 层级 / 代表项目 | Blob / Object Table 核心机制 | 核心长板与工程定位 |
| --- | --- | --- |
| **Apache Paimon**（表格式） | 独立表类型 **Object Table** + 虚拟文件系统 **PVFS**；原生 `BLOB` / `ARRAY<BLOB>` / `MAP<K, BLOB>`，提供 **Default**（独立 `.blob`）、**Descriptor-only**（外部 URI+Range）、**Blob View**（跨表指针）三种模式 | 兼顾**流批一体实时入湖**与多模态物理分流，元数据查询自动跳过 `.blob`；与 Flink / StarRocks / MaxCompute 生态高度契合 |
| **Lance v2.2**（表/文件格式） | **Blob v2** 四级物理语义（Inline / Packed / Dedicated / External）；提供 `read_blobs()` 批读与 **`take_blobs()`** 惰性 `BlobFile` 随机 Seek 句柄；内置向量/标量/倒排索引 | **随机采样与多模态检索性能天花板**（`O(1)` 行定位比 Parquet 快 1–2 个数量级），直接统一表、大对象与向量索引 |
| **Apache Iceberg**（表格式） | 社区推进 **v4 原生 `FILE` 数据类型提案**（支持内联或外部对象存储字节区间引用），与 `VARIANT`、新一代 File Format API（如 Vortex）协同 | 通用企业级湖仓互操作标准；现阶段生产常见 **“Iceberg 管结构化数仓真源 + Lance 管多模态 Blob 与向量”** 的双格式协同 |
| **Daft**（分布式执行） | Rust 内核一等列类型 **`daft.File`**（支持 `.open()`、`as_image()`、`as_video()`、`as_audio()`），内置异步对象存储 I/O 与深度优先有界背压 | 开源界 PB 级多模态 ETL、解码与分布式 GPU 批量推理的主力引擎，原生无缝读写 Lance / Iceberg / Delta |
| **Pixeltable**（应用状态层） | 内嵌 PostgreSQL 存元数据与外置媒体指针 + **计算列（Computed Columns）** + **Iterator 展开视图** + 内置同步向量索引 | 面向 AI 应用后端与 Agent 上下文库，把切块、转码、模型推理与向量索引做成声明式增量物化视图，消灭应用侧胶水代码 |
| **Ray Data & DuckDB** | Ray Data 强在异构 CPU/GPU 流式训练与 vLLM 调度；DuckDB 提供 `read_blob()`/`read_text()` 并借 Arrow 零拷贝直读 Lance / Parquet | 前者主打分布式训练/推理喂料，后者主打轻量单机交互式联邦探索 |

---

## 五、如何与 SQL 及 Python 生态无缝集成？

存储和执行内核打磨得再精细，如果接不进企业原有的 SQL 分析体系和 Python AI 工具链，生产里照样推不动。两边集成的原则其实只有一句话：元数据与治理走 SQL 和 Catalog，字节解码与模型计算走 Python 或 Rust，中间靠强类型描述符零拷贝握手。

### 5.1 SQL 侧：给 `BlobRef` 划清代数边界与隐式安全投影

在 SQL 方言和优化器里引入 `BlobRef` 或 `FILE` 类型，有三条边界得先立住。

首先是受限类型语义。`BlobRef` 可以放进 `SELECT` 投影、视图、`JOIN` 非连接列、`IS NULL` 判空，也可以传给元数据函数（如 `FILE_SIZE(f)`、`FILE_MIME(f)`）。但语法或语义分析阶段必须显式禁止把它直接当成 `GROUP BY`、`ORDER BY` 或 `JOIN KEY`，免得用户一不小心触发全表大字节物化与哈希比较。

其次是优化器配合的三条规则：`Projection Pruning` 确保不读内容时物理跳过 `.blob` 文件；`Predicate Pushdown + Late Materialization` 把标量和低成本代理过滤尽量压到解引用之前；`Byte-Weighted Split` 让扫描和重分区按 `length` 而不是行数切分。

第三是隐式凭据换发。当 SQL 把 `FILE` 或 `ObjectRef` 交给内置 `AI_*` 函数或远端模型服务时，执行器自己在底层完成 `Credential Vending`（换取只读短时 URL 或 Token），业务 SQL 里不留任何明文 AK/SK。

```sql
-- Snowflake / BigQuery 风格的典型 SQL 集成：元数据过滤 + 列级引用流转 + 托管 AI 消费
WITH target_docs AS (
  SELECT
    c.contract_id,
    c.tenant_id,
    TO_FILE('@enterprise_docs', d.relative_path) AS doc_file
  FROM analytics.contracts AS c
  JOIN DIRECTORY(@enterprise_docs) AS d
    ON c.file_path = d.relative_path
  WHERE c.status = 'ACTIVE'
    AND d.size BETWEEN 10240 AND 52428800   -- 元数据零 GET 下推裁剪
    AND d.relative_path LIKE '%.pdf'
)
SELECT
  contract_id,
  tenant_id,
  doc_file,                                 -- 原始引用随结果表保留，方便溯源与二次加工
  AI_PARSE_DOCUMENT(doc_file, {'mode': 'LAYOUT'}) AS parsed_layout
FROM target_docs;
```

### 5.2 Python 侧：Arrow 零拷贝交接 + 标准 File-Like 协议“伪装”

转到 Python 侧，生态里已经沉淀了庞大的多模态基础库——`Pillow`、`OpenCV`、`PyAV`、`PyMuPDF`、`torchaudio`、`PyTorch DataLoader`、`vLLM`。指望算法工程师为了迁就某个数据库的私有接口去重写这些库，显然不现实。真正顺手的桥接分两层来做。

底层内存交接走 Apache Arrow Extension Type。SQL 或 Rust 执行引擎把数据交给 Python Worker 时，绝不传序列化后的大块 `bytes`，那很快会把 Python 堆和 GC 拖垮。它们改走标准 Arrow Extension Type（如 `arrow.file`、`lance.blob`），零拷贝传递一批轻量描述符，里面只装路径、偏移、长度和临时凭据。

上层编程接口则“伪装”成标准 Python File-Like 协议（`io.BufferedIOBase` / `fsspec`）。在 Python UDF 或 DataFrame 算子入口，把每行 `BlobRef` 包装成标准文件句柄（比如 `daft.File.open()` 或 Lance `take_blobs()` 返回的 `BlobFile`），实现 `.read()`、`.seek()` 和 `.tell()`。这样 `PIL.Image.open(f)`、`av.open(f)`、`fitz.open(stream=f.read())` 都能原封不动直接跑起来。遇到 4 GB 视频或 HDF5 科学数据，底层还会自动把 `.seek()` 加 `.read(n)` 翻译成对象存储的局部 HTTP `Range` 请求并叠加上本地缓存，不用把整份大文件落盘。

```python
import daft
from daft import col
from daft.functions import file
import av

# 1. SQL / Catalog 先完成元数据过滤与字节加权切分，Python 仅接管幸存的 BlobRef
df = daft.read_lance("s3://multimodal-lake/driving_clips.lance")
df = df.where((col("weather") == "rain") & (col("duration_sec") > 10))

# 2. 通过标准 File-Like 句柄流式局部解码关键帧，不将整段 GB 视频加载进内存
@daft.func
def extract_first_keyframe_size(video_file: daft.File) -> tuple[int, int]:
    with video_file.open() as f:          # 底层自动走 Async Range Seek + 本地缓存
        with av.open(f) as container:
            frame = next(container.decode(video=0))
            return (frame.width, frame.height)

result = df.with_column("resolution", extract_first_keyframe_size(col("video_blob")))
```

工程落地时，由此串起的双引擎闭环正变得越来越普遍。前面用 SQL 和 Catalog 搞定统一治理、业务 `JOIN` 与字节切分；中间交给分布式 Python（Daft、Ray、MaxFrame、Snowpark SPCS）挂自定义容器跑重型解码和 GPU 推理。最后把结构化输出、Embedding 连同原始 `BlobRef` 原子写回同一张开放表。两条生态如何一路走到今天，可以参见 [SQL 与 Python 生态的十年博弈：从 Pandas + Spark 到 AI/LLM 时代的云数仓融合演进](/2026/11/22/sql-and-python-ecosystem-convergence-in-ai-era/)。

---

## 六、收束：构建多模态数据基座的四条底层原则

从一条普通的多模态查询一路追到磁盘布局、对象存储网络和 GPU 显存，整个 `Object Table → BlobRef` 演进背后其实只守着四条很朴素的原则。

第一，控制面不碰大字节，数据面不丢元数据。扫描裁剪、`JOIN`、`Shuffle` 和权限校验全在几十到两百字节的 `BlobRef` 控制面上完成；实体字节等到消费边界才按需惰性物化。

第二，用物理分层去消化数量级跨越。从 5 KB 缩略图到 4 GB 视频横跨六个数量级，没有哪一种存储布局能通吃。必须用 `Inline / Packed / Dedicated / External` 四级存储搭配对象内逻辑切片，把小文件 IOPS 风暴和大文件长尾倾斜同时压下来。

第三，靠“合并读 + 多级缓存 + 字节背压”填平对象存储与 GPU 之间的节奏差。藏住 20–80 ms 的对象存储首字节延迟，靠异步预取和本地 NVMe 缓存；护住对象存储不限流，靠 Range Coalescing 和令牌桶整形。至于守住 OOM 红线，则靠按字节计费的逐跳有界背压和流式句柄。

第四，把标准接口留给生态，把脏活留进引擎。对外只暴露受限的 SQL `FILE/BlobRef` 类型和标准 Python `io.BufferedIOBase` 句柄，把凭据换发、版本校验、GC 回收和缓存亲和都沉进湖仓内核。只有做到这一步，结构化分析与多模态 AI 才算真正合流在同一张底座上。

---

> **系列关联阅读**
> - 存储列存内核：[AI 时代的大数据列存基座：ORC、Parquet 与 Lance 的架构分野及演进趋势](/2026/11/17/columnar-formats-orc-parquet-lance-in-ai-era/)
> - 引擎执行演进：[从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进，以及与 Spark、StarRocks 的深层分水岭](/2026/11/20/ray-to-daft-multimodal-engine-evolution/)
> - 语义算子与引擎横评：[AI Functions、LLM 数据管线与云数仓引擎内核横评](/2026/11/20/ai-functions-and-llm-data-pipelines/)
> - 双生态融合：[SQL 与 Python 生态的十年博弈：从 Pandas + Spark 到 AI/LLM 时代的云数仓融合演进](/2026/11/22/sql-and-python-ecosystem-convergence-in-ai-era/)
> - 融合内核推演：[当 SQL 引擎遇上大模型：从黑盒 UDF 到语义融合内核的架构推演](/2026/11/22/sql-llm-fused-engine-architecture/)
>
> **参考与调研基线**
> - **云数仓公开文档（2025–2026）**：Google Cloud BigQuery（`Object Tables`、`ObjectRef`、`ObjectRefRuntime`、`OBJ.MAKE_REF`/`OBJ.FETCH_METADATA`/`OBJ.GET_ACCESS_URL` 与 BigFrames）；Snowflake（Directory Tables、`FILE` 数据类型、`TO_FILE`、Scoped URL 与 Cortex AI）；Databricks（Unity Catalog Volumes、Credential Vending、`READ_FILES('binaryFile')` 与 `ai_parse_document`）；阿里云 MaxCompute（Object Table 与 MaxFrame）。
> - **开源湖仓与多模态引擎规范**：Apache Paimon（Object Table / PVFS 与 `BLOB` 三模式规范）；Lance File Format v2.2（Blob v2 `Inline`/`Packed`/`Dedicated`/`External` 规范与 `take_blobs()` 惰性接口）；Apache Iceberg v4 `FILE` 类型社区提案；Daft（`daft.File` 与 Swordfish 异步执行器）；Pixeltable（`pixeltable/pixeltable` 嵌入式 PG + 计算列 + Iterator 架构）；DuckDB `read_blob` 与 Apache Arrow Extension Types 规范。
> - **系统与存储基础研究**：RocksDB Integrated BlobDB（Compaction 绑定 GC 机制）；Dominik Durner et al., *Exploiting Cloud Object Storage for High-Performance Analytics*（*AnyBlob*, VLDB 2023）。
