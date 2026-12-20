---
title: "Xlab"
weight: 10
date: 2026-12-12
lastmod: 2026-12-20
description: "个人多语言系统编程、数据库内核、AI 推理训练与具身智能 VLA 机制实验总库。"
topic: "系统实验"
question: "多个线程同时计数，时间花在了哪里？"
positioning: "系统、数据库、AI Infra 与具身智能的多语言实验库"
feature: "用可复现的小实验验证并发、存储、模型推理与具身控制机制。"
tagline: "个人多语言系统、数据库、AI Infra 与具身智能机制实验总库——用可复现的最小闭环验证论文、内核原理与工程猜想。"
category: "系统与 AI 机制实验总库"
repo: "https://github.com/LiShuMing/xlab"
license: "个人研究与实验仓库"
stack:
  - Rust
  - Go
  - Python
  - TypeScript
  - C/C++
  - OCaml
  - Lean 4
highlights:
  - "覆盖内核/并发（eBPF、RCU、并行计数、K8s 控制面）、存储/数据库（SlateDB、IVM、TinyKV、优化器）、AI Infra（Mini-vLLM、GPU Kernel、RLVR、llm-bench）与具身智能（vla-lab）"
  - "统一 8 语言 Mini-WAL MVCC KV 与 Rosetta LRU 对照实验，配合双主题 labs/DASHBOARD.html 持续沉淀可复现基准与源码剖析"
  - "充当个人产品孵化底座：成熟后的独立产品持续迁出至 Vela、Orion、Norma 等专用仓库"
