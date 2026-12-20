---
title: "Vela"
weight: 30
date: 2026-12-13
lastmod: 2026-12-20
description: "自研关系型分析数据库：Apache Calcite / Substrait SQL 前端（含基数反馈与 Agent 端点）与纯安全 Rust Arrow 列存 MVCC 引擎 veladb（含 RecordBatch 管线、外部 Spill 与 Runtime Filter）。"
topic: "分析型数据库"
question: "一条 SQL 从生成计划到执行，哪一步最慢？"
positioning: "规划与执行分离的列式分析数据库"
feature: "Calcite 优化 SQL，Rust 引擎处理 Arrow 列数据。"
tagline: "前后端解耦的关系型分析数据库：Apache Calcite + Substrait 规划前端，配合纯安全 Rust / Arrow 列存 MVCC 引擎。"
category: "数据库内核 / OLAP 引擎"
repo: "https://github.com/LiShuMing/vela"
license: "Apache-2.0（规划中，未正式发布）"
stack:
  - Rust
  - Apache Arrow
  - Apache Calcite
  - Substrait
  - Java
  - Python CLI
highlights:
  - "前后端分离：Calcite + Substrait 负责 SQL 校验、CBO、基数反馈与 Agent 原生预检端点，Rust 引擎 veladb 原生执行"
  - "纯安全 Rust 实现 Arrow RecordBatch 列式管线、外部 Spill、Bloom+MinMax Runtime Filter、MVCC WAL 与可插拔 TableProvider"
  - "服务化端到端验证通过 TPC-H SF1（22/22）与 TPC-DS SF1（99/99），内置算子级 EXPLAIN ANALYZE 与运行时资源治理"
benchmark:
  commit: "69e3289"
  title: "服务端查询耗时 · SF1"
  runs:
    - { name: "TPC-H", sample: "全部 22 条查询", before: 17.75, after: 10.16 }
    - { name: "TPC-DS", sample: "两轮均完成的 96 条查询", before: 112.66, after: 67.47 }
related_posts:
  - title: "从单机原型到 Agent 原生分析引擎：Vela 架构演进、实测与下一阶段 Roadmap"
    path: "posts/2026-12-20-vela-engine-roadmap-and-agent-native-analytics.md"
    note: "完整沉淀 684da85 架构演进、TPC-H SF1 与微基准实测，以及 V2 持续演进 Roadmap"
  - title: "Calcite 的代价与物理属性"
    path: "posts/2026-09-02-dive-calcite-cost-and-traits.md"
    note: "理解 Calcite CBO 规划器与物理属性派生的设计取舍"
  - title: "Hash Join 的执行过程"
    path: "posts/2026-08-26-dive-hash-join.md"
    note: "连接算子在列存与内存边界下的构建与探测机制"
  - title: "OLAP Hash Table 设计与调优"
    path: "posts/2026-11-19-olap-hash-table-design-and-tuning.md"
    note: "分析型执行引擎中哈希表布局与探测开销拆解"
