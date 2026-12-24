# Voice & Readability Checklist (`blog-humanize`)

Quick diagnostic table for spotting and fixing stiff, AI-heavy, or opaque Chinese technical prose.

## 1. Common AI-Style Tells → Natural Human Rewrites

| Symptom (AI / Spec-Sheet Tell) | Why It Hurts Readability | Natural Rewrite Pattern |
| --- | --- | --- |
| 开篇必列 `1. **xx墙**：… 2. **xx陷阱**：… 3. **xx二难**：…` | 像 PPT 目录或汇报提纲，读者还没进入现场就被灌满抽象标签 | 用 1 个真实场景或踩坑现象开篇（2–3 段短散文），让问题自己浮出来 |
| 密集破折号 `——`（每段 2–3 个） | 视觉破碎、节奏急促，典型大语言模型翻译腔 | 用逗号、句号、冒号或直接拆成两句 |
| 浮夸动词/副词（`暴涨、暴跌、断崖、瞬间、一针见血、彻底、天壤之别、震撼、颠覆`） | 用力过猛显得不克制，削弱工程师专业可信度 | 直接用精确数字和平实动词（`从 741 ms 降到 76 ms`、`卡在 0.206`、`差出 10 倍`） |
| 一句话加粗两三个词 | 满屏黑块像营销号重点高亮，破坏阅读心流 | 非表格正文只在段落关键锚点或列表项首偶尔加粗 |
| 术语连环堆叠（未 Grounding） | `FiLM 调制饱和`、`概率流 ODE 截断误差` 连续砸过来，非该细分方向读者瞬间掉线 | 先讲物理直觉或生活类比，再自然附英文术语与代码位置 |
| 冷开头段落（每段第一句都像独立小标题） | 段落之间没有因果黏合，读起来像把 10 条笔记硬拼在一起 | 段首显式承接前文主语、疑问或转折 |
| 全程 `本文 / 我们` 抽离腔 | 缺少个人视角和真实实验呼吸感 | 写自己跑的实验和判断时自然用 `我`，交代“起初我以为……结果发现……” |

## 2. Quantitative Comfort Thresholds (Checked by `scripts/blog_lint.py`)

| Metric | Target for New / Rewritten Tech Posts | Linter Code |
| --- | --- | --- |
| Em-dash (`——`) density | `≤ 3.0` per 1,000 prose chars | `STYLE_EM_DASH_DENSE` |
| Bold (`**...**`) density (non-table prose) | `≤ 12` spans per 1,000 prose chars | `STYLE_BOLD_DENSE` |
| Hype / drama words count | `≤ 4` total hits per post | `STYLE_HYPE_WORDS` |
| Very long prose sentences (`> 110` chars) | `< 6` sentences per post | `STYLE_LONG_SENTENCE` |
| Formulaic 3-bullet bold opener in first 700 chars | `0` | `STYLE_THREE_WALLS_OPENER` |

## 3. Five Questions Before Shipping

1. **大白话检验**：如果把文章里的英文缩写全捂住，这段逻辑还能不能靠中文直觉讲通？
2. **第一段检验**：只看前 150 字，读者是在听一个工程师讲真实问题，还是在看一份实验摘要？
3. **呼吸感检验**：有没有连续 3 段超过 150 字、没有停顿也没有过渡的文字墙？
4. **删减检验**：把这一段删掉，后面的论证会断吗？如果不断，是不是可以挪到附录或直接删掉？
5. **朗读检验**：默念一遍，哪里卡壳、哪里得回头找主语，就在哪里拆句。
