---
title: "从单机原型到 Agent 原生分析引擎：Vela 架构演进、实测与下一阶段 Roadmap"
slug: "vela-engine-roadmap-and-agent-native-analytics"
date: 2026-12-20T13:10:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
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

对自研分析型数据库来说，跑通 TPC-H 22/22 和 TPC-DS 99/99 很容易给人一种错觉，以为引擎已经“快能用了”。可真把它当常驻服务拉起来，放进两个真实的现场里，原型机的底裤很快就会露出来。

第一个现场是常规的多用户并发分析。我刚给 HTTP 接口打开 Keep-Alive 复用连接，就撞见一个尴尬的故障：客户端只要挂着 12 条空闲连接不关，后端那 2–8 个工作线程的计算池就会全线卡死，新查询只能在 `accept` 队列里干等。好不容易把查询放进去，如果没做算子级执行画像和取消链路，慢查询既看不清卡在扫描还是连接，也停不下来。再碰上有列相关性的过滤条件，或者一张超出内存的大表 `ORDER BY`，优化器估算偏出几个数量级，进程直接奔着 OOM 去。哪怕底层扫描已经压到几十毫秒，把 18,000 行结果逐格拼成对齐 ASCII 表格或 JSON，序列化 CPU 照样会把内核省出来的时间全吃掉。

第二个现场更有意思：现在调数据库的不只是人，还有 AI Agent。人类分析师查数前会先看表结构、加个 `LIMIT 20` 试探，再一步步下钻。Agent 可没这么客气，它习惯一上来就丢一条 `SELECT *`，拼错列名就反复盲试，多表关联时随手写出笛卡尔积，或者直接拿百万行未过滤的大表去调昂贵的 `AI_CLASSIFY` 语义算子。传统数据库既不懂什么叫上下文 Token 预算，也没有“先零扫描预检、再存句柄按需下钻”的交互原语。

最近我把个人自研分析引擎 [Vela]({{< relref "/projects/vela" >}})（Apache Calcite / Substrait 前端 + 纯安全 Rust Arrow 列存引擎 `veladb`）做了一次系统的架构收敛和演进（基线提交 `684da85`）。之前几篇笔记里，我零散拆过 [Calcite 的代价与物理属性]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}})、[Hash Join 的构建与探测机制]({{< relref "2026-08-26-dive-hash-join.md" >}})、[AI Functions 与语义数据管线]({{< relref "2026-11-20-ai-functions-and-llm-data-pipelines.md" >}}) 以及 [Coding Agent Runtime 与 MCP 协议边界]({{< relref "2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md" >}})。这一次，我把这些想法真正落进同一套能跑的服务里。在同机环境下，我用 TPC-H SF1 全量 22/22 直接对标 DuckDB 1.1.3，再补上一组 M1–M4 和 Agent 机制的微基准，把诚实的账本和 V2 Roadmap 一起理出来。

![Vela 684da85 四层演进与 Agent 原生全栈架构：客户端/MCP、Calcite 控制面、纯安全 Rust 执行治理内核与 Arrow MVCC / TableProvider 存储层](/images/diagrams/db-vela-evolution-and-agent-architecture.svg)

---

## 一、从“能跑基准”到“可控服务”：为什么先补 M1 治理，而不是继续堆算子？

此前在 `4c5f506` 中，我把早期的增量流式试验模块 `dbsp/` 独立移出了仓库，把代码主线收拢到 Calcite 加 Rust `veladb` 的 OLAP 批分析与服务化路径上。收拢之后，我并没有急着去追更多冷门算子，而是先补齐了 M1（稳定性、资源治理与可观测性）。想法很简单：执行层要是连统一的耗时画像、内存限额和止损开关都没有，后面做任何提速既说不清瓶颈在哪，也没法放心放到线上跑。

### 1.1 解耦 Keep-Alive I/O 与有界计算池