releases:
  - version: "2026-12 · RecordBatch 管线、外部 Spill、Runtime Filter、可插拔存储与 Agent 端点"
    date: "2026-12-20"
    commit: "684da85"
    summary: "补齐有界内存落盘、Join Runtime Filter 下推、算子级运行时治理、可插拔 TableProvider 及前端基数反馈与 Agent 原生端点"
    changes:
      - "Rust veladb 新增可组合 Arrow RecordBatch 列式执行管线（batch.rs）、Sort/HashAggregate 的 RAII 有界内存外部落盘（spill.rs）与 Join 构建侧下推至扫描/探测侧的 64-bit Bloom + MinMax IntRuntimeFilter（runtime_filter.rs）"
      - "新增查询运行时治理模块（runtime.rs：查询取消、内存记账、线程预算、算子级 EXPLAIN ANALYZE 剖析与 Prometheus 指标）及支持原生 MVCC 表、外部 CSV/TSV/JSONL 与临时 Agent 结果句柄的 TableProvider 抽象（storage/provider.rs）"
      - "Calcite 前端新增 AgentEndpoint（/agent/schema、/agent/preflight 零扫描风险预检、/agent/query、/agent/snapshot、/agent/sandbox）、基于 BE EXPLAIN ANALYZE 的 CardinalityFeedback 有界基数反馈缓存与 PlanAnalyzer 逻辑计划代价/风险分析器"
      - "统一仓库格式化、Ruff 规则与 worktree 共享缓存配置（ed89aea、6f59fce）"
  - version: "2026-12 · Calcite CBO & Rust 主线收敛"
    date: "2026-12-13"
    commit: "69e3289"
    summary: "收敛至 Calcite + Rust 单一引擎，落地统计信息驱动 CBO、并发读与 SF1 加速"
    changes:
      - "移除历史 C++ 与 Python 执行后端（afbddf5），前后端 HTTP 服务与统一 CLI 默认直连 Rust VelaDB"
      - "veladb 暴露 GET /stats 接口并将行列统计注入 Calcite CatalogStats，启用 MultiJoin 重排与 OuterJoinReorderRule（空值拒绝型 LEFT→INNER 及内连接穿透）"
      - "引入 Arc<RwLock<Engine>> 有界并发读线程池、HTTP/1.1 Keep-Alive 与线程隔离的 PlanCompiler Catalog 池"
      - "Rust 侧实现 Inner/Cross Join 与 HashAggregate 融合、单表析取谓词下推以及特化哈希连接索引；TPC-H SF1 22/22 耗时 17.75s→10.16s（1.75x），TPC-DS SF1 99/99 全通过（96 条通用查询 112.66s→67.47s，1.67x）"
  - version: "2026-12 · 协调器缓存与 Chunk ZoneMap"
    date: "2026-12-03"
    commit: "e1c1d0c"
    summary: "补齐 FE-to-BE 协调器路由、EXPLAIN 拆解、Subplan Spooling 与并行执行"
    changes:
      - "在 FrontendServer 中加入 FE→BE 协调器路由、计划/Catalog 缓存与 /explain 编译阶段耗时端点"
      - "实现子计划 Spooling、Chunk 级 ZoneMap 过滤与并行执行路径"
  - version: "2026-12 · 服务化 CLI 与列式存储强化"
    date: "2026-12-02"
    commit: "34105df"
    summary: "独立前后端 HTTP 服务、列式 WAL 批量编码与多键外连接哈希实现"
    changes:
      - "拆分独立的前端/后端 HTTP 服务并加入统一 CLI（frontend/vela.py）和本地生命周期管理脚本"
      - "落地列式 WAL 批量编码、死版本回收（compaction）、Chunk 局部批扫描与向量化 Substrait 聚合"
      - "新增多键外连接 Hash Join、惰性 row-id 索引以及 SF1 TPC-H/TPC-DS 服务级校验器"
  - version: "2026-12 · Rust 逻辑计划与模块化重构"
    date: "2026-12-01"
    commit: "fdca611"
    summary: "重构 VelaDB 模块分层，引入显式逻辑计划与预绑定执行路径"
    changes:
      - "将 VelaDB 重构为 sql / plan / physical / execution / storage / substrait 等清晰子模块"
      - "新增显式 Rust 逻辑计划改写层、列槽位预绑定、Top-N 融合与持久化故障注入测试"
---

## 产品定位

想真正看清一条分析型 SQL 从解析、代数重写、基于代价的连接排序，到列存扫描和向量化聚合的每一毫秒开销，单靠阅读成熟数据库源码往往隔着厚重的历史兼容层；而写一个只能跑几条玩具查询的 demo，又很难暴露外连接语义、NULL 边界、空输入与多表统计信息偏差等真实难题。

**Vela** 的目标是在可控的代码规模内，打通一条完整、可观测、能经受真实分析基准检验的垂直主线：前端复用 **Apache Calcite + Substrait** 承担 SQL 校验与代价优化，后端用零 `unsafe` 的 **Rust + Apache Arrow**（`veladb`）独立构建列存存储与执行内核，并坚持对每条优化路径与参考路径做边缘用例对照验证，拒绝静默降级或不支持语义的错误扫描。

