---
title: "OpenAI Codex：源码理解、实验与 develop 笔记"
slug: "codex-agent-runtime-source-notes"
aliases:
  - "/2026/08/22/源码openai-codex源码理解实验与-develop-笔记/"
date: 2026-08-22T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - AI Infra
tags:
  - Codex
  - Rust
  - Agent
  - App Server
  - TUI
  - MCP
  - 源码分析
description: "基于本机 WSL2 环境和 openai/codex 源码，从 CLI、App Server、codex-core、协议、沙箱与持久化出发，记录一次可复现的源码阅读、实验和 develop 思考。"
draft: false
toc: true
math: false
---

作为一名重度依赖终端编程助手的工程师，我现在每天打交道最多的工具已经换成了 Codex（相比之下，Claude Code 的日常账单对我来说确实偏高，Codex 成了更务实的主力）。起初我以为它不过是个命令行脚本：在终端里调一次大模型 API，拿到 Shell 命令跑一下，再把输出塞回下一轮。可用得越重，心里就越觉得不对劲——真放进日常开发任务里，脚本思维很快就会撞墙。

不妨试着拿最朴素的同步 `while` 循环写一个编码 Agent：拼接历史发 HTTP 请求，等完整响应回来，调 `subprocess.run()` 跑命令，再进下一轮。不用跑太久，十分钟内就会遇到几个非常具体的麻烦。模型一边流式吐出推理过程（Reasoning），一边同时发出三个只读搜索和一条有状态的构建命令。同步阻塞会让终端界面直接失去响应。可要是图省事把所有工具无锁并发跑起来，先结束的短命令又会插到慢命令前面，打乱模型预期的工具输出次序。更现实的是中途干预——测试卡住时你按下 `Ctrl-C`，或者见它读代码跑偏，顺手补了一句“别动公共接口，只修单测”。阻塞调用栈既没法安全撤回半截子进程，也没法去改正在飞行的 HTTP 请求，新输入只能等安全的采样边界再并入上下文。

等权限控制一进来，问题会变得更绕。假如模型试图往仓库外的目录写文件，后端运行时必须把当前工具调用原地挂起，反向给客户端发一条审批请求，等人工拍板。如果客户端此刻正同步卡在上一条指令的等待响应里、腾不出手去消费事件管道，有界队列一塞满，两边就会陷入互相干等的循环死锁（Deadlock）。与此同时，光靠提示词也守不住操作系统的物理边界：系统提示词写一百遍“禁止修改系统目录”，照样拦不住一条写歪的脚本误删宿主机文件，或者往 `.git/hooks` 里塞一行命令，等你下次敲 `git status` 时静默提权。

