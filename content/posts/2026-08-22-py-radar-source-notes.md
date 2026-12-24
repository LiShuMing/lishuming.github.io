---
title: "Liminalis Radar：一个可降级的数据库信息雷达"
slug: "py-radar-source-notes"
aliases:
  - "/2026/08/22/设计liminalis-radar一个可降级的数据库信息雷达/"
date: 2026-08-22T00:00:00+08:00
lastmod: 2026-10-08T00:00:00+08:00
categories:
  - 数据库
tags:
  - Python
  - FastAPI
  - PostgreSQL
  - React
  - LLM
  - Data Pipeline
  - Personal Knowledge Management
description: "从数据库资讯入口的需求出发，对照订阅阅读与按需分析路线，解释 Liminalis Radar 的身份、刷新、摄取和降级设计，并区分单机验证与扩展前提。"
draft: false
toc: true
math: false
---

关注数据库内核与存储系统演进时，每天都要盯紧 PostgreSQL、ClickHouse、CockroachDB、ScyllaDB 等一堆官方技术博客、发版记录与社区讨论。做个人知识系统 Liminalis 时，我希望在里面内建一个专门收敛数据库领域注意力的信息雷达模块——**Liminalis Radar**。

现在市面上很多标榜“AI 驱动”的技术资讯聚合器，最喜欢画这样一条一步到位的架构：定时拉取各路 RSS 与网页 → 逐篇丢给大模型提炼观点打标签 → 写入数据库 → 前端查询渲染。听起来很省心，可一旦放到真实的日常开发环境或轻量级个人服务器上跑几个月，这套强耦合流水线脆弱得一碰就碎：

1. **故障爆炸半径失控**：把确定性的 RSS 抓取跟外部大模型 API 绑在同一条同步链路上，只要某天模型接口触发限流、密钥欠费，或者本机开发时没拉起 PostgreSQL 容器，整个资讯首页就会直接白屏报错——本该锦上添花的智能增强，反倒成了全站的单点故障源。
2. **同一篇文章变出三四条分身，甚至好摘要被坏摘要冲掉**：同一篇发布公告从官方 RSS、社区周刊和人工顺手分享进来时，URL 往往挂着 `www.`、默认端口、页内 `#fragment` 或一长串 `?utm_source=...` 追踪尾巴。如果各模块直接对原始字符串做哈希，库里就会塞满重复记录；更糟的是，假如后续自动刷新的截断短摘要直接覆写了先前人工精读生成的深度摘要，数据质量反而越刷越退化。
3. **历史长列表拖垮启动线程**：有些老牌数据库博客的 Feed 一次性吐出好几年的全量归档，如果不分青红皂白直接送进 `O(n^2)` 的标题模糊相似度去重器，服务刚启动就会在后台把 CPU 吃满卡死。

认清这三处痛点后，Liminalis Radar 的核心设计准则就非常明确了——严格按 **`读取可用性 > 刷新新鲜度 > AI 增强完整度`** 的优先级切分故障域：用零大模型依赖的确定性流水线保障日常低成本刷新与本地原子投影落盘；用全链路唯一的规范化 URL（Canonical URL）契约守住非破坏性合并；把昂贵的 LLM 正文深度分析收紧到由“人的注意力”显式触发的异步队列里。

---

## 一、定位与路线取舍：为什么不直接装一个阅读器或全交给搜索 Agent？

动手写代码前，先得把责任边界跟两类常见方案对齐：

