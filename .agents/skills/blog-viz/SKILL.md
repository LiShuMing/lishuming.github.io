---
name: blog-viz
description: >-
  Blog-specific diagram and quantitative benchmark chart production SOP for this
  Hugo site (theme aphasia). Routes between Archify v3.2, D2, Graphviz dot,
  matplotlib/seaborn (report-viz), and image-generator while enforcing /atlas/
  indexing, warm-paper light-theme harmony, and visual self-critique.
---

# Blog Visual & Chart Production (`blog-viz`)

Create diagrams and data charts tailored to this blog's warm-paper light theme (`aphasia`: warm ivory canvas, ink `#1f1f1f`, muted slate, crimson accent `#b42318`, deep blue/teal data palette) and its `/atlas/` + lightbox architecture.

## 1. Visual Tool Selection Matrix (Machine-Verified Toolchain)

Always pick the tool that matches the information structure (never draw a benchmark chart in Archify/D2, and never draw a system architecture in matplotlib):

| Content Need | Primary Tool / Skill | Output Paths in Repo | Validation Path |
| :--- | :--- | :--- | :--- |
| **Interactive Architecture / Sequence / Dataflow / Lifecycle / Waterfall** | `archify` skill (`node "$HOME/.agents/skills/archify/bin/archify.mjs"`) | Static SVG: `static/images/diagrams/<stem>.svg`<br>Interactive HTML: `static/diagrams/<stem>.html` | Archify `finalize --quality showcase` + `browser-check` (do **not** rasterize Archify SVGs with `resvg` — `resvg` ignores CSS `var(--...)` and `color-mix()`) |
| **Crisp Static Component / Layered Architecture** | `d2` + `resvg` (`report-viz` skill) | `static/images/diagrams/<stem>.svg` | `resvg --zoom 2 --font-family "Noto Sans SC"` → PNG → inspect via `read_file` |
| **DAGs, Query Plans, Compiler IR, State Machines** | Graphviz `dot` + `resvg` (`report-viz` skill) | `static/images/diagrams/<stem>.svg` | `dot -Tsvg` → `resvg --zoom 2 --font-family "Noto Sans SC"` → inspect via `read_file` |
| **Quantitative Benchmark / Roofline / Pareto / Latency / RLVR / Sim2Real Charts** | `matplotlib` + `seaborn` (`report-viz` skill) | `static/images/diagrams/<stem>.svg` (preferred for `/atlas/`) or high-DPI `.png` | Assert 0 font warnings → save `.svg` + preview `.png` (180 DPI) → inspect via `read_file` |
| **Editorial / Essay / Conceptual Robot Scene** | `image-generator` subagent | `static/images/<post-slug>-cover.png` | Inspect generated image via `read_file`; never use for technical diagrams or charts |

## 2. Repository Path & `/atlas/` Integration Contract

1. **Place every technical SVG in `static/images/diagrams/`**:
   - `layouts/atlas/section.html` automatically collects every `<img src="/images/diagrams/*.svg" alt="...">` across all posts.
   - Always write a meaningful, conclusion-oriented `alt` text — `/atlas/` uses `alt` verbatim as the `<figcaption>`!
2. **Pair flagship diagrams with interactive Archify HTML**:
   - Saving an interactive HTML at `static/diagrams/<same-stem>.html` (matching `static/images/diagrams/<same-stem>.svg`) causes `layouts/_partials/diagram-views.html` to automatically enable the `交互视图 ↗` button in both `/atlas/` and the in-article lightbox (`reader.html`).
3. **Keep `.archify/` working folders out of Git**:
   - `.gitignore` excludes `/.archify/`. Copy only finalized `.svg` and `.html` deliverables into `static/images/diagrams/` and `static/diagrams/`.

## 3. Quantitative Data Chart Standard (For AI Infra & Embodied AI Benchmarks)

Whenever an empirical post contains 4+ data points across batch sizes, sequence lengths, ablation thresholds, or multi-arm comparisons, add a clean **conclusion-first chart** using `matplotlib` + `seaborn`:

- **Title states the finding**, subtitle states exact hardware/dtype/sample scope (e.g., *"90s 等时间预算 GRPO：增大组大小 G=12 将死组率降 21.9pp 并推高 Pass@1"* / *"Apple M4 Pro BF16 · Qwen3-0.6B Countdown · n=40 dev"*).
- **Theme-aligned restrained palette**: Deep blue (`#1d4ed8`) / teal (`#0f766e`) for hero series, neutral slate (`#64748b`) for baseline, muted crimson (`#b42318`) strictly for regression / ceiling / threshold lines; transparent or `#faf9f5` light background matching the blog canvas.
- **Direct value labels**: Label bars and line endpoints directly when `<= 5` series; call `sns.despine()` and set `axes.unicode_minus = False` with verified CJK sans-serif font (`Noto Sans SC` / `Noto Sans CJK SC`).
- **Output as SVG** (with `svg.fonttype = 'none'` or verified paths) AND render a temporary PNG to inspect pixels via `read_file` before embedding.

## 4. Mandatory `Render -> Inspect -> Fix` Checklist

Before referencing any new or edited visual in Markdown:
- [ ] File exists at `static/images/diagrams/<stem>.svg` and is non-empty.
- [ ] Zero clipped titles, axis labels, legends, or box borders.
- [ ] Zero overlapping arrows, nodes, or CJK/Latin text collisions.
- [ ] Zero missing-glyph tofu boxes (`□`) and zero raw ASCII minus issues.
- [ ] Visual carries a real architectural relationship or measured delta that prose alone cannot convey as clearly.
- [ ] No orphan SVGs left unreferenced in `static/images/` when replacing an older diagram.
