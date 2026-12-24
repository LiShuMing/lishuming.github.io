---
title: "AI 时代的大数据列存基座：ORC、Parquet 与 Lance 的架构分野及演进趋势"
slug: "columnar-formats-orc-parquet-lance-in-ai-era"
date: 2026-11-17T23:20:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - AI Infra
tags:
  - Parquet
  - ORC
  - Lance
  - Vortex
  - 列式存储
  - Lakehouse
description: "从 200GbE 云网络与 GPUDirect Storage 带来的物理瓶颈倒挂出发，剖析 Apache ORC 2.2 与 Apache Parquet 2.11（Variant Shredding、CDC、FlatBuffers Footer 提案）的演进边界，深入拆解 Lance v2.2 的 MiniBlock/FullZip 与 Blob v2 内核，并研判 Vortex、Nimble、CMU F3 与 Paimon Blob 所代表的下一代格式趋势。"
draft: false
toc: true
math: true
---

把一台挂着 8 张 GPU、通过 GPUDirect Storage（GDS）直连 NVMe 阵列的训练服务器接入数据湖时，硬件账面看起来很宽裕：本地 DMA 显存直注能跑到 `40–120+ GB/s`。就算完全放在云上、没有本地盘缓存，靠基于 `io_uring` 的高并发下载器（比如慕尼黑工大的 AnyBlob），现代机型也能把 `100–200 Gbps` 的对象存储网络打满。

可真把数据按默认参数写成 Apache Parquet 或 ORC 放下去，两类再平常不过的 AI 作业很快就会把这套昂贵硬件卡在半路上。

先看随机采样和回表。推荐模型或表格训练经常要从 10 亿行语料里，按 `row_id` 随机捞出 1,024 条拼成一个 Mini-batch；向量检索召回 Top-100 之后，也要回表去取原始文本和图片。问题在于，Parquet 默认会把上万行甚至百万行压进一个个连续的 Data Page。你只想读其中一行，客户端却得把整块几十 KB 到几 MB 的压缩页拉下来解压，再沿着嵌套层级信息逐行往下数、跳过前面的记录。算下来，I/O 和 CPU 解码往往被放大了 10 倍到 100 倍。

另一类卡点出在超宽特征表和热卡喂数上。现代特征平台动辄维护 `5,000` 到 `20,000+` 列宽表，训练任务往往只读其中 20 列。可文件尾部的 Apache Thrift Footer 元数据动辄几十 MB，光反序列化这棵元数据树就要吃掉不少 CPU 周期。等数据块真读上来，Snappy 或 ZSTD 解压、变长偏移解析、字典查表又会把 CPU 核占满。本该借着 PCIe DMA 直接灌进 GPU 显存的数据流，因为 GPU 没法直接拆这种嵌套压缩页，只能退回缓慢的 CPU 中转路径。

把时间倒回十年前（2012–2014），ORC 和 Parquet 当年其实是顺应物理条件的工程典范。那时候磁盘只有 `100 MB/s`、网络只有 `1 Gbps`，CPU 相对宽裕，查询又大多是顺序全列聚合，把文件压小就是第一生产力（经典列存扫描解码墙的早期实验，可对照 [多核并行、主存连接与数据表示精读]({{< relref "2026-10-22-db-papers-parallel-joins-formats-and-networks.md" >}})）。放到今天，这套假设已经反了过来：**物理瓶颈不再是磁盘与网络带宽，而是 CPU 解码开销与随机定位成本**。文件格式本身，也因此迎来了一次十年少见的底层重塑。

![Parquet、Lance 与下一代列存格式的物理布局与硬件通路分野](/images/diagrams/db-columnar-formats-ai-era.svg)

---

## 一、传统双雄的分化与自救：ORC 2.2 与 Parquet 2.11+

看新兴格式之前，得先摸清传统两强走到 2026 年的真实位置。ORC 和 Parquet 出身于同一个列存时代，但近三年的生态走向已经拉开了很大距离。

