#!/usr/bin/env python3
"""Deterministic quality, Hugo rendering, and RULES.md safety linter for this blog.

Usage:
    python3 scripts/blog_lint.py --post content/posts/<file>.md
    python3 scripts/blog_lint.py --check-all
    python3 scripts/blog_lint.py --site /path/to/built/hugo/public
    python3 scripts/blog_lint.py --check-all --site /path/to/built/hugo/public
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import sys
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

CANONICAL_CATEGORIES = {
    "AI Infra",
    "具身智能",
    "数据库",
    "分布式系统",
    "操作系统与内核",
    "工程实践",
    "行旅与随笔",
    "归档与回顾",
}

CATEGORY_SUGGESTIONS = {
    "AI 基础设施": "AI Infra",
    "AI Engineering": "AI Infra",
    "AI 系统": "AI Infra",
    "大模型推理": "AI Infra",
    "异构计算": "AI Infra",
    "Database": "数据库",
    "Database Engineering": "数据库",
    "大数据": "数据库",
    "系统架构": "分布式系统",
    "系统": "分布式系统",
    "Systems": "分布式系统",
    "操作系统": "操作系统与内核",
    "系统工程": "操作系统与内核",
    "C++": "操作系统与内核",
    "Programming Languages": "操作系统与内核",
    "算法与数据结构": "操作系统与内核",
    "Engineering Practice": "工程实践",
    "软件工程": "工程实践",
    "技术分享-summary": "工程实践",
    "行旅": "行旅与随笔",
    "随笔": "行旅与随笔",
    "历史": "行旅与随笔",
    "荒唐世界-book": "行旅与随笔",
    "雕刻时光-flim": "行旅与随笔",
    "自我总结-summary": "归档与回顾",
    "极客生活-Geek": "归档与回顾",
}

CLICHES = [
    "不可否认",
    "值得注意的是",
    "双刃剑",
    "注入新动能",
    "真正重要的不是",
    "本质上是一种",
    "总而言之",
    "综上所述",
]
DISCLAIMERS = [
    "这不代表",
    "不能据此推出",
    "更不能推广到",
    "并不意味着可以推广",
]
OPENING_META = [
    "源码基线说明",
    "环境说明",
    "本文以第一性原理",
    "本文从第一性原理",
    "检索窗口",
    "覆盖窗口",
]
HYPE_WORDS = [
    "一针见血",
    "天壤之别",
    "瞬间",
    "断崖",
    "暴涨",
    "暴跌",
    "彻底",
    "震撼",
    "颠覆",
    "无懈可击",
]

RAW_LABEL_RE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?(?:主张|机制|适用|不适用)(?:\*\*)?[：:]", re.MULTILINE)
CANONICAL_TITLE_PREFIX_RE = re.compile(r"^(?:实测|源码|论文|架构|工程)｜")
THREE_WALLS_OPENER_RE = re.compile(r"^\s*[1-3]\.\s+\*\*[^*\n]{2,40}\*\*[：:]", re.MULTILINE)
BOLD_SPAN_RE = re.compile(r"\*\*[^*\n]{2,80}\*\*")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
SHA40_RE = re.compile(r"(?<![/\w=])([0-9a-f]{40})(?![\w])")
IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
HTML_DIAG_RE = re.compile(r"\((/diagrams/[^)]+\.html)\)")
TEX_INLINE_RE = re.compile(r"\\\(.+?\\\)")
TEX_BLOCK_RE = re.compile(r"\\\[.+?\\\]|\$\$.+?\$\$", re.DOTALL)
SINGLE_DOLLAR_RE = re.compile(r"(?<!\\)(?<!\$)\$(?!\$|\d|\s)([^\$\n]{1,120}?)(?<!\\)(?<!\$|\s)\$(?!\$)")
BOX_ASCII_RE = re.compile(r"```(?:text|ascii|plain|)?\n(?:(?!```).)*?(?:[┌┐].*?){2,}```", re.DOTALL)

# RULES.md §2 generic public-repo safety patterns (report category & line ONLY; never print matched text).
# Optional host-local private patterns can be placed in gitignored `.blog-lint-private.json`.
SECURITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private-local-filesystem-path",
        re.compile(r"(/(?:home|Users)/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)"),
    ),
    (
        "corporate-intranet-domain",
        re.compile(r"https?://[a-z0-9.-]+\.(?:corp|internal|intranet)(?:[:/]|$)", re.IGNORECASE),
    ),
    (
        "credential-secret-pattern",
        re.compile(
            r"(-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
            r"\b(?:AKIA[0-9A-Z]{16}|LTAI[0-9A-Za-z]{12,})\b|"
            r"\bsk-(?!your-|example|test|xxx|placeholder)[A-Za-z0-9_-]{20,}\b|"
            r"\bgh[pousr]_[A-Za-z0-9]{20,}\b)"
        ),
    ),
]


def load_local_security_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Load optional gitignored local blocklist patterns from `.blog-lint-private.json`."""
    patterns = list(SECURITY_PATTERNS)
    local_cfg = REPO_ROOT / ".blog-lint-private.json"
    if local_cfg.exists():
        import json

        data = json.loads(local_cfg.read_text(encoding="utf-8"))
        for item in data.get("patterns", []):
            patterns.append((str(item["name"]), re.compile(str(item["regex"]), re.IGNORECASE)))
    return patterns


