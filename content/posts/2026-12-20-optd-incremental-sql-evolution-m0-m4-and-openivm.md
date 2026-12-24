---
title: "从理论 O(|Δ|) 到端到端 5.6ms：optd 增量物化视图的 M0–M4 演进、OpenIVM 对标与 M5+ 路线图"
slug: "optd-incremental-sql-evolution-m0-m4-and-openivm"
date: 2026-12-20T13:10:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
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

一张 65,536 行的订单表 `orders_fact` 上挂着一个增量物化视图，里面带着过滤条件和五项聚合（`COUNT`、`SUM`、`MIN`、`MAX`、`COUNT DISTINCT`）。业务端只发来一条点更新：`UPDATE orders_fact SET val = val + 1 WHERE id = 42`。

按增量计算的思路，更新一行并不需要把整张表重新算一遍。我们可以把这次变更拆成“删掉旧行（权重 -1）”和“插入新行（权重 +1）”两条记录，这种给每行贴上正负整数权重的集合，就是带符号多重集（Z-Set）。增量算子只消化这两条变化，复杂度严格是 \(O(|\Delta|)\)。我实测下来，纯增量算子维护确实只花了 0.76 ms，比全量重跑 DataFusion SQL（4.12 ms）快了 5.4 倍。

可一旦把计时范围拉远到一次完整的持久化事务提交，数字就完全变了样。把 SQL 解析、查找旧行、刷新视图、落盘检查点和 `fsync` 全部算进去，端到端耗时居然到了 19.86 ms，反过来比全量重算慢了快 5 倍。放到真实数据集上，反差更明显。在 2026 年 11 月的 SF0.01 TPC-H 全链路基线测试（`f6c12a3`）里，22 条查询在 180 秒截止线下只跑通了 6 条。其余 16 条全部超时，连勉强跑完的 Q21 都花了 551.6 秒。

前两篇笔记里，我分别拆解了 [optd 的 Cascades 查询优化器全链路]({{< relref "2026-09-01-dive-optd-cascades-optimizer.md" >}}) 和 [DBSP、TVR 与云数仓 Dynamic Table 的增量理论主线]({{< relref "2026-11-22-incremental-computation-principles-and-engines.md" >}})。上一篇停在“算子如何保证语义严格正确”；这一篇顺着真实的性能账单继续往下查。当一台 Rust 增量 SQL 引擎（`optd-incremental-sql`）已经具备严格的 Z-Set 正确性之后，究竟是哪几段代码把纸面上的 \(O(|\Delta|)\) 吃成了运行里的 \(O(N)\) 甚至 \(O(K^2)\)？

过去一轮迭代里，我顺着 M0–M4 五个里程碑把这条链路从头剖了一遍，中途还引入荷兰 CWI 团队开源的 OpenIVM（SIGMOD 2024 / arXiv:2404.16486）做横向参照。五个隐藏瓶颈逐个被挖出来后，端到端账单明显改观。65K 规模单行持久化提交从 19.86 ms 压到了 **5.64 ms（3.52×）**，32 列宽表批量导入提速 **9.44×**，SF0.01 TPC-H 也从 6/22 走到了 **22/22（100% 完成）**。更意外的是，受控实验撞出了两个反直觉现象，顺手把后续 M5+ 的演进路线也定清楚了。

---

## 一、核心悖论：为什么纸面 \(O(|\Delta|)\) 会在端到端链路里退化？

做增量物化视图最容易掉进一个“局部自证”的错觉。如果只盯着内核算子收到 \(\Delta\) 后的计算耗时，会看到基表从 1,024 行涨到 65,536 行，纯增量刷新始终稳在 0.6–0.7 ms，很容易就此以为整套系统已经做到了增量复杂度。

把一条真实 SQL 变更从头到尾铺开，增量算子其实只是提交流水线里的第四段。在它前后，还套着四层随时可能退化成全量复杂度的外壳：

1. **摄取与事务暂存层**：批量导入或分块事务里，如果每次把新块合并进全量 `HashMap` / `BTreeMap` 时都整份克隆，\(K\) 个分块就会触发 \(O(K^2)\) 次深拷贝。要是上游再拼出大段 `INSERT INTO ... VALUES (...)` 文本，CPU 很快就会被 SQL 词法、语法解析和字面量求值占满。
2. **DML 选择器层**：执行 `DELETE` 或 `UPDATE` 之前，引擎必须先从基表捞出受影响的旧行像（old row image），才能拼出权重为 \(-1\) 的撤回记录。如果没有块级剪枝，改 1 行就得把 65,536 行基表从头扫一遍。
3. **规划与运行时层**：如果每执行一条 SQL 都重新初始化执行引擎、注册几百个内置函数，或者每轮小批量刷新都重新把 `Filter`、`Projection` 编译成物理计划，固定开销很快就会盖过 0.7 ms 的增量计算。
4. **状态校验与持久化层**：哪怕基表只改了 1 个数据块，如果提交时的净变更等值校验或检查点写盘把整张表展平、排序再重写，一次 1 KB 的逻辑改动就会被放大成 1 MB 磁盘写和十几毫秒的排序 CPU。