### 1.1 Apache ORC：精良的“专精守成派”

脱胎于 Apache Hive 生态的 ORC，当年在工程细节上非常讲究。它按 Stripe 切分大块数据，内置每万行一组的轻量级 Row-Index 索引和原生 Bloom Filter。在纯 Java 离线批处理时代，它的扫描裁剪能力和压缩率常常不输甚至优于 Parquet。阿里云 MaxCompute 的 AliORC，正是在它的基础上叠加了 C++ Arrow 直读、异步预读和自适应字典编码改造出来的。

从 v2.0 走到 v2.2.0，ORC 社区依然在稳扎稳打地打磨内核：

- 在 v2.2.0 中，Java 与 C++ 双端库正式补齐了原生 `Geometry` 与 `Geography` 空间类型规范及读写实现；
- C++ 核心库持续现代化：`SortedStringDictionary` 用 Google `dense_hash_map` 替换 `std::unordered_map` 提速字典写入，还新增了免加载全量 Row-Group 索引的 Stripe 级统计直读 API。构建链同步升级到 CMake 3.25+ 与 Meson，Java 侧对齐 Java 21/25；
- 压缩控制更精细，开放了 ZSTD 压缩策略开关（`orc.compression.zstd.strategy`）。

但从生态格局来看，ORC 赢下了早期 Hive 时代的工程细节，却退出了开放湖仓与 AI 数据基座的主战场。在 Apache Iceberg、Delta Lake、Apache Hudi 与 Apache Paimon 四大表格式中，Parquet 已经确立了默认地位。PyArrow、DuckDB、Polars、DataFusion 这些 Python/Rust 新执行引擎，同样把 Parquet 当成事实标准。如今 ORC 更多用于平稳纳管存量 Hadoop/Hive 资产，或是特定云厂商的内部定制链路，新建绿地系统很少再把它作为默认底层格式。

### 1.2 Apache Parquet：湖仓霸主的“补丁式自我革新”

作为今天大数据生态的最大公约数，Parquet 反而没有停在原地。2024–2026 年是它规范演进最密集的一段时期，以 `parquet-format` 2.11.0 以及 Arrow、Java、Rust 生态的同步升级为代表，集中回应了半结构化数据、浮点向量、版本去重与宽表元数据等现实压力。

最受关注的是半结构化数据：`VARIANT` 逻辑类型与 Variant Shredding。以前把 Agent 轨迹日志或 API 返回的 JSON 塞进数仓，工程师只有两条难受的路。要么整段存成 `STRING`，每次查都要全量解析，也用不上列存裁剪；要么硬拆成刚性 `STRUCT`，上游只要多加一个字段，整张表的 Schema 就跟着报错。为此，`parquet-format` 2.11.0 正式把 `VARIANT` 纳入核心规范，并与 Apache Iceberg v3（通过 Table Format v3 协议原生声明）、Delta Lake 及 Spark 4.0+ 拉齐。即便遇到不认识新类型的旧 Reader，它也能安全降级为底层 `BYTE_ARRAY` 读出来。

`VARIANT` 本身把元数据和值分开存放，做成紧凑的二进制直查布局。而真正把查询速度拉高一个数量级的，是上层引擎配合的 **Variant Shredding（碎裂列化）**。做法很直观：引擎把经常被过滤或聚合的 JSON 高频字段自动抽出来，存成强类型的物理子列（`typed_value`、`object`、`array`），剩下千奇百怪的长尾字段则继续留在残余二进制载荷里。这样一来，JSON 数据既保留了 Schema 灵活性，又顺手吃到了列存的 Min/Max 跳数裁剪、字典压缩和局部列投影，不用每次把整条 JSON 都读出来。

顺着同一批规范更新，Parquet 还在另外四个方向补了短板：