读完 OpenAI 的 [Codex as a platform: build on the open agent harness](https://developers.openai.com/blog/codex-as-a-platform)，再翻一遍 `openai/codex` 的 Rust 源码，这些难题的解法就清晰了起来。开源仓库交付的正是包在模型外面的本机运行底座，也就是官方所说的 **Agent Harness**（云端模型推理与桌面端商业托管服务留在仓库之外）。它把 TUI、非交互 `codex exec` 与 IDE 插件全部收拢到统一的 App Server 控制面下，用提交队列（Submission Queue）和事件队列（Event Queue）驱动核心状态机。在此之上，它再配上正交的审批与内核沙箱策略，以及“JSONL 事件日志 + SQLite 物化索引”的双层存储，把不可控的模型采样关进了工程边界明确的笼子里。

---

## 一、从一次 `codex exec` 追踪全链路控制面与 Turn 状态机

### 1. 为什么连进程内的 TUI 和 `exec` 都要绕道 App Server？

打开 `codex-rs`，先能感受到这个 Rust Workspace 的体量：写稿基线 `422239eb` 上有 135 个成员 Crate，复核到 `822e58cc` 时已经涨到 156 个。仓库在 2026-09-30 之前的 `AGENTS.md` 里曾专门提醒贡献者“克制往 `codex-core` 里塞新代码的冲动”，这份文件后来被 #49713 删掉了，现在只能从历史提交里翻到。

程序总入口 `codex-rs/cli/src/main.rs` 是个典型的 Unix 多工具分发器，思路类似 BusyBox。启动时它先经 `arg0_dispatch_or_else` 检查 `argv[0]`，同一个二进制文件按启动名字既能充当 Linux 沙箱辅助进程，也能充当 `apply-patch` 内部助手。若是常规调用，再按 Clap 子命令分发到默认交互界面 `codex-tui`、非交互批处理 `codex-exec`、`app-server`、`mcp-server` 或 `sandbox/debug` 诊断工具。

顺着 `codex exec "解释这个仓库"` 往里追，最先跳出来的反直觉设计是：TUI 并不是系统的中心，App Server 也不是只给外部 VS Code 插件准备的旁路服务。`codex-exec` 走的是进程内路径，通过 `InProcessAppServerClient` 在本进程里拉起 App Server（`exec/src/lib.rs:1022`）。`codex-tui` 在默认的 `Embedded` 模式下走同一套路子（`tui/src/lib.rs:301-315, 567`）。2026-09 之后，它又增加了连本地守护进程的 `LocalDaemon` 与远端 `Remote` 两种目标（`tui/src/lib.rs:321-330`、`tui/src/app_server_connection.rs`）。启动时默认走不走 daemon，取决于能不能找到 daemon socket（`tui/src/lib.rs:1039`）。不管哪条入口，发出去的都是同一组 `thread/start` 与 `turn/start`（`TurnStartParams`），随后持续消费 `ServerNotification` 事件流，直到收到 `TurnCompletedNotification`。

这种分层靠 `app-server-client` 衔接：进程内走零序列化的强类型通道（Typed Channel），跨进程才切换成 JSON-RPC / WebSocket，两边遵守同一套请求、响应和通知契约。初看似乎比“TUI 直接调 `codex-core` 函数”多绕了一圈，细想却像成熟数据库把 SQL 前端、RPC 协议与底层执行引擎的契约钉在一起：

- TUI、批处理 CLI 与外部 IDE 对会话（`Thread`）和回合（`Turn`）的生命周期语义完全对齐；控制面协议每天都被主产品高频踩过，不会退化成没人管的二等公民。
- 收到 `thread/start` 后，服务端一边返回 `ThreadStartResponse` 确认“请求已受理”，一边向所有监听者广播 `ThreadStartedNotification` 宣告“系统状态已演进”。遇到多客户端挂载或断线重连，把“命令确认”和“状态广播”拆开，比单靠函数返回值稳健得多。

把客户端控制面、底层 `codex-protocol` 定义的 SQ/EQ（Submission Queue / Event Queue）双队列，以及 `RegularTask::run_turn` 采样循环串在一起，就是一次提问在 Harness 里的主线轨迹。下面这张图连同审批沙箱和双层持久化画出了各阶段的异步流转（也可以打开[交互式运行时流转图](/diagrams/aug-ai-codex-sq-eq-turn-loop.html)分泳道细看）：

![OpenAI Codex 异步控制面、SQ/EQ 双队列与 Agent Turn 执行闭环：从客户端 ThreadStart/TurnStart 入队 Op::UserTurn，经 RegularTask::run_turn 上下文压缩与流式采样、读写锁并发工具沙箱执行，由无界本地缓冲推送 Event 直至 TurnCompleted](/images/diagrams/aug-ai-codex-sq-eq-turn-loop.svg)

### 2. `Thread / Turn / Item` 三级粒度与 `run_turn` 双层循环

请求穿过控制面进入 `codex-core` 后，状态不再是扁平的聊天数组，而是按三级生命周期严格归属。`Thread` 代表一条可持久化、可恢复、可分叉（Fork）的完整会话。`Turn` 代表一次用户输入触发的闭环工作周期。`Item` 则是回合内部可独立观测的原子单元，包括助手流式文本、Reasoning 片段、Shell 命令、文件补丁和 MCP 调用。

不少人会猜 Codex 内部是不是藏着一套硬编码规划器，把复杂需求预先拆成有向无环图（DAG）。真翻开 `core/src/tasks/regular.rs` 和 `core/src/session/turn.rs` 会发现，Harness 压根不替模型做任务拆解。要不要调 `update_plan` 更新步骤清单，或者调 `spawn_agent` 拉起拥有独立事件循环与身份的子智能体（Subagent，后续通过 `send_input / wait_agent / close_agent` 协同），全由模型看着上下文自己拍板。Harness 只管把每一轮采样和工具副作用执行妥当，核心靠三块机制配合：

1. **内层采样-工具循环（`run_turn`）**：每轮先检查上下文长度，逼近阈值就触发自动压缩（Compaction）。接着解析所需的 Skills、插件和环境状态片段（`WorldState` 只在变动时追加差异补丁），再复用同一个 `ModelClientSession` 发起流式采样。如果模型发起了工具调用，运行时会把结果按序塞回下一轮请求。直到模型只返回最终回复、队列里没有新的用户补充输入（Pending Input），且停止钩子（Stop Hook）没要求续跑，内层循环才真正 `break`。
2. **外层输入排空循环（`RegularTask::run`）**：这正是“干活中途用户插话”不乱套的关键。你在终端补敲的那句话不会硬改半空中的网络包，而是先投进信箱队列；等当前采样步安全落地或内层 `run_turn` 收尾，外层循环发现信箱非空，立刻接上拉起下一轮修正采样。
3. **读写锁准入加 `FuturesOrdered` 保序**：当模型单次声明 `parallel_tool_calls` 同时调起多个工具时，并发控制和结果保序被拆给了两层。底层的 `ToolCallRuntime`（`core/src/tools/parallel.rs`）没有直接 `join_all`，而是用一把异步读写锁管准入：注册时声明了 `tool_supports_parallel` 的工具拿读锁并行跑，其余工具拿写锁独占互斥（`parallel.rs:205-208`，靠显式声明而不是运行期瞎猜副作用）。上层的 `session/turn.rs` 则把每个工具调用包成 future 压进 `FuturesOrdered`（`turn.rs:2586`），`drain_in_flight` 按入队顺序逐个取回并写进会话历史（`turn.rs:2472`）——不管底层谁先跑完，回写次序都和模型发起的原始次序一致。

### 3. 有界背压遇上反向请求：用一小段进程内无界队列破除死锁

用异步通道（Channel）隔开用户按键、模型流式吐字和终端 UI 渲染，听着很干净，却容易撞上开头提到的那种环形等待。

假设从底层运行时到客户端门面（Facade）的事件队列一律设为固定容量 `N` 的有界队列，初始化或高频输出阶段就很容易卡死。想象一下这个场景：调用方发出请求后阻塞等待对应的 `Response`，暂时没腾出手去读事件流。与此同时，后台 Worker 必须先把排在前面的启动 `Notification` 塞进事件队列。一旦队列满，Worker 在 `await send` 上挂住，结果永远走不到生成并吐出 `Response` 那一步。

最新版本的 `app-server-client` 在这里动了一处很有分寸的手术。底层核心运行时和命令队列依然保持有界容量，守住背压（Backpressure）红线。唯独在进程内 Facade 到本地 TUI / Exec 消费者的最后一段，事件缓冲改成了无界队列，并由专职 Worker 持续排空底层管道、按序转存。这样既没有放任外部输入把内存撑爆，又靠一个生命周期完全受控的本地泄压阀，解开了“等响应不读事件”与“等事件空位不发响应”的死锁环。

### 4. 上下文压缩（Compaction）与前缀缓存（Prefix Cache）对齐

解决了并发和通道死锁，长周期编码任务还要面对一笔绕不开的成本账：动辄上百轮工具往返，既不能冲破上下文窗口，也不能每轮都把几万 Token 的历史重新算一遍全价。Codex 在 `core/src/context_manager/history.rs` 和 `core/src/client.rs` 里把控制成本拆成了三步：

- **裁剪无效载荷**：对超长终端标准输出做头尾截断，过滤与当前模型模态不匹配的片段；逼近窗口上限时，在回合前或回合中触发 Compaction，把早期冗长交互浓缩成可延续的状态摘要。
- **复用长连接与路由粘性**：同一回合内复用 `ModelClientSession` 的 WebSocket 连接；同时以会话 ID（子智能体场景归并到父会话）生成稳定的 `prompt_cache_key`，辅助服务端路由命中。
- **保持前缀只增不改**：`prompt_cache_key` 只是敲门砖，服务端 Prefix Cache 真正命中的前提是前部 Token 序列逐字一致。所以稳定的系统指令（Instructions）和工具 Schema 被固定在最前面，动态变化的环境补丁与新增工具输出一律往尾部追加，每轮再拿返回的 `cached_input_tokens` 和 `cache_write_input_tokens` 核对真实命中率。

---

## 二、安全与持久化：内核级沙箱与“日志 + 索引”双写分离

### 1. 正交的审批与沙箱策略：为什么 `.git` 在可写工作区里也要锁成只读？

跑通了主循环，接下来就是开篇担心的安全问题。允许大模型在开发机上跑 Shell、打补丁和连 MCP，防线不能只写在提示词里。Codex 从协议层（`SandboxPolicy` 与 `AskForApproval`）一直到子进程派生边界，把权限控制拆成了两条正交的坐标轴。沙箱模式管“不升级权限时，子进程物理上能干什么”。审批策略管“一旦越界，允不允许停下来问人类要授权”。

![Codex 正交审批策略与跨平台内核沙箱隔离决策流：工具意图先经 SandboxMode 与 AskForApproval 双轴判定，越权请求挂起等待客户端人工审批，放行后编译为锁死 .git/.codex 只读的宿主内核沙箱拉起子进程](/images/diagrams/aug-ai-codex-sandbox-approval.svg)

沿着这条决策流翻源码，有四个细节设计得很扎实：

1. **三档用户模式加一档外部容器模式**：CLI 提供 `read-only`（全盘只读、断网）、`workspace-write`（仅当前工作目录、临时目录及白名单目录可写，网络默认仍关闭）与需要慎用的 `danger-full-access`。`codex-core` 内部还留了 `external-sandbox`，专供宿主进程本身已被外部容器隔离的场景使用，避免多层沙箱叠加导致系统调用限制互相打架。
2. **工作区可写不等于元数据可篡改**：就算切到 `workspace-write`，沙箱编译器（`protocol/src/permissions.rs`）还是会把工作区里的敏感子路径单独锁成只读。受保护的包括 `.git`（连带 worktree / submodule 的 gitdir 指针反解）、`.agents`、`.codex`，以及存在时的 `.aws`（防止凭据 helper 被劫持执行）。原因很直接：不锁死它们，跑偏的脚本只要往 `.git/hooks/pre-commit` 或 `.codex` 配置里塞一行命令，就能在用户下次敲命令时跳出沙箱。
3. **跨平台内核级落地**：上层全程传递平台无关的权限轮廓（Permission Profile），直到真正派生子进程前那一刻，才按操作系统翻译成内核原语。macOS 走内核 Seatbelt（`sandbox-exec`），Linux 组合 `bubblewrap` 与 Landlock 文件系统访问控制，Windows 走受限令牌（Restricted Token）后端。文件系统权限和受管网络代理（Managed Proxy）也分开表达，互不混杂。
4. **绝不静默降级**：只要宿主沙箱初始化失败，运行时就直接报错中止这次工具调用，绝不悄悄退回无保护裸跑。

### 2. 双层持久化：为什么同时维护 JSONL 滚动日志与 SQLite 库？

安全边界守住之后，还要解决会话状态怎么存。进程退出、断电崩溃或换个终端恢复会话时，Harness 靠什么把现场拼回来？翻开 `codex-thread-store`，会发现 Codex 没有把所有数据硬塞进一张大表。它让 `codex-rollout` 和 `codex-state` 分工，搭出了经典的事件溯源日志（Event Log）加物化查询索引（Materialized Index）结构：

| 存储组件 | 物理载体 | 核心写入内容 | 承担的系统职责 |
| --- | --- | --- | --- |
| **`codex-rollout`** | 追加写 JSONL 文件 | `SessionMeta`、`ResponseItem`（消息/推理/工具输入输出）、`TurnContext`、`WorldState`、`Compacted` 替换摘要与关键 `EventMsg` | **唯一事实源（Canonical History）**：精确按序回放回合轨迹、构造下一轮模型上下文 |
| **`codex-state`** | 本机 SQLite 数据库 | `thread_id`、日志路径、时间戳、`cwd`、模型与推理档位、沙箱配置、Token 用量、标题预览、Git 分支及父子智能体派生图 | **高速检索索引**：支撑 `thread/list` 分页、全文搜索、归档置顶与跨目录项目归属查询 |

这两层各有各的用处。只留 SQLite 摘要表，恢复长会话时会丢掉拼装精确 Prompt 所需的事件次序和压缩断点；只留满地 JSONL 文件，每次打开侧边栏渲染历史列表就得全盘扫文本。源码还在记下用户提问、即将发出首轮模型请求前埋了 `PersistContext::TurnStart` 落盘点：哪怕进程在等网络回包的中途崩了，重启后依然清楚哪一轮提问已经发出、还没收尾。

至于 Skills、Plugins、Apps 与 MCP 这些外围扩展，走的也是同一条协议管道。Skills 按需往模型里注入本地工作流规范。MCP Client 把外部工具和资源挂进会话路由表，反过来 `codex-mcp-server` 也能把 Codex 自己包成工具暴露给别的宿主。Plugins 则把这些能力打成可分发的安装包。归根结底，所有外部调用都会转成受审批和沙箱管辖的标准 `Item / Event`。

---

## 三、本机 WSL2 源码验证实验：亲历沙箱拦截与协议单测

纸上读完架构，总得拉起编译器跑通一次最小闭环，才算摸到工程手感。我在本机 WSL2 环境下顺着源码做了一轮实测：先解析依赖拓扑，再跑核心协议单测，中途正好亲历了一次沙箱拦截。

第一步是对齐工具链，先让 Cargo 把 135 个 Crate 的依赖拓扑解析出来。仓库里的 `rust-toolchain` 锁着 `1.95.0`，而我机器上装的是 `1.94.0`。直接敲 `cargo` 时，`rustup` 试图联网下载 `1.95.0` 并往 `~/.rustup/tmp` 写临时文件，当场被受限环境拦下。显式切回本机已有工具链后，Workspace 元数据一次解析通过：

```bash
RUSTUP_TOOLCHAIN=1.94.0 cargo metadata --no-deps --format-version 1
```

依赖拓扑理顺之后，第二步是挑核心领域协议库 `codex-protocol` 跑单元测试。仓库最新的贡献规范推荐用 `just test -p codex-protocol` 统一入口；当时我机子上没装 `just`，就先直接拿 Cargo 驱动最小库测试：

```bash
RUSTUP_TOOLCHAIN=1.94.0 cargo test -p codex-protocol --lib
```

第一次敲下回车，终端立刻报出 `Read-only file system`。原因很具体：Cargo 要往用户主目录下的 `~/.cargo/git/db/crossterm-...` 写入锁定的 Git 依赖缓存，而当时的工作区沙箱只放行了当前代码仓库和 `/tmp` 临时目录。这次报错反而给前文的沙箱章节补了一次现场演示：“允许写代码仓库”绝不等于放开整个 `$HOME`，连构建工具链自身的全局缓存也是必须显式申报授权的外部副作用。

按需放行依赖缓存写入权限后重跑，冷编译和测试结果如下：

```text
Finished test profile in 2m 29s
running 140 tests
test result: ok. 140 passed; 0 failed; finished in 0.06s
```

覆盖消息序列化、权限模型、沙箱语义映射和事件转换的 `140` 项单测只跑了 0.06 秒，而首次拉取加编译依赖花掉了 2 分 29 秒。这个对比也直观解释了维护者为什么那么警觉 `codex-core` 的体积膨胀：在百余个 Crate 的 Rust 单体仓里，协议层和工具层切得清不清楚，直接决定日常增量开发的反馈速度。

---

## 四、给二次开发者的演进切入口与源码阅读顺序

如果你也打算基于 `openai/codex` 做二次开发或提补丁，不太建议一上来就扎进几千行的 TUI 渲染组件或核心状态机里动大手术。顺着耦合度从低到高，我更推荐按四步慢慢切进去：

1. **先走通一条只读控制面协议字段**：在 `app-server-protocol`（v2）里加一个小型诊断查询的 `*Params / *Response`，留意 Wire JSON 驼峰命名并同步更新 TypeScript Schema Fixture。接着到 `app-server` 挂上 Handler、补齐强类型请求单测。副作用为零，却能一次摸清协议代码生成和服务端路由分发。
2. **贯通单次 Turn 的全链路可观测性**：顺着 `tracing` 日志核对 `thread_id → turn_id → tool_call_id` 的跨层透传，亲眼看着一个 ID 从 `turn/start` 穿过 `Op::UserTurn`、模型流式响应、工具执行一路走到 `TurnCompleted`。
3. **挂载一个纯只读自定义工具**：注册 JSON Schema，观察它怎么注入前缀提示词、经工具路由器分发、产出 `ItemStarted / ItemCompleted` 事件，并同时被 TUI 和 JSONL `exec` 消费渲染。
4. **最后再碰审批与沙箱边界**：涉及安全策略的改动不能只测正常放行路径，还得覆盖用户拒绝、审批超时、客户端中途断连、管道组合命令拆解，以及沙箱启动失败时的硬阻断行为。

如果要从零精读这套代码库，可以按下面九站由外向内走一遍。每经过一站，不妨顺手答一下这四个问题：谁拥有状态、跨界走什么通道、副作用在哪受审、崩溃后靠谁恢复。

1. 多工具二进制入口：`codex-rs/cli/src/main.rs`
2. 最精简的无头客户端：`codex-rs/exec/src/lib.rs` 与 `event_processor*.rs`
3. 进程内/外共享控制面客户端：`codex-rs/app-server-client/src/lib.rs`
4. App Server 会话编排：`codex-rs/app-server/src/message_processor.rs` 与 `request_processors/`（按域拆分的处理器目录）
5. 内外双层协议契约：`codex-rs/protocol/src/protocol.rs` 与 `app-server-protocol/src/protocol/v2/`（`thread.rs`、`turn.rs`、`shared.rs` 等）
6. 核心会话与双层 Turn 循环：`core/src/thread_manager.rs`、`codex_thread.rs`、`tasks/regular.rs`、`session/turn.rs`
7. 并发工具路由与平台沙箱：`core/src/tools/parallel.rs`、`core/src/exec.rs`，策略与平台实现在 `codex-sandboxing` crate（`sandboxing/src/{seatbelt,bwrap,landlock,windows,windows_mxc}.rs`），Linux 与 Windows 另有独立 crate `linux-sandbox`、`windows-sandbox-rs`
8. 事件日志与索引双层存储：`thread-store/`、`history/src/lib.rs`、`rollout/src/lib.rs`、`state/src/lib.rs`
9. 终端交互状态消费端：`tui/src/app_server_session.rs`、`app.rs`、`chatwidget.rs`

---

## 五、源码基线与实验环境说明

初稿的架构拆解基于 `openai/codex` 仓库提交 [`d36a3ead`](https://github.com/openai/codex/tree/d36a3ead3c896d0552207763ef483262bce9ac73) 与 `422239eb`，本机 `codex-protocol` 单测运行在快照 `343074d4`。后来我又对照快照 `822e58cc`（2026-10-06）校准了一轮源码路径和机制变化：

- 上游结构演进：Workspace 成员 Crate 从 135 增至 156，新增了 `realtime_conversation/`、`guardian/`、`plugins/` 等模块。TUI 除了默认 `Embedded` 进程内拉起 `InProcessAppServerClient` 外，也支持通过 `AppServerTarget::{LocalDaemon, Remote}` 连接本地 Unix socket 守护进程或远端服务端。原本的 `app-server-protocol/src/protocol/v2.rs` 与 `codex_message_processor.rs` 已按域拆分成 `protocol/v2/` 与 `request_processors/`，沙箱后端则收敛进了独立 crate `codex-sandboxing`。
- 关键分工校准：按调用顺序回写结果的 `FuturesOrdered` 位于 `session/turn.rs`，`core/src/tools/parallel.rs` 专注读写锁准入控制。

本机 WSL2 实验环境如下：

| 环境项 | 本机配置状态 |
| --- | --- |
| **宿主内核与架构** | Linux `6.6.87.2-microsoft-standard-WSL2` (`x86_64`) |
| **Rust 工具链** | 系统 `rustc 1.94.1` / `rustup` 已装 `1.94.0`（仓库 `rust-toolchain` 声明 `1.95.0`） |
| **验证边界** | `codex-protocol` 140 项单测在 `343074d4` 实测通过；`LocalDaemon`/`Remote` 接入路径为源码阅读结论，未做真机联调 |