| 方案路线 | 最擅长的核心场景 | 引入 Liminalis 时的适配代价与缺口 |
| --- | --- | --- |
| **直接部署成熟 RSS 阅读器（如 [Miniflux](https://miniflux.app/features.html)）** | 个人全品类订阅管理、全文阅读与收藏归档 | 强依赖 PostgreSQL 在线运行；无法直接内嵌无数据库模式下的静态快照降级契约与站内领域分类体系 |
| **全自动 LLM 搜索 Agent 每日巡检** | 信源未知、围绕特定技术专题做发散式调研 | 每次刷新都要承受搜索幻觉核验、高昂 Token 账单与长延迟；拿来轮询已知固定技术博客纯属杀鸡用牛刀 |
| **确定性 Feed 流水线 + 按需人工触发 LLM 增强** | 固定高信噪比信源、无数据库可降级运行、精选文章深度入库 | 需自行维护 URL 归一身份、抓取容错与双层读取合并；自动刷新的默认摘要仅为清洗后的正文前缀投影 |

如果需求退回纯粹的个人日常订阅阅读，直接用 Miniflux 无疑更省心；而 Radar 作为嵌在 Liminalis 应用内部的一个领域视图，核心任务是“哪怕没配数据库或断了外网也能立刻打开浏览近期动态，看中哪篇硬核长文再点一下抽屉交给后台精加工”，因此第三条“确定性底座 + 按需增强”成了最贴合的工程折中。

---

## 二、解耦流水线：确定性刷新、唯一身份契约与按需异步增强

在 FastAPI 后端内部，Radar 对外只暴露统一的列表接口，底层则将**启动自动刷新**、**管理员单链接异步摄取**与**双层高可用读取**拆成了三条互不阻塞的数据通路：

![Liminalis Radar 确定性采集、按需 LLM 增强与双层降级读取流水线：上方零 LLM 启动刷新经 7 天时间窗前推与 Canonical URL 归并后原子替换 latest.json；下方管理员精选链接走 arq 防 SSRF 异步 LLM 分析；右侧统一接口在 PostgreSQL 与本地快照间无缝降级](/images/diagrams/aug-ai-radar-degradable-pipeline.svg)

各模块在仓库中的代码职责切分如下：

| 职责模块 | 源码位置 | 核心工程边界 |
| --- | --- | --- |
| **生命周期与刷新编排** | `backend/app.py`、`radar/refresh.py` | 异步挂载启动任务，维护状态机与超时控制 |
| **信源抓取、抽取与排序** | `data/feeds.json`、`fetcher.py`、`extractor.py`、`normalize.py`、`ranker.py` | 并发拉取 7 大数据库源、日期前推裁剪与启发式打分 |
| **全链路 URL 身份归并** | `radar/identity.py`、`backend/_shared/urls.py` | URL 规范化、`SHA-256[:16]` 主键生成与择优字段合并 |
| **双层存储与降级服务** | `db_models.py`、`radar/service.py`、`services/radar_service.py` | PostgreSQL 主存储与 `latest.json` + 内置快照无感切换 |
| **管理员异步摄取与前端** | `routers/admin.py`、`radar/tasks.py`、`src/pages/RadarPage.jsx` | DNS 防 SSRF 校验、`arq` 队列 LLM 增强及双端兜底渲染 |

### 1. 谓词下推与原子文件替换：零 LLM 的启动刷新链路

自动刷新读取内置的 `feeds.json`（覆盖 PostgreSQL、ClickHouse、CockroachDB、Percona、ScyllaDB、PlanetScale 与 Supabase 七大数据库官方源），默认窗口保留最近 `RADAR_DAYS = 7` 天、单批上限 `RADAR_MAX_ITEMS = 80` 条。

由于底层抓取与解析器采用同步实现，编排层通过 `asyncio.to_thread()` 将整段网络与文本处理移出 FastAPI 主事件循环，并在外层套上 `180` 秒总超时保护。这里有一处借自数据库查询优化器的关键设计——**把时间窗口过滤提前到 `Normalizer` 之前执行（Predicate Pushdown）**：

- 携带明确发布日期的条目，直接丢弃 `7` 天窗口之外的陈年归档；
- 缺失发布日期的条目，要求抽取置信度 `confidence > 0.7` 且每个数据库产品最多放行 `3` 条。

在昂贵的 `SequenceMatcher` 两两标题相似度比对（最坏复杂度 `O(n^2)`）之前先把基数（Cardinality）死死摁住，彻底消除了长历史 RSS 拖慢启动线程的隐患。随后只要 7 个源里**至少有 1 个抓取成功**，流水线就会把清洗后的前 1,200 字符作为轻量摘要投影，先写入同目录临时文件再调用原子替换落盘至 `~/.liminalis/artifacts/radar/latest.json`（若配置了 PostgreSQL 则同步批量 Upsert 至 `radar_items`）。哪怕读者请求恰好在落盘瞬间打进来，也绝不会读到半截损坏的 JSON。

### 2. Canonical URL 全链路主键与“非破坏性合并”

要想让自动刷新、人工提交、PostgreSQL 主表与本地静态快照认出“这是同一篇文章”，身份计算规则就必须在所有入口保持逐字一致。`normalize_url()` 会依次把协议与域名统一转小写、剥除 `www.` 前缀与 HTTP/HTTPS 默认端口、裁掉 `#fragment` 锚点、剔除 `utm_* / fbclid / gclid / ref / source` 等营销追踪参数并对剩余查询参数做字典序重排，空路径统一补成 `/`；紧接着 `radar_item_id()` 取规范化 URL 的 **`SHA-256` 前 16 位十六进制字符**作为稳定主键。

光认出主键相同还不够，合并两条同 ID 记录时，`deduplicate_radar_items()` 与数据库 Upsert 共同遵守**非破坏性择优（Non-Destructive Enrichment）**契约：标题、产品归属与内容类型优先补齐空缺字段；`summary` 与 `rawContent` 永远保留信息量更长的那一版；`tags` 与 `sources` 执行稳定集合求并。如此一来，哪怕某篇深度分析过的文章第二天又出现在常规 RSS 刷新里，它简短的正文前缀也绝不会冲掉已有的人工增强摘要。

### 3. 由人类注意力触发的异步 LLM 摄取与 SSRF 防护

只有当管理员在页面侧边抽屉里手动贴入一条值得精读的外部链接时，系统才会真正动用大模型预算：

1. **异步解耦响应**：`POST /api/admin/radar/links` 落库创建独立的 `RadarIngestionJob` 任务行并入队 `arq` 后台 Worker 后，立即向前端返回 `202 Accepted`（前端每 `1.6` 秒轮询任务状态，失败日志留在任务表内，绝不污染 `RadarItem` 主内容表）。
2. **抓取前防 SSRF 安全门禁**：由于允许后台代抓任意提交的 URL，`validate_public_url` 在发起连接前会先解析目标域名 DNS，严词拒绝 `localhost`、回环网段、内网私有地址与链路本地保留地址，堵死借后台爬虫探测宿主机内网服务的漏洞。
3. **重定向前后双重判重**：抓取前先对原始提交链接判一次重；跟随 HTTP 重定向拿到真实页面并抽出规范化 URL 后再判第二次重，确认属于新内容后才调用 LLM 生成结构化标题、体裁分类、精炼摘要与技术标签写入 PostgreSQL。

---

## 三、启动刷新状态机与三级降级读取闭环

在运维侧，“前端页面能不能刷出文章”和“后台最近一次抓取有没有成功”是两码事，混为一谈就会掩盖静默断源故障。Radar 为启动刷新任务定义了一套清晰的状态机，并通过 `GET /health` 的 `radarRefresh` 字段实时向外暴露：

![Liminalis Radar 启动刷新状态机与旧快照安全兜底语义：主路径历经 Idle、延迟 2 秒 Scheduled、隔离线程 Running、原子落盘至 Completed，并完整覆盖开关禁用、15 分钟节流跳过、全源超时回退旧投影及停机取消四条分支](/images/diagrams/aug-ai-radar-read-refresh-states.svg)

服务启动就绪 `2` 秒后进入调度检查：若本地 `latest.json` 距离上次更新不足 `15` 分钟，直接转入 `throttled` 跳过重复抓取；即便遇到断网导致 7 个源全部超时进入 `failed`，线上已有的投影文件依然纹丝不动。

与之配合，`GET /api/radar/items` 的读取路径搭起了三层渐进兜底防线，始终向 React 前端返回结构完全一致的分页与分面（Facet）聚合 JSON：

1. **第一层（PostgreSQL 主路径）**：数据库已配置且健康时，直接走 `radar_items` 表的 `to_tsvector + plainto_tsquery` 全文检索、精确过滤与分面统计。
2. **第二层（服务端本地双源合并降级）**：当本地开发未配 PostgreSQL 或发生可降级读取异常时，`radar_service.py` 自动将当次运行抓到的最新窗口 `latest.json` 置前，与随代码仓库打包的基础历史快照 `pyRadarFeed.js` 置后合并，重新按 Canonical URL 去重并实时重算 `total_items`、产品计数与类型分面（此时搜索自动切换为内存小写子串匹配）。
3. **第三层（纯前端静态包兜底）**：极端情况下连后端 API 进程都不可达时，`RadarPage.jsx` 捕获请求异常后直接回退加载前端静态包内置的 `pyRadarFeed.js`，保证页面在任何环境下都不会天窗白屏。

---

## 四、无数据库实测验证与向多实例演进的工程边界

为了检验这套降级架构在真实环境里是不是真如设计所愿，我在不启动 PostgreSQL 的裸机模式下直接拉起 Liminalis 后端并触发启动刷新，实测运行结果如下：

| 验证维度 | 实测记录值 |
| --- | ---: |
| **配置订阅源 / 本轮成功返回源** | `7` 个 / `6` 个（单源异常未阻断全局） |
| **后台端到端抓取归一化耗时** | `8.4` 秒（API 主线程启动零阻塞） |
| **近 7 天窗口新增唯一条目** | `13` 条（覆盖 `2026-08-17` 至 `2026-08-21`） |
| **内置基础快照 → 合并去重后总条数** | `160` 条 → **`173` 条**（持久化模式：`local-artifact`） |

此时请求 `GET /health` 可直接观测到后台状态闭环：

```json
{
  "radarRefresh": {
    "state": "completed",
    "feeds": 7,
    "successfulFeeds": 6,
    "items": 13,
    "persisted": 0,
    "storage": "local-artifact"
  }
}
```

与此同时，覆盖 URL 身份归一、刷新状态流转、抓取抽取器与架构边界的 `50` 项自动化测试、Ruff 静态检查及前端 Vite 构建全部一次通过。哪怕挂掉了 1 个外部 RSS 源且全程没有数据库参与，服务依然在 8.4 秒内把 13 条新鲜数据库动态干净合并进了线上视图。

当然，这套轻量架构之所以能如此简洁，是因为它精准锚定了当前的**单进程部署前提**。如果未来要将 Liminalis Radar 推向多实例集群或长周期无人值守服务，有四条物理边界必须提前补课：

1. **进程内状态与本地 `mtime` 节流无法跨实例互斥**：当前刷新状态驻留在单个 Python 进程内存里，一旦开起多个 Uvicorn Worker 或多容器副本，每个实例启动时都会各自去抓一遍 RSS 并争抢覆写本地文件。扩多实例前必须把刷新调度抽到共享锁或统一持久化层。
2. **启动触发不等于常驻周期巡检**：目前仅在服务启动时刷一次最新窗口，长期不重启的实例不会每小时自动拉新；需要持续巡检时，应将同一个 `refresh_latest_radar_news()` 函数直接挂载到 `arq` 定时任务（Cron）上，切忌在 FastAPI `lifespan` 里硬塞死循环。
3. **服务投影不等同于原文审计日志**：`latest.json` 为了轻量快速读取特意剔除了 `rawContent`，既不保留历史修改轨迹也无法重放某次摘要生成的原始正文；若后续要做知识溯源审计，必须在 PostgreSQL 侧单独建立原文快照版本表。
4. **全文检索与降级子串匹配的召回差异**：PostgreSQL 的词干分词（`tsvector`）与降级模式下的内存子串包含在英文词形变化与多词组合查询上结果并不完全等价，自动化回归测试需显式覆盖两套运行分支。

---

## 五、基线与实验说明

本文架构拆解与无数据库降级验证基于本地 `liminalis` 仓库（FastAPI + PostgreSQL + `arq` + React Vite）于 **2026-08-23** 完成的实测记录，验证套件包含 `50` 项 Radar 单元与架构契约测试。
