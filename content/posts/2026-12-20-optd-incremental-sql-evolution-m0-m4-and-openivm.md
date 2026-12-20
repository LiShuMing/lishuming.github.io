---
title: "从理论 O(|Δ|) 到端到端 5.6ms：optd 增量物化视图的 M0–M4 演进、OpenIVM 对标与 M5+ 路线图"
slug: "optd-incremental-sql-evolution-m0-m4-and-openivm"
date: 2026-12-20T13:10:00+08:00
lastmod: 2026-12-20T13:10:00+08:00
categories:
  - 数据库
tags:
  - 增量计算
  - 物化视图
  - 查询优化器
  - Rust
  - Apache DataFusion
  - Apache Iceberg
description: "拆解 optd-incremental-sql 在 M0–M4 周期中如何用阶段遥测定位并消除五个非增量瓶颈，横向对标 CWI OpenIVM 的 SQL-to-SQL 与有状态引擎坐标系，用 bench-release 受控配对与 SF0.01 TPC-H 22/22 实测数据推导出面向持续迭代的 M5+ 路线图。"
draft: false
toc: true
math: true
---

在一张 65,536 行的订单事实表上挂着一个带过滤条件和五项聚合（`COUNT`、`SUM`、`MIN`、`MAX`、`COUNT DISTINCT`）的增量物化视图，业务只执行了一条点更新 `UPDATE orders_fact SET val = val + 1 WHERE id = 42`。按带符号多重集（Z-Set）的代数微分公式，算子层只需消化一删一插两条变更，复杂度严格是 \(O(|\Delta|)\)。实测也印证了这一点：纯增量算子维护耗时只有 **0.76 ms**，比全量重跑 DataFusion SQL（4.12 ms）快了 **5.4 倍**。

但把镜头拉远到一次真实的持久化事务提交——SQL 解析、构造旧行像、刷新视图、落盘检查点并执行 `fsync`——总耗时却飙升到了 **19.86 ms**，反过来比全量重算慢了近 5 倍。更刺眼的反差出现在真实数据集上：在 2026 年 11 月的 SF0.01 TPC-H 全链路基线测试（`f6c12a3`）里，22 条查询在 180 秒截止线下只跑通了 **6 条**，其余 16 条全部超时，连勉强通过的 Q21 都耗掉了 **551.6 秒**。

前两篇文章分别拆解了 [optd 的 Cascades 查询优化器全链路]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) 与 [DBSP、TVR 和云数仓 Dynamic Table 的增量理论主线]({{< relref "2026-11-22-incremental-computation-principles-and-engines.md" >}})。上一篇停在“算子怎么保证严格语义正确”；这一篇顺着真实性能账单往前再走一步：**当一台 Rust 增量 SQL 引擎（`optd-incremental-sql`）已经具备严格的 Z-Set 正确性之后，究竟是什么把纸面上的 \(O(|\Delta|)\) 吃成了实际运行里的 \(O(N)\) 甚至 \(O(K^2)\)**？

过去一轮围绕 **M0–M4** 五个迭代里程碑的工程实践，以及中途引入对标荷兰 CWI 团队 **OpenIVM**（SIGMOD 2024 / arXiv:2404.16486）的架构剖析，把这条端到端链路上的五个隐性瓶颈逐个挖了出来：65K 规模单行持久化提交从 **19.86 ms 压到 5.64 ms（3.52×）**、32 列宽表批量摄取提速 **9.44×**、SF0.01 TPC-H 从 **6/22 走到 22/22（100% 完成）**，更重要的是，受控实验暴露出了两个极具指导价值的反直觉现象，直接锁定了后续 **M5+** 的持续演进路线图。

---

## 一、核心悖论：为什么纸面 \(O(|\Delta|)\) 会在端到端链路里退化？

增量物化视图最容易陷入一种“局部自证”幻觉：只测内核算子收到 \(\Delta\) 后的计算时间，看到随着基表从 1,024 行涨到 65,536 行，纯增量刷新始终稳定在 0.6–0.7 ms，就宣布系统达到了增量复杂度。

把一条真实 SQL 变更拆开看，增量算子只是整条提交流水线里的第四段。在它前后还套着四层极易退化为全量复杂度的外壳：

1. **摄取与事务暂存层**：批量导入或分块事务如果每次把新块合并进全量 `HashMap` / `BTreeMap`，\(K\) 个分块会触发 \(O(K^2)\) 次深拷贝；而大量 `INSERT INTO ... VALUES (...)` 文本走 SQL 词法/语法解析，CPU 会被解析器与字面量求值彻底占满。
2. **DML 选择器层**：`DELETE` 与 `UPDATE` 必须先从基表找到受影响的旧行像（old row image），才能生成权重为 \(-1\) 的撤回记录。如果没有块级剪枝，改 1 行就得全扫 65,536 行基表。
3. **规划与运行时层**：如果每条 SQL 都重新初始化执行引擎、注册数百个内置标量/聚合函数，或每轮小批量刷新都重新把 `Filter` / `Projection` 编译成物理执行计划，固定开销立刻盖过 0.7 ms 的增量计算。
4. **状态校验与持久化层**：即便基表只有 1 个数据块发生变化，如果提交时的等值校验（检测事务是否净抵消）或检查点落盘把整张表展平排序写盘，就会把一次 1 KB 的逻辑修改放大成 1 MB 的全表重写与十几毫秒的排序 CPU。

