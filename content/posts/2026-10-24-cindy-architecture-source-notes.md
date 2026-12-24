---
title: "工程｜Cindy 输入法：多引擎事务架构与本地定制改造"
slug: "cindy-architecture-source-notes"
date: 2026-10-24T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
aliases:
  - "/2026/10/24/cindy-company-local-build-notes/"
categories:
  - AI Infra
tags:
  - Cindy
  - Electron
  - Agent
  - Codex
  - Pi
  - TypeScript
  - Security
  - 源码分析
  - Engineering Practice
description: "从桌面多引擎 Agent 客户端的四个核心矛盾出发，拆解 Cindy 的特权隔离、两阶段输入事务、会话编排恢复与四维模型选路架构，并完整复盘基于原版主干接入公司模型网关、用启动快照门禁收敛九项后台能力及运行核验抓出三条旁路的工程实践。"
draft: false
toc: true
math: false
---

一开始我想给自己搭一个边界干净的本地编码工作台。需求其实挺克制。界面上我想留着多项目任务侧边栏、历史恢复、工具审批，以及按需触发的截图、键鼠和浏览器控制。底层执行引擎只留 Codex 和 Pi（按环境约束排除 Claude Code），统一接公司内部的 Anthropic Messages 兼容接口。至于云账号、插件市场、全局语音唤醒、外设灯效和使用统计这些后台常驻能力，全部默认关闭，只在设置页留个显式开关。

最开始我动过另起炉灶的念头，试着自己写了一套极简聊天壳。用 Electron 画个输入框，回车时拉起底层 CLI，把标准输出流式渲染成气泡再写进 SQLite，两百行代码很快就能跑起来。

可真拿这个小壳子写几天真实代码，麻烦马上接踵而至。浏览器窗口里要渲染外部网页、第三方仓库和不可信的模型输出，如果前端直接拿着文件、子进程和 API 密钥权限，一次前端注入就能打穿宿主机。底层 Agent 正在改文件时，我顺手追问一句插话（Steer）、点击停止，或者子进程恰好在发送时崩了，要是点下回车就落库，界面就会出现“气泡还在、底层压根没收到”，重试时又容易发重。更绕的是多引擎选模型：用 Codex 去跑公司网关上的 DeepSeek，下拉框里一个名字背后其实拧着执行引擎、传输协议、凭证注入位置和上游型号四个独立维度。合上电脑再掀开，界面卡片、SQLite 记录和 Codex/Pi 各自落盘的原生会话文件（Transcript）各自一套生命周期，到底该听谁的？