related_posts:
  - title: "两代 VLA 架构拆解与真机消融：从 OpenVLA 256-bin 离散自回归到 LeRobot Diffusion Action Chunking"
    path: "posts/2026-12-20-vla-architecture-openvla-to-lerobot-diffusion-action-chunking.md"
    note: "对应 labs/vla-lab 的 OpenVLA 源码剖析、Apple M4 Pro 16 组 Diffusion Action Chunking 消融与 500Hz 力控黑匣子实验"
  - title: "多个线程同时计数与窃取任务，时间到底花在了哪里？48 核 Xeon 多核物理墙实测"
    path: "posts/2026-12-20-multicore-counting-and-work-stealing-walls.md"
    note: "对应 labs/counting 96T 计数器与 membarrier(2)、labs/runtime/pool 无锁 Chase-Lev 线程池及 kernel-lens 实测"
  - title: "从零手写迷你 Kubernetes 控制面：MVCC Watch、零分配 Workqueue、期望门控与 LLM 集群路由实测"
    path: "posts/2026-12-20-mini-k8s-control-plane-and-llm-routing.md"
    note: "对应 labs/k8s-lab 纯 Go 零依赖控制面、-race 竞态修复、ReplicaSet 收敛与 LLM 前缀/PD 分离路由仿真"
  - title: "把 Volcano 改造成真 Cascades：结构化 Memo 去重、可采纳下界剪枝与一次隐藏的 FilterPushDown 失效复盘"
    path: "posts/2026-12-20-volcano-to-cascades-memo-and-pruning-lab.md"
    note: "对应 labs/query-optimizer 的 Group-ID Memo、非破坏性物理绑定修复、下界剪枝与精确 DP 对拍"
  - title: "从 Mini-vLLM 到真实 Qwen3 GRPO 闭环：推理引擎、RLVR 融合与底层机制的三道物理边界"
    path: "posts/2026-12-14-llm-system-serving-rlvr-and-kernel-boundaries.md"
    note: "对应 labs/llm-system 的四层融合实验（engine / training / bridge / mechanisms）与 Apple M4 Pro 真机实测"
  - title: "NanoJev 并行 System-1 决策模型剖析：零解码架构、Apple Silicon 实机验证与 System-2 范式对照"
    path: "posts/2026-12-14-nanojev-system1-parallel-decision-model-architecture-and-system2-comparison.md"
    note: "对应 labs/nanojev 的 Apple Silicon MPS 适配、Maze/Snake 闭环实测与 labs/llm-system 双轨对照"
  - title: "OLAP 引擎里的 Hash Table：规模拐点、冲突演化、Rehash 消除与算子分化"
    path: "posts/2026-11-19-olap-hash-table-design-and-tuning.md"
    note: "结合 labs/hashmap 16-way SSE2 SwissMap 与 labs/lowlevel/simd AVX2 vs AVX-512 降频受控实测"
  - title: "从两个增量实验到云数仓内核：DBSP、TVR 与 Dynamic Table 的实现原理与演进图谱"
    path: "posts/2026-11-22-incremental-computation-principles-and-engines.md"
    note: "包含 labs/ivm/rust 零依赖 TimeSeries O(|δ| log N) 与 Spine 二项堆增量连接实测"
  - title: "从 Ray 到 Daft：AI 原生多模态数据引擎的架构演进，以及与 Spark、StarRocks 的深层分水岭"
    path: "posts/2026-11-20-ray-to-daft-multimodal-engine-evolution.md"
    note: "包含 labs/daft 24 组跨语言 UDF 批大小/状态实测与 labs/raylab Exp-12 Plasma 落盘回读数据"
  - title: "可验证推理实验：SFT、GRPO 与 RLVR 演进"
    path: "posts/2026-11-13-verifiable-reasoning-lab-sft-grpo-and-rlvr-evolution.md"
    note: "对应 labs/llm-system/training（原 labs/reasoning-lab）中的本机 LoRA、SFT 与程序奖励 GRPO 实验"
  - title: "Linux 内核性能原语：从 rseq 到 sched_ext"
    path: "posts/2026-11-21-linux-kernel-performance-primitives-rseq-to-sched-ext.md"
    note: "对应 labs/ebpf 与 labs/linux 中的内核调度与并发机制实验"
  - title: "侵入式 C++ 缓存与 LLM KVCache 演进"
    path: "posts/2026-11-18-intrusive-cpp-cache-and-llm-kvcache-evolution.md"
    note: "对应 labs/cache 42 组策略轨迹实测与 labs/llm-system/engine（原 labs/infer-engine）Paged KV 实验"
  - title: "Ray 对象生命周期源码剖析"
    path: "posts/2026-11-10-ray-object-as-currency-source-notes.md"
    note: "对应 labs/raylab 任务调度与分布式对象流转实验"