先看开头撞上的连接池假死。旧版 `veladb.rs` 用固定大小的线程池直接 `accept()` 并循环读 Keep-Alive 请求。一条连接哪怕只是发呆，也会死死占住一个计算线程；并发客户端一超过线程数，后面的请求就被堵在门外。

解法是把“连接生命周期”和“计算并发度”拆成两层：

- 每条 TCP 连接交给轻量的 I/O 线程管状态、读超时、解析帧和写回响应，不占计算名额；
- 真正要跑 SQL 或 Substrait 的请求，统一投进受 `VELADB_COMPUTE_THREADS` 限制的有界计算池，配合 `Arc<RwLock<Engine>>` 做到多读并发、写独占一致；
- 进程内再配一个全局 `ThreadBudget`（`src/runtime.rs`）。并行扫描和并行探测算子派生子线程之前，得先从预算池里领额度，防止 \(N\) 个并发查询各自开 \(P\) 个线程，弄出 \(N \times P\) 的 CPU 过订（Oversubscription）和频繁上下文切换。

顺手修掉的还有一次集成排障里踩到的网络帧坑。非分块响应原先分两次 `write_all` 分别写 HTTP Header 和 Body，高吞吐下容易被拆成两个 TCP 段，简单的客户端单次 `recv()` 只拿到响应头就停了。合并成单次连续缓冲写出后，既少了系统调用，也消掉了拆包毛刺。

### 1.2 统一 `QueryContext`、算子级 `EXPLAIN ANALYZE` 与零克隆 Spool

线程管住了，接下来得给每条查询安上“电表”和“急停按钮”。我在 Rust 内核里抽出了贯穿整棵物理执行树的 `QueryContext`（`src/runtime.rs`），把四项治理能力挂到同一个全链路 `X-Vela-Query-Id` 下面。

第一项是协作式取消与超时（`CancelToken`）。调用方发 `X-Vela-Timeout-Ms` 或调 `POST /queries/cancel` 会拨动原子取消标记。扫描、哈希构建和探测、聚合、排序每处理 `2048` 行检查一次位掩码（`idx & 2047 == 0`），把检查成本摊薄到几乎感觉不到。不同失败原因也精确映射成 HTTP 状态码：超时 `408`、主动取消 `499`、内存超限 `429`、参数或语法错误 `400`、上游路由失败 `502/503/504`。

第二项是层级内存记账（`MemoryPool` / `MemoryTracker` / `MemoryGuard`）。算子每次分配行缓冲或哈希表，都要拿一份 RAII 守卫原子预留字节数，离开作用域自动归还。一旦撞上单查询限额（`X-Vela-Max-Memory-Bytes`）或全局配额，内核直接返回结构化的 `Error::ResourceLimit`（HTTP `429`），不把进程交给操作系统的 OOM Killer 处决。

第三项是算子级 `EXPLAIN ANALYZE`。带上 `X-Vela-Analyze: true` 后，每个物理算子都会记录执行模式与流量计数，包括 `exec_mode`（`vectorized` / `row_fallback` / `spill` / `spool`）、`rows_in` / `rows_out` 与 `batches`。同时还会记下裁剪和资源指标：`zonemap_pruned_chunks` / `zonemap_total_chunks`、`runtime_filter_pruned`、`spill_bytes`、`ai_udf_calls` / `ai_udf_cache_hits`、`wall_us` 与 `peak_mem_bytes`。这些明细随响应头 `X-Vela-Profile` 回传前端，同时汇入 FE+BE 联合的 Prometheus `/metrics/all`。

第四项是零克隆 `SpoolCache`。面对 CTE 复用和重复子计划，原来每次命中缓存都要深拷贝整份 `Vec<Row>`，现在改成 `Arc<Vec<Row>>` 共享引用。前端 `FrontendServer` 也顺带加上了优雅停机（`stop(2)` 加线程池排干）。

---

## 二、执行层提速与内存底线（M2）：ZoneMap、RuntimeFilter、组合式 Batch 与 RAII Spill

