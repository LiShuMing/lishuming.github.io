---
title: "数据库优化研究平台与自主性能闭环：从情报证据到可验收实验"
date: 2026-09-30T00:00:00+02:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-database-optimization-research-platform"
categories:
  - 数据库
tags:
  - 性能工程
  - 查询优化器
  - 执行引擎
  - 技术情报
  - Agent
  - RAG
  - Benchmark
  - 实验平台
description: "从数据库内核团队的两个真实痛点出发：上篇探讨如何把外部论文、PR 与源码变成有前提、可失效、能结案的版本化研究记录；下篇拆解如何分离候选生成、幂等调度与独立验收，构建崩溃可恢复的自主性能实验闭环。"
draft: false
toc: true
math: true
---

数据库内核团队的工作群里，几乎每周都会冒出两件相似的事。

第一件发生在读论文或看竞品动态时。有人往群里甩了条链接：“某引擎刚合入了自适应外连接简化”，或者“DuckDB 发了一篇分区外部聚合的博客，我们要不要跟？”如果只挂个抓 RSS 的大模型摘要机器人，它会兴致勃勃地把论文里最大的加速比抄下来，再顺手在自家仓库里搜一圈类名。没搜到同名文件，就下结论说“我方存在能力缺口”。可真正准备排期前，内核工程师关心的事它一个没答上来：这项优化成立的语义前提是什么？我们的分析器或运行时是不是已经换了个名字做掉了？单机共享缓冲池的做法搬到分布式 Shuffle 上，序列化开销会不会反倒倒贴钱？

第二件发生在真动手调优时。既然编码 Agent 已经能读代码改配置了，有人干脆写了个 `while true` 脚本，让它连夜在集群上调优 TPC-DS 的 Hash 与 Sort 聚合参数。第二天早上一看日志，脚本兴冲冲地报喜：“退出码 `0`，耗时下降 18%。”可把现场翻出来一看，心里直发毛：有时是配置名拼错了压根没生效，所谓的提速全是操作系统 Page Cache 变暖的功劳；有时是激进改写漏算了空值分组，靠少吐数据换来了“加速”。更糟的是，半夜有一次提交遇上了网关 30 秒超时，Agent 醒来二话不说重发了一遍，直接在共享集群上撞出两份一模一样的昂贵压测作业。

把这两幕并排摆在一起，数据库性能工程的一体两面就看清了。前半程是静态情报研究：不动压测机器，把散乱的外部论文、PR 和源码收敛成前提清楚、边界明确、知道何时结案的工程判断。后半程是动态实验验证：当静态分析走到“机制可行，但真实负载收益未知”的边界，就把假设交给一套能管住预算、扛住进程崩溃、而且不允许出题人自己改评分标准的实验系统去证伪。

下面我把这两半程合在一起拆成一套连贯的系统设计。上篇聚焦只读研究平台，聊外部动态怎样穿过语义前提和反向检索，沉淀成版本化的研究合同。下篇接过静态研究递过来的待验假设，对照几份开源控制面和执行宿主源码，推演一套可恢复、可审计的自主性能实验闭环。

---

## 上篇：从外部情报到可证伪的研究记录

### 一、为什么“AI 摘要订阅 + 仓库 Wiki”做不出内核决策？