releases:
  - version: "2026-12 · 具身智能 vla-lab（LeRobot / OpenVLA / MuJoCo 力控）与双主题 DASHBOARD"
    date: "2026-12-20"
    commit: "0bcbbcb"
    summary: "落地具身智能 VLA 双线研究实验台，并升级 lab-viewer 双主题报告与跟踪式 DASHBOARD.html"
    changes:
      - "在 labs/vla-lab 新增 lerobot-study（PushT Keypoints Diffusion EMA 训练与 16 组 DDPM/DDIM + Action Chunking 消融）与 openvla-study（6 专题零下载离线剖析：256-bin 动作分词、双视觉融合、OXE RLDS、FSDP、LoRA 与 OFT/FAST 演进）（0bcbbcb）"
      - "完善原生 MuJoCo 500Hz 六维接触力黑匣子录制（Parquet + MP4 异常切片检索）与位控 vs 恒力导纳闭环双臂对拍脚本（86c79cc）"
      - "重构 labs/lab-viewer（doc_render/theme 模块化、Open-Design 双主题与 ClickBench 视觉范式、吸顶左侧 TOC），发布跟踪式 labs/DASHBOARD.html 并移除旧 DASHBOARD.md（adfe906、77769fa、2695072）"
  - version: "2026-12 · 8 语言 Mini-WAL MVCC KV、llm-bench 与 Norma 治理收敛"
    date: "2026-12-19"
    commit: "3c52e7b"
    summary: "补齐跨 8 语言系统工程对照实验、LLM 边界评测套件、Wave 2 旗舰基准，并直接对齐 Norma 基础设施"
    changes:
      - "在 langs/ 新增零依赖 Java 21 惯用法、8 语言统一的 Mini-WAL MVCC KV 作业、Rosetta LRU 缓存与统一工具链体检/安装器（a8f6eac、7603e17、13ffbdd）"
      - "新增 labs/llm-bench（Markdown 基准目录、Model × Profile 矩阵、3 阶段边界压测与逐请求 HTTP/SSE 链路追踪）（bfa3906、c2ec6ff）"
      - "完成 Wave 2 基准与旗舰实验室升级（hashmap、runtime/pool、k8s-lab、query-optimizer、cache、tinykv），引入 Tier 契约与 AST 分层守卫，并移除双轨回退直接依赖 Norma（3c52e7b、14f88a5、c004100、e5a3127）"
  - version: "2026-12 · 并行计数、sklearn/llama.cpp 与 eBPF 交互式学习"
    date: "2026-12-12"
    commit: "b217ed7"
    summary: "扩充并行计数基准、eBPF 交互式 CLI 以及机器学习与本地推理实验"
    changes:
      - "完善 perfbook 第 5 章并行计数实验（labs/counting）基准测试与伪共享对照实现（b217ed7、31a905e）"
      - "新增 labs/sklearn、labs/llama-cpp 专题实验与 llama.cpp 数据库/增量计算视角笔记（002f865、ae812d8）"
      - "为 labs/ebpf 增加交互式学习 CLI、Make 目标与自动化测试（104f37a），并增强 reasoning-lab 迷宫课程与多解 SFT/GRPO（70fef42）"
  - version: "2026-11 · 增量 SQL 验证器与专题实验重构"
    date: "2026-11-29"
    commit: "f384e36"
    summary: "补齐 IVM SQL/Iceberg 验证器，将优化器研究与 TinyKV 整理为独立专题 Lab"
    changes:
      - "在 labs/ivm 中加入 SQL/Iceberg 增量验证器（f384e36），与 DBSP 流代数实现形成对照"
      - "将查询规划器、多数据库优化器源码扫描工具与 TinyKV 拆分为独立可维护实验目录（ffacdbc）"
      - "扩展 CUDA 训练与迷你推理引擎正确性测试（90e4da3）"
  - version: "2026-11 · SlateDB-OSS、eBPF 与 Mini-vLLM 专题落地"
    date: "2026-11-28"
    commit: "1a07af6"
    summary: "集中上线云原生存储、内核可观测性、GPU 算子与迷你推理引擎系列实验"
    changes:
      - "新增 labs/slatedb-oss（基于 OpenDAL 对象存储的 CAS Fencing 与存算分离 LSM 端到端验证）、labs/ebpf 与 TypeScript 基准面板 labs/lab-viewer（1a07af6）"
      - "落地 labs/infer-engine（Paged KV / Continuous Batching / Prefix Cache / 投机解码）、labs/gpu-kernel（Roofline / Triton / CUDA Graph）与 llm-observability（afb31cd）"
      - "发布缓存淘汰策略实验（FIFO/LRU/SLRU/W-TinyLFU/ARC）与 labs/raylab（9d9aefc）"
---

## 产品定位

读完一篇系统或数据库论文，很多关键取舍在纸面上看起来顺理成章，真正写代码跑一次基准或压测才会撞上缓存行伪共享、页表抖动、对象存储 CAS Fencing 边界或 KV Cache 碎片问题。

**Xlab** 是我的长期多语言机制实验总库与个人产品孵化场。凡是我想彻底弄懂的底层主题——从操作系统内核、分布式控制面、数据库存储与优化器，到 GPU Kernel、大模型推理与形式化证明——都会先在这里用最小可复现代码跑通实验；一旦某个方向成长为独立的长期产品，就会从 Xlab 迁出到自己的独立仓库（例如查询执行引擎迁往 **Vela**，Agent 工作台迁往 **Orion** 等）。