有了算子级 `EXPLAIN ANALYZE` 这双眼睛，M2 的执行层改造就不用猜着优化了，直接对着热点下手。

### 2.1 扩展 `ChunkZone` 到浮点与文本

Vela 的列存表把数据按 `8,192` 行切成不可变的小块（Chunk）。给每个块记下这一列出现过的最小值和最大值，就是常见的 ZoneMap：查 `score >= 1700.0` 时，只要某块的最大值小于 `1700.0`，整块可以直接跳过。

早期 `ChunkZone` 只记了 `Int` 和 `Date` 的 `min/max`，遇到带浮点分数或字符串区域编码的过滤条件，引擎还是只能老老实实全表扫描。我在 `storage/column/mod.rs` 里补齐了 `FloatRange`（显式跳过 `NaN` 污染并按总序比较边界）和 `TextRange`（按 UTF-8 字典序维护最小和最大字符串），再在 `execution/vector/filter.rs` 里把跳过的 Chunk 数直接回报给 `QueryContext`。

### 2.2 把 `IntRuntimeFilter` 真正接进热路径：一次真实的架构纠偏

块级剪枝能挡掉单表里的无关数据，可到了星型模型的多表连接，维表过滤完往往只剩几行或几百行，事实表却动辄百万行。哪怕哈希连接把小表放在了 Build 侧，大表 Probe 侧每读一行还是得去查哈希表，付出随机访存的代价。

常见的提速办法是加一道“运行时过滤器”（RuntimeFilter）：小维表建完哈希表后，顺手记录所有键的最小最大值，再压成一张极小的位图（布隆过滤器），推给大表扫描侧当第一道筛子。我在 `execution/runtime_filter.rs` 里写了零 `unsafe` 的 64-bit 分块布隆过滤器加范围边界 `IntRuntimeFilter`（以及 `TextRuntimeFilter`）。设构建侧不同键数为 \(m\)，取 2 幂位图大小 \(B\) 和双独立 64 位哈希（SplitMix64 混洗），理论误判率近似满足：

$$p_{\text{fp}} \approx \left(1 - e^{-k m / B}\right)^k$$

任何键只要落在 \([\min, \max]\) 之外，或者任一探针位是 `0`，就能在 L1 缓存里直接拦下，而且数学上保证零假阴性（False Negative = 0）。

不过，第一次接完之后我却撞上了一个挺有意思的意外。我先把 `IntRuntimeFilter` 挂进了 `physical/join.rs`（`InputPlan::Join`）和新建的组合式 `BatchOperator` 管线（`execution/batch.rs`），然后跑了一条典型的两表内连接聚合查询，满怀期待地翻开 `EXPLAIN ANALYZE`——结果 `runtime_filter_pruned` 赫然写着 `0`。

顺着 `X-Vela-Profile` 反查执行树才看明白：Vela 的 Substrait 物理规划器会把绝大多数多表内连接与星型聚合折叠进 `JoinedTable::int_key_join`（`NamedInnerJoin`、`CrossJoinPlan` 和 `JoinHashAggregate` 共用的路径），压根不会走到通用的 `InputPlan::Join`！

找准位置后，我把 `IntRuntimeFilter` 直接嵌进了 `JoinedTable::int_key_join`（`execution/join.rs`），顺带把 `CrossPlan` 的派生子查询也接进 `QueryContext`。改完以后，全引擎所有星型内连接都吃到了裁剪红利。在后面 18,000 × 2 的受控实测里，**`17,982 / 18,000`（`99.90%`）** 的 Probe 行在碰哈希表之前就被拦了下来（2 条真命中加 16 条布隆误判，实测误判率仅 `0.09%`）。

### 2.3 组合式 `RecordBatch` 管线与 RAII 外部落盘（Spill-to-Disk）

