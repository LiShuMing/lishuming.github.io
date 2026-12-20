---
title: "Optd"
weight: 20
date: 2026-12-06
lastmod: 2026-12-20
description: "Rust 实现的 Columbia Cascades 查询优化器框架，以及面向 Typed SQL 的增量物化视图引擎 optd-incremental-sql（含 M0–M4 列式快路径、自适应刷新代价模型与 Iceberg Manifest-Diff）。"
topic: "增量计算"
question: "只改一行数据，物化视图需要重算多少？"
positioning: "Rust 查询优化器与增量物化视图引擎"
feature: "用 Cascades 搜索执行计划，增量维护物化视图。"
tagline: "Rust 实现的 Columbia Cascades 查询优化器框架，重点扩展了带原子本地检查点的增量 SQL 物化视图引擎。"
category: "数据库 / 查询优化与增量计算"
repo: "https://github.com/LiShuMing/optd"
license: "MIT"
stack:
  - Rust
  - Cascades
  - Apache DataFusion
  - Apache Iceberg
  - Incremental SQL
highlights:
  - "基于 Columbia Cascades 的搜索与代价模型框架，集成 DataFusion 并支持自适应重优化"
  - "重点构建 optd-incremental / optd-incremental-sql：严格带符号多重集语义的增量物化视图引擎，完成 M0–M4 性能与工程演进"
  - "支持列式累加器快路径、OpenIVM 风格自适应刷新代价模型（R09a）、v2 不可变块级检查点、Iceberg Manifest-Diff 跳过与全量/增量受控配对基准"
related_posts:
  - title: "从理论 O(|Δ|) 到端到端 5.6ms：optd 增量物化视图的 M0–M4 演进、OpenIVM 对标与 M5+ 路线图"
    path: "posts/2026-12-20-optd-incremental-sql-evolution-m0-m4-and-openivm.md"
    note: "拆解 M0–M4 五个非增量瓶颈的定位与消除、OpenIVM 横向对标、bench-release 受控数据与 M5+ 演进蓝图"
  - title: "从零实现一个 Cascades Optimizer：optd 全链路源码剖析"
    path: "posts/2026-09-01-dive-optd-cascades-optimizer.md"
    note: "沿一条 SQL 拆解 optd 的 Memo、规则匹配、异步搜索与自适应反馈"
  - title: "从两个增量实验到云数仓内核：DBSP、TVR 与 Dynamic Table 的实现原理与演进图谱"
    path: "posts/2026-11-22-incremental-computation-principles-and-engines.md"
    note: "系统梳理增量维护代数、状态边界与工业界物化视图演进"