![optd-incremental-sql 端到端增量链路：五个非增量瓶颈的定位与消除（M0–M4 → M5）](/images/diagrams/db-optd-ivm-m0-m4-architecture.svg)

如果不先把这五段拆进同一把时间标尺里，任何优化都像蒙眼打靶。因此在动第一行性能代码之前，**M0（`0d855c4`、`4b4b71c`、`22b60c9`）** 只做了一件事——建立**抗超时的全链路可观测性与统一验证契约**：

- **阶段追踪器与原子进度日志（`PhaseTracker` + `progress.jsonl`）**：历史上查询一旦触发 180 秒超时被强杀，只留下一个冰冷的 `timeout`，没人知道它卡在建表、导入、DML、刷新还是重启校验。M0 在 `examples/benchmark_sql_database.rs` 中将每个阶段（`create_tables`、`bootstrap_import`、`create_mv`、`round_dml_execute`、`round_reopen`、`round_verify` 等）的起止耗时以原子追加方式写入 `progress.jsonl`，哪怕中途被截止时间掐断，依然保留精确到毫秒的死亡现场。
- **引擎内核四维遥测**：将单次刷新拆分出 `RefreshTiming`（增量规划、算子求值、状态提交微秒级耗时）、`BootstrapStats`（状态初始化耗时）、`StoreTiming`（序列化、校验和与 `fsync` 耗时）以及 `ProcessMemoryKib`（进程 RSS 与峰值 RSS）。同时修正了基准轮次的 DML 编排顺序，让有效 `UPDATE` 发生在 `DELETE` 之前，避免测试脚本把刚要更新的行提前删空造成“空操作假通过”。
- **仓内零外链 Report v2 与确定性审计**：将原本分散的覆盖率脚本收口为 `summarize_coverage.py`、`build_report.py` 与 `validate_report.py`，强制把语义正确性、严格计划拦截、工作量记账与受控性能四类声明拆开汇报——任何 debug 构建或并发正确性跑批一律标注 `performance_qualified: false`，杜绝把调试耗时误当性能结论。

正是 M0 的阶段瀑布流，在后续 SF0.01 全量跑批里给出了第一记重锤：30 条查询累计 1,876.8 秒中，真正用于建视图（`create_mv`）的时间只占 **1.2%**，而 `round_dml_execute` 与 `bootstrap_import` 合计吞掉了 **73.2%**，`round_reopen` 占了 **8.9%**。这一张账单直接决定了 M1–M4 的全部进攻顺序。

---

## 二、M1–M2 工程拆解：把五个隐性全表扫描压回变更规模

拿到阶段账单后，M1（`b665deb`）与 M2（`987f821`）集中清理了内存暂存、表达式编译、DML 扫描、检查点写盘和幂等查询五条路径上的 \(O(N)\) / \(O(K^2)\) 缺陷。

### 2.1 消除 \(O(K^2)\) 事务暂存与可复用一元执行模板（M1 / `R09b`）

在一个包含 \(K\) 个分块 `INSERT` 的显式事务 `BEGIN ... COMMIT` 中，旧实现每次追加分块都会克隆当前暂存的 `Bag` 并构造新的累加映射，导致 \(K=40\) 块、每块 250 行的宽表导入产生 \(O(K^2)\) 级别的重复拷贝。

M1 在 `optd-incremental-sql/src/bag.rs` 中实现了原子原地合并 **`Bag::add_in_place`**，并引入前置预算守卫 **`Bag::check_batch_budget`**（保留全有或全无的失败回滚语义，超限时不会污染已提交状态），把分块事务暂存拉回严格 \(O(N)\)。同时重写了 `Bag::sorted_batch` 的 Arrow 物化路径，用单趟排序 + 类型化列构造器替代多次中间数组克隆。

在算子执行层，线性一元算子（`Filter`、`Projection`、`SubqueryAlias`）原本每次收到 1 行 \(\Delta\) 都要重新把逻辑表达式编译成 DataFusion `PhysicalExpr`。M1 落地了 **`R09b` 可复用一元执行模板（`ExecutionTemplates`）**：在 `CREATE MV` 阶段将确定性过滤与投影表达式预编译为无状态模板，后续每轮增量刷新只需把新的 `RecordBatch` 喂进模板求值，既保持 epoch 级隔离又彻底消除了反复规划开销。同步补充的 `SqlView::explain_analyze` 与 `--explain-bootstrap` 让开发者可以像在传统数据库里一样，直接查看每个增量节点的实际扫描行数与状态拷贝量。

### 2.2 `RowTable` 列首剪枝与 \(O(\log B)\) 块定位（M2）

点更新和点删除为什么会全扫 65,536 行？因为 `optd-incremental-sql` 的基表按有序不可变块（`RowBlock`，每块上限 256 行）组织在 `StateDirectory` 里，但此前接入 DataFusion 查询引擎时，表扫描适配器把所有块无差别吐给上层 `FilterExec`，根本没利用块内键序。

M2 在 `optd-incremental-sql/src/database/table_provider.rs` 与 `state_directory.rs` 中完成了两步改造：

