---
title: "Norma"
weight: 60
date: 2026-12-20
lastmod: 2026-12-20
description: "个人多语言工程的统一开发标准（Standards）与零业务耦合基础库（Foundation Library），覆盖 Python、Go、Rust 与 TypeScript 跨语言契约与核心原语。"
topic: "跨语言基础库"
question: "多个不同语言的项目，怎样统一工程规范并共享底层原语？"
positioning: "多语言开发标准与零业务耦合基础微内核"
feature: "钉扎 9 种语言基线，跨四语言提供对等契约、检索、存储与安全原语。"
tagline: "个人多语言工程的统一开发标准与零业务耦合基础库（矩尺座）——用唯一事实源对齐工具链、JSON Schema 黄金夹具与 Python / Go / Rust / TypeScript 核心包。"
category: "跨语言工程标准与基础微内核"
repo: "https://github.com/LiShuMing/norma"
license: "个人开源基础设施仓库（v0.2.0）"
stack:
  - Python
  - Go
  - Rust
  - TypeScript
  - SQLite / PostgreSQL
  - JSON Schema
highlights:
  - "唯一事实源标准治理：standards/versions.toml 钉扎 Python/Rust/Go/TS 及 C++/Java/OCaml/Lean 4/Shell 基线，提供零依赖 Agent 统一 CLI（norma_cli.py）"
  - "四语言核心包与黄金契约对等：Python 完整基础设施包 + Go 1.26.2 / Rust 1.94（norma-core）/ TypeScript（@norma/core）零外部依赖核心包"
  - "已落地为个人项目共享底座：Lentica、Orion 与 Xlab 已直接迁移复用其 SQLite/RRF 检索、评估指标、原子写入与 v1 跨语言契约"
related_posts:
  - title: "深入 Coding Agent Runtime 架构原理：前缀缓存边界、有损记忆压缩与并发安全工具管线"
    path: "posts/2026-12-20-coding-agent-runtime-architecture-principles.md"
    note: "Agent 运行时缓存、记忆持久化与纵深安全护栏的设计背景"
  - title: "深入 Coding Agent Runtime 架构（下）：流式工具流水线、多 Agent 拓扑与 MCP 延迟发现"
    path: "posts/2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md"
    note: "多语言契约、MCP 治理与跨进程协作在 Agent 基础设施中的落地方式"
  - title: "Personal Knowledge Lab：本地多模态 Context 索引系统搭建"
    path: "posts/2026-08-22-personal-knowledge-lab-local-multimodal-rag.md"
    note: "本地 SQLite FTS5、向量检索与加权 RRF 融合原语的演化起点"