## 核心功能与架构

仓库按主题与语言清晰分层，当前以 **Python、Rust、Go、TypeScript** 为新实验主力语言，同时保留 C++ 历史参考以及 OCaml、Lean 4、Java 等专用实验目录，并由 `PROJECTS.md` 提供按任务检索的总路由索引：

- **系统、内核与云原生控制面**：
  - `labs/k8s-lab/`（纯 Go 零第三方依赖的迷你 Kubernetes 控制面：MVCC Store、APIServer、Informer、Workqueue、ReplicaSet 控制器与 Kubelet 模拟，强制 `-race` 验证）。
  - `labs/ebpf/` & `labs/linux/`（libbpf CO-RE、RingBuffer、XDP、`sched_ext` 调度器、缺页与 RCU 宽限期实验）。
  - `labs/counting/`、`labs/cache/`、`labs/mac-lens/`（并行计数与伪共享、经典与现代缓存淘汰策略、Rust 编写的 Apple Silicon 推理可观测 TUI）。
- **数据库与存储内核**：
  - `labs/slatedb-oss/`（Rust + OpenDAL 验证存算分离 LSM 的 `PutMode::Create` CAS、Writer Fencing、无状态 Reader 与 Checkpoints）。
  - `labs/ivm/`（DBSP 流代数与 SQL/Iceberg 增量验证器）、`labs/tinykv/`、`labs/query-optimizer/` 以及多数据库优化器源码分析工具。
- **AI 推理、训练、具身智能与形式化验证**：
  - `labs/llm-system/`（一体化四层实验台：`engine/` 迷你 vLLM 含 Metal MSL/Triton PagedAttention、动态投机解码与 Sparse MoE；`training/` 本机 Qwen3 LoRA/SFT/GRPO 程序奖励闭环；`bridge/` 零拷贝接通真实 Qwen3 GRPO 组采样；`mechanisms/` FlashAttention-2、Ring/Striped Attention 与 Selective SSM 对拍）、`labs/llm-bench/`（Model × Profile 评测矩阵与 HTTP/SSE 计时追踪）、`labs/gpu-kernel/`（Roofline、Triton 融合算子与 CUDA Graph）与 `labs/raylab/`。
  - `labs/vla-lab/`（具身智能双线实验台：LeRobot v0.7.2 Diffusion/Action Chunking 16 组消融与 Zenoh C/S 仿真、OpenVLA 6 专题零下载离线剖析，以及原生 MuJoCo 500Hz 六维力控黑匣子与导纳对拍）。
  - `labs/lab-viewer/` 与 `labs/DASHBOARD.html`（双主题工程报告与基准可视化总览）、`langs/`（8 语言统一 Mini-WAL MVCC KV 与 Rosetta LRU 对照）、`ocaml/` 与 `lean4/`（常量折叠的机器检验证明）。

## 当前实现程度与边界

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| 专题实验覆盖 | 持续扩充中 | 涵盖系统/内核、云原生、数据库/存储、AI 推理训练与形式化证明数十个独立专题，配套 `PROJECTS.md` 任务路由表 |
| 构建与 CI 守卫 | 按模块独立维护 | 不设全库统一构建；通过 Native CI（便携 C++/Rust）、Core Quality（Go `-race`、IVM、ASAN/UBSAN 等）和 Repository Checks 分层校验 |
| 跨平台与硬件前提 | 视专题而定 | 部分实验依赖 Linux 内核特性（eBPF/io_uring）、macOS Apple Silicon（`mac-lens`）或独立 GPU/对象存储配置；各专题的运行条件与验证记录以各自 README 为准 |
| 与独立产品的关系 | 孵化与验证底座 | 长期演进的应用与数据库产品迁至独立仓库维护，Xlab 聚焦高密度、低耦合的机制验证与可复现基准 |
{.project-status}
