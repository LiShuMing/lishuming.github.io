---
name: blog-author
description: >-
  End-to-end high-craft technical blog authoring workflow for this Hugo repository
  (AI Infra, LLM systems, Embodied AI, Databases, and Systems Engineering).
  Use when drafting a new post, expanding an xlab/project experiment into a flagship
  article, or substantially rewriting an existing post.
---

# Blog Author Workflow (`blog-author`)

Produce publication-grade, evidence-backed technical articles that satisfy [AGENTS.md](../../../AGENTS.md) and [RULES.md](../../../RULES.md).

## Phase 1: Grounding & Evidence Gathering (Local Tools First)

Before writing a single paragraph, anchor every claim in verifiable primary evidence:

1. **Check prior notes & prevent topic overlap (`qmd`)**:
   - Run fast BM25 search over `xlab` notes: `qmd search "<topic>" -c xlab -n 8`
   - Check existing blog posts in `content/posts/` for overlap and cross-link candidates (`rg -l "<keyword>" content/posts/`).
2. **Verify source code across repos (`zoekt` / `ast-grep` / pinned Git commits)**:
   - When comparing engines or tracing OSS internals (e.g., vLLM, SGLang, LeRobot, MuJoCo, StarRocks, Calcite), use `zoekt` or targeted repo reads to confirm exact file paths, symbol names, and short commit prefixes (`7–8` hex chars).
   - Never guess API names, flag defaults, or paper numbers from memory.
3. **Collect real measurements (`hyperfine` / `xlab` / project labs)**:
   - Prefer **L1 Empirical Proof**: record hardware model, OS/driver/runtime version, precision (`FP32`/`BF16`/`FP16`/`FP8`), sample count, warmup, and exact reproduction command.
   - Keep raw benchmark CSV/JSON in the lab repo so charts can be generated reproducibly.
4. **Enforce `RULES.md` §2 Public Boundary**:
   - Confirm every source, benchmark, screenshot, and log comes from public OSS repos, public papers, or personal experiments. Never cite or paraphrase non-public enterprise systems, internal URLs, IPs, or credentials.

## Phase 2: Structure & Domain Blueprint

Read the matching reference before outlining:
- For AI Infra / LLM / Embodied AI posts: [AI Infra & Embodied Patterns](./references/ai-infra-and-embodied-patterns.md)
- For Frontmatter, Categories, Tags, Slugs, and Cross-Links: [Frontmatter & Taxonomy](./references/frontmatter-and-taxonomy.md)

Design the outline around **5–9 top-level `##` sections** with clear causal progression:
1. **Opening Hook (No Meta-Blurbs, No Baseline Tables)**: Start with a concrete failure, counter-intuitive measurement, or physical contradiction (2–4 crisp paragraphs).
2. **Naive Baseline → First Wall**: Show why the textbook/simplest implementation breaks physically or mathematically.
3. **Mechanism / Architecture / Controlled Experiment**: Trace one concrete input/request/control-frame end to end; pair code/math with measured deltas or pinned source evidence.
4. **Cross-System Coordinate & Production Gap**: Map single-node lab or single-project insights against 2–4 industry systems and state concrete failure/cost boundaries.
5. **Durable Engineering Takeaways**: 3–4 non-obvious principles that survive framework churn.
6. **Appendix: Environment, Short Commit Baselines & Reproduction Commands**: Always at the **end**.

## Phase 3: Writing Discipline, Human Voice & Hugo Math Contract

- Follow all prose and readability rules in [RULES.md §4](../../../RULES.md) and [AGENTS.md](../../../AGENTS.md): **ground every concept before leaning on it**, open with one concrete scene instead of a "3-walls" numbered template, keep paragraphs causally stitched, cut em-dash/bold spam and hype adjectives, and use natural `我` for personal experiments.
- Run [blog-humanize](../blog-humanize/SKILL.md) (5-pass grounding, stitching, and Second-Read pass) before moving to final review — or pair with `~/.agents/skills/writing-beats` / `writing-shape` for interactive beat-by-beat drafting.
- **Inline Math**: MUST use `\(...\)` (NEVER single-dollar `$...$`).
- **Display Math**: Use `$$...$$` or `\[...\]`.
- Set `math: true` in YAML frontmatter whenever any TeX math is used.
- Use relative site links (`{{< relref "..." >}}` or verified `/YYYY/MM/DD/<slug>/` permalinks) to connect related posts and `content/projects/*.md` pages.

## Phase 4: Visuals & Quantitative Data Charts

Invoke [blog-viz](../blog-viz/SKILL.md) to add only high-signal visuals:
- **1–2 architecture/dataflow/sequence/lifecycle diagrams** stored under `static/images/diagrams/<domain>-<slug>.svg` (with paired interactive Archify HTML under `static/diagrams/<same-stem>.html` for flagship posts).
- **1–2 quantitative data charts** (`matplotlib`/`seaborn` via `report-viz`) whenever the post contains multi-point empirical measurements (Roofline, Pareto frontier, batch scaling, latency CDF/P99, RLVR/Sim2Real curves).
- Never embed uninspected diagrams or ASCII box-drawing art.

## Phase 5: Automated Gate & Adversarial Self-Review

1. Run the repository lint & Hugo build gate:
   ```bash
   python3 scripts/blog_lint.py --post content/posts/<file>.md
   TMP_SITE=$(mktemp -d)
   hugo --minify --destination "$TMP_SITE"
   python3 scripts/blog_lint.py --site "$TMP_SITE"
   rm -rf "$TMP_SITE"
   ```
2. Run [blog-review](../blog-review/SKILL.md) (4-lens review) before considering the draft ready.
3. If the post relates to a project in `content/projects/` or a curated path in `data/reading_routes.yaml`, update `related_posts` / reading routes if appropriate.
4. Before any Git commit or push, re-read [RULES.md](../../../RULES.md) and confirm explicit user authorization.