releases:
  - version: "2026-12 · 四语言零依赖 SDK、v1 黄金夹具与多语言标准治理"
    date: "2026-12-20"
    commit: "dc96142"
    summary: "补齐 Go 1.26.2、Rust 1.94 与 TypeScript Node 22+ 零外部依赖核心包，建立 9 语言唯一事实源与 Agent 统一治理 CLI"
    changes:
      - "新增 Go（module github.com/LiShuMing/norma/go）、Rust（crate norma-core）与 TypeScript（@norma/core）三套零外部依赖核心包，与 Python 侧在 contracts、blobs/Envelope、security、web、retrieval、jobs 与 eval 上保持行为对等"
      - "确立 standards/versions.toml + standards/templates/ + STANDARDS.md / FORMATTING.md 规范基线，并落地三层锁步发版机制（VERSION + VERSIONING.md + 双 Tag vX.Y.Z / go/vX.Y.Z）"
      - "新增零依赖统一 Agent CLI（tools/norma_cli.py，支持 manifest / doctor / audit / sync / hygiene / version / snippet 全 --json 输出）与 llms.txt / skills/norma/SKILL.md 即插即用入口"
      - "新增 envelope-v1.schema.json 与跨四语言共享的黄金测试夹具（contracts/fixtures/*-v1.json + primitives-v1.json）"
  - version: "2026-12 · 并发可靠性、SQLite 读写池与 SSRF 安全边界加固"
    date: "2026-12-20"
    commit: "b45ef2e"
    summary: "修复半开断路器取消泄漏、SQLite 事务读写阻塞、死信队头饥饿与 RFC 6598 共享地址段 SSRF 防护"
    changes:
      - "CircuitBreaker.guard/aguard 在 BaseException / asyncio.CancelledError 下基于 epoch 防 ABA 正确释放 half_open 探测槽位（b45ef2e）"
      - "SQLiteBackend.query 追踪事务线程归属，使并发 WAL 读者走读连接池而不阻塞于活跃写事务；补齐初始化/备份/快照异常路径的清理"
      - "SQLiteJobQueue.lease 死信化超限过期任务后继续推进后续到期任务；validate_public_http_url 扩展拦截 RFC 6598（100.64.0.0/10）非公网网段"
      - "LLM 层补齐 reasoning_content 透传、tool_calls/tool_call_id 字段与同步/异步上下文管理器对称生命周期（90da194、51e9fff、a667923）"
  - version: "v0.2.0 · PostgreSQL / pgvector 后端与 sqlite-vec L1 检索路径"
    date: "2026-12-19"
    commit: "eecf758"
    summary: "落地 PostgreSQL 全文/pgvector 向量/复制接收端，以及本地 sqlite-vec vec0 加速与严格类型校验"
    changes:
      - "新增 PostgresFullTextBackend（tsvector）、PgVectorBackend（HNSW / 代际切换，无 pgvector 扩展时优雅降级 DOUBLE PRECISION[]）与 PostgresReplicaSink（eecf758、467af1c、5607b40）"
      - "打通 sqlite-vec L1 vec0 虚拟表 KNN 检索路径并保留 numpy-f32 / python-f32 回退；清零全部 23 项 mypy --strict 告警（9a8f125）"
  - version: "v0.1.0 · 微内核起步、TCK 契约套件与本地优先底座"
    date: "2026-12-19"
    commit: "f808aef"
    summary: "从零构建零业务耦合的微内核架构，交付存储、混合检索、LLM、记忆、任务队列、安全与离线评估全套原语"
    changes:
      - "搭建 norma.core 微内核、跨语言 JSON Schema（contracts/）、可复用 TCK 契约测试套件与 API 表面快照门禁（57bb0a0）"
      - "实现 SQLiteBackend（WAL、串行写+并发读池、BulkReadLane、原子重建）、FTS5（含 CJK bigram）、代际向量存储、加权 RRF 融合与 GuardedReranker SPI（4eecbbf、db8aa2b）"
      - "交付韧性 LLM 客户端（httpx/pydantic/OTel、SQLite 缓存与用量账本）、Recall/Checkpoint 记忆存储、MCP 护栏、内容寻址 BlobStore、SQLiteJobQueue（租约/心跳/退避/DLQ）、Redactor/SSRF 校验与 IR 评测门禁"
---

## 产品定位

当个人维护的仓库从一两个增长到涵盖 Python、Rust、Go 与 TypeScript 的多个系统与 Agent 项目后，两类重复成本会迅速失控：一方面，每个仓库都要各自重写一遍 SQLite WAL 连接配置、原子写文件、加权 RRF 混合检索、断路器、SSRF 校验、离线 IR 评测指标和 LLM 重试客户端；另一方面，各仓的代码格式规范、语言版本钉扎、提交红线与 Agent 协作规则极易漂移分叉。

**Norma（矩尺座）** 的定位是所有个人项目的**零业务耦合基础微内核（Foundation Library）与统一开发标准源（Standards Single Source of Truth）**。它严格不掺杂任何具体产品业务逻辑，只沉淀跨项目反复复用的底层原语、可独立验证的跨语言 JSON Schema 契约，以及面向人类与 Coding Agent 开箱即用的多语言治理工具链。

## 核心功能与架构

仓库由「工程标准治理层」「跨语言契约与四语言 SDK」「Python 全功能基础设施层」三层构成，并通过 `VERSION` 保持四语言锁步演进：

