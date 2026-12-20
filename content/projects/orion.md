---
title: "Orion"
weight: 40
date: 2026-12-08
lastmod: 2026-12-19
description: "自托管 TypeScript 多 Agent 深度研究工作台，具备 SQLite 持久化、版本化任务看板、不可变证据收据与独立 Peer Review。"
topic: "多智能体协作"
question: "多个 Agent 合写报告，怎样追溯每条结论？"
positioning: "可自托管的多 Agent 研究工作台"
feature: "分配研究任务、追踪证据来源，支持独立评审。"
tagline: "自托管的多 Agent 深度研究工作台：用 SQLite 状态机、不可变证据收据与独立 Peer Review 驱动可复现的深度报告。"
category: "AI Agent / 多智能体研究系统"
repo: "https://github.com/LiShuMing/orion"
license: "Apache-2.0"
stack:
  - TypeScript
  - Node.js 22
  - React
  - SQLite
  - MCP
  - A2A v1.0
highlights:
  - "单机自托管控制面：SQLite 持久化全部目标、任务租约、证据收据、提案评审与审计事件"
  - "不可变 SHA-256 证据链 + 独立 Peer Review 门禁，杜绝无来源断言与角色自说自话"
  - "内置论文/公司研究 Studio、多实例并行 Worker、实时健康监控、KaTeX/PDF 导出与离线评测套件"
related_posts:
  - title: "深入 Coding Agent Runtime 架构（下）：流式工具流水线、多 Agent 拓扑与 MCP 延迟发现"
    path: "posts/2026-12-20-coding-agent-streaming-multiagent-and-mcp-discovery.md"
    note: "以 Orion 的 SQLite 状态机、租约与 A2A/MCP 为例拆解 Coordinator/Swarm 多智能体边界"
  - title: "深入 Coding Agent Runtime 架构原理：前缀缓存边界、有损记忆压缩与并发安全工具管线"
    path: "posts/2026-12-20-coding-agent-runtime-architecture-principles.md"
    note: "对照 Codex、QwenPaw 与 Orion 的上下文压缩与安全执行边界"
  - title: "多 Agent 协同工程实践：从零构建独立 Raft 的协作复盘"
    path: "posts/2026-10-24-raft-standalone-multi-agent-engineering.md"
    note: "多 Agent 编排中的任务拆分、状态收敛与工程边界实践"
  - title: "Code Review 与 Agentic Engineering"
    path: "posts/2026-10-24-code-review-and-agentic-engineering.md"
    note: "独立评审机制如何制约生成式工作流的幻觉与漂移"
  - title: "Codex Agent Runtime 源码剖析"
    path: "posts/2026-08-22-codex-agent-runtime-source-notes.md"
    note: "Agent 循环、工具审批与运行时状态机设计拆解"
releases:
  - version: "2026-12 · 接入 Norma v1 跨语言契约与 Worktree 缓存对齐"
    date: "2026-12-19"
    commit: "736d27b"
    summary: "在 agent-os 中落地基于 Zod v4 的 Norma v1 跨语言契约校验层，并统一共享工作树缓存配置"
    changes:
      - "新增 packages/agent-os/src/norma-contracts.ts 与单元测试，用 Zod v4 Schema 解析与校验 Norma v1 跨语言数据契约（736d27b）"
      - "接入 orca.yaml 共享工作树缓存脚本，加快多分支并行开发初始化（ee62860、3adf79d）"
  - version: "v0.2 · 核心引擎提速与形式化校验"
    date: "2026-12-08"
    commit: "fe85a80"
    summary: "精简内核代码、加速执行引擎，并引入属性测试（PBT）与状态机不变量校验"
    changes:
      - "重构核心研究引擎以降低调度开销并收缩冗余代码体积（fe85a80）"
      - "补充属性测试（PBT）与状态机不变量验证，强化离线确定性测试覆盖"
  - version: "2026-12 · 论文与公司研究 Studio、自适应循环"
    date: "2026-12-06"
    commit: "286a56d"
    summary: "上线专题研究 Studio、Profile 记忆与自适应研究收敛循环"
    changes:
      - "新增 Paper Studio 与 Company Studio 研究工作流模板及评审就绪检查（e0acede、286a56d）"
      - "引入 Profile 记忆、自适应研究循环、更自然的写作规范与代理直连回退机制（47527dd）"
  - version: "2026-12 · A2A v1.0、PDF/KaTeX 导出与评测套件"
    date: "2026-12-03"
    commit: "e79d98f"
    summary: "补齐协议互操作、结构化 Trace、离线公式 PDF 导出与多维度评测 CLI"
    changes:
      - "新增结构化 trace.jsonl 与 /api/goals/:id/trace 接口，修复并发空闲暂停竞态（e79d98f）"
      - "支持带离线 KaTeX 数学公式渲染的 Markdown → PDF 最终报告导出（56b6c10、63097dd）"
      - "支持同 Runtime 多实例并行 Worker（64bc43d）以及 A2A v1.0 Agent Card、JSON-RPC 2.0、幂等发送与 SSE 流式响应（acf6f32）"
      - "集成 RACE、FACT、ResearchRubrics 与盲评对比离线评测命令行工具（5b851f8）"
  - version: "2026-12 · 弹性监控、Token 遥测与故障切换"
    date: "2026-12-02"
    commit: "658e4fd"
    summary: "增强长周期多 Agent 运行稳定性与可观测性"
    changes:
      - "实现 Supervisor Lead 故障切换、冷却退避、收敛守护与多 Agent 健康监控面板（658e4fd、1075eec、220eb5d）"
      - "新增环境预检、在线健康探针、抓取熔断器、异常 Worker 隔离与 Turn 级 Token 消耗拆解（a25305c、d370725）"