@dataclass
class Finding:
    severity: str  # ERROR, WARN, INFO
    code: str
    location: str
    message: str


def parse_frontmatter(text: str) -> tuple[dict, str, int]:
    """Parse simple YAML frontmatter without PyYAML dependency."""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if not m:
        return {}, text, 1
    fm_raw, body = m.group(1), m.group(2)
    body_start_line = text[: m.start(2)].count("\n") + 1
    fm: dict = {}
    cur_key: str | None = None
    for line in fm_raw.splitlines():
        if re.match(r"^\s*-\s+", line) and cur_key:
            val = re.sub(r"^\s*-\s+", "", line).strip().strip('"').strip("'")
            fm.setdefault(cur_key, []).append(val)
        elif ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if v == "":
                cur_key = k
                fm[k] = []
            elif v.startswith("[") and v.endswith("]"):
                cur_key = None
                fm[k] = [x.strip().strip('"').strip("'") for x in v[1:-1].split(",") if x.strip()]
            else:
                cur_key = None
                fm[k] = v.strip('"').strip("'")
    return fm, body, body_start_line


def strip_code_keep_lines(body: str) -> str:
    """Replace fenced code blocks and inline code with blank/placeholder text preserving line numbers."""
    def repl_block(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    no_fences = re.sub(r"```.*?```", repl_block, body, flags=re.DOTALL)
    no_inline = re.sub(r"`[^`\n]+`", " ", no_fences)
    return no_inline


def extract_plain_prose(body: str) -> str:
    """Strip code, math, tables, images, headings, and link URLs to measure pure prose readability."""
    text = re.sub(r"```.*?```", "", body, flags=re.DOTALL)
    text = re.sub(r"\$\$.*?\$\$|\\\[.*?\\\]", "", text, flags=re.DOTALL)
    text = re.sub(r"\\\(.*?\\\)", "", text)
    text = IMG_RE.sub("", text)
    prose_lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "|", "---", "```")):
            continue
        line_clean = MD_LINK_RE.sub(r"\1", s)
        line_clean = re.sub(r"`[^`\n]+`", "code", line_clean)
        prose_lines.append(line_clean)
    return "\n".join(prose_lines)