再往下看，Vela 早期在算子之间传递中间结果大量依赖按行装箱的 `Vec<Row>`，开销偏高。为了给后面拔掉 `Vec<Row>` 中间物化铺路，我在 `execution/batch.rs` 里先落了一套可组合的 Arrow 列式批次（`RecordBatch`）算子原型，包括 `BatchOperator`、`BatchScan`、`BatchFilter`、`execute_batch_inner_join` 和 `execute_batch_aggregate`。这套管线支持把构建侧生成的 `RuntimeFilter` 下推到扫描侧做 Chunk 级预剪枝，并和原生 SQL 路径跑了一套严格的一致性单测对照。

另一头，为了兜住大查询的内存底线，我在 `execution/spill.rs` 里给 `Sort` 和 `HashAggregate` 补了外部落盘（Spill-to-Disk）。当算子估算的内存超过 `VELADB_SPILL_THRESHOLD_BYTES`（或单查询头 `X-Vela-Spill-Bytes`）时，排序会自动切成固定大小的内存 Run，排好序后以自描述二进制帧写进 `TempSpillFile` 托管的临时文件，最后靠最小堆做 K 路归并（`external_sort_rows`）。聚合则按哈希分区落盘，再逐分区收敛（`partitioned_spill_aggregate`）。借着 Rust 的 RAII `Drop` 语义，不管查询正常跑完、报错还是中途取消，临时文件都会自动清理，不会在磁盘上留孤儿文件。

---

## 三、优化器闭环与传输协议（M3）：富统计信息、轻量 HBO 与列式流式 Wire

Vela 采用 Java Calcite 前端加 Rust 后端的分体架构，这种切分带来一道天然的工程裂缝：优化器在 JVM 里靠静态假设猜行数，执行引擎在 Rust 里看到了真实行数，跑完却随手扔了。与此同时，结果集要跨进程走 HTTP，序列化成本很容易把执行引擎好不容易省下来的时间重新吞掉。M3 就是为了补上这两道裂缝。

### 3.1 直方图 + Top-5 MCV 与 `CardinalityFeedback`（轻量 HBO）

第一步是把后端的表统计做厚。`storage/store/mod.rs` 为每张表在当前快照版本 `commit_id` 上懒计算并缓存一份 `TableStats`（通过 `Box` 隔离，避免枚举体积膨胀）。除了行数、NDV 和空值率，还补上了 16 桶等深直方图（Equi-Depth Histogram）、Top-5 高频值（MCV）以及 Float/Text 的 Min-Max，通过 `/stats` 下发给前端。

第二步是升级前端的选择率推导（`CatalogStats.java`）。我扩展了 `VelaSelectivityHandler`，补齐数值与字符串范围谓词（`<, <=, >, >=`）、Calcite `SEARCH`/`Sarg`（覆盖 `BETWEEN` 与 `IN` 集合），以及按容斥原理算的 `OR`（\(s(A \lor B) = s(A) + s(B) - s(A)s(B)\)）。同时接入了 `IS [NOT] NULL`、MCV 精确频率查表和多列组合 NDV。

第三步则用来治“单列直方图天生算不准列相关性”的老毛病。举个具体例子，像 `k < 100 AND payload LIKE 'payload-chunk-0-%'` 这样两列强相关的条件，单列统计互相乘起来一定会偏。我在前端的 `CardinalityFeedback.java` 里维护了一张按 `(commitId, relFingerprint)` 索引的有界 LRU 反馈缓存，每次 `EXPLAIN ANALYZE` 把后端实测的 `rows_out` 带回来就自动回灌。

实测效果很直观：前面那条相关谓词首次估算为 `151.21` 行（相对真实 `100` 行高估了 `+51.2%`），跑完一轮回灌后，二次编译直接收敛到 **`100.00` 行（误差 `0.0%`）**。一旦表发生写入、`commit_id` 往前跳，旧反馈会自动失效，不会拿过期统计误导后面的计划。

### 3.2 流式分块传输与 `VELACOL1` 列式二进制协议