1. **列首边界元数据（`Col0Bounds`）与 `StateDirectory::first_matching`**：利用块按全行字节序切分的结构特性，记录每个块第一列的最小值与最大值，并提供 \(O(\log B)\) 的二分定位接口（\(B\) 为总块数）。
2. **严格的 `TableProviderFilterPushDown::Inexact` 下推**：把针对第一列的 `=`、`IS NOT DISTINCT FROM`、`IS NULL`、`IS NOT NULL`、`<`、`<=`、`>`、`>=`、`BETWEEN`、`IN`、`AND` 以及安全外包（hull）形式的 `OR` 谓词映射成区间集合，只读取与区间相交的块。这里有一条不可逾越的正确性红线：**当第一列为浮点数（`Float32`/`Float64`，涉及 `-0.0`/`+0.0`/`NaN` 等价语义）或嵌套复杂类型时，主动放弃下推**；并且只要发生了块剪枝，就向 DataFusion 返回 `Statistics::new_unknown`，防止上层优化器误用未剪枝的全表行数统计。

实测结果立竿见影：65,536 行表上执行单行 `UPDATE` 或 `DELETE`，DML 选择器扫描的基表行数从 **65,536 行骤降至 1 行**；若查询不存在的主键，扫描行数直接归零。

### 2.3 `optd-sql-database/2` 不可变块检查点（`R07a`）与 \(O(1)\) 收据索引（`R07c`）

旧版存储格式 `optd-sql-database/1` 在提交事务时，哪怕基表只修改了 1 行，也会先把整个表的 `RowBlocks` 展平物化成一份完整的 Arrow 文件重新写盘——65,536 行表上每次点更都会触发 ~1.07 MB 的全表重写。

M2 升级到 **`optd-sql-database/2`（`R07a`）**，将持久化粒度从“整表文件”拆细到“不可变 `RowBlock` 文件”：

- 每个持久化块以不可变 `block_id` 对应独立的磁盘 `Payload` 描述符；
- 事务提交时，未发生变更的块直接按 `block_id` 引用原有磁盘文件，**零展平、零重算校验和、零磁盘重写**；只有真正被改写的块才生成新文件；
- 仍然严格维持两屏障原子发布（先落盘数据块与新 Manifest 并 `fsync`，再原子替换 `CURRENT` 指针并同步父目录），完整保留 SIGKILL 崩溃恢复契约，同时向下兼容读取并平滑升级历史 v1 目录。

在 65,536 行表的单行 `UPDATE` 测试中，检查点落盘量从 ~1.07 MB 降到 **1,242 字节（压缩约 860 倍）**，65,535 行历史数据零重写复用，`table_materialization_misses` 归零，`fsync` 稳定在 **0.09–0.13 ms**。

另一处容易被忽视的隐性退化藏在幂等请求去重里：客户端携带 `request_id` 重试已提交请求时，旧实现需要沿 Manifest 链逐代回溯。M2 在 Manifest 中内置了轻量 **`receipt_index`（`R07c` 子集）**——新请求和最新一代重试读取 **0 个历史 Manifest**，即便回溯 15 个 epoch 之前的历史重试，也只需 **1 次定向校验读取**。

---

## 三、横向对标 OpenIVM：SQL-to-SQL 编译器与有状态引擎的坐标系

跑完 M3 受控配对基准（`a2d4e8f`）后，我们发现了一个关键瓶颈：尽管纯 IVM 在单行点更上已经做到 0.76 ms，但当变更比例上升到 1%–10%（16,384 行表中改 164–1,638 行）时，增量维护延迟迅速攀升到 **16.2–62.6 ms**，反过来比 DataFusion 全量重算（3.0–3.4 ms）慢了 5–18 倍；而 65,536 行表的端到端持久化提交依然卡在 **19.86 ms**。