releases:
  - version: "2026-12 · M4：列式累加器快路径、自适应代价模型（R09a）与 Iceberg Manifest-Diff（R08）"
    date: "2026-12-20"
    commit: "7c68296"
    summary: "落地 OpenIVM 风格自适应刷新代价模型、跳过文本解析的列式批量摄取、Iceberg 未变更文件跳过与原生列式聚合快路径"
    changes:
      - "新增 RefreshPolicy（默认 StrictIncremental、可选 Adaptive）、RefreshCostEstimate 与 SqlView::explain_refresh_cost / refresh_history，基于实测耗时校准增量 vs 重算选择且不破坏严格模式保证（7c68296）"
      - "新增 SqlSession::ingest_batch / ingest_batch_observed 绕过 SQL 文本解析（32 列 × 10K 行宽表导入在 bench-release 实测加速 9.44x），并在 LocalIcebergSources::changes 中实现 Manifest-Diff 文件级跳过（R08）"
      - "M4a 落地原生列式累加器（FastCount / FastIntSum / FastUIntSum / FastDecimal128Sum）、共享分组索引切片、O(1) Arc::ptr_eq 共享块等值跳过与进程级 DataFusion 内置函数注册表复用（8609896）"
  - version: "2026-12 · M0–M3：EXPLAIN ANALYZE、块裁剪、v2 检查点与受控配对基准（R10a/R10c）"
    date: "2026-12-20"
    commit: "a2d4e8f"
    summary: "打通全链路阶段遥测、O(N) 事务暂存、O(log B) 块裁剪、v2 不可变块检查点、O(1) 收据索引与全量/增量受控配对验证"
    changes:
      - "M3 新增 scaling_work 回归守卫（R10a）与 benchmark_paired 全量 vs 增量受控配对基准（R10c，覆盖 1K/8K/65K 规模与 0.01%–10% 变更率扫描），完成 SF0.01 TPC-H 22/22 与 TPC-DS 样本的 Report v2 校验（a2d4e8f）"
      - "M2 落地 O(log B) StateDirectory 块裁剪与 col-0 过滤剪枝、optd-sql-database/2 不可变块级检查点（R07a，零全表展平复写）及 manifest O(1) 收据索引（R07c）（987f821）"
      - "M1 消除 O(K^2) 事务暂存开销、实现单趟 Bag 构建与可复用一元执行模板（R09b），并新增确定性 SqlView::explain_analyze / explain_bootstrap（b665deb）"
      - "M0 建立阶段耗时遥测、异步超时进度日志 progress.jsonl、统一审计契约与仓内 Report v2 流水线（4b4b71c、22b60c9、0d855c4）"
  - version: "2026-11 · 持久化存储与单文件原子提交"
    date: "2026-11-28"
    commit: "2ca6fdb"
    summary: "将 SQL 视图块与输出增量合并至单次同步持久化，并完善收据分片与检查点推进"
    changes:
      - "把 SQL 视图块与输出 delta 统一持久化至单 synced 文件（2ca6fdb），强化崩溃恢复一致性"
      - "落地持久化请求收据分片（412e186）以及历史清理前的检查点安全推进（41fa259）"
      - "补充中文版 SQL 存储就绪文档与验证记录（1486d3b、f34eba5）"
  - version: "2026-11 · 共享 SourceState 与可达性保护 GC"
    date: "2026-11-22"
    commit: "166eb5f"
    summary: "消除冗余中间缓存、跨同源视图共享基表状态并引入保留策略与安全压缩"
    changes:
      - "实现基于保留策略和可达性分析的 GC Compaction（R07c），确保重试、回放与恢复引用文件不被误删"
      - "多个同源物化视图共享基表 SourceState（f201a6e），并消除无效中间关系缓存（4dd466d）"
      - "新增文本格式 EXPLAIN、TPC-H/TPC-DS 增量计划目录与状态管理 RFC（3df6e02）"
  - version: "2026-11 · Wave 1：块级检查点、算子恢复与执行模板"
    date: "2026-11-21"
    commit: "a42e7e0"
    summary: "打通可复用执行模板、算子状态有界回放恢复与 65k 规模回归验证"
    changes:
      - "预编译可复用的物理执行模板（R09b），避免小批量增量刷新时重复规划 DataFusion 表达式"
      - "实现块级增量检查点、O(1) 请求收据索引（R07a）以及带版本/规则标识的算子状态有界回放恢复（R07b）"
      - "新增 65k 行规模工作量回归测试与 4 窗口 SIGKILL 崩溃恢复测试（R10a）"
  - version: "2026-11 · 类型化标量、聚合与排序增量计划"
    date: "2026-11-06"
    commit: "f6c12a3"
    summary: "完善严格类型化增量 SQL 语义，补齐关联子查询与量化谓词等价分区维护"
    changes:
      - "落地类型化标量表达式、数值聚合与排名 delta 维护计划（f6c12a3）"
      - "支持混合 NULL 安全的关联量化谓词维护与节点内量化绑定复用（1445036、feb4ec1）"
---

## 产品定位

传统数据库优化器与增量物化视图（IVM）往往割裂在两个世界：一边只负责为静态查询挑选一次性执行计划，另一边则用手工规则维护少数固定模板的聚合视图，一旦遇到外连接、重复行、`NULL`、旧行 `UPDATE` 或故障崩溃恢复，就只能退回全量重算。