1. 原生空间类型升级：2.11.0 同步将 `GEOMETRY` 与 `GEOGRAPHY` 升格为一等公民，业务层不必再自己手工打包 WKB 字节流。
2. 面向浮点向量的新编码：大模型常用的 FP32/FP16/BF16 Embedding 几乎每个数都带细微尾数差异，信息熵很高，传统字典编码和 RLE 基本压不动。但仔细看浮点数的二进制表示会发现，相近数值的符号位和指数位其实高度重复。`BYTE_STREAM_SPLIT` 正是把浮点数的各个字节拆成独立字节流再交给 ZSTD 或 Snappy，明显提升了压缩比。同时，社区也在推进引入 CWI 提出的 ALP（Adaptive Lossless Floating-Point），兼顾高速无损解压与随机访问潜力。
3. 应对数据集版本演化的内容分块：如果按固定行数切分 Parquet Data Page，在语料集开头插几条新样本就会让后面所有 Page 边界整体错位，块级去重也就失效了。Content-Defined Chunking（CDC，内容定义分块）改用列数据的滚动哈希来动态锚定分块边界，局部增删后，后续 Page 边界很快就能重新对齐。这项能力已经在 PyArrow 和 DataFusion 写入器中落地，也在 Hugging Face Xet 这类版本化 AI 数据存储里挑起了大梁。
4. 给万列宽表松绑的 Footer 提案：针对开头提到的几十 MB Apache Thrift Footer 解析开销，社区正在推动用 FlatBuffers 替换或补充历史 Footer。FlatBuffers 支持零拷贝按偏移直接取值，读少量列时不用再花几十毫秒把整棵元数据树反序列化进内存。

### 1.3 “打补丁”仍跨不过去的三道结构墙

尽管这套补丁工具箱相当丰富，Parquet 的底层骨架并没有变，依然是“大 Row Group + 整块黑盒压缩 Page + 页内交织的 Dremel R/D Level”。只要这副骨架还在，有三件事在不打破兼容性的前提下就很难根本解决。

第一是随机读放大的硬伤。压缩是按整块 Page 做的，随机捞单行就躲不开整页读取和整页解压。第二是大对象水土不服：把几 MB 的图片或音视频切片硬塞进 `BYTE_ARRAY` 列，既容易撑爆 Row Group 的内存缓冲，又没法像文件系统那样按字节偏移只读其中一小段。第三则是硬件通路错配：为 CPU 设计的页内嵌套解压流水线，和 GPUDirect Storage 想要的“NVMe 直通显存”天然拧着劲。

---

## 二、当代 AI 原生格式代表：Lance（v2.0 \(\rightarrow\) v2.2）内核拆解

正是对着 Parquet 修修补补也绕不开的这三处硬伤，Lance（由 LanceDB 团队主导的开源列存湖仓格式）干脆推倒了底层物理页的设计。从 v2.0 演进到 v2.2（`data_storage_version="2.2"`），它把目标定得很明确：用同一种文件格式，同时扛住随机采样、全表扫描、多模态大对象，以及向量、标量与倒排索引混合负载。

### 2.1 模块化结构编码：`MiniBlock` 与 `FullZip` 的双模权衡

在理解 Lance 的布局前，先看清传统 Parquet 为什么会被自己绑住。列存文件落盘时其实要回答两个独立的问题：一是“结构信息”（这一列哪些行为空、嵌套数组有几层、每行从哪开始），二是“值压缩”（整数怎么位打包、字符串怎么压缩）。Parquet 把这两件事捆死在同一个 Page 编码流水线里，牵一发而动全身。

Lance v2.x 把这两层拆开了。它单独抽象出一层可插拔的 **Structural Encoding（结构编码）**，专门规定 Arrow 数组的 Validity Bitmap、List Offsets 和 Repetition/Definition Levels 如何落盘。在此基础上，再按单值大小拆出两套互补的物理布局。