---

## 产品定位

市面上的单轮「Deep Research」工具通常把检索、推理和写作封装在一个黑盒里：报告一旦写偏，很难追查哪条结论来自哪份原始页面，也无法让多个不同视角的 Agent 分工核对、在中断后安全续跑。

**Orion** 是一套自托管的多 Agent 深度研究工作台。它把研究过程建模成可持久化的工程状态机：目标拆成带依赖和租约的任务看板，每次外部抓取和工作区读取都会生成带 `SHA-256` 校验的不可变证据收据，最终提案必须经过独立的 Peer Review 核验引用后才能通过，整个过程支持 WebSocket 实时观测、崩溃恢复与可复现离线评测。

## 核心功能与架构

Orion 以单进程 Node.js 22 服务同时承载 React 前端、REST API、WebSocket 事件重放与 Turn 作用域 MCP 端点（默认监听 `127.0.0.1:5173`），核心围绕三大子系统构建：

- **SQLite 持久化控制面（`packages/agent-os/src/research/`）**：通过严格迁移的表结构（`goals`、`agents`、`turns`、`tasks`、`messages`、`evidence`、`evidence_inspections`、`proposals`、`proposal_reviews`、`approvals`、`events`、`effects`、`audit`）保证单 Agent 并发互斥（`one_active_turn` 唯一索引）、任务租约过期回收、副作用幂等去重以及进程重启后的中断标记与续跑。
- **多 Agent 编排与协议互操作**：内建 Pi Runtime 并支持外部 CLI Worker 多实例并行协作；提供 Supervisor Lead 故障切换、冷却退避、抓取熔断、异常 Worker 隔离与实时健康监控面板；对外支持 **A2A v1.0**（Agent Card / JSON-RPC 2.0 / SSE）与 Turn 级 MCP 接入。
- **研究 Studio、报告交付与评测**：提供面向论文精读与公司研究的专用 Studio 规范、Profile 长期偏好记忆、中英术语首现标注、离线 KaTeX 渲染与 Markdown→PDF 导出；配套 `trace.jsonl` 全链路追踪以及 RACE / FACT / ResearchRubrics / 盲评对比评测 CLI，并支持 `ORION_OFFLINE_RESEARCH=1` 离线夹具验证。

## 当前实现程度与边界

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| 核心状态机与持久化 | 已实现并验证 | 完整支持目标生命周期、版本化任务看板、不可变 SHA-256 证据收据、独立评审、审批流与 `trace.jsonl` 追踪 |
| 协作弹性与交付能力 | 已实现 | 支持多实例并行 Worker、Supervisor 故障切换、论文/公司 Studio、离线 KaTeX/PDF 报告导出与独立构建分发（`docs/distribution.md`） |
| 质量与测试保障 | 离线自动化验证 | `npm run validate` 与 `make eval-offline` 覆盖 Biome/TypeScript 静态检查、PBT 属性测试与离线研究夹具；真实外部搜索与模型质量需配置对应 Provider 密钥 |
| 部署与安全边界 | 单机自托管（Apache-2.0） | 单写者 SQLite 状态目录；个人使用建议保持 loopback 监听，公网/非本机监听需显式配置认证与可信主机白名单，升级需发布到新目录而非原地覆盖 |
{.project-status}
