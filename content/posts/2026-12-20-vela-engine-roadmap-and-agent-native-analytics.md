---
title: "从单机原型到 Agent 原生分析引擎：Vela 架构演进、实测与下一阶段 Roadmap"
slug: "vela-engine-roadmap-and-agent-native-analytics"
date: 2026-12-20T13:10:00+08:00
lastmod: 2026-12-20T13:10:00+08:00
categories:
  - 数据库
  - AI Infra
tags:
  - 查询优化器
  - 向量化执行
  - Apache Calcite
  - Agent Runtime
  - MCP
  - Semantic Operators
description: "记录自研分析型数据库 Vela 在 684da85 阶段的完整演进：从 Keep-Alive 非饿死与算子级 EXPLAIN ANALYZE、ZoneMap/RuntimeFilter/RAII Spill、反馈驱动 CBO 与 VELACOL1 列式传输，到面向 LLM/Agent 的安全预检、句柄下钻、批量语义缓存 AI UDF 与原生 MCP 协议；结合 TPC-H SF1 全量 22/22 对标 DuckDB 的实测帕累托拆解，反推出可量化追踪的 V2 演进 Roadmap。"
draft: false
toc: true
math: true
---

对自研分析型数据库而言，跑通 TPC-H 22/22 和 TPC-DS 99/99 往往是一个极具迷惑性的里程碑。单条查询在干净内存里跑出正确结果，很容易让人误以为引擎已经“接近可用”——直到你把它真正放进两个现实场景：一边是并发长连接、倾斜分布与超内存排序的常规分析负载，另一边是正在成为数据库新主力的 **AI Agent**。

这两类负载会在四个意想不到的位置同时击穿一个单机原型：

1. **连接池饿死与黑盒排障**：为了复用 TCP 连接引入 HTTP/1.1 Keep-Alive 后，如果一个工作线程直接绑死一条长连接，客户端只要挂起 12 条空闲连接，后端仅有 2–8 个工作线程的计算池就会瞬间全线假死；更棘手的是，没有算子级执行画像与查询取消链路，慢查询既看不清耗时落在扫描、连接还是排序，也无法中途止损。
2. **内存无界与计划失真**：没有基于代价的基数反馈与外部落盘（Spill-to-Disk），一条遇到列相关性的过滤条件会把优化器的独立性假设拉偏几个数量级，而一次大表 `ORDER BY` 会直接把进程送进 OOM Killer。
3. **传输序列化悄悄吃掉内核红利**：当底层扫描已经压缩到几十毫秒时，把 18,000 行结果逐格格式化成对齐 ASCII 文本或 JSON 字符串，CPU 序列化本身就会成为新的主瓶颈。
4. **LLM Agent 的“盲探”使用方式**：人类分析师会先看表结构、写 `LIMIT 20`、再逐步下钻；而 Agent 习惯直接发 `SELECT *`、拼错列名反复重试、在多表探索里随手写出笛卡尔积、或者对未过滤的百万行全表调用昂贵的 `AI_CLASSIFY` 语义算子——传统数据库既没有 Token 预算意识，也没有“零扫描预检 + 物化句柄下钻”的交互原语。

本文记录我们近期对个人自研分析引擎 [Vela]({{< relref "/projects/vela" >}})（Apache Calcite / Substrait 前端 + 纯安全 Rust Arrow 列存引擎 `veladb`）做的一次系统性架构收敛与演进（基线提交 `684da85`）。此前我们在单点原理笔记中分别拆解过 [Calcite 的代价与物理属性]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}})、[Hash Join 的构建与探测机制]({{< relref "2026-08-26-dive-hash-join.md" >}})、[AI Functions 与语义数据管线]({{< relref "2026-11-20-ai-functions-and-llm-data-pipelines.md" >}}) 以及 [Coding Agent Runtime 与 MCP 协议边界]({{< relref "2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md" >}})；这篇文章则把这些设计原则真正落进同一套可运行的系统里，用 **TPC-H SF1 全量 22/22 对标同机 DuckDB 1.1.3** 与 **M1–M4 / Agent 机制微基准** 给出诚实的量化账本，并据此反推面向后续迭代的 **V2 Roadmap**。

![Vela 684da85 四层演进与 Agent 原生全栈架构：客户端/MCP、Calcite 控制面、纯安全 Rust 执行治理内核与 Arrow MVCC / TableProvider 存储层](/images/diagrams/db-vela-evolution-and-agent-architecture.svg)

---

## 一、从“能跑基准”到“可控服务”：为什么先补 M1 治理，而不是继续堆算子？

在把历史遗留执行分支收敛为 **Calcite + Rust `veladb`** 单一主线后（早期增量流式试验模块 `dbsp/` 已在此前的 `4c5f506` 中独立移出仓库，使核心主线彻底聚焦 OLAP 批分析与服务化演进），我们并没有立刻去追更多冷门算子，而是先补齐了 **M1（稳定性、资源治理与可观测性）**。原因很朴素：如果执行层没有统一的追踪、限流和止损语义，后续任何性能优化都既难以归因，也无法安全上线。

