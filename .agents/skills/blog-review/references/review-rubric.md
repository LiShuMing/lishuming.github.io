# Blog Quality Review Rubric (Scoring & Tiering)

Use this rubric both for single-post pre-publish reviews and periodic full-blog audits.

## 1. Five-Dimension Scoring Matrix (0–5 Each, Total 25)

| Dimension | 5 (Flagship / S-Tier) | 3 (Solid / A-Tier) | 1 (Needs Rewrite / Merge) |
| :--- | :--- | :--- | :--- |
| **Evidence & Originality** | First-hand lab/hardware measurements or novel cross-engine source proof with reproducible repo + honest negative results | Accurate source code trace or structured cross-system comparison | Paraphrased paper/doc summary without empirical or source grounding |
| **First-Principles Depth** | Anchors every design choice in physical/math constraints (bandwidth, latency, precision, control Hz, semantics) | Explains mechanisms clearly but occasionally jumps straight to architecture labels | Lists components/features without explaining *why* they must exist |
| **Prose & Structural Craft** | Sharp hook, smooth causal transitions, concise heading tree (5–9 `##`), zero filler/disclaimer spam | Readable and accurate, minor bloat or uneven section lengths | Wall of text (`>35k` unfocused chars), fragmented 40+ headings, or AI-filler tone |
| **Visuals & Data Charts** | Crisp `/atlas/`-indexed diagrams + interactive HTML where warranted + quantitative data charts for measured tables | Accurate static SVGs, zero rendering defects | Missing diagrams, ASCII box art, orphan/unindexed SVGs, or visual overlap |
| **Hugo, IA & Safety Hygiene** | Clean English `slug`, canonical category, 3–6 tags, zero math/link bugs, clean `RULES.md` pass | Minor taxonomy/tag drift or missing `related_posts` link | Broken `$...$` math, 404 links/assets, or unverified internal/sensitive references |

## 2. Corpus Tiering Thresholds

- **S-Tier (21–25 · Flagship Anchor)**: Pin in `data/reading_routes.yaml` and `content/projects/`, add interactive Archify view + quantitative charts, use as external distribution anchor.
- **A-Tier (16–20 · Solid Core)**: Keep as-is; apply lightweight hygiene fixes (math, taxonomy, `/atlas/` path, mutual cross-links).
- **B-Tier (11–15 · Refactor / Trim / Clarify Boundaries)**: Usually overly long (`>30k` chars) or overlapping with 1–2 sibling posts; tighten focus, add explicit "division of labor" links, or split/merge while preserving URLs via `aliases`.
- **C-Tier (≤10 · Archive / Merge Candidate)**: Thin or superseded surveys; consolidate into a canonical post with Hugo `aliases` or keep in archive without homepage promotion.

## 3. High-Yield Failure Modes to Watch Specifically in This Repo

1. **Single-dollar `$...$` inline math**: Goldmark only passes through `\(...\)` and MathJax ignores single `$`. Any `$O(L^2)$` or `$T_{\text{draft}}$` ships broken in production HTML.
2. **SVGs outside `static/images/diagrams/`**: `layouts/atlas/section.html` only indexes `/images/diagrams/*.svg` (unless paired with `static/diagrams/*.html`). Putting SVGs in `static/images/` silently hides them from `/atlas/`.
3. **Dense numeric tables with zero charts**: Empirical posts with 4+ numeric benchmark tables gain dramatic readability from 1–2 `matplotlib`/`seaborn` Pareto/scaling/Roofline SVG charts.
4. **Category & Tag Entropy**: Synonym categories (`AI 基础设施` vs. `AI Infra`) fragment `/categories/` and hurt reader discovery.
5. **Unlinked Sibling Clusters**: Multi-post clusters on adjacent topics (e.g., `AI Functions` vs. `SQL×Python` vs. `SQL×LLM Fusion`, or `RLVR` vs. `llm-system` vs. `NanoJev`) must explicitly state their scope boundary and cross-link in the opening or closing section.
6. **`resvg` vs. Archify mismatch**: Archify v3.2 SVGs use CSS `var(--...)` and `color-mix()` which browsers render cleanly but `resvg` does not parse — validate Archify outputs via Archify's own `finalize` / `browser-check`, and reserve `resvg` for D2 / Graphviz / matplotlib / hand-SVG.