此时正好引入一个极具对照价值的开源参考系——由荷兰 CWI 数据库组开源的 **[OpenIVM](https://github.com/openivm/openivm)**（论文见 SIGMOD 2024 / arXiv:2404.16486）。OpenIVM 同样以 DBSP Z-Set（`+1 / -1` 多重集权重）为理论内核，但走了与 `optd-incremental-sql` 截然相反的架构路线：**它是一个纯粹的 SQL-to-SQL 增量编译器**，以 DuckDB 扩展（并支持 DuckLake 与 Apache Spark）的形态寄生在宿主向量化引擎之上。

把两套系统的设计决策摊在同一个坐标系里，各自的优势与硬边界瞬间清晰：

| 对比维度 | OpenIVM（CWI · DuckDB / DuckLake / Spark） | `optd-incremental-sql`（Rust · DataFusion 引擎） | 工程启示与取舍边界 |
| :--- | :--- | :--- | :--- |
| **执行范式** | **SQL-to-SQL 编译**：将视图微分规则改写成一组普通 SQL，完全借用宿主向量化引擎执行 | **进程内有状态算子引擎**：Z-Set 增量算子常驻内存状态，配合 DataFusion 处理表达式与全量对拍 | SQL-to-SQL 在大批量（1%–10%）直接享受宿主 SIMD 向量化；进程内引擎在极小批量点更避免 SQL 重编译与表 I/O，做到亚毫秒级 |
| **状态持久化** | 物化视图与辅助计数表均落为宿主普通表，持久化与事务复用宿主机制 | 自研 `optd-sql-database/2` 不可变块检查点 + 两屏障 SIGKILL 原子提交 + 幂等 `receipt_index` | `optd` 拥有极细粒度的块级写放大控制（1,242 B）与确定性崩溃审计，但需要自补算子状态持久化（`R07b`）与 GC（`R07c`） |
| **多表 Join 优化** | 支持 **`openivm_fk_pruning`**（利用主键/外键约束剪掉无效增量项）与 **`openivm_ducklake_nterm`**（用 \(N\) 项望远镜展开替代 \(2^N-1\) 项容斥展开） | 已实现双侧索引匹配计数与 Outer/Semi/Anti Join 严格语义，但尚未利用 PK/FK 约束裁剪增量项 | OpenIVM 的 FK 剪枝与 \(N\)-term 展开属于纯逻辑代数优化，完全可迁移到 `optd` 规划期（列入 M5c） |
| **不可逆 / 复杂算子** | `MIN`/`MAX` 仅在纯追加场景增量维护（`openivm_minmax_incremental`），遇到删除、复杂聚合或窗口时回退为 `GROUP_RECOMPUTE` / 分区重算 / 全量重算 | **严格可撤回**：为 `MIN`/`MAX` 维护引用计数有序索引（`R03a`），为 `COUNT DISTINCT` 维护过零计数（`R03b`），`ROLLUP`/`GROUPING SETS` 与 `RANK` 精确增量，不支持的计划在 `CREATE MV` 预检直接拒绝（`R09c`） | 这是 `optd` 最深的护城河：不靠静默回退换覆盖率，任何支持声明都对应可撤回、可崩溃恢复的物理状态 |
| **代价选择与自适应** | **`openivm_adaptive_refresh`** + `PRAGMA refresh_cost` + `PRAGMA refresh_history`：基于历史刷新耗时校准增量 vs 全量重算代价 | M3 之前只有严格增量，高变更率无自适应出口；**M4b 已落地 `R09a` 历史校准代价模型**（默认严格、自适应显式开启） | 不能为了自适应牺牲严格契约；把 `StrictIncremental` 守作默认值、`Adaptive` 作为显式策略是更安全的分层 |
| **湖仓增量摄取** | 利用 DuckLake 快照元信息直接做时间旅行文件级 Diff，无需额外维护 CDC 增量日志表 | M3 之前 Iceberg 源读取新旧两个完整快照再求差；**M4b 已落地 `R08` Manifest-Diff 文件跳过**与列式 `ingest_batch` | 湖仓不可变 Parquet 文件天然适合在 Manifest 层做集合差，免去 99% 旧文件的解码 I/O |
| **多视图编排** | `PRAGMA refresh_pipeline` + `openivm_cascade_refresh` 支持视图依赖 DAG 的拓扑级联刷新 | 当前支持单事务多视图原子发布，但尚未开放 MV-on-MV 级联图（列入 M6 `R12`） | 视图组合是复杂数仓 ETL 的必经阶段，需在保证全局原子快照下引入拓扑调度 |

这次对标帮我们避免了“推倒重来”的诱惑。如果把 `optd-incremental-sql` 改写成纯 SQL-to-SQL 编译器，就会同时丢掉 **0.7 ms 亚毫秒点更**、**精确可撤回 `MIN`/`MAX`/`COUNT DISTINCT`** 与 **两屏障 SIGKILL 原子恢复** 三项核心壁垒。正确的路径是**取长补短的混合演进**：守住 Rust 有状态内核与严格增量语义，同时把 OpenIVM 最有效的四件武器——**列式批量聚合、历史校准自适应代价模型、无解析列式摄取、湖仓快照 Manifest-Diff**——逐一吸纳进 M4。

---

## 四、M4 落地细节：列式快路径、15 ms 隐形杀手、R09a 代价模型与 R08 增量摄取

M4 分两波提交落地：**M4a（`8609896`）** 专攻热路径 CPU 瘦身，**M4b（`7c68296`）** 落地 `R09a` 代价模型与 `R08` 增量摄取。

### 4.1 揪出 19.86 ms 里的真正元凶：15 ms 全块重排与每语句会话重建

在 M3 的 65,536 行单行 `UPDATE` 基准里，纯增量刷新只用了 0.76 ms，磁盘 `fsync` 只有 0.13 ms，那凭空多出来的 **18.9 ms** 究竟花在了哪里？

顺着 `DatabaseStore::commit` 逐行剖析后，两个隐藏极深的 CPU 杀手浮出水面：

1. **~15 ms 的共享块重复排序（`optd-incremental-sql/src/row_blocks.rs`）**：事务提交前为了判断“一个事务内的多次写操作是否净抵消为空变更”，会调用 `RowBlocks::same_contents` 对比提交前后的基表快照。65,536 行表由 256 个不可变 `RowBlock` 构成，改 1 行其实只替换了其中 1 个块，其余 255 个块的 `Arc<RowBlock>` 指针一模一样。但原来的 `WeightedRows` 迭代器没有检查指针相等，而是老老实实把变更块之前上百个完全相同的块全部解码、按 `RowConverter` 逐行排序比对了一遍，硬生生烧掉 ~15 ms！
   M4a 的修复干净得像手术刀：在双侧对齐于块边界时，先执行 **`Arc::ptr_eq`** 检查——指针相同即在 \(O(1)\) 时间内整块跳过，彻底免去 `sorted_entries()` 排序；在 `DatabaseStore::commit` 顶层若表根节点指针未变则直接跳过校验，同时对确实发生抵消的事务依然保留完整精确等值检查。
2. **~2–3 ms/语句的内置函数注册开销（`optd-incremental-sql/src/database/sql.rs`）**：此前每执行一条 SQL 语句，都会调用 `SessionContext::new_with_config` 从零初始化 DataFusion 执行上下文，把近 300 个内置标量/聚合/窗口函数与优化规则重新注册一遍。
   M4a 利用 **`OnceLock<SessionState>`** 在进程内只构造一次不可变的内置函数与规则骨架；每条 SQL 执行时仅克隆这份轻量骨架并挂载一个**全新的 `MemoryCatalogProviderList`**。这样既把单语句初始化开销砍到微秒级，又严格保证了并发会话与事务之间的目录完全隔离。

仅凭这两刀，65,536 行单行 `UPDATE` 的端到端持久化提交延迟就从 **19.86 ms 直接腰斩到 5.64 ms（提速 3.52×）**，p95 从 20.76 ms 降到 6.63 ms。

### 4.2 原生列式聚合快路径（`accumulator_state/aggregate_cell.rs`）

针对 0.1%–10% 中等变更率下 `AccumulatorState` 偏慢的病灶，剖析源码可以清楚看到原因：64 个分组 × 5 个聚合函数 × 正/负权重两个方向，每一轮刷新会触发多达 **640 次 `arrow::compute::take`** 拷贝子数组，为每个分组在堆上装箱实例化 DataFusion `SlidingAccumulator`，最后还要把聚合输出拼成 `Vec<ScalarValue>`、转成 `RecordBatch`、再调用 `Bag::from_batch` 转回带符号多重集——来回折腾了两遍内存布局。

M4a 在 `optd-incremental-sql/src/accumulator_state/aggregate_cell.rs` 中拆掉了三层多余转换：

- 引入 **`FastCount`、`FastIntSum`、`FastUIntSum` 与 `FastDecimal128Sum { precision, scale }`** 四个原生列式累加器，直接按分组索引切片遍历 Arrow 原始列缓冲，跳过 `take()` 与 `SlidingAccumulator` 堆装箱，同时严格对齐 DataFusion 的 `NULL` 跳过、空组返回 `NULL` 以及整型/十进制溢出拒绝语义；
- 在 `partition()` 阶段对每个受影响分组**只提取一次分组键标量**，并为残余算子（`MIN`/`MAX`、`DISTINCT`、`Moments` 等）只构造一次 `UInt32Array` 索引切片；
- 新增 **`Bag::from_signed_rows`**，让聚合增量直接构造目标 `Bag`，彻底省去 `RecordBatch` 往返编码。

### 4.3 历史校准的自适应刷新代价模型（M4b / `R09a`）

借鉴 OpenIVM 的 `openivm_adaptive_refresh` 与 `PRAGMA refresh_cost` / `refresh_history`，M4b 在 `engine.rs` 与 `metrics.rs` 中加入了可解释、可审计的代价选择层，同时守住一条铁律——**绝不破坏严格模式的零退化契约**：

- **`RefreshPolicy` 显式分层**：默认策略始终是 `RefreshPolicy::StrictIncremental`，在任何变更率下都不会静默回退到全量重算；仅当调用方显式启用 `RefreshPolicy::Adaptive(AdaptivePolicy)` 时，引擎才会在刷新前评估代价。
- **环形历史表与代价校准**：每个 `SqlView` 维护最近 64 轮刷新的 `RefreshHistoryEntry`（记录 `delta_rows`、`state_rows`、`eval_us`、实际采用的 `RefreshMode`），据此动态校准增量每行边际代价与全量重建（含状态重构）的估算耗时；通过 **`SqlView::explain_refresh_cost(delta_rows)`** 和 **`SqlView::refresh_history()`** 对外完全透明。
- **原子候选隔离**：即便 `Adaptive` 决定走 `AdaptiveFullRecompute`，整套重算与算子状态重建依然运行在 `PreparedSqlRefresh` 隔离候选区里，只有经过 `acknowledge` 提交后才原子切换可见状态，失败零污染。

### 4.4 列式批量摄取与 Iceberg Manifest-Diff（M4b / `R08`）

为了正面击穿 M0 阶段瀑布流里暴露出的 **73.2% SQL 文本解析占比**，以及湖仓源端全量重扫问题，M4b 在 `R08` 方向落地了两条原生增量通道：

1. **零解析列式摄取（`SqlSession::ingest_batch` / `ingest_batch_observed`）**：允许上游直接把类型化 Arrow `RecordBatch` 送入自动提交或显式 `BEGIN..COMMIT` 事务，绕开 SQL 词法/语法解析与字面量求值，同时**一字不漏地走完相同的 Schema/可空性校验、`Bag::check_batch_budget`、`RowBlocks::apply`、视图增量维护、v2 块检查点与输出历史校验流水线**。
2. **Iceberg Manifest-Diff 文件级跳过（`LocalIcebergSources::changes`）**：增量拉取 Iceberg 表两个快照之间的变化时，先校验 Format v2、零 Delete Manifest、纯 Parquet 数据文件与合法主干快照血缘，随后对两个快照的 `FileScanTask` 集合求差，**只解码新增与删除的 Parquet 文件**，未变动的不可变历史文件直接跳过，并在 `SourceWork` 中独立统计 `decoded_files` 与 `reused_files`。在 3 文件和 4 文件表各追加 1 个新 Parquet 文件的测试中，旧文件 100% 跳过（`reused_files = 3 / 4`，`decoded_files = 1`，仅解码新增的 5 行 / 1 行，而非重扫全部 305 行）。

---

## 五、受控实验与 SF0.01 复验：数据揭示的两个反直觉发现

把 M0–M4 所有改动放到同一台 96 核 Linux 机器上，使用 `[profile.bench-release]`（`opt-level = 3`、`lto = "thin"`、`debug = 1`、`debug_assertions = false`）执行受控配对基准（每组 2 轮预热 + 7 轮实测取 p50/p95，且每组在计时前均通过独立 DataFusion 全量对拍、`reopen()` 与 `verify_output_history()` 校验）。四组核心实测结果汇总如下：

![optd-incremental-sql (M0–M4) 受控性能与端到端瓶颈解剖](/images/diagrams/db-optd-ivm-m0-m4-benchmarks.svg)

### 5.1 核心量化对照表

先看同构 `bench-release` 受控配对测试（完全控制变量，直接衡量算法与热路径改进）：

| 测试场景 | 基表规模 / 变更量 | 全量 SQL p50 | 纯 IVM p50 (M4) | E2E 提交 p50 (M3 → M4) | 扫描行数 / 写盘量 / 复用行数 |
| :--- | :--- | ---: | ---: | ---: | :--- |
| 单行 `UPDATE`（固定 \(\Delta\)） | 1,024 行 / 1 行 | 1.94 ms | **0.59 ms**（3.3×） | 3.87 → **3.78 ms** | 扫 1 行 · 写 1,242 B · 复用 1,023 行 |
| 单行 `UPDATE`（固定 \(\Delta\)） | 8,192 行 / 1 行 | 2.44 ms | **0.69 ms**（3.5×） | 5.92 → **4.58 ms**（1.29×） | 扫 1 行 · 写 1,242 B · 复用 8,191 行 |
| 单行 `UPDATE`（固定 \(\Delta\)） | 65,536 行 / 1 行 | 4.03 ms | **0.71 ms**（**5.7×**） | 19.86 → **5.64 ms**（**3.52×**） | 扫 1 行 · 写 1,242 B · 复用 65,535 行 |
| 范围 `UPDATE` 0.01% | 16,384 行 / 2 行 | 2.59 ms | **0.69 ms**（3.8×） | 6.27 → **5.02 ms** | 扫 2 行 · 写 2,484 B |
| 范围 `UPDATE` 0.1% | 16,384 行 / 16 行 | 2.81 ms | 3.35 ms（0.8×） | 10.27 → **8.65 ms** | 扫 256 行 · 写 12,162 B |
| 范围 `UPDATE` 1.0% | 16,384 行 / 164 行 | 3.27 ms | 17.24 ms（0.2×） | 26.24 → 26.59 ms | 扫 256 行 · 写 12,162 B |
| 范围 `UPDATE` 10.0% | 16,384 行 / 1,638 行 | 3.57 ms | 65.31 ms（0.05×） | 92.37 → 96.25 ms | 扫 1,792 行 · 写 55,326 B |
| 32 列宽表单事务导入 | 40 块 × 250 行 = 10,000 行 | — | SQL `VALUES`：2,341.3 ms（4,271 行/s） | **`ingest_batch`：247.9 ms（40,336 行/s，9.44×）** | 41 个 v2 块 · 0 次全表展平 |

再看真实公开数据集 SF0.01（`sql_database / relational_core`，完整 3 轮 DML + 重启 + 历史对拍）相对 2026-11-06 历史基线（`f6c12a3`，未优化构建，180 秒截止线）的变化。需要明确实验边界：**SF0.01 这组端到端提速是 `[profile.bench-release]` 优化编译与 M0–M3 算法改造叠加的综合效果**，因此与上表严格分开呈现：

- **TPC-H SF0.01**：完成率从 **6/22（16 条超时）** 跃升至 **22/22（100% 完成：21 条 `pass` + 1 条 `verified_unchanged_output` Q19，0 失败/0 超时，120 秒更严截止线）**。原本勉强通过的 6 条查询全部大幅提速：Q02 `39.23 → 5.56 s`（7.1×）、Q11 `37.24 → 4.10 s`（9.1×）、Q13 `71.91 → 9.28 s`（7.7×）、Q16 `39.41 → 4.52 s`（8.7×）、Q21 `551.57 → 66.51 s`（8.3×）、Q22 `60.03 → 8.56 s`（7.0×）；原本全部超过 180 秒的 16 条查询现在中位耗时仅 **55.6 s**。
- **TPC-DS SF0.01 抽样（8 条原全部超时的查询 Q1/3/7/17/20/39/40/52）**：从 **0/8 提升至 4/8**（`Q01` 95.6 s、`Q20` 111.0 s、`Q40` 114.2 s 完整通过，`Q39` 101.1 s 验证空输出）；剩余 4 条在 120 秒截止线处首次留下了完整的 M0 阶段日志，直接指向超大 SQL `VALUES` 批导耗时。

比漂亮的数字更有价值的，是这组实验直接撞出来的**两个反直觉工程发现**。

### 5.2 反直觉发现一：为什么 10% 变更率下，`[Adaptive]` 反而“拒绝”切回全量重算？

看图 B 会立刻生出一个疑问：16,384 行表改 10%（1,638 行）时，全量 SQL 重算只要 **3.57 ms**，而纯 IVM 维护要花 **65.31 ms**——足足慢了 18 倍。那开启 `RefreshPolicy::Adaptive` 之后，为什么代价模型还是决定走 `incremental`，没有切回 `AdaptiveFullRecompute`？

把耗时拆开一算，答案惊人地诚实：**因为“全量重算视图结果”和“全量重算并重建有状态算子的可撤回索引”根本是两笔截然不同的账**！

基准里的视图 SQL 同时包含 `MIN(val)`、`MAX(val)` 和 `COUNT(DISTINCT val)` 三个依赖同一列 `val` 的不可逆聚合。如果此刻切回全量重算，为了保证下一轮还能继续增量维护，引擎不仅要花 3.57 ms 算出 64 行聚合结果，还必须把全部 16,384 行重新灌入状态算子，**从零构建三棵独立的引用计数有序树 `OrderedValues`**——实测这一步 `bootstrap.state_init_us` 要吃掉约 **180 ms**！

$$
T_{\text{incremental}}(10\%) \approx 65.3\text{ ms} \;<\; T_{\text{full\_eval}} + T_{\text{rebuild\_3\_OrderedValues}} \approx 3.6 + 180\text{ ms}
$$

这个现象一举验证了两件事：
1. **历史校准代价模型的必要性**：如果照搬拍脑袋的静态规则（例如“变更率超过 5% 就切全量”），在这个场景下盲目切全量反而会把延迟从 65 ms 劣化到 184 ms，慢上近 3 倍。基于真实历史耗时（含状态重建代价）校准的 `R09a` 模型做出了完全理性的选择。
2. **M5 的第一号优化靶点浮出水面**：同样一列 `val`，`MIN(val)` 关心最小值、`MAX(val)` 关心最大值、`COUNT(DISTINCT val)` 关心去重基数——三者所需的数学信息完全等价于同一份 `(value -> multiplicity)` 有序映射！只要在 M5 中按 `(group_key, identical_arg_expr)` **共享单棵 `OrderedValues` 索引**，不仅 10% 变更率的增量维护时间能直接砍掉约三分之二，全量重建与 `reopen` 的状态初始化开销也会同步下降约 **3 倍**。

### 5.3 反直觉发现二：增量引擎跑通 SF0.01 后，最大的敌人早已不是“增量计算”

再看图 C 的 M0 阶段瀑布流（30 条 SF0.01 查询总计 1,876.8 秒）：

- **`round_dml_execute`（719.8 s，38.4%）+ `bootstrap_import`（652.2 s，34.8%）= 73.2%**：超过七成的墙钟时间，根本没花在增量算子或存储引擎上，而是花在基准脚本把 CSV 数据拼成巨型 `INSERT INTO ... VALUES (...)` SQL 字符串、再让 SQL 解析器逐字啃下来！这也是为什么 M4b 落地列式 `ingest_batch` 后，32 列 × 10,000 行宽表导入立刻跑出 **9.44× 加速（2,341 ms → 247.9 ms）** 的根本原因。
- **`round_verify`（286.7 s，15.3%）**：这是测试框架为保证绝对严谨而执行的“每轮重启前后各跑一次全量 DataFusion 对拍”，属于验证开销而非生产路径。
- **`round_reopen`（167.5 s，8.9%）**：排在解析和验证之后的头号**真实引擎成本**——因为目前算子内存状态还未落盘（`R07b` 处于 `pending`），每次进程重启都必须把持久化表块重新回放一遍才能恢复聚合与 Join 状态。在 TPC-H Q18（11.5 s）和 Q21（12.4 s）上，单单重启回放就占掉了总耗时的近五分之一。
- **`create_mv`（22.7 s，1.2%）与 `preflight`（0.24 s，0.01%）**：真正的增量计划编译与严格预检几乎可以忽略不计。

---

## 六、面向持续迭代的 M5+ 演进 Roadmap

截至 M4 收口（`7c68296`），`optd-incremental-sql` 的工程验收台账已推进至 **17 项 `verified`、8 项 `in_progress`、6 项 `pending`**（默认 357 项 + Iceberg 372 项全绿，`clippy -D warnings` 与私有 `rustdoc -D warnings` 零告警）。

为了让后续迭代不靠拍脑袋、每一轮都能精确对准实测最高杠杆点，下面结合 M0–M4 的瓶颈证据与 OpenIVM 的架构对照，将下一阶段的 **M5–M6 演进路线图** 按投入产出比（ROI）固化为四个清晰波次，作为持续推进的工程蓝图：

| 演进波次 | 核心任务与对应台账 ID | 解决的实测瓶颈 / 对标灵感 | 预期收益与硬性验收标准 |
| :--- | :--- | :--- | :--- |
| **M5a：共享状态与免重放恢复（最高 ROI）** | ① 同列 `MIN`/`MAX`/`COUNT(DISTINCT)` 按 `(group, arg_expr)` 共享单棵 `OrderedValues`<br>② **`R07b` 算子状态版本化持久化与有界回放** | 直击发现一（10% 变更重建 3 棵树耗时 ~180 ms）与发现二（SF0.01 中 `round_reopen` 占 8.9%） | ① 混合多聚合视图在 1%–10% 变更率及重启初始化耗时下降 **~2.5×–3×**<br>② `reopen()` 对干净检查点跳过全量表重放，不兼容版本显式报错或显式重建，通过 SIGKILL 崩溃回归 |
| **M5b：存储收尾与视图块复用** | ① **`R07c` 可达性保护 Compaction / GC** 与 Delta Manifest<br>② 视图输出 `view_blocks` 切入 v2 块级增量复用 | 消除长跑后旧版本块与历史 Manifest 膨胀；压缩 65K E2E 提交中剩余的 ~4.8 ms 视图输出/元数据开销 | ① GC 严格保证活跃指针、重试收据与回放链引用文件零误删<br>② 65K 单行 `UPDATE` E2E 提交延迟从 **5.64 ms** 进一步压向 **1.5–2.5 ms** 区间 |
| **M5c：OpenIVM 逻辑优化与湖仓增强** | ① **PK/FK 约束感知的 Join 增量项剪枝**（对标 `openivm_fk_pruning`）与 **\(N\)-term 望远镜展开**（对标 `openivm_ducklake_nterm`）<br>② **`R08` Iceberg Delete File（位置/等值删除）严格语义认证** + SF0.01 基准切换 `ingest_batch` | 把 \(k\) 表星型多路 Join 增量项从 \(2^k-1\) 压回线性规模；补齐湖仓真实 `MERGE/DELETE` 场景与 SF0.01 TPC-DS 余下 4 条超时查询 | ① 维表不动时的星型事实表追加跳过维表侧探测项，工作量计数可观测验证<br>② Iceberg 含位置/等值 Delete File 场景通过独立对拍；SF0.01 TPC-DS 抽样推进至 8/8 |
| **M6：多视图编排、复杂算子补全与长跑压测** | ① **`R12` MV-on-MV 依赖 DAG 与拓扑级联刷新**（对标 OpenIVM `PRAGMA refresh_pipeline`）<br>② 补齐 **`R03d/e`**（`VAR_SAMP`/`VAR_POP` 与通用浮点契约）、**`R04b/c`**（Mark Join 完整闭环与非等值范围索引）、**`R05a/b`**（分区窗口物理维护与原 SQL `ORDER BY / LIMIT` Top-K）<br>③ **`R10b` 长跑随机化混合事务 + 确定性崩溃压测** | 补全生产级 SQL 表达力与多层级 ETL 视图编排，用随机化压力测试替代静态样本覆盖 | ① 多层物化视图在单次基表提交中保持全局快照一致与原子可见<br>② 每个新增算子必须附带精确拒绝对照、独立 SQL Oracle 对拍与规模回归守卫（`R10a`） |

回头看这四个月从理论原型走到 M4 的轨迹，有一条朴素但反复应验的工程法则值得记在每一轮迭代的扉页上：**永远先用受控遥测把整条端到端链路照亮，再动手优化；永远把“纯算子快”和“端到端快”分开记账；任何自适应回退或快捷路径，都不能以悄悄放松语义契约为代价。** 下一步随着 M5a 的共享 `OrderedValues` 与 `R07b` 算子持久化落地，这套数据基线与路线图也会继续在 [Optd 项目页]({{< relref "/projects/optd" >}}) 中持续滚动更新。

---

## 附录：实验环境、源码基线与复现命令

- **代码仓库**：[LiShuMing/optd](https://github.com/LiShuMing/optd)（`optd-incremental-sql` 模块，公开 MIT 协议）
- **关键里程碑提交（短哈希）**：
  - 历史 SF0.01 基线：`f6c12a3`（2026-11-06）
  - M0 可观测性与 Report v2：`0d855c4`、`4b4b71c`、`22b60c9`
  - M1 事务暂存 \(O(N)\) 与 `R09b` 模板：`b665deb`
  - M2 `Col0` 块剪枝、v2 检查点（`R07a`）与 `O(1)` 收据索引：`987f821`
  - M3 规模守卫（`R10a`）与配对基准（`R10c`）：`a2d4e8f`
  - M4a 列式累加器、共享块 `Arc::ptr_eq` 跳过与会话注册表复用：`8609896`
  - M4b `R09a` 自适应代价模型、`ingest_batch` 与 Iceberg Manifest-Diff（`R08`）：`7c68296`
- **硬件与编译配置**：Linux x86_64、96 逻辑核心、Rust 1.95.0、`--profile bench-release`（`opt-level = 3`、`lto = "thin"`、`debug = 1`、`debug_assertions = false`）
- **参考论文与对标仓库**：
  - Budiu et al., *DBSP: Automatic Incremental View Maintenance for Rich Query Languages*, VLDB 2023
  - Battiston, Kathuria, Boncz, *OpenIVM: a SQL-to-SQL Compiler for Incremental Computations*（CWI, [openivm/openivm](https://github.com/openivm/openivm), SIGMOD 2024 / [arXiv:2404.16486](https://arxiv.org/abs/2404.16486)）
- **核心复现命令**：

```bash
# 1. 运行全量质量门禁（格式化、clippy -D warnings、默认 357 + Iceberg 372 测试与文档校验）
bash scripts/agent-check.sh hygiene
bash scripts/agent-check.sh sql-tools
bash scripts/agent-check.sh sql

# 2. 运行 R10a 结构化规模工作量回归守卫
cargo test -p optd-incremental-sql --test scaling_work

# 3. 运行 R10c 受控配对基准（bench-release，产出 performance_qualified=true JSON）
cargo run --profile bench-release -p optd-incremental-sql --example benchmark_paired -- \
  --output target/paired_perf.json

# 4. 生成并校验离线 Report v2 报告
python3 optd-incremental-sql/benchmarks/build_report.py \
  --paired target/paired_perf.json \
  --output-dir target/report_v2
python3 optd-incremental-sql/benchmarks/validate_report.py target/report_v2
```