### 1.1 解耦 Keep-Alive I/O 与有界计算池

在旧版 `veladb.rs` 里，HTTP 服务采用固定大小线程池直接 `accept()` 并循环读取 Keep-Alive 请求。一旦并发客户端数量超过计算线程数（哪怕这些连接在请求间隙完全空闲），新请求就会在内核 `accept` 队列里无限排队。

解法是把 **连接生命周期** 与 **计算并发度** 彻底拆开：
- 每条 TCP 连接由轻量 I/O 线程持有状态与读超时，负责帧解析与响应写回，不占用计算配额；
- 真正的 SQL/Substrait 执行请求统一提交到受 `VELADB_COMPUTE_THREADS` 约束的有界计算池，配合 `Arc<RwLock<Engine>>` 实现多读并发、写独占一致；
- 同时在进程内引入全局 `ThreadBudget`（`src/runtime.rs`），在并行扫描与并行探测算子派生子线程前先申请剩余线程配额，避免 \(N\) 个并发查询各自开 \(P\) 个线程造成 \(N \times P\) 的 CPU 过订（Oversubscription）与上下文切换抖动。

同时，我们在一次集成排障中踩过一个细小但典型的网络帧坑：非分块响应原先分两次 `write_all` 分别写 HTTP Header 与 Body，导致高吞吐下容易拆成两个 TCP 段，弱客户端单次 `recv()` 只读到响应头。合并为单次连续缓冲写入后，既减少了系统调用，也消除了拆包毛刺。

### 1.2 统一 `QueryContext`、算子级 `EXPLAIN ANALYZE` 与零克隆 Spool

我们在 Rust 内核抽象了贯穿整条物理执行树的 `QueryContext`（`src/runtime.rs`），把四类治理原语绑定到同一个全链路 `X-Vela-Query-Id` 上：

1. **协作式取消与超时（`CancelToken`）**：通过 `X-Vela-Timeout-Ms` 或 `POST /queries/cancel` 触发原子取消标记；扫描、哈希构建/探测、聚合和排序每处理 `2048` 行检查一次位掩码（`idx & 2047 == 0`），把取消开销摊薄到可忽略，并按错误语义精确映射 HTTP 状态码（超时 `408`、主动取消 `499`、内存超限 `429`、参数/语法错误 `400`、上游路由失败 `502/503/504`）。
2. **层级内存记账（`MemoryPool` / `MemoryTracker` / `MemoryGuard`）**：利用 RAII 守卫在算子分配行缓冲与哈希表时原子预留字节并在离开作用域时自动释放。一旦触发硬上限（`X-Vela-Max-Memory-Bytes` 或全局配额），立即返回结构化 `Error::ResourceLimit`（HTTP `429`），绝不放任进程被操作系统 OOM 击杀。
3. **算子级 `EXPLAIN ANALYZE`**：打开 `X-Vela-Analyze: true` 后，每个物理算子都会记录 `exec_mode`（`vectorized` / `row_fallback` / `spill` / `spool`）、`rows_in` / `rows_out`、`batches`、`zonemap_pruned_chunks` / `zonemap_total_chunks`、`runtime_filter_pruned`、`spill_bytes`、`ai_udf_calls` / `ai_udf_cache_hits`、`wall_us` 和 `peak_mem_bytes`，通过响应头 `X-Vela-Profile` 回传前端并同时汇总到 FE+BE 联合的 Prometheus `/metrics/all`。
4. **零克隆 `SpoolCache`**：针对 CTE 复用和重复子计划，把原本每次命中都深拷贝整份 `Vec<Row>` 的缓存改为 `Arc<Vec<Row>>` 共享引用，并在 `FrontendServer` 中加入优雅停机（`stop(2)` + 线程池排干）。

---

## 二、执行层提速与内存底线（M2）：ZoneMap、RuntimeFilter、组合式 Batch 与 RAII Spill

有了算子级 `EXPLAIN ANALYZE` 这双眼睛，执行层（M2）的改造就能精准对准真实热点，而不是盲目重构。

### 2.1 扩展 `ChunkZone` 到浮点与文本

Vela 的列存表把列数据按 `8,192` 行切分为不可变 Chunk。早期 `ChunkZone` 仅记录 `Int` 和 `Date` 的 `min/max`，导致大量带分数阈值或区域编码过滤的查询不得不全表扫描。我们在 `storage/column/mod.rs` 中补齐了 `FloatRange`（显式跳过 `NaN` 污染并按总序比较边界）与 `TextRange`（按 UTF-8 字典序维护块级最小/最大字符串），并在 `execution/vector/filter.rs` 中将跳过的 Chunk 数直接回报 `QueryContext`。

### 2.2 把 `IntRuntimeFilter` 真正接进热路径：一次真实的架构纠偏

在星型模型多表连接里，维度表过滤后往往只剩几行或几百行，而事实表动辄百万行。即使哈希连接已经把小表作为 Build 侧，大表 Probe 侧仍需为每一行做哈希表查找与内存随机访问。

