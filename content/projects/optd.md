---
title: "Optd"
weight: 20
date: 2026-12-06
lastmod: 2026-12-06
description: "Rust 实现的 Columbia Cascades 查询优化器框架，以及面向 Typed SQL 的增量物化视图引擎 optd-incremental-sql。"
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
  - "重点构建 optd-incremental / optd-incremental-sql：严格带符号多重集语义的增量物化视图引擎"
  - "支持块级检查点、单文件原子持久化、可达性保护 GC 与 21/22 TPC-H / 74/99 TPC-DS 增量 SQL 验证"
related_posts:
  - title: "从零实现一个 Cascades Optimizer：optd 全链路源码剖析"
    path: "posts/2026-09-01-dive-optd-cascades-optimizer.md"
    note: "沿一条 SQL 拆解 optd 的 Memo、规则匹配、异步搜索与自适应反馈"
  - title: "从两个增量实验到云数仓内核：DBSP、TVR 与 Dynamic Table 的实现原理与演进图谱"
    path: "posts/2026-11-22-incremental-computation-principles-and-engines.md"
    note: "系统梳理增量维护代数、状态边界与工业界物化视图演进"
releases:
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
  - **算子状态维护**：覆盖全局/分组 `MIN/MAX` 引用计数有序索引、`COUNT DISTINCT` 零交叉计数、`GROUPING SETS / ROLLUP` 分组标识维护，以及 Outer/Semi/Anti Join 匹配计数算法。
  - **持久化与工作量记账**：内置块级增量检查点、单文件同步写入、分片式 `O(1)` 请求幂等收据、算子状态版本化与有界回放恢复、可达性保护 GC，以及逐层独立记账（源读取、状态拷贝、物化、文件字节数），防止小变更被隐蔽的全量拷贝吞掉收益。

## 当前实现程度与边界

依据仓库 `ROADMAP.md` 与实际验证记录，当前能力边界清晰划分为三层：

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| Cascades 核心与 DataFusion 集成 | 已实现 | 完整支持 Cascades 搜索、规则定义、自适应 Demo（TPC-H Q8 / Three-Join）与基数基准测试 |
| 严格增量 SQL 核心（R01–R03c / R04a / R07 / R09b–c / R10a） | 已验证 | 历史基线（`c048cd6`）通过 21/22 TPC-H 与 74/99 TPC-DS 严格增量闭环；已完成工作量记账、事务块覆盖、MIN/MAX/DISTINCT/ROLLUP、Outer/Semi/Anti 维护、块级检查点、SIGKILL 崩溃恢复、可达性 GC、执行模板复用与 65k 规模回归 |
| 演进中的高级算子（R03d–e / R04b–c / R05 / R06 / R08 / R09a） | 进行中 / 待完成 | 方差/标准差可撤回聚合与浮点契约、Mark Join、非等值范围连接索引、完整窗口物理维护、原生增量源摄取与多算法代价选择仍在持续推进 |
| 定位与使用边界 | 研究与工程验证框架（MIT） | 明确面向优化器与增量计算机制验证，长跑随机化与受控全量/增量性能对比（R10b–c）仍在收尾，不建议直接用于生产核心库 |
{.project-status}