我在 **Optd** 这个个人演进仓库中做了两层深度推进：底层保留并深挖基于 Columbia 论文的 **Cascades 优化器框架（`optd-core`）**，上层重点构建 **`optd-incremental` 与 `optd-incremental-sql`**，探索如何让优化器规则声明增量表达式与状态依赖、由物理算子严格执行带符号多重集（signed multiplicities）维护，并用实测的工作量记账（work accounting）验证「小变更确实只付出与影响范围成正比的代价」。

## 核心功能与架构

一个 Join 有多种执行方法。如果先找到了一条代价较低的计划，优化器就能用它给后续搜索设定上界，提前放弃代价更高的分支。打开[交互式任务图](/diagrams/opt-optd-task-stack.html)，可以逐步查看候选计划如何进入 Memo，以及剪枝发生在哪一步。

![Optd 的任务调度、最优计划记录与分支限界剪枝](/images/diagrams/opt-optd-task-stack.svg)

仓库采用 Rust Workspace 模块化组织，核心由优化器底座与增量 SQL 引擎两部分组成。

- **Cascades 优化器与自适应反馈（`optd-core` / `optd-datafusion-*` / `optd-gungnir`）**：实现 Columbia Cascades 搜索任务栈、Memo 等价类去重、代价模型、物理属性强制（enforcer）与自适应重优化（执行期收集运行时统计并反馈下一次计划搜索），通过 bridge 与 Apache Arrow DataFusion 集成，并包含基于 TDigest / HyperLogLog 的基数估计组件（`optd-gungnir`）和 `sqlplannertest` 计划回归框架。
- **增量代数与 Iceberg 观测（`optd-incremental`）**：在 `optd-core` 之上建立纯代数增量维护协议，支持可选的 Apache Iceberg 表观测与本地持久化 CDC Sink。
- **严格类型化增量 SQL 引擎（`optd-incremental-sql`）**：
  - **语义严格性**：完整保留带符号全行多重集、重复行、`NULL` 语义、旧行 `UPDATE` 传播、多视图原子发布与候选状态隔离；遇到无法证明安全增量范围的计划时在 `CREATE MV` 预检阶段显式拒绝，绝不静默退化为全量重算。
  - **算子状态与列式快路径**：覆盖全局/分组 `MIN/MAX` 引用计数有序索引、`COUNT DISTINCT` 零交叉计数、`GROUPING SETS / ROLLUP` 分组标识维护、Outer/Semi/Anti Join 匹配计数，以及 M4 原生列式累加器（`FastCount` / `FastIntSum` / `FastUIntSum` / `FastDecimal128Sum`）、可复用一元执行模板（`R09b`）、OpenIVM 风格自适应刷新代价模型（`R09a`）与跳过 SQL 文本解析的列式 `ingest_batch`。
  - **持久化、剪枝与工作量记账**：内置 `O(log B)` 块裁剪、`optd-sql-database/2` 不可变块级增量检查点、`O(1)` manifest 幂等收据索引、算子状态版本化与有界回放恢复、可达性保护 GC、Iceberg Manifest-Diff 文件跳过（`R08`），以及 `EXPLAIN ANALYZE` 与全量/增量受控配对基准（`R10a/R10c`），防止小变更被隐蔽的全量拷贝吞掉收益。

## 当前实现程度与边界

依据仓库 `ROADMAP.md` 与实际验证记录（当前台账已推进至 `17 verified`、`8 in_progress`、`6 pending`），能力边界清晰划分为三层：

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| Cascades 核心与 DataFusion 集成 | 已实现 | 完整支持 Cascades 搜索、规则定义、自适应 Demo（TPC-H Q8 / Three-Join）与基数基准测试 |
| 严格增量 SQL 与 M0–M4 核心演进 | 已验证（17 项 verified） | 历史基线（`c048cd6`）通过 21/22 TPC-H 与 74/99 TPC-DS 严格增量闭环；M0–M4 已落地工作量记账、列式累加器快路径、执行模板（R09b）、块裁剪与 v2 不可变块检查点（R07a）、O(1) 收据索引、Iceberg Manifest-Diff（R08）、自适应刷新代价模型（R09a）、EXPLAIN ANALYZE 与 SF0.01 配对基准（R10a/R10c） |
| 演进中的高级算子与收尾项 | 进行中 / 待完成（8 in_progress / 6 pending） | 方差/标准差可撤回聚合与浮点契约（R03d–e）、Mark Join、非等值范围连接索引、完整窗口物理维护与长跑随机化验证仍在持续推进 |
| 定位与使用边界 | 研究与工程验证框架（MIT） | 面向优化器与增量计算机制验证与量化剖析，不建议直接作为生产核心数据库使用 |
{.project-status}