![optd-incremental-sql 端到端增量链路：五个非增量瓶颈的定位与消除（M0–M4 → M5）](/images/diagrams/db-optd-ivm-m0-m4-architecture.svg)

如果不先把这五段放进同一把计时标尺里，盲目改代码就像蒙眼打靶。因此在动第一行性能优化之前，M0（`0d855c4`、`4b4b71c`、`22b60c9`）只做了一件事：搭起抗超时的全链路可观测性与统一验证契约。

具体拆成三块。第一块是阶段追踪器与原子进度日志（`PhaseTracker` + `progress.jsonl`）。以前查询一旦在 180 秒被强杀，日志里只剩下一个冷冰冰的 `timeout`，没人知道它死在建表、导入、DML、刷新还是重启校验。我在 `examples/benchmark_sql_database.rs` 里把 `create_tables`、`bootstrap_import`、`create_mv`、`round_dml_execute`、`round_reopen`、`round_verify` 等每个阶段的起止耗时原子追加进 `progress.jsonl`，哪怕跑一半被掐断，也能看到精确到毫秒的停滞现场。

第二块是引擎内核的四维遥测。单次刷新拆出了 `RefreshTiming`（增量规划、算子求值、状态提交微秒耗时）、`BootstrapStats`（状态初始化耗时）、`StoreTiming`（序列化、校验和与 `fsync` 耗时）以及 `ProcessMemoryKib`（进程 RSS 与峰值 RSS）。顺手修掉的还有一个隐蔽的测试编排坑：以前基准脚本把 `DELETE` 排在 `UPDATE` 前面，偶尔把刚要更新的行提前删空，造成“空操作假通过”，这次把有效 `UPDATE` 挪回了 `DELETE` 之前。

第三块是仓内零外链的 Report v2 与确定性审计。原本散落的覆盖率脚本收口成了 `summarize_coverage.py`、`build_report.py` 和 `validate_report.py`，把语义正确性、严格计划拦截、工作量记账和受控性能四类结论强制分开汇报。任何 debug 构建或并发正确性跑批都会显式标上 `performance_qualified: false`，防止调试数据混进性能结论里。

这把标尺很快给出了回报。在随后的 SF0.01 全量跑批中，30 条查询累计耗掉 1,876.8 秒，其中真正花在建视图（`create_mv`）上的时间只占 **1.2%**。反而是 `round_dml_execute` 和 `bootstrap_import` 合计吞掉了 **73.2%**，`round_reopen` 占了 **8.9%**。拿到这份账单，M1 到 M4 的动手顺序基本没有悬念了。

---

## 二、M1–M2 工程拆解：把五个隐性全表扫描压回变更规模

看清账单之后，M1（`b665deb`）和 M2（`987f821`）把火力集中在内存暂存、表达式编译、DML 扫描、检查点写盘和幂等重试这五条路径上，逐个清掉里面的 \(O(N)\) 与 \(O(K^2)\) 隐患。

### 2.1 消除 \(O(K^2)\) 事务暂存与可复用一元执行模板（M1 / `R09b`）

先看事务暂存。代码里用 `Bag` 结构来存放带符号多重集（记录行内容与正负权重）。在一个包含 \(K\) 个分块 `INSERT` 的 `BEGIN ... COMMIT` 事务里，旧实现每追加一块都要克隆当前暂存的 `Bag` 再构造新的累加映射。到了 \(K=40\) 块、每块 250 行的宽表导入时，拷贝总量就滑向了 \(O(K^2)\)。

M1 在 `optd-incremental-sql/src/bag.rs` 中加上了原子原地合并 `Bag::add_in_place`，把分块暂存拉回严格 \(O(N)\)。为了不破坏事务“全有或全无”的回滚语义，我还补上了前置预算守卫 `Bag::check_batch_budget`，超限时直接拒绝，绝不污染已提交状态。同时重写了 `Bag::sorted_batch` 的 Arrow 物化路径，用单趟排序配合类型化列构造器，省掉了多层中间数组克隆。

顺着往上走到算子执行层，线性一元算子（`Filter`、`Projection`、`SubqueryAlias`）还有一笔冤枉开销。它们原本每次收到 1 行 \(\Delta\)，都会把逻辑表达式重新编译成 DataFusion 的 `PhysicalExpr`。M1 落地了 `R09b` 可复用一元执行模板（`ExecutionTemplates`）。在 `CREATE MV` 阶段，引擎就把确定性的过滤和投影表达式预编译成无状态模板；后续每轮刷新只需把新到的 `RecordBatch` 喂进去求值，既保住了 epoch 级隔离，也省去了反复规划的固定开销。同期补齐的 `SqlView::explain_analyze` 与 `--explain-bootstrap`，则让我能像用传统数据库那样直接看到每个增量节点的扫描行数和状态拷贝量。