在跨进程传输这一段，`veladb.rs` 补了两项能力。一是 `X-Vela-Stream: true`，开启 HTTP/1.1 的 `Transfer-Encoding: chunked`，让大结果集不用等服务端攒成整包再发，而是按批次流式吐出，压低首字节延迟（TTFB）和服务端峰值内存。

二是 `X-Vela-Format: columnar`（`VELACOL1`）与 `json`。我定义了一套紧凑的列式二进制协议：魔数 `VELACOL1` 开头，后面跟列元数据、每列按位打包的 Validity Bitmap，以及定长小端数值或带长度前缀的 UTF-8 缓冲区。

后面的实测在这里冒出一个反直觉的结果：传输 18,000 行遥测数据时，`VELACOL1` 的字节数其实比 `json` 还要大一点，可端到端耗时反而比 `json` 快了 **1.52×**，比 `table` 快了 **4.11×**。把开销拆开看就通了：在本地高带宽回路上，多拷贝那 `226 KiB` 原始字节几乎不花时间，真正贵的是 CPU 把成千上万个整数和浮点数格式化成十进制文本、再逐字符做 JSON 转义。

---

## 四、面向 LLM/Agent 时代的重构（M4 + Agent Native）：从“给人敲 SQL”到“给智能体做数据工作台”

在另一篇分析 [Coding Agent Runtime 与 MCP 协议]({{< relref "2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md" >}}) 的笔记里，我从宿主运行时的角度聊过怎么围着 KV 缓存和上下文窗口治理工具调用。如果反过来站在数据库引擎这一侧，把传统 JDBC 或 CLI 简单套一层 MCP 壳子递给大模型，几乎躲不开四类故障：

| Agent 查询数据库的典型故障 | 传统 OLAP 接口的盲区 | Vela 的 Agent 原生原语 |
| :--- | :--- | :--- |
| **盲写 SQL 撞错列名 / 笛卡尔积拖垮集群** | 语法或运行报错只给一行文本，缺乏零扫描风险闸门 | `POST /agent/preflight`（`PlanAnalyzer` 拦截笛卡尔积与超大扫描 + Levenshtein `did_you_mean` 自愈候选） |
| **一次 `SELECT *` 吐出几万行打爆上下文窗口** | 结果集全量序列化返回，没有 Token 预算与二次下钻引用 | `POST /agent/query`（按 `max_rows` / `max_chars` 截断预览 + 自动列级 Profile + `save_handle` 物化 `_handle_*` 句柄表） |
| **多轮探索过程中底层数据漂移，前后结论矛盾** | 每次独立查询读取最新快照，缺少显式版本锚定与假设隔离 | `POST /agent/snapshot`（固定 MVCC `snapshot_id`）+ `POST /agent/sandbox`（受控 `_sandbox_*` 隔离表实验与清理） |
| **对未过滤大表逐行调用 LLM 算子导致账单爆炸** | 标量 UDF 黑盒逐行求值，缺少过滤下推、批内去重与跨查询缓存 | 声明式 `VEC_*` / `AI_*` 扩展 + 谓词下推后批处理去重 + 内容寻址 `SemanticCache` |

### 4.1 五个 Agent HTTP 端点与零依赖原生 MCP Stdio Server

为了让 Agent 查数有章法，前端新增了 `PlanAnalyzer.java` 和 `AgentEndpoint.java`，对外暴露 `/agent/{schema,preflight,query,snapshot,sandbox}` 五个接口：