## 关键实测里程碑与 M5+ 持续演进 Roadmap

在 `--profile bench-release` 受控配对基准与 SF0.01 真实数据集复验中，M0–M4 演进已验证四项核心进展（详见 [M0–M4 演进与 OpenIVM 对标复盘]({{< relref "2026-12-20-optd-incremental-sql-evolution-m0-m4-and-openivm.md" >}})）：

- **65,536 行单行 `UPDATE` 端到端持久化提交**：从 M3 的 `19.86 ms` 降至 M4 的 **`5.64 ms`（3.52×）**；纯 IVM 维护稳定在 **`0.71 ms`**（比全量 SQL 重算 `4.03 ms` 快 **5.7×**），单行变更仅扫描 1 行、落盘 `1,242 B`（复用 65,535 行历史块，写放大压缩约 860×）。
- **32 列 × 10,000 行宽表导入**：列式 `SqlSession::ingest_batch` 绕开 SQL 文本解析，从 `2,341.3 ms` 压到 **`247.9 ms`（9.44× 加速，40,336 行/s）**，全表展平次数为 `0`。
- **Iceberg Manifest-Diff 文件级跳过（`R08`）**：多文件表追加新 Parquet 文件时 100% 复用历史不可变文件（`reused_files = 3 / 4`、`decoded_files = 1`）。
- **SF0.01 TPC-H 端到端闭环（`sql_database / relational_core`）**：完成率从历史基线 `f6c12a3` 的 **6/22** 推进至 **22/22（100% 完成，0 超时）**，Q21 从 `551.6 s` 降至 `66.5 s`。

基于受控实测暴露的两大剩余瓶颈（同列多不可逆聚合重复构建 3 棵 `OrderedValues` 树、以及 SF0.01 重启回放占 8.9%）与 OpenIVM 对标启示，后续迭代按四个波次持续推进：

| 波次 | 目标能力与台账映射 | 核心杠杆与验收方向 |
| :--- | :--- | :--- |
| **M5a（最高 ROI）** | 同列 `MIN`/`MAX`/`COUNT(DISTINCT)` 共享单棵 `OrderedValues`；`R07b` 算子状态版本化持久化与有界回放 | 预计将 1%–10% 变更率及状态重建开销压低 ~3×，并消除干净检查点 `reopen()` 全量表重放 |
| **M5b（存储闭环）** | `R07c` 可达性保护 Compaction / GC 与 Delta Manifest；视图输出 `view_blocks` 切入 v2 块级复用 | 防止长跑历史块膨胀且零误删，把 65K E2E 提交延迟从 `5.64 ms` 继续压向 `1.5–2.5 ms` |
| **M5c（逻辑优化与湖仓）** | PK/FK 约束感知的 Join 增量项剪枝（对标 `openivm_fk_pruning`）与 `N`-term 望远镜展开；`R08` Iceberg Delete File 认证与基准切换 `ingest_batch` | 将星型多路 Join 增量项由 `2^k - 1` 压回线性规模，补齐湖仓真实删除语义并打通 SF0.01 TPC-DS 余下超时查询 |
| **M6（编排与表达力）** | `R12` MV-on-MV 依赖 DAG 级联刷新；补齐 `R03d/e`、`R04b/c`、`R05a/b` 严格算子与 `R10b` 长跑随机化崩溃压测 | 支持多层物化视图原子级联刷新、完整分区窗口/Top-K/方差与长跑随机化正确性验证 |