对于整型、浮点、布尔和短字符串这类小数据，如果逐行单独编码，元数据开销会吃掉压缩收益。因此 Lance 走的是 `MiniBlock` 布局：把一页切分成许多微小的自包含子块，每块装 2 的幂次条记录，压缩后体积严格控在 \(32\text{ KiB}\) 以内。页头同时放着一张极轻的长度与行数查找表，每块只占 2 字节，读文件时直接常驻内存。这样既保住了通用块压缩的压缩比，又把随机单行读取的 I/O 和解压惩罚锁死在不到 32 KiB 的小窗口里。

而当单行数据很大时（超过阈值如 \(\ge 32\text{ KiB}\) 的长文本、高维稠密向量或大型二进制对象），哪怕解压 32 KiB 里的邻居行也是白干活。Lance 对这类列切换成 `FullZip` 布局，采用逐值（Per-Value）紧致编码与打包：每个值独立编码，前面带控制字并配有精确偏移指针。随机访问第 \(i\) 行时，Reader 直接按偏移跳过去，只解码第 \(i\) 个值本身，不会连带解压相邻的第 \(i-1\) 或 \(i+1\) 行。

### 2.2 一步步追踪随机取行：为什么取第 10,000 行能快 68–100 倍？

把两种格式放进同一个具体场景里走一遍，差距会直观很多。假设桌面上有一张百万行的数据集，包含嵌套标签列 `tags: List<Struct<id, score>>` 和一列 1,536 维 FP32 向量（单行 `6 KiB`）。现在向量索引召回了第 `10,000` 行，需要回表拉出这两列。

先看 Parquet 怎么走。Reader 得先解析 Footer 找到对应的 Row Group 和 Column Chunk，再顺着 Offset Index 定位目标 Data Page。这些页通常是 `64 KiB – 1 MiB` 的压缩块。就算你只要第 `10,000` 行，它还是得把整块压缩页从磁盘或 S3 拉进内存，整页做 ZSTD 解压。更费劲的还在后面：为了把嵌套结构压平进一维字节流，Parquet 用一组叫 Dremel R/D Level 的标记位记录每个元素的空值与嵌套边界，而且把它们和值交织压在页内字节流里。CPU 无法一步跳到目标位置，只能从页首第 `0` 行一路解码计数，硬跳过前面 `9,999` 条嵌套记录，才算找齐第 `10,000` 行的起止边界。单次随机取行，很容易就招来几十倍到上百倍的 I/O 与 CPU 解码放大。

再看 Lance v2.2 的走法。对于短标量或 `tags` 这样的短嵌套列，Lance 把位打包后的 R/D Level 与控制字单独拆成了 **Repetition Index（重复索引）**。配合页头常驻内存的 2 字节 `MiniBlock` 长度与行数表，Reader 直接就能算出第 `10,000` 行落在哪个 `< 32 KiB` 的微块里，花 1–2 次 IOPS 精准拉取并只解压那一块。至于单行 `6 KiB`（或更大）的向量、长文本和 Blob 列，则直接命中 `FullZip` 的精确偏移指针，只拉取并解码第 `10,000` 行本身，连紧挨着的第 `9,999` 行和第 `10,001` 行都完全不碰。

早期的 Lance 为了换取这种 \(O(1)\) 随机读取能力，在纯文本列上的压缩率一度明显落后于 Parquet。到了 Lance v2.2，团队补进了更激进的压缩编码器组合，同时完善了嵌套字段演化与原生 Map 支持。按 LanceDB 官方发布的 v2.2 基准对照，它在文本密集型数据集上能把体积压到同等 Parquet 的约一半，全表顺序扫描追平乃至反超 Parquet。与此同时，随机行读取与多模态 Blob 检索依然维持比 Parquet 快 68 倍到 100 倍的优势。

### 2.3 Blob v2：把多模态大对象变成湖仓的一等公民