我们实现了零 `unsafe` 的 64-bit 分块布隆过滤器加范围边界 `IntRuntimeFilter`（以及 `TextRuntimeFilter`，`execution/runtime_filter.rs`）。设构建侧不同键数为 \(m\)，取 2 幂位图大小 \(B\) 与双独立 64 位哈希（SplitMix64 混洗），理论误判率近似满足：

$$p_{\text{fp}} \approx \left(1 - e^{-k m / B}\right)^k$$

任何键只要落在 \([\min, \max]\) 之外或任一探针位为 `0`，即可在 L1 缓存内直接淘汰，且数学上保证 **零假阴性（False Negative = 0）**。

最初我们把 `IntRuntimeFilter` 接入了 `physical/join.rs`（`InputPlan::Join`）和新建的组合式 `BatchOperator` 管线（`execution/batch.rs`），却在端到端验证里抓到一个极具启发性的现象：对一条典型的两表内连接聚合查询，实测 `EXPLAIN ANALYZE` 显示 `runtime_filter_pruned = 0`。顺着 `X-Vela-Profile` 反查执行树才发现，Vela 的 Substrait 物理规划器会把绝大多数多表内连接与星型聚合折叠进 `JoinedTable::int_key_join`（供 `NamedInnerJoin`、`CrossJoinPlan` 与 `JoinHashAggregate` 共用），而不会落入通用的 `InputPlan::Join`！

把 `IntRuntimeFilter` 直接内嵌进 `JoinedTable::int_key_join`（`execution/join.rs`）并把 `CrossPlan` 的派生子查询同步接入 `QueryContext` 后，全引擎所有星型内连接瞬间共享了 RuntimeFilter 裁剪能力——在后文 18,000 × 2 的受控实测中，**`17,982 / 18,000`（`99.90%`）** 的 Probe 行在触碰 `HashMap` 之前就被拦截（2 条真命中 + 16 条布隆误判，实测误判率仅 `0.09%`）。

### 2.3 组合式 `RecordBatch` 管线与 RAII 外部落盘（Spill-to-Disk）

为了给后续彻底摆脱 `Vec<Row>` 中间物化铺路，我们在 `execution/batch.rs` 中落地了可组合的 Arrow `RecordBatch` 算子原型（`BatchOperator`、`BatchScan`、`BatchFilter`、`execute_batch_inner_join`、`execute_batch_aggregate`），支持把构建侧产出的 `RuntimeFilter` 下推到扫描侧做 Chunk 级预剪枝，并与原生 SQL 参考路径做了严格的一致性单测对照。

而在内存底线侧，我们新增了 `execution/spill.rs`，为 `Sort` 与 `HashAggregate` 提供 **RAII 外部溢写**：
- 当中间态估算内存超过 `VELADB_SPILL_THRESHOLD_BYTES`（或单查询头 `X-Vela-Spill-Bytes`）时，有序归并排序自动切分为固定大小的内存 Run，排序后以自描述二进制帧写入由 `TempSpillFile` 托管的临时文件，最后通过最小堆执行 K 路归并（`external_sort_rows`）；聚合则按哈希分区落盘后再逐分区收敛（`partitioned_spill_aggregate`）。
- 临时文件借助 Rust `Drop` 语义保证无论查询成功、报错还是中途取消都会自动清理，不留磁盘孤儿。

---

## 三、优化器闭环与传输协议（M3）：富统计信息、轻量 HBO 与列式流式 Wire

前后端分离架构（Java Calcite FE + Rust BE）最大的工程张力在于**信息割裂**：优化器在 JVM 里凭静态假设估基数，执行引擎在 Rust 里看见真实行数，跑完却随手丢掉；同时结果集跨进程过 HTTP，编码开销极易掩盖执行提速。M3 围绕这两道裂缝做了三项闭环改造。

### 3.1 直方图 + Top-5 MCV 与 `CardinalityFeedback`（轻量 HBO）

1. **按 `commit_id` 缓存的富表统计（`storage/store/mod.rs`）**：每张表在当前快照版本上懒计算并缓存一次 `TableStats`（通过 `Box` 隔离避免枚举膨胀），除基础行数、NDV 和空值率外，补充 **16 桶等深直方图（Equi-Depth Histogram）**、**Top-5 高频值（MCV）** 以及 Float/Text Min-Max，并通过 `/stats` 下发前端。
2. **增强选择率推导（`CatalogStats.java`）**：升级 `VelaSelectivityHandler`，支持数值与字符串范围谓词（`<, <=, >, >=`）、Calcite `SEARCH`/`Sarg`（覆盖 `BETWEEN` 与 `IN` 集合）、基于容斥原理的 `OR`（\(s(A \lor B) = s(A) + s(B) - s(A)s(B)\)）、`IS [NOT] NULL`、MCV 精确频率查表以及多列组合 NDV。
3. **反馈驱动 CBO 闭环（`CardinalityFeedback.java`）**：仅靠单列直方图永远算不准列相关性（例如 `k < 100 AND payload LIKE 'payload-chunk-0-%'`）。我们在前端维护一个按 `(commitId, relFingerprint)` 索引的有界 LRU 反馈缓存，每次 `EXPLAIN ANALYZE` 带回后端实测 `rows_out` 后自动回灌。实测中，前述相关谓词首次估算为 `151.21` 行（相对真实 `100` 行高估 `+51.2%`），一轮反馈回灌后，二次编译立刻精准收敛至 **`100.00` 行（误差 `0.0%`）**；当表发生写入、`commit_id` 递增时，旧反馈自动失效，杜绝陈旧统计误导计划。

