---
title: "StarRocks 实现原理与源码深度分析：从 CBO、Pipeline 到湖仓一体"
slug: "starrocks-architecture-and-internals"
aliases:
  - "/2026/08/09/源码starrocks-实现原理与源码深度分析从-cbopipeline-到湖仓一体/"
date: 2026-08-09T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
tags:
  - StarRocks
  - OLAP
  - 查询优化器
  - 向量化执行
  - 湖仓一体
description: "基于 StarRocks 源码，系统分析 FE/BE 架构、CBO、MPP Pipeline、主键表、数据湖、物化视图与存算分离的实现原理。"
draft: false
toc: true
---

如果你在线上排查过一条跑得特别慢的分析 SQL，大概会有很深的体会。同一个集群、同一批数据，有时候千万行关联不到半秒就能返回。可一旦写法没踩对、或者分桶没对齐，查询就会在磁盘读取、跨机网络传输和线程排队里卡上几十秒。

一条分析查询到底快不快，从来不是由“实时 OLAP”的标签决定的。拆开 StarRocks 的源码会发现，它在架构上做了非常明确的切分。Java 写的 FE（Frontend）集中负责查询规划和元数据协调；C++ 写的 BE/CN（Backend / Compute Node）扛下全向量化列式计算和节点内 Pipeline 调度。最下面再通过统一执行层，同时对接内表（Shared-Nothing / Shared-Data）和外部数据湖。只有这四层配合着把磁盘扫描、跨网 Shuffle 和线程阻塞一起压下来，亚秒级查询才能站得住脚。

![StarRocks 从 SQL 到存储的四层路径](/images/starrocks-architecture-flow.svg)

顺着图里的四层往下走，一条 SQL 的完整生命历程就很清楚了。第一层是 FE 规划，请求经过 `StmtExecutor` 进入规则改写（RBO）、Memo/CBO 代价搜索和物理改写，最后切成 `PlanFragment`。第二层是调度部署，由 `Coordinator` 生成 `ExecutionDAG`，通过 Thrift RPC 下发给计算节点。第三层是 BE/CN 执行，`FragmentExecutor` 按并行度（DOP）展开 `Pipeline` 和算子。最下面则是存储底座，分别承接 Shared-Nothing、Shared-Data 以及 External Catalog。

接下来，我围绕查询引擎、存储与数据模型、数据湖与存算分离这三条主线，顺着源码把每一层的真实设计取舍拆开聊聊。文章对应的源码基线和上游目录迁移清单，统一附在文末方便对照翻查。

## 一：StarRocks 概览

在深入单个模块之前，先看清楚 StarRocks 处于整个数据栈的什么位置。它用列式存储（Columnar Storage）、批量向量化执行和分布式代价计划来组织分析查询。写进来的是 Kafka/Flink 的实时流或 S3/HDFS/Spark 的离线批，上层承接 BI 报表、Ad-hoc 探查和实时应用。与此同时，它还能直接联邦查询 Hive、Iceberg、Hudi、MySQL 和 Elasticsearch 等外部数据源。

内表与外表虽然共用同一套 SQL 解析和 CBO 优化器，背后的物理代价边界其实完全不同。内表可以精准掌控分桶方式、主键索引和冷热布局；直接查数据湖虽然省掉了数据导入，却要自己扛下远程文件枚举、Delete File 合并以及本地缓存未命中的开销。

```text
实时写入：Kafka / Flink ─┐
                         ├──▶ StarRocks 实时湖仓 ──▶ Dashboard / BI 报表
批量写入：S3/HDFS/Spark ─┘              │            Ad-hoc / Data Apps
                                        │
                                        └── 联邦查询 ──▶ Hive / Iceberg / Hudi
                                                        MySQL / Elasticsearch / ...
```

### 技术演进与开源生态

要理解 StarRocks 源码里不少命名和概念的由来，得先看它的技术谱系。它的设计源头可以一路追溯到 Google Mesa，经由百度内部实现和早期开源版本一步步分叉演进过来：

```
Google Mesa 
    │
    ▼
Baidu Mesa (百度内部实现)
    │
    ▼
Baidu Palo (~-2017) — 百度内部 OLAP 引擎
    │
    ▼
Apache Doris (2018) — 百度开源，捐赠给 Apache 基金会
    │
    ▼
DorisDB (2019-2021) — 在 Doris 基础上增强的商业化产品，后因 Apache 项目商标与命名规范更名为 StarRocks
    │
    ▼
StarRocks (2021.06) — 从 Doris 分支，独立开源项目

```

从 2021 年 6 月以 Apache 2.0 协议独立开源（GitHub Star 10k+）以来，StarRocks 几乎每一年都啃下了一块核心内核重构。2022 年发布的 V2.0 引入了 CBO 优化器和 Pipeline 执行引擎。2023 年的 V3.0 带来了存算分离（Storage–Compute Disaggregation）和异步物化视图。2024 年的 V3.1/V3.2/V3.3 持续补齐存算分离和成本优化。到了 2025 年的 V3.4/V3.5/V4.0，重心则转向 AI Native、增量物化视图和商业化能力。