解决了标量和向量的随机定位，多模态团队还有一块更头疼的业务：图片、音频和视频。过去最常见的土办法，是“Parquet 里只存 S3 路径字符串，对象存储里散放几千万张小图”。这种方案上线没多久就会暴露两个麻烦：一列目录就被对象存储限流，版本回滚时又因为元数据和大文件分属两套系统，经常对不上账。

Lance v2.2 引入的 **Blob v2**，直接把非结构化大对象收进了列存表的事务边界内。它会按对象的实际字节大小，自适应选择四种存储语义。极小载荷直接内联（Inline）；中等大小的图片和音频自动聚合成大块（Packed），省掉 S3 小文件开销。超大对象落进独立区（Dedicated）；需要复用已有对象存储路径时，则支持外部挂载引用（External）。

读取路径也拆成两条，各干各的活。分布式训练按批喂数走高吞吐的 `read_blobs`。遇到视频抽帧、大模型权重切片拉取这类局部读场景，则改走 `take_blobs`，返回支持 `seek()` 的懒加载 `BlobFile` 句柄，不必为了取几帧画面把几 GB 的视频整条拖进主机内存。

---

## 三、2025–2026 下一代格式浪潮：五大不可逆转的技术趋势

把视野从 Lance 再拉开一圈，能看到过去两年 SIGMOD、VLDB 与 CIDR 上冒出了一批非常活跃的系统工作。无论是 Vortex、Meta Nimble、BtrBlocks / FastLanes、CMU F3，还是表格式侧的 Apache Paimon Blob，它们切入点不同，底层判断却高度一致。

| 格式 / 项目 | 主导方 / 学术出处 | 瞄准的核心痛点 | 关键技术解法 |
| :--- | :--- | :--- | :--- |
| **BtrBlocks & FastLanes/ALP** | TUM (SIGMOD 2023) & CWI (VLDB 2023 / SIGMOD 2024) | 200GbE 云网络下 ZSTD/Snappy 解压耗尽 CPU | 放弃黑盒通用压缩，改用采样驱动的**级联轻量编码**；SIMD 转置布局实现超千亿整数/秒解码与 ALP 浮点压缩 |
| **Vortex** | SpiralDB \(\rightarrow\) LF AI & Data 孵化 | S3-to-GPU 带宽浪费与编码扩展封闭 | 定位“文件格式界的 LLVM”；**压缩态直接过滤/投影计算（Late Decompression）**；实测 60 Gbps S3 直注 GPU |
| **Nimble（原 Alpha）** | Meta 开源 | ML 推荐系统 10,000+ 列超宽表与稀疏 Map | FlatBuffers 零拷贝元数据 + SIMD/GPU 友好的轻量块流式布局 |
| **F3** | CMU + 清华 + Wes McKinney (CIDR 2025 / SIGMOD 2025–2026) | 新编码落地需等全生态升级 3–5 年的“格式僵化症” | FlatBuffers 元数据内直接嵌**WebAssembly (Wasm) 解码器模块**，老引擎沙箱安全自举读取未知新编码 |
| **Paimon Blob Storage** | Apache Paimon (Data Evolution) | 既想保留 Spark/Trino/Parquet 生态，又想纳管多模态大对象 | **合表分文件**：标量列存 `.parquet`/`.orc`，`BLOB` 列分流至随机读优化的 `.blob` 文件 + DiskANN 向量索引 |

顺着这张对照表往下看，未来两到三年文件格式的演进其实收束在五条主线上。

### 趋势一：告别黑盒字节流压缩，转向“级联轻量编码 + 压缩态直接算”

当网络和 SSD 带宽突破数十 GB/s，先拿 ZSTD 把数据死命压成一团黑盒字节流，读出来再耗费大片 CPU 核还原成原始数组，已经成了算力负资产。BtrBlocks、FastLanes 和 Vortex 的思路很一致：写数据时先对样本做轻量采样，再动态拼出 `Dictionary -> Frame-of-Reference -> Bit-Packing` 或 `ALP` 这样的级联轻量编码链。