### 3.2 流式分块传输与 `VELACOL1` 列式二进制协议

在 `veladb.rs` 中，我们新增了两项传输层能力：
- **`X-Vela-Stream: true`**：启用 HTTP/1.1 `Transfer-Encoding: chunked`，让大结果集无需等待整包拼接即可按批次流式吐出，降低首字节延迟（TTFB）与服务端峰值内存。
- **`X-Vela-Format: columnar`（`VELACOL1`）与 `json`**：定义紧凑的列式二进制协议（魔数 `VELACOL1` + 列元数据 + 每列按位打包的 Validity Bitmap + 定长小端数值/长度前缀 UTF-8 缓冲区）。后文实测揭示了一个非常有意思的反直觉现象：在 18,000 行遥测数据上，`VELACOL1` 的字节数略大于 `json`，但端到端耗时反而快 **`1.52×`**、比 `table` 快 **`4.11×`**——因为在本地高带宽回路上，**CPU 把整数和浮点数格式化为十进制文本并做 JSON 转义的开销，远大于多传约 `226 KiB` 原始字节的内存与回路拷贝开销**。

---

## 四、面向 LLM/Agent 时代的重构（M4 + Agent Native）：从“给人敲 SQL”到“给智能体做数据工作台”

在另一篇分析 [Coding Agent Runtime 与 MCP 协议]({{< relref "2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md" >}}) 的文章里，我们讨论了宿主运行时如何围绕 KV 缓存与上下文窗口治理工具调用。反过来站在**数据库引擎**这一侧看，如果把传统 JDBC/CLI 接口原封不动地包一层 MCP 喂给大模型，几乎必然撞上四堵墙：

| Agent 查询数据库的典型故障 | 传统 OLAP 接口的盲区 | Vela 的 Agent 原生原语 |
| :--- | :--- | :--- |
| **盲写 SQL 撞错列名 / 笛卡尔积拖垮集群** | 语法或运行报错只给一行文本，缺乏零扫描风险闸门 | `POST /agent/preflight`（`PlanAnalyzer` 拦截笛卡尔积与超大扫描 + Levenshtein `did_you_mean` 自愈候选） |
| **一次 `SELECT *` 吐出几万行打爆上下文窗口** | 结果集全量序列化返回，没有 Token 预算与二次下钻引用 | `POST /agent/query`（按 `max_rows` / `max_chars` 截断预览 + 自动列级 Profile + `save_handle` 物化 `_handle_*` 句柄表） |
| **多轮探索过程中底层数据漂移，前后结论矛盾** | 每次独立查询读取最新快照，缺少显式版本锚定与假设隔离 | `POST /agent/snapshot`（固定 MVCC `snapshot_id`）+ `POST /agent/sandbox`（受控 `_sandbox_*` 隔离表实验与清理） |
| **对未过滤大表逐行调用 LLM 算子导致账单爆炸** | 标量 UDF 黑盒逐行求值，缺少过滤下推、批内去重与跨查询缓存 | 声明式 `VEC_*` / `AI_*` 扩展 + 谓词下推后批处理去重 + 内容寻址 `SemanticCache` |

### 4.1 五个 Agent HTTP 端点与零依赖原生 MCP Stdio Server

