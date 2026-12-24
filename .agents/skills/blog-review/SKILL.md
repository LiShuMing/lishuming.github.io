---
name: blog-review
description: >-
  Four-lens editorial, technical, visual, and Hugo/security review workflow for
  existing or newly drafted blog posts in this repository. Use when auditing a
  single article, running a multi-post quality review, or preparing a post for
  publication.
---

# Blog Review Workflow (`blog-review`)

Conduct rigorous, evidence-backed reviews of blog posts by combining automated deterministic checks (`scripts/blog_lint.py`, `hugo --minify`) with four structured editorial lenses inspired by `ce-doc-review` and `report-viz`.

## Step 1: Deterministic Preflight (Always Run First)

Run automated checks before reading prose so mechanical bugs never slip past human/LLM attention:

```bash
# Single post + full built HTML check
python3 scripts/blog_lint.py --post <path/to/post.md>
TMP_SITE=$(mktemp -d)
hugo --minify --destination "$TMP_SITE"
python3 scripts/blog_lint.py --site "$TMP_SITE"
rm -rf "$TMP_SITE"
```

For full-corpus audits:
```bash
python3 scripts/blog_lint.py --check-all
```

Capture every `[ERROR]` (blocking) and `[WARN]` (review item). Never mark a post publish-ready with unresolved `[ERROR]`s.

## Step 2: Four-Lens Review

Read [Review Rubric](./references/review-rubric.md) and evaluate the post through four distinct lenses (for flagship or mega-posts `> 20,000` chars, dispatch read-only subagents in parallel — one per lens — to avoid confirmation bias):

1. **Lens 1 · Technical & Empirical Auditor**
   - Re-derive math inequalities/formulas and verify units (`ms`, `tok/s`, `GB/s`, `FLOPs/Byte`, `Hz`).
   - Verify benchmark fairness (same hardware, precision, dataset, warmup, parity check) and whether claims outrun measured evidence.
   - Check pinned source paths, short commit prefixes (`7–8` hex chars), and paper references (use `zoekt`/`qmd` or primary links when verifying).
2. **Lens 2 · First-Principles, Grounding & Human-Voice Editor (`RULES.md §4`)**
   - Check the opening 3 paragraphs: does it pull the reader into one concrete scene or puzzle, or fall into a formulaic "3 walls / 3 pain points" AI opener or throat-clearing summary?
   - **Grounding check**: does any paragraph lean on an ungrounded jargon term or class name before explaining the physical intuition in plain Chinese?
   - **Second-Read & AI-tell audit** (see `blog-humanize`): flag dense em-dashes (`——`), decorative bold spam, hype words (`暴涨/断崖/一针见血/瞬间/彻底`), long tangled sentences (`> 85` chars), cold-open paragraphs lacking causal connection, and robotic `本文/我们` spec-sheet voice.
   - Check heading budget (5–9 `##`) and **corpus overlap** via `rg` / `qmd`: does this post duplicate an earlier post without clear division of labor and mutual links?
3. **Lens 3 · Visual & Data-Storytelling Critic**
   - Verify every diagram lives in `static/images/diagrams/` (so `/atlas/` indexes it) and matches the post's core mechanism rather than restating a trivial sentence.
   - For D2/Graphviz/matplotlib/hand-SVG visuals, rasterize via `resvg --zoom 2 --font-family "Noto Sans SC"` and inspect pixels (`<= 2` images at a time) for text clipping, overlap, or CJK font tofu. For Archify visuals, verify `finalize` / `browser-check` receipt.
   - Flag **missed quantitative chart opportunities**: if a post contains multi-row numeric scaling/Pareto/ablation tables with 0 charts, recommend a `report-viz` (`matplotlib`/`seaborn`) SVG chart.
4. **Lens 4 · Hugo Render, IA & `RULES.md` Security Gate**
   - Inspect built HTML for broken inline math (`$...$` not converted to `\(...\)`), broken internal links, malformed tables, heading anchors, and mobile overflow risk.
   - Verify frontmatter compliance (`slug`, canonical `categories`, 3–6 tags, `math`, `description`, `related_posts`).
   - Independently verify `RULES.md` §2 compliance (zero non-public enterprise code, internal URLs/IPs/paths, or credentials).

## Step 3: Structured Review Report

Report findings grouped by severity, with exact `file:line` references and concrete fixes:
- **`[P0 · Blocker]`**: Factual/math error, broken rendering (e.g., raw `$...$` math or missing image), broken link, or `RULES.md` security risk. Must fix before publish.
- **`[P1 · High-Value Upgrade]`**: Missing empirical chart, weak opening hook, missing interactive view, major structural bloat, or unlinked overlap with another post.
- **`[P2 · Polish / Nit]`**: Wording tightening, tag cleanup, heading trim, or optional cross-link.

If the repo uses `roborev`, also check `roborev job list --open` and close or address open review findings before pushing.
