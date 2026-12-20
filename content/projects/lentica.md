---
title: "Lentica"
weight: 50
date: 2026-11-29
lastmod: 2026-12-19
description: "本地优先的多模态个人照片与文档检索产品，结合 CLIP/BGE 混合 RRF 检索、本地 Qwen-VL 语义提取与可观测 SQLite 任务队列。"
topic: "本地检索"
question: "记不清文件名，怎么在本机找回照片和文档？"
positioning: "本地优先的照片与文档搜索工具"
feature: "用自然语言查找私人素材，从搜索结果回到原文件。"
tagline: "本地优先的多模态照片与文档检索工作台（lens + semantic），在自己的机器上检索私人素材并保留清晰引用链。"
category: "个人知识与多模态检索产品"
repo: "https://github.com/LiShuMing/lentica"
license: "AGPL-3.0-only"
stack:
  - Python
  - FastAPI
  - React
  - TypeScript
  - SQLite
  - Norma
  - CLIP / BGE
  - Qwen-VL / vLLM
highlights:
  - "照片侧 CLIP 视觉向量 + BGE 文本/上下文向量 + 文档侧本地 TF-IDF，通过加权 RRF 统一融合检索"
  - "通过本机独立 vLLM 服务调用 Qwen-VL 提取语义上下文，显式区分可见事实与模型推断"
  - "只读摄取源目录、SQLite 可观测后台任务队列（租约回收/重试冷却）与完整 React 管理界面"
related_posts:
  - title: "Personal Knowledge Lab：本地多模态 Context 索引系统搭建"
    path: "posts/2026-08-22-personal-knowledge-lab-local-multimodal-rag.md"
    note: "Lentica 的前身架构演进、本地多模态管线与硬件约束复盘"
  - title: "对象表与 BlobRef：大模型时代的多模态数据管理"
    path: "posts/2026-11-22-object-table-and-blobref-in-llm-era.md"
    note: "非结构化图像/文档索引中元数据、引用与原始字节分离的设计思考"
releases:
  - version: "2026-12 · 全面迁入 Norma 基础库（SQLite / RRF 融合 / 评估指标 / 原子写入）"
    date: "2026-12-19"
    commit: "1ae7a7b"
    summary: "将本地 SQLite 配置、代际向量、加权 RRF 融合、离线 IR 评估与原子写入统一收口至 Norma，清除重复包装层"
    changes:
      - "移除本地 fusion.py 包装层，直接调用 norma.retrieval.fuse_channels 执行多通道加权 RRF 混合检索（1ae7a7b）"
      - "将离线检索 IR 指标、分位数计算以及 Worker 文件哈希与原子写入全部委托给 norma（19c824a、a7a2fdc）"
      - "数据库层迁入 norma SQLite PRAGMA 配置与代际向量助手，并对齐 orca.yaml 共享工作树缓存（6e5c3a5、7942db9）"
  - version: "2026-11 · 统一检索 V2、PDF 预览与摄取可观测性"
    date: "2026-11-29"
    commit: "53a9ca1"
    summary: "补齐文件级文档候选、PDF 预览、EXIF 方向校正与队列韧性增强"
    changes:
      - "新增文件级文档候选聚合、PDF 在线预览与数据源精细选择（53a9ca1）"
      - "摄取管线新增 EXIF 方向校正、真实运行指标统计、重试冷却退避与摄取基准测试（950db00）"
      - "强化 Worker 队列参数校验、不可用人脸任务显式失败处理并完善运维手册（bf565e9）"
  - version: "2026-10 · 统一本地混合检索与基准框架"
    date: "2026-10-31"
    commit: "520715f"
    summary: "将照片检索与文档问答统一到混合 RRF 服务，并加入产品基准脚本"
    changes:
      - "落地 StagedSearch / HybridSearch 统一本地混合检索，避免直接相加不同向量空间的原始余弦分数（520715f）"
      - "新增产品级基准测试与工作区 Spec 治理规范（36508c8、1821a51）"
  - version: "v0.1.0 · 从 Personal Knowledge Lab 独立发布"
    date: "2026-10-28"
    commit: "196a868"
    summary: "将 Personal Knowledge Lab 抽离为独立可移植的本地多模态知识工作台 Lentica"
    changes:
      - "移除硬编码本机路径，全面切换为 LENTICA_* 环境变量配置与可选依赖组（models / heif / faces）"
      - "内置纯 CPU Smoke 模式与合成测试夹具，无 GPU 环境也可完整验证队列、文档检索与前端流程"
      - "确立只读源目录原则与 AGPL-3.0 开源协议，同仓库隔离承载媒体工作流、vLLM 配置与 GPU 学习实验"