这样做多出来一个很实在的好处：数据在磁盘上依然保留着结构化的编码语义。执行引擎不用急着整页解压，可以直接在压缩态上做谓词过滤和位图裁剪（Late Decompression），甚至让硬件通道把轻编码块直接流式送进 GPU 显存。

### 趋势二：元数据零拷贝化（Thrift \(\rightarrow\) FlatBuffers）

不管是 Meta Nimble、CMU F3，还是 Parquet 社区正在推进的新 Footer 提案，在元数据上已经达成共识。超宽表时代，绝不能再把整个 Footer 全量反序列化成堆对象。FlatBuffers 允许引擎在内存映射或单次 Range Read 之后，按指针偏移在 \(O(1)\) 时间内只取出查询真正投影的那几列元数据。对上万列的宽表来说，这一改就能把首字节延迟从数十毫秒压回亚毫秒。

### 趋势三：用 Wasm 打破“格式升级死锁”（F3 的自描述思路）

传统文件格式迭代极慢，根源在于生态协调成本太高。任何一种新编码想落地，都要排队走完规范投票，再去重写 Java、C++、Rust、Python 四套读写库，最后还要等下游数仓集群慢慢升级。

F3 的解法很巧妙：直接把 WebAssembly（Wasm）字节码当作便携式兜底解码器，嵌进文件元数据里。这相当于给文件装上了“自带驱动的即插即用机制”。常见编码继续走本地原生 SIMD 编译核跑满吞吐，新出的长尾编码则走 Wasm 沙箱安全兜底，保证老引擎 100% 读得出来。文件编码的演化周期，也因此有机会从“以五年计”拉短到随时发布。

### 趋势四：逻辑一统、物理分流——结构化与 Blob 的“合表分文件”

从 Lance Blob v2 到 Apache Paimon Blob Storage，再到 MaxCompute Object Table，行业的落点越来越清楚。**逻辑上必须用同一份事务快照管住标量和多模态大对象，保证 ACID 回滚与血缘一致；物理文件层则要干脆分家。** 窄小的标量列继续享受高密度向量化列存编码，几 MB 到几 GB 的图、音、视频交给独立打包、支持按偏移 `seek()` 的 Blob 文件，谁也不拖累谁的缓存行和内存缓冲区。

### 趋势五：Table Format 与 File Format 从“二选一”走向“可插拔混编”

不少技术选型讨论习惯把 Iceberg / Paimon 和 Parquet / Lance / Vortex 放到对立面，其实它们管的是两层事。Table Format（表格式）负责跨多文件的事务快照、Time Travel、Deletion Vectors（用行级删除位图避免小更新重写整文件）以及多引擎 Catalog 治理。File Format（文件格式）负责的则是单文件内部的物理编码、硬件亲和度与局部寻址。

2025–2026 年最值得留意的架构变化，正是 Iceberg、Paimon 这类开放表格式开始接纳可插拔的底层物理载体。在同一套元数据控制面下面，分析型温冷分区继续放 Parquet，极热的 GPU 训练和特征随机回表分区则直接挂 Vortex 或 Blob/Lance 文件，不必为了一类负载推翻整座数据湖。

---

## 四、生产选型边界与成本拐点

落回真实生产环境，没有任何一种格式能在所有维度上通吃。判断什么时候留在 Parquet、什么时候该切向 Lance 或 Vortex，我更看重几条可量化的业务拐点。**如果 90% 以上的查询都是顺序大块聚合，且需要跨多个引擎共享，Parquet 的生态红利依然无人能敌。** 可一旦随机点查和回表比例超过 10%，或者单表嵌套与特征列数突破千列，情况就变了。同样，只要每行拖着多模态 Blob 导致 S3 小文件限流与解码 OOM 频发，也该认真引入新一代格式了。

结合 2026 年的生态成熟度，四类常见战场的选型边界其实很清晰：

