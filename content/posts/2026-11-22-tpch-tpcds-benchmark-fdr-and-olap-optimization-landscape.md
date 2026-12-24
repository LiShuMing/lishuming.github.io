---
title: "从 2026 TPC-H / TPC-DS 公开榜单拆解 OLAP 性能优化全景：FDR 密码、开源横评与论文脉络"
slug: "tpch-tpcds-benchmark-fdr-and-olap-optimization-landscape"
date: 2026-11-22T18:40:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - 分布式系统
tags:
  - TPC-H
  - TPC-DS
  - OLAP
  - MaxCompute
  - Hologres
  - StarRocks
  - DuckDB
  - Umbra
  - 查询优化器
  - 向量化执行
description: "从 2026 年 TPC-DS 100TB（MaxCompute QA 2.0、Tencent DLC）与 TPC-H 3TB/30TB（Hologres 4.1 / V1.3）公开 FDR 关键数字与 DDL 物理布局切入，横向剖析七大开源分析引擎的优化路线，并沿逻辑改写、代价优化与信息旁路传递、编码布局、执行微架构、Out-of-Core Spill 及 GPU 异构计算展开近三十年核心论文与工程脉络。"
draft: false
toc: true
math: true
---

翻开一份 TPC-H 或 TPC-DS 公开榜单，最抢眼的通常是首页顶上那行加粗的 QphH 或 QphDS 综合吞吐总分。不过数据库内核工程师看榜时，往往会先跳过去，直接翻开几十页的官方披露报告（Full Disclosure Report，简称 FDR）。比起总分，我们更常先盯住三组枯燥数字：集群总内存占原始数据量的比例、单机网卡带宽与分桶数，以及建表 DDL 写了 `PARTITIONED BY` 还是 `CLUSTERED BY + SORTED BY`。

原因很实在。百 TB 级分析查询动辄差出一两个数量级，背后靠的从来不是宣传口径，而是引擎怎样逐层化解四处硬约束。它们分别是磁盘和网络的搬运开销、CPU Cache 与内存带宽上限、多表连接时估不准的中间行数，以及多流并发下的长尾与内存硬顶。把 2026 年公开的 TPC-DS 100TB 和 TPC-H 3TB/30TB 标杆 FDR 拆开细看，每一条建表声明与硬件配比，都能对应到近三十年数据库内核演进的关键拐点。

---

## 一、先读懂 2026 公开 TPC-H / TPC-DS 榜单与 FDR 密码

TPC-H 和 TPC-DS 常常被放在一起提起，但站在内核视角看，两套基准考察的其实是两类不同能力：

| 维度 | TPC-H（22 条查询 + RF1/RF2） | TPC-DS（99 条查询 + 维护测试） |
| --- | --- | --- |
| **数据模型** | 8 张表，以 `lineitem` / `orders` 为中心的经典星型/链式结构 | 24 张表（多事实表 + 共享维度表），复杂雪花与多事实联合模型 |
| **SQL 形态** | 大比例扫描、复杂算术/`CASE`、相关子查询（Q2/Q17/Q20/Q21）、3–6 表 Join、实时批量增删（RF1/RF2） | 8–15+ 表 Join（Q17/Q25/Q64）、重度多分支 CTE（Q1/Q4/Q11/Q23/Q47/Q74）、`ROLLUP`/`GROUPING SETS`（Q5/Q14/Q67/Q70/Q80）、复杂窗口与 TopN、显著数据倾斜与 NULL |
| **核心瓶颈** | **执行引擎微观效率与布局**：扫描裁剪、SIMD 向量化、低基数字符串、Hash Join/Agg 局部性、子查询消除 | **优化器与系统鲁棒性**：大连接搜索空间、基数误差放大、CTE 共享权衡、跨节点信息传递、倾斜与超内存 Spill 稳定性 |

TPC 审计严禁使用物化视图，也不允许针对单条 SQL 预计算结果，但完全允许水平分区、分桶分布、物理排序聚簇、辅助索引和列存编码。把 2026 年现行及近年标杆的公开 FDR 摆在同一张表里，每一项硬件选型与 DDL 布局背后的工程意图都能看得清清楚楚：