---

## 产品定位

个人电脑里常年散落着数以万计的照片、PDF、笔记和 Word 文档：一方面不愿把私人相册与工作资料上传到云端黑盒，另一方面本地文件系统的文件名搜索又根本记不住「去年秋天在美术馆拍的那张构图」或「某份 PDF 里提到过的一段指标」。

**Lentica**（取自 *lens* 与 *semantic*）从早期的 Personal Knowledge Lab 独立演化而来，定位为**本地优先（Local-First）的单用户多模态检索应用**。它始终以只读方式扫描你指定的目录，绝不改动源文件；通过本机视觉大模型、双塔向量与可观测任务队列，把离线图片与文档变成可检索、可溯源、随时可暂停恢复的个人知识库。

## 核心功能与架构

Lentica 采用模块化单体架构（FastAPI API + SQLite 持久队列控制器 + 常驻子进程推理 Worker + 独立本机 vLLM 视觉服务 + React/TypeScript 前端）：

- **双通道摄取与事实分离**：
  - **文档侧**：只读解析 TXT / Markdown / PDF / DOCX，按 SHA-256 增量去重并切分页/片段存入 SQLite，支持本地 TF-IDF 检索、PDF 预览与片段级引用。
  - **照片侧**：生成缩略图并提取 EXIF / 时间 / GPS，由独立 localhost vLLM 托管的 **Qwen-VL** 在索引阶段提取语义上下文（查询时不重复调用大模型），再分别生成 **CLIP** 视觉向量与 **BGE** 文本向量；数据结构将 `observations`（可见事实）、`inferences`（模型推断）与 `metadata`（确定性/人工确认信息）严格拆分。
  - **可选人物聚类**：显式开启后支持基于 InsightFace 的增量质心聚类、人工命名与别名关联。
- **独立召回与加权 RRF 混合排序**：CLIP 查询仅对齐 CLIP 向量，BGE 查询仅对齐 BGE 向量，文档仅走本地 TF-IDF；底层的 SQLite PRAGMA、代际向量、离线 IR 评估、原子写入与跨通道加权 RRF 融合（`norma.retrieval.fuse_channels`）已统一收口至共享基础库 **[Norma]({{< relref "/projects/norma" >}})**，避免混加不可比的原始余弦分数与跨仓重复实现。
- **可观测持久化队列与前端工作台**：通过 SQLite 维护 `ProcessingTask / TaskPayload / ProcessingRun`，采用带 120 秒可续租约与唯一所有权令牌的认领机制，支持幂等去重、重试冷却与平滑排水；React 前端提供 **Chat / Library / Photos / People / Jobs / Models / Settings** 七个视图，可实时调节并发、查看 GPU 状态与任务耗时。

## 当前实现程度与边界

| 维度 | 当前状态 | 实际说明与边界 |
| --- | --- | --- |
| 文档与照片核心检索 | 已实现（单用户可用） | 支持只读文档解析、PDF 预览、CLIP/BGE + RRF 混合照片检索、EXIF 方向校正与可选人脸聚类；无 GPU 时可用 CPU Smoke 模式跑通全链路 |
| 后台队列与运维恢复 | 已实现 | 具备增量哈希、租约超时回收、重试冷却、平滑暂停与运维手册（`docs/operations.md`）；仅支持单 API/Controller 进程，非分布式或 exactly-once 队列 |
| 向量存储与排序演进 | 轻量原型阶段 | 当前向量存于 SQLite JSON 列并在 Python 侧计算相似度，适合个人规模库；**Qdrant 向量库、独立 OCR、Cross-Encoder 重排与 Context Packs 仍在路线图中** |
| 隐私与许可边界 | 本地优先（AGPL-3.0） | 仓库不分发私有照片、数据库、模型权重或凭证；部分第三方预训练权重（如 InsightFace）需遵循各自独立的模型许可条款 |
{.project-status}