1. 企业通用 BI 与多引擎 OLAP 湖仓共享：面向 Spark、Trino、StarRocks、Doris、Snowflake 或 DuckDB，首选 Apache Parquet。建议开启 Iceberg v3 + Parquet 2.11+ 的 `VARIANT` Shredding 来接管半结构化日志与 Agent Trace，对向量和浮点列打开 `BYTE_STREAM_SPLIT`。配合 Paimon Deletion Vectors 或 Iceberg 删除向量可以避开小更新重写大文件。如果语料集版本迭代频繁、每次只改一小撮样本，还可以评估开启 Arrow CDC 分块。
2. 存量 Hadoop/Hive 资产或深度绑定单一闭源数仓的内部表：原有的 ORC / AliORC 原地纳管就好，没必要为了统一格式付出高昂洗数成本。但面向跨引擎开放的新建数仓表，统一转向 Parquet 会省心得多。
3. 多模态大模型语料库、自动驾驶或具身智能非结构化流水线、向量检索与随机特征回表：这类场景首选 Lance（`data_storage_version="2.2"`），或采用 Apache Paimon（标准列走 Parquet，非结构化列走 Paimon `.blob` + DiskANN）。前者在 1–2 IOPS 随机取行、Blob 懒加载，以及和 PyTorch / Ray / 向量混合检索的开箱协同上更顺手；后者则更贴合已经重度依赖 Flink 流批一体入湖的团队。
4. S3 直喂 GPU 集群训练（面临 GPUDirect Storage 或 200GbE 带宽墙）以及万列级超宽稀疏特征表：值得重点压测 Vortex 或 Meta Nimble。前者看重压缩态直接过滤与高吞吐 S3-to-GPU 流式传输，后者面向超宽表的零拷贝元数据优化。如果受限于合规必须继续用标准 Parquet，记得调小 Row Group、强制写出 Page Index，并配一层本地 NVMe 缓存兜底。同时也要盯紧社区 FlatBuffers Footer 与 ALP 的合入进展。

---

> 参考资料与公开信息基线
> - Apache Parquet & Iceberg 演进：`apache/parquet-format` 2.11.0 规范（`VARIANT` 逻辑类型与 Shredding、`GEOMETRY`/`GEOGRAPHY`、`BYTE_STREAM_SPLIT`）· Apache Arrow PyArrow Content-Defined Chunking (CDC) 文档与 Hugging Face Xet 技术博客 · Parquet 社区 FlatBuffers Footer 讨论提案 · Apache Iceberg v3 规范（Variant 支持与 Deletion Vectors）。
> - Apache ORC 演进：`apache/orc` 2.0 / 2.1 / 2.2.0 发布说明（`Geometry`/`Geography` 支持、C++ `SortedStringDictionary` `dense_hash_map` 优化、Stripe Statistics API 与 ZSTD 策略）。
> - Lance 与多模态湖格式：Lance 官方格式规范与 LanceDB 工程发布（*Lance File Format v2 / v2.1 / v2.2*、`MiniBlock` / `FullZip` 结构编码、Repetition Index、Blob v2 语义及与 Parquet 基准对比）· Apache Paimon 官方 Blob Storage 与 Data Evolution 文档。
> - 下一代列存前沿研究与项目：*BtrBlocks: Efficient Columnar Compression for Data Lakes* (SIGMOD 2023, TUM) · *FastLanes* & *ALP: Adaptive Lossless Floating-Point Compression* (VLDB 2023 / SIGMOD 2024, CWI) · *AnyBlob: High-Throughput Cloud Object Storage Downloading* (TUM) · *F3: The Open-Source Data File Format for the Future* & *Towards Functional Decomposition of Storage Formats* (CIDR 2025 / SIGMOD 2025–2026, CMU / 清华大学) · Vortex (LF AI & Data / SpiralDB) · Nimble (Meta)。
