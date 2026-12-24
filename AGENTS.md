# Blog Writing & Production Guidelines

> **Mandatory Repository Security & Commit Identity Policy**: Always read and strictly enforce [RULES.md](RULES.md) before any Git commit, amend, history rewrite, or push. Nothing in this file or any skill may weaken `RULES.md`.

---

## 1. Core Philosophy: First Principles, Real Evidence & Authentic Voice

Technical articles on this blog (*Vipassana* — "seeing things clearly") are written for curious systems engineers who want to understand *why* a system, algorithm, hardware boundary, or failure mode behaves the way it does — not to read a defensive audit report, a directory listing, or a paraphrased paper summary.

1. **Reason from First Principles (从第一性原理出发)**
   - Before introducing class names, paper acronyms, or module trees, state the fundamental tension in plain language.
   - Ask: *If we built this in the simplest, most naive way, what physical or mathematical wall would break first?* Anchor the argument in real constraints: memory/network hierarchy, launch tax, bandwidth vs. FLOPS roofline, control-loop latency & jitter, combinatorial search explosion, concurrent state ownership, or semantic edge cases (`NULL`, skew, numerical drift, partial failure).
   - Let the architecture, data structure, or algorithm emerge as the inevitable answer to that constraint.

2. **Evidence Hierarchy (四级证据金字塔)**
   Prefer higher tiers whenever possible; never disguise a Level 4 summary as Level 1 experience:
   - **L1 · First-Hand Empirical Proof (最高优先级)**: Reproducible experiments, cross-hardware benchmarks (e.g., Apple Silicon MPS vs. CUDA), kernel/profiler counters, or real debugging traces backed by a public lab (`xlab`, `vela`, `optd`, `orion`, `lentica`).
   - **L2 · Pinned Source-Code Trace**: End-to-end execution/state trace anchored to exact file paths, short commit prefixes (7–8 hex chars, e.g., `` `57019a1` ``), and minimal illustrative code excerpts.
   - **L3 · Controlled Cross-System Comparison**: Side-by-side trade-off analysis across 2–4 systems under a shared constraint ("no silver bullet, only trade-offs under explicit workload/hardware boundaries").
   - **L4 · Unified-Model Research Synthesis**: Only publish literature surveys when organized around a unified physical, cost, or correctness model — never as a chronological conference reading log or news digest.

3. **Concrete Before Abstract, Grounding & Authentic Human Voice (`RULES.md §4`)**
   - Follow [RULES.md §4](RULES.md) and `.agents/skills/blog-humanize/SKILL.md`: **ground every non-prerequisite concept in plain language or a concrete example before leaning on it** (walk through a 5-row join, a Tuesday/Thursday recall bug, or a single missed control frame before naming the class or formula).
   - Write like a calm, thoughtful engineer talking at a whiteboard — not a compressed spec sheet or PPT executive summary. Avoid formulaic "3 walls / 3 pain points" numbered openers, keep em-dashes (`——`, `≤ 3` per 1,000 chars) and bolding sparing, drop dramatic hype words (`暴涨`、`断崖`、`瞬间`、`一针见血`、`彻底`、`天壤之别`、`震撼`), and connect every paragraph naturally to the previous one.
   - Use natural first-person `我` for personal experiments and wrong initial guesses instead of detached `本文 / 我们`. Never prepend stiff one-line thesis summaries under every `###`, never leave raw template labels (`主张：/ 机制：/ 适用：/ 不适用：`), and avoid stock clichés (`不可否认`、`值得注意的是`、`双刃剑`、`注入新动能`、`真正重要的不是……而是……`、`本质上是一种……`、`总而言之`).

4. **Technical Rigor Without Disclaimer Spam**
   - Do not append defensive caveats (`这不代表……`、`不能据此推出……`、`更不能推广到……`) after every claim; instead explain the **concrete mechanism of cost or failure**.
   - **Baseline at the end, short commit prefixes only**: Never block the opening hook with version tables, cutoff timestamps, or `源码基线说明` / `环境说明` callouts — place environment, commit baselines (7–8 hex chars), and one-line reproduction commands concisely at the **end** of the article.

---

## 2. Genre & Domain Patterns (Including AI Infra & Embodied AI)

Adapt structure to the article's core question rather than forcing a single template:

- **AI Infra / LLM Systems (推理、后训练与算子内核)**
  Lead with a concrete hardware/numerical anomaly or physical budget (HBM bandwidth, launch tax, KV fragmentation, Train-Infer precision mismatch, Rollout vs. Trainer bottleneck). Always state hardware specs, precision (`FP32`/`BF16`/`FP16`/`FP8`), batch/context shape, and explicitly map **single-node lab insights vs. cluster-scale production gaps**.
- **Embodied AI / Robotics Systems (具身智能与具身系统)**
  Approach from systems, data, and control first principles rather than model-hype recaps: **dual-system frequency decoupling** (slow VLM System-2 vs. fast Action Expert System-1), **sensor-to-actuator latency & jitter budgets**, **multimodal episode Data Infra** (video GOP seek I/O, time synchronization, Lance/LeRobot/MCAP pipelines), **edge VLA inference determinism**, and **GPU-parallel physics simulation & Sim2Real controlled ablations**.
- **Source & Architecture Analysis (源码与架构剖析)**
  Trace one end-to-end lifecycle across process/memory/network boundaries; show *who owns which state* and *where failure recovery lines are drawn*.
- **Engineering Practice & Troubleshooting (工程实践与排障复盘)**
  Follow the real investigative chain: Concrete Symptom → Initial Hypothesis (and why it failed) → Controlled Isolation Experiment → Root Cause & Fix → Remaining Open Risks. Never fabricate measurements or detours.