## 核心功能与架构

Vela 当前以 **Calcite 前端 + Rust VelaDB 后端** 为唯一默认引擎，两者保持独立构建能力，并通过 HTTP 服务与统一 CLI（`frontend/vela.py`）协作：

- **SQL 前端、基数反馈与 Agent 端点（`frontend/calcite/`）**：负责 SQL 词法语法解析、类型与语义校验（`VelaSqlValidator`）、计划与 Catalog 缓存、基于后端实时 `/stats` 与 `CardinalityFeedback`（消费 BE `EXPLAIN ANALYZE` 实测行数）校准的 Calcite CBO 优化（含 `MultiJoin` 重排与 `OuterJoinReorderRule`）、`PlanAnalyzer` 逻辑计划风险分析，以及面向 AI Agent 设计的 `/agent/{schema,preflight,query,snapshot,sandbox}` HTTP 端点，输出标准 Substrait 计划并附带 `/explain` 编译阶段耗时拆解。
- **Rust 执行内核与运行时治理（`backends/rust/veladb/`）**：全 crate 开启 `#![forbid(unsafe_code)]`，直接消费 Substrait 协议（`substrait-prost`）并支持原生 DDL/DML。核心执行路径包含可组合 Arrow `RecordBatch` 列式管线（`batch.rs`）、Join 构建侧生成的 64-bit Bloom + MinMax `IntRuntimeFilter` 下推（`runtime_filter.rs`）、面向 Sort 与 HashAggregate 的 RAII 外部落盘（`spill.rs`）、Join-to-HashAggregate 融合、多键外连接 Hash Join、子计划 Spooling、Top-N 融合与单表析取谓词下推；`runtime.rs` 统一承担查询取消、内存记账、线程预算、算子级 `EXPLAIN ANALYZE` 剖析与 Prometheus 指标输出。
- **Arrow 列存、MVCC 与可插拔表提供器**：基于 `arrow-array`（60.1）组织列存数据块，实现多版本并发控制（MVCC）、列式 WAL 批量编码、Chunk 级 ZoneMap 过滤、死版本回收（Compaction）与基于 `Arc<RwLock<Engine>>` 的有界并发读线程池；通过 `TableProvider`（`storage/provider.rs`）统一纳管原生 MVCC 表、外部 CSV/TSV/JSONL 文件与临时 Agent 结果句柄。
- **验证与回归体系**：内置服务级端到端测试、TPC-H / TPC-DS SF1 基准与结果核对器（`verify_service_workload.py`）、基准对比工具（`tools/compare_workload_report.py`）以及仓库契约/CI 守卫。

## 当前实现程度与边界

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| SQL 覆盖与正确性 | 已验证（SF1 闭环） | 服务化模式通过 TPC-H SF1 22/22 与 TPC-DS SF1 99/99；优化路径与参考路径在空表、重复键、NULL、数值与批边界上持续做对照测试 |
| 查询优化、反馈与可观测性 | 已实现 | 支持实时 `/stats` 与 `CardinalityFeedback` 驱动的 Calcite CBO、计划/Catalog 缓存、算子级 `EXPLAIN ANALYZE`、Prometheus 指标与 Agent 原生预检/沙箱端点 |
| 执行与存储引擎 | 读并发与落盘已实现，存储仍为垂直切片 | 已具备 `RecordBatch` 管线、Bloom+MinMax Runtime Filter、RAII 外部 Spill、可插拔 `TableProvider`、列存 MVCC/WAL/ZoneMap 与多线程并发读；**尚无独立 Buffer Pool、B-Tree 索引与高并发多写事务控制** |
| 发布与生产边界 | 个人内核工程（未发布） | `veladb` 在 `Cargo.toml` 标注 `publish = false`，定位于个人数据库架构演进与性能实验，不作未验证的持久性或生产 SLA 承诺 |
{.project-status}