| 公开榜单条目 | 基准与规模 | 性能与性价比（公开值） | 集群算力、内存与网络 | 存储与 DDL 物理布局（FDR 披露） |
| --- | --- | --- | --- | --- |
| **[MaxCompute QA 2.0 v5.57](https://www.tpc.org/5018)**（[FDR](https://www.tpc.org/results/fdr/tpcds/alibaba_cloud~tpcds~100000~alibaba_cloud_maxcompute~fdr~2026-08-19~v01.pdf)，2026-08-19，SF100000 现行 #2） | TPC-DS 4.0.0<br>**100 TB**（SF100000） | **133,518,293 QphDS**<br>20.36 CNY/kQphDS<br>三年总价 2,717,787 CNY<br>（Load 1,771.5s / Power 1,341.6s / Throughput 2,604.5s & 3,133.8s） | 1,600 CU Serverless：64 × `ecs.g9ae.8xlarge` Pod（AMD EPYC 9T95），标称 32 vCPU / 128 GB（可分配 25 CU），合计 **2,048 vCPU / 8,192 GB 内存**，网络 **16 Gbps** | 每 Pod 3,337 GB ESSD + MaxCompute Storage 179,650.56 GB（总 393,218.56 GB，存储比 **3.94**）；AliORC 事务内表（Standard 档计一副本压缩量）；**无 `PARTITIONED BY`**，24 表全用 `CLUSTERED BY + SORTED BY`（9 大表 1,600 Bucket，事实表多按 `item_sk` 分桶、按 `date/time` 排序；15 维表 1 Bucket） |
| **Tencent Cloud DLC（SuperSQL 1.0）**（TPC-DS 4.0.0，SF100000 现行 #1） | TPC-DS 4.0.0<br>**100 TB**（SF100000） | **653,611,141 QphDS**<br>11.04 CNY/kQphDS<br>总价 7,215,288 CNY | Intel Xeon 6983P-C 集群（**4,544 核/线程**），TencentOS Server 4.4 | 云原生湖仓高密度算力集群，单位核效能与性价比刷新 SF100000 纪录 |
| **[Hologres 4.1](https://www.tpc.org/3414)**（[FDR](https://www.tpc.org/results/fdr/tpch/alibaba_cloud~tpch~3000~alibaba_cloud_hologres~fdr~2026-06-26~v01.pdf)，2026-06-29，SF3000 现行 #1） | TPC-H 3.0.1<br>**3 TB**（SF3000） | **8,443,627.5 QphH**<br>（Power 8,789,205.2 / Throughput 8,111,637.4，8 流）<br>390.47 CNY/kQphH<br>总价 3,296,977 CNY（Load 00:20:31） | 69 容器（2 Gateway + 1 JobMaster + 1 MetaStore + 1 HoloMaster + 64 HoloWorker×16C/64G），合计 **1,040 vCPU / 4,160 GB 内存**，全 **100 Gbps**（F91 服务器，公开详情未披露 CPU 型号） | 22 节点 × 7,920 GB NVMe + Pangu V2.0 6,200 GB（+50 GB refresh 平文件）；**320 data shards**（每 Worker 5 Shard），按 `distribution_key` hash 均匀自动映射，表级无副本，冗余由 Pangu 多副本与纠删码承担 |
| **[Hologres V1.3](https://www.tpc.org/3384)**（[FDR](https://www.tpc.org/results/fdr/tpch/alibaba~tpch~30000~hologres~fdr~2022_10_20~v01.pdf)，2022-10-31，已过期里程碑） | TPC-H 3.0.1<br>**30 TB**（SF30000） | **27,865,885.7 QphH**<br>1,591.87 CNY/kQphH | 459 容器、**11,000 vCPU / 88,000 GB 内存**，网络 **25 Gbps** | **3,456 shards**（Table Group 共置），AliORC 列存 + 88 TB 内存热缓存，Pangu 管底层冗余 |

![2026 TPC-H / TPC-DS 公开 FDR 物理密码与 OLAP 引擎全栈优化图谱](/images/diagrams/olap-tpc-fdr-and-optimization-stack.svg)

把这四份 FDR 拆开细读，数字缝隙里藏着三条很有意思的工程线索。

第一条来自 MaxCompute 100TB 的建表布局。它干脆放弃了常见的 `PARTITIONED BY`，转而给 9 张大表设 1,600 桶（多按 `item_sk` 分桶、桶内按 `date/time` 排序），还把 15 张维表全部压成 1 桶。为什么这么配？

- **算力与分桶严格 1:1 对齐**：64 台 Pod 每台可分配 25 CU，总共 1,600 CU，9 张大表刚好全设成 1,600 Bucket，一个 Bucket 对齐一个 CU。这样做既避免了传统“按天分区 × 分桶”造出几十万小文件和元数据膨胀，也让单查询很快就能把 1,600 CU 跑满，没有明显长尾。
- **在 16 Gbps 窄网卡下靠分桶共置省流量**：每台 Pod 的网络带宽只有 16 Gbps（约 2 GB/s）。要是几张百亿级事实表（`store_sales`、`catalog_sales`、`web_sales`、`inventory`）在关联 `item_sk` 时全网 Shuffle，窄网卡很快就会被打满。全部按 `item_sk` 做哈希分桶（Hash Clustering）之后，同键记录原本就落在同一节点上，跨事实表与 `item` 的重关联直接退化为本地共置（Colocated）执行，网络压力大幅降了下来。
- **用桶内排序替代日期分区裁剪**：桶内按 `date/time` 排好序之后，配合 AliORC Stripe 头部记录的最小/最大值索引（Min/Max ZoneMap），不建静态日期分区也一样能跳过绝大多数无关时间块。而 15 张维表压成 1 个 Bucket，扫起来零碎片，Broadcast 时也省去了拼装。
- **仅靠 8 TB 内存扛 100 TB 原始数据（内存比仅 8%）**：比起纯内存硬扛的做法，MaxCompute 只用 8,192 GB 总内存加每 Pod 3.3 TB 本地 ESSD，就在 22 分钟内跑完了 99 条 100TB Power 查询。撑住这个成绩的，正是高压缩比列存、极少跨网 Shuffle，以及高效的本地 NVMe 缓存与超内存溢写（Out-of-Core Spill）。

第二条线索来自 Hologres 4.1（2026）与 V1.3（2022）的四年对照。2022 年 V1.3 跑 30TB 时用了 88 TB 内存（原始数据的 2.93×）和 25 Gbps 网卡。到 2026 年，4.1 跑 3TB 只用 4.16 TB 内存（原始数据的 1.39×）配 100 Gbps 网络，64 个 HoloWorker 均匀扛起 320 个 Shard（每节点 5 Shard）。更值得留意的是单流 Power（8,789,205）与 8 并发流 Throughput（8,111,637）几乎 1:1 持平，比值只有 1.08。这说明 8 路重并发和 Refresh 流混跑时，并发调度、锁粒度、100 Gbps 节点级 Shuffle 与 Pangu V2.0 存储吞吐都稳住了，几乎没有互相踩踏导致的长尾退化。

第三条线索则是规模经济学。在同一 100TB 赛道上，Tencent DLC 投入了约 2.2× 的高密核数（4,544 核 Intel Xeon 6983P-C，总价 721.5 万 CNY）。最终它跑出 4.9× 的 QphDS 总分（6.53 亿对比 1.33 亿），单位性价比也从 20.36 CNY/kQphDS 压低近一半，落到 11.04 CNY/kQphDS。这印证了一件事：在百 TB 级复杂雪花基准里，更大的内存驻留窗口加上新一代高带宽 CPU 核密度，跨过关键工作集拐点后能释放出非线性的吞吐与成本回报。

---

## 二、全景横评：七大开源分析引擎的优化路线图

从云数仓的公开 FDR 回到开源内核，各家引擎因为定位不同（单机嵌入式、分布式 MPP、批处理、湖仓联邦或 GPU 原生），面对这四处约束时各有侧重。把七个代表系统并排摆开，谱系会很清楚：

| 引擎 / 体系 | 执行模型 | 优化器核心 | 字符串与编码王牌 | 运行时过滤 / SIP | Join & Agg 微架构亮点 | Spill / 内存治理 |
| --- | --- | --- | --- | --- | --- | --- |
| **StarRocks** | C++ 向量化 + Morsel Pipeline | Cascades CBO + 分级 Join Reorder（Exhaustive/DP/Greedy/Outer） | **表级 Global Low-Cardinality 字典**（`int32` 贯穿全链路） | Join GRF（AVX2 `SimdBlockFilter`/Bitset/多列）+ **TopN & Agg TopN RF** | Range Direct Mapping Join、`SmallFixedSize`/`phmap`/Two-Level Agg、COW Column | Spillable HashJoin / Partitionwise Agg / Sort |
| **DuckDB** | C++ 向量化 + Morsel Pipeline | 规则 + DPccp / 启发式 Join Reorder + **General Unnesting** | **German String**（4B len + 4B prefix + 8B inline/ptr）+ 轻量列压缩 | MinMax / Bloom Dynamic Filter + 动态 TopN Filter | **Perfect Hash Join / Agg**（密集整型直查）、Radix Partitioned Join | 统一 Buffer Pool + 运行时压缩列溢写（ICDE'24 / VLDB'25） |
| **HyPer / Umbra** | **Umbra IR + LLVM 编译执行**（Flying Start） | **DPhyp** + 超大连接自适应 + **General Unnesting** | **German String**（首创者） | Sideways Information Passing + **Diamond Hardened Joins**（Lookup & Expand） | 代码生成算子融合（零物化寄存器传递）+ LeanStore 可变长页 | LeanStore Pointer Swizzling + 弹性 out-of-core |
| **Spark + Gluten (Velox) / Comet (DataFusion)** | JVM Tungsten Codegen → **C++/Rust Native 向量化卸载** | Catalyst RBO/CBO + **AQE（运行时自适应）** | Velox `StringView`（German String 风格）+ `LazyVector` + `VectorEncoding` | **DPP（动态分区裁剪）** + Runtime Bloom Filter + AQE 动态转 Broadcast | AQE 动态拆 Skew Join / 合并分区；Velox `MemoryArbitrator` 统一仲裁 | Shuffle 落盘天然容错 + Velox 分区 Spill |
| **ClickHouse** | C++ 向量化 + 极致 SIMD 特化 | 早期偏 RBO，新版 Analyzer v2 逐步引入 CBO | `LowCardinality(String)` + `COW<IColumn>` 零拷贝 | Primary Key 稀疏索引 + Skipping Index（MinMax/Bloom）+ `PREWHERE` | 两级哈希表、按 Key 宽度高度特化的 Agg/Join 实现 | External Sort / GroupBy / Join（传统强项在单宽表） |
| **Trino / Presto (Prestissimo)** | Java 向量化/字节码 → **Velox C++ Native Worker** | Cascades/Iterative CBO（侧重联邦外表统计） | Velox `StringView` + 字典/RLE 延迟解码 | **Dynamic Filtering**（Broadcast/Partitioned 下推至 Iceberg/Hive/Parquet） | 联邦外表并发 Split 调度 + 算子级本地内存管理 | FTE Exchange Spooling + Velox 内存仲裁 |
| **RAPIDS / Sirius / Crystal (GPU)** | CUDA SIMT 并行（`libcudf` / Block-at-a-Time 融合） | 复用宿主前端（Spark / DuckDB）经 **Substrait** 下发 | 定长列直接驻留 HBM；变长字符串仍是短板 | GPU 极速并行 Filter / Partition + 显存内管道驻留 | TB/s HBM 带宽吞吐；无分支算子提速显著 | RMM + **HBM → Host DRAM → NVMe** 三级溢写与 CPU Fallback |

有了这张总图打底，下面沿着逻辑改写、代价优化与信息旁路传递、编码与物化、执行微架构与 Spill，以及 GPU 异构前沿这五个层面，逐一拆开核心技术背后的论文原点与工程边界。

---

## 三、逻辑改写层：消除“根本不该发生的计算”

逻辑优化干的是代数等价变换的活：在查询还没碰到昂贵的物理扫描与网络 Shuffle 之前，先直接砍掉重复扫表、中间行数膨胀和多余排序。

### 3.1 相关子查询去关联：General Unnesting 与 Subquery-to-Window

TPC-H 的 Q2、Q4、Q17、Q20、Q21、Q22 与 TPC-DS 的 Q1、Q6、Q23、Q30、Q95 里到处都是相关子查询。所谓相关子查询，就是内层查询引用了外层当前行的列；要是按朴素的嵌套循环去跑，外层每来一行内层就得重算一遍，复杂度直接涨到 \(O(|R| \cdot |S|)\)。为了绕开这笔开销，业界沉淀出两条互补路线：

1. **通用去关联（General Unnesting，*Thomas Neumann & Alfons Kemper, "Unnesting Arbitrary Queries", BTW 2015*）**：传统数据库习惯给常见 SQL 模板写白名单规则，一旦碰上 `OR`、多层嵌套、`LIMIT`、非等值聚合或 `LATERAL` 就束手无策。Neumann 等人把任意相关子查询抽象为 Dependent Join（\(T_1 \bowtie_{\text{dep}} T_2\)），先抽取出外层去重后的关联域 \(D = \pi^{\text{distinct}}_{\text{corr}}(T_1)\)，再证明 \(D\) 可以沿着 Select、Project、Join、Outer Join、Agg、SetOp、Window 等所有关系算子机械下推到叶节点，化为普通等值 Join。HyPer、Umbra 与 DuckDB 都落地了这套框架。
2. **子查询转窗口函数（Subquery-to-Window，*Bellamkonda et al., "Enhanced Subquery Optimizations in Oracle", VLDB 2009*）**：拿 TPC-H Q17（`l_quantity < 0.2 * (SELECT avg(l_quantity) FROM lineitem WHERE l_partkey = p_partkey)`）和 TPC-DS Q1 / Q6 来说，哪怕先做了通用去关联，也还是得扫两遍超大事实表，再补一次大 Hash Join。只要识别出内外层读的是同一张表且关联键一致，直接改写成 `AVG(l_quantity) OVER (PARTITION BY l_partkey)`，整整一遍大表 I/O 和一次超大 Join 就都省掉了。

### 3.2 CTE 复用：物理代价决策而非盲目物化

除了子查询，TPC-DS 里超过三分之一的复杂查询（Q1/Q4/Q11/Q14/Q23/Q47/Q64/Q74/Q78/Q80）还会多次引用同一段公共表表达式（CTE）。*Amr El-Helw et al. (VLDB 2015, Greenplum Orca)* 早已证明，不管“永远内联”还是“永远物化”都是错的。盲目内联，一个 4 表 Join 的 CTE 引用 4 次就得重算 4 遍。盲目物化也有麻烦：要是分支 A 过滤 `year = 2000`、分支 B 过滤 `year = 2001`，物化复用会把过滤条件挡在外面。到了 MPP 集群里，下游要求的物理分布一旦冲突，还会凭空多出额外 Exchange 和内存阻塞。

因此 Orca 与 StarRocks 会把 CTE 拆成 `CTEAnchor / CTEProduce / CTEConsume`，放进 Cascades Memo（自顶向下搜索等价计划的缓存结构）里和内联方案同台比价。配套还会做列裁剪并集、谓词 `OR` 合并下推与最大 `Limit` 下推，同时设好编译保护阈值防止 Memo 爆炸。具体源码与推演见[《从 ORCA CTE Reuse 到 StarRocks ROLLUP 下推》]({{< relref "2026-10-25-orca-cte-reuse-starrocks-rollup-pushdown.md" >}})。Spark AQE 则在物理层往前走了一步，通过 `ReuseExchange` 直接复用相同子树的 Shuffle 产物。

### 3.3 聚合下推、ROLLUP 与常见等价改写

逻辑层还有三类高频改写，几乎每跑一套 TPC 基准都会反复派上用场：

- **聚合下推（Eager Aggregation，*Yan & Larson, VLDB 1995*）**：当可拆分的聚合（`SUM`/`COUNT`/`MIN`/`MAX`）挂在“亿级事实表 Join 维表”上方、且 Join 键被分组键覆盖时，先把部分聚合压到 Join 下面，能将事实表先压缩 1–2 个数量级。不过如果维表过滤极严、本来就能滤掉 99% 的行，反而先 Join 再聚合更快，所以现代优化器通常会先跑完逻辑 Join Reorder，再看缩减率拍板。
- **`ROLLUP / GROUPING SETS` 专项（TPC-DS Q5/Q14/Q18/Q27/Q67/Q70/Q80）**：传统 `Repeat/Expand` 算子会先把每行复制 \(K\) 倍再发进 Shuffle，网络流量跟着放大好几倍。现代引擎更倾向先按最细粒度预聚合再上卷，或者按代价直接改写成 `CTE + UNION ALL`。
- **其余高频等价改写**：比如等价类谓词派生（由 `a.k = b.k AND a.k > 10` 推导出 `b.k > 10`，让两侧都能做分区裁剪）、从复杂 `OR` 里提取公共下推谓词（专治 TPC-H Q19）、把 `RANK() OVER (PARTITION BY ... ORDER BY ...) <= 100` 变成带上限堆的 `PartitionTopN` 截断（攻克 TPC-DS Q67/Q70/Q86），以及把昂贵的字符串或算术投影上提到 `LIMIT N` 之后再算。

---

## 四、代价优化与信息旁路传递（SIP）：穿越基数估计的迷雾

逻辑层把多余计算清干净之后，就轮到基于代价的优化器（CBO）排连接顺序、挑物理算子了。可到了 TPC-DS 这种 8–15+ 表的雪花查询里，优化器迎面撞上两个老大难：搜索空间组合爆炸，以及基数估计误差一路放大。

### 4.1 Join Reorder 演进与 JOB 基准的警示

连接重排的搜索算法一共经历了四代演进。最早的 System-R（SIGMOD 1979）只搜索左深树。Cascades（Graefe 1995）用自顶向下的 Memo 加物理属性强制器，统一了逻辑与物理优化。随后 Moerkotte & Neumann 提出 DPccp（VLDB 2006）和 DPhyp（SIGMOD 2008）。它们只枚举有连接边相连的子图，并用超图原生支持含 Outer/Semi/Anti Join 的完整 Bushy Tree。到了 20+ 表以上的超大连接，Neumann & Radke（SIGMOD 2018）又用 Linearized DP / IDP 把规划耗时压进了毫秒级。

搜索算法越做越精，可 Viktor Leis 等人的里程碑论文 *"How Good Are Query Optimizers, Really?"*（VLDB 2015, Join Order Benchmark）泼了一盆冷水。他们实测发现，主流优化器挑出灾难性坏计划，90% 源于基数估计不准，而不是代价公式的权重没调好。只要属性独立性假设失效，多表连乘的误差就会按指数级放大。

工业界顺着这个结论分头补课。一手抓统计信息质量，补齐单列直方图、高频值（MCV）、多列相关性统计与运行时采样（比如 Umbra 的 *Aggregate Estimates*, VLDB 2021）。另一手引入类似 Spark AQE 的运行时自适应，等 Shuffle 落盘拿到真实字节数后，临场将 Sort-Merge Join 改成 Broadcast Hash Join、合并碎小分区或拆解倾斜大分区。

### 4.2 信息旁路传递（SIP）的学术演进：从 Yannakakis 到 Predicate Transfer 与 Diamond Joins

既然静态估出来的行数永远不可能百分百准，过去十年数据库优化领域形成了一项影响力很大的跨引擎共识——信息旁路传递（Sideways Information Passing，简称 SIP）。它的想法很朴素：与其把身家全押在静态 Join 顺序上，不如在运行时把小表筛出来的键集合压成轻量过滤器，尽早回推到事实表扫描端，把注定匹配不上的行挡在门外。

这条理论主线从 1981 年一路延伸到 2026 年，脉络非常整齐：

1. **理论原点（Yannakakis, VLDB 1981）**：对任意无环连接（涵盖绝大多数星型与雪花模型），先跑两轮半连接缩减删掉所有悬挂元组再做 Join，可以保证中间结果最坏情况只线性于输入与输出之和，达到实例最优。
2. **缓存友好 SIMD Bloom Filter（Putze et al., ACM JEA 2009）**：提出 `Blocked Bloom Filter`，把单次探测需要的几个哈希位全塞进同一条 256-bit 或 512-bit Cache Line 里。CPU 用一条 AVX2/NEON 指令就能并行查完 8 个 bit，大幅减少了随机访存造成的 L3 Cache Miss。
3. **LIP：Lookahead Information Passing（PVLDB 2017）**：证明在星型模型里，把所有维表造出的轻量 Bitvector 或 Bloom Filter 串成一条自适应过滤链提前滤事实表，几乎能抹平不同 Join 顺序之间的性能差距。
4. **Data-Induced Predicates（PVLDB 2019）**：把跨 Join 推导出来的 MinMax / Bloom 谓词下推到分布式集群的分区和列存文件块级裁剪，直接对应工业界 Databricks 的 DFP 与 Trino Dynamic Filtering。
5. **Predicate Transfer & RPT+（CIDR 2024 / VLDB 2026）**：把 LIP 从单事实表星型模型推广到任意多事实表雪花拓扑，用紧凑 Bloom Filter 模拟 Yannakakis 的前向/后向两轮半连接缩减；RPT+（VLDB 2026）进一步加上动态开销门控，防止在低过滤率查询上倒亏成本。
6. **Diamond Hardened Joins（Umbra, PVLDB 2024）**：针对容易爆中间结果的多对多菱形连接，把二元 Hash Join 拆成 Lookup（只查计数或指针，不立刻展开）和 Expand（延迟展开）两个可重排的物理子算子，在复杂菱形子图上挡住了中间膨胀。

回到工业界，StarRocks 把这套思路做成了 Global Runtime Filter，涵盖 AVX2 `SimdBlockFilter`、`BitsetFilter`、多列过滤和穿越 Outer Join。它还进一步补上了 TopN 与 Aggregate TopN Runtime Filter。Databricks DFP 以及 DuckDB/DataFusion 的 Parquet Page Index 动态下推，走的也是同一条路。回头看第一节 MaxCompute 100TB 的 16 Gbps 窄网卡，就能真切体会 SIP 的分量。当 `date_dim` 或 `item` 过滤出 1% 的键后，分桶共置加跨节点 Runtime Filter 会在扫描端直接掐掉 99% 的无关事实行。百 TB 级的网络带宽墙，就这样化成了单机几 MB 的布隆位图探测。

---

## 五、编码、物化与内存布局：让数据以最紧凑形态流动

优化器挑出好计划、Runtime Filter 拦掉了大部分废行之后，剩下的热数据就要跑进内存与 CPU 缓存里。这一层拼的是数据摆放得够不够紧致，以及能不能少搬、少解码。

### 5.1 延迟物化：从扫描层走向分布式全局（GLM）

列存数据库有个基本直觉：先别急着把整行几十个字段全解压出来，尽量拖到真正要用时再取。自 *Abadi et al. (ICDE 2007)* 奠定列存物化理论以来，延迟物化走过了三级跃迁：

1. **扫描层延迟物化**：先读过滤列算出位图或选择向量，只给命中的行解压投影列。比如 TPC-H Q6 的命中率只有约 ~2%，这一步就能省掉近 98% 的载荷列解码。
2. **执行期逻辑延迟载体**：Meta Velox 用 `LazyVector` 配 `SelectivityVector`，让非过滤列穿过多个 Filter 甚至 Hash Join 探测之后再按需物化，还能在 `Dictionary / Constant / Sequence` 编码态下直接求值。
3. **分布式全局延迟物化（Global Late Materialization, GLM）**：遇到宽表 `ORDER BY ... LIMIT N`，Sort/TopN 和跨节点 Shuffle 里只带着排序键和 `(_tablet_id, _row_id)` 跑，筛出最终的 \(N\) 行之后再精准回表点查，把宽表 Shuffle 的内存和带宽压低一个数量级。

### 5.2 字符串双雄：German String vs 全局低基数字典

在 TPC-H 和 TPC-DS 里，字符串比较、哈希与搬运常常吃掉 30%\~60% 的 CPU 时间。为了压低这笔大头开销，现代引擎演化出两条互补路线：

| 路线 | 代表引擎与论文 | 内存布局与核心机理 | 最优场景 | 局限与边界 |
| --- | --- | --- | --- | --- |
| **German String（16B 内联前缀字符串）** | **Umbra**（CIDR 2020 首创）、**DuckDB**、**Velox (`StringView`)**、**Arrow (`StringView`)** | 固定 16 字节：`[4B length][4B prefix][8B inline suffix 或 8B pointer]`；≤12B 短串完全内联零跳转；>12B 长串先比前 8 字节（length+prefix），99% 不等情况一条整型比较直接否决 | 通用变长字符串（无论高低基数）、无预先全局字典的湖仓外表、排序与前缀匹配 | 仍占 16B/行；极低基数重复维度列在 Shuffle 与哈希槽宽度上不如 4B 整型 |
| **全局低基数字典（Global Low-Cardinality Dict）** | **StarRocks**、**ClickHouse**、**Hologres**（列级字典） | 为低基数列维护字典编码，**把字符串列全程替换为定长 `int32`**，贯穿 Scan、Filter、HashJoin、HashAgg 与 Shuffle，直到最顶层才 `Decode` | 国家、品牌、品类、状态码等重复维度列：内存/Shuffle 缩减 4x–10x，哈希与比较退化为纯整型 SIMD | 高基数列（UUID、长文本）会字典膨胀失效；湖仓外部表需按块重映射或退化 |

理想形态并不是二选一，而是按列特征混用：低基数枚举维度走全局字典（全程 `int32`），中高基数变长字符串走 German String（`StringView`）。在列式内存所有权层，还要尽量省掉防御性深拷贝。ClickHouse 和 StarRocks 用的是带侵入式引用计数的 Copy-on-Write Column，Velox 与 Arrow 则靠 `Buffer::isUnique()` 实现就地复用。

---

## 六、执行微架构、Out-of-Core Spill 与 GPU 异构前沿

数据格式理顺之后，最后决定单核效率、集群并发和超内存稳态的，就是执行器微架构本身。

### 6.1 向量化 vs 编译执行的十年终局

自 MonetDB/X100（CIDR 2005）确立批向量化执行、HyPer（VLDB 2011）确立 LLVM 数据中心化代码生成以来，这两派争论了十几年。直到 *Kersten et al. (VLDB 2018)* 在同一框架下做完对照实验，争论才算有了定论：在 TPC-H 这类计算与访存并重的负载上，两派的峰值性能非常接近。编译执行在复杂算术表达式流水线融合上更省指令，但要背负编译延迟和调试复杂度；向量化则胜在显式 SIMD、批预取掩盖哈希探测内存延迟，以及自适应和 Spill 的工程可控性。

近几年两派也在彼此靠拢。编译派代表 Umbra 引入了 Flying Start——短查询先走极速自研后端毫秒级起步，大查询再异步切去 LLVM（详见[《Umbra 研究路线全景》]({{< relref "2026-09-04-dive-umbra.md" >}})）。大数据派 Spark 则借着 Gluten（Velox）和 Comet（DataFusion）走出 JVM GC 与弱 SIMD 的限制，转向 C++/Rust 原生向量化卸载。

### 6.2 Morsel-Driven 调度、哈希表微架构与大规模 Shuffle

进到单机多核与百机分布式执行层，有三处微架构设计直接影响吞吐和 P99 延迟：

- **Morsel-Driven 并行调度（*Leis et al., SIGMOD 2014*）**：工作线程数固定等于物理核数，每个线程动态领取细粒度数据块（Morsel，算完再偷取下一块）并尽量保持 NUMA 本地亲和。配合异步非阻塞 Pipeline，遇到 I/O 或背压挂起就立刻让出核，同时压住了单机倾斜和高并发上下文切换。
- **Hash Join / Agg 的四层微架构特化**：密集代理键（如 `d_date_sk`, `n_nationkey`）直接退化为数组下标直查（DuckDB `PerfectHash` / StarRocks `RangeDirectMapping`）；中型表用 SIMD 1-Byte Tag 分组（SwissTable / Velox 128B Bucket）或指针高 16 位 Salt 挡掉 99%+ 假阳性探测；超过 L3 缓存的巨表切入 Two-Level HashMap 配三阶段预取或协程 MLP；高基数局部预聚合则配自适应 Bypass，发现压不下去立刻直通（完整源码剖析见[《OLAP 引擎里的 Hash Table》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}})）。
- **大规模网络 Shuffle 稳态治理**：到了百机千核规模，要靠机内两阶段（节点级汇聚配 `LocalExchange` 保 1x 流量）、Broadcast 共享只读 HashTable，再加错峰发包、Credit 背压与 DCTCP/TLP，才能压住 Linux PPS 墙与多对一突发造成的 TCP Incast（深入原理与开源/云数仓横评见[《大规模集群下的 Shuffle 稳定性与高性能架构》]({{< relref "2026-11-22-large-scale-shuffle-stability-and-performance.md" >}})）。

### 6.3 固态硬盘时代的 Out-of-Core Spill：消除“性能悬崖”

就像第一节 MaxCompute 100TB FDR 展示的那样，用 8 TB 内存去扛 100 TB TPC-DS，能不能稳住不 OOM、同时不出现性能骤降，是百 TB 引擎的生死线。DuckDB 团队用两篇论文确立了 NVMe 时代的 Spill 范式。先是 *ICDE 2024* 的 *"Robust External Hash Aggregation in the Solid State Age"*，紧接着 *PVLDB 2025* 的 *"Saving Private Hash Join"* 又把这套思路补齐到 Hash Join。Velox 与 StarRocks 的演进方向也高度一致（详参[《深入 Hash Join：从内存哈希表到分区 Spill》]({{< relref "2026-08-26-dive-hash-join.md" >}})）：

1. **用 Radix 分区渐进溢写替代粗暴回退**：内存一吃紧，不再整张表粗暴落盘，而是按 Radix 分区逐个把冷分区压缩后列式写到 SSD 上，热分区留在内存里。这样性能会随着内存缩减平滑线性降级，不会突然跌进谷底。
2. **统一内存仲裁（Unified Buffer Pool / `MemoryArbitrator`）**：把持久数据缓存和临时算子内存放进同一个池子里动态抢占回收，充分发挥 NVMe SSD 的高并发 IOPS 与带宽。

### 6.4 当 TPC-H / TPC-DS 遇上 GPU 异构计算

聊完 CPU 与 NVMe，最后看看正在升温的 GPU 分析赛道。Crystal（SIGMOD 2020）量化指出，GPU 加速分析查询真正的红利，来自高出一个数量级的高带宽显存（HBM，TB/s 级）和超高线程并发对访存延迟的掩盖。眼下有两个代表工程正推动组合式 GPU 执行落地：一个是配了 UCX GPU Shuffle 的 RAPIDS Spark。另一个是 UW-Madison 与 NVIDIA 发表在 CIDR 的 Sirius，它复用 DuckDB 前端，经标准化查询计划中间格式 Substrait 下发到 `libcudf` 与 RMM。

不过把 SQL 搬上 GPU 绝不是银弹，工程上绕不开五道硬约束（详细拆解见[《CPU/GPU 异构计算中的 SQL/ETL 加速陷阱、算子设计与调度抉择》]({{< relref "2026-11-17-cpu-gpu-heterogeneous-sql-etl-survey.md" >}})）：

1. **PCIe 传输墙**：主机内存与显存之间的 PCIe 带宽远窄于 HBM，必须让整段 Sub-Plan 留在 HBM 里连贯执行，不能单算子来回拷数据。
2. **显存容量墙**：单卡显存有限，大查询必须靠 Pinned Host Memory 配合 HBM → DRAM → NVMe 三级溢写兜底。
3. **控制流发散与变长字符串**：大量条件分支和非规整长字符串会打碎 GPU 的并行效率。
4. **小表 Kernel Launch 延迟**：数据量太小时，启动 CUDA Kernel 的固定开销反而盖过计算收益。
5. **跨介质 CBO 建模**：要在 Cascades 优化器里引入与 `Distribution` 并列的 `DeviceTrait` 物理属性，把搬运收益算清楚，并在不划算时安全 Fallback 回 CPU。

---

## 七、内核工程师实战 Checklist：瓶颈定位与反例边界

遇到一条跑慢的 TPC-H 或 TPC-DS 风格复杂查询，顺着下面这张“症状 → 机制 → 反例边界”表自顶向下排查，大多能定位到 90% 以上的根因：

| 观察到的瓶颈现象 | 优先检查的优化机制 | 必须警惕的反例与失效边界 |
| --- | --- | --- |
| **大表跨机 Shuffle 占满窄网卡** | Hash Clustering / Table Group Colocation（对齐 CU/Shard）+ 桶内 `SORTED BY`；维度表 1 Bucket + 节点级共享 Broadcast | 过度细碎的 `PARTITIONED BY × Bucket` 会引爆小文件与元数据，反而不如单一高基数分桶 + 桶内排序 |
| **同一大表被扫多遍** | 相关子查询转 Window（Q2/Q17）；CTE Reuse + 谓词/列并集下推（TPC-DS Q4/Q23/Q64） | 消费者谓词高度互斥或分布要求冲突时，强制 CTE 复用反而引发全扫与额外 Exchange |
| **多表 Join 中间结果爆炸** | Join Reorder（DPhyp/DP/UKFK）；直方图与多列统计；**Global Runtime Filter / DFP / Predicate Transfer**；AQE 动态转 Broadcast | Build 侧太大或过滤率极低时，RF 自身构建与探测开销会反噬；必须设体积门控与动态 Bypass |
| **大宽表或字符串查询 CPU 吃满** | **Global Low-Cardinality 字典** / **German String**；扫描与全局延迟物化（GLM）；表达式复用与谓词重排 | 高基数字符串建全局字典会膨胀退化；刚编码完立刻 Decode 纯属负收益 |
| **GroupBy / Rollup 慢或爆内存** | `PushDownAggregate`（先 Join Reorder 再决策）；GroupingSets 预聚合下推或改写 `UNION ALL`；Two-Level HashMap；Adaptive Streaming PreAgg | 高基数 GroupBy 强制 Local 预聚合会 1:1 透传并撑爆内存，必须允许自适应直通 |
| **TopN / Ranking Window 耗时高** | `PartitionTopN` 下推；`TopN / Agg TopN Runtime Filter`；重表达式上提；GLM 延迟回表 | `ORDER BY` 列无序且 `LIMIT` 很大时，TopN RF 收敛慢，需防背压拖慢 Scan |
| **多流并发或单节点长尾拖死 P99** | Morsel 动态切分 + `LocalExchange`；Skew Join（MCV/NULL 拆 Broadcast + Shuffle）；错峰发包防 Incast | 区分“分区倾斜”与“值倾斜”：单值热点靠盲目加并发反而让热点更尖 |
| **10TB–100TB 查询 OOM 或性能断崖** | Radix 分区渐进 Spill + 统一内存仲裁 + 压缩列式溢写 | Spill 只保不 OOM，不代表延迟可接受；优先靠分桶共置、RF 与聚合下推压小状态 |
| **尝试 GPU 加速却比 CPU 更慢** | 核查是否整段 Sub-Plan 驻留 HBM；检查 PCIe H2D/D2H 占比、数据规模与变长字符串/UDF 发散 | 小数据量、频繁 Fallback、非规整长字符串应坚决留在 CPU 向量化执行 |

## 八、结语：读懂 OLAP 演进的一条总账

把四份 2026 公开 FDR 和近三十年论文放回同一张坐标纸上，能看出一条很朴素的主线：OLAP 性能演进从来不是某一个算法的单点突破，而是一直在把昂贵层次的开销搬到便宜层次去付。

建表物理共置和桶内排序用来消掉跨机 Shuffle，让 16 Gbps 窄网卡也能扛住 100TB。General Unnesting、Subquery-to-Window 与 CTE 代价决策在逻辑层直接删掉冗余表扫描。SIP 与 Runtime Filter 在扫描端替 Join Reorder 兜底，全局字典和 German String 紧贴 L1/L2 Cache 抠单核效率。到了最后，再靠 Morsel 调度与 Radix 渐进 Spill，在 8% 内存比和多流重并发下守住不崩盘的底线。

以后再看到一份亮眼的基准成绩单，不妨先算清“内存比、网卡带宽、分桶布局与多流衰减比”这四笔账，再顺着这五层优化链路往回拆。到那时，单一跑分数字就很难再带着你走，你能直接摸到一套引擎真正的物理边界与含金量。

---

> 公开基准与核心参考文献
> - TPC 官方公开榜单与 FDR：
>   - Alibaba Cloud MaxCompute Query Accelerator 2.0 v5.57 — [TPC-DS 4.0.0 SF100000 (#5018)](https://www.tpc.org/5018) · [Official FDR PDF](https://www.tpc.org/results/fdr/tpcds/alibaba_cloud~tpcds~100000~alibaba_cloud_maxcompute~fdr~2026-08-19~v01.pdf)（2026-08-19）。
>   - Tencent Cloud Data Lake Compute (SuperSQL 1.0) — TPC-DS 4.0.0 SF100000（653,611,141 QphDS@100000GB，11.04 CNY/kQphDS）。
>   - Alibaba Cloud Hologres 4.1 — [TPC-H 3.0.1 SF3000 (#3414)](https://www.tpc.org/3414) · [Official FDR PDF](https://www.tpc.org/results/fdr/tpch/alibaba_cloud~tpch~3000~alibaba_cloud_hologres~fdr~2026-06-26~v01.pdf)（2026-06-29）。
>   - Alibaba Cloud Hologres V1.3 — [TPC-H 3.0.1 SF30000 (#3384)](https://www.tpc.org/3384) · [Official FDR PDF](https://www.tpc.org/results/fdr/tpch/alibaba~tpch~30000~hologres~fdr~2022_10_20~v01.pdf)（2022-10-31，已过期）。
> - 查询改写、优化器与信息旁路传递（SIP）：Yan & Larson (*VLDB 1995*, Eager Aggregation) · Graefe (*1995*, Cascades) · Moerkotte & Neumann (*VLDB 2006* DPccp / *SIGMOD 2008* DPhyp) · Bellamkonda et al. (*PVLDB 2009*, Subquery-to-Window) · Neumann & Kemper (*BTW 2015*, General Unnesting) · El-Helw et al. (*PVLDB 2015*, Orca CTE) · Leis et al. (*PVLDB 2015*, JOB) · Neumann & Radke (*SIGMOD 2018*, Large Joins) · Yannakakis (*VLDB 1981*) · Putze et al. (*ACM JEA 2009*, Blocked Bloom) · Zhu et al. (*PVLDB 2017*, LIP) · Kandula et al. (*PVLDB 2019*, Data-Induced Predicates) · Yang et al. (*CIDR 2024* Predicate Transfer / *VLDB 2026* RPT+) · Birler et al. (*PVLDB 2024*, Diamond Hardened Joins).
> - 执行微架构、Spill 与 GPU 异构：Boncz et al. (*CIDR 2005*, MonetDB/X100) · Abadi et al. (*ICDE 2007*, Materialization) · Neumann (*PVLDB 2011*, HyPer Codegen) · Leis et al. (*SIGMOD 2014*, Morsel-Driven) · Polychroniou et al. (*SIGMOD 2015*, SIMD) · Kersten et al. (*PVLDB 2018*, Compiled vs Vectorized) · Neumann & Freitag (*CIDR 2020*, Umbra & German String) · Shanbhag et al. (*SIGMOD 2020*, Crystal) · Pedreira et al. (*PVLDB 2022*, Velox) · Kuiper et al. (*ICDE 2024* External Hash Agg / *PVLDB 2025* Saving Private Hash Join) · UW-Madison & NVIDIA (*CIDR*, Sirius).