### 2.2 `RowTable` 列首剪枝与 \(O(\log B)\) 块定位（M2）

解决了暂存和编译，接下来轮到点更新和点删除为什么会全扫 65,536 行。`optd-incremental-sql` 的基表按有序不可变块（`RowBlock`，每块上限 256 行）组织在 `StateDirectory` 里，块与块之间其实是有键序的。可此前对接 DataFusion 查询引擎时，表扫描适配器一股脑把所有块都吐给上层 `FilterExec`，完全没用上这个序结构。

M2 在 `optd-incremental-sql/src/database/table_provider.rs` 和 `state_directory.rs` 里分两步接上了剪枝。第一步是记录列首边界元数据（`Col0Bounds`），利用块按全行字节序切分的特性，记下每个块第一列的最小值和最大值，再提供 `StateDirectory::first_matching` 做 \(O(\log B)\) 二分定位（\(B\) 为总块数）。

第二步是实现严格的 `TableProviderFilterPushDown::Inexact` 下推。针对第一列上的等值、空值与范围谓词（`=`、`IS NOT DISTINCT FROM`、`IS NULL`、`IS NOT NULL`、`<`、`<=`、`>`、`>=`、`BETWEEN`、`IN`），引擎会将其映射成区间集合。组合条件 `AND` 以及可安全外包（hull）的 `OR` 同样支持区间归并，扫描时只读取与区间相交的块，其余块直接跳过。这里我刻意守住一条正确性红线：如果第一列是浮点数（`Float32` / `Float64`，涉及 `-0.0`、`+0.0` 和 `NaN` 的特殊等价语义）或嵌套复杂类型，就主动放弃下推。此外，只要发生了块剪枝，就向 DataFusion 返回 `Statistics::new_unknown`，防止上层优化器拿未剪枝的全表行数去误判执行计划。

效果很快在计数里体现了出来：65,536 行表上执行单行 `UPDATE` 或 `DELETE`，DML 选择器扫描的基表行数从 65,536 行降到了 **1 行**；如果查的是不存在的主键，扫描行数直接归零。

### 2.3 `optd-sql-database/2` 不可变块检查点（`R07a`）与 \(O(1)\) 收据索引（`R07c`）

扫得快了之后，写盘成了下一道墙。旧版存储格式 `optd-sql-database/1` 提交事务时，哪怕基表只动了 1 行，也会把整张表的 `RowBlocks` 展平物化成一份完整的 Arrow 文件重写落盘。在 65,536 行表上，每一次点更都要触发约 1.07 MB 的全表重写。

M2 升级到 `optd-sql-database/2`（`R07a`），把持久化粒度从“整表文件”拆细到了“不可变 `RowBlock` 文件”：

- 每个持久化块用不可变的 `block_id` 对应磁盘上独立的 `Payload` 描述符；
- 事务提交时，没发生变化的块直接按 `block_id` 复用原有磁盘文件，不展平、不重算校验和、也不重写磁盘，只为真正改过的块写新文件；
- 发布流程依然守住两屏障原子契约：先落盘数据块和新 Manifest 并 `fsync`，再原子替换 `CURRENT` 指针并同步父目录，完整保留 SIGKILL 崩溃恢复保证，同时向下兼容读取并平滑升级旧版 v1 目录。

在 65,536 行表的单行 `UPDATE` 测试中，检查点落盘量从 ~1.07 MB 降到了 **1,242 字节（压缩约 860 倍）**。其余 65,535 行历史数据零重写复用，`table_materialization_misses` 归零，`fsync` 稳定在 0.09–0.13 ms。

顺着存储路径继续查，我还在幂等请求去重里翻出了另一处隐性退化。客户端带 `request_id` 重试已提交请求时，旧实现要沿着 Manifest 链一代一代往前翻。M2 在 Manifest 中塞进了轻量的 `receipt_index`（`R07c` 子集）。新请求和最新一代重试读取 **0 个历史 Manifest**；即便回溯 15 个 epoch 之前的历史重试，也只需 1 次定向校验读取。

---

## 三、横向对标 OpenIVM：SQL-to-SQL 编译器与有状态引擎的坐标系

改完 M1–M2 并跑完 M3 受控配对基准（`a2d4e8f`），新的瓶颈很快露了头。虽然纯 IVM 在单行点更上已经做到 0.76 ms，可只要变更比例升到 1%–10%（16,384 行表里改 164–1,638 行），增量维护耗时就爬到了 **16.2–62.6 ms**。这个数字反过来比 DataFusion 全量重算（3.0–3.4 ms）慢出 5–18 倍；同时，65,536 行表的端到端持久化提交依然卡在 **19.86 ms** 下不来。