def measure_readability(body: str) -> dict[str, object]:
    """Compute RULES.md §4 readability & AI-tell metrics on pure prose."""
    prose = extract_plain_prose(body)
    char_count = max(1, len(re.sub(r"\s+", "", prose)))
    kchars = char_count / 1000.0

    em_dashes = prose.count("——")
    bold_spans = len(BOLD_SPAN_RE.findall(prose))
    hype_counts = {w: prose.count(w) for w in HYPE_WORDS if prose.count(w) > 0}
    hype_total = sum(hype_counts.values())

    # Strip bold markers before sentence length check
    prose_no_bold = prose.replace("**", "")
    long_sentences = 0
    for para in prose_no_bold.splitlines():
        if re.match(r"^(?:[-*+>]|\d+\.)\s+", para):
            continue
        for sent in re.split(r"[。！？!?]", para):
            s = sent.strip()
            if len(s) > 110:
                long_sentences += 1

    # Check formulaic 3-bullet bold opener before first H2
    before_h2 = body.split("\n## ", 1)[0][:1200]
    three_walls_opener = len(THREE_WALLS_OPENER_RE.findall(before_h2)) >= 3

    return {
        "prose_chars": char_count,
        "em_dashes": em_dashes,
        "em_dash_per_1k": round(em_dashes / kchars, 2),
        "bold_spans": bold_spans,
        "bold_per_1k": round(bold_spans / kchars, 2),
        "hype_total": hype_total,
        "hype_counts": hype_counts,
        "long_sentences": long_sentences,
        "three_walls_opener": three_walls_opener,
    }


def is_likely_math(expr: str) -> bool:
    """Distinguish inline LaTeX math from prose currency or shell vars."""
    if re.search(r"\\[a-zA-Z]+|[_^]|\\text|\\in|\\approx|\\le|\\ge|\\times", expr):
        return True
    if re.fullmatch(r"[A-Za-z](?:\([A-Za-z0-9, +-]+\))?", expr):
        return True
    return bool(re.search(r"[A-Za-z]\s*=\s*[0-9A-Za-z]|O\([^)]+\)|[<>]=?\s*[0-9]", expr))