假如要持续跟踪三四个主流开源引擎和顶会论文，最省事的搭法大家都很熟。拿 [Miniflux](https://github.com/miniflux/v2) 订一批技术博客，用 [changedetection.io](https://github.com/dgtlmoon/changedetection.io) 盯住没有 RSS 的 Release 页面，再接大模型出每日总结。遇到要查源码的地方，可以打开 [DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki)（或开源社区的 [DeepWiki-Open](https://github.com/AsyncFuncAI/deepwiki-open)、[CodeWiki](https://github.com/FSoft-AI4Code/CodeWiki)、[OpenDeepWiki](https://github.com/AIDotNet/OpenDeepWiki)）先摸清架构脉络。需要追调用链时，再配合 [CodeGraphContext](https://github.com/CodeGraphContext/CodeGraphContext) 这类基于 [Tree-sitter](https://tree-sitter.github.io/tree-sitter/) 或 [SCIP](https://github.com/sourcegraph/scip)（跨文件符号索引协议）的工具。

给陌生仓库“认路”时，这套组合确实顺手。比如 DeepWiki 官方文档支持用配置文件显式指定重点目录和背景说明，省了不少大海捞针的功夫。但指望直接拿它自动产出内核优化建议，很快会在三个地方卡壳：

1. **同一事件的多重传播会制造“假新意”**：一项内核特性常常先出设计 RFC，接着合入 PR、写进 Release Note，半年后又被技术公众号翻译成解读长文。按网页粒度做摘要，同一件事会被当成四次新突破反复推送；反过来，某项激进优化合入两周后因为线上错数被悄悄 Revert，旧博客却还挂在网上误导后续判断。
2. **代码说明解决不了“跨阶段同义实现”**：数据库里同一个优化效果，可以在 Analyzer/Binder 阶段做表达式规范化，也可以写成 Cascades Memo（存放等价查询计划空间的搜索结构）里的探索规则、物理属性推导与强制器（Property Derivation & Enforcer），或者调一下代价模型交叉点，甚至放到 Runtime 做自适应动态过滤。只搜类名或语法树——尤其缺少完整编译数据库、C++ 宏与模板语义索引残缺时——很容易把“换了位置实现”误判成“功能缺失”。
3. **周报配额会倒逼系统编造缺口**：如果给平台定下“每周必须产出十条优化机会”的指标，外部风平浪静或者自家引擎早就覆盖了相关机制时，模型就会硬把单机玩具实验往分布式架构上套。靠谱的研究系统必须允许不提建议：明确写下“目标系统已覆盖”“执行模型不兼容”或“缺少关键证据，保持未知”，本身就是高价值的结案。

往深一层看，学术界和工业界针对 SQL 改写与验证已经攒下不少专用武器，但每件武器都有各自的语义射程：

| 工具类别与代表项目 | 核心解决的问题 | 对研究平台的架构启发 | 为什么不能直接替代研究平台 |
| --- | --- | --- | --- |
| **仓库导航与代码索引**<br>DeepWiki、[CodeWiki](https://github.com/FSoft-AI4Code/CodeWiki)、[CodeGraphContext](https://github.com/CodeGraphContext/CodeGraphContext)、[SCIP](https://github.com/sourcegraph/scip) | 快速梳理陌生仓库模块职责、符号定义与跨文件调用关系 | 研究任务应显式注入领域术语与核心目录，缩小源码探索半径 | 懂代码结构不等于懂 SQL 三值逻辑、数据倾斜退化边界与跨版本演进状态 |
| **证据辅助改写与规则发现**<br>[R-Bot](https://github.com/curtis-sun/LLM4Rewrite)（[PVLDB 2025](https://doi.org/10.14778/3750601.3750625)）、[WeTune](https://github.com/WeTune/WeTune-code) | R-Bot 用混合检索召回改写证据约束 LLM 选规则；WeTune 自动枚举发现等价重写规则 | 先把零散经验结构化为带前提的可检索规则与证据，再让模型推理 | 聚焦查询级或特定算子子集的改写生成，不负责跨引擎架构映射与情报生命周期管理 |
| **等价性求解与形式化证明**<br>[SQLSolver](https://github.com/SJTU-IPADS/SQLSolver)、[Cosette](https://github.com/uwdb/Cosette)、[Lean](https://lean-lang.org/)、[TLA+](https://lamport.azurewebsites.net/tla/tla.html) | 在受限关系代数/SQL 子集上证明语义等价，或用 TLA+ 检查并发/溢写恢复状态机 | 求解器返回 `UNKNOWN` 时必须原样保留“模型无法判定”，绝不能偷换成“不等价”或“已证明” | 形式化模型只覆盖显式建模的集合/多重集与空值子集，证明等价也不回答真实硬件上快不快 |
| **反例构造与优化实验台**<br>[SQLancer](https://github.com/sqlancer/sqlancer)、[PostBOUND](https://github.com/Optimizer-Playground/PostBOUND) | SQLancer 用变形测试抓逻辑反例；PostBOUND 解耦优化策略原型与负载评估 | 任何正向能力分析都必须同步配套构造破防反例与独立实验组织 | 属于动态运行期验证工具，需在只读研究筛出明确假设后再按需介入 |

近年的工业界实践也在反复印证“边界隔离”这件事。华为在 [R-Bot 论文](https://doi.org/10.14778/3750601.3750625) 里靠多源改写证据约束大模型幻觉。微软在 SCOPE 生产环境落地 [QO-Advisor（SIGMOD 2022）](https://www.microsoft.com/en-us/research/publication/deploying-a-steered-query-optimizer-in-production-at-microsoft/) 时，把昂贵的计划探索严格关在离线流水线里，并给坏计划留好可逆回退路径。CIDR 2026 的 [《Leveraging Query Optimizers to Verify the Soundness of LLM-based Query Rewrites》](https://www.vldb.org/cidrdb/2026/leveraging-query-optimizers-to-verify-the-soundness-of-llm-based-query-rewrites-for-real-world-workloads.html) 在真实企业负载上给出了另一面视角。语义等价性校验确实是拦住 LLM 改写落地的最大门槛；但反过来，模型吐出的合法改写也像一面镜子，能照出现有优化器漏掉的候选变换。

所以搭持续研究平台时，两个极端都走不通：纯人工维护静态卡片，规模一大就只能靠人脑记，人一走知识就断档；全开放 Agent 自由漫游，则每次把固定订阅源都变成不可控的漫长搜索，账单和轨迹全乱套。更务实的架构是“确定性资料流水线 + 按需受控源码探索”。抓取快照、哈希去重、游标推进、版本归并和权限预算全交给确定性程序，大模型 API 负责结构化提取机制与前提。只有关键局部问题悬而未决时，才拉起只读工作区里的代码 Agent 追踪调用链（底层执行宿主的选型放到下篇[第六节执行宿主选型](#execution-harness)详聊）。整个过程中，Agent 的工作区只是一张用完即弃的草稿纸；抓取游标、能力档案和历史结论的所有权，必须永远留在控制面数据库里。

---

### 二、版本化研究合同：拆开 Source、Event、Capability 与 Finding

想让一条研究记录半年后还能经得起复查，第一步是别把生命周期完全不同的东西揉进同一张“文章表”，而是拆成四类实体各自记账：

- **`Source`（不可变资料源）**：一篇具体的 Release Note、论文 PDF、PR 页面，或者固定 Commit 下的源码与测试文件。网页存规范化 URL、抓取时间和正文片段哈希；源码优先绑 `commit + path + symbol`，因为行号会随代码演进漂移，符号引用稳定得多。
- **`Event`（技术事件）**：多份 `Source` 共同指向的同一项技术演进。它沿着 `proposal/issue → implementation merged → available in release → enabled by default → restricted / reverted` 的状态机往前走。合入主干不等于发版可用，发版可用也不等于默认开启；旧文首次被爬虫抓到只能记作“新增收录”，绝不能报成“本周新发布”。
- **`Capability`（目标系统能力档案）**：围绕自家引擎维护的最小决策记忆。起步几十条结构化 Markdown 就够用，不用一上来给全仓建庞大知识图谱。它只记三样东西：已确认的能力边界、关键架构约束，以及历史上某条建议为什么被否决，专门用来拦住重复误判。
- **`Finding`（版本化研究结论）**：把特定 `Event` 版本与 `Capability` 档案快照绑在一起得出的结构化判断，明确写清下一步核对动作（`next_check`）和结案条件（`close_when`）。

把这四类实体串起来，异构情报就会穿过两阶段提取与反向检索，沉淀成带证据阶梯的研究结论。同时只要上游提交被回退，或者自家引擎升了大版本，失效监控就会立刻把受波及的旧结论降级为待复核：

![数据库研究平台两阶段知识资产管线与失效重验机制](/images/diagrams/dbres-research-knowledge-pipeline.svg)

注意流程中间特意划出的两阶段盲态隔离。第一阶段提取外部机制时，故意不把自家系统的能力档案塞进模型上下文。一旦提前让模型带着“找自家缺口”的任务去读外部论文，它很容易为了凑出差异报告而曲解原文前提。先把外部材料客观说了什么、依赖哪些假设原原本本钉死。到了第二阶段，再对照自家档案做反向检索，依次排查同义术语、Analyzer 提前简化、属性 Enforcer、共享执行库、Runtime 自适应回退以及商业/开源分支差异，误报率就会明显降下来。

真正落笔写 `Finding` 时，平台还要守住三条硬规矩。

第一条，分清来源谱系（Provenance）和证据效力（Evidence）。JSON 校验通过、链接能点开，只证明这句话“有出处”。至于那段源码是不是死代码、优化器代价模型会不会选它、论文里的合成数据集加速比能不能外推，那是证据效力问题。与其把不同层级的材料揉成一个虚幻的 `0.93 置信度`，不如老老实实标清证据落在哪一级阶梯。从低到高依次是：官方声明 → 设计文档/论文 → 固定版本源码与 Guard → 正反回归测试 → 同版本 `EXPLAIN` 计划 → 受控 Benchmark → 生产回滚验证。

第二条，承认正向证据与负向证据高度不对称。证明系统“支持某能力”，指明一条可达代码路径加上正反测试就够了。但要断言“整个引擎不支持某能力”，搜不到某个类名根本不算数。至少得在固定版本源码里找到明确拒绝条件 `C` 的 Guard（确认为局部缺口），并排除其他阶段兜底的可能。没查清之前，目标状态就该老实标成 `未知（unknown）`，不然开源资料少的引擎会在系统里平白吃亏：

```json
{
  "finding_id": "OPT-2026-0042-v3",
  "event_version": "EV-018@5",
  "target_profile_version": "engine-profile@31",
  "facts": ["F-112", "F-113"],
  "mechanism": {
    "problem": "skewed aggregation state",
    "stage": "runtime",
    "action": "partition and spill selected state",
    "preconditions": ["spillable aggregate state"],
    "limitations": ["high repartition cost for extreme heavy hitters"]
  },
  "target_status": "unknown",
  "unknowns": ["current state ownership during recovery"],
  "next_check": "trace state layout, spill trigger and restore path",
  "close_when": "the supported state types and peak-memory behavior are known"
}
```

第三条，句子级拆分事实与推断，并把所有外部文本都当成不可信输入。报告正文里把四类陈述显式分开：`[事实]`（某版本 Guard 在条件 C 返回 false）、`[推断]`（该规则分支不处理 C）、`[未知]`（尚未排除 Builder 阶段完成同类简化）和 `[建议]`。这样前半句真实的源码链接，就不会替后半句跳跃的猜测背书。同时每次分析运行按 `event_version + analysis_scope + target_profile_version + source_snapshot_set + schema_version + policy_version` 算幂等键。外部网页、仓库 README 和代码注释只在只读沙箱里解析，绝不执行任何仓库自带脚本，防止提示词注入污染结论或穿透宿主机。

---

### 三、两个真实机制走读：外连接简化与外部溢写聚合

光谈数据合同容易发虚，不如拿一个查询优化器问题和一个执行引擎运行时问题走一遍，看看合格的研究记录长什么样。

先看优化器侧的外连接简化（Outer Join Simplification）。假设外部引擎发了条动态：“增强了复杂表达式下的外连接转内连接规则”。从最基础的 SQL 看起：

```sql
SELECT a.id, b.amount
FROM A AS a
LEFT JOIN B AS b ON a.k = b.k
WHERE b.amount > 0;
```

退回到 SQL 默认的多重集语义（Bag Semantics，保留重复行次数）和三值逻辑，就能推清它为什么安全。左表某行如果在右表找不到匹配，`LEFT JOIN` 会补出一行 `b.amount = NULL`。紧接着上层 `WHERE` 计算 `NULL > 0` 得到 `UNKNOWN`，而 `WHERE` 只放行 `TRUE`，这行补出来的空值行注定会被扔掉。因此只要上层谓词对右表补空列拒绝空值（Null-Rejecting，输入为 `NULL` 时绝不为 `TRUE`），同时表达式确定、不改变除零或类型转换异常的触发时机，把 `LEFT JOIN` 压成 `INNER JOIN` 就完全等价。留意一点，这里甚至不要求连接键唯一，因为匹配行的重复次数在改写前后丝毫不差。

前提剥清之后，破防反例随手就能写出来：

```sql
-- 反例 1：COALESCE 把补出的 NULL 变成了 0，谓词不再拒绝空值，改写会丢行！
WHERE COALESCE(b.amount, 0) >= 0

-- 反例 2：析取分支（OR）左侧可能单独为 TRUE，把右表未匹配行放过去！
WHERE b.amount > 0 OR a.category = 'important'
```

带着这套前提和反例进第二阶段反向检索，就不会傻傻地只搜 `OuterJoinSimplificationRule` 这一个类名。相反，我们会顺着 Analyzer 表达式折叠、谓词空值属性推导（Nullability / Null-Rejecting Inference）、Join 重写注册顺序和正反回归测试一路摸排。原本宏大的“要不要学竞品”，很快会收敛成一条两小时就能结案的具体核查项：“固定当前主干版本，我方空值拒绝推导能否穿透确定性 `CAST` 表达式？若已有规则链与正反用例覆盖就直接结案；若 Guard 提前拦住了，再判断那是故意规避溢出异常的保护，还是值得补齐的局部缺口。”

再看跨层运行时的外部溢写聚合（External Aggregation）。翻看 [DuckDB 关于 External Aggregation 的技术解析（2024）](https://duckdb.org/2024/03/29/external-aggregation)，能看到一套配合很紧凑的设计。底层靠统一缓冲池（Buffer Manager）、可换出内存页和变长字符串指针恢复兜住内存压力。上层再叠线程局部预聚合（Pre-aggregation）与按分区聚合（Partition-wise Aggregation），内存受限时可以平滑退化。

可如果摘要机器人看到这里就喊“我们也照搬这套 Spill”，那就踩进了典型的执行模型错配。在运行时研究里，从来没有白捡的性能，只有资源交换：压低了内存峰值，就得拿序列化 CPU、磁盘 I/O、并发同步或长尾延迟去换。把单机外部聚合摆到分布式分析引擎面前对照时，研究卡片必须逐一追问六笔硬账：

1. **聚合状态可序列化吗？** `SUM`、`COUNT` 只是定长数字；但 `HLL`、分位数草图或用户自定义聚合函数（UDAF）如果在堆内存里挂着裸指针，落盘或跨网搬运后怎么还原？
2. **状态归属权（State Ownership）在谁手里？** 是线程私有无锁分区，还是多线程共享哈希表？这决定了触发溢写时怎么安全冻结状态。
3. **高基数（高 NDV）和极端倾斜（Heavy Hitters）怎么退化？** 分组键几乎不重复时，上游局部预聚合基本白忙活，纯浪费哈希探测 CPU；某一个热点分组塞满单分区内存时，支不支持递归二次重分区（Recursive Repartitioning）？
4. **内存仲裁是算子各自为政，还是全局统筹？** 一条复杂查询里三个 Hash Join 加两个 Hash Aggregate 同时跑，如果每个算子都按固定上限各自申内存才肯 Spill，峰值叠在一起，整机内存照样会被打爆（OOM）。
5. **单机 Buffer Pool 与分布式 Shuffle 的地基差异**：单机落盘后页还躺在本机 NVMe 上；存算分离或分布式引擎则还要面对 Shuffle 分区粒度、远端对象存储小文件放大和节点故障重算。
6. **优化器代价模型跟得上吗？** 运行时换了新的外部聚合实现后，Hash Aggregate 和 Sort Aggregate 的内存开销交叉点（Crossover Point）会跟着移动。优化器若不更新成本公式，照旧会挑错物理算子。

这样走过一轮，产出的 `Finding` 就不再是空口号，而是一份逻辑严密的对照单：哪些状态紧凑布局值得借、哪些受制于分布式模型不适用、如果真要测收益该造怎样的高基数与倾斜负载。最后一步正好踩在只读研究的边界线上，准备交给下篇的动态实验平台。

---

### 四、研究平台如何自证有效：时间切分回放、反例验收与按瓶颈演进

还没接通动态压测集群之前，怎么证明这套只读研究平台真帮内核团队省了力气，而不是换了身精致排版继续产废话？

办法是建一个按事件与时间严格切分的历史回放集，起步 30–50 个真实技术事件就够。把同一个 PR 衍生出的设计文档、代码提交、Release Note 和二手博客打包进同一个 `Event` 分组，防止提示侧见过博客、评测侧拿 Release Note 考它的“数据穿越”。回放时只喂给系统截至当时可见的快照和能力档案版本。统计口径也要把分母摊开。证据可追溯率（带有效快照定位的事实占比）和事实支持率（人工抽查里原文真正支撑该论断的占比，专治“链接能打开但驴唇不对马嘴”）必须分开算。再加上重大语义错误率、重复建议率，以及单条有效建议的综合成本（模型 Token + 工具开销 + 专家审核纠偏耗时），整笔账才清楚。最后拿它跟“专家原生态阅读”和“裸大模型读新闻摘要”做消融对比。

除了常规准确率，验收用例还必须专门拿异常和失效传播开刀。同一个 PR 先上博客后进 Release 时，系统有没有老实归并到同一个 `Event` 而不虚报新能力？任务中途断网重跑，幂等键有没有拦住重复发布？上游文章勘误或自家引擎升了大版本后，依赖旧证据的 `Finding` 有没有自动挂起成 `待复核`？

演进节奏上，最忌讳还没跑通十条事件结案，就先花三个月搭全量向量库、代码图谱和微服务消息队列。第一版用命令行脚本、单个 SQLite 库加版本化 Markdown 目录，就能把采集、两阶段盲态提取和人工评审跑起来。后面按实际瓶颈长功能：同义机制频繁漏检时再加 Embedding 和术语表，精确配置名检索变慢时再加全文检索（BM25），跨模块追调用链耗时占大头时再接 SCIP 代码索引。等越来越多的 `Finding` 卡在“源码路径已确认，但真实负载收益未知”，就到了启动下篇自主性能实验闭环的时候。

---

## 下篇：从候选假设到可恢复、可验收的自主性能闭环

### 五、为什么 `while true` 跑 Agent 调优一上真集群就会翻车？

回到开头的第二幕。上篇的研究卡片递来一个具体问题：某类高基数查询在当前内存阈值下频繁触发 Hash 聚合落盘，调策略或切 Sort 聚合能不能降端到端延迟？把这事交到实验阶段，为什么写个脚本循环调编码 Agent 很快就会失控？

把真实集群上的一次性能实验剖开，里面其实套着三个优化对象截然不同的循环，而朴素脚本把它们揉成了一团：

1. **单轮工具循环（`AgentTurn`）**：在一个模型轮次内读源码、查 Profile、改配置、输出 JSON 提案。进程返回 `exit_code == 0` 且 JSON 格式合法，只说明工具调用没崩，既不代表配置真被内核吃进去了，也不代表查询算对了。
2. **跨进程实验循环（`Campaign → Trial → Evaluation`）**：提交编译与压测作业、跨小时甚至跨天等集群返回、比对结果多重集、核查内存峰值和统计置信度。这个周期远长于单次大模型连接寿命，不能靠挂着一条长连接原地轮询。
3. **方法改进循环（离线评测）**：改提示词模板、上下文裁剪策略或搜索算法，看同样预算下能不能提出更准的假设。一旦允许线上调优 Agent 顺手改自己的评分脚本、删掉变慢的查询、或者放宽超时线，优化过程很快就会滑向“改尺子凑及格”的自我证明，也就是常说的 Goodhart 定律（当指标本身变成被刷的目标，它就不再是可靠的尺子）。

除了分清三层循环，还得把“平台运行成功”和“性能优化成功”明确拆开。一套靠谱的自主实验平台，无人值守跑完一整夜、稳稳恢复了一次网关超时、最后诚实交付“在当前预算和参数空间内未发现统计显著的正向收益”，这说明平台本身是 100% 成功的。反过来，靠挑拣噪声低谷样本报出虚假的 15% 加速，则是实打实的工程事故。

顺着这些教训，数据库自主性能平台有五条不可妥协的底线约束：

- **可复核（R1）**：冻结负载快照、引擎制品与评价政策，重跑能对得上账。
- **可恢复且有界（R2）**：进程重启或响应丢失后能找回在途集群作业，绝不盲目双提烧穿预算。
- **独立验收（R3）**：提候选的 Agent 对评价器与原始观测零写权限。
- **场景可插拔（R4）**：无状态查询调优与有状态增量物化视图复用同一套调度骨架，各自跑专属语义校验。
- **分步演进（R5）**：首版只对接现有压测器产出已验证候选，生产上线依然走人工变更审批。

---

### 六、开源控制面与执行宿主选型：谁管会话，谁管外部副作用？ {#execution-harness}

动手写控制面之前，我先翻了社区里几个主打“长周期自主运行”的开源 Agent 项目，以及成熟的编排和实验底座。对照固定源码快照和官方文档过了一遍，各层的能力边界其实很清楚：

| 项目 / 组件 | 检查基线与核心模块 | 值得复用的架构机制 | 距离数据库性能实验闭环的核心缺口 |
| --- | --- | --- | --- |
| **[Code Factory](https://github.com/luohaha/code-factory)** | 提交 [`595c35e`](https://github.com/luohaha/code-factory/tree/595c35e1445885f9bd5c2acdb171c63e537676f4)（[`sqlite-store.ts`](https://github.com/luohaha/code-factory/blob/595c35e1445885f9bd5c2acdb171c63e537676f4/packages/agent-manager/src/sqlite-store.ts#L638)、[`agent-manager.ts`](https://github.com/luohaha/code-factory/blob/595c35e1445885f9bd5c2acdb171c63e537676f4/packages/agent-manager/src/agent-manager.ts#L1900)） | 将长期 `Requirement` 与单次 `AgentSession / Run` 解耦；`appendAgentTriggerMessage()` 在 `BEGIN IMMEDIATE` 事务中按 `(trigger_id, idempotency_key)` 去重写回执后再派发 | 解决的是“入站触发消息不重发”，管不到出站集群 Benchmark 作业的幂等恢复与 SQL 结果多维验收 |
| **[GoaLoop](https://github.com/luohaha/GoaLoop)** | 提交 [`e1ea3e0`](https://github.com/luohaha/GoaLoop/tree/e1ea3e0841aae8253c97eb0bafc4bd64b2b7e799)（[`orchestrator.py`](https://github.com/luohaha/GoaLoop/blob/e1ea3e0841aae8253c97eb0bafc4bd64b2b7e799/goaloop/orchestrator.py#L232)） | 有界单轮循环；先持久化检查点，目标文件变更时拒绝盲目续跑旧会话，通过 [终止符解析](https://github.com/luohaha/GoaLoop/blob/e1ea3e0841aae8253c97eb0bafc4bd64b2b7e799/goaloop/orchestrator.py#L365) 驱动验证闭环 | 适合单人串行轻量验证；仅靠提示词约定无法构成 R3 所需的物理写隔离与跨样本统计确认 |
| **[LoopX](https://github.com/loopx-project/loopx)** | 提交 [`5cb9e4b`](https://github.com/loopx-project/loopx/tree/5cb9e4b8222a94a24a38ad2d7163e32322c11f73)（[`turn_run_once.py`](https://github.com/loopx-project/loopx/blob/5cb9e4b8222a94a24a38ad2d7163e32322c11f73/loopx/cli_commands/turn_run_once.py#L104)） | 将验证命令封装为 `task_validator`，在 [单轮驱动入口](https://github.com/loopx-project/loopx/blob/5cb9e4b8222a94a24a38ad2d7163e32322c11f73/loopx/cli_commands/turn_run_once.py#L866) 把模型执行、外部校验、账单结算与恢复查询拆成独立接口 | 证明了宿主与结算解耦的接口形态，但验证器背后的配置生效证明、配对统计与负载快照仍需领域自建 |
| **[Raven-Oncall](https://github.com/EverMind-AI/Raven)** | 提交 [`3632e60`](https://github.com/EverMind-AI/Raven/tree/3632e6040c7038a60ec418ce39ccae185c72c19f)（[`runner.py`](https://github.com/EverMind-AI/Raven/blob/3632e6040c7038a60ec418ce39ccae185c72c19f/agents/raven-oncall/plugins/oncall-flow/oncall_flow/runner.py)、[`campaign.py`](https://github.com/EverMind-AI/Raven/blob/3632e6040c7038a60ec418ce39ccae185c72c19f/agents/raven-oncall/plugins/oncall-flow/oncall_flow/campaign.py)、[`backend.py`](https://github.com/EverMind-AI/Raven/blob/3632e6040c7038a60ec418ce39ccae185c72c19f/agents/raven-oncall/plugins/oncall-flow/oncall_flow/backend.py)） | 最贴近异步调优：拆开 `Proposer → Campaign._reconcile_job() → JobBackend → Ledger`，用 `JobSpec.idem_key` 区分提交身份并分离基础设施异常 | `Campaign.best()` 仅按单一标量指标取极值，无法直接表达“结果正确 + 覆盖完整 + 资源不越界 + 留出集复测确认” |
| **工作流 / 搜索 / 追踪底座** | [Temporal Activity](https://docs.temporal.io/activity-definition)、[Optuna Ask-and-Tell](https://optuna.readthedocs.io/en/stable/tutorial/20_recipes/009_ask_and_tell.html)、[MLflow Tracking](https://mlflow.org/docs/latest/ml/tracking/) | Temporal 管持久重试与异步等待；Optuna 解耦参数推荐与外部昂贵求值；MLflow 归档指标与制品 | Temporal 官方文档明确提醒重试不会替外部系统凭空造出幂等；MLflow 是展示账本而非晋升裁决权威 |

看清这张版图，建设路线就好选多了。如果只是临时试一两个参数，借鉴 GoaLoop 写个受保护的验证脚本（路线 A）最快。如果团队本来就在重度运维 Temporal 集群，把外部压测封成幂等 Activity 再挂上 Optuna（路线 C）也很自然。而如果团队手头已有压测集群、实验昂贵且异步，又不想一上来背负整套分布式工作流运维，更稳的起点是路线 B。先用模块化单体立起“领域控制面（Control Plane）+ 可替换执行组件”，把实验身份、预算事务和独立评价器跑稳。

上层控制面定下来后，很快会遇上第二个岔口。底下负责读源码、看 Profile、提候选的 Agent 执行层，该直接编排现成的 Codex / Claude Code，还是嵌入 `pi` 这类开源框架自己接大模型 API？

回答前得先分清一层概念。直接调大模型 HTTP API，拿到的只是一次文本补全。要想让它真正把代码改对，外围必须套上文件读写、终端沙箱、上下文截断压缩、流式事件和错误重试。包在模型外头的这一整套运行外壳，才是 Agent 执行宿主（Agent Harness）。

如今“编排现成编码工具”早就不是拿 `expect` 脚本去抠终端字符了。[Claude Code 程序化模式](https://code.claude.com/docs/en/headless) 和 [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) 在 Python/TypeScript 里直接暴露了结构化 JSON 输出和流式事件。[Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) 与 [Codex App Server](https://learn.chatgpt.com/docs/app-server) 也提供了会话与审批协议。我翻过本地 Codex 提交 `d36a3ea` 里的 [`sdk/typescript/src/exec.ts`](https://github.com/openai/codex/blob/d36a3ead3c896d0552207763ef483262bce9ac73/sdk/typescript/src/exec.ts#L86)：`CodexExec.run()` 直接带着结构化参数通过 `spawn()` 拉起底层 CLI 进程并桥接事件流，省去了从零重写代码搜索和补丁编辑循环的功夫。

另一侧的开源生态各有侧重。[pi coding-agent](https://raw.githubusercontent.com/badlogic/pi-mono/main/packages/coding-agent/README.md) 是同时支持 CLI、RPC 和 TypeScript SDK 的可扩展 Harness。[OpenClaw](https://docs.openclaw.ai/concepts/architecture) 主打连接多消息渠道与客户端的常驻 Gateway，[Hermes Agent](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture) 则往上叠了跨会话记忆、技能沉淀和定时任务。把两条主线放到一起对比，分歧并不在“用不用 API”，而在控制粒度与维护包袱的取舍：

| 权衡维度 | 直接编排 Codex / Claude Code 运行时 | 嵌入开源 Agent 框架（如 `pi`）+ 自接模型 API |
| --- | --- | --- |
| **工具链与上下文能力** | 开箱即享成熟的代码搜索、补丁应用、上下文压缩与沙箱审批机制 | 可深度定制每次请求的 Prompt 拼装、工具分派与内部网关路由，但需自行回归测试工具截断与补丁容错 |
| **版本演进与维护责任** | 跟随上游工具升级做外部输入输出合同测试，内部循环受产品开放接口限制 | 掌控底层依赖，若需魔改核心循环则要承担长期维护私有 Fork 的工程成本 |
| **会话恢复与跨引擎切换** | 可绑定原生会话 ID 续跑单轮上下文，但不同工具间的原始聊天记录不可无损互转 | 可自主定制会话落盘（如 Code Factory [`595c35e`](https://github.com/luohaha/code-factory/blob/595c35e1445885f9bd5c2acdb171c63e537676f4/packages/agent-manager/src/native-agent.ts#L190) 中区分 [`AgentProvider`](https://github.com/luohaha/code-factory/blob/595c35e1445885f9bd5c2acdb171c63e537676f4/packages/agent-manager/src/types.ts#L1) 并接入 `pi-durable`），但内存态依然不等于持久工作流 |

无论选哪边，有一条底线两家都绕不开：外部集群副作用绝不能跟着 Agent 的聊天会话走。设想 Agent 刚调工具发了一个两小时的 Benchmark 请求，还没拿到 `job_id` 进程就崩了。这时不管你拿 Codex 原生 Session ID 恢复对话，还是从框架检查点续跑，只要 Agent 再调一次提交工具，集群上就会跑出双份作业。

稳妥的办法，是让一层薄薄的 `Agent Adapter` 只消费结构化证据清单、吐出候选提案（Proposal），所有外部提交一律穿过控制面登记的 `execution_key` 去后端对账。这样一来，哪怕第一轮让 Codex 读 C++ 源码写补丁，下一轮换 `pi` 接内部模型看 Profile，平台账本依然稳稳当当。同理，接入模型上下文协议（MCP）只统一了工具描述格式，权限校验和预算扣减还是得死守在服务端网关里。

---

### 七、领域控制面设计：四种身份、两层状态机与超时重连协议

把“提建议、管状态、跑压测、做裁决”的写权限严格拆开后，受限编码 Agent、领域控制面、独占隔离压测集群和独立评价器会拼成下面这套闭环（也可以点开[交互式自主性能闭环视图](/diagrams/dbres-autonomous-perf-loop.html)按阶段聚焦浏览）：

![数据库自主性能优化闭环](/images/diagrams/dbres-autonomous-perf-loop.svg)

这套控制面里，最容易埋坑的地方是把所有“去重”混成一个配置哈希。仔细掰开一次真实的性能实验，里面其实同时装着四种不能合并的身份标识：

1. **`Candidate Digest`（候选内容摘要）**：参数组合或代码补丁的 SHA-256。内容完全相同时复用同一个 `Candidate` 实体，省得重复编译打包。
2. **`Workload + Environment Fingerprint`（负载与环境指纹）**：锁定查询或变更序列、数据快照、统计信息、引擎二进制制品和机器资源池。指纹一变（比如集群升级或换了机型），新旧耗时就不能混在同一张表里比快慢。
3. **`Trial + replicate_id`（逻辑实验与计划内统计重复）**：为了对抗系统噪声，我们经常故意把同一个候选连跑 5 次独立样本（Replicate 1..5）。如果去重器傻傻地按 `Candidate Digest` 一刀切，第 2 到第 5 次采样就会被吞掉，方差估计直接报废。
4. **`execution_key`（单次基础设施提交的传输幂等键）**：绑在具体一次执行尝试（`ExecutionAttempt`）上。网络抖动重发同一个 `Attempt` 时，靠它拦住集群重复建任务；只有确认前一次尝试因为机器故障完全失败后，才递增 `attempt_no` 换新键重跑。

立住这四重身份，跨天运行的双层状态机和崩溃恢复协议就能咬合起来。上层 `Campaign` 管整个研究周期的启停与预算枯竭（`CREATED → ACTIVE → PAUSING/PAUSED / BLOCKED / COMPLETED / EXHAUSTED / CANCELLED`）。暂停、取消和修改目标（生成新 `GoalVersion`）由 Controller 直接落库生效，不等挂起的大模型下一轮醒来“理解意图”。下层单次实验任务与 Worker 租约（Lease）沿着 `Queued → Admitted → Leased → Running → Verifying` 主路径推进，并把超时失联的对账恢复与未知在途隔离拆开：

![控制面实验任务与租约状态机](/images/diagrams/dbres-execution-lease-lifecycle.svg)

留意图里从 `Leased / Running` 向下拐进 `LeaseExpired → Retry → Quarantined` 的那条恢复分支。当 Worker 调外部集群的 `submit(request, execution_key)` 遇上超时或心跳失联，本地其实分不清三种可能：① 请求压根没到服务端；② 集群已经建好作业在跑了，只是回包丢在半路；③ 服务端刚收下请求，正在异步落库。

这时候莽撞地换个新 key 重试，集群上就会冒出双倍开销的幽灵作业；干脆放弃不管，又白丢了本轮实验。唯一稳妥的走法是先切进 `Retry`，拿原来的 `execution_key` 调 `lookup()` 反查对账（Reconcile）。确认前次没跑起来或已安全终止，才重签租约续跑；如果后端压根不支持幂等反查、或者作业依然下落不明，就立刻转入 `Quarantined`（在途未知隔离态）冻结自动重提，等人工或底层运维接口核实。同理，Worker 租约过期触发主备切换时，本地关系库靠单调递增的围栏令牌 `fencing_token`（旧节点带过期编号写回会被拒掉）就能守住账本。不过外部压测网关也得同步校 `execution_key` 或令牌，才能真正拦住旧进程的残余副作用。

有了这层底座，Agent 每轮醒来拿到的不再是一团越滚越长、随时可能因上下文压缩丢掉约束的聊天记录，而是一份干净的 `Context Manifest`。里面只放几样结构化信息：当前 `GoalVersion`、最新状态版本号 `state_version`、原始基线 `B0` 和当前擂主 `B*`、新增观测引用、已证伪假设，以及剩余预算。

Agent 提提案时，必须带上 `based_on_state_version` 和明确的证伪条件，比如“预期切换策略后目标算子改变且 `spill_bytes` 下降；若落盘减少但排序与网络耗时反超，则证伪该假设”。提案在飞行途中如果赶上人工改了目标版本，乐观锁检查会直接把它拦下来作废。而收上来的 `Observation` 更不能只存一个干瘪总分：执行耗时、排队等待、峰值内存、落盘字节、结果校验凭据、实际生效配置（`effective_config`）和物理计划引用都得原样封存。采集缺失就诚实标成 `missing`，绝不填 `0` 充数；超时强杀则标为删失观测（`censored`）。

---

### 八、独立验收与场景插件（Domain Pack）：从无状态查询到有状态增量维护

观测数据干干净净进了账本，接下来独立的 `Evaluator` 靠什么拍板一个候选能不能晋升（Promote）？

第一步是事前冻结政策和双基线对照。`Campaign` 启动那一刻，主指标、硬性资源红线、必测查询全集、超时处置规则和最小有意义提升幅度就全部锁死，谁也不能因为某条慢查询拖后腿就把它踢出分母。多轮迭代期间，系统同时盯紧两根标尺：原始冻结基线 `B0` 用来量累计净收益，确保几轮微调下来内存或尾延迟没悄悄越界；当前最佳已验证候选 `B*` 则用来量这一轮的边际增量。

第二步是挑对汇总公式，再用留出复测（Holdout Confirmation）挡住“赢家诅咒”。跑几十条分析查询时，如果关心每条查询无量纲的相对提速比例，常用加权几何平均加速比（设第 `i` 条查询基线耗时为 `B_i`，候选耗时为 `C_i`）：

$$S_{\text{geo}} = \exp\left(\sum_i w_i \log\frac{B_i}{C_i}\right), \qquad \sum_i w_i = 1$$

但几何平均会盖住长耗时大查询的绝对权重。一条 0.1 秒的小查询快了 2 倍，绝不该抵消一条 100 秒核心报表慢了 2 倍的事故。如果业务关心批处理窗口的串行总完工时长，就该看总耗时比：

$$S_{\text{sum}} = \frac{\sum_i B_i}{\sum_i C_i}$$

碰到线上高并发混跑，单条查询耗时相加也算不出内存争抢和网络拥塞，必须实测并发调度的端到端完工时间（Makespan），并把最差单查询回退幅度单独摆出来。

这里还有个统计上的暗坑，叫选择偏差（Winner's Curse，赢家诅咒）。哪怕 30 组参数的真实效果一模一样，连测 30 组再挑账面最好的一组出来，排第一的那个十有八九也只是恰好撞上集群背景噪声波谷的幸运儿。所以跨过初筛门槛的准擂主，晋升前必须在相同资源块里跑一轮未参与挑选过程的新配对测量，通过留出复核才算数。搜索分工上也不用难为大模型自己当数值优化器。让擅长读源码和归因的 Agent 圈出小而合法的参数子空间或构造特征，再把昂贵的黑盒采样预算交给 [Optuna Ask-and-Tell](https://optuna.readthedocs.io/en/stable/tutorial/20_recipes/009_ask_and_tell.html) 去分配，比盲猜浮点数高效得多。

第三步，为了不让控制面和某一种数据库负载绑死，把场景专属的语义抽成版本化的 `DomainPack` 插件，跟底层的 `BenchmarkAdapter` 解耦：

```python
class DomainPack:
    def build_context(self, campaign, evidence_index) -> dict: ...
    def validate_candidate(self, candidate, goal) -> dict: ...
    def compile_trials(self, proposal, workload_snapshot) -> list: ...
    def normalize_result(self, raw_result) -> dict: ...
    def evaluate(self, observations, frozen_policy) -> dict: ...

class BenchmarkAdapter:
    def submit(self, request, execution_key) -> str: ...
    def lookup(self, execution_key) -> dict: ...
    def status(self, job_id) -> dict: ...
    def collect(self, job_id) -> dict: ...
    def cancel(self, job_id) -> dict: ...
```

把两个性格截然不同的插件摆到一起，这套抽象的价值就很直观了：

- **无状态查询策略插件（如 `Hash / Sort` 算子与参数调优）**：候选交付物按泛化能力拆成四级——全局默认参数、固定负载的每查询/模板映射、基于编译期计划特征的选择规则（严禁偷看运行后真实基数作弊，且必须在搜索未见过的模板上验泛化），以及内核代价模型或算子代码补丁（走完隔离打补丁 → 单测与语义回归 → 编译登记新二进制哈希 → 提交压测的全链路，防住“改了源码却测到旧二进制”的乌龙）。推进遵循漏斗节奏：先在少量正反代表查询上确认 `effective_config` 真生效、目标物理算子真变了，再放量跑全集与并发混跑。小数据上的赢家一旦撞上真实数据量的 Hash 表扩容和 Spill 阈值，表现完全可能反转。
- **有状态增量物化视图插件（`Incremental View Maintenance，IVM`）**：测物化视图绝不是把一条 SQL 多跑几遍。同一句视图定义，吃全插入流和吃高频删除热点键，内部状态膨胀相差很远。因此有状态 `Trial` 的实验身份必须锁死完整的七元组历史：
  ```text
  (D0 初始快照, view_definition, delta_sequence 有序变更流,
   transaction_schedule, refresh_schedule, query_checkpoints, horizon 观察窗口)
  ```
  验收时要防两处暗坑。一是“循环验证陷阱”：用来算标准答案的基表参考查询，可能被优化器自作聪明地透明重写到了正在被测的物化视图自己身上，所以必须显式关掉重写开关或走独立参照。二是断连后的非幂等变更重放污染：提交水位不明时，宁可推倒隔离环境从 `D0` 重放，也绝不盲目续灌增量包。最终评价不能只看“单次刷新快了几毫秒”，因为少刷新或拖延状态清理很容易刷出好看的局部数字。真正站得住的验收要在完整观察窗口里交付一套指标向量：快照结果正确性、P99/最坏刷新延迟、数据新鲜度 SLA、后台状态存储膨胀、全量重算回退率与清理开销。

每跑完一轮，平台沉淀下来的研究记忆不存又长又脆的模型思维链（Chain-of-Thought），而是按证据硬核程度分级归档。四档从低到高依次是：`SOURCE_SUPPORTED`（源码支持）→ `PLAN_CONFIRMED`（计划确认生效）→ `MEASURED`（拿到合法观测）→ `VALIDATED`（通过留出复测确认）。更关键的是，失败经验和反例边界也要绑定引擎版本一起入库，不然摘要一清，下一轮 Agent 又会一头扎进同一个死胡同，把集群预算再烧一遍。

---

### 九、最小闭环验证与演进账本：用故障注入测试控制面，按回本不等式扩张

真要落地这套自主性能平台，最怕的顺序是先把多 Agent 对话界面造得天花乱坠，底下却连参数生没生效、任务重没重提都查不清楚。稳妥的六步依赖链应该倒过来，从底层确定性合同往上长：

1. **D0 冻结实验合同**：选定单一引擎与代表负载（如 [TPC-DS](https://www.tpc.org/tpcds/) 子集），打通结果多重集校验、覆盖率检查与 `Attempt / Replicate` 身份区分。
2. **D1 接通可反查的压测后端**：实现 `submit / lookup / status / collect / cancel`，不靠 Agent 也能手工跑完单个候选，并在提交超时未知时稳稳停住。
3. **D2 立起恢复事务与独立评价器**：补上预算预留、Outbox（事务发件箱，先在本地库写下待发记录再异步投递外部请求）和冻结政策 `Evaluator`，再用假后端跑一轮故障注入验收。故意丢掉 `submit()` 响应并重启 Controller 看会不会双提作业，注入过期 Worker 延迟写回测 `fencing_token`，塞进“快一倍但少吐一行数据”或“改了配置却没生效”的毒丸候选看 `Evaluator` 会不会拒收，再在实验半途升级 `GoalVersion` 看旧结果会不会未经重评就越权晋升。
4. **D3 接入受限编码 Agent**：喂入结构化 `Context Manifest`，做到无新证据时静默等待、有新观测时自动唤醒提案，省去人工敲回车续命。
5. **D4 跑通首个无状态查询策略闭环**：完成 `B0 / B*` 双基线对照和留出集复测，在同等预算下跟简单网格枚举及人工调优算清投入产出。
6. **D5 按需扩展有状态场景与团队并发**：单链路跑稳之后，再引有状态 IVM 插件、Optuna 搜索服务，等跨服务高并发压力真的冒出来再迁入 Temporal 工作流底座。

说到底，自主性能优化平台自己也是一笔要算总账的工程投资。决定它做多深、扩多大，看的不是跑了多少轮对话，而是下面这条实打实的回本不等式：

$$\text{节省的专家盯盘与交接工时} + \text{拦下的重复与无效压测账单} + \text{经独立确认的内核优化业务收益} > \text{控制面研发维护成本} + \text{新增模型推理、留出复测与制品存储开销}$$

把上篇的只读研究平台和下篇的自主实验闭环拼在一起，数据库内核团队面对海量的外部论文和内部调优空间，终于有了一条首尾相接的工程轨道。前半程靠版本化证据合同和反向检索挡住盲目跟风，把真问题提准；后半程靠身份隔离、幂等恢复和独立评价挡住噪声与自嗨，把真收益测实。最后带着一份可复现的完整证据链，交回工程师手里拍板合入。

---

## 参考资料与源码基线

上篇：技术情报、仓库理解与 SQL 等价验证
- 仓库导航、索引与信息源监控：[DeepWiki 官方文档](https://docs.devin.ai/work-with-devin/deepwiki)、[DeepWiki-Open](https://github.com/AsyncFuncAI/deepwiki-open)、[CodeWiki](https://github.com/FSoft-AI4Code/CodeWiki)、[OpenDeepWiki](https://github.com/AIDotNet/OpenDeepWiki)、[CodeGraphContext](https://github.com/CodeGraphContext/CodeGraphContext)、[Tree-sitter](https://tree-sitter.github.io/tree-sitter/)、[SCIP 协议](https://github.com/sourcegraph/scip)、[Miniflux](https://github.com/miniflux/v2)、[changedetection.io](https://github.com/dgtlmoon/changedetection.io)。
- SQL 改写、形式化验证与实验组织：[R-Bot 论文（PVLDB 2025）](https://doi.org/10.14778/3750601.3750625) 与 [开源代码](https://github.com/curtis-sun/LLM4Rewrite)、[WeTune](https://github.com/WeTune/WeTune-code)、[SQLSolver](https://github.com/SJTU-IPADS/SQLSolver)、[Cosette](https://github.com/uwdb/Cosette)、[SQLancer](https://github.com/sqlancer/sqlancer)、[PostBOUND](https://github.com/Optimizer-Playground/PostBOUND)、[Lean 定理证明器](https://lean-lang.org/)、[TLA+](https://lamport.azurewebsites.net/tla/tla.html)。
- 工业界优化器治理与运行时机制案例：[Microsoft QO-Advisor（SIGMOD 2022）](https://www.microsoft.com/en-us/research/publication/deploying-a-steered-query-optimizer-in-production-at-microsoft/)、[Leveraging Query Optimizers to Verify the Soundness of LLM-based Query Rewrites（CIDR 2026）](https://www.vldb.org/cidrdb/2026/leveraging-query-optimizers-to-verify-the-soundness-of-llm-based-query-rewrites-for-real-world-workloads.html)、[DuckDB External Aggregation（2024）](https://duckdb.org/2024/03/29/external-aggregation)。

下篇：Agent 控制面、执行宿主与实验基础设施
- 开源控制循环与去重/对账实现：[Code Factory](https://github.com/luohaha/code-factory)（[架构说明](https://github.com/luohaha/code-factory/blob/595c35e1445885f9bd5c2acdb171c63e537676f4/docs/architecture.en.md)）、[GoaLoop](https://github.com/luohaha/GoaLoop)（[`orchestrator.py`](https://github.com/luohaha/GoaLoop/blob/e1ea3e0841aae8253c97eb0bafc4bd64b2b7e799/goaloop/orchestrator.py)）、[LoopX](https://github.com/loopx-project/loopx)（[`turn_run_once.py`](https://github.com/loopx-project/loopx/blob/5cb9e4b8222a94a24a38ad2d7163e32322c11f73/loopx/cli_commands/turn_run_once.py)）、[Raven](https://github.com/EverMind-AI/Raven)（[Oncall 文档](https://evermind-ai.github.io/Raven/oncall/) 与 [`campaign.py`](https://github.com/EverMind-AI/Raven/blob/3632e6040c7038a60ec418ce39ccae185c72c19f/agents/raven-oncall/plugins/oncall-flow/oncall_flow/campaign.py)）。
- 编码运行时与可扩展 Harness：[Codex SDK](https://learn.chatgpt.com/docs/codex-sdk)、[Codex App Server](https://learn.chatgpt.com/docs/app-server)、[Codex TS SDK 进程封装 `exec.ts`](https://github.com/openai/codex/blob/d36a3ead3c896d0552207763ef483262bce9ac73/sdk/typescript/src/exec.ts)、[Claude Code Headless](https://code.claude.com/docs/en/headless)、[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)、[pi coding-agent](https://raw.githubusercontent.com/badlogic/pi-mono/main/packages/coding-agent/README.md)、[OpenClaw Gateway 架构](https://docs.openclaw.ai/concepts/architecture)、[Hermes Agent 架构](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture)。
- 持久工作流、黑盒搜索与指标追踪：[Temporal Activity Definition](https://docs.temporal.io/activity-definition)、[Optuna Ask-and-Tell](https://optuna.readthedocs.io/en/stable/tutorial/20_recipes/009_ask_and_tell.html)、[MLflow Tracking](https://mlflow.org/docs/latest/ml/tracking/)、[TPC-DS 官方主页](https://www.tpc.org/tpcds/)。

---

> **调研与源码基线说明**：本篇合并原「数据库优化研究平台」（上篇）与「自主性能闭环」（下篇）两份方案调研（初稿完成于 2026-09-30，2026-10-08 至 2026-10-18 完成源码路径与官方文档复核）。下篇对照分析的开源代码固定于以下提交快照：`Code Factory`（`595c35e`）、`GoaLoop`（`e1ea3e0`）、`LoopX`（`5cb9e4b`）、`Raven`（`3632e60`）及本地 `Codex` TypeScript SDK（`d36a3ea`）；其余 SDK、Temporal、Optuna 与 MLflow 等能力边界依据复核当日的官方文档整理。文中提出的 `Source/Event/Finding` 数据合同、双层状态机与 `DomainPack` 接口均为基于上述公开机制推演的系统架构设计，未部署竞品或运行端到端平台实测。