正在琢磨下一步该往哪走，我拉来了一个很有意思的开源参考系：荷兰 CWI 数据库组做的 [OpenIVM](https://github.com/openivm/openivm)（论文见 SIGMOD 2024 / arXiv:2404.16486）。OpenIVM 用的也是 DBSP Z-Set（`+1 / -1` 多重集权重）这套数学内核，但工程路线和 `optd-incremental-sql` 正好相反。它不在进程内存里自建有状态增量算子，而是做一个纯 SQL-to-SQL 增量编译器，把视图微分规则改写成普通 SQL。这些 SQL 以扩展形态挂在 DuckDB（以及 DuckLake、Apache Spark）之上，直接借宿主向量化引擎执行。

把两套系统的取舍摆进同一张表里，各自的强项和硬边界就看得很清楚了：

| 对比维度 | OpenIVM（CWI · DuckDB / DuckLake / Spark） | `optd-incremental-sql`（Rust · DataFusion 引擎） | 工程启示与取舍边界 |
| :--- | :--- | :--- | :--- |
| **执行范式** | **SQL-to-SQL 编译**：将视图微分规则改写成一组普通 SQL，完全借用宿主向量化引擎执行 | **进程内有状态算子引擎**：Z-Set 增量算子常驻内存状态，配合 DataFusion 处理表达式与全量对拍 | SQL-to-SQL 在大批量（1%–10%）直接享受宿主 SIMD 向量化；进程内引擎在极小批量点更避免 SQL 重编译与表 I/O，做到亚毫秒级 |
| **状态持久化** | 物化视图与辅助计数表均落为宿主普通表，持久化与事务复用宿主机制 | 自研 `optd-sql-database/2` 不可变块检查点 + 两屏障 SIGKILL 原子提交 + 幂等 `receipt_index` | `optd` 拥有极细粒度的块级写放大控制（1,242 B）与确定性崩溃审计，但需要自补算子状态持久化（`R07b`）与 GC（`R07c`） |
| **多表 Join 优化** | 支持 **`openivm_fk_pruning`**（利用主键/外键约束剪掉无效增量项）与 **`openivm_ducklake_nterm`**（用 \(N\) 项望远镜展开替代 \(2^N-1\) 项容斥展开） | 已实现双侧索引匹配计数与 Outer/Semi/Anti Join 严格语义，但尚未利用 PK/FK 约束裁剪增量项 | OpenIVM 的 FK 剪枝与 \(N\)-term 展开属于纯逻辑代数优化，完全可迁移到 `optd` 规划期（列入 M5c） |
| **不可逆 / 复杂算子** | `MIN`/`MAX` 仅在纯追加场景增量维护（`openivm_minmax_incremental`），遇到删除、复杂聚合或窗口时回退为 `GROUP_RECOMPUTE` / 分区重算 / 全量重算 | **严格可撤回**：为 `MIN`/`MAX` 维护引用计数有序索引（`R03a`），为 `COUNT DISTINCT` 维护过零计数（`R03b`），`ROLLUP`/`GROUPING SETS` 与 `RANK` 精确增量，不支持的计划在 `CREATE MV` 预检直接拒绝（`R09c`） | 这是 `optd` 最深的护城河：不靠静默回退换覆盖率，任何支持声明都对应可撤回、可崩溃恢复的物理状态 |
| **代价选择与自适应** | **`openivm_adaptive_refresh`** + `PRAGMA refresh_cost` + `PRAGMA refresh_history`：基于历史刷新耗时校准增量 vs 全量重算代价 | M3 之前只有严格增量，高变更率无自适应出口；**M4b 已落地 `R09a` 历史校准代价模型**（默认严格、自适应显式开启） | 不能为了自适应牺牲严格契约；把 `StrictIncremental` 守作默认值、`Adaptive` 作为显式策略是更安全的分层 |
| **湖仓增量摄取** | 利用 DuckLake 快照元信息直接做时间旅行文件级 Diff，无需额外维护 CDC 增量日志表 | M3 之前 Iceberg 源读取新旧两个完整快照再求差；**M4b 已落地 `R08` Manifest-Diff 文件跳过**与列式 `ingest_batch` | 湖仓不可变 Parquet 文件天然适合在 Manifest 层做集合差，免去 99% 旧文件的解码 I/O |
| **多视图编排** | `PRAGMA refresh_pipeline` + `openivm_cascade_refresh` 支持视图依赖 DAG 的拓扑级联刷新 | 当前支持单事务多视图原子发布，但尚未开放 MV-on-MV 级联图（列入 M6 `R12`） | 视图组合是复杂数仓 ETL 的必经阶段，需在保证全局原子快照下引入拓扑调度 |

这次对标省去了很多弯路，也打消了“要不要推倒重来”的念头。如果把 `optd-incremental-sql` 改写成纯 SQL-to-SQL 编译器，大批量固然能蹭到宿主向量化，但 0.7 ms 亚毫秒点更、精确可撤回的 `MIN`/`MAX`/`COUNT DISTINCT` 和两屏障 SIGKILL 原子恢复都会跟着丢掉。更务实的走法是守住 Rust 有状态内核与严格增量语义，同时把 OpenIVM 最管用的四样东西搬进 M4：列式批量聚合、历史校准自适应代价模型、无解析列式摄取，以及湖仓快照 Manifest-Diff。

---

## 四、M4 落地细节：列式快路径、15 ms 隐形杀手、R09a 代价模型与 R08 增量摄取

M4 分两波推进：M4a（`8609896`）专攻热路径的 CPU 瘦身，M4b（`7c68296`）接上 `R09a` 代价模型和 `R08` 增量摄取。

### 4.1 揪出 19.86 ms 里的真正元凶：15 ms 全块重排与每语句会话重建

回到前面那道让人百思不得其解的减法题。M3 的 65,536 行单行 `UPDATE` 基准里，纯增量刷新只用了 0.76 ms，磁盘 `fsync` 只有 0.13 ms，那凭空多出来的 18.9 ms 到底烧在了哪？

我顺着 `DatabaseStore::commit` 逐行打点，很快抓出了两个藏得很深的 CPU 杀手。

第一个杀手占了整整 ~15 ms，藏在 `optd-incremental-sql/src/row_blocks.rs` 的 `RowBlocks::same_contents` 里。事务提交前，引擎会比对提交前后的基表快照，判断“这个事务里多次写入是不是刚好净抵消成空变更”。问题在于，65,536 行表由 256 个不可变 `RowBlock` 组成，改 1 行只替换了其中 1 个块，其余 255 个块的 `Arc<RowBlock>` 指针一模一样。可原来的 `WeightedRows` 迭代器压根没查指针相等，老老实实把变更块前面上百个完全相同的块全部解码、再按 `RowConverter` 逐行排序比对了一遍，硬烧掉 15 ms。

修法很干脆：当两侧迭代器对齐在块边界时，先做一次 `Arc::ptr_eq` 检查。指针一样就在 \(O(1)\) 里整块跳过，不再触发 `sorted_entries()` 排序。在 `DatabaseStore::commit` 顶层，如果表根节点指针没动也直接跳过校验；而对确实发生修改和抵消的事务，依然保留完整的精确等值检查。

第二个杀手在 `optd-incremental-sql/src/database/sql.rs`，每条 SQL 语句会白白花掉 ~2–3 ms。原因同样很直白：此前每执行一条 SQL，代码都会调 `SessionContext::new_with_config` 从零初始化 DataFusion 执行上下文，把近 300 个内置标量、聚合、窗口函数和优化规则全套重新注册一遍。

M4a 用 `OnceLock<SessionState>` 在进程里只构造一次不可变的内置函数与规则骨架。之后每条 SQL 进来，只需克隆这份轻量骨架，再挂一个全新的 `MemoryCatalogProviderList`。单语句初始化开销降到了微秒级，并发会话和事务之间的目录隔离也没有打折。

光凭这两刀，65,536 行单行 `UPDATE` 的端到端持久化提交延迟就从 19.86 ms 降到了 **5.64 ms（提速 3.52×）**，p95 也从 20.76 ms 压到了 6.63 ms。

### 4.2 原生列式聚合快路径（`accumulator_state/aggregate_cell.rs`）

单行点更的账算清了，再回头看 0.1%–10% 中等变更率下 `AccumulatorState` 为什么慢。翻开源码一数就明白了：64 个分组 × 5 个聚合函数 × 正负权重两个方向，一轮刷新会触发多达 **640 次 `arrow::compute::take`** 来拷贝子数组。接着它为每个分组在堆上装箱实例化 DataFusion 的 `SlidingAccumulator`，算完还要拼成 `Vec<ScalarValue>`、转成 `RecordBatch`、再调 `Bag::from_batch` 转回带符号多重集，内存布局来回折腾了两趟。

M4a 在 `optd-incremental-sql/src/accumulator_state/aggregate_cell.rs` 中拆掉了这三层中转：

- 引入 `FastCount`、`FastIntSum`、`FastUIntSum` 与 `FastDecimal128Sum { precision, scale }` 四个原生列式累加器，直接按分组索引切片遍历 Arrow 原始列缓冲，绕开 `take()` 与 `SlidingAccumulator` 堆装箱，同时严格对齐 DataFusion 的 `NULL` 跳过、空组返回 `NULL` 以及整型和十进制溢出拒绝语义；
- 在 `partition()` 阶段对每个受影响分组只提取一次分组键标量，并为残余算子（`MIN`/`MAX`、`DISTINCT`、`Moments` 等）只构造一次 `UInt32Array` 索引切片；
- 新增 `Bag::from_signed_rows`，让聚合增量直接生成目标 `Bag`，省掉 `RecordBatch` 的往返编码。

### 4.3 历史校准的自适应刷新代价模型（M4b / `R09a`）

算子本身变快了，但如果某次批处理一下子改掉半张表，增量维护总会有划不来的时候。借鉴 OpenIVM 的 `openivm_adaptive_refresh` 与 `PRAGMA refresh_cost` / `refresh_history`，M4b 在 `engine.rs` 和 `metrics.rs` 里搭了一层可解释、可审计的代价选择机制。

我给自己划了一条底线：绝不能为了自适应把严格模式的零退化契约悄悄放宽。因此默认策略始终锁死在 `RefreshPolicy::StrictIncremental`，无论变更率多大都不会静默回退全量重算；只有调用方显式开启 `RefreshPolicy::Adaptive(AdaptivePolicy)`，引擎才会在刷新前评估两边成本。

具体估算靠的是一张 64 轮的环形历史表。每个 `SqlView` 会记录最近 64 轮的 `RefreshHistoryEntry`（包括 `delta_rows`、`state_rows`、`eval_us` 以及实际走的 `RefreshMode`），据此校准增量每行的边际耗时和全量重建的估算耗时。整套决策通过 `SqlView::explain_refresh_cost(delta_rows)` 和 `SqlView::refresh_history()` 对外透明。即便 `Adaptive` 决定走 `AdaptiveFullRecompute`，重算和算子状态重建依然跑在 `PreparedSqlRefresh` 隔离候选区里，只有走完 `acknowledge` 才会原子切换可见状态，失败不污染旧快照。

### 4.4 列式批量摄取与 Iceberg Manifest-Diff（M4b / `R08`）

最后两块拼图，用来正面消化 M0 阶段瀑布流里那 **73.2% 的 SQL 文本解析占比**，以及湖仓源端的全量重扫。

第一条通道是零解析列式摄取（`SqlSession::ingest_batch` / `ingest_batch_observed`）。上游可以直接把类型化的 Arrow `RecordBatch` 塞进自动提交或显式 `BEGIN..COMMIT` 事务，绕开 SQL 词法、语法解析和字面量求值。同时，它一字不漏地走完相同的 Schema 与可空性校验、`Bag::check_batch_budget`、`RowBlocks::apply`、视图增量维护、v2 块检查点以及输出历史校验流水线，不走任何捷径后门。

第二条通道面向湖仓增量读取。Apache Iceberg 这类表格式里的历史 Parquet 数据文件一旦写完就不可变，每次新快照提交，本质上只是元数据清单里多了几个新文件或删掉几个旧文件。既然文件不可变，拉取两个快照之间的增量就不需要把旧快照全扫一遍再求差，只需要对比两份元数据清单里的文件集合，把新增和删除的那几个文件挑出来解码就够了。

M4b 在 `LocalIcebergSources::changes` 里落地了这套 Manifest-Diff 文件跳过机制。拉取前引擎先做严格校验，确认是 Format v2、零 Delete Manifest、纯 Parquet 数据文件且满足主干快照血缘。随后它对两个快照的 `FileScanTask` 集合求差，未变动的历史文件直接跳过，并在 `SourceWork` 里独立记账 `decoded_files` 与 `reused_files`。在 3 文件和 4 文件表各追加 1 个新 Parquet 文件的实测里，旧文件 100% 跳过（`reused_files = 3 / 4`，`decoded_files = 1`，只解码新增的 5 行 / 1 行，没有重扫全部 305 行）。

---

## 五、受控实验与 SF0.01 复验：数据揭示的两个反直觉发现

把 M0–M4 的改动合到同一台 96 核 Linux 机器上，我用 `[profile.bench-release]`（`opt-level = 3`、`lto = "thin"`、`debug = 1`、`debug_assertions = false`）跑了一轮受控配对基准。每组做 2 轮预热加 7 轮实测取 p50/p95，计时前全部经过独立 DataFusion 全量对拍、`reopen()` 和 `verify_output_history()` 校验。

![optd-incremental-sql (M0–M4) 受控性能与端到端瓶颈解剖](/images/diagrams/db-optd-ivm-m0-m4-benchmarks.svg)

### 5.1 核心量化对照表

先看同构 `bench-release` 受控配对测试，这一组完全控制变量，直接反映算法和热路径改动的真实收益：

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

再看真实公开数据集 SF0.01（`sql_database / relational_core`，跑完完整 3 轮 DML + 重启 + 历史对拍）相对 2026-11-06 历史基线（`f6c12a3`，未优化构建，180 秒截止线）的变化。这里要划清一条实验边界：SF0.01 的端到端加速是 `[profile.bench-release]` 优化编译与 M0–M3 算法改造叠加的结果，所以单独拿出来记账。

在 TPC-H SF0.01 上，完成率从 6/22（16 条超时）推进到了 **22/22（100% 完成）**，且截止线反而收紧到了 120 秒。其中 21 条 `pass`、1 条 `verified_unchanged_output`（Q19），0 失败、0 超时。原先勉强跑完的 6 条查询全部大幅提速：Q02 从 `39.23` 降到 `5.56 s`（7.1×），Q11 从 `37.24` 降到 `4.10 s`（9.1×），Q13 从 `71.91` 降到 `9.28 s`（7.7×）。其余三条同样明显：Q16 从 `39.41` 降到 `4.52 s`（8.7×），Q21 从 `551.57` 降到 `66.51 s`（8.3×），Q22 从 `60.03` 降到 `8.56 s`（7.0×）。过去全部超过 180 秒的 16 条查询，现在中位耗时落在 55.6 s。

在 TPC-DS SF0.01 抽样（原先全部超时的 8 条查询：Q1/3/7/17/20/39/40/52）上，通过数从 0/8 提到了 **4/8**。其中 `Q01`（95.6 s）、`Q20`（111.0 s）和 `Q40`（114.2 s）完整通过，`Q39`（101.1 s）验证空输出。剩下 4 条在 120 秒截止线处首次留下了完整的 M0 阶段日志，清清楚楚指向超大 SQL `VALUES` 批导耗时。

不过，比起这组数字本身，实验里撞出来的两个反直觉现象更有意思。

### 5.2 反直觉发现一：为什么 10% 变更率下，`[Adaptive]` 反而“拒绝”切回全量重算？

盯着图 B 看，第一个冒出来的疑问就是：16,384 行表改 10%（1,638 行）时，全量 SQL 重算只要 3.57 ms，纯 IVM 维护却要 65.31 ms，足足慢了 18 倍。那打开 `RefreshPolicy::Adaptive` 后，代价模型为什么还是选了 `incremental`，没有切去 `AdaptiveFullRecompute`？

起初我也以为是代价公式写错了，把耗时拆开一算才恍然大悟：“全量重算一份视图结果”和“全量重算并重建有状态算子的可撤回索引”，根本是两笔不同的账。

基准里的视图 SQL 在同一列 `val` 上同时算了 `MIN(val)`、`MAX(val)` 和 `COUNT(DISTINCT val)` 三个不可逆聚合。如果这一轮切回全量重算，为了保证下一轮还能继续增量维护，引擎不光要花 3.57 ms 算出 64 行结果，还得把全部 16,384 行重新灌进状态算子，从零建出三棵独立的引用计数有序树 `OrderedValues`。实测下来，光是 `bootstrap.state_init_us` 这一步就要吃掉大约 **180 ms**：

$$
T_{\text{incremental}}(10\%) \approx 65.3\text{ ms} \;<\; T_{\text{full\_eval}} + T_{\text{rebuild\_3\_OrderedValues}} \approx 3.6 + 180\text{ ms}
$$

这一组实测同时说明了两件事。第一，如果照搬拍脑袋的静态阈值（比如“变更率超过 5% 就切全量”），在这个场景下贸然切全量，延迟反而会从 65 ms 恶化到 184 ms，慢出快 3 倍。靠真实历史耗时（含状态重建成本）校准的 `R09a` 模型，反倒做出了理性的选择。

第二，M5 的头号优化靶点自己跳了出来。同样对着 `val` 这一列，`MIN(val)` 要最小值，`MAX(val)` 要最大值，`COUNT(DISTINCT val)` 要去重计数，三者依赖的数学信息完全等价于同一份 `(value -> multiplicity)` 有序映射。只要在 M5 中按 `(group_key, identical_arg_expr)` 共享单棵 `OrderedValues` 索引，不仅 10% 变更率的增量维护耗时能砍掉约三分之二，全量重建和 `reopen` 的状态初始化开销也会同步降到原来的约三分之一。

### 5.3 反直觉发现二：增量引擎跑通 SF0.01 后，最大的敌人早已不是“增量计算”

接着看图 C 里 30 条 SF0.01 查询总计 1,876.8 秒的 M0 阶段瀑布流，真实的时间流向同样出乎最初的直觉：

- `round_dml_execute`（719.8 s，38.4%）加上 `bootstrap_import`（652.2 s，34.8%）合计占了 **73.2%**。超过七成的墙钟时间根本没花在增量算子或存储引擎上，而是花在基准脚本把 CSV 拼成巨型 `INSERT INTO ... VALUES (...)` 字符串、再让 SQL 解析器逐字啃下来。这也能解释为什么 M4b 接上列式 `ingest_batch` 后，32 列 × 10,000 行宽表导入立刻跑出 9.44× 加速（2,341 ms → 247.9 ms）。
- `round_verify`（286.7 s，15.3%）是测试框架为了严守正确性，在每轮重启前后各跑一次全量 DataFusion 对拍的开销，属于验证成本，不在生产路径里。
- `round_reopen`（167.5 s，8.9%）才是排在解析和验证之后的头号真实引擎成本。因为算子内存状态还没落盘（`R07b` 仍处于 `pending`），每次进程重启都得把持久化表块从头回放一遍来恢复聚合与 Join 状态。在 TPC-H Q18（11.5 s）和 Q21（12.4 s）上，光重启回放就吃掉了总耗时的将近五分之一。
- 至于 `create_mv`（22.7 s，1.2%）和 `preflight`（0.24 s，0.01%），真正的增量计划编译与严格预检几乎可以忽略不计。

---

## 六、面向持续迭代的 M5+ 演进 Roadmap

截至 M4 收口（`7c68296`），`optd-incremental-sql` 的工程验收台账已推进到 17 项 `verified`、8 项 `in_progress`、6 项 `pending`。默认 357 项加 Iceberg 372 项测试全绿，`clippy -D warnings` 与私有 `rustdoc -D warnings` 也是零告警。

结合 M0–M4 拿到的实测瓶颈和 OpenIVM 的架构对照，我把下一阶段的 M5–M6 演进按投入产出比（ROI）排成了四个波次，让后面每一轮迭代都能对准杠杆最高的位置：

| 演进波次 | 核心任务与对应台账 ID | 解决的实测瓶颈 / 对标灵感 | 预期收益与硬性验收标准 |
| :--- | :--- | :--- | :--- |
| **M5a：共享状态与免重放恢复（最高 ROI）** | ① 同列 `MIN`/`MAX`/`COUNT(DISTINCT)` 按 `(group, arg_expr)` 共享单棵 `OrderedValues`<br>② **`R07b` 算子状态版本化持久化与有界回放** | 直击发现一（10% 变更重建 3 棵树耗时 ~180 ms）与发现二（SF0.01 中 `round_reopen` 占 8.9%） | ① 混合多聚合视图在 1%–10% 变更率及重启初始化耗时下降 **~2.5×–3×**<br>② `reopen()` 对干净检查点跳过全量表重放，不兼容版本显式报错或显式重建，通过 SIGKILL 崩溃回归 |
| **M5b：存储收尾与视图块复用** | ① **`R07c` 可达性保护 Compaction / GC** 与 Delta Manifest<br>② 视图输出 `view_blocks` 切入 v2 块级增量复用 | 消除长跑后旧版本块与历史 Manifest 膨胀；压缩 65K E2E 提交中剩余的 ~4.8 ms 视图输出/元数据开销 | ① GC 严格保证活跃指针、重试收据与回放链引用文件零误删<br>② 65K 单行 `UPDATE` E2E 提交延迟从 **5.64 ms** 进一步压向 **1.5–2.5 ms** 区间 |
| **M5c：OpenIVM 逻辑优化与湖仓增强** | ① **PK/FK 约束感知的 Join 增量项剪枝**（对标 `openivm_fk_pruning`）与 **\(N\)-term 望远镜展开**（对标 `openivm_ducklake_nterm`）<br>② **`R08` Iceberg Delete File（位置/等值删除）严格语义认证** + SF0.01 基准切换 `ingest_batch` | 把 \(k\) 表星型多路 Join 增量项从 \(2^k-1\) 压回线性规模；补齐湖仓真实 `MERGE/DELETE` 场景与 SF0.01 TPC-DS 余下 4 条超时查询 | ① 维表不动时的星型事实表追加跳过维表侧探测项，工作量计数可观测验证<br>② Iceberg 含位置/等值 Delete File 场景通过独立对拍；SF0.01 TPC-DS 抽样推进至 8/8 |
| **M6：多视图编排、复杂算子补全与长跑压测** | ① **`R12` MV-on-MV 依赖 DAG 与拓扑级联刷新**（对标 OpenIVM `PRAGMA refresh_pipeline`）<br>② 补齐 **`R03d/e`**（`VAR_SAMP`/`VAR_POP` 与通用浮点契约）、**`R04b/c`**（Mark Join 完整闭环与非等值范围索引）、**`R05a/b`**（分区窗口物理维护与原 SQL `ORDER BY / LIMIT` Top-K）<br>③ **`R10b` 长跑随机化混合事务 + 确定性崩溃压测** | 补全生产级 SQL 表达力与多层级 ETL 视图编排，用随机化压力测试替代静态样本覆盖 | ① 多层物化视图在单次基表提交中保持全局快照一致与原子可见<br>② 每个新增算子必须附带精确拒绝对照、独立 SQL Oracle 对拍与规模回归守卫（`R10a`） |

回头看这四个月从理论原型走到 M4 的过程，有三条朴素的经验反复应验。动手优化之前，先用受控遥测把端到端链路照亮；把“纯算子快”和“端到端快”分开记账；无论加什么自适应回退或快路径，都不能以悄悄放松语义契约为代价。接下来等 M5a 的共享 `OrderedValues` 和 `R07b` 算子持久化落地，这组数据基线和路线图也会继续在 [Optd 项目页]({{< relref "/projects/optd" >}}) 里滚动更新。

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
