---
name: blog-humanize
description: >-
  Rewrite or polish technical blog drafts so they read like a calm, thoughtful
  systems engineer explaining a real problem at a whiteboard — grounded,
  accessible, causally coherent, and free of AI-generated tells, spec-sheet
  stiffness, and jargon overload. Enforces RULES.md §4.
---

# Blog Humanize & Readability Workflow (`blog-humanize`)

Turn stiff, over-compressed, AI-sounding technical drafts into clear, natural, causally fluent Chinese essays without losing a single verified fact, measurement, or source anchor.

This skill fuses four proven editorial disciplines tailored to this repository (`RULES.md §4` and `AGENTS.md §1`):
- **Grounding** (from `writing-beats`): never lean on an ungrounded concept.
- **Paragraph Stitching & Format Discipline** (from `writing-shape`): every paragraph earns its place and picks up the previous paragraph's thread.
- **Authentic Noticings** (from `writing-fragments`): keep real human perplexity, wrong initial guesses, and one memorable concrete anchor.
- **Second-Read & AI-Tell Purge** (from `writing-guidelines`): read at speaking pace; cut spec-sheet stiffness, hype adjectives, em-dash sprawl, and bold spam.

Read [Voice & Readability Checklist](./references/voice-and-readability-checklist.md) before rewriting.

---

## Voice Anchor (What "Good" Sounds Like on This Blog)

Before editing, calibrate tone against the repository's own strongest human-voiced benchmarks:
- `content/posts/2026-11-18-qwenpaw-memory-and-permission-defaults.md` — opens with a concrete Tuesday/Thursday scenario, calm plain sentences, zero hype, clear causal transitions.
- `content/posts/2026-10-20-fast26-cloud-local-storage.md` — single driving tension ("every stack swap just moves the bottleneck until you hit physical co-location"), crisp pacing, restrained judgment.
- `content/posts/2026-11-22-tianzhen-market-joseon-mingei-and-everyday-aesthetics.md` — concrete object first (a ten-wen Joseon rice bowl), unhurried narrative flow, natural human curiosity.

---

## Five-Pass Humanization Loop

Never do a blind "paraphrase the whole file" pass that silently drops numbers or breaks links. Work deliberately in five passes:

### Pass 1 · Spine & Prerequisite Lock
1. Write down the **single central question** of the post in one plain Chinese sentence (no jargon).
2. List what the reader already knows walking in (**Prerequisites**) and every technical mechanism that is **NOT** a prerequisite (e.g., `FiLM 调制`, `DDIM 概率流 ODE`, `Compact Boundary`, `MESI 缓存行乒乓`).
3. Audit section order: does Section \(k+1\) feel inevitable after Section \(k\)? Cut or demote tangents to an appendix if they derail the main spine.

### Pass 2 · Rewrite the Opening (Kill the "Three Walls" Template)
- Delete formulaic openings (`一上来就列 1. xxx墙 2. xxx陷阱 3. xxx二难`, `本文从第一性原理出发……`, or spec-sheet summaries packed with 8 numbers in paragraph 1).
- Open with **one concrete scene, puzzle, or real debugging surprise** in 2–3 calm paragraphs (like a colleague telling you over coffee what just happened on their machine). Let the thesis emerge naturally instead of announcing an outline.

### Pass 3 · Ground Every Concept Before Leaning on It
Walk paragraph by paragraph:
- Whenever a sentence introduces a mechanism, formula, or class name, check: *did I already explain the physical intuition in plain Chinese?*
- If not, insert a 1–2 sentence plain-language explanation or concrete tiny example **before** naming the term or class (`先讲明白怎么回事，再贴英文名和文件路径`).
- Split dense sentences (`> 85` Chinese characters) that do two jobs into two clean, breathable sentences.

### Pass 4 · Stitch Paragraphs & Fix Format Misuse
Check every paragraph boundary:
- **No cold-open paragraphs**: a paragraph's first sentence must carry forward the previous paragraph's subject, consequence, or twist ("不过……", "顺着这个现象往下查……", "问题出在……").
- **Prose vs. list**: convert fake bullet lists (sequential causal steps or 2-item thoughts) back into smooth prose; keep lists only for genuinely parallel items.
- **Show the thinking path**: where real experiments or debugging happened, keep the natural investigative arc (what I expected → what actually happened → why) instead of flatly dumping a finished table. Use natural `我` when recounting personal experiments rather than robotic `本文 / 我们`.

### Pass 5 · Restraint & Second-Read Aloud Pass
Read the full draft once at normal speaking pace (the **Second-Read Test**):
- Any sentence you stumble over or have to re-parse gets rewritten immediately.
- **Em-dash budget**: trim `——` to `≤ 3` per 1,000 Chinese characters (replace with commas, periods, or colons).
- **Bold budget**: remove decorative bolding (`**...**`); keep bold strictly for genuine scan anchors (`≤ 10` per 1,000 chars outside tables).
- **Purge hype & AI drama**: replace `暴涨 / 暴跌 / 断崖 / 瞬间 / 一针见血 / 彻底 / 天壤之别 / 震撼 / 颠覆` with exact numbers or calm literal verbs (`翻倍 / 降到 / 卡在 / 跌回 / 差出十倍`).
- **Preserve 100% factual fidelity**: never alter measured numbers, file paths, commit hashes, math delimiters (`\(...\)` / `$$...$$`), image paths, or `relref` links.

---

## Verification Gate

After humanizing any post, run:
```bash
python3 scripts/blog_lint.py --post content/posts/<file>.md
TMP_SITE=$(mktemp -d)
hugo --minify --destination "$TMP_SITE"
python3 scripts/blog_lint.py --site "$TMP_SITE"
rm -rf "$TMP_SITE"
```
Confirm **0 `[ERROR]`** and **0 readability `[WARN]`** (`STYLE_*` / `PROSE_*`) on the rewritten post!
