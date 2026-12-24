# Frontmatter, Taxonomy & Linking Contract

## 1. Standard YAML Frontmatter

```yaml
---
title: "实测｜核心主题：单一切入点（严格 5 选 1：实测/源码/论文/架构/工程｜，总长 ≤ 36 字）"
slug: "english-kebab-case-url-slug"
date: 2026-12-20T10:00:00+08:00
lastmod: 2026-12-20T10:00:00+08:00
categories:
  - AI Infra
tags:
  - LLM Serving
  - PagedAttention
  - RLVR
description: "1–2 句面向搜索引擎与 RSS 的精炼摘要（包含核心对象、实测/方法与结论，不写元叙事）。"
draft: false
toc: true
math: true
---
```

### Field Rules
- **`title`** (required): For 2026+ technical posts, use `体裁｜核心主题：单一切入点` with exact 2-char prefix (`实测｜` / `源码｜` / `论文｜` / `架构｜` / `工程｜`) and total length `<= 36` chars (`RULES.md §4`); essays/travel keep natural titles.
- **`slug`** (required for all new posts): Lowercase ASCII kebab-case (`a-z0-9-`), 3–9 words. Never leave `slug` unset on Chinese titles (prevents percent-encoded URLs).
- **`description`** (required): Used strictly in `<meta name="description">`; never repeat prompt/style meta-commentary ("以第一性原理拆解……").
- **`math`**: Set `true` if and only if the post contains TeX (`\(...\)`, `$$...$$`, `\[...\]`).
- **`series`**: Optional; use when publishing a planned multi-part series (3+ posts) so Hugo builds `/series/<name>/`.
- **`aliases`**: Mandatory whenever renaming a published post's `slug` or consolidating a legacy category, to guarantee zero 404s.

---

## 2. Canonical Categories (Target 8 Pillars)

Choose **1 primary category** (at most **2** for genuine cross-domain bridges such as `AI Infra` + `数据库` or `AI Infra` + `具身智能`):

| Canonical Category | Scope | Deprecated Synonyms (Do NOT Use in New Posts) |
| :--- | :--- | :--- |
| `AI Infra` | LLM Serving, Training/RLVR, GPU Kernels, Agent Runtime, AI Data Infra | `AI 基础设施`, `AI 系统`, `AI Engineering`, `大模型推理`, `异构计算` |
| `具身智能` | Dual-System VLA, Embodied Data Infra, Sim2Real, Real-Time Robot Control | — |
| `数据库` | Query Optimizer, Execution Engine, Storage/LSM, Lakehouse, IVM/MV | `Database`, `Database Engineering`, `大数据` (use as tag if needed) |
| `分布式系统` | Consensus, Shuffle, Scheduling, Ray/Daft, Cloud-Native Control Plane | `系统架构`, `系统`, `Systems` |
| `操作系统与内核` | Linux Kernel, eBPF, `sched_ext`, DPDK, Sandbox, Go/C++ Runtime | `操作系统`, `系统工程`, `C++`, `Programming Languages` |
| `工程实践` | Debugging War Stories, Local Tooling, Code Review, Benchmarks, Handbooks | `Engineering Practice`, `软件工程`, `技术分享-summary` |
| `行旅与随笔` | Travelogues, Aesthetics, Reading & Life Reflections | `行旅`, `随笔`, `历史`, `荒唐世界-book`, `雕刻时光-flim` |
| `归档与回顾` | Annual Retrospectives & Early Notes (2013–2015) | `自我总结-summary`, `极客生活-Geek` |

---

## 3. Tag Discipline (3–6 Tags per Post)

- Reuse existing high-signal canonical tags before inventing new ones.
- **Avoid** single-use narrative tags (e.g., `"从零实现"`, `"实测复盘"`, `"2026趋势"`).
- **Recommended canonical tag families**:
  - **AI Infra**: `LLM Serving`, `RLVR`, `GRPO`, `KV Cache`, `PagedAttention`, `GPU Kernel`, `Triton`, `Metal`, `Speculative Decoding`, `System-1`, `Agent Runtime`, `Multimodal Data`, `Semantic Operators`
  - **Embodied AI**: `VLA`, `Action Chunking`, `Flow Matching`, `Embodied Data`, `LeRobot`, `Sim2Real`, `MuJoCo`, `Isaac Lab`, `ROS 2`, `Edge Inference`, `Real-Time Control`, `World Model`
  - **Databases & Systems**: `查询优化器`, `向量化执行`, `存储引擎`, `增量计算`, `物化视图`, `StarRocks`, `Apache Calcite`, `Velox`, `DuckDB`, `Linux`, `eBPF`, `Ray`, `Daft`, `Shuffle`

---

## 4. Diagram Naming & Cross-Linking

- **Diagram file path**: `static/images/diagrams/<domain>-<topic>.svg`
  - `<domain>` prefix: `ai-` (AI Infra/LLM), `emb-` (Embodied AI), `db-` (Databases/Lakehouse), `sys-` (OS/Distributed/Hardware), `app-` (Tools/Apps), `essay-` (Non-technical).
- **Interactive HTML companion**: `static/diagrams/<same-stem>.html` (auto-discovered by `layouts/_partials/diagram-views.html` and surfaced in both `/atlas/` and the in-post lightbox viewer).
- **Data charts**: `static/images/diagrams/<domain>-<topic>-chart.svg` (or `.png` at 200 DPI if rasterized heatmap/density plot; SVG preferred so `/atlas/` indexes it cleanly).
- **Project linkage**: When a post is backed by `xlab`, `vela`, `optd`, `orion`, or `lentica`, add an entry to `related_posts` in `content/projects/<project>.md` so `layouts/page.html` automatically renders the bottom `相关项目` banner.