- **Travel Writing & Personal Essays (游记与随笔)**
  Let concrete memories, sensory observations, and historical context carry the narrative in the author's natural voice. Never impose engineering templates or forced morals.

---

## 3. Hugo, Math, Taxonomy & Visual Standards

- **Frontmatter, Draft Lifecycle & URL Hygiene**:
  - **2-Tier Draft Workflow**: Keep unpolished local notes, WIP drafts with TODOs, and raw research dumps strictly inside gitignored `_drafts/` (`_drafts/wip/` and `_drafts/archive/`). Only promote sanitized, `blog_lint.py`-clean drafts into `content/posts/` (with Hugo native `draft: true` for pre-publish review, flipping to `draft: false` to publish). Never maintain a separate tracked `drafts/` directory.
  - Every new post **must** define an ASCII kebab-case `slug` (avoid percent-encoded Chinese URLs), an accurate `description` (for `<head>` SEO only — never echo meta-commentary in the opening prose), `toc: true` (for technical posts), and `math: true` whenever TeX math is present.
  - **Canonical Categories (keep taxonomy tight — target 8 core pillars)**: Prefer `AI Infra`, `具身智能`, `数据库`, `分布式系统`, `操作系统与内核`, `工程实践`, `行旅与随笔`, `归档与回顾`. Do **not** mint synonym categories (e.g., `AI 基础设施`, `AI 系统`, `Database`, `Systems`). Never change existing published URLs without preserving `aliases`.
  - **Tags**: 3–6 reusable canonical tags per post; avoid one-off hyper-specific tags.
  - **Titles**: For 2026+ technical posts, follow the unified directory paradigm **`<体裁>｜<核心主题>：<单一切入点>`** (strict 5-genre prefix: `实测｜` / `源码｜` / `论文｜` / `架构｜` / `工程｜`, total length `<= 36` chars, no `【...】` brackets; essays/travel keep natural titles). Keep headings concise (typically 5–9 `##` sections, avoiding 35+ micro-headings).
- **MathJax & Goldmark Strict Contract**:
  - `hugo.toml` and `layouts/_partials/math.html` **only** enable inline `\(...\)` and display `$$...$$` / `\[...\]`.
  - **NEVER write single-dollar `$...$` inline math** — Goldmark does not pass it through (corrupting `_` into `<em>`) and MathJax does not render it.
- **Visual Diagrams & Quantitative Data Charts**:
  - **No ASCII box-drawing diagrams** in published technical posts.
  - **All article SVGs** must live under `static/images/diagrams/<domain>-<slug>.svg` so `/atlas/` indexes them automatically. Flagship interactive HTML views live under `static/diagrams/<same-stem>.html` (auto-linked by `layouts/_partials/diagram-views.html`).
  - **Choose the right visual tool** (see `.agents/skills/blog-viz/SKILL.md`):
    - **Archify v3.2** (`archify` skill) → interactive architecture, sequence, dataflow, lifecycle, waterfall HTML + light-theme SVG export.
    - **D2 / Graphviz `dot`** (`report-viz` skill) → crisp static system diagrams, DAGs, query plans, state machines (`resvg --zoom 2 --font-family "Noto Sans SC"` for raster inspection).
    - **`matplotlib` / `seaborn`** (`report-viz` skill) → **real quantitative benchmark charts** (Roofline, latency-throughput Pareto, P99 tail distributions, RLVR/Sim2Real curves) whenever an empirical post presents multi-point measured series.
    - **`image-generator` subagent** → optional editorial illustrations for essays/travel or conceptual embodied scenes (never for architecture diagrams or data charts).
- **Terminology**: On first appearance of a specialized concept where English aids precision, include it naturally in parentheses — e.g., `写时复制（Copy-on-Write, COW）`. Keep code identifiers verbatim.

---

## 4. Project Skills & Mandatory Pre-Publish Quality Gate

This workspace provides four modular skills under `.agents/skills/` that orchestrate local machine tools (`qmd`, `zoekt`, `ast-grep`, `hyperfine`, `archify`, `report-viz`, `ce-doc-review`, `roborev`, `hugo`) and user-level writing skills (`writing-beats`, `writing-shape`, `writing-fragments`, `writing-guidelines`):

- [blog-author](.agents/skills/blog-author/SKILL.md): End-to-end article research, first-principles drafting, visual production, and pre-publish validation.
- [blog-humanize](.agents/skills/blog-humanize/SKILL.md): Five-pass humanization, concept grounding, causal stitching, and AI-tell purge enforcing `RULES.md §4`.
- [blog-review](.agents/skills/blog-review/SKILL.md): Four-lens adversarial review (technical accuracy, readability/voice, visual/chart audit, Hugo & security gate).
- [blog-viz](.agents/skills/blog-viz/SKILL.md): Diagram and quantitative benchmark chart routing, theme palette, `/atlas/` wiring, and visual self-critique SOP.

Before finishing any article creation or revision (and before any user-authorized commit), run:

```bash
python3 scripts/blog_lint.py --post <path/to/post.md>
TMP_SITE=$(mktemp -d)
hugo --minify --destination "$TMP_SITE"
python3 scripts/blog_lint.py --site "$TMP_SITE"
rm -rf "$TMP_SITE"
```

Verify zero `[ERROR]` findings (broken math, missing assets, broken internal links, or `RULES.md` §2 safety triggers) and inspect rendered HTML / visuals before reporting completion.