- **多语言开发标准与 Agent 治理工具（`standards/`、`tools/`）**：
  - 以 `standards/versions.toml` 为唯一事实源，统一钉扎主力语言（**Python >=3.11 / Rust Edition 2021 MSRV 1.94 / Go 1.26.2 / TypeScript Node >=22.18**）与参考/系统/形式化语言（**C/C++20、Java 21 LTS、OCaml 5.5.2、Lean 4.35.0、Shell/Make**）的版本和配置模板。
  - 提供零第三方依赖的统一入口 `tools/norma_cli.py`（全子命令支持 `--json`），覆盖能力清单（`manifest`）、本机工具链体检（`doctor`）、下游 9 语言规范审计（`audit`）、默认 dry-run 的模板同步与 `.norma.toml` 版本追踪（`sync`）、Git 对象级格式与密钥卫生门禁（`hygiene`）以及四语言锁步发版校验（`version`），配套 `llms.txt` 与 `skills/norma/SKILL.md` 供 Coding Agent 直接接入。
- **跨语言契约与四语言对等核心包（`contracts/`、`go/`、`rust/`、`typescript/`）**：
  - 定义 5 套 JSON Schema（Draft 2020-12：`envelope-v1`、`vector-generation-v1`、`recall-record-v1`、`llm-usage-v1`、`sync-watermark-v1`）与跨语言共享黄金测试夹具（`contracts/fixtures/`）。
  - Go（`github.com/LiShuMing/norma/go`）、Rust（`norma-core`）与 TypeScript（`@norma/core`）三套包均坚持**零外部依赖**，与 Python 侧在契约校验、内容寻址 `BlobStore` / `Envelope`、`Redactor` / SSRF 防护、URL 规范化、加权 RRF `fuse_channels`、三态 `CircuitBreaker`、原子写入及离线 IR 指标（`recall@k` / `mrr` / `ndcg@k` / `percentile`）上通过同一套黄金夹具校验一致。
- **Python 完整基础设施层（`src/norma/`，v0.2.0）**：
  - **存储与复制**：生产级 `SQLiteBackend`（WAL 串行写与并发读池、迁移器、`atomic_rebuild`、`backup_to`）、可选 `PostgresBackend`（`psycopg_pool` + RLS）以及水位线增量复制 `WatermarkReplicaPusher`。
  - **混合检索与上下文**：SQLite FTS5（含 CJK bigram）、`sqlite-vec` / `numpy` / `pgvector` 代际向量存储、N 通道加权 RRF 融合、`GuardedReranker` SPI 与预算感知的 `MarkdownSectionChunker` / `ContextPacker`。
  - **Agent 运行时、任务队列与评测**：OpenAI-compatible / Anthropic 同步与异步 LLM 客户端（结构化输出修复、`reasoning_content`、`tool_calls`、SQLite 缓存与用量账本）、带溯源校验的 `SQLiteRecallStore` / `SQLiteCheckpointStore`、租约化 `SQLiteJobQueue`、MCP 护栏、`CachedHttpFetcher` 与 A/B 回归评测框架。

## 当前实现程度与边界

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| 多语言标准与治理 CLI | Phase 1 已完成 | `versions.toml`、9 语言配置模板、`norma_cli.py` 与 Git 卫生守卫已落地并通过 `tests/test_standards.py` 自检 |
| 跨语言核心原语（Python / Go / Rust / TS） | 四语言对等已验证 | 契约校验、CAS/Envelope、安全/SSRF、URL 规范化、RRF 检索、断路器与 IR 评测指标已通过共享黄金夹具交叉校验 |
| 存储、向量检索与 LLM 层 | Python 侧完备，其余语言分阶段推进 | Python（v0.2.0）已覆盖 SQLite/PostgreSQL、FTS5/sqlite-vec/pgvector 与 LLM/Memory/Queue；Go/Rust 持久化与 HTTP 缓存处于 Phase 2 规划，跨语言 LLM 客户端处于 Phase 3 规划 |
| 下游生态落地 | 已投入多仓复用 | Lentica 已迁入 SQLite/RRF/评估/原子写入，Orion 已接入 v1 跨语言 Zod 契约，Xlab 已直接依赖 Norma 并清理双轨回退 |
{.project-status}