前端新增 `PlanAnalyzer.java` 与 `AgentEndpoint.java`，向外部统一暴露 `/agent/{schema,preflight,query,snapshot,sandbox}` 五个接口：
- `GET /agent/schema` 输出面向大模型上下文压缩过的表结构与列统计摘要，替代多轮 `SHOW TABLES` + `DESCRIBE`；
- `POST /agent/preflight` 在不扫一行数据的前提下完成解析、校验、CBO 成本估算与风险定级（`safe` / `warn` / `blocked`），拼错表名或列名时通过编辑距离给出 `did_you_mean`；
- `POST /agent/query` 支持携带 `max_rows`、`max_chars` 与 `save_handle`，大结果集只把受控预览与列分布摘要送入模型上下文，完整结果原地落成 `_handle_<name>` 临时表，供 Agent 下一轮用极低成本继续聚合下钻；
- 顶层提供零外部依赖的 Python MCP Stdio 服务端 [vela_mcp.py](https://github.com/LiShuMing/vela/blob/684da85/frontend/vela_mcp.py)（标准 JSON-RPC 2.0），将上述能力封装为 7 个即插即用工具（`vela_schema_profile`、`vela_preflight_sql`、`vela_query`、`vela_explain_analyze`、`vela_snapshot`、`vela_sandbox`、`vela_metrics`），任何支持 MCP 的 Coding Agent 可直接接入。

### 4.2 可插拔 `TableProvider`、主从高可用与语义/向量扩展函数

在 M4 可扩展层，我们同步打通了三块关键拼图，让 Vela 不仅能查库内表，还能直接成为 Agent 评测与混合检索的本地工作台：

1. **可插拔 `TableProvider` 与外部 JSONL 直查（`storage/provider.rs`）**：通过 `POST /external/register` 把本地 CSV、TSV 或 JSONL 文件直接注册为只读表并自动推断 Schema。Agent 运行过程中落盘的 `transcript.jsonl` 或 Eval 评测日志，无需 ETL 导入即可直接用标准 SQL 做失败率归因、延迟分位数统计与模型版本对比。
2. **跨前后端声明式向量与批量 AI UDF（`VelaExtensions.java` + `execution/registry.rs`）**：通过 Substrait 扩展命名空间 `extension:org.vela:functions_ai_vector` 注册 `VEC_COSINE`、`VEC_L2`、`VEC_DOT` 与 `AI_CLASSIFY`、`AI_EXTRACT`（兼容 Calcite 把 SQL 字符串字面量降级为 `WireType::FixedChar` 的类型细节）。执行引擎在 SQL 结构化过滤条件（如 `WHERE severity >= 2`）裁剪完毕后，才在 `ScanProjection` / `ResultOp::Project` 阶段收集残余行的去重文本，通过一次 HTTP 批请求发往外部推理服务（`VELADB_AI_UDF_URL`，离线环境提供确定性回退），并将结果写入进程级内容寻址 `SemanticCache`，避免重复文本和跨查询反复付费——与我们在 [SQL × LLM 算子融合文章]({{< relref "2026-11-22-sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline.md" >}}) 中推导的“先结构化过滤、再批去重、最后缓存复用”原则完全一致。
3. **主从健康感知路由与零 RTT 缓存失效（`BackendRouter.java`）**：前端支持动态挂载只读副本，读流量在健康节点间轮询并在副本宕机时自动故障转移回主节点；所有后端响应统一捎带 `X-Vela-Commit-Id`，前端一旦感知版本号推进立即失效本地元数据与计划缓存，无需额外 `/catalog` 轮询往返。

---

## 五、端到端实测账本：TPC-H SF1 Oracle 与机制对照实验

架构设计说得再完整，最终都要放在真实硬件和对照组里验色。所有实验均在 **Vela 提交 `684da85`（Release `veladb` + Calcite CBO `FrontendServer`）** 上实测采集，未做任何挑选性隐藏。

### 5.1 TPC-H SF1（866 万行）全量 22/22 正确性与同机 DuckDB 对标

我们在同一台 Linux 服务器（Intel Xeon Platinum 8163 @ 2.50 GHz，96 vCPU）上，用 DuckDB 1.1.3 生成 SF=1.0 全部 8 张表（共 `8,661,245` 行），批量导入 VelaDB 并执行 `CHECKPOINT`（导入加落盘耗时 `68.3 s`），随后通过真实服务化链路逐条运行全部 22 条 TPC-H 查询，并将每条输出与同机 DuckDB 1.1.3 做逐行结果核对：

- **正确性**：**`22/22` 全量通过**（`timeouts = 0`、`failed = 0`），新加入的直方图/MCV、Feedback CBO、`IntRuntimeFilter` 与解耦服务层未引入任何语义回归。
- **编译耗时**：首条 `Q01` 承受冷 JVM JIT 与 Calcite 规划器预热，耗时 `2.617 s`；进入稳态后热编译中位数立刻下降 **`74.5×`** 至 **`35.13 ms`**（最快 `Q06` 仅 `19.0 ms`）。
- **执行耗时与诚实差距**：Vela 22 条总执行耗时 **`33.702 s`**，同机 DuckDB 1.1.3 为 **`1.022 s`**（总体相差 **`32.99×`**）。但拆开逐条分布后，瓶颈呈现出极其尖锐的帕累托集中特征：

![Vela 684da85 TPC-H SF1 全量 22/22 实测拆解：前 3 条回退查询占总耗时 67.6%，列式快路径已逼近同机 DuckDB 4–6 倍](/images/diagrams/db-vela-tpch-sf1-pareto-vs-duckdb.svg)

| 查询分组（TPC-H SF1） | 代表查询与实测耗时（Vela vs DuckDB） | 占 Vela 总耗时比例 | 核心执行路径归因 |
| :--- | :--- | :---: | :--- |
| **Top 3 长尾瓶颈** | `Q21` (`12.954s` vs `0.104s`, `124.3×`)、`Q13` (`7.435s` vs `0.077s`, `97.1×`)、`Q04` (`2.378s` vs `0.027s`, `87.7×`) | **`67.6%`** (`22.77s`) | 命中 `Vec<Row>` 大规模行物化、外连接/半连接与相关 `EXISTS`/`NOT EXISTS` 行式回退路径 |
| **中段混合路径（4 条）** | `Q09` (`1.823s`)、`Q20` (`1.454s`)、`Q18` (`1.421s`)、`Q22` (`1.085s`) | `17.2%` (`5.78s`) | 多表字符串 `LIKE`、大基数分组与子查询去相关后仍有行级中转 |
| **列式/剪枝快路径（15 条）** | `Q11` (`0.072s`, `4.0×`)、`Q10` (`0.524s`, `4.4×`)、`Q07` (`0.245s`, `5.5×`)、`Q16` (`0.329s`, `5.6×`)、`Q03` (`0.230s`, `5.9×`)、`Q08` (`0.234s`, `6.4×`)、`Q06` (`0.094s`) | **`15.3%`** (`5.15s`) | 充分吃到 Chunk ZoneMap、列式 `JoinedTable`、`IntRuntimeFilter` 与向量化聚合，已进入 DuckDB 同机 `4–6.5×` 区间 |

> 注：与项目页记录的此前苹果芯片环境 SF1 耗时（`10.16 s`）相比，本次测量运行在较早代 2.50 GHz Skylake Xeon 主机上，单核 IPC 与内存带宽差异明显；因此我们在同一台机器、同一份数据集上直接与 DuckDB 1.1.3 做同场对照，才能排除硬件噪声，准确识别软件层真正的瓶颈所在。

### 5.2 M1–M4 与 Agent 原生机制的受控微基准

为了隔离验证每一项新增机制是否真实生效（而非“代码写了但热路径没走到”），我们对 `684da85` 运行了 8 组受控实验（含 3 次预热、11 次中位计时，结果与 `test_platform_e2e.py` 8/8 全通过一致）：

![Vela 684da85 M1–M4 与 Agent 原生机制受控微基准：VELACOL1 序列化较 table 快 4.11 倍，四层全链路裁剪率达 66.7% 至 99.9%](/images/diagrams/db-vela-m1-m4-empirical-bench.svg)

| 机制维度 | 实验设定 | 实测结果（Release `684da85`） | 关键工程结论 |
| :--- | :--- | :--- | :--- |
| **Keep-Alive 非饿死** | `VELADB_COMPUTE_THREADS=2`，同时钉死 `12` 条空闲 Keep-Alive Socket，并发 10 次查询 | **10/10 全部成功**，热查询中位 **`14.04 ms`**，0 阻塞 | 连接线程与计算池彻底解耦，消除慢连接拖垮池化 Worker 的隐患 |
| **Float/Text ZoneMap** | 18,000 行（3 个 `8,192` 行 Chunk），选择性过滤 `score >= 1700.0` 与 `region >= 'r17'` | 两者均剪枝 **`2/3`（`66.7%`）Chunks**，BE 扫描聚合由 `151 µs` 降至 **`91 µs`（`1.66×`）** / `121 µs` | 浮点与文本范围剪枝生效；但在亚毫秒级查询上，跨进程 HTTP+JVM 往返（`~8–10 ms`）成为主导项 |
| **IntRuntimeFilter** | 18,000 行聚合派生表 × 2 行维表 HashJoin | 提前剪枝 **`17,982 / 18,000`（`99.90%`）** Probe 行（2 命中 + 16 布隆误判，`0.09%` FPR） | 接入 `JoinedTable::int_key_join` 后全引擎内连接普惠生效，零假阴性 |
| **Wire 传输协议** | 18,000 行 × 5 列直接 BE HTTP `/sql`（11 次中位） | `table` `42.14 ms` (`932 KiB`) → `typed` `23.69 ms` (`1,103 KiB`) → `json` `15.61 ms` (`734 KiB`) → **`VELACOL1` `10.25 ms` (`960 KiB`)** | **`VELACOL1` 较 `table` 快 `4.11×`、较 `json` 快 `1.52×`**；CPU 十进制格式化与转义远比裸字节更贵 |
| **External Spill & 429 守卫** | 3,000 行排序设置 `spill_bytes=16,384`；硬限 `X-Vela-Max-Memory-Bytes=4096` | 溢写 **`138,000` 字节**，结果与内存排序**逐字节一致**（`1.61 ms` → `3.64 ms`）；超限秒返 **HTTP `429`** | 有界内存可平滑降级落盘，硬阈值可精确拦截防 OOM |
| **Feedback CBO（HBO）** | 相关谓词 `k < 100 AND payload LIKE 'payload-chunk-0-%'`（真实 `100` 行） | 首次估算 `151.21`（误差 `+51.2%`）→ `EXPLAIN ANALYZE` 回灌后估算 **`100.00`（误差 `0.0%`）** | 单轮执行即可修正列相关性估算偏差，且随 `commit_id` 变更自动失效 |
| **AI UDF 下推+去重+缓存** | 180 行工单表，过滤 `severity >= 2` 剩 60 行，调用 `AI_CLASSIFY` + `VEC_COSINE` | 冷运行仅发 **`1` 次 HTTP 批请求（`1` 条去重文本）**；热运行 **`0` 次调用、`60/60`（`100%`）缓存命中** | 相比朴素全表逐行调用，冷路径减少 **`99.4%`** 调用，热路径降为 `0` |
| **Agent 预算与 Preflight** | 1,000 行结果原始 JSON vs `/agent/query(max_rows=5, save_handle)`；笛卡尔积预检 | 上下文负载由 `43,078 B` 压至 **`1,974 B`（`21.82×` 压缩）**；笛卡尔积在 **0 扫描** 下被判 `blocked` | 保住上下文预算同时保留 `_handle_hot_slice` 全量下钻能力，MCP 7 工具实测全链路闭环 |

---

## 六、V2 持续演进 Roadmap：从实测瓶颈反推下一阶段里程碑

有了上面那张 TPC-H SF1 帕累托图和微基准账本，下一阶段的 Roadmap 就不再是空泛的功能愿望清单，而是**每一项都有明确物理瓶颈和可量化验收指标（Exit Criteria）的工程任务单**。我们将后续演进拆为三条并行主线，作为未来持续迭代与复盘的活文档基线。

### Track A · 执行内核性能：把 SF1 33.7s 压进 DuckDB 同机 3–5× 区间

| 优先级 | 里程碑与核心改造 | 瞄准的实测瓶颈 | 可量化验收指标（Exit Criteria） |
| :---: | :--- | :--- | :--- |
| **P0** | **全链路 `RecordBatch` 算子化，彻底拔除 `Vec<Row>` 热路径物化**（优先替换 `LEFT/SEMI/ANTI` Join、`EXISTS` 去相关与 `ScanProject`） | `Q21`（12.95s）+ `Q13`（7.44s）+ `Q04`（2.38s）合计占 SF1 总耗时 **`67.6%`** | `Q21`、`Q13`、`Q04` 均压降至 `< 1.0s`，SF1 总耗时从 `33.7s` 压降至 **`< 8s`**，全量 22/22 Oracle 零回归 |
| **P0** | **Morsel-Driven Pipeline 并行调度与 Late Materialization**（扫描 → 过滤 → 探测 → 分组按 2K–8K 行 Morsel 流水线推进，延迟回表读取非 Key 列） | 96 核机器上多算子间存在串行物化栅栏与宽表无谓拷贝 | SF1 多核扩展效率提升 `≥ 2×`，`Q09`/`Q18`/`Q20` 单条 `< 0.5s` |
| **P1** | **列存轻量化编码与 SIMD 字符串加速**（`VELACOL1` 与存储 Chunk 引入 Dictionary / RLE / Bitpacking、`StringView` 内联前缀加速 `LIKE` 与哈希比较） | `VELACOL1` 未压缩字节（`960 KiB`）仍高于 `json`（`734 KiB`）；`Q09`/`Q13` 字符串 `LIKE` 占比高 | `VELACOL1` 传输体积下降 **`≥ 40%`** 且保持端到端最快；字符串过滤/分组提速 `≥ 2×` |
| **P2** | **外存 Buffer Pool 与标准开放格式直读**（原生读取 Parquet / Lance / Vortex 外部文件并支持行组级 ZoneMap + 页级 LRU 缓存，替换当前全量内存加载） | `FileTableProvider` 目前仅支持 CSV/TSV/JSONL 且加载进内存表，限制超内存数据集规模 | 在 `2 GB` 内存限制下通过 SF10 TPC-H 核心查询且不触发 OOM，零拷贝直读 Parquet RowGroup |

### Track B · 优化器、并发事务与工程可靠性

| 优先级 | 里程碑与核心改造 | 瞄准的实测瓶颈 | 可量化验收指标（Exit Criteria） |
| :---: | :--- | :--- | :--- |
| **P0** | **子查询深度去相关与 Join 级 Cardinality Feedback**（把当前单表/Filter 级 HBO 扩展到多表 Join 子树与物理算子选择，并支持 Feedback 持久化） | `Q21`/`Q04`/`Q20` 存在复杂半连接/反连接计划；进程重启后 HBO 反馈清空 | Feedback 命中覆盖 Join 子树；对倾斜多表 Join（如 JOB/IMDB 子集）基数估算误差下降一个数量级 |
| **P1** | **跨进程通信降税与编译冷启动优化**（FE↔BE 引入 Unix Domain Socket / Arrow Flight 或持久二进制长连接，探索 GraalVM Native Image 或预热快照消除首查冷启动） | 首条 `Q01` 冷编译 `2.62s`；亚毫秒查询（`91 µs`）被 `~9 ms` HTTP+JVM 往返淹没 | 首查冷编译 `< 300 ms`，热查询跨 FE+BE 端到端下限从 `~9 ms` 压至 `< 1.5 ms` |
| **P1** | **乐观并发控制（OCC）多写事务与可验证崩溃恢复**（支持显式 `BEGIN / COMMIT / ROLLBACK`、Snapshot Isolation 冲突检测与确定性故障注入矩阵） | 当前采用 `RwLock` 单写锁，尚不支持高并发多写事务与跨语句原子性 | 多线程并发 `INSERT/UPDATE/DELETE` 通过线性一致性与崩溃恢复 Fuzz 验证，0 脏写/丢提交 |
| **P2** | **分布式 Shuffle 与存算分离原型**（基于已有 `BackendRouter` 扩展分区路由与轻量 Exchange 算子，让单机引擎自然平滑演进至小规模多节点集群） | 当前多副本仅支持只读水平扩展与主从故障转移，单查询算力仍受单机约束 | 2–4 节点本地集群跑通跨节点 Hash Partitioned Join 与 Aggregate，结果与单机 Oracle 一致 |

### Track C · AI / Agent 原生数据底座（长期差异化方向）

| 优先级 | 里程碑与核心改造 | 瞄准的实测瓶颈 | 可量化验收指标（Exit Criteria） |
| :---: | :--- | :--- | :--- |
| **P0** | **原生 ANN 向量索引与 Filtered Hybrid Search 联合优化**（在 Chunk/Table 层引入 HNSW / IVF-PQ 索引，由 CBO 根据过滤选择率动态决策“先结构化过滤再暴力算距离”还是“先 ANN 召回再过滤”） | 当前 `VEC_COSINE`/`VEC_L2` 在过滤后仍为全量暴力扫描，百万向量级高召回场景延迟过高 | 100 万 768 维向量 + 属性过滤场景下，`Recall@10 ≥ 0.95` 且 P95 延迟 `< 30 ms` |
| **P1** | **基于语义代价的 AI 算子重排与模型级联（Cost-Based AI Optimization）**（在 Calcite Cost Model 中为 `AI_CLASSIFY`/`AI_EXTRACT` 赋予真实 Token/延迟权重，自动把廉价正则/规则/本地小模型路由排在昂贵大模型调用之前） | 当前 AI 算子仅做到静态下推到 Filter 之后，尚未对多个 `AI_*` 条件做最优求值排序与级联路由 | 多语义过滤组合查询在不损失准确率前提下再削减 `50%–80%` 大模型调用成本 |
| **P1** | **写时复制（COW）MVCC 沙箱分支与多 Agent 协作数据飞轮**（把 `_sandbox_*` 升级为真正的表级零拷贝分支 Branch/Merge，允许多个并行 Agent 在独立数据分支上做反事实实验与 Eval 回放，并与 [Orion]({{< relref "/projects/orion" >}}) 类多智能体工作台打通 Trace/Eval 闭环分析） | 当前 `/agent/sandbox` 仅隔离临时物化表，无法零拷贝修改主表做 What-If 回归验证 | 创建 100 万行表的沙箱分支耗时 `< 5 ms`、零额外数据拷贝；支持分支 Diff 与一键回滚 |

---

## 七、附录：硬件环境、代码基线与复现命令

- **硬件与运行时环境**：Linux x86_64，Intel Xeon Platinum 8163 CPU @ 2.50 GHz（96 vCPU，503 GiB RAM）；`rustc 1.94.0`（Release Profile，`#![forbid(unsafe_code)]`）、`OpenJDK 17.0.21.1`、Apache Calcite / Isthmus、Python `3.11.4`、对照引擎 `DuckDB 1.1.3`。
- **代码基线**：公开仓库 [`LiShuMing/vela`](https://github.com/LiShuMing/vela) 提交 `684da85`（在 `69e3289` Calcite CBO 主线与 `ed89aea` 仓库规范基线之上完成 M1–M4 与 Agent 原生演进，共改动 46 个文件、`+9,579 / -573` 行）。
- **核心复现命令**（在 Vela 仓库根目录执行）：

```bash
# 1. Rust 内核严格检查与全量单测（151 lib + 7 bin + 2 cli + 1 doctest）
(cd backends/rust/veladb && \
  cargo fmt --check && \
  cargo clippy --offline --locked --all-targets -- -D warnings && \
  cargo test --offline --locked)

# 2. 编译 Java Calcite Frontend 并运行全量 E2E 套件（8 平台/Agent + 10 路由 + 66 Calcite）
mvn -q -o -f frontend/calcite/pom.xml compile dependency:build-classpath -Dmdep.outputFile=target/classpath
python3 frontend/calcite/test_platform_e2e.py -v
python3 frontend/calcite/test_service_e2e.py -v
python3 frontend/calcite/test_e2e.py -v

# 3. Release 构建并执行 TPC-H SF1 全量 22/22 对标 DuckDB Oracle 验证
cargo build --offline --locked --release --manifest-path backends/rust/veladb/Cargo.toml --bin veladb
python3 frontend/calcite/verify_service_workload.py --suite tpch --sf 1 --out /tmp/vela-tpch-sf1 --optimizer cbo
```