各个大版本的核心特性演进可以参考[StarRocks 功能特性对比](https://docs.starrocks.io/zh/docs/introduction/feature_difference/)，整体脉络如下：

| 版本 | 发布时间 | 核心 Feature | 技术价值 |
|------|------------|--------------|------------|
| **V1.0** | 2021 H2 | 全向量化执行（Vectorized Execution）引擎、MPP 架构 | 奠定高性能基础，向量化覆盖所有核心算子 |
| **V2.0** | 2022 H2 | CBO 优化器、Pipeline 引擎、Primary Key 表 | 引入 Cascades 风格优化器，Pipeline 化执行 |
| **V3.0** | 2023 H2 | 存算分离架构、异步物化视图、湖仓一体 | 架构级重构，支持 Shared-Data 模式 |
| **V3.1~3.5** | 2024~2025 | Group Commit、File Bundling、Warehouse 管理 | 存算分离功能完善，云原生能力增强 |
| **V4.0** | 2025.12 | Incremental MV、Automatic tablet splitting、Vector Index、AI Native | 聚焦于商业化、数据的新鲜度、性能及AI Native |

在发版节奏上，社区大约每 4 个月推出一个 Minor 版本（如 3.1/3.2/3.3），常规 Release 版本保持 2~3 周一次的节奏。具体规则可查[StarRocks 版本生命周期与发布策略](https://docs.starrocks.io/docs/developers/versions/)。

顺带提一下它的生态版图。除了开源社区本身，市面上围绕 StarRocks 形成了多家商业化和云托管形态。需要注意的是，商业托管产品常常会在开源内核之外叠加自研特性，落地评估时最好把开源代码仓库的能力和云厂商封装接口分开核对。

| 实体                                                                                                      | 角色    | 说明                                |
| ------------------------------------------------------------------------------------------------------- | ----- | --------------------------------- |
| **StarRocks 开源社区**                                                                                      | 开源项目  | Apache 2.0 协议，GitHub star 数 11k+ |
| **CelerData（北美）**    | 商业化公司 | StarRocks 创始团队创立，提供云服务，专注于北美业务    |
| **MirrorShip（APAC）** | 商业化公司 | 亚太地区商业化运营实体                       |
| **阿里云 EMR Serverless**                                                                                  | 云服务集成 | StarRocks 作为 EMR 可选组件，提供托管服务      |
| **火山引擎/腾讯云/华为云**                                                                                        | 云服务集成 | 其他三方商业化平台；                        |

如果你希望快速对照官方梳理的七大产品特性，也可以直接查阅官方文档里的专题说明：[MPP 分布式执行框架](https://docs.starrocks.io/zh/docs/introduction/Features/#mpp-%E5%88%86%E5%B8%83%E5%BC%8F%E6%89%A7%E8%A1%8C%E6%A1%86%E6%9E%B6)、[全面向量化执行引擎](https://docs.starrocks.io/zh/docs/introduction/Features/#%E5%85%A8%E9%9D%A2%E5%90%91%E9%87%8F%E5%8C%96%E6%89%A7%E8%A1%8C%E5%BC%95%E6%93%8E)、[存算分离](https://docs.starrocks.io/zh/docs/introduction/Features/#%E5%AD%98%E7%AE%97%E5%88%86%E7%A6%BB)、[CBO 优化器](https://docs.starrocks.io/zh/docs/introduction/Features/#cbo-%E4%BC%98%E5%8C%96%E5%99%A8)、[可实时更新的列式存储引擎](https://docs.starrocks.io/zh/docs/introduction/Features/#%E5%8F%AF%E5%AE%9E%E6%97%B6%E6%9B%B4%E6%96%B0%E7%9A%84%E5%88%97%E5%BC%8F%E5%AD%98%E5%82%A8%E5%BC%95%E6%93%8E)、[智能的物化视图](https://docs.starrocks.io/zh/docs/introduction/Features/#%E6%99%BA%E8%83%BD%E7%9A%84%E7%89%A9%E5%8C%96%E8%A7%86%E5%9B%BE)和[数据湖分析](https://docs.starrocks.io/zh/docs/introduction/Features/#%E6%95%B0%E6%8D%AE%E6%B9%96%E5%88%86%E6%9E%90)。不过文档偏产品视角，下面我们直接进到架构和源码里，看看这些模块是怎么咬合在一起的。

## 二：架构解析

沿着上面的整体印象往下拆，StarRocks 集群里常驻的其实就两类核心进程：FE 负责全局元数据与查询规划，BE 或 CN 负责实际的数据读写与计算。

从工程职责看，FE 更像控制面（Control Plane），BE/CN 更像数据面，但它们并不是传统数据库里“SQL 层和存储层”的简单两半切分。特别是切换到 Shared-Data 存算分离模式后，改变的不只是进程名字，整套数据持久化、缓存命中与故障恢复路径都会跟着变。

![StarRocks Shared-Nothing 存算一体与 Shared-Data 存算分离架构对比](/images/diagrams/aug-opt-starrocks-shared-data.svg)

先对照源码，把 FE 和 BE/CN 各自负责的边界理清楚：

| 组件 | 核心职责 | 关键源码 |
|------|----------|----------|
| FE 会话与语句入口 | MySQL/HTTP 会话、语句分派、重试、结果返回、Profile 汇总 | [`StmtExecutor.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/StmtExecutor.java) |
| FE 元数据与控制面 | Catalog、Database、Table、节点、事务、Warehouse 等全局状态 | `GlobalStateMgr`、`MetadataMgr`、`WarehouseManager` |
| FE 查询规划 | AST 分析、逻辑计划、CBO、物理计划、Fragment 切分 | `StatementPlanner`、`QueryOptimizer`、`PlanFragmentBuilder` |
| FE 分布式协调 | 选择执行节点、生成 Fragment Instance、下发、收集状态 | [`DefaultCoordinator.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/DefaultCoordinator.java) |
| BE/CN Runtime | Query/Fragment 上下文、内存与资源组、Runtime Filter、Exchange | `be/src/runtime/`、`be/src/exec/pipeline/` |
| BE 本地存储 | Tablet、Rowset、Segment、索引、Compaction、主键更新 | `be/src/storage/` |
| CN Shared-Data | Lake Tablet、版本化元数据、Txn Log、对象存储与 Cache | `be/src/storage/lake/` |

翻看代码时，有一个常见误解值得先点破。很多人习惯把 FE 当成“纯元数据进程”，其实 **FE 本身也能执行极少数可短路的查询**。在 `StmtExecutor.handleQueryStmt()` 里，引擎会先调用 `canExecuteInFe` 做判断，只有不满足短路条件的正常 OLAP 查询，才会构造 `DefaultCoordinator` 并把 Fragment 部署到 BE/CN 上。把 FE 看作纯控制面便于入门理解，但看源码时别把它当成绝对限制。

### 存算一体（Shared-Nothing）与存算分离（Shared-Data）

确定了 FE 和计算节点的分工后，下一步就要看数据放在哪里。StarRocks 提供了两种截然不同的部署形态。

早期的 **Shared-Nothing（存算一体）** 很经典。每个 BE 节点同时握着 CPU、内存和本地磁盘，数据以分片副本的形式散落在各台 BE 的本地盘上。查询进来时，引擎以 MPP（Massively Parallel Processing）方式多机并行执行。它的好处非常直观，计算就在本地数据旁边发生，网络开销小，天然适合追求低延迟、高吞吐的 OLAP 查询。短板同样明显：单机磁盘容量成了硬天花板，计算和存储绑在一起没法独立扩容，每次加减节点还得忍受耗时耗 I/O 的数据重分布（Rebalance）。

为了解开这层绑定，V3.0 引入了 **Shared-Data（存算分离）**。持久化数据全部下沉到 S3、OSS 这类共享对象存储里，计算节点换成 CN，可以按需弹性增减，并用 Warehouse 概念切出彼此隔离的多套计算集群。热数据访问则靠节点上的本地缓存层（Local Cache，目前以单机本地缓存为主，Global Cache 仍在演进中）来提速。

不过，读 Shared-Data 架构时也要避开另一个字面误解。大家常说 CN 是“无状态计算节点”，这其实是逻辑层面的说法。CN 虽然不握有数据的唯一持久副本，但机器的内存和本地盘里依然挂着 Data Cache、Tablet Metadata Cache、主键索引缓存，以及正在跑的事务状态。它之所以能随时被替换，是因为权威数据和版本记录都能从对象存储重建，而不是机器本身空空如也。从社区近年的投入看，Warehouse 隔离、弹性伸缩和对象存储优化明显都在往存算分离倾斜，这也是整个云数仓演进的大方向。

## 三：数据模型与存储

明白了节点怎么摆，接下来看数据在磁盘和内存里怎么组织。写表设计时，很多人习惯一上来就纠结分多少个桶、怎么建索引。其实更合理的顺序是反过来的：先想清楚业务需要哪种表语义（是追加明细、预聚合还是实时更新），因为表模型直接决定了索引结构、版本管理和后台合并（Compaction）的代价，后面才能谈分区分桶。

### 数据组织层级与分区分桶

StarRocks 的存储分层像一套俄罗斯套娃，但 FE 眼里看到的逻辑布局，和 BE/CN 磁盘上真正读写的物理结构，必须分开来看。混淆了 Partition、Tablet 和 Rowset 这几层的职责，调优时就很容易错估分桶、更新和合并的真实开销。

![StarRocks FE 元数据层级与 BE/CN Tablet-Rowset-Segment 列存组织](/images/diagrams/aug-opt-starrocks-tablet-storage.svg)

逻辑上，一张表先按分区键（Partition Key）水平切成多个 Partition。Range Partition 按日期等连续范围切分，支持 `date_trunc`、`time_slice` 等表达式；List Partition 按离散枚举值切分，支持多列和 GeneratedColumn 表达式。每个 Partition 内部，再按分布策略打散成若干 Bucket，每个 Bucket 对应一个 **Tablet**。Tablet 是 StarRocks 最小的物理存储与调度单元，通常建议单个控制在 10GB 左右，均匀分布在不同的 BE 节点上。

把数据打散到 Bucket 时有三种分布策略可选。最常用的是 Hash Distribution，按哈希值把数据摊匀。如果业务不关心分布列，可以直接用 Random Distribution。面对多租户容易出现数据倾斜的场景，则可以用 Range Distribution，按 Key 范围切分并支持自动分裂和合并。在 Shared-Data 模式下，建表如果不显式指定分布方式，现在会默认选它，细节见后文存算分离中的 Range Tablet 部分。

落实到代码里，FE 中的 [`OlapTable`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/catalog/OlapTable.java)、`Partition`、`PhysicalPartition`、`MaterializedIndex` 和抽象 `Tablet` 管的是 Catalog 视角的元数据布局。真正落地做版本选择和列存读取的，是 BE 里的 [`Tablet`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/tablet.h)、[`Rowset`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/rowset/rowset.h) 和 [`Segment`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/rowset/segment.h)。

当一条查询落到存储层时，`TabletReader` 会先挑出当前版本可见的 Rowset，每个 Rowset 再打开对应的 Segment Iterator。查询里的过滤谓词会尽量下推到 Zone Map、Bitmap 和 Bloom Filter 等索引层，先筛掉无关数据块。最后，引擎只解码命中的列页（Column Page），直接拼成列式批数据 `Chunk` 往上送。所以 StarRocks 说的“列存”不只是磁盘排布，而是从解码、表达式计算到网络交换一路保持列式批处理。

### 三种表模型：聚合表、明细表与主键表

理清了 Tablet 到 Segment 的物理骨架，再看跑在这套骨架上的三种表模型，就能一眼看出它们的代价差在哪里。

第一种是**聚合表（Aggregate Table）**。它沿袭了 Google Mesa 里的 Rollup 思路，思路接近 ClickHouse 的 AggregatingMergeTree，核心是在写入和后台合并时自动把相同 Key 的指标聚到一起。基础聚合支持 `SUM`、`MIN`、`MAX`、`COUNT`、`REPLACE`，高级聚合支持 `BITMAP_UNION`、`HLL_UNION` 和 `PERCENTILE_UNION`。它还配套了写入时同步维护的 Rollup Index 和同步物化视图（Sync Materialized View），非常适合广告报表、用户画像这类预计算场景。代价也很明确：数据一旦聚成汇总值，就没法轻易回撤某条明细。

第二种是**明细表（Duplicate Table）**，本质是纯追加（Append-only）模型，适合日志分析、事件追踪等必须保留原始明细的场景。明细表虽然也支持 `DELETE`，但并不是立刻去磁盘上抹掉那一行，而是写入一条删除条件（Delete Predicate）打上标记。查询时先拿这条标记过滤掉已删行，等后台 Compaction 重写文件时才真正回收空间。

第三种是实现代价最高的**主键表（Primary Key Table）**，主打 Upsert 更新与部分列更新，常见于实时数仓和 CDC 同步（详细设计可参考[StarRocks 主键模型设计与实现](https://zhuanlan.zhihu.com/p/566219916)）。在列存文件上做随机原地修改非常慢，所以 StarRocks 换了种思路，以存算一体为例，它把原地改写转化成了“追加新行 + 标记删旧行”：

```text
新 Rowset 中的 Primary Keys
            │
            ▼
PrimaryIndex.upsert(pk → 新 rssid/rowid)
            │
            ├── 找到旧位置 ──▶ 为旧 Segment 生成/合并 DelVector
            │
            └── 写入新位置 ──▶ 发布新的 EditVersion
                                      │
                                      ▼
查询 = 可见 Rowsets - 对应版本的 DelVector
                                      │
                                      ▼
Compaction 重写数据并回收失效版本
```

这条链路在代码里由三个核心类咬合而成：[`PrimaryIndex`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/primary_index.h)、[`DelVector`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/del_vector.h) 和 [`TabletUpdates`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/tablet_updates.h)。写入时，`PrimaryIndex` 查出主键原本落在哪个物理行，顺手把新位置写进去。被顶掉的旧行号记入带版本号的删除位图 `DelVector`。最后由 `TabletUpdates` 把 Rowset 提交、异步 Apply、版本推进和后台 Compaction 串起来。

这套设计保住了列存批量追加的高吞吐，但每一份便利都有账单要付。`PrimaryIndex` 要吃掉可观的内存或持久化索引空间，`DelVector` 会增加查询时的行过滤开销，后台 Compaction 一旦跟不上，历史版本就会迅速堆积。至于部分列更新，引擎要么先读出旧行补全，要么走专门的 Column Mode 路径，绝不是传统行存数据库那样原地改几个字节就完事。三种模型的读写取舍可以收成下面这张表：

| 表模型 | 写入阶段 | 查询阶段 | 主要代价 |
|--------|----------|----------|----------|
| Duplicate | 追加 Rowset | 合并可见 Rowset，并应用 Delete Predicate | 查询可能读取较多明细 |
| Aggregate | 按 Key 聚合，Compaction 继续合并 | 读取已预聚合状态 | 写入/合并需执行聚合语义，不适合任意回撤 |
| Primary Key | Primary Index Upsert + DelVector | 读取最新版本并过滤旧行 | 索引、版本发布和 Compaction 成本更高 |

## 四：查询引擎

数据稳稳落进 Tablet 之后，决定分析体验的就是查询引擎。StarRocks 采用 MPP 分布式执行框架，把一条 SQL 拆成多个物理计算单元，分摊到多台机器上并行跑。每个执行节点独享本地的 CPU 和内存，因此单条复杂查询能吃满整个集群的算力，性能也会随着节点水平扩容一起往上走。

不过读代码时要区分两件事。一旦 FE 把物理计划定下来，Fragment DAG 的宏观拓扑一般不会像完整自适应执行（AQE）那样在中途推倒重来。但执行过程并不是死板的：Runtime Filter、自适应并行度（DOP）、落盘溢出（Spill）和预聚合模式，都会根据运行时真实数据量动态调整。另外，FE 下发到计算节点的部署粒度是 Fragment Instance，而 BE/CN 调度器真正在线程池里反复切分执行的，是更细一层的 `PipelineDriver`。

下面这张全景图串起了整条执行路径。前半段是 FE 规划（AST → Logical/Physical Plan → Plan Fragments），后半段是 BE/CN 通过 Exchange Shuffle 和 `PipelineDriver` 执行。你也可以点开[交互式执行架构图](/diagrams/aug-opt-starrocks-pipeline-execution.html)，逐步查看 Fragment 和 Driver 的协作细节：

![StarRocks 查询规划、Exchange Shuffle 与 Pipeline 执行全链路](/images/diagrams/aug-opt-starrocks-pipeline-execution.svg)

### 一条 SQL 的源码调用链

想在庞大代码库里快速站稳脚跟，最好的办法是抓住一条 SQL 从入口到执行的完整调用链：

```text
Client
  │
  ▼
StmtExecutor.execute()
  ├── generateExecPlan()
  │     └── StatementPlanner.plan()
  │            ├── analyzeStatement() / Authorizer.check()
  │            ├── RelationTransformer.transformWithSelectLimit()
  │            ├── QueryOptimizer.optimize()
  │            └── PlanFragmentBuilder.createPhysicalPlan()
  │
  └── handleQueryStmt()
         └── DefaultCoordinator.execWithQueryDeployExecutor()
                ├── 构建 ExecutionDAG / FragmentInstance
                └── RPC: exec_plan_fragment
                           │
                           ▼
BE/CN InternalService
  └── orchestration::FragmentExecutor（0fd27fd 里是 pipeline::）
         ├── prepare()：QueryContext、RuntimeState、Plan、Pipeline
         └── execute()
                ├── FragmentContext.prepare_active_drivers()
                └── DriverExecutor.submit(PipelineDriver)
```

顺着源码往下走，`StatementPlanner.createQueryPlan()` 把规划干净地切成了 `Transformer`、`Optimizer` 和 `ExecPlanBuild` 三段，并用 Tracer 记下每段耗时。拿到优化后的 `OptExpression` 后，[`PlanFragmentBuilder`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/plan/PlanFragmentBuilder.java) 把它转成可序列化的 `PlanFragment`。紧接着，[`DefaultCoordinator`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/DefaultCoordinator.java) 挑好落地节点、定好 Runtime Filter 的合并节点，通过 RPC 把计划发出去。

请求抵达 BE/CN 后，由 [`FragmentExecutor`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/pipeline/fragment_executor.cpp) 接盘（注：在后续快照 `f977b53` 中已迁至 `be/src/orchestration/`，命名空间也从 `pipeline` 改为 `orchestration`）。它在 `prepare()` 阶段先把全局字典、RuntimeState、WorkGroup、算子和 Pipeline 全搭好，再在 `execute()` 里把可运行的 active drivers 丢给调度器。这种分工的好处很清晰：**计划语义由 FE 统一决定，节点内的并发、依赖、背压和资源公平性则全权交给 BE/CN Runtime 处理。**

### CBO 优化器

接下来把镜头对准 FE 规划阶段最核心的部件：代价优化器 CBO（Cost-Based Optimizer）。多表分析里，把十张表换个顺序 Join，中间结果可能差出几个数量级。StarRocks 参考 Cascades/Columbia 框架从零实现了这套 CBO。针对向量化执行引擎，它重点定制了公共表达式复用、相关子查询改写、Lateral Join、Join Reorder、分布式 Join 策略选择以及低基数字典优化。

#### 四阶段代价搜索与 Colocate 分布

很多人以为 CBO 就是“按表大小挑个 Join 顺序”，翻开 [`QueryOptimizer.optimizeByCost()`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java) 会看到，它的流程其实规整地拆成四个阶段：

| 阶段 | 关键动作 | 作用 |
|------|----------|------|
| RuleBaseOptimize | 子查询改写、谓词下推（Predicate Pushdown）、列裁剪、分区裁剪、UK/FK 裁剪、MV 早期改写等 | 缩小搜索空间并规范逻辑树 |
| Memo 初始化 | 将逻辑表达式放入 `Memo` 的 Group/GroupExpression | 复用等价表达式，避免重复搜索 |
| CostBaseOptimize | `TaskScheduler` 驱动转换/实现规则，派生统计信息和物理属性（Physical Property） | 搜索 Join 顺序、分布方式和算子实现 |
| Physical/Dynamic Rewrite | 低基数字典、Runtime Filter、GLM 等物理树改写与最终校验 | 把跨算子优化落实到可执行计划 |

为什么中间要专门引入一个 `Memo` 结构？如果直接穷举多表 Join 的所有写法，大量等价的子树会被反复算很多遍，搜索空间会很快炸掉。`Memo` 的巧思在于把“逻辑等价”和“物理实现”分开。所有产出相同逻辑结果的等价写法都收进同一个 Group，再按不同物理属性（如分布方式 `Distribution`、排序 `Order`）分别算最低成本实现。最后，`extractBestPlan()` 从根 Group 抽出一棵最优物理树。当然，代价模型再精细也离不开行数和列统计信息；一旦统计信息过期失真，CBO 仍可能选错计划，这也是后文 SQL Plan Manager 和 Query Feedback 必须存在的原因。

在分布式 Join 策略里，最直接的提速办法就是干脆别发网络数据。这就是 **Colocate 属性**的由来，概念类似 Hologres 的 `tablet_group`（详见[StarRocks Colocate Join](https://docs.starrocks.io/zh/docs/using_starrocks/Colocate_join/)）。建表时指定同一个 `colocate_with`，属于同一 ColocateGroup（CG）的表会遵守一致的分桶键、副本数和放置方式（Colocation Group Schema，CGS）。这样一来，两张表里 Key 相同的数据天然落在同一台 BE 上，Join 键正好是分桶键时就能直接本地执行 **Colocate Join**，省掉整个 Shuffle 阶段。

即便只有一侧表按 Join Key 分了桶，也不必两边都大动干戈。引擎可以把另一侧数据按相同的桶布局重分布过来，走 **Bucket Shuffle Join**，至少省掉了一半网络传输。

顺着“按桶对齐”的思路再往前一步，还能缓解高内存压力。因为不同 Bucket 之间的数据彼此正交，互不干扰，所以在 Pipeline 调度时不必把所有桶同时塞进内存。StarRocks 借鉴 Presto 的思路实现了 **Group Execution**：把多个 Bucket 编成小组分批跑，用一点并发度换来更可控的峰值内存和更低的调度开销。相关对比见[Presto Stage、Source Scheduler 与 Grouped Execution](https://github.com/prestodb/presto/wiki/Stage-and-Source-Scheduler-and-Grouped-Execution)和 [MPP Pipeline、Grouped Execution 与 Stage-by-Stage 对比](https://medium.com/starrocks-engineering/mpp-pipeline-vs-grouped-execution-vs-stage-by-stage-f4616052474a)。

```text
各 Bucket（按 Custkey 正交划分）
  ├── Bucket 0 ─┐
  ├── Bucket 1 ─┼──▶ Group 1：Scan ─▶ Local Shuffle ─▶ Aggregate
  ├── Bucket 2 ─┘
  ├── Bucket 3 ─┐
  ├── Bucket 4 ─┼──▶ Group 2：Scan ─▶ Local Shuffle ─▶ Aggregate
  └── Bucket 5 ─┘

Classic MPP：所有 Group 同时执行，调度灵活，但峰值内存可能过高。
Grouped Execution：分组、分批调度 Bucket，以并发度换取可控内存和更低调度开销。
```

#### 全局字典编码与 UK/FK 约束裁剪

除了削减网络流量，CBO 还会盯住 CPU 比较开销和多余的表扫描。

先看字符串计算。分析查询里经常按城市、渠道、状态码这类重复度很高的低基数 `VARCHAR` 列做过滤、Join 或分组。如果一路拿着变长字符串做比较和哈希，既费内存带宽又伤缓存命中率。StarRocks 的**全局字典编码**正是瞄准这个痛点。既然存储文件底层本来就有字典编码（Dictionary Encoding），干脆把字符串映射成定长整数。这样后续的比较、聚合和 Join 全都能享受 `FixedLengthInt Column` 的速度，支持的列类型涵盖 `varchar`、`array(varchar)` 和 `struct(varchar)` 等。

这项优化需要 FE 和 BE 打配合。FE 侧由 `CacheDictManager`/`IDictManager` 按表、列和版本拿到字典，再由 `DecodeCollector` 和 `DecodeRewriter` 检查哪些表达式可以直接在整数编码上算，只在真正需要原字符串的地方插入 `PhysicalDecodeOperator`。BE 侧的 `GlobalDictCodeColumnIterator` 则把每个 Segment 的局部字典码转成这次查询统一的全局整数码。于是整条链路一路传整数，直到最后输出才还原：

```text
Segment 局部字典码
       │  GlobalDictCodeColumnIterator
       ▼
查询级全局字典码（整数）
       ├── Filter / Join / Aggregate / Exchange
       │
       └── PhysicalDecodeOperator ──▶ VARCHAR 输出
```

不过它并不是万能开关。字典必须严格匹配数据版本；遇到基数很高、新值不断冒出来，或者表达式不支持在字典码上改写时，收益就会打折甚至直接失效。所以它是由优化器按列评估后才启用的物理优化，而不是把所有字符串永久编成全局 ID。

再看另一类常见浪费：多表关联里的冗余扫描。假如你在星型模型里把订单事实表和商品维表按商品 ID 做关联，但 `SELECT` 里只取了订单表的字段。只要每条订单的外键都能在维表里精确找到唯一一行，读那张维表其实完全不改变结果行数。StarRocks 的 **UK/FK 约束优化**利用的正是这种“基数保持关系”（Cardinality-Preserving Relation）。在保证语义不变的前提下，优化器可以裁剪多余的表、调整 Join 顺序，或者消掉多余的 `GROUP BY` 和 `DISTINCT` 键。在物化视图改写时，还能靠 UK/FK 关系支撑“查询涉及的表比 MV 少”的 Query-Delta 改写。

源码里，先由 `UKFKConstraintsCollector` 自底向上收集唯一键、外键和 Join 属性，再交给 `PruneUKFKJoinRule`、`EliminateAggRule` 等规则出手裁剪。这里有个非常关键的边界要记牢：UK/FK 在 StarRocks 里首先是一份**优化器契约**，引擎不会替你实时强制校验每一行数据。如果建表时声明了约束，线上数据却出现了重复键，基于约束裁剪出来的查询结果就会出错。

#### Runtime Filter 与全局延迟物化（GLM）

前面说的都是编译期就能定下来的优化，但很多时候，真正的过滤条件要等查询跑起来才知道。

假设一张十亿行的订单表和一张过滤后只剩几百行的商品表做 Hash Join。编译时优化器并不知道具体是哪几百个商品 ID，可一旦右表（Build 侧）建完哈希表，匹配键的集合就确定了。把这个紧凑的键集合做成 Bloom Filter 或 Min/Max 范围推回左表扫描，就能在进网络 Shuffle 前扔掉绝大部分不匹配的行。这就是 **Runtime Filter** 的核心直觉。需要注意的是，它是在执行期给输入瘦身，并不会像完整 AQE 那样在阶段边界重写整个 Join 拓扑。

按适用场景和结构，StarRocks 里实现了好几种 Runtime Filter：
- **Local Runtime Filter**：用于 Broadcast Join，建完直接推给本机 Probe 或 Scan。
- **Global Runtime Filter（Multi-Partition RF）**：面向跨分区分布式 Join，用分区化布局压低误判率，并支持跨节点汇聚。
- **TopN Runtime Filter**：拿 TopN 算子当前维护的动态边界去过滤扫描输入。但能不能真正推到存储层剪掉 I/O，要看排序键、表达式和存储路径，不能看到计划里有 TopN 就默认已经剪了磁盘读取。
- **Min/Max 范围裁剪**：在我对照的快照里，[`runtime_range_pruner.hpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/runtime_range_pruner.hpp) 已经把运行时 Min/Max 转成了索引过滤范围，不再是早期遗留的 TODO。不过范围裁剪有效，也不代表任意 Runtime Bloom Filter 都能在读数据页之前起作用。
- **BitSet Runtime Filter**：当 Key 值域很紧凑、位图小到能直接驻留 CPU Cache 且比 Bloom Filter 更省空间时，就用紧凑位图替代。

把整条 Runtime Filter 链路串起来，一共分四步：计划描述、局部合并、跨节点发布和 Probe 下推。FE 的 `RuntimeFilterDescription` 先定好 Filter ID、Build/Probe 表达式、Join 模式和布局。跑起来后，每个 Hash Join Build Driver 产出局部 Filter，交由 `PartialRuntimeFilterMerger` 在实例内先合并。如果是 Local RF，直接推给本机 Probe 或 Scan。如果是 Global RF，则先汇到 FE 指定的 Merge Node，再广播给所有 Probe Instance，最后由 `RuntimeFilterProbeCollector` 接收并下推。

过滤器的具体布局由 [`RuntimeFilterLayout`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/planner/RuntimeFilterLayout.java) 负责决策。它会结合 Broadcast、Shuffle、Bucket/Colocate 和 Pipeline 多分区模式做判断。最终方案会在 Singleton、Pipeline Shuffle 与 Global 1-Level/2-Level 之间挑出来。过滤器也不是越大越强：构建、合并、网络广播和逐行探测全都要花时间，因此实现里还配了等待超时、选择率动态更新以及退化为 Always-True 降级等保护机制。

再看另一个省带宽的狠招：**全局延迟物化（GLM，Global Late Materialization）**。设想你对着一张一百多列的宽表跑 `SELECT * ... ORDER BY ... LIMIT 10`。如果扫描阶段就把一百列全读出来，跟着 Join 和排序在网络里来回搬运，最后却只留下 10 行，前面搬的九十多列全成了白费功夫。GLM 的思路很干脆：中间过程只带着参与计算的关键列和统一行号（RowID）跑，等过滤、Join 或 Limit 筛出最终留下的行，再去按行号把剩下的非必需列补回（Fetch）来。目前借助统一的 `row_id`，内表和 Iceberg 外表都已经支持了这项能力。

```text
Scan A：A.a + A.row_position ─┐
                              ├──▶ Join ──▶ A.row_position + B.row_position
Scan B：B.a + B.row_position ─┘                         │
                                                       ▼
                                      Fetch / Lookup：读取 A.b、B.b
                                                       │
                                                       ▼
                                                   Result Sink
```

落在 FE 源码里，[`GlobalLateMaterializationRewriter`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/rule/tree/lazymaterialize/GlobalLateMaterializationRewriter.java) 做的是一次全局物理树重写，分四步完成。先用 `SplitProjectionRewriter` 拆开投影，把能延后取的列露出来，再由 `ColumnCollector` 算出每个算子非用不可的列。接着靠 `mergeFetchPosition` 合并相邻的候选回表点，免得重复 Lookup。最后插入 `PhysicalFetchOperator`，让底层 Scan 输出统一 RowID。

到 BE/CN 侧，内表 Lake Connector 和 Hive/Iceberg 路径再按 Thrift 里的 `enable_global_late_materialization` 开启 Lazy Read。这项优化值不值，算的其实是一笔很直白的账：省下来的“延迟列宽度 × 中间行数”，能不能盖过传 RowID 和事后随机回表的开销？宽表、强过滤 Join 和 TopN/Limit 场景往往收益很大，如果要返回绝大部分原表数据，反而不一定划算。

#### Prepared Statement、SQL Plan Manager 与查询反馈

前面讨论的优化主要面向大扫描分析，而真实生产集群里还有两类完全不同的诉求：一是高并发主键点查，不能每次都在 FE 优化器里耗几毫秒；二是核心报表不能因为某天统计信息一更新，查询计划就突然跑偏。

先看高并发点查对应的 **Prepared Statement**。很多人容易把“参数化接口”和“执行计划复用”当成一回事，沿着 `PREPARE` 到 `EXECUTE` 的执行路径拆开看，才会发现哪些步骤省掉了、哪些还在跑：

```
PREPARE 阶段:
  SQL 文本 → Parser → AST(含 Parameter 节点) → Analyzer → 仅返回元数据(不生成执行计划)

EXECUTE 阶段:
  参数绑定 → 替换 Parameter 节点 → 判断是否 Point Query
    ├─ 是 Point Query:
    │   ├─ 首次执行: 完整规划流程 → 缓存 ExecPlan
    │   └─ 后续执行: 复用缓存计划 → 仅更新谓词和分区裁剪
    └─ 非 Point Query:
        └─ 每次完整规划(不缓存)

```

结合[行列混存表](https://docs.starrocks.io/zh/docs/table_design/hybrid_table/)，Prepared Statement 可以把高并发点查的 FE 规划耗时压得很低。但相比 Hologres 直接复用 [PostgreSQL PREPARE 命令](https://www.postgresql.org/docs/current/sql-prepare.html)，StarRocks 当前能命中计划缓存的限制要严格得多：

| 条件 | 说明 | 示例 |
|------|------|------|
| 单表查询 | 不支持 JOIN | `SELECT * FROM t` |
| OLAP 表 | 仅支持 StarRocks 原生表 | 不支持 Hive/Iceberg 等 |
| 无 LIMIT/OFFSET | - | 不允许分页 |
| 无聚合/HAVING | - | 不允许 GROUP BY |
| 无 ORDER BY | - | 不允许排序 |
| 无 WITH 子句 | - | 不允许 CTE |
| 主键等值查询 | WHERE 条件必须是 `pk_col = ?` | `WHERE id = ?` |
| 完整主键 | 所有主键列都必须有等值条件 | 复合主键需全部匹配 |

代码里，`StmtExecutor.generateExecPlan()` 会从 `PrepareStmtContext` 取出缓存计划，但不会盲目直接用，而是先核对表和分区版本有没有变化；能命中的点查会走 `ShortCircuitPlanner` / `ShortCircuitOptimizer` 这条短路径。一旦表结构、分区或元数据变了，缓存就会失效并重做规划。所以它的加速原理并不是“跳过所有检查”，而是把稳定点查的大部分优化器开销摊到了第一次执行上。

再看防计划抖动的两道保险：**SQL Plan Manager（SPM）** 和 **查询反馈（HBO）**。

SQL Plan Manager 允许运维用 `CREATE BASELINE` 把一条查询绑死到稳定的计划形态上（详见[StarRocks SQL Plan Manager](https://docs.starrocks.io/zh/docs/using_starrocks/SQL_plan_manager/)）。具体做法分两步。创建 Baseline 时，系统会针对该 SQL 模板（Query Digest）物化一组 Hints，固化 Join 顺序和聚合阶段，并在同模板跑出更好表现时更新 Baseline。后续新查询进来时，引擎会自动按模板匹配并应用这组固定计划。

看源码调用顺序会发现一个很稳妥的设计。`StatementPlanner.plan()` 在语义分析前就调用 `SPMPlanner.plan()` 找 Baseline。匹配成功后，引擎通过 Hint 和占位参数去引导后续的 `SPMOptimizer` 正常走完流程，而不是绕过 Analyzer 和 CBO 硬跑一棵早已过期的旧物理树。目前 SPM 还处于起步阶段，未来可以顺势承接 Plan Cache、计划多版本管理和固定计划自动演进。

如果说 SPM 靠人工或显式基线锁计划，**查询反馈（HBO）** 则是轻量级的自动纠偏（参考[StarRocks 查询反馈](https://docs.starrocks.io/zh/docs/using_starrocks/query_feedback/)）。在 FE 进程存活期间，当完全相同的 Query 跑过一遍之后，系统会拿运行时实测的统计数据去修正下一次的 Join Reorder 和 Aggregate 阶段选择。对应源码在 `fe/.../qe/feedback/` 目录：`SkeletonBuilder` 从物理计划里抽出稳定的算子骨架，`NodeExecStats` 挂上真实行数和统计，再由 `JoinTuningAnalyzer` 和 `StreamingAggTuningAnalyzer` 揪出估算严重偏差的地方，最后交给 `PlanTuningAdvisor` 缓存调优建议。它和完整 AQE 的边界很清楚：反馈改善的是“下一次同模板查询”，而不是在当前查询跑了一半时临阵重构 Fragment DAG。

### 执行引擎

FE 把物理计划拍板下发之后，接力棒就交到了 C++ 编写的 BE/CN 执行引擎手里。分析执行快不快，通常要从两条正交的线去拆：一条是单个算子处理一批数据的 CPU 效率（向量化批处理与数据结构布局），另一条是多核高并发下的任务调度效率（Pipeline 调度）。

#### 向量化批处理与 Pipeline 协作式调度

传统数据库普遍用火山模型（Volcano Model），上层算子每次调 `next()` 只向下层要一行数据。放进千万行扫描里，光是虚函数调用开销和糟糕的指令缓存局部性就能吃掉大半 CPU。StarRocks 改成了全链路向量化执行，从存储解码、算子流转到表达式计算，一次都按几千行的列式批次（`Chunk`）推进，把循环摊平，充分吃满 CPU 缓存和 SIMD 向量指令。

有了批处理，下一个瓶颈就出在并发调度上。如果每个查询片段都起一堆操作系统线程，高并发时线程数会迅速飙高，等待网络或磁盘 I/O 时大量线程在内核态来回切换，白白消耗 CPU。StarRocks V2.0 引入的 **Pipeline 执行引擎**正是为了解这个结（延伸阅读：[StarRocks Pipeline 执行引擎详解](https://zhuanlan.zhihu.com/p/573181686)）。

你可以把 Pipeline 引擎理解成一套用户态的协作式调度机制。算子一旦碰到没数据可读、等依赖就绪、时间片用完或者下游背压，当前的 `PipelineDriver` 就会主动在用户态让出执行权，工作线程立刻切去跑别的就绪 Driver，不用惊动操作系统内核切换线程。不过读源码时要留意：主干实现靠的是 Driver 状态机和调度队列，并不是“每个 Driver 都对应一个 C++ 语言协程”。

```text
传统线程调度                              Pipeline 协作式调度
Ready Queue ──▶ OS Scheduler              Ready Tasks ──▶ Worker Thread
                    │                                      │
                    ▼                                      ▼
               Thread 执行                            Pipeline Driver
                    │                                      │
        阻塞时进入内核态切换                    等待 I/O/依赖时主动 yield
                    │                                      │
                    ▼                                      ▼
               Wait Queue                         用户态切换到其他 Driver

传统模型依赖操作系统线程上下文切换；Pipeline 模型在用户态协作式让出执行权。
```

对应到源码里，执行对象的嵌套层级非常规整：

```text
QueryContext
  └── FragmentContext
        ├── Pipeline 0
        │     ├── PipelineDriver 0：Source → Operator ... → Sink
        │     └── PipelineDriver 1：Source → Operator ... → Sink
        └── Pipeline 1 ...

GlobalDriverExecutor
  ├── ready queue：可运行 Driver
  ├── blocked/parked：等待 I/O、Runtime Filter、Exchange 或内存
  └── worker threads：每次执行 Driver 的一个时间片
```

每个 `Pipeline` 保存一组 `OperatorFactory`，按并行度（DOP）实例化出多份算子组成 `PipelineDriver`。`FragmentContext.prepare_all_pipelines()` 负责拉好算子间的依赖关系，`prepare_active_drivers()` 备好首批可跑的 Driver，最后由 `GlobalDriverExecutor` 源源不断地从队列里取出来跑时间片。因为 Source 和 Sink 把 Pipeline 切开了，所有阻塞点都被建成了显式的 Dependency 或 Event。常见的包括 Exchange、Hash Join Build 和 Aggregate Finalize。这样一来，调度器一眼就能分清某个 Driver 到底是“没数据”“下游满了”“依赖没好”还是“执行结束了”。

围绕这套调度器，还有两项特别实用的工程打磨。

第一项是**事件驱动调度（Event-Driven Schedule）**。早期靠后台轮询线程（Poller）反复扫描阻塞队列，在多核机器上很容易把 Poller 线程的 CPU 打满。改成事件驱动后，Pipeline 的初始化和 Driver 唤醒直接挂在具体事件上。比如 Hash Join Probe 要等 Build 完成，自适应 DOP 的下游要等采样敲定，只有事件真正触发了，引擎才会去创建或唤醒对应 Driver，省掉了大量空转入队。

第二项是**自适应并行度（Adaptive DOP）**。默认的 `pipeline_dop` 通常设成机器核数的一半，碰上大查询很合适，但如果遇到过滤后只剩几百行的小查询还拉起几十个并行度，高并发下光调度开销和内存碎片就不划算。StarRocks 在不改 Fragment DAG 的前提下，在 Pipeline 边界塞进了采样上下文 [`CollectStatsContext`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/pipeline/adaptive/collect_stats_context.h)，用三种状态动态收窄下游并行度：

| 状态 | 触发条件 | 行为 |
|------|----------|------|
| Block | 初始采样 | 暂存数据，统计总行数 |
| Passthrough | 达到 `max_block_rows_per_driver_seq × DOP` 且上游未结束 | 保持原 DOP，1:1 直通，避免大数据重分布 |
| RoundRobin | 上游已结束且数据量较小 | 将下游 DOP 降到不超过估算值的 2 的幂，并按 Driver 序号重分布 |

缩减后的并行度按公式 `adjusted_dop = clamp(floor_power_of_2(rows / rows_per_driver), 1, upstream_dop)` 计算。如果数据量大，很快切到 Passthrough 1:1 直通，几乎零额外开销；数据量小，就延迟初始化更少数量的下游 Driver，专治小查询过度并行的浪费。

#### Hash Join 布局演进与协程预取

在所有 OLAP 算子里，Hash Join 往往是最吃 CPU 和内存带宽的那一个。StarRocks 的 Join 哈希表经历了四代演进，每一步都在跟内存访问和哈希冲突较劲：
- **v1：Bucket-Chain Hash Table**（Balancing Vectorized Execution with Bandwidth-Optimized Storage），早期版本，核心是在向量化批处理和内存带宽之间找平衡。
- **v2：Linear-Chained Hash Table**（Adaptive Factorization Using Linear-Chained Hash Tables），当年和 Databricks **Photon** 做性能对标时推出的改进，结合线性探测与链式结构来缓解哈希冲突多时的探测抖动。
- **v3：RangeHashMap**：利用 Build 侧 Key 的最小/最大值，用 `key_bitset` 压缩值域范围，实现快速位图定位。
- **v4：DirectHashMap**：当每个桶最多只落一个 Key 时，Probe 直接算哈希定位比较，省掉拉链遍历，做到 O(1) 时间复杂度。

更实用的是，引擎不必靠编译期死猜，而是在 Build 侧真实数据落袋之后，由运行时自适应拍板。在 `f977b53` 快照的 `JoinHashMapSelector._determine_hash_map_method()` 里，这套决策逻辑很清楚：
- `BOOLEAN`、`TINYINT`、`SMALLINT` 这类极窄类型，直接走 `DIRECT_MAPPING`。
- `INT` / `BIGINT` 单列 Key 会优先尝试 `RANGE_DIRECT_MAPPING` 系列。值域区间足够小且开关开启时直接映射；没有其他过滤条件（other conjunct）的 `LEFT ANTI/SEMI` 在内存允许时用 `RANGE_DIRECT_MAPPING_SET`；区间稍大但 2-bit 索引更省内存时，则切到 `DENSE_RANGE_DIRECT_MAPPING`。
- 其余情况里，只要 `enable_hash_join_linear_chained_opt()` 开启且桶数未超上限，就选 `LINEAR_CHAINED`（同类的 `LEFT ANTI/SEMI` 走 `LINEAR_CHAINED_SET`）。
- 上面都不满足时，常规 Join 回退到 `BUCKET_CHAINED`，ASOF Join 则回退 `LINEAR_CHAINED_ASOF`。

读这部分源码时，要注意把两块职责分开。`JoinHashTableItems` 存的是 Build 侧长期状态，包括 `build_chunk`、`first/next`、fingerprint、bitset 和 DenseGroup 等结构。`HashTableProbeState` 存的则是当前 Probe 批次的临时状态，包括 hash、匹配位置、输出游标和协程句柄。另外，`calculate_ht_info()` 算出来的 `used_buckets`、`keys_per_bucket` 和 `cache_miss_serious`（由 Build 行数、Probe 字节量和每桶 Key 数共同判定），只用来决定 Probe 阶段要不要开协程交错，并不负责挑哈希表布局。布局选择由 `JoinHashMapSelector` 独立完成。同时也要记住，这类运行时自适应只发生在算子内部，它比 FE 静态估算更准，但不会反过来改 Join 顺序，也不会把 Broadcast Join 改成 Shuffle Join。

除了哈希表本身，StarRocks 还在 Join 周围打了三块非常硬核的补丁。

第一块是**用固定长度哈希加速字符串 Join Key**。用字符串做 Join Key 时，字符串实体散落在堆内存各处，每次对比都得跳过去做 `memcmp`，CPU 缓存命中率很低。StarRocks 的解法是把短字符串 Key 预先序列化塞进连续的内存数组（`Buffer<CppType>`），Build 和 Probe 两侧保持完全一致的字节排布，比较时直接用单条整数指令 `==` 替代 `memcmp`：

| 维度 | 传统 String Join | Fixed Length Hash Join |
|------|------------------|----------------------|
| **Key 存储** | `Slice`（16 字节指针+长度）+ 字符串数据 | 固定长度整数（4/8/16 字节） |
| **Key 比较** | memcmp（可能多次缓存未命中） | 单条整数比较指令 |
| **内存局部性** | 差（字符串分散在堆上） | 优（连续数组） |
| **缓存命中率** | 低（随机访问字符串内存） | 高（顺序访问整数数组） |
| **Build 内存** | `16 + 平均字符串长度` 字节/行 | `4/8/16` 字节/行（固定） |
| **Probe 开销** | 每次比较都需反序列化 | 预序列化，直接比较 |

这套逻辑由 `join_key_constructor.hpp` 统一维护。当然，它只适合序列化后能装进 4/8/16 字节固定宽度的 Key 组合；遇到超长字符串或复杂变长组合，还得老实回退到 `Slice` 或通用序列化路径。

第二块是 **Partitioned Hash Join**，专治 Build 侧数据太大、单张哈希表塞不进内存的问题。思路是用同一个哈希函数把 Build 和 Probe 两侧同时切分成多个小分区，每个分区独立建表、独立探测。源码里的 [`ChunksPartitioner`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/partition/chunks_partitioner.h) 负责按分区表达式算哈希、攒够批量 Chunk 再往下游推。它把“大而失控的单表”拆成了多个可控的小工作集，既锁住了峰值内存又方便对接落盘 Spill。代价则是多了一次本地重分区（Local Shuffle）的哈希与数据搬运开销，还得配精细的 Buffer 管理和防分区倾斜策略。

第三块是 **Coroutine Probe**（延伸阅读：[StarRocks Hash Join Coroutine Probe](https://zhuanlan.zhihu.com/p/666465496)）。传统同步 Probe 有两个毛病。一是大哈希表探查全是随机访存，CPU 大量时间干等内存延迟。二是碰到一对多匹配（One-to-Many）时，一行可能探出成千上万条结果，既容易打爆内存峰值，又来不及响应下游背压。

这里用上的真的是 C++20 协程，跟前文 PipelineDriver 的协作式调度分属不同层次。`HashTableProbeState` 同时挂起多个协程句柄（coroutine handle）和输出游标，让多条 Probe 流交错推进：这一条刚发出内存预取指令，就立刻切去跑下一条，把随机访存延迟藏起来。一旦一对多输出填满了当前 Chunk 上限，协程就原地挂起，下次接着链表里的同一位置继续吐结果，不用一次物化全部匹配行。它在不改 Join 语义的前提下，同时改善了内存级并行度和输出节流。

#### 聚合优化与排序加速

看完 Join，再看看另外两个高频重算子（聚合 Aggregate 和排序 Sort）做了哪些细致打磨。

聚合算子上，StarRocks 沿着四条切口往里抠性能：
- **自适应预聚合**：在 Partial Aggregate 阶段，引擎不再死板地一路聚合到底，而是盯着运行时的聚合度（去重率）和内存水位，动态决定走预聚合（pre-aggregate）、强制聚合（force-aggregate）还是直接透传（passthrough）。
- **基于元数据优化简单聚合**：对于 `COUNT`、`MIN`、`MAX` 这类简单聚合，如果列的元数据（Min/Max 或行数统计）就能直接给出答案，就跳过全量行扫描，在 ClickBench 这类单表基准里收益非常明显。
- **Aggregate + Limit 优化**：拿 Group By Key 生成 Runtime Filter 下推给 Scan 算子，借助存储索引提前过滤掉无关数据。
- **Aggregate + TopN 优化**：分两步走。当 Group By Key 和 Order By Key 一致时，先把 TopN 下推到 Partial Aggregate 阶段，减轻 Final Blocking Aggregate 的负担；再靠 TopN Runtime Filter 把动态 Min/Max 边界推到 Scan 算子，直接削减磁盘 I/O。

到了排序算子，成本主要花在两处：Key 比较和数据搬运。字符串排序尤其吃亏，因为传统 `StringArray` 的偏移数组和字符内容分开存放，每比一对字符串都要跳去堆里追指针，Cache Miss 非常频繁。

为了压低这部分开销，StarRocks 借鉴了 DuckDB 和 DataFusion 推广的 **German String（StringView / ColumnViewer）** 思路。详细背景可以参考[DataFusion：String View / German-style Strings](https://datafusion.apache.org/blog/2024/09/13/string-view-german-style-strings-part-1/)。StarRocks 没有激进地替换全引擎的字符串列，而是在 Full Sort 等临时排序列路径里引入了 16 字节的 StringView 布局。长度不超过 12 字节的短串直接内联塞进 View 里。长串则把长度、前几个字节的前缀（Prefix）和外部 Buffer 偏移量存进 View。排序比较时，绝大多数时候只看内联前缀就能分出高下，根本不用跳去读外部 Buffer。

```text
传统 StringArray                        StringViewArray（每个 View 16 Bytes）
┌─────────────┐                         ┌──────────────────────────────┐
│ Offsets     │──┐                      │ length │ inline / reference  │
└─────────────┘  │                      └──────────────────────────────┘
                 ▼
┌──────────────────────────┐            长度 ≤ 12：字符串直接内联在 View 中
│ 连续字符串 Buffer        │            长度 > 12：length + prefix +
└──────────────────────────┘                       buffer index + offset
                                                        │
                                                        ▼
                                               外部字符串 Buffer
```

下面是一组原始材料里记录的对比数据：

| Query | 未使用 German String | 使用 German String | 加速比 |
|:-----:|---------------------:|--------------------:|-------:|
| Q1 | 9.300 | 6.109 | 1.52x |
| Q2 | 7.687 | 7.787 | 0.99x |
| Q3 | 26.613 | 17.547 | 1.52x |
| Q4 | 7.895 | 6.444 | 1.23x |
| Q5 | 8.601 | 10.120 | 0.85x |
| Q6 | 46.021 | 23.441 | 1.96x |
| Q7 | 8.266 | 9.707 | 0.85x |

细看这 7 条 Query 很有意思。由于原始材料没标耗时单位和测试配置，我们不能把它当成绝对跑分，但趋势一目了然：Q1、Q3、Q6 提速很可观，Q2 基本持平，Q5 和 Q7 反而慢了（`0.85x`）。原因很实在：构造 View 和拷贝前缀本身也有成本，一旦很多字符串前缀相同、被迫穿透回外部 Buffer 比较，就可能倒贴开销。所以工程上必须靠代价或条件开关去控住它的启用边界。

除了单机比较优化，全局排序（Global Sort）最后汇总多路有序流时，传统单线程归并很容易成为单点瓶颈。StarRocks 参考了 [DuckDB 并行外部排序](https://duckdb.org/2021/08/27/external-sorting)的设计，引入 **Merge Path Parallel Merge Sort**，用 Merge Path 算法把归并工作切分给多个线程并行完成。

## 五：数据湖 & MV

前面四章聊的都是 StarRocks 怎么把自己的内表算得飞快。但真实企业的现状是，大量历史和原始数据早就躺在 Hive、Iceberg、Hudi、Delta Lake 这些开放数据湖里，不可能为了查一次就把几百 TB 数据全导进数仓。于是湖仓一体和物化视图（MV）成了最近几年 StarRocks 投入最重的战场。

通过 External Catalog，StarRocks 可以直接扮演数据湖的计算引擎，省去数据搬迁。数据湖负责用开放格式和灵活 Schema 守住统一的单一数据源（Single Source of Truth），StarRocks 则把自己的向量化执行引擎和 CBO 嫁接上去拉高查询速度。Catalog 组织非常清晰：原生内表挂在 **Internal Catalog**（`Database → StarRocks 内表`），外部数据源挂在 **External Catalog 1..N**（`Database → Hive / Iceberg / Hudi / Delta 外部开放格式表`）。同一条 SQL 随时可以跨 Catalog 把内表和外表 Join 在一起做联邦分析。

### Connector 如何接入统一查询引擎

一个很自然的工程问题是：外部数据湖格式五花八门，StarRocks 难道要为每种湖重写一套优化器和执行器吗？翻开代码会看到，它把所有外部差异严严实实关在了“元数据接口”和“Scan 算子”这两道边界里：

```text
FE
MetadataMgr
  └── ConnectorMetadata
        ├── 获取 Database / Table / Partition
        ├── 获取统计信息
        └── getRemoteFiles[Async]：文件、Split、Delete File
                              │
                              ▼
                    Hdfs/Iceberg ScanNode
                              │ Thrift Scan Ranges
                              ▼
BE/CN
Connector Scan Operator
  └── DataSource（Hive / Iceberg / Hudi / Paimon / ...）
        └── Reader → 列式 Chunk → 通用 Filter/Join/Aggregate
```

在 FE 侧，[`ConnectorMetadata`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/connector/ConnectorMetadata.java) 是统一的 Catalog SPI，`MetadataMgr` 用同一套抽象把内表 `LocalMetastore` 和外部 Connector 统一起来。因此 CBO 眼里看到的始终是通用的 `PhysicalScanOperator`，谓词下推、列裁剪、Join Reorder、Runtime Filter 和 MV 改写全都原样复用。直到 `ScanNode` 开始生成具体的 Scan Range 时，文件格式、Snapshot 版本和 Delete File 这些湖上特有的细节才真正展开。

到了 BE/CN 侧，不同数据源的 `DataSource` 只要把各自的 Reader 输出适配成统一的列式 `Chunk`，后面就能无缝接进通用的 Filter、Join 和 Aggregate 算子。这也解释了为什么“不搬数据”和“复用向量化引擎”能同时成立。但别忘了性能木桶的短板：查湖的速度不只取决于 C++ 算子跑得有多快，还死死受限于对象存储吞吐、元数据规模、小文件布局、网络带宽和本地缓存命中率。

在所有开放表格式里，StarRocks 对 Apache Iceberg 押注最深。支持范围早就走出了最初的只读阶段，逐步扩到了写入、增量消费和各类表维护 Procedure：

| 功能 | 说明 |
|------|------|
| **增量投递** | 支持 Iceberg 的增量读取，避免全表扫描（参考trino） |
| **分布式 Plan** | Iceberg Snapshot 的 Plan 阶段分布式执行，加速元数据收集 |
| **Variant 类型支持** | 支持 Iceberg 的 Variant 半结构化数据类型 |
| **V3 版本支持/Row Lineage (CDC)** | 基于 Row Lineage 的 CDC 能力，支持增量物化视图 |
| **Procedure 支持** | `expire_snapshots`、`rewrite_manifests`、`rewrite_data_files`、`register_table` 等维护操作 |

顺着代码看 Iceberg 路径，分工同样明确。`IcebergMetadata` 负责解表结构和 Snapshot 语义，`IcebergRemoteSourceTrigger` 与异步 RemoteFile Source 负责流式吐出文件任务，再交给 `IcebergScanNode` 拼成分布式 Scan Range。碰到动辄几十万个文件的超大 Iceberg 表，异步和分布式规划的价值在于避免 FE 一口气把所有文件元数据全拉进堆内存撑爆节点，而不是把 CBO 优化器搬去 BE。此外，Iceberg V2 的 Position/Equality Delete、V3 的 Row Lineage 和增量读取范围都会改动 Scan 输出列和删除合并逻辑。这也说明，“支持 Iceberg”远不止能读懂 Parquet 文件那么简单。

### 物化视图在湖仓里的定位

直接查数据湖虽灵活，但每次都穿透对象存储现算十表关联，延迟和云账单还是吃不消。于是，异步物化视图（MV）在 StarRocks 里身兼三职：既是加速高频查询的“通用索引”，也是构建湖仓分层建模的 ETL 管道，更是它对外竞争的核心差异化能力。

具体来说，MV 承担了三类关键任务。第一是湖仓加速，支持对接多种数据湖数据源自动刷新（详见[使用物化视图加速数据湖查询](https://docs.starrocks.io/zh/docs/using_starrocks/async_mv/use_cases/data_lake_query_acceleration_with_materialized_views/)）。第二是透明查询改写，业务 SQL 不用改写表名，优化器自己把指标预聚合、宽表 Join 和湖仓查询路由到命中的 MV 上（详见[使用物化视图进行透明查询改写](https://docs.starrocks.io/zh/docs/using_starrocks/async_mv/use_cases/query_rewrite_with_materialized_views/)）。第三是近年的投入重点：增量 MV，用来拉高数据新鲜度（Data Freshness），支撑 StarRocks 往“流批一体”的场景延伸。

在典型湖仓数仓分层里，你可以把数据湖当作 ODS，靠嵌套异步 MV 一路往下构建 DWD、DWS 和 ADS，查询到来时引擎再自动按需命中合适的中间层：

```text
ODS：Hive / Hudi / Iceberg / Delta Lake
  │
  ├──▶ External-table MV ──▶ DWD ──▶ DWS ──▶ ADS
  │                              │       │       │
  │                              │       │       └── 固定报表
  │                              │       └────────── BI / OLAP
  │                              └────────────────── Ad-hoc
  │
  └── 基表 + 维表 ──▶ 物化视图（预计算）
                            ▲
                            └── 查询自动改写并命中 MV
```

当外部表只有部分分区更新时，MV 也支持沿分区依赖链逐级刷新；如果某条 SQL 无法等价改写，就安全回退去查原外表：

```text
外表分区 A / B / C
       │
       └── MV Task ──▶ StarRocks MV 分区 A / B / C
                               │
                               └── MV Task ──▶ 下游嵌套 MV 分区 ...
                                                      ▲
SQL Query ── 自动按需改写 ──┬──────────────────────────┘
                            ├──▶ 命中中间 MV
                            └──▶ 无法改写时访问外表
```

整体能力清单可以收成下面这张表：

| 能力 | 说明 |
|------|------|
| 物化视图构建 | 支持复杂查询、直接查询 MV、基于外表构建和嵌套 MV |
| 物化视图刷新 | 异步刷新不影响数据写入；支持周期、修改触发、分区级刷新及分区依赖推导 |
| 查询自动改写 | 支持 Scan、Filter、Aggregation、Join、Union、Cross Join 和 Delta Join |

### MV 的两条独立链路：刷新与查询改写

想把 MV 用稳，最关键的一点是把“数据新不新鲜”和“查询能不能等价改写”拆成两条独立链路来理解，千万别混为一谈：

```text
刷新链路
Base Table 版本/分区变化
  └── MV Refresh Task
        ├── 选择需要刷新的 MV Partition
        ├── 生成 INSERT/刷新执行计划
        └── 成功后更新 BaseTableVisibleVersionMap

改写链路
Query Logical Plan
  └── MvRewritePreprocessor：收集候选 MV + 新鲜度检查
        └── MaterializedViewRewriter：谓词/Join/Aggregate 补偿
              ├── 完全命中：直接 Scan MV
              ├── 部分新鲜：MV UNION Base Table 补偿
              └── 不满足等价性：保留原计划
```

先看**刷新链路**。核心代码围绕 `MaterializedViewMgr`、`MVRefreshProcessor` 及其子类、`MVRefreshPartitionSelector` 和 `MVVersionManager` 展开。分区级刷新会维护 MV 分区和基表分区的映射，刷完之后立刻更新版本元数据。如果基表是外部数据湖表，动手前还得先刷新 Connector 元数据，否则连“基表到底变没变”这一步都会看走眼。

对照 `f977b53` 快照会发现，`MVRefreshProcessor` 已经改由 `MVRefreshProcessorFactory` 按 `RefreshMode` 派发具体实现。`PCT` 模式走 `MVPCTRefreshProcessor`；`INCREMENTAL` 模式走 `MVIVMRefreshProcessor`，如果基表缺 TVR 基线就切到 `MVHybridRefreshProcessor` 重建。`AUTO` 模式则直接走 Hybrid，早期版本里的 `BaseMVRefreshProcessor` 和带 `Based` 后缀的类名已经退场。这里有个很容易踩的边界：增量刷新解决的是数据新鲜度问题，但在同一份源码快照里，`MvRewritePreprocessor` 明确拒绝让 `refresh_mode=INCREMENTAL` 或 `AUTO` 的 MV 参与透明查询改写。也就是说，目前这类增量 MV 还不能同时兼任透明查询加速。

再看**改写链路**。在 CBO 里，[`MvRewritePreprocessor`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/MvRewritePreprocessor.java) 先把符合条件的候选 MV 和新鲜度状态准备好，再由单表或多表 MV 规则去逐一校验谓词包含、列映射、聚合上卷（Roll-up）、Join 等价以及部分分区补偿。改写成功后，优化器还会补做一轮谓词下推和分区裁剪，因为用 `UNION` 补旧分区时会新长出一条 Scan 分支。

顺着这两条链路看下来，生产里用 MV 的风险其实远不止“刷新慢”一项。候选 MV 建得太多，会把优化器搜索时间拖长；分区映射配错，会导致查出过期数据；统计信息不准，命中了 MV 也未必选出好计划；嵌套 MV 层次太深，则必须限制改写层数防止组合爆炸。

## 六：存算分离

前面聊过，存算分离（Shared-Data）从 V3.0 开始就成了 StarRocks 云原生演进的重心，后续很多新特性都优先落在这一侧。不过具体某个特性是不是同时支持存算一体（Shared-Nothing），落地前最好还是对照对应版本的官方文档和源码开关确认一遍。

存算分离最核心的诉求就两个词：Freshness（数据新鲜度）与 Cost（成本）。底层只存一份共享对象存储数据，上面却可以按业务切出 Loading、Ad-hoc、BI Report 多个独立 Warehouse，彼此物理隔离计算资源，又能按各自负载独立弹缩：

```text
                    ┌── Loading Warehouse：CN ... CN
                    │
共享对象存储 ───────┼── Ad-hoc Warehouse：CN ... CN
（同一份数据）      │
                    └── BI Report Warehouse：CN ... CN

Warehouse 之间：工作负载物理隔离
Warehouse 内部：根据负载独立、按需弹性扩缩容
目标：共享一份数据，在数据新鲜度（Freshness）与成本（Cost）之间取得平衡。
```

### Shared-Data 的版本发布模型

很多人以为存算分离就是“把本地 Segment 文件搬到 S3 上”，翻开 `be/src/storage/lake/` 目录就会发现远不止如此。因为对象存储不支持原地修改，也没法做本地盘那样的原子重命名。StarRocks 必须把 Tablet 的持久状态拆成三样东西：不可变的数据文件、带版本号的元数据文件（`TabletMetadata`），以及记录每次写入清单的事务日志（`TxnLog`）。

```text
写入阶段
CN DeltaWriter ──▶ Segment / Delete File ──▶ 对象存储
       │
       └──────────▶ TxnLog(txn_id)：记录本次写入产生的文件

发布阶段
旧 TabletMetadata(version N) + TxnLog
       │
       └── publish ──▶ 新 TabletMetadata(version N+1)
                              │
查询阶段                      ├── Rowsets / Segments
CN ── LocationProvider ───────┤
     + Metadata/Data Cache    └── DelVector / Primary Index 元数据
```

具体到代码，[`lake::TabletManager`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/lake/tablet_manager.h) 靠 `LocationProvider` 算出元数据、事务日志和数据文件在对象存储上的路径，并在本机缓一份元数据。普通表的发布动作比较干脆，把 `TxnLog` 里的文件列表合进新版本的 `TabletMetadata` 就行；主键表则麻烦些，要由 Lake 的 `UpdateManager.publish_primary_key_tablet()` 同步更新 Primary Index 和 DelVector。由于旧版本元数据和数据文件都是不可变的，并发读请求可以安稳锁在某个历史快照上，节点挂掉也能直接从共享存储重建状态。

对比 Shared-Nothing，这套设计把“多副本本地一致性”换成了“对象存储文件 + 版本发布一致性”。扩缩容确实丝滑了很多，但也带来了一组全新的运维成本。比如对象存储 API 的网络延迟、海量元数据小文件管理、新节点拉起时的 Cache 冷启动，以及高频写入下的 Publish 冲突、孤儿文件垃圾回收和跨多个 CN 的 Compaction 协调。

### 写入与布局优化：Group Commit、File Bundling 与 Range Tablet

为了消化对象存储带来的高频小文件、元数据更新和分布倾斜这几个麻烦，StarRocks 在存算分离上接连补了四块非常务实的优化。

第一块是 **Group Commit**，专门对付 Flink 这类高频小批次 Streaming Load。如果每来几十行数据就走一次完整事务提交和元数据版本发布，对象存储的元数据很快会被刷爆。Group Commit 的办法是把多个发往同一张表、参数和 Warehouse 相同的小请求先攒成一个大组，等时间或数据量到达阈值后再合并做一次事务提交。

在当前源码里，这项能力叫 **Merge Commit / Batch Write**。FE 的 `BatchWriteMgr` 按 `BatchWriteId` 管理合并任务，由 `CoordinatorBackendAssignerImpl` 给同构请求挑出协调 BE/CN。协调节点上的 `BatchWriteMgr` 和 `IsomorphicBatchWrite` 会复用同一条 Stream Load Pipe 和执行计划，把小请求打包收口。它优化的不是单行编码速度，而是把事务、规划、RPC、版本发布和小文件的固定成本全摊薄了。代价则是多了一段可控的攒批等待时间：低流量时单条写入延迟会略微变长，窗口设得太大又会撑高单批内存占用，出故障时重试范围也会变大。

第二块是 **File Bundling**，用来解决对象存储小文件泛滥的问题。存算分离下如果每个小 Segment 都单独生成一个 S3 对象，PUT/GET 账单和元数据维护开销会非常可观。实现上，[`BundleWritableFile`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/fs/bundle_file.h) 让多个逻辑 Segment 顺序拼进同一个底层 `WritableFile` 对象，再把每个 Segment 各自的 `bundle_file_offset` 记在 Rowset Metadata 里。读取时，`BundleSeekableInputStream` 负责把逻辑偏移和长度映射回 Bundle 对象里的对应片段，上层 Segment Reader 甚至感觉不到文件被打包过。

注意它不是传统意义上的 tar/zip 压缩包：每个 Segment 原有的编码和逻辑边界全留着，只是共用了同一个对象存储 Object。好处是对象数和 PUT/GET 请求少了一大截。复杂度则挪到了偏移一致性、垃圾回收（Vacuum）引用计数和共享生命周期上：只要一个 Bundle 里还有哪怕一个 Segment 被旧版本引用着，整个物理对象就不能删。

第三块仍在持续演进的方向是**超大 Tablet 写入优化**。当单个 Tablet 膨胀超过 100GB 时，常规单线程写入和合并很容易卡壳。社区目前主要沿着三个方向改进：单 Tablet 内并行写入、避免大 Tablet 阻塞的 Compaction 策略，以及压低写入时的峰值内存。

第四块是 **Range Tablet（Shared-Data）**，用来治 Hash 分桶带来的数据倾斜。按哈希切分一旦遇到热点键或业务剧烈增长，很容易冒出几个巨无霸 Tablet，且建表时定死的桶数不好改。Range Tablet 改为按有序 Key（比如时间戳、自增 ID）的范围切分，数据长大了自动分裂，收缩了再自动合并。

在 `f977b53` 快照里，这套机制的落地边界已经很清晰了：Shared-Data 模式下 `Config.enable_range_distribution` 默认打开（`true`），建表不显式写 `DISTRIBUTED BY` 时就会自动走 Range Distribution。异步 MV 侧单独受 `enable_mv_range_distribution`（默认 `false`）控制，只有两个开关都为 `true` 时，异步 MV 才默认用 Range Distribution。动态分裂和合并由 `TabletReshardJobMgr` 调度 `SplitTabletJob` 和 `MergeTabletJob` 完成，目标 Tablet 大小由 `tablet_reshard_target_size`（默认 10 GiB）控制，单次最多分裂 `tablet_reshard_max_split_count`（默认 1024）个。回到 Shared-Nothing 模式，这组配置不会生效，依然按 Hash 或 Random 分布。

### 多 Warehouse 隔离与弹性伸缩

把底层存储和写入理顺之后，存算分离真正的云原生体验，体现在多集群隔离和按需弹缩上。

先看 **Multi Warehouse**。一个集群里可以划出多个 Warehouse，彼此计算资源独立互不干扰。针对大吞吐离线加工，还专门提供了面向 `etl_mode` 的参数配置（默认开 Spill 并支持全局排队），让长耗时的 ETL 任务不至于把高并发 BI 报表拖死。源码里，`WarehouseManager.acquireComputeResource()` 通过 `ComputeResourceProvider` 替当前查询挑出归属 Warehouse 的计算资源，后续 Coordinator 只在这个 CN 集合里部署 Fragment Instance。因此 Warehouse 隔离卡住的是**计算与调度域**，底层的共享数据依然只有一份。

再看**弹性伸缩（Auto Scaling）**。早期云数仓多半盯着 CPU 利用率做扩缩容，但 CPU 指标往往滞后，且没法直观反映有多少查询正在门口干等。所以 StarRocks 转向了基于队列深度（Queue-Based）的 Auto Scaling，用排队长度更直接地刻画真实负载。不过调优弹性策略时也不能只看一个数字：加节点不等于吞吐立刻线性翻倍，新拉起的 CN 要经历缓存预热和任务调度，而且排队变长到底是资源真不够、上游依赖没就绪，还是单条倾斜查询卡住了，也得结合监控区分开。

最后是**多 AZ（Availability Zone）部署**的演进方向。从单 Warehouse 多 CN 往跨可用区的多 Cluster 延伸，首要目标是在单 AZ 失联时保住服务不断。同时系统尽量让读请求走本 AZ 缓存、压低昂贵的跨 AZ 网络流量，并保持跨 Cluster 共享同一份数据。不过跨可用区天然要在容灾收益、额外网络延迟、多份缓存冗余和跨区流量账单之间做权衡，这里记录的是架构演进方向，并非实测故障演练结论。

## 七：可观测性与 AI Native

无论优化器和执行引擎做得多精细，生产环境里总会有意想不到的慢查询。能不能在五分钟内看清一条 SQL 到底慢在磁盘、网络、倾斜还是计划选错，靠的是可观测性工具链。最近两年，AI 也开始沿着两条不同路径渗进数据库：一条是长进 SQL 引擎里的 AI 算子，另一条则是帮 DBA 读日志和 Profile 的运维助手。

### 可观测性：Profile、Explain 与运行时监控

排查 StarRocks 慢查询，最顺手的三件套是 Profile、Explain 和 Prometheus 运行时监控（官方调优指南见[StarRocks 查询规划与调优](https://docs.starrocks.io/docs/best_practices/query_tuning/query_planning/)）。

先看 **Profile**。它记录了每个算子真实跑出来的执行时间、CPU 耗时、内存峰值、数据扫描量和 Shuffle 字节数，也支持在 Web UI 里可视化展开。看 Profile 前先记住一个避坑常识：并行执行下各个 Driver 的耗时是并列发生的，不能直接把算子累计时间加起来当成整条查询的墙钟时间（Wall Time）。

它的嵌套结构跟前面讲的 BE/CN 执行模型严丝合缝：

```text
Profile
  ├── Fragment 0..N
  │     ├── Instance 0..N
  │     │     ├── Pipeline 0..N
  │     │     │     ├── PipelineDriver 0..N
  │     │     │     │     └── Operator 0..N
  │     │     │     └── ...
  │     │     └── ...
  │     └── ...
  └── ...
```

拿一个真实的 `AGGREGATION_NODE` 切片来看，Profile 细致到连构建哈希表、算标量表达式、释放内存和转出结果 Chunk 的微秒级耗时都拆得清清楚楚：

| 指标 | 示例值 | 含义 |
|------|-------:|------|
| Active | 5s179ms | 算子 Active 时间；示例中 non-child 占比 0.01% |
| GroupingKeys | `ca_zip` | 分组键 |
| AggregateFunctions | `sum(sum(cs_sales_price))` | 聚合函数 |
| AggComputeTime | 113.465us | 构建 Hash 表并计算聚合函数的时间 |
| ExprComputeTime | 45.97us | 计算聚合函数内部标量表达式的时间 |
| ExprReleaseTime | 207.812us | 表达式相关内存释放时间 |
| GetResultsTime | 24.383us | 将 Hash 表数据转换成 Chunk 的时间 |
| HashTableSize | 19 | Hash 表中的分组数 |
| InputRowCount | 230 | 输入行数 |
| PassThroughRowCount | 0 | Streaming 聚合时未经过 Hash 表、直接输出的行数 |
| PeakMemoryUsage | 4.79 KB | 峰值内存使用量 |
| ResultAggAppendTime | 3.763us | 聚合结果追加耗时 |
| ResultGroupByAppendTime | 1.886us | Group By 结果追加耗时 |
| ResultIteratorTime | 13.829us | 结果迭代耗时 |
| RowsReturned | 19 | 返回行数 |
| RowsReturnedRate | 3 | 返回速率 |
| StreamingTime | 0ns | Streaming 聚合中聚合函数列格式转换耗时 |

数据汇总路径同样跟执行层级一一对应。每个算子把 Counter 挂到自己的 Driver Profile 上，BE/CN 的 `GlobalDriverExecutor.report_exec_state()` 先合并同构的 Driver Profile，再经 `report_exec_status` 上报给 FE。随后，FE 的 `DefaultCoordinator.updateRuntimeProfile()` 把它汇进 Query Profile。最后由 `StmtExecutor` 补齐 Summary、Planner Tracer 和 SQL 原文，统一交给 `ProfileManager` 存档。

拿着几十页 Profile 排障时，千万别一头扎进总耗时，我习惯按这四步缩小包围圈：
1. **先对比 `Max` 与 `Avg`**：同一个 Fragment 或 Operator 里如果最大值远大于平均值，多半撞上了数据倾斜、慢节点或者局部 Cache 没命中，光看平均值会把长尾直接遮掉。
2. **分清真算力、干等和 I/O**：`Operator Active Time` 高不代表 CPU 在满载干活，还得看 `InputEmpty`、`OutputFull`、磁盘 I/O 和 `Runtime Filter Wait`，确认时间究竟花在了算还是等。
3. **拿估算行数对照真实行数**：如果 CBO 猜出来只有几千行，实际跑出了几千万行，错误 Join 顺序或误选 Broadcast Join 就一下有了解释（这也是前文 Query Feedback 抓的信号）。
4. **沿着 Scan 到 Exchange 看行数放大率**：把读取行数、过滤后行数、Shuffle Bytes 和输出行数排成一串，马上就能看出谓词有没有下推、Runtime Filter 命没命中，以及哪个 Join 把中间结果撑爆了。

如果说 Profile 看的是“跑完之后发生了什么”，**Explain** 看的就是“优化器打算怎么跑”。常用命令分四档。`EXPLAIN` 给出物理 Fragment、算子、分布方式和估算值（不是内部完整逻辑树）。`EXPLAIN VERBOSE` / `EXPLAIN COSTS` 补充更细的 Slot、表达式、统计信息和 CBO Cost。`EXPLAIN ANALYZE` 会真正跑完查询并把实测指标贴回计划树。`TRACE LOGS MV` / `TRACE LOGS OPTIMIZER` 则用来追踪 MV 改写过程和优化器规则轨迹。

阅读普通 `EXPLAIN` 输出时一定要分清“猜的”和“跑的”。下面这段计划里的 `Estimates.row` 和 `cpu/memory/network/cost` 全是 CBO 代价模型的估算结果，必须结合 `EXPLAIN ANALYZE` 或 Profile 里的 `RowsReturned`、`InputRowCount` 一起看，才有实测依据：

```
- Output => [69:count]
    - TOP-100(FINAL)[69: count ASC NULLS FIRST]
            Estimates: {row: 1, cpu: 8.00, memory: 8.00, network: 8.00, cost: 68669801.20}
        - TOP-100(PARTIAL)[69: count ASC NULLS FIRST]
                Estimates: {row: 1, cpu: 8.00, memory: 8.00, network: 8.00, cost: 68669769.20}
            - AGGREGATE(GLOBAL) []
                    Estimates: {row: 1, cpu: 8.00, memory: 8.00, network: 0.00, cost: 68669737.20}
                    69:count := count(69:count)
                - EXCHANGE(GATHER)
                        Estimates: {row: 1, cpu: 8.00, memory: 0.00, network: 8.00, cost: 68669717.20}
                    - AGGREGATE(LOCAL) []
                            Estimates: {row: 1, cpu: 3141.35, memory: 0.80, network: 0.00, cost: 68669701.20}
                            69:count := count()
                        - HASH/INNER JOIN [9:ss_store_sk = 40:s_store_sk] => [71:auto_fill_col]
                                Estimates: {row: 3490, cpu: 111184.52, memory: 8.80, network: 0.00, cost: 68668128.93}
                                71:auto_fill_col := 1
                            - HASH/INNER JOIN [7:ss_hdemo_sk = 25:hd_demo_sk] => [9:ss_store_sk]
                                    Estimates: {row: 19940, cpu: 1841177.20, memory: 2880.00, network: 0.00, cost: 68612474.92}
                                - HASH/INNER JOIN [4:ss_sold_time_sk = 30:t_time_sk] => [7:ss_hdemo_sk, 9:ss_store_sk]
                                        Estimates: {row: 199876, cpu: 69221191.15, memory: 7077.97, network: 0.00, cost: 67671726.32}
                                    - SCAN [store_sales] => [4:ss_sold_time_sk, 7:ss_hdemo_sk, 9:ss_store_sk]
                                            Estimates: {row: 5501341, cpu: 66016092.00, memory: 0.00, network: 0.00, cost: 33008046.00}
                                            partitionRatio: 1/1, tabletRatio: 192/192
                                            predicate: 7:ss_hdemo_sk IS NOT NULL
                                    - EXCHANGE(BROADCAST)
                                            Estimates: {row: 1769, cpu: 7077.97, memory: 7077.97, network: 7077.97, cost: 38928.81}
                                        - SCAN [time_dim] => [30:t_time_sk]
                                                Estimates: {row: 1769, cpu: 21233.90, memory: 0.00, network: 0.00, cost: 10616.95}
                                                partitionRatio: 1/1, tabletRatio: 5/5
                                                predicate: 33:t_hour = 8 AND 34:t_minute >= 30
                                - EXCHANGE(BROADCAST)
                                        Estimates: {row: 720, cpu: 2880.00, memory: 2880.00, network: 2880.00, cost: 14400.00}
                                    - SCAN [household_demographics] => [25:hd_demo_sk]
                                            Estimates: {row: 720, cpu: 5760.00, memory: 0.00, network: 0.00, cost: 2880.00}
                                            partitionRatio: 1/1, tabletRatio: 1/1
                                            predicate: 28:hd_dep_count = 5
                            - EXCHANGE(BROADCAST)
                                    Estimates: {row: 2, cpu: 8.80, memory: 8.80, network: 8.80, cost: 44.15}
                                - SCAN [store] => [40:s_store_sk]
                                        Estimates: {row: 2, cpu: 17.90, memory: 0.00, network: 0.00, cost: 8.95}
                                        partitionRatio: 1/1, tabletRatio: 1/1
                                        predicate: 45:s_store_name = 'ese'
```

至于全局水位，则由 Prometheus 运行时监控指标托底，涵盖查询侧的 QPS、延迟、错误率，以及节点侧的 CPU、内存、磁盘和网络。集群指标帮你发现系统是不是正在整体拥塞，单条慢查询的根因最终还是得回到计划和 Profile 里找证据。

### AI Native：SQL 内 AI 算子与运维助手

把 AI 融进数据库时，最容易混为一谈的是“内核里的 AI 函数”和“外围的 AI 运维助手”。它们分属完全不同的集成层，权限边界、模型费用和输出校验逻辑也不一样。

先看长在 SQL 引擎内部的 **AI 函数**。普通的标量函数比如 `a + 1` 又快又便宜，优化器可以随便把它塞进 Filter、或者在多个 CTE 分支里各算一遍。可一旦函数背后是外部大模型调用，每多调一次都要真金白银花网络延迟和 Token 费。

所以在 `f977b53` 快照的优化器里，专门替 AI 函数画了一道独立边界。`AIFunctionLoweringRule` 会在谓词下推之前，把出现在 Project、Filter、Values、Join 里的 AI 调用统一抽出来，沉进专门的 `LogicalAIProjectOperator`。紧接着，`AIFunctionPlacementValidator` 严禁 AI 调用再流窜到其他算子或嵌套表达式里，只允许它作为 AI Project 的直接输出。

把边界圈死以后，普通优化规则就能放心围着它省钱了。只要排序键只依赖透传列，`PushDownTopNBelowAIProjectRule`（受 `enable_ai_topn_pushdown` 控制）就会把 TopN 推到 AI Project 下面，先筛掉不进前几名的行，少调很多次模型。同时，`ForceCTEReuseRule.forCallsMatching(AiFunctionExtractor::isAICall)` 保证同一个 AI 调用被多个 CTE 引用时只算一次。落到 BE 执行侧，由 `AISinkOperator`、`AISourceOperator` 和 `AIProjectProcessor` 接手，把行批次转成异步外部任务、等结果回来再回填，同时正确传播查询取消信号。

另一条线则是面向 DBA 和研发的产品级工具 [StarRocks AI Agent](https://ai-agent.starrocks.com/)。它站在引擎外部，利用 RAG 文档检索、Profile 解读和表结构建议帮人排障，同时也有面向线上监控异常检测、计算节点 CPU/Mem/Disk 告警和根因分析的运维 Agent 方向。

| 功能 | 说明 |
|------|------|
| **Profile 分析** | AI 自动分析 Query Profile，定位性能瓶颈 |
| **Query 优化** | 根据 SQL 和 Profile 给出优化建议 |
| **文档搜索** | 基于 RAG 的文档检索 |
| **Table 优化** | 表结构设计建议（Partition、Distribution 等） |

不过用这类工具时得守住一条工程底线。AI 给出的诊断结论必须能溯源到具体的指标、计划和日志证据，不能替代执行验证。至于自动下发线上运维变更，更是需要严格授权、限额和回退机制，目前的描述还不能等同于已经完全验证的无人值守自治运维。

## 八：性能 Benchmark & 竞对分析

源码拆完了，最后落回大家选型时最常拿来翻看的跑分和竞品对比。读任何数据库的 Benchmark，先记住一条原则：离开具体负载形态和资源配置谈“快几倍”没有意义。面向线上用户的分析服务，还得把延迟、并发和数据新鲜度放在一张桌子上看，不能只盯着单条查询的最快成绩。

### 单表与多表基准测试

按查询复杂度，常见的分析基准可以分成单表扫描和多表关联两类。

单表场景里最常被引用的是 [ClickBench](https://benchmark.clickhouse.com/)，它主要检验扫描、过滤和聚合路径（覆盖不到事务更新和复杂分布式 Join）。StarRocks 在 ClickBench 上有两个针对性很强的优化点。第一是 `SELECT COUNT(*)` 直接走 Meta Scan 读 Tablet 元数据，免掉全表扫。第二是单机优化：MPP 架构天生按多机设计，过去哪怕单机跑也要绕一道本地回环网络拷贝，优化后可以直接 Bypass 掉 Localhost 网络。不过在纯单机并行 Hash Table 等细节上，DuckDB 和 ClickHouse 非常激进，StarRocks 也在持续追赶。

另一个经典的数仓基准是 SSB（Star Schema Benchmark）和打宽后的 SSB Flat。StarRocks 在 SSB 上表现突出，靠的正是前面拆解过的三板斧：向量化执行、免去跨机 Shuffle 的 Colocate Join，加上把维度过滤提前推回事实表的 Runtime Filter。

再往更复杂的多表关联走，就是 TPC-H 和 TPC-DS。原始分享材料里记录过几组有代表性的对比观察。内表场景下，材料报告了相对 Snowflake 约 3X 的成绩。我没有在同环境独立复现，没法把倍数硬归因到单一特性，但聚合下推到 Scan、Runtime Filter 剪枝以及 CTE Reuse 避免重复计算，都是值得重点核查的因素。湖上场景则报告了直查湖上表相比 Trino 约 3X 的提升，以及查 Iceberg 外表相比 Databricks Delta Table 约 2X 的提升。

把原图里的几组实测背景展开，可以看到具体的配置和缓存差异：

| 测试场景 | 数据/资源配置 | 对比结论 |
|----------|---------------|----------|
| 直接查询数据湖 | Iceberg、TPC-H、4 个 `16C128G` 计算节点 | Q1～Q22 中 StarRocks 的柱状耗时整体显著低于 Trino，综合快约 3～5 倍 |
| 内表与数据湖 | Q01～Q13；`lake_no_cache`、`lake_with_cache`、`native` 三组 | 内表查询相比直接查湖约有 3 倍性能提升 |
| Local Cache | Q01～Q13，命中本地缓存 | `lake_with_cache` 的耗时与 `native` 基本持平；该对比尚未利用 StarRocks Colocate 等内表特性 |

跳出跑分看产品定位，StarRocks 和几家常见竞品的差异主要在生态重心和架构取舍上：

| 竞品 | 定位 | 特点 | 与 StarRocks 对比 |
|------|------|------|--------------------|
| **ClickHouse** | 列式分析数据库 | 需按版本检查部署模式、数据湖与 MV 能力 | 应用相同资源和查询集比较，不能概括为单机或分布式的绝对领先 |
| **Trino** | 湖上引擎 | 湖上生态完善，Failover 能力强 | StarRocks 湖上性能追赶中，内表优势明显 |
| **Snowflake** | 云数仓 | SaaS 模式，生态完善 | StarRocks 开源 + 性能优势，Snowflake 生态优势 |
| **Databricks** | 湖仓一体 | Delta Lake 生态，AI 集成 | StarRocks 在 Iceberg 生态追赶，Delta 支持较弱 |

### 如何正确解读这些 Benchmark

因为上面的倍数都引自原始分享材料，我没有在完全相同的硬件、数据版本和配置参数下重跑一遍，所以更适合把它们当成特定条件下的参考信号，而不是无条件的产品胜负。真要做跨系统选型压测，至少要把下面五类变量摊开对齐，结论才站得住脚：

| 维度 | 必须控制或披露的变量 |
|------|----------------------|
| 数据 | Scale Factor、数据格式、压缩算法、文件大小、分区与排序方式 |
| 资源 | 节点数、CPU 型号与核数、内存、磁盘/对象存储、网络带宽 |
| 系统 | 版本/Commit、配置、并发、资源组、统计信息、Compaction 状态 |
| Cache | 冷启动/热启动、OS Page Cache、Data Cache、元数据缓存是否预热 |
| 结果 | 单 Query 延迟与吞吐分开报告，给出多轮 P50/P95 而非只取最佳值 |

比起拿 Benchmark 证明谁“绝对更快”，我更喜欢把它当成一面映照源码机制的镜子。跑 ClickBench，重点看 Scan、表达式和单机路径开销。跑 SSB，重点验 Colocate Join 和 Runtime Filter。跑 TPC-H 和 TPC-DS，验的是 CBO、统计信息、复杂 Join 和内存 Spill。到了湖上基准，就得多盯一眼文件裁剪、Connector、对象存储和本地 Cache。

### 关键源码阅读索引与选型边界

如果你想顺着这篇文章亲手去翻一遍 StarRocks 源码，下面这张索引表把所有关键入口都锚定到了分析基线，方便直接点开核对：

| 主题 | 建议入口 | 阅读重点 |
|------|----------|----------|
| SQL 生命周期 | [`StatementPlanner.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/StatementPlanner.java) | Analyze → Transform → Optimize → ExecPlanBuild |
| CBO | [`QueryOptimizer.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/QueryOptimizer.java) | RBO、Memo、CBO、Physical Rewrite |
| 分布式调度 | [`DefaultCoordinator.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/qe/DefaultCoordinator.java) | ExecutionDAG、实例放置、RPC、Profile |
| Pipeline | [`fragment_executor.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/pipeline/fragment_executor.cpp) | Fragment 准备、Pipeline 构建、Driver 提交 |
| Driver 调度 | [`pipeline_driver_executor.cpp`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/pipeline/pipeline_driver_executor.cpp) | 时间片、阻塞/唤醒、Profile 上报 |
| Hash Join | [`join_hash_table_descriptor.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/exec/join/join_hash_table_descriptor.h) | Chained/Linear、Probe State、Coroutine |
| 主键表 | [`tablet_updates.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/tablet_updates.h) | EditVersion、Apply、Primary Index、DelVector |
| Runtime Filter | [`runtime_filter_probe.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/runtime/runtime_filter/runtime_filter_probe.h) | Probe 下推、等待、选择率与 Chunk 过滤 |
| MV | [`MvRewritePreprocessor.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/sql/optimizer/MvRewritePreprocessor.java) | 候选准备、新鲜度、改写策略 |
| Connector | [`ConnectorMetadata.java`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/fe/fe-core/src/main/java/com/starrocks/connector/ConnectorMetadata.java) | Catalog SPI、分区与 Remote Files |
| Shared-Data | [`tablet_manager.h`](https://github.com/StarRocks/starrocks/blob/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1/be/src/storage/lake/tablet_manager.h) | Metadata、Txn Log、Location、Cache、Compaction |

落回真实选型，最好先把自己的数据新鲜度、并发度和恢复要求写清楚，再拿目标版本的执行计划和 Query Profile 实打实核对瓶颈。每一项核心能力都有对应的前置代价：CBO 离不开新鲜统计信息，Runtime Filter 救不了烂 Join 顺序，Pipeline 引擎也变不出魔法去消除数据倾斜。主键表要替索引和 Compaction 买单，异步 MV 需要同时满足等价改写和新鲜度，Shared-Data 上线后则必须紧盯元数据请求量和本地 Data Cache 命中率。

如果你对 StarRocks 某些内核子模块的源码细节还想继续深挖，可以按主题对照我站内另外几篇专项拆解：
- 内置函数与向量化列契约：[《StarRocks 内置函数实现原理：从函数解析到向量化执行》]({{< relref "2023-04-06-starrocks-built-in-functions.md" >}})
- Hash Join / Agg 哈希表内存布局：[《OLAP 查询引擎中的 Hash Table 深度调优》]({{< relref "2026-11-19-olap-hash-table-design-and-tuning.md" >}})
- 外连接 Runtime Filter 下推安全边界：[《外连接场景下的 Dynamic Filter 下推边界》]({{< relref "2026-08-24-dynamic-filter-outer-join.md" >}})
- 物化视图透明改写与增量维护：[《物化视图透明改写、AggState 与推荐演进》]({{< relref "2026-11-22-mv-transparent-rewrite-aggstate-and-recommendation.md" >}})

### 源码基线与上游路径演进说明

这篇文章的主调用链锚定在 StarRocks 提交 [`0fd27fd`](https://github.com/StarRocks/starrocks/tree/0fd27fd409f3a1ad8a4634d30baf8f22f48254f1)（2026-03-30），并对照后续快照 `f977b53`（2026-09-22）完成了关键机制复核。核心调用链（`StmtExecutor`、`QueryOptimizer`、`DefaultCoordinator`、`PipelineDriver`、`JoinHashMapMethodType`）保持稳定，上游的目录重组与演进主要集中在以下几处：

| 旧位置（`0fd27fd`） | 新位置（`f977b53`） |
|---|---|
| `be/src/exec/pipeline/fragment_executor.{h,cpp}` | `be/src/orchestration/fragment_executor.{h,cpp}` |
| `be/src/exec/pipeline/{fragment_context,pipeline,pipeline_driver}.*` | `be/src/exec/runtime/` |
| `be/src/storage/runtime_range_pruner.hpp` | `be/src/compute_env/runtime_range_pruner.hpp` |
| `be/src/exec/sort/merge_path.*` | `be/src/compute_env/sorting/merge_path.*` |
| `fe/.../warehouse/WarehouseManager.java` | `fe/.../server/WarehouseManager.java` |
| `be/src/storage/lake/lake_primary_index.*` | `be/src/storage/lake/lake_persistent_index.*` |

对照最新快照，还有四项值得留意的行为变化：
- Range Distribution 默认开启：Shared-Data 下 `Config.enable_range_distribution` 默认 `true`，由 `TabletReshardJobMgr` 自动分裂或合并（目标 10 GiB，单次上限 1024）。
- AI 函数独立算子边界：FE 新增了 `AIFunctionLoweringRule`、`PushDownTopNBelowAIProjectRule` 与 `ForceCTEReuseRule`，BE 新增了 `AISinkOperator`/`AISourceOperator` 与 `AIProjectProcessor`。
- 增量 MV 与改写解耦：刷新处理器细分为 `MVPCTRefreshProcessor`、`MVIVMRefreshProcessor` 和 `MVHybridRefreshProcessor`，且 `refresh_mode=INCREMENTAL/AUTO` 默认不直接参与查询透明改写。
- Runtime Min/Max 溢出保护：`runtime_range_pruner.hpp` 针对 `slot ± c` 单调表达式反解范围，并用 `__builtin_sub_overflow` 拦截溢出误裁（`d3002ab`）。