把消息排队、运行中插话、工具审批弹窗和崩溃后的未闭合轮次恢复全重写一遍，实在太容易埋下隐蔽的状态机 Bug。于是我退回 [Cindy](https://github.com/makecindy/cindy) 的原版生产主干做减法。前半篇顺着一条消息的生命周期，把 Cindy 怎样消化上面这四个矛盾拆清楚；后半篇复盘我怎么在不碰核心状态机的前提下，完成目录隔离、公司模型接入、九项能力收敛，以及在实机核验里抓出三条后台旁路的全过程。

---

## 一、特权边界：界面只表达“我想做什么”，Main 决定“能不能做”

在 Electron 应用里，目录切分基本就等于权限切分。Cindy 用 pnpm Workspace 管理单仓：`apps/desktop` 是桌面端，`apps/mobile` 是手机端，`packages/` 放与宿主解耦的编排、模型目录、调度和远程协议。单看 `apps/desktop` 内部，代码被严格拆成了 `Renderer`、`preload`、`Main` 和 `shared` 四块。

![Cindy 客户端的进程、编排、引擎和存储边界](/assets/images/cindy-source-notes/architecture.svg)

*箭头表示主要依赖和请求方向；Agent 产生的事件流会沿宿主桥反向推回界面。右下方的模型推理运行在远端或外部服务上：“本地运行 Agent”指的是本地宿主掌控工具与会话，不代表大模型离线推理。*

之所以切得这么死，是因为聊天窗口里渲染出来的东西天然不可信。模型吐出的 Markdown、内置预览打开的网页、插件渲染的卡片，全活在 Renderer（浏览器渲染进程）里。所以 Cindy 把所有带副作用的资源都收归 **Main（主进程）** 持有，包括窗口管理、子进程拉起、本地文件读写、SQLite 数据库、密钥读取和网络代理。Renderer 只管 React 视图、表单输入和随时可丢弃的内存缓存。它想做任何宿主机操作，都得穿过 `preload/preload.ts` 暴露的窄接口，走进程间通信（Inter-Process Communication，IPC）向 Main 提出请求。

翻开 [`trustedAppRenderer.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/security/trustedAppRenderer.ts)，能看到这道防线是怎么卡死的。一条特权 IPC 消息到达 Main 时，宿主不会轻信前端传上来的“我是主窗口”字段，而是直接验 Electron 底层持有的 `sender`、`senderFrame`、顶层 URL 和已登记的应用窗口表。确认身份无误之后，业务代码才会继续查路径权限、归属权和审批状态。就算内嵌网页或模型输出试图伪造前端调用，也摸不到宿主系统权限。

看懂“前端只发意图、Main 持有实体”，后面做本地裁剪就能少踩大坑。应用从 [`src/main/index.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/index.ts) 起步，先敲定运行配置（Profile）、日志和环境清理，再交给 [`bootstrap-electron.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/bootstrap-electron.ts) 逐个接好窗口和后台服务。

这就带来一个很现实的约束：**在 React 里藏掉某个设置页，不等于关掉了这项功能**。只要 Main 里的定时器、窗口回调、系统睡眠唤醒钩子或硬件助手还在照常启动，后台照跑不误。反过来，要是图省事直接把 Main 里的 IPC 处理函数删掉，事情也不妙：原版 React 组件挂载时会调同步阻塞读取（`sendSync`），主进程不回复，整个前端界面就会直接卡住。想不动原版界面就把功能收干净，必须三步齐上：Main 停掉后台服务、设置项切回关闭态，同时保留无副作用的空状态响应。

---

## 二、输入事务：为什么点下“发送”不能直接调 CLI？

设想这样一个常见场景：你正让 Agent 重构一个模块，看了一半觉得方向偏了，赶紧敲一句补充说明按回车；或者干脆点“停止”，改两个字重发。如果前端刚点下发送就往数据库写死一条消息、同时往子进程管道塞文本，只要撞上上一轮没收尾、权限弹窗被拒或者进程异常退出，界面上的对话记录就会和底层引擎实际收到的上下文对不上号。

为了管住这种异步竞态，Cindy 在 Main 侧加了一层 [`AgentInputCoordinator`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/maker-ipc/agent-input-coordinator.ts)，把“发送消息”做成了一次受控的**输入事务（Input Transaction）**。

把整条发送主链和异常分支画在一起，能看到 `AgentSessionHandle.send` 刚好把一次提交劈成两段语义截然不同的区间：

![Cindy 两阶段输入事务与派发接受边界](/images/diagrams/app-cindy-input-transaction.svg)

*跨过 `AgentSessionHandle.send` 之前若发生异常，协调器直接回滚队首，原样恢复输入框与附件。跨过边界后再遇中断，则转入会话内运行态异常轮次，避免草稿丢失或静默重发（可打开[交互式流向图](/diagrams/app-cindy-input-transaction.html)切换正常提交、边界前回滚与边界后异常三条路径）。*

读 [`session.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/packages/maker-core/src/session.ts) 和 `maker-ipc/register.ts` 里的 `sendToSessionInternal` 时，最关键的就是图里标出的**派发接受边界**。产品层接下请求（`onAccepted`）和底层引擎真正接手这轮输入，并不是同一刻。只有 `Session.send` 走完 `dispatchSend`、预留好轮次并通过授权检查，最终调底层 `handle.send` 成功返回，消息才算真正跨过了边界。

划清这条线之后，各种打断和重试就都有了干净的账本规则：

| 用户动作 | 跨过接受边界前（仍在协调队列） | 跨过接受边界后（底层引擎已接手） |
| --- | --- | --- |
| **普通发送** | 按序排队；若环境准备或鉴权失败，直接回滚队首，不留脏历史 | 进入正式轮次，等待引擎流式事件驱动状态更新 |
| **运行中插话** | 暂存为待发条目；若底层引擎拒绝插话，原样退回待发区 | 交由引擎与当前轮次合并处理 |
| **点击停止** | 暂停队列继续下发，保留用户已敲好的待发草稿 | 向引擎发送中止信号（Abort），等边界收尾后释放调度锁 |
| **编辑 / 撤回** | 允许直接修改或移除尚未下发的排队条目 | 已进入引擎上下文的历史不再篡改 |
| **失败重试** | 无需复制消息，恢复排队状态即可 | 需结合失败阶段决定续跑还是开启新轮次，防止重复执行副作用 |

顺手提一句，这套协调器不只是给主聊天框用的。定时任务、自动化伙伴（Partner）和外部消息渠道也共用这个入口，不管消息从哪来，排队、回滚和中断语义都是同一套。

---

## 三、会话编排与崩溃恢复：Maker、双层 ID 与轮次账本

跨过输入协调器再往下走，就进了与 Electron 完全解耦的编排核心 `packages/maker-core`。里面立着三个核心角色：

- **[`Maker`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/packages/maker-core/src/maker.ts)（总调度室）**：按引擎类型（`AgentKind`）管注册表。启动新会话时，它结合工作目录、本地或远端位置和启动参数拉起实例，把宿主准备、进程启动、元数据落库和异常清理串成一条链。
- **[`BaseAgent`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/packages/maker-core/src/agents/base-agent.ts)（引擎适配器）**：给 Claude Code、Codex、Pi 套上统一的会话句柄（Handle）和事件流接口，并用能力声明（Capabilities）诚实暴露差异。比如某个引擎不支持热切换，上层就顺势置灰入口，不硬调报错。Desktop 侧的 `main/maker-host/` 则靠依赖注入，把具体的二进制路径、环境变量、鉴权桥和 MCP 工具装配进去。
- **`Session`（单次运行管家）**：拿着当前活跃句柄、轮次状态机和权限上下文，把底层吐出来的增量文本、工具调用和报错翻成统一的产品层事件。

顺着编排层读代码，有两处很值得留意的工程细节。第一处是**半途启动失败后的孤儿进程清理**。假如 `Maker.createSession` 已经拉起了 Codex 子进程，紧接着写本地数据库却报错了，要是只回滚数据库事务，后台就会留一个没人管的孤儿进程。所以 `Maker` 在创建链里写了逆向补偿：后面任何一步失败，立刻关闭已启动的句柄并触发失败钩子；要是底层进程还没确认退出，宿主会维持运行态保护，避免状态失联。

第二处是**双层 ID 映射**。Cindy 侧边栏里的任务有自己的产品级 ID，底层跑的 Codex Thread 或 Pi Session 也有各自原生的会话标识，两边通过 `sdkSessionId` 等字段对上号。把产品生命周期和底层 CLI 会话文件解耦之后，做归档、恢复原生上下文或者删除本地记录，才不会互相卡死。

桌面客户端随时可能撞上合盖休眠、强退或崩溃，持久化账本就是在这里兜底的。Cindy 在 `main/localDb/` 下用 SQLite 配 Drizzle ORM 存本地状态，通过 [`DesktopSessionStorage`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/maker-host/session-storage.ts) 对接编排层。

第一次翻 `sessions` 表时，我差点踩进一个命名陷阱：看到 `sessions.status` 写着 `active`，下意识以为“此刻有个 Agent 正在后台跑”。其实源码注释写得很明白，这个字段只管侧边栏卡片的归档状态：`active`（正常展示）、`archived`（已归档）、`deleted`（已删除），跟后台有没有子进程在干活没关系。

客户端真正识别“哪个任务上次半途腰斩了”，靠的是**轮次账本与存活进程的差集**。如果库里某条会话留着“轮次已开始、还没写结束标记”的记录，内存里又找不到对应的活跃子进程，就说明它在上一轮中途断掉了。冷启动时，`sessionActiveTurn.ts` 会扫出这类未闭合轮次，`interruptedResumeCandidates.ts` 据此在界面上询问要不要恢复。要是在运行期间突然中断，则由 `maker-ipc/interruptedTurnAutoResume.ts` 判断错误类型，再送回前面的 `AgentInputCoordinator`，决定自动续跑还是交给人接手。

与此同时，SQLite 只记 Cindy 自己的产品账本；Codex 的本地目录、Pi 的转录文件、MCP 配置和系统钥匙串里的凭证各归各处。正是看到这套跨重启的中断恢复和双层会话对齐做得这么细，我才下定决心留着原版主干，不去动 `Maker` 状态机和核心表结构。

---

## 四、模型选路与外围边界：四维路由与定制切入点

在单模型工具里，下拉框选个名字就能发请求。到了多引擎客户端里，点选一个模型背后其实要对齐四个互相独立的维度：

1. 走哪条连接和凭证（官方订阅登录、企业网关，还是自填 API Key）？
2. 上游推理型号叫什么（例如网关侧真实的 `bailian/deepseek-v4.1-flash`）？
3. 走什么传输协议（OpenAI Responses 协议，还是 Anthropic Messages 协议）？
4. 由哪个 Agent 引擎驱动工具循环（Codex 还是 Pi）？

拿我这次的需求举个例子：界面上选 Codex 引擎，后端配公司内部的 Anthropic Messages 兼容网关。这时“选 Codex”只决定了本地由谁来跑读写文件和终端命令的循环，真正发出去的推理请求完全可以落到非 OpenAI 模型上。

Cindy 把这套选路逻辑拆在了三层：跨端共享的模型元数据放在 [`packages/model-providers`](https://github.com/makecindy/cindy/tree/b1d73b1f79ae812d0950c632db4785b1f06d48e7/packages/model-providers)，桌面端汇总可用清单在 `maker-host/active-catalog.ts`，发请求前的路由拍板集中在 [`provider-route.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/maker-host/provider-route.ts)。更关键的是，Codex 和 Pi 拿凭证、做协议转换的方式并不一样：

- **Codex 走本地回环（Loopback）代理桥**（[`codex-proxy-host.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/maker-host/codex-proxy-host.ts)）：Codex CLI 启动时只拿到一个指向本机 `127.0.0.1` 的代理地址和占位 Key。它发出 OpenAI Responses 请求后，Main 里的本地代理拦下流量，靠 `responses-anthropic-bridge` 转成 Anthropic Messages 格式，再贴上真实网关密钥发给上游。子进程本身碰不到真实密钥。
- **Pi 的自定义模型走原生配置注入**（[`pi-host.ts`](https://github.com/makecindy/cindy/blob/b1d73b1f79ae812d0950c632db4785b1f06d48e7/apps/desktop/src/main/maker-host/pi-host.ts)）：用官方订阅时 Pi 也能走宿主代理。但接自定义 API Key 供应商（自带模型，Bring Your Own Model，BYOM）时，`buildPiNativeProvidersFromConfigs` 会拼好 Base URL 和模型列表。随后它把真实密钥放进子进程的独立环境变量里，通过 `apiKeyEnvVar` 交给 Pi 原生运行时直连。

把这两条路摊开对比，很多故障一眼就能定位：下拉框里压根没模型，八成卡在 `active-catalog` 初始化或引擎能力探测；选得出来却报鉴权失败，问题多半出在 `provider-route` 或本地代理桥的请求头拼装。

顺着“前端意图 → 输入协调器 → Maker/Session → 模型路由 → SQLite 账本”这条主干往外看，仓库里其他庞杂模块其实都是挂在宿主上的外围扩展：

| 扩展方向 | 核心模块位置 | 架构角色与边界 |
| --- | --- | --- |
| **本地工具与电脑控制** | `main/mcp-integrations/`、`packages/lizi-mcps`、`browser-control-runtime` | 由 Main 统一装配权限与审批，供 Agent 在轮次内按需调用文件、终端与浏览器 |
| **插件体系** | `main/plugin-market/`、`packages/cindy-tools` | 市场浏览、本地已安装插件运行与权限记录分层管理；关掉在线市场不影响存量本地工具 |
| **多 Agent 协同与定时任务** | `packages/orca-workflow`、`packages/maker-scheduler` | 在主任务链里扮演另一类输入源，复用相同的会话编排与恢复机制 |
| **跨设备与远端执行** | `apps/mobile`、`packages/device-link`、`maker-remote-ssh` | 手机远控桌面改变的是“谁发指令”；SSH 远端执行改变的是“CLI 跑在哪台机器上” |
| **系统常驻与外设集成** | 语音、外设监听（如 WorkLouder）、菜单栏与灵动岛相关 Main 服务 | 往往在启动、窗口唤醒或睡眠恢复时独立自启，裁剪时必须逐一排查生命周期入口 |

全景摸透以后，本地定制在哪里下刀就很清楚了。我完全不需要动 `AgentInputCoordinator`、`Session` 或 SQLite 核心表，只需要卡住三个咽喉位置：独立数据目录（Profile）、目录与路由注入、以及启动快照门禁。如果想顺着源码自己走读一遍，按这五步看最省力：

1. `main/index.ts → bootstrap-electron.ts`：看应用启动时如何确定数据目录并拉起后台服务；
2. `ChatInput.tsx → preload/preload.ts → maker-ipc/register.ts`：看一次敲击回车如何跨过进程隔离墙；
3. `agent-input-coordinator.ts → maker.ts → session.ts → base-agent.ts`：看输入事务如何切分排队回滚与引擎执行；
4. `active-catalog.ts → provider-route.ts → codex-proxy-host.ts / pi-host.ts`：看模型名称如何落地成真实的协议转换与鉴权请求；
5. `session-storage.ts → localDb/sessionActiveTurn.ts`：看客户端如何靠持久化账本找回中断现场。

下面顺着这三个切入点，进入实际的本地改造和排障。

---

## 五、本地改造（上）：目录隔离、公司模型接入与三关排障

在原版主干上做减法，好处是 Electron、preload、React、SQLite、`Maker` 编排器和原有任务生命周期都能原样复用。服务端代码、协议白名单、数据库迁移（Migration）和自动更新状态机一概不动，不带定制标记的普通构建也保持上游原样。

### 独立运行目录与打包自检锁冲突

为了不弄脏官方客户端的数据，定制版靠构建标记 `VITE_CINDY_COMPANY_LOCAL=1` 区分身份，启动时落到独立的 `CindyCompany` 配置目录（Profile）。它和官方发行版、以及我早期试写的精简版完全隔离，不共用 SQLite，也不自动搬旧任务或旧凭证。至于不打算用的 Claude Code，我只在二进制准备和 Agent 注册入口把它排除，不在共享源码里到处删代码。

刚把独立 Profile 接进打包流水线，打包自检（Packaged Smoke Test）就撞了一个暗坑。自检脚本原本会显式传一个临时 `--user-data-dir` 来做隔离启动，但我最初在入口处无条件覆盖成了日常的 `CindyCompany`。结果只要本机正开着日常版 Cindy，自检进程一启动就撞目录锁；更糟的是，一旦它直接复用了正在运行的实例，“自检通过”就成了假象。后来改成“只在没显式传临时目录时回落到 `CindyCompany`”，自检和日常安装才真正分开。

### 接入公司模型网关：共用上游，凭证暴露面却不同

模型接入继续沿用原版的自定义供应商（Custom Provider）、活动目录和路由链路，绝不在 Renderer 里发带密钥的请求。新增的 `main/company-local/connection.ts` 在 Main 侧读取本机已有的 `~/.config/opencode/opencode.json`，同时为 Codex 和 Pi 生成供应商描述，绑到上游型号 `bailian/deepseek-v4.1-flash`（界面显示为 `DeepSeek V4.1 Flash`）。

读外部配置时，我对 URL 做了严格校验：必须是 `https:`，精确核对主机名、端口和路径，同时拒绝带 `userinfo`、`query` 或 `fragment` 的地址。这样就算配置文件被意外改坏，公司密钥也不会被发去同名旁路端点（下文用 `https://models.corp.example/anthropic` 代指该网关基础地址；末尾的 `/v1/messages` 留给下游协议层按需拼接，免得重复贴出两个 `/v1`）。

把上一节的 Codex 回环代理和 Pi 原生注入套进这套配置，两条真实调用和凭证路径并排摆在一起，差异一目了然：

![本次个人构建中 Codex、Pi 与公司模型的两条调用和凭证路径](/assets/images/cindy-source-notes/company-model-routing.svg)

*上方是 Codex 的本地回环代理桥，下方是 Pi 的原生自定义供应商路径。两者共用同一套上游型号与凭证源，但协议转换位置和密钥暴露边界不同。*

落到安全边界上，两边确实不一样：
- **Codex 路径**把真实公司密钥始终留在 Main 进程内存里，Codex 子进程只拿到回环入口和合成占位鉴权值，它拉起来的脚本和工具碰不到真实密钥。
- **Pi 路径**复用 `buildPiNativeProvidersFromConfigs`。Main 调 `readKey` 取出密钥后，会生成一个独立环境变量名塞进 Pi 子进程的 `env`，再由模型配置通过 `apiKeyEnvVar` 引用。这意味着真实密钥进了子进程环境空间，如果任务期间跑的外部脚本读了进程环境，它的接触面比 Codex 回环代理更宽。这次我没有为了整齐去重写 Pi 底层代理，把这条真实边界记在明处，后面设工具权限才不会误判。

### 连闯三关：目录空白、本地预检拦截与上游鉴权头冲突

把 `connection.ts` 接进主干后，模型并没有一把跑通，反而在三个不同层级连踩了三脚。

第一关是**安装后模型下拉框一片空白**。起初我以为是自定义供应商没写进目录，顺着数据流往回查，根源却在前端的 `renderer/hooks/useAgentCapabilities.ts`。Renderer 初始化本地引擎能力时，依然硬编码去探测已经被排除的 Claude Code；探测一失败，整份本地目录快照的提交就断了，模型偏好镜像也跟着卡在未就绪状态。改完这个 Hook，让它只探测已注册的 Codex 和 Pi（远端和其他 Agent 保持原逻辑），模型选择器马上就出来了。

第二关是**选中 Codex 发消息，秒报缺少 `XDT_CODEX_API_KEY`**。真实密钥明明是由 Main 代理注入的，但本地 CLI 在真正发请求前还有一道启动预检，硬要求环境里存在回环 Provider 声明的变量名。在 `maker-host/auth-adapters.ts` 的定制分支里，我给它补上合成占位值并分配独立的 `CODEX_HOME`，既过了 CLI 本地预检，又没把真实公司密钥或个人订阅凭证塞进 Codex 进程。

第三关是**请求送到上游网关，返回鉴权失败**。抓出请求头一比对才看清缘由：公司网关的 Anthropic Messages 接口拒绝同一个 HTTP 请求同时带 `Authorization` 和 `x-api-key` 两个鉴权头。Cindy 原版的 Anthropic 协议桥会加 `x-api-key`，外层通用路由又顺手贴了 `Bearer` 形式的 `Authorization`，两边一叠，请求还没到推理层就被网关打了回来。

定位到这一层，修复只要在公司供应商的 Codex 路由上精准摘掉冲突头就行：

```ts
export function companyProvider(): Provider {
  const provider = buildUserProvider(companyProviderConfig());
  provider.routing.codex!.headerDelete = ['authorization'];
  return provider;
}
```

因为这个冲突只出在 Codex 代理桥拼装公司网关请求头的时候，把 `headerDelete` 收口在 `companyProvider` 的 `codex` 分支里，Pi 原生路径和其他供应商就都不会受牵连。

---

## 六、本地改造（下）：九项可选能力的启动快照门禁与关闭态兜底

连上模型之后，下一步是把不需要的后台能力稳妥关掉。如果在 Agent 正干活时允许热切换云同步、语音监听或外设宿主，运行中的异步状态很容易撕裂。所以我干脆放弃热启停，改用**启动期快照（Startup Snapshot）**。

具体流程分三步。冷启动时，Main 先读本地覆盖配置，冻结出这次运行周期生效的快照（`applied`）。`preload` 随后把快照同步递给 Renderer，主进程和前端按同一份判据挂载模块。用户在「设置 → 通用 → 可选功能」里拨动开关时，改的只是下次启动的配置值（`configured`）。只要 `configured` 和 `applied` 对不上，界面就会按算出来的 `restartRequired` 提示“完全退出并重新打开应用后生效”。

九项受控能力在定制构建里全部默认关闭：

| 字段 | 可选能力 | 默认值 |
| --- | --- | --- |
| `cloudAccount` | 云账号 | 关闭 |
| `pluginMarket` | 插件市场 | 关闭 |
| `deviceLink` | 设备互联 | 关闭 |
| `voiceInput` | 语音输入 | 关闭 |
| `globalVoice` | 全局语音快捷键 | 关闭 |
| `inputDevices` | 外设输入 | 关闭 |
| `nativePanels` | 灵动岛与菜单栏 | 关闭 |
| `messaging` | 消息平台连接 | 关闭 |
| `usageReporting` | 使用统计与日志上报 | 关闭 |

核心门禁判据收口在 `shared/companyLocalBuild.ts` 里：

```ts
export function isCompanyFeatureEnabled(feature: CompanyFeature): boolean {
  if (!IS_COMPANY_LOCAL_BUILD) return true;
  return appliedFeatures[feature] &&
    (feature !== 'globalVoice' || appliedFeatures.voiceInput);
}
```

这段不到十行的代码处理了两层关系。非定制构建直接返回 `true`，对上游原版零侵入；同时写死了 `globalVoice` 对 `voiceInput` 的依赖，没开基础语音输入时全局快捷键不会单独生效。交互上还留了一手保护：就算用户先关掉 `voiceInput`，设置页依然允许把之前勾过的 `globalVoice` 关回去，免得开关卡死在半开状态。同样地，`cloudAccount` 只管账号体系准入，插件市场、设备互联就算开了开关，也还是要过各自的登录和授权检查。

配置持久化我直接复用了仓库现成的 `createOverrideSettingsFile`，落盘在独立 Profile 目录下的 `optional-features.json`。它只记用户显式改过的覆盖项（Override），没写的字段一律按默认关闭算，还自带原版的原子写入（Atomic Write）、跨进程文件锁、大小上限和损坏保护。点“恢复默认”只要清掉这份覆盖文件，不会碰坏历史任务或模型配置。前端的 `CompanyFeaturesSection.tsx` 沿用了原版设计系统的组件和语义色，把五种语言文案、设置项搜索索引、读取失败重试以及写入防重锁一并补齐了。

### 给同步查询留好“安全空响应”

把 Main 侧的语音、设备互联、原生面板、消息渠道、插件市场和日志上报全套上门禁后，第一节担心的 IPC 挂起果然冒头了。原版 React 里不少组件一挂载就会发 IPC 查状态，语音模块甚至用了阻塞式的 `sendSync`。如果 Main 顺着关闭态干脆不注册这些通道，`sendSync` 拿不到回复就会把渲染进程直接卡住。

所以我新写了 `main/company-local/disabledReadbacks.ts`，专门回**无副作用的关闭态空响应**。语音关闭时，直接回空历史列表、禁用的快捷键配置和 `disabled` 权限状态，全程不碰麦克风。原生面板的任务状态投影和远程桌面查询也同样回“未启用”确认，既不为了答一次查询反手拉起后台助手，也不暗中留存本该丢弃的输入内容。

不过后来翻实机日志时，还是看到零星几个 `voice-input`、`voice-conversation` 和插件市场通知的通道漏注册了关闭态兜底，控制台留下了缺少 Handler 的告警。报错本身虽然反证了后台服务确实没启，但为了清掉日志噪音、防止前端异常分支退化，这几处兜底下一轮还得补全。

---

## 七、打包流水线、分层验证与双引擎实机连通

打包脚本 `scripts/package-company.mjs` 把原版构建和自检串到了一起。它会把本机预缓存的固定版本运行时（Codex `0.159.2`、Pi `1.0.2`）打进包里，生成应用和归档。过完严格的 ad-hoc `codesign` 签名检查后，脚本再备份原有的 `/Applications/Cindy.app` 并完成替换。重编之后二进制签名变了，macOS 弹出的钥匙串授权交由用户手动确认，测试脚本绝不绕过系统弹窗。

打通整条打包链时，顺手排掉了三个小故障：

1. **运行时依赖缺失**：生产运行时里漏了 `@mixmark-io/domino`，打包配置里直接补齐；
2. **离线完整性校验**：Electron 打包阶段拉远程 `SHASUMS256.txt` 偶发超时，改成直接读本地 `@electron/get` 自带的官方 SHA-256 清单核对缓存，不降安全标准，也躲开了网络抖动；
3. **测试视口读取兼容**：原版一个订阅相关的 Fast UI 测试夹具在原生 Electron 下拿到空的 `viewportSize()`，改成读真实窗口宽度后，越界布局断言恢复通过。

在有本地定制补丁和固定版本运行时缓存的工作区里，完整的自动化验证与打包命令如下：

```bash
pnpm --filter desktop run typecheck
pnpm --filter desktop exec vitest run \
  src/main/__tests__/companyLocalBuild.test.ts \
  src/main/maker-host/__tests__/codexAuthIsolatedSandbox.test.ts \
  src/main/maker-host/__tests__/providerRoute.test.ts \
  src/renderer/__tests__/agentCapabilitiesDeviceCache.test.ts \
  src/renderer/__tests__/localCatalogSnapshot.test.ts \
  src/renderer/components/settings/__tests__/settingsSearchCatalog.test.ts
pnpm ui:check --changed --theme all
pnpm ui:check --page company-features --case all --theme all --locale all
pnpm release:package:company
```

各层检查的实跑结果和覆盖边界记在这里：

| 验证层 | 执行结果 | 验证的契约边界 |
| --- | --- | --- |
| Desktop 类型检查 | 通过 | 跨进程共享判据、路由与组件改动的 TypeScript 类型一致 |
| 6 个定向回归测试文件 | 213 项通过 | 定制构建开关、覆盖存储、目录收敛、鉴权头裁剪与关闭态响应 |
| 受改动影响的 UI 场景 | 778 / 778 通过 | 测试运行器覆盖的真实组件渲染（标记 `UNCOVERED` 的入口需实机另验） |
| 可选功能页多语言与主题矩阵 | 60 / 60 通过 | 五种语言、深浅色主题下的默认态、保存恢复、语音依赖、报错与窄窗口布局 |
| 国际化、术语与仓库卫生检查 | 通过（既有告警保留） | 新增文案 key、术语规范与检查规则无新增违规 |
| 打包自检与严格签名检查 | 通过（数据库 schema 130） | 隔离临时目录下的冷启动、数据库迁移与安装包签名完整 |
| 安装版实机界面目检 | 浅色模式及搜索已核验 | 九项开关默认全关、依赖联动、恢复默认与搜索定位正常（深色实机未单独目检） |

装好应用、保持九项开关全关后，我在正式版界面里分别用 Codex 和 Pi 建了两个最小验证任务：只要求模型回固定口令，不调本地工具，也不读工作区文件。

- **Codex 任务**：界面正常流式返回 `CINDY_CODEX_OK`，轮次记录耗时 `2.733` 秒；
- **Pi 任务**：界面返回 `CINDY_PI_OK`，轮次记录耗时 `1.552` 秒。

接着我查了一遍本地 SQLite 数据库。两条记录里的引擎类型、公司供应商标识、`bailian/deepseek-v4.1-flash` 型号和轮次闭合标记都跟界面严丝合缝，各自也只有一条用户消息和一条助手回复，没有越权工具调用。九项外围能力全关的情况下，双引擎的鉴权、协议转换和核心账本链算是端到端跑通了。

---

## 八、运行核验：主初始化加了门禁，为何还有三条后台旁路？

要是验收只做到“开关全关、发消息能回”，事情到这里就结束了。但实机核验时，我把启动日志、子进程树、进程实际映射到内存的动态库（Memory-mapped Native Modules）、本地监听套接字、安装包内容和源码交叉对了一遍。这一对，直接推翻了“守住主初始化函数就够了”的乐观想法。

把启动快照的正常拦截链和核验抓出来的后台路径画在同一张图上，漏洞位置就很显眼。`optional-features.json` 冻结出来的快照确实拦住了主服务初始化、前端入口和同步查询，但 Electron 主进程里的窗口事件回调、独立延迟定时器和组合状态检查还留着三条旁路。

![Cindy 启动快照门禁与主进程旁路审计边界](/images/diagrams/app-cindy-optional-features-gate.svg)

在截至提交 `61db885` 的构建里，具体有这三处入口绕过了主门禁（三项都属于核验揪出的待修问题）：

### 1. 窗口显示回调叠加默认状态，意外唤醒了外设宿主

在主启动流程里，`startInputDeviceRuntime` 和 `startInputDevices` 确实被 `inputDevices` 开关拦住了。但 `bootstrap-electron.ts` 绑主窗口事件时，还是无条件挂了 `attachWorkLouderCodexWindowReveal(mainWindow)`。每次主窗口亮出来，回调就会调 `playWindowReveal` 去刷硬件灯效。

更巧的是，初始化顺序顺手放大了这个漏洞：`WorkLouderCodexHostClient` 内部的 `deviceEnabled` 默认值居然是 `true`。正常流程里，如果设备没启用，初始化函数会把它改成 `false`。偏偏在我的关闭态分支里，正因为跳过了设备初始化，`deviceEnabled` 反而一直留着初始的 `true`。于是窗口一显示，灯效回调毫无阻碍地拉起了底层外设宿主。

进程检查里也拿到了实锤。光看进程名，Electron 的 Utility Process 只顶着一个看不出用途的通用 Helper 名字。但一查子进程映射进内存的动态库，就能清清楚楚看到包里的 WorkLouder `node-hid` 和 `serialport` 原生模块已经加载了。这和运行日志里的外设宿主启动记录完全对得上。下一轮修复得把窗口生命周期回调（show / restore / hide）和 `WorkLouderCodexHostClient` 的默认状态一起收住。

### 2. `ready-to-show` 独立定时器绕过了日志上报初始化门禁

`initLogUploadService` 同样已经被 `usageReporting` 开关管住了，但主窗口 `ready-to-show` 事件里的另一段独立回调仍然无条件调了 `scheduleStartupBackfill`，启动后延迟去扫历史崩溃标记并尝试补传日志。

运行日志里能看到，这个定时器真的触发了，也扫出了一个待补传标记，最后只是因为当前环境没配上传目标才以 `skipped-not-configured` 退出。换句话说，这次没往外发包靠的是“碰巧没配目标地址”，不是开关拦住了调度。修的时候必须在 `scheduleStartupBackfill` 入口补上同一套 `usageReporting` 判据，同时保留原有的隐私授权、脱敏白名单和并发代次约束。

### 3. 云心跳缺少“开账号、关统计”的组合判据

第三处是在源码交叉审计时顺藤摸瓜翻出来的静态隐患。`appCapabilities.ts` 里明明声明了云心跳受统计开关约束，但 `heartbeatService.ts` 里的 `verifiedCloudUserId` 实际只查了云模式、登录态和用户 ID。这次实机测试全程没开云账号，所以这条路径没触发；可要是以后有人单独打开 `cloudAccount` 登录、同时把 `usageReporting` 关着，心跳服务就会无视统计开关直接发包。后续补丁得把组合条件测全，不能只测“九项全关”一种情况。

### 区分“真正的漏网之鱼”与“符合预期的常驻基础进程”

查进程和网络时，也得把保留能力对应的正常后台行为分出来，免得对着正常进程虚惊一场：

- **拖拽释放辅助进程**：进程树里有个 Swift 写的任务拖拽助手在启动时就预热拉起来了。翻它的 Swift 源码能确认，平时它处于休眠态，只在收到拖拽开始的 `arm` 信号后才挂 `leftMouseUp` 监听，松开鼠标或收到 `disarm` 马上卸载钩子，不监听键盘，也不记录日常鼠标轨迹。以后可以考虑改成首次拖拽时按需拉起，但它和上面误加载外设模块不是一回事。
- **基础进程与网络套接字**：Crashpad 启动参数明确是 `local-only`。Electron 自带的 Renderer、GPU、Network 进程，以及 SQLite 维护和本地 MCP 工具桥都属于保留的宿主骨架。采样那一刻的套接字快照里，本地监听全绑在 `127.0.0.1` 回环地址，活跃外连也只指向公司模型网关解析出的目标地址。

---

## 九、改动地图与下一轮收口清单

回头盘点整次定制，所有代码改动都压在清晰的边界里，没碰过 `Maker` 会话状态机和数据库核心表：

| 模块路径 | 改动职责 |
| --- | --- |
| `shared/companyLocalBuild.ts` | 定义定制构建标记、九项能力默认值与跨进程共享门禁判据 |
| `main/company-local/connection.ts` | 校验并读取本机既有凭证，装配公司模型 Provider 与 Codex 请求头裁剪规则 |
| `main/company-local/featureStore.ts`、`featurePolicy.ts` | 管理 `optional-features.json` 原子覆盖存储、冻结启动快照、暴露可信设置 IPC |
| `main/company-local/disabledReadbacks.ts` | 提供语音、原生面板与远控的关闭态无副作用应答，防止前端 `sendSync` 挂起 |
| `main/index.ts`、`bootstrap-electron.ts`、`appCapabilities.ts` | 隔离 `CindyCompany` 数据目录、收敛注册引擎、挂载主服务门禁 |
| `maker-host/active-catalog.ts`、`custom-provider-store.ts`、`auth-adapters.ts` | 将公司模型汇入原版目录，补齐 Codex 本地占位环境变量与独立 `CODEX_HOME` |
| `preload/preload.ts`、`renderer/main-entry.tsx` | 在前端挂载前同步注入生效快照，约束 Renderer 侧自启调用 |
| `renderer/hooks/useAgentCapabilities.ts` | 仅探测已注册的本地引擎能力，修复目录快照提交中断导致的模型列表空白 |
| `CompanyFeaturesSection.tsx`、搜索索引与五语种词条 | 实现「可选功能」设置分区、依赖联动、异常反馈、恢复默认与搜索定位 |
| `scripts/package-company.mjs`、Vite / Forge 配置 | 封装固定版本 Codex/Pi 运行时、离线 SHA-256 校验、自检隔离与备份安装 |
| `CHANGES_LOG.md`、`docs/dev-rules/local-desktop-build.md` | 记录本地定制改动背景、构建命令与验收留档 |

顺着这次运行核验抓出来的线索，下一轮收口顺序已经很明确。先把 WorkLouder 窗口动效回调、`scheduleStartupBackfill` 延迟补传和 `heartbeatService` 组合判据三处旁路堵上，再补全语音和插件市场剩下的关闭态 IPC 兜底。重新打包替换后，不再满足于点开设置页看开关状态，而是把冷启动、窗口反复显隐、延迟定时器触发，以及“云账号开 + 统计关”组合下的进程映射和日志全看一遍。

在复杂桌面客户端上做安全与隐私减法，“代码写了 `if`”、“设置页显示关闭”、“进程名里没看到可疑名字”和“完整生命周期内没有旁路副作用”，其实是四件层层递进的事。只有把验证压到最后这一环，那些藏在窗口回调和默认布尔值里的漏网之鱼才会浮出水面。

---

> **源码与环境基线说明**：这轮拆解基于 `makecindy/cindy` 上游提交 `b1d73b1`（2026-10-24）展开。该仓库涵盖 Desktop、Mobile 与共享 `packages/`，这里聚焦桌面端核心调用链与本地定制，不涉及独立闭源服务端。本地定制对应个人分支提交 `fee7e3d`，安装与运行核验截至 `61db885`（个人本地提交，未推送至上游）。实测环境为 Apple Silicon macOS、Node.js 22、pnpm 10.33.2，封装运行时为 Codex `0.159.2` 与 Pi `1.0.2`，涉及公司网关的真实域名、密钥与本地进程标识均已脱敏。