def lint_post(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    rel = str(path.relative_to(REPO_ROOT))
    text = path.read_text(encoding="utf-8")
    fm, body, body_start = parse_frontmatter(text)

    date = str(fm.get("date", ""))[:10]
    is_modern = date >= "2023-01-01" or not date
    is_2026_plus = date >= "2026-01-01" or not date
    cats = fm.get("categories", [])
    if isinstance(cats, str):
        cats = [cats]
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    is_essay = any(c in {"行旅", "随笔", "行旅与随笔", "归档与回顾", "自我总结-summary"} for c in cats)

    # 1. Frontmatter checks
    raw_title = str(fm.get("title", "")).strip()
    if not raw_title:
        findings.append(Finding("ERROR", "FRONTMATTER_TITLE", rel, "Missing frontmatter `title`."))
    else:
        if re.match(r"^[【\[]", raw_title):
            findings.append(
                Finding(
                    "WARN",
                    "TITLE_BRACKET_PREFIX",
                    rel,
                    f"Title uses ad-hoc bracket prefix (`{raw_title[:24]}…`); use unified `体裁｜核心主题：切入点` style (RULES.md §4).",
                )
            )
        elif is_2026_plus and not is_essay:
            if not CANONICAL_TITLE_PREFIX_RE.match(raw_title):
                findings.append(
                    Finding(
                        "WARN",
                        "TITLE_PREFIX_FORMAT",
                        rel,
                        f"2026+ tech title should start with 实测｜/源码｜/论文｜/架构｜/工程｜ (`{raw_title[:24]}…`; RULES.md §4).",
                    )
                )
            title_vw = sum(0.55 if ord(ch) < 128 else 1.0 for ch in raw_title)
            if len(raw_title) > 36 or title_vw > 27.5:
                findings.append(
                    Finding(
                        "WARN",
                        "TITLE_TOO_LONG",
                        rel,
                        f"Title exceeds directory scannability budget (len={len(raw_title)}, width={title_vw:.1f}; target <= 36 chars, RULES.md §4).",
                    )
                )
    if is_modern and not fm.get("description"):
        findings.append(Finding("WARN", "FRONTMATTER_DESC", rel, "Missing frontmatter `description`."))
    if is_2026_plus and not fm.get("slug"):
        findings.append(
            Finding("WARN", "FRONTMATTER_SLUG", rel, "Missing ASCII `slug`; Hugo will fall back to filename/Chinese title.")
        )
    elif fm.get("slug") and not re.fullmatch(r"[a-z0-9-]+", str(fm["slug"])):
        findings.append(Finding("WARN", "FRONTMATTER_SLUG_NON_ASCII", rel, f"Non-ASCII or non-kebab slug: `{fm['slug']}`."))

    for c in cats:
        if c not in CANONICAL_CATEGORIES:
            hint = f" -> suggest `{CATEGORY_SUGGESTIONS[c]}`" if c in CATEGORY_SUGGESTIONS else ""
            findings.append(Finding("WARN", "CATEGORY_NON_CANONICAL", rel, f"Non-canonical category `{c}`{hint}."))

    if is_modern and not is_essay and (len(tags) == 0 or len(tags) > 12):
        findings.append(Finding("WARN", "TAG_COUNT", rel, f"Tag count is {len(tags)} (recommended 3–6 reusable tags)."))

    # 2. Math checks (P0!)
    nocode = strip_code_keep_lines(body)
    # Strip block $$...$$ before scanning for single-$
    nocode_no_block = re.sub(r"\$\$.*?\$\$", lambda m: "\n" * m.group(0).count("\n"), nocode, flags=re.DOTALL)
    single_dollar_hits: list[tuple[int, str]] = []
    for idx, line in enumerate(nocode_no_block.splitlines(), start=body_start):
        for m in SINGLE_DOLLAR_RE.finditer(line):
            expr = m.group(1)
            if is_likely_math(expr):
                single_dollar_hits.append((idx, f"${expr}$"))
    if single_dollar_hits:
        sample = ", ".join(f"L{ln}:{ex}" for ln, ex in single_dollar_hits[:4])
        findings.append(
            Finding(
                "ERROR",
                "MATH_SINGLE_DOLLAR",
                rel,
                f"Found {len(single_dollar_hits)} single-dollar inline math expression(s) "
                f"(Goldmark/MathJax require \\(...\\)): {sample}",
            )
        )

    has_tex = bool(TEX_INLINE_RE.search(nocode) or TEX_BLOCK_RE.search(nocode))
    math_flag = str(fm.get("math", "")).lower() == "true"
    if has_tex and not math_flag:
        findings.append(Finding("ERROR", "MATH_MISSING_FLAG", rel, "Contains TeX math delimiters but frontmatter lacks `math: true`."))

    # 3. Local asset & /atlas/ checks
    for m in IMG_RE.finditer(body):
        src = m.group(1).strip()
        if src.startswith(("http://", "https://")):
            continue
        if src.startswith("/"):
            target = REPO_ROOT / "static" / src.lstrip("/")
        else:
            target = path.parent / src
        if not target.exists():
            findings.append(Finding("ERROR", "ASSET_MISSING", rel, f"Referenced image not found on disk: `{src}`"))
        elif src.startswith("/images/") and src.endswith(".svg") and not src.startswith("/images/diagrams/"):
            findings.append(
                Finding(
                    "INFO",
                    "LEGACY_SVG_PATH",
                    rel,
                    f"SVG `{src}` sits outside `/images/diagrams/` (indexed by `/atlas/`, but place new SVGs in `/images/diagrams/`).",
                )
            )

    for m in HTML_DIAG_RE.finditer(body):
        href = m.group(1).strip()
        target = REPO_ROOT / "static" / href.lstrip("/")
        if not target.exists():
            findings.append(Finding("ERROR", "DIAGRAM_HTML_MISSING", rel, f"Interactive diagram not found: `{href}`"))

    # 4. Prose & structure hygiene (modern tech posts)
    if is_modern and not is_essay:
        lines = body.splitlines()
        h2_cnt = sum(1 for l in lines if l.startswith("## "))
        h3_cnt = sum(1 for l in lines if l.startswith("### "))
        h4_cnt = sum(1 for l in lines if l.startswith("#### "))
        if h2_cnt > 11 or (h2_cnt + h3_cnt + h4_cnt) >= 35:
            findings.append(
                Finding("WARN", "HEADING_FRAGMENTED", rel, f"Dense heading tree: h2={h2_cnt}, h3={h3_cnt}, h4={h4_cnt}.")
            )

        for phrase in CLICHES:
            if phrase in nocode:
                findings.append(Finding("WARN", "PROSE_CLICHE", rel, f"Contains cliché phrase `{phrase}`."))
        for phrase in DISCLAIMERS:
            if phrase in nocode:
                findings.append(Finding("WARN", "PROSE_DISCLAIMER", rel, f"Contains defensive disclaimer `{phrase}`."))
        first_40 = "\n".join(lines[:40])
        for phrase in OPENING_META:
            if phrase in first_40:
                findings.append(Finding("WARN", "PROSE_OPENING_META", rel, f"Opening contains meta/baseline phrase `{phrase}`."))
        if RAW_LABEL_RE.search(nocode):
            findings.append(Finding("WARN", "PROSE_RAW_LABEL", rel, "Contains raw template label (`主张/机制/适用/不适用`)."))
        if SHA40_RE.search(nocode):
            findings.append(Finding("WARN", "PROSE_SHA40", rel, "Contains 40-char Git SHA in prose (use 7–8 char prefix)."))
        if BOX_ASCII_RE.search(body):
            findings.append(Finding("WARN", "ASCII_BOX_ART", rel, "Contains ASCII box-drawing diagram; replace with SVG."))

        # RULES.md §4 readability & AI-tell checks (WARN only; never block builds)
        metrics = measure_readability(body)
        if metrics["three_walls_opener"]:
            findings.append(
                Finding(
                    "WARN",
                    "STYLE_THREE_WALLS_OPENER",
                    rel,
                    "Opening uses formulaic numbered bold 3-item list; prefer one concrete scene/puzzle (RULES.md §4).",
                )
            )
        if int(metrics["em_dashes"]) >= 5 and float(metrics["em_dash_per_1k"]) > 3.5:
            findings.append(
                Finding(
                    "WARN",
                    "STYLE_EM_DASH_DENSE",
                    rel,
                    f"High em-dash density: {metrics['em_dashes']} (`{metrics['em_dash_per_1k']}/1k chars`, target <= 3.0).",
                )
            )
        if int(metrics["bold_spans"]) >= 15 and float(metrics["bold_per_1k"]) > 12.0:
            findings.append(
                Finding(
                    "WARN",
                    "STYLE_BOLD_DENSE",
                    rel,
                    f"High bold density: {metrics['bold_spans']} spans (`{metrics['bold_per_1k']}/1k chars`, target <= 12.0).",
                )
            )
        if int(metrics["hype_total"]) >= 5:
            top = ", ".join(
                f"{w}×{c}" for w, c in sorted(dict(metrics["hype_counts"]).items(), key=lambda kv: -kv[1])[:4]
            )
            findings.append(
                Finding(
                    "WARN",
                    "STYLE_HYPE_WORDS",
                    rel,
                    f"Frequent hype/drama wording ({metrics['hype_total']} hits: {top}); prefer calm literal verbs (RULES.md §4).",
                )
            )
        if int(metrics["long_sentences"]) >= 6:
            findings.append(
                Finding(
                    "WARN",
                    "STYLE_LONG_SENTENCE",
                    rel,
                    f"{metrics['long_sentences']} prose sentences exceed 110 chars; split for Second-Read clarity (RULES.md §4).",
                )
            )

    # 5. RULES.md §2 security scan (NEVER print matched values!)
    active_security_patterns = load_local_security_patterns()
    for line_no, line in enumerate(text.splitlines(), start=1):
        for risk_class, pat in active_security_patterns:
            if pat.search(line):
                findings.append(
                    Finding(
                        "ERROR",
                        "SECURITY_RISK",
                        f"{rel}:{line_no}",
                        f"Potential RULES.md §2 violation ({risk_class}); inspect manually without printing value.",
                    )
                )

    return findings


def lint_orphan_assets() -> list[Finding]:
    findings: list[Finding] = []
    referenced_imgs: set[str] = set()
    referenced_htmls: set[str] = set()

    for md in glob.glob(str(REPO_ROOT / "content/**/*.md"), recursive=True):
        txt = Path(md).read_text(encoding="utf-8")
        for m in IMG_RE.findall(txt):
            if m.startswith("/images/"):
                referenced_imgs.add(m)
        for m in HTML_DIAG_RE.findall(txt):
            referenced_htmls.add(m)

    static_imgs = REPO_ROOT / "static/images"
    for svg in sorted(static_imgs.rglob("*.svg")):
        web = "/images/" + str(svg.relative_to(static_imgs)).replace(os.sep, "/")
        if web not in referenced_imgs:
            findings.append(Finding("INFO", "ORPHAN_SVG", web, "Unreferenced SVG in `static/images/`."))

    static_diags = REPO_ROOT / "static/diagrams"
    if static_diags.exists():
        for html in sorted(static_diags.glob("*.html")):
            web = f"/diagrams/{html.name}"
            if web not in referenced_htmls:
                findings.append(Finding("INFO", "ORPHAN_INTERACTIVE_HTML", web, "Unreferenced interactive diagram HTML."))

    return findings


def lint_built_site(site_dir: Path) -> list[Finding]:
    findings: list[Finding] = []
    if not site_dir.exists():
        return [Finding("ERROR", "SITE_DIR_MISSING", str(site_dir), "Built Hugo output directory does not exist.")]

    post_htmls = sorted(site_dir.glob("20*/**/index.html"))
    for html_path in post_htmls:
        rel = str(html_path.relative_to(site_dir))
        html = html_path.read_text(encoding="utf-8", errors="ignore")
        has_mathjax = "MathJax-script" in html

        m = re.search(r'<section class="?post"?>(.*?)</section>', html, re.DOTALL)
        body = m.group(1) if m else html
        clean = re.sub(r"<pre[^>]*>.*?</pre>", "", body, flags=re.DOTALL)
        clean = re.sub(r"<code[^>]*>.*?</code>", "", clean, flags=re.DOTALL)

        if (r"\(" in clean or r"\[" in clean or "$$" in clean) and not has_mathjax:
            findings.append(
                Finding("ERROR", "HTML_MATH_NO_MATHJAX", rel, "Rendered HTML has TeX delimiters without MathJax script.")
            )

        # Strip valid MathJax expressions before checking for stray single-$ inline math
        # so escaped currency signs (\$ inside \(...\) or $$...$$) do not false-positive.
        clean_no_valid_math = re.sub(r"\$\$.*?\$\$", "", clean, flags=re.DOTALL)
        clean_no_valid_math = re.sub(r"\\\[.*?\\\]", "", clean_no_valid_math, flags=re.DOTALL)
        clean_no_valid_math = re.sub(r"\\\(.*?\\\)", "", clean_no_valid_math, flags=re.DOTALL)

        bad_tex = re.findall(
            r"(?<!\\)(?<!\$)\$(?!\$|\d)([^$<\n]{1,100}(?:\\[a-zA-Z]+|[_^]|<em>)[^$<\n]{0,60})(?<!\\)\$",
            clean_no_valid_math,
        )
        bad_vars = re.findall(r"(?<!\\)(?<!\$)\$([A-Za-z](?:\([A-Za-z0-9, +-]+\))?)(?<!\\)\$", clean_no_valid_math)
        if bad_tex or bad_vars:
            sample = (bad_tex + bad_vars)[:4]
            findings.append(
                Finding(
                    "ERROR",
                    "HTML_RAW_DOLLAR_MATH",
                    rel,
                    f"Rendered HTML leaks {len(bad_tex) + len(bad_vars)} raw `$...$` math token(s): {sample}",
                )
            )

        for attr, raw_url in re.findall(r'(href|src)=["\']?(/[^"\'>\s#?]+)', body):
            if raw_url.startswith(("//", "/lab/")):
                continue
            decoded = urllib.parse.unquote(raw_url)
            target = site_dir / decoded.lstrip("/")
            if target.is_dir():
                target = target / "index.html"
            if not target.exists():
                findings.append(
                    Finding("ERROR", "HTML_BROKEN_LOCAL_LINK", rel, f"Broken local {attr}: `{raw_url}`")
                )

    return findings


def collect_posts(post_args: Iterable[str], check_all: bool) -> list[Path]:
    paths: list[Path] = []
    if check_all:
        paths.extend(sorted((REPO_ROOT / "content/posts").rglob("*.md")))
    for p in post_args:
        resolved = Path(p) if Path(p).is_absolute() else (REPO_ROOT / p)
        if not resolved.exists():
            print(f"[ERROR] Post not found: {p}", file=sys.stderr)
            sys.exit(2)
        paths.append(resolved)
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint blog posts and built Hugo HTML.")
    parser.add_argument("--post", action="append", default=[], help="Check one or more specific post Markdown files.")
    parser.add_argument("--check-all", action="store_true", help="Check all posts under content/posts/ and orphan assets.")
    parser.add_argument("--site", type=str, default="", help="Validate a built Hugo output directory.")
    parser.add_argument("--strict-warn", action="store_true", help="Exit non-zero on WARN findings too.")
    parser.add_argument("--summary-only", action="store_true", help="Print counts per code and errors only.")
    parser.add_argument(
        "--readability-report",
        action="store_true",
        help="Print ranked RULES.md §4 readability & AI-tell metrics for selected posts.",
    )
    args = parser.parse_args()

    if not args.post and not args.check_all and not args.site:
        parser.print_help()
        return 2

    if args.readability_report:
        posts = collect_posts(args.post, args.check_all)
        rows = []
        for post in posts:
            text = post.read_text(encoding="utf-8")
            _fm, body, _ = parse_frontmatter(text)
            m = measure_readability(body)
            score = (
                (3 if m["three_walls_opener"] else 0)
                + max(0.0, float(m["em_dash_per_1k"]) - 3.0) * 1.5
                + max(0.0, float(m["bold_per_1k"]) - 10.0) * 0.4
                + int(m["hype_total"]) * 0.8
                + max(0, int(m["long_sentences"]) - 3) * 0.6
            )
            rows.append((score, post.name, m))
        rows.sort(key=lambda r: -r[0])
        print(f"{'Score':>5} | {'Em/1k':>5} | {'Bld/1k':>6} | {'Hype':>4} | {'Long':>4} | {'3W':>2} | Post")
        print("-" * 88)
        for score, name, m in rows[:25]:
            print(
                f"{score:5.1f} | {float(m['em_dash_per_1k']):5.2f} | {float(m['bold_per_1k']):6.2f} | "
                f"{int(m['hype_total']):4d} | {int(m['long_sentences']):4d} | "
                f"{'Y' if m['three_walls_opener'] else '-':>2} | {name}"
            )
        return 0

    findings: list[Finding] = []
    posts = collect_posts(args.post, args.check_all)
    for post in posts:
        findings.extend(lint_post(post))
    if args.check_all:
        findings.extend(lint_orphan_assets())
    if args.site:
        findings.extend(lint_built_site(Path(args.site)))

    errors = [f for f in findings if f.severity == "ERROR"]
    warns = [f for f in findings if f.severity == "WARN"]
    infos = [f for f in findings if f.severity == "INFO"]

    if args.summary_only:
        from collections import Counter

        counts = Counter((f.severity, f.code) for f in findings)
        print(f"Summary: {len(errors)} ERROR, {len(warns)} WARN, {len(infos)} INFO")
        for (sev, code), cnt in sorted(counts.items()):
            print(f"  [{sev:5s}] {code:28s}: {cnt}")
        for f in errors:
            print(f"  [ERROR] {f.code} | {f.location} | {f.message}")
    else:
        for f in findings:
            print(f"[{f.severity:5s}] {f.code} | {f.location} | {f.message}")
        print(f"\nTotal: {len(errors)} ERROR, {len(warns)} WARN, {len(infos)} INFO")

    if errors:
        return 1
    if args.strict_warn and warns:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
