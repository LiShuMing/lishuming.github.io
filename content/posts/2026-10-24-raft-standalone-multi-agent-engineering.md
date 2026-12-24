---
title: "从 raft-source 到单机部署：把多个 coding agent 组织成团队"
date: 2026-10-24T19:30:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "raft-standalone-multi-agent-engineering"
categories:
  - 工程实践
tags:
  - Agent
  - Raft
  - 本地部署
  - 源码分析
  - 多智能体
  - TypeScript
description: "为什么同时开几个终端跑 Agent 很快就会陷入互相踩文件与“编译通过即完工”的混乱？从 raft-source 的跨运行时协作模型出发，拆解状态边界、单机化改造与分层验证实录。"
draft: false
toc: true
math: false
---

试着在同一个代码仓库里同时开三个终端窗口：左边让 Claude Code 改后端接口，中间让 Codex 补前端表单，右边再开一个会话跑构建脚本。不出半小时，人就会退化成一台手动复制粘贴的路由器。

麻烦往往接连冒出来。某个终端一关，或者临时换了个模型工具，“刚才为什么否决方案 A”“哪几个边界已经测过”就全锁在各自的本地转录文件里，接手的下一个 Agent 只能从头猜。更糟的是，两个 Agent 都觉得自己在顺手修公共类型文件，缺乏写入边界，后保存的直接把前一个没提交的改动盖掉。等到构建脚本返回 `0`，或者有人把任务标成“待评审”，大家以为已经跑通了，真正拉起服务才发现 TypeScript 配置里写着 `noEmit: true`，磁盘上连一个可执行的后端 JS 文件都没生成。

要让多个编码智能体（Coding Agent）像一支靠谱的工程团队那样配合，难点从来不在“多拉起几个模型进程”。真正需要拆开的，是把组织记忆、任务归属、写入契约和独立验证从单次模型对话里剥离出来。