- `GET /agent/schema` 输出面向模型上下文压缩过的表结构与列统计摘要，一次拿齐，不用多轮来回敲 `SHOW TABLES` 和 `DESCRIBE`；
- `POST /agent/preflight` 在不扫一行数据的前提下走完解析、校验、CBO 成本估算和风险定级（`safe` / `warn` / `blocked`），拼错表名或列名时用编辑距离给出 `did_you_mean` 提示；
- `POST /agent/query` 支持带 `max_rows`、`max_chars` 和 `save_handle`。遇到大结果集时，只把截断后的预览和列分布摘要放进模型上下文，完整结果原地存成 `_handle_<name>` 临时表，供 Agent 下一轮低成本继续聚合下钻；
- 顶层还配了一个零外部依赖的 Python MCP Stdio 服务端 [vela_mcp.py](https://github.com/LiShuMing/vela/blob/684da85/frontend/vela_mcp.py)（标准 JSON-RPC 2.0），把上述能力封装成 7 个即插即用工具（`vela_schema_profile`、`vela_preflight_sql`、`vela_query`、`vela_explain_analyze`、`vela_snapshot`、`vela_sandbox`、`vela_metrics`），支持 MCP 的 Coding Agent 可以直接挂上用。

### 4.2 可插拔 `TableProvider`、主从高可用与语义/向量扩展函数

在 M4 的可扩展层，我顺带接通了三块拼图，让 Vela 不光能查库内表，还能顺手充当 Agent 评测和混合检索的本地工作台。

第一块是可插拔 `TableProvider` 与外部 JSONL 直查（`storage/provider.rs`）。调用 `POST /external/register`，就能把本地 CSV、TSV 或 JSONL 文件直接注册成只读表并自动推断 Schema。Agent 跑完留下的 `transcript.jsonl` 或 Eval 评测日志，不用写 ETL 脚本导入，直接上标准 SQL 就能统计失败率、延迟分位数和模型版本差异。

第二块是跨前后端的声明式向量与批量 AI UDF（`VelaExtensions.java` + `execution/registry.rs`）。通过 Substrait 扩展命名空间 `extension:org.vela:functions_ai_vector`，我注册了 `VEC_COSINE`、`VEC_L2`、`VEC_DOT` 以及 `AI_CLASSIFY`、`AI_EXTRACT`（顺带兼容了 Calcite 把 SQL 字符串字面量降级为 `WireType::FixedChar` 的类型细节）。

执行时有个关键顺序：引擎会先把 SQL 里的结构化过滤（比如 `WHERE severity >= 2`）跑完，剩下少量行之后，才在 `ScanProjection` / `ResultOp::Project` 阶段把文本去重打包。接着，它通过一次 HTTP 批请求发给外部推理服务（`VELADB_AI_UDF_URL`，离线环境带确定性回退），结果再写进进程级内容寻址 `SemanticCache`。重复文本和跨查询命中缓存就不必二次付费，这和我在 [SQL × LLM 算子融合文章]({{< relref "2026-11-22-sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline.md" >}}) 里推出来的“先结构化过滤、再批去重、最后缓存复用”顺序正好扣上。

第三块是主从健康感知路由与零 RTT 缓存失效（`BackendRouter.java`）。前端支持动态挂载只读副本，读流量在健康节点间轮询，副本挂掉时自动切回主节点。所有后端响应都会在头里捎带 `X-Vela-Commit-Id`，前端一旦发现版本号推进，立刻把本地元数据和计划缓存作废，省掉了额外的 `/catalog` 轮询往返。

---

## 五、端到端实测账本：TPC-H SF1 Oracle 与机制对照实验

设计讲得再顺，最后都得放到真实硬件和对照组里过秤。下面所有数据都在 Vela 提交 `684da85`（Release `veladb` + Calcite CBO `FrontendServer`）上实测采集，坏结果和好结果一起摊开。

### 5.1 TPC-H SF1（866 万行）全量 22/22 正确性与同机 DuckDB 对标

我在同一台 Linux 服务器（Intel Xeon Platinum 8163 @ 2.50 GHz，96 vCPU）上完成了整套对标测试。先用 DuckDB 1.1.3 生成 SF=1.0 全部 8 张表（共 `8,661,245` 行），批量导入 VelaDB 并执行 `CHECKPOINT`（导入加落盘用时 `68.3 s`）。随后走真实服务化链路逐条跑完 22 条 TPC-H 查询，每一条的输出都和同机 DuckDB 1.1.3 逐行对拍：

- **正确性**：**`22/22` 全量通过**（`timeouts = 0`、`failed = 0`），新加的直方图/MCV、Feedback CBO、`IntRuntimeFilter` 和解耦服务层没有引入语义回归。
- **编译耗时**：首条 `Q01` 要扛冷 JVM JIT 和 Calcite 规划器预热，耗时 `2.617 s`。进入稳态后，热编译中位数降了 `74.5×`，落在 **`35.13 ms`**（最快的 `Q06` 只要 `19.0 ms`）。
- **执行耗时与差距**：Vela 22 条总执行耗时 **`33.702 s`**，同机 DuckDB 1.1.3 只要 **`1.022 s`**，总体慢了 **`32.99×`**。但把 22 条查询逐个摊开看，耗时并不是均匀慢，而是呈现出很尖锐的帕累托集中：

![Vela 684da85 TPC-H SF1 全量 22/22 实测拆解：前 3 条回退查询占总耗时 67.6%，列式快路径已逼近同机 DuckDB 4–6 倍](/images/diagrams/db-vela-tpch-sf1-pareto-vs-duckdb.svg)

| 查询分组（TPC-H SF1） | 代表查询与实测耗时（Vela vs DuckDB） | 占 Vela 总耗时比例 | 核心执行路径归因 |
| :--- | :--- | :---: | :--- |
| **Top 3 长尾瓶颈** | `Q21` (`12.954s` vs `0.104s`, `124.3×`)、`Q13` (`7.435s` vs `0.077s`, `97.1×`)、`Q04` (`2.378s` vs `0.027s`, `87.7×`) | **`67.6%`** (`22.77s`) | 命中 `Vec<Row>` 大规模行物化、外连接/半连接与相关 `EXISTS`/`NOT EXISTS` 行式回退路径 |
| **中段混合路径（4 条）** | `Q09` (`1.823s`)、`Q20` (`1.454s`)、`Q18` (`1.421s`)、`Q22` (`1.085s`) | `17.2%` (`5.78s`) | 多表字符串 `LIKE`、大基数分组与子查询去相关后仍有行级中转 |
| **列式/剪枝快路径（15 条）** | `Q11` (`0.072s`, `4.0×`)、`Q10` (`0.524s`, `4.4×`)、`Q07` (`0.245s`, `5.5×`)、`Q16` (`0.329s`, `5.6×`)、`Q03` (`0.230s`, `5.9×`)、`Q08` (`0.234s`, `6.4×`)、`Q06` (`0.094s`) | **`15.3%`** (`5.15s`) | 充分吃到 Chunk ZoneMap、列式 `JoinedTable`、`IntRuntimeFilter` 与向量化聚合，已进入 DuckDB 同机 `4–6.5×` 区间 |

> 注：和项目页早先记录的苹果芯片环境 SF1 耗时（`10.16 s`）相比，这次跑在较早代的 2.50 GHz Skylake Xeon 主机上，单核 IPC 和内存带宽差了一截。所以在同一台机器、同一份数据上直接对标 DuckDB 1.1.3，才能把硬件差异剥干净，看准软件层真正的短板。

### 5.2 M1–M4 与 Agent 原生机制的受控微基准

为了确认每一项新增机制都真的走到了热路径（而不是代码写完了但没触发），我对 `684da85` 跑了 8 组受控微基准。每组做 3 次预热加 11 次取中位数，结果和 `test_platform_e2e.py` 8/8 全通过保持一致：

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

有了上面那张 TPC-H SF1 帕累托图和 8 组微基准账本，下一阶段的 Roadmap 就不用凭感觉拍脑袋了，每一项都能直接对应到实测瓶颈和可量化验收指标（Exit Criteria）。我把后续计划拆成了三条并行主线，作为接下来持续迭代和复盘的活基线。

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