这也是 [raft-source](https://github.com/botiverse/raft-source) 吸引我读源码并动手做单机化改造的原因（注：这里的 Raft 是人与 Agent 共用的团队协作工作区，与分布式系统里的同名共识算法无关）。它没有另起炉灶去替代 Claude Code 或 Codex 的底层编码循环，而是把这些异构工具放进了一套接近真实研发团队的协作结构里。人在频道（Channel）里抛出问题，不同职责的 Agent 认领任务，在消息线程（Thread）里留存讨论与交接证据，最后交付验收。

不过，读懂设计是一回事，自己能不能以可负担的维护成本长期跑起来是另一回事。下面先拆开 `raft-source` 的状态与执行边界，再沿着它的四道工程关卡，走一遍我在本地做单机模式（Standalone Mode）改造时踩到的几层暗礁。

---

## 一、把“组织账本”与“执行引擎”拆开：raft-source 的核心抽象

在单智能体工具里，“会话（Session）”就是一切。人对着一个黑盒对话框发指令，对话历史和工具状态全都绑死在那个 CLI 进程上。一旦你想让 Claude Code 写实现、让 Codex 做交叉审查，两边就没有共同的任务视图。

翻开公开镜像 [`db5e399`](https://github.com/botiverse/raft-source/tree/db5e399) 的源码，能看到 Raft 用上下两层边界解开了这个死结。

上层是一本独立于模型的组织账本。服务端在 `packages/server/src/db/schema.ts` 里持久化了每个 Agent 的固定身份、运行时（Runtime）配置、会话映射和所在机器信息。`channelAgents` 与 `channelHumans` 把人和智能体放在同一套频道成员体系里管理，所有上下文讨论通过 `parentMessageId` 串成结构化线程。每个 Agent 的岗位职责（`agents.description`）则在拉起任务时经由 `drivers/systemPrompt.ts` 动态注入。这样一来，就算底层换了模型或重启机器，任务的来龙去脉、负责人和讨论记录依然留在频道线程里。

下层是保留工具原生差异的驱动接口。Raft 并不打算让 Claude Code 和 Codex 互相读懂对方的本地会话文件，而是只在任务交接面上做最小对齐。在 `packages/daemon/src/drivers/types.ts` 中，`RuntimeDriver` 只抽出了四个核心钩子：`spawn()`、`parseLine()`、`encodeStdinMessage()` 与 `buildSystemPrompt()`，并在同目录的 `index.ts` 注册具体实现。守护进程里的 `DaemonCore` 与 `AgentProcessManager` 再借这套接口统一纳管子进程生命周期和事件流（服务端自身的翻译 Provider 等辅助功能，则直接调 OpenAI 兼容接口或进程内 SDK）。

这层边界划分得很克制。底层工具各自擅长的代码搜索、文件编辑与终端执行能力原封不动，上层团队协作却有了一本统一的台账。结合后文单机改造里引入的嵌入式 PostgreSQL 引擎 `PGlite`，这套“共享关系型账本 + 异构 CLI 驱动”的协作拓扑可以收拢成下面这张图：

![Raft 单机多智能体共享关系型账本架构：人类编排方与异构 Worker Agents 围绕嵌入式 PGlite 持久化的 Channels 线程、Tasks 乐观锁工单及内存 Worker Leases 协同运转](/images/diagrams/gpu-agent-raft-ledger.svg)

---

## 二、横向坐标：执行工具、编排框架与协作工作区各管哪一段？

看清了 Raft 自己的切分方式，不妨退一步，把它放到整个生态里定位。把多个 Agent 组织起来并不是只有这一种做法，决定自建协作服务之前，先沿着“代码在哪里跑、状态归谁存、交接怎么定”三个维度，把常见方案放在同一张表里对齐：

| 方案类别 | 代表项目 / 产品 | 核心职责边界 | 留给工程团队自己补齐的部分 |
| --- | --- | --- | --- |
| **原生编码 CLI 与内建团队** | [Codex CLI](https://developers.openai.com/codex/cli/) / [Cloud](https://developers.openai.com/codex/cloud/)、Claude Code（含 [Subagents](https://code.claude.com/docs/en/sub-agents) 与实验性 [agent teams](https://code.claude.com/docs/en/agent-teams)） | 直接读写仓库与跑命令；单生态内支持子代理隔离上下文或同构实例通信 | 跨异构工具（如 Claude + Codex 混编）时缺乏统一的外部任务认领与留痕台账 |
| **云端并行开发沙箱** | Cursor [Cloud Agents](https://cursor.com/docs/cloud-agent)、Cognition Devin（及[收购 Windsurf](https://cognition.com/blog/windsurf) 后的 IDE 协同布局） | 在云端隔离虚拟机中后台并行跑多个任务，解放本地算力与在线要求 | “多个沙箱同时跑”不等于团队协作；跨任务的接口对齐、冲突合并与验收仍靠人工串联 |
| **应用级智能体开发 SDK** | OpenAI [Agents SDK](https://developers.openai.com/tracks/building-agents)、[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)、[LangGraph](https://docs.langchain.com/oss/python/langgraph/overview)、[CrewAI](https://github.com/crewAIInc/crewAI)、[OpenHands](https://github.com/OpenHands/OpenHands) | 提供代码级的控制权交接（Handoffs）、护栏（Guardrails）、状态图持久化与追踪（Tracing） | 需要开发者自己用代码搭建交互界面、频道结构、持久身份与审批闭环 |
| **角色化软件工程编排** | [MetaGPT](https://github.com/FoundationAgents/MetaGPT)、[ChatDev](https://github.com/OpenBMB/ChatDev) 2.0、[Microsoft Agent Framework](https://learn.microsoft.com/en-us/agent-framework/overview/) | 用产品、架构、研发等角色与标准作业程序（SOP）驱动多步产物生成 | 预设流水线在高度探索性的存量大仓库排障与局部重构中往往需要大幅裁剪 |
| **个人常驻跨入口助手** | [OpenClaw](https://openclaw.ai/blog/introducing-openclaw)（[开源仓库](https://github.com/openclaw/openclaw)） | 跑在个人设备上，打通日常聊天软件入口，保持个人助手的跨端连续性 | 侧重个人单线助理体验，而非多角色代码仓库分工与评审流转 |
| **跨运行时协作工作区** | **[raft-source](https://github.com/botiverse/raft-source)** | 把异构编码 CLI 接入人与 Agent 共用的长期频道，用认领、线程与投递记录维持分工 | 需要自行承担中心服务部署、运行环境适配以及人工写入隔离与验收规范 |

从这张表里能得到一个很务实的选型准绳。如果日常研发在单一工具里就能闭环，比如纯用 Claude Code，把自带的 Subagents 用好就够了，没必要额外背一套服务端架构。只有当你确实想让异构编码引擎（例如 Claude Code 搭 Codex）、多台执行机器和人类开发者在长期演进的项目里共享任务归属与交接记录时，Raft 这类协作工作区才站到甜点位上。

---

## 三、从管好一个 Agent 到管住一群 Agent：源码里的四道工程关卡

把多个 Agent 拉进同一个频道只是开头。顺着 `raft-source` 的核心模块继续往下读，会发现要把零散的模型调用变成可控的工程协作，代码里必须依次跨过四道关卡。

### 1. 身份常驻与会话续接：进程活着不代表能接活

先看单个 Agent 的生命周期。后台进程还在不在？服务重启后是接着上回的上下文继续聊，还是另起一局？如果它正埋头改代码，频道里又有人 `@` 它，这条新消息该怎么处理？

Raft 把“Agent 的长期身份”和“某次具体的运行时 Session”拆开存。服务重启时先尝试恢复既有会话，只有显式重置时才切到新会话，这样工作目录和频道成员身份不会随一次对话结束而丢掉。对于“正在忙却收到新消息”的尴尬局面，各驱动会声明自己支持的恢复能力、上下文压缩（Compaction）与忙时投递策略。其中 `busyDeliveryMode` 分了三档：直接塞进运行中的输入流（`direct`）、转为通知提醒（`notification`），或者暂不打扰（`none`）。

这套设计把一个常被忽略的事实摆在了台面上：在多智能体系统里，“进程活着”“消息已投递”和“任务真正干完”是三件不同的事，每一层都得有独立的确认信号。

### 2. 启动上下文与跨会话记忆预算：给 `MEMORY.md` 装上限流阀

解决了单个进程的生死与续接，下一个麻烦是长周期协作里的上下文失控。要么新开会话后前情全丢，要么把历史记录一股脑全塞进提示词，直接撑爆上下文窗口。如果等到 CLI 子进程真正启动、模型接口报错才发现超限，既慢又浪费资源。

在 `packages/daemon/src/drivers/claudeInputBudget.ts` 里，守护进程（Daemon）在拉起命令行之前加了一道轻量级预检。默认上下文上限设为 `200,000` tokens（匹配特定长窗口模型名时放宽到 `1,000,000`），同时固定预留 `32,000` tokens 余量。预检不调分词器，而是按可见文本的 UTF-8 字节数除以 `3` 向上取整做快速估算，一旦超限就在启动进程前直接抛出 `INPUT_TOO_LARGE` 快速失败。

跨会话记忆注入则由 `startupMemoryBlock.ts` 负责，思路是“只注新局、不截原件”。只有服务端显式开启 `constructedWakeContext` 且本地没有禁用时，才为**全新启动**的会话注入 `MEMORY.md` 的头部摘要。恢复既有会话时会直接跳过这一步，防止重复塞入上下文；而且预算裁剪只作用在注入视图上，不会改动磁盘上的原文件。顺着这个机制来写记忆文件，最省心的办法就是只把 `MEMORY.md` 当成精简的索引目录，记下任务 ID、关键架构决定、证据文件路径和下一步动作，每次唤醒后再去现场查分支、进程这些随时会变的状态。

### 3. 权限幻觉：别把状态机里的 `in_review` 当成安全门禁

上下文和记忆管住了，另一个更隐蔽的坑藏在权限里。多人多 Agent 混编时，看到界面上有个“评审中（`in_review`）”状态，很容易产生错觉，以为高危操作都有人守着。

但顺着源码把权限链路走完，会发现三层门禁的松紧差得很远：

- **平台与凭证层**：服务端在 `routes/internalAgentApi.ts` 中会对第三方集成登录这类平台动作返回 `approval_required`，交由 `actionCardsService.ts` 里的 `prepareActionCard()` 与 `executeActionCard()` 渲染审批卡片。Daemon 侧则通过绑定本地回环来源的代理代发请求，不让 Agent 子进程直接拿到中心服务的原始凭证。
- **底层 CLI 执行层**：一旦进入本地仓库干活，为了不让无人值守循环卡在终端确认提示上，`codex.ts` 默认配了 `approvalPolicy: "never"`，`claudeLaunch.ts` 直接传了 `--permission-mode bypassPermissions`。
- **任务流转层**：`taskService.ts` 里的任务虽然沿着 `in_progress → in_review → done` 走，但代码里并没有给 `in_review` 绑上“必须由人类管理员点击通过”的硬锁，任何拥有频道写权限的成员都能推动状态流转。

看清这三层边界，实操纪律就很清楚了：不能指望界面上的状态标签替你守门。开跑前必须先定好谁写代码、谁做独立验证、谁有资格把任务标成 `done`，验收也只认真实的 Git Diff、测试输出和失败日志。

### 4. 认领防重与注意力路由：锁住了工单，锁不住共享文件

等到频道里同时站着好几个待命的 Agent，最后一道关卡就浮出来了：怎么防止大家一窝蜂抢同一张单子，或者一句闲聊把所有 Agent 全唤醒空耗 Token？

工单防抢靠的是版本号乐观锁。每次认领或改派都要带上当前版本号（Revision），数据库只放行版本号没变的那一次更新，后到的并发请求直接被挡回去。具体实现在 `packages/server/src/services/taskService.ts` 里，通过 `claimTaskDetailed()`、`claimTask()`、`unclaimTask()` 和 `assignTask()` 管理认领与改派，交接则配合改派接口和关联线程回复完成。

消息降噪则是把“能看见”和“该醒来”拆开管。`mentionDeliveryOccurrences` 记录服务端派发决策、Daemon 接收、确认（Ack）以及终止错误。`threadFollows` 则把“谁能看到频道消息”与“谁订阅了这个线程需要被实时唤醒”分开，不在关注列表里的 Agent 不会被无关讨论反复拉起。

但工单锁有一个天然盲区：数据库锁住了 Task A 和 Task B，文件系统里却没人替你锁住共享的工作树。就在我准备动手改本地单机部署代码时，随手敲了句 `git status`，发现工作区里已经躺着 19 个改了一半的运行时表单相关文件。如果这时直接放两个 Agent 进去自由发挥，这些存量改动很快就会被搅乱。所以多 Agent 并行只有两条路：要么用独立的 Git Worktree 做物理目录隔离，要么在认领任务之初就把可写目录白纸黑字锁死。像我这一轮改造，就把写入范围严格限制在桌面环境配置、`standalone` 目录、构建脚本和 `workerPool` 里，对那 19 个存量改动原封不动。

认领之后，领走任务的进程还要靠心跳续租（`Lease` TTL）定期报平安，一旦失联超时就把工单回收重入待领池。把版本号乐观锁（`Revision` CAS）、启动预算快检、心跳续租和跨引擎交接串在一起，单个任务在崩溃和异常下的完整流转如下：

![多智能体任务认领与 Worker Lease 崩溃恢复状态机：任务经前置依赖就绪进入 Ready，由 Revision CAS 原子认领并绑定 Lease 心跳续租；进程失联自动过期回收重入待领池，超预算或耗尽重试则转入 Failed](/images/diagrams/gpu-agent-raft-lease-lifecycle.svg)

---

## 四、单机化改造实战：砍掉重型外部依赖，逐层击穿“假构建”陷阱

摸清了上面的协作机制，接下来就得面对落地成本。原版公开镜像的 `./raftdev start` 默认是一套云原生重型全家桶，要同时拉起 PostgreSQL、Redis、对象存储、Server、Web 前端和 Daemon。如果只是个人或小团队日常调度几个本地 Agent，光伺候这套基础设施的心智负担就已经超过收益。

于是我在本地工作区基于单机模式（Standalone）分支做了一轮改造与验证。整个过程像剥洋葱，把“看着能跑”和“真能交付”之间的四层断层逐一露了出来。

### 第一层：用嵌入式 PGlite 与内存租约替代外部数据库和缓存

单机化的核心思路，是把原本散在外部中间件里的状态收进单进程和独立本地目录：

- **持久化数据收归 PGlite**：我在本地 `standalone/config.ts` 里把数据库连接指向 `pglite://...`，让 `db/index.ts` 加载嵌入式 PostgreSQL 引擎 PGlite，并由 `db/pgliteMigrations.ts` 自动跑完建表迁移。上传附件与签名密钥（Signing Key）也一并收进本地状态目录，同时主动清空环境变量里残留的云端数据库、对象存储与通知配置，避免本地实例误连远端资源。
- **协调状态退化为内存表**：原本靠多实例共享存储维持的连接租约（Lease）、唤醒锁和在线活跃状态，在单 Server 前提下直接放进 `standalone/localReplicaStateStore.ts` 的进程内存 `Map` 里，重启后按需重建即可。
- **保留中心与执行机分离能力**：控制面缩成单机后，执行任务的机器依然可以按需外接。`standalone/remoteComputerRoutes.ts` 在登记远程节点和下发 Runner 时，会核验包名、体积与 SHA-256 校验和；执行端 `daemon/src/standaloneRemote.ts` 先用 `setup` 走浏览器设备授权，再用 `start` 复用已批准的机器凭证。这也顺带划清了日后的备份边界：只备一份 PGlite 数据库不够，上传文件、签名密钥、机器接入凭证和各 CLI 的原生会话目录各有归属，缺一不可。

### 第二层：修补启动预检副作用与桌面端环境身份串台

中间件收拢完，真正跑单机启动链路时，很快又抓到了两处状态污染问题：

1. **未检查前端产物就提前落盘写密钥**：旧版入口还没确认前端静态页面 `index.html` 在不在，就先调了 `configureStandalone()`。结果只要忘记先编前端包，进程虽然报错退出了，磁盘上却已经建好了一半的空状态目录和签名密钥。我改写了 `standalone/startup.ts`，把前端入口可读性检查前置，缺失时直接提示构建前端或设置 `RAFT_STANDALONE_WEB_DIST` 并退出。配套的 6 项配置、预检与路由测试（包含子进程验证非零退出码且零目录残留）全部通过。
2. **桌面壳切换环境时的旧缓存串台**：`packages/web/src/desktopRuntimeEnvironment.ts` 原本只靠一个递增数字 `generation` 辨认环境身份。共用本地存储切到不同目标地址时，很容易拿着旧状态连上新后端。修复后，环境身份键改为同时比对环境 ID、前端地址、API 地址、Socket 地址与 `generation`，升级后自动清一次旧数字缓存并触发重登，34 项关联单测全部跑通。

### 第三层：填平 `noEmit: true` 构建空洞与 Worker 加载器冲突

前两层修完，紧接着碰上了整轮改造里最典型的一次“命令成功不等于产物可用”。

原本仓库里的 `standalone:build` 跑得很顺，依次编出了 Daemon、Runner 包和 Web 前端，唯独漏掉了最核心的独立 Server。点开 Server 的构建配置一看，它确实调用了 `tsc`，但 `tsconfig` 里赫然写着 `noEmit: true`。也就是说，编译器只做静态检查，根本不往磁盘写任何 JavaScript 文件；之前在开发环境能跑起来，全靠源码模式下的即时加载器撑着。

为了让 Server 脱离源码加载器独立运行，我写了一份实验构建脚本 `scripts/build-standalone-server.mjs`。它顺着入口递归遍历依赖图，重写相对路径的 JavaScript 导入后缀，把静态引用的 Worker URL 一并纳入编译图谱，再把数据库迁移脚本和版本元数据拷到全新输出目录。编完做了一遍静态可达性审计：共生成 709 个模块，从主入口递归解析出的 706 个 JS 模块相对导入全部闭环，多出来的 3 个正好来自静态 Worker URL 分支。

可把编译产物拿去跑后台工作线程池（Worker Pool），马上又冒出第二个坑。`services/workerPool/workerExecutor.ts` 拉起子线程时，原本不管入口格式，一律往启动参数里塞 `--import @oxc-node/core/register` 源码加载器。一旦换成编译后的纯 JS 产物，这个多余的参数在脱离开发依赖时会直接报错退出。我把分发逻辑改成按入口后缀分流：`.ts` 入口保留开发态加载器，编译后的 `.js`、`.mjs`、`.cjs` 入口直接继承父进程参数。用纯 Node 实测编译产物，从 Worker 注册、双向消息往返、业务抛错到模拟线程崩溃后自动拉起恢复都跑通了，实测回传的 `process.execArgv` 也是干净的 `[]`。

### 第四层：临门一脚撞上宿主机 `GLIBC_2.27` 硬墙

走到这里，手里已经握着 709 个模块构建闭环、40 项单测全绿以及 Worker 崩溃恢复实测通过的记录，很容易觉得单机版已经大功告成。但按照端到端验收的规矩，我在全新状态目录和随机本地端口上真正拉起编译后的 `standalone.js` 时，现实很快泼了盆冷水。

服务还没走到 HTTP 端口监听就直接退出了。报错指向图像处理原生依赖 `sharp`，它要求宿主机提供 `GLIBC_2.27`，而这台实验机的底层 C 库还停在老旧的 `glibc 2.17`，本机 Node 版本也是 `22.18.0`，低于仓库要求的 Node `24`。另外，当前的实验构建脚本用 `transpileModule` 做单文件转译（只把单个 TS 文件翻成 JS，不跑全仓严格类型检查），外部 `node_modules` 也还是通过符号链接复用本地工作区安装，产物标记为 `compiled-workspace`。

这一脚踩下去，刚好把系统工程里一条很朴素的道理钉实了：静态模块完整、局部线程跑通、HTTP 服务成功监听，以及打成跨机器可搬运的独立安装包，是四道各自独立的验收门禁，哪一道都不能替下一道背书。

---

## 五、把多个 Agent 用成真正团队的实战纪律

回头看这一路从读源码到单机改造的折腾，不管用 Raft 还是换别的编排工具，想让多个 Coding Agent 真能搭把手而不是越帮越忙，有四条纪律得在动手前先立好：

1. **任务认领必须绑定“物理写入契约”**：人在频道派活时，先写明目标、禁改边界和验收命令。让 Claude Code 写功能、让 Codex 做审查或补测时，要么用 Git Worktree 拆开物理目录，要么明确锁定各自能改的子目录列表，不让两个活跃 Agent 同时写同一批文件。
2. **交接记录只认“四要素证据包”**：上下游交接或提请人工评审时，不能只丢一句“已完成，请查收”。任务线程里必须写清代码改动位置、当前分支或进程状态、实际跑过的验证命令与输出，以及尚未覆盖的边界（就像上面如实区分“Worker 线程已打通”和“`sharp` 卡在 `glibc 2.17` 还没监听 HTTP”）。
3. **跨会话记忆做减法**：把 `MEMORY.md` 压在目录索引的体量，只留长期有效的架构决定和文件路径。进程存活、端口号、分支状态这类随时在变的事实，一律要求 Agent 唤醒后现场跑命令核实。
4. **先打通最轻量的控制面连接，再考虑重打包**：比如后面要把日常用的 Mac 接进来，最省力的做法是先让本地桌面或 Web 控制台连上跑在达标 Linux 环境（满足 Node 24 与 `GLIBC_2.27+`）上的单机中心，重计算和工具执行留在远端 Runner。等认证握手、目录搬迁和备份恢复演练全跑熟了，再去掂量值不值得用 Electron 或 Tauri 打包全本地一体化安装程序。

接下来要做的事也很明确。先在满足 `glibc` 和 Node 24 条件的机器上跑通完整的 HTTP 启动与备份恢复闭环，再拉进自己的数据库实验仓库里做一轮 Claude Code 加 Codex 的真实双引擎分工实验。把环境维护成本、线程沟通开销和人工审阅耗时全算进总账，看看这套“人定契约、多 Agent 分工留痕”的协作方式到底能换回多少实打实的效率。

---

> **源码与实验基线说明**：文中上游架构分析基于公开镜像 [`botiverse/raft-source`](https://github.com/botiverse/raft-source/tree/db5e399) 快照 `db5e399`（Release `v1.21.23-source.1`，采用 FSL-1.1-ALv2 源码可见协议，按版本导出且不接收外部 PR）；单机模式（Standalone）改造与构建验证基于本地工作区提交 `849d036`，实验记录截至 **2026-10-24**。
