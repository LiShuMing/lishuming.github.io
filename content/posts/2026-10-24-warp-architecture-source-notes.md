---
title: "Warp：终端与 Agent 架构剖析，以及原生直连百炼改造"
slug: "warp-architecture-source-notes"
date: 2026-10-24T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
aliases:
  - "/2026/10/24/warp-bailian-native-direct-poc/"
categories:
  - AI Infra
tags:
  - Warp
  - Rust
  - Terminal
  - Agent
  - 源码分析
  - Bailian
  - DeepSeek
  - SSE
description: "从现代终端与原生 AI Agent 的架构矛盾出发，拆解 Warp 的双前端分工、Entity/Handle 状态归属、PTY 到 Block 解析链路与云端代理机制，并通过请求截流、百炼 SSE 协议翻译和独立会话驱动，在 macOS Metal GUI 上实测跑通 deepseek-v4.1-flash 原生多轮流式直连。"
draft: false
toc: true
math: false
---

前阵子我在 [Warp](https://github.com/warpdotdev/warp) 的设置里填好了阿里云百炼（Alibaba Cloud Model Studio）的自定义 Endpoint 和 API Key，本以为从此就能用自己的额度做日常问答。结果刚试两轮就不太对劲：默认选中的 `qwen3.8-max` 在快问快答里响应偏慢；更让人困惑的是，百炼账户里明明额度充足，在原生输入框按下回车，界面却照样弹出 `Out of credits` 把请求拦了下来。

顺着这个疑问去翻 Warp 的开源客户端代码，我很快意识到，把一个原生 AI Agent 塞进现代终端，远不是“抓几行屏幕文字拼进 Prompt，再把回复画到侧边栏”那么简单。传统终端（比如 xterm 或 iTerm2）建立在一个很克制的抽象上。子进程往伪终端（Pseudo Terminal，PTY）里吐字节流和 ANSI 转义序列，终端只负责把字符画到二维网格上。它并不知道哪几行属于上一次 `cargo test` 的报错，也不知道当时的工作目录和退出码。如果只靠屏幕上出现的 `$` 或 `#` 硬猜边界，一碰上自定义提示符、并发交错输出，或者 `vim`、`htop` 这类全屏程序，上下文切分很快就会乱套。

麻烦还不止在解析这一头。终端这边后台编译每秒涌入几万字节日志，网络那边流式推送着模型回复，再加上窗口分屏、历史列表，以及桌面 GPU 与无头终端两套前端同时读写。异步回调要是直接去改界面组件，或者在调用栈里嵌套加锁，轻则数据撕裂，重则整个窗口卡死。

下面顺着源码先把这两条线索拆开：先看 Warp 怎样管状态、怎样把原始字节流整理成可引用的命令块（Block），再追踪一次原生提问究竟发去了哪里、为什么填了自己的 Key 还是会撞官方额度。摸清这些边界之后，再把我的直连改造完整走一遍。目标是绕开云端中转，固定接入百炼 Token Plan 上的 `deepseek-v4.1-flash`，同时保留 Warp 原生的输入框、多轮对话卡片和流式 Markdown 渲染，并在 macOS Metal GUI 上跑通实测。

---

## 一、双前端与两种“Server”：先拆开名字里的歧义

初看 Warp 的 Rust 工作区，最容易让人读偏的是两对概念：GUI 与 TUI 两套前端，以及本地 `TerminalServer` 与云端 Agent 服务。先把这两对名词拆清楚，后面读源码才不会串线。

![Warp 的前端、共享状态、终端与 Agent 边界](/assets/images/warp-source-notes/architecture.svg)

*箭头表示主要依赖或数据流向。左下方的 `TerminalServer` 是管理本机 PTY 生命周期的子进程；右下方的 Warp 云端服务则承载 `/ai/multi-agent` 编排协议，两者职责完全正交。*

先看顶层的两套前端。桌面图形版在 `app/` 里，基于自研的 WarpUI 框架做像素级布局和 GPU 渲染，在 macOS 上需要完整的 Metal 着色器工具链。无头终端版在 `crates/warp_tui/`（基础组件在 `crates/warpui_core/src/elements/tui/`），直接画在字符网格上并消费终端输入事件。开源桌面入口 [`app/src/bin/oss.rs::main`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/bin/oss.rs#L10) 和 TUI 入口（`run_tui`）最终都会汇入 [`app/src/lib.rs::run`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/lib.rs#L780) 所在的库，共用底层的 `App`、实体句柄（Entity / Handle）、动作派发和核心业务模型。不过两边的布局计算、绘制管线与输入事件转换都是各自独立实现的。换句话说，跑通了 TUI 单元测试，依然得拿真实的 Metal 构建去验桌面窗口的渲染和鼠标交互。顺带一提，`oss.rs` 里的 `OSS` 只是构建渠道标识，入口初始化时照样会装上默认的服务端地址，某个功能要不要联网，完全看下游模块怎么写。

再看底层的两种“Server”。翻到 [`local_tty/server/mod.rs`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_terminal/src/local_tty/server/mod.rs#L113) 里的 `TerminalServer`，光看名字很容易以为它和远端服务有关。其实它是一个纯本机运行的守护子进程，专门建好并托管本地 PTY 的生命周期。随后它会通过 Unix Domain Socket，把控制消息和底层文件描述符（File Descriptor）直接移交给主程序。一旦主程序拿到了 PTY 文件描述符，后面海量的终端字节读写就直接在主程序和 PTY 之间走，不用每敲一个字符都绕一趟子进程。

理清这层分工，改造切口也就清楚了：我想接管的是右下方发往 `/ai/multi-agent` 的云端 AI 编排请求，而左下方管本地 Shell 的 `TerminalServer` 属于终端基础设施，一丁点都不用碰。

---

## 二、UI 状态归属：Entity / Handle 模型与锁边界

搞清进程边界之后，再看进程内部的状态怎么管。设想一个很常见的场景：后台编译正在往终端狂吐日志，用户用鼠标滚轮往上翻报错，右侧的 Agent 同时收到下一段流式回复。三股力量在同一毫秒读写界面相关的数据，WarpUI 靠什么防止它们撞车？

它的做法是把数据所有权收拢到一个地方。在 [`AppContext`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warpui_core/src/core/app.rs#L600)、`add_model` 和 `add_view` 构成的实体归属模型里，全局 `App` 统一持有所有业务模型与视图实体，外部代码手里只拿轻量级的 `ModelHandle<T>` 和 `ViewHandle<T>` 引用。终端面板、Agent 历史、设置页和工作区不用各自拷一份副本，而是通过句柄在受控的 `AppContext` 作用域内读写同一份真值。

读 Warp 源码时，这里有一个必须跨过去的思维转换：**异步 I/O 绝不会直接调“把这段字画到屏幕上”的函数。** 不管是 PTY 读到了新字节，还是网络流解出了新事件，第一步永远是更新对应的 Model，再靠事件订阅和脏标记通知（Notification）驱动 View 在下一帧重绘。如果顺着普通同步调用栈追到发出 HTTP 请求就停下来，正好会漏掉“状态变更如何反向点亮界面”的后半截。

这套共享模型也定下了改代码时的一条红线：严防跨层重入死锁。以核心的 `TerminalModel` 为例，它内部靠互斥锁保护，而视图渲染和事件分发又经常要间接读终端状态。如果上层调用栈已经拿住了 `TerminalModel` 的锁，调进辅助函数里又去二次 `.lock()`，整个图形界面会当场冻死。所以在终端相关模块里，显式把已锁定的引用往下传、尽量缩窄持锁区间，远比每个小函数各自抢锁安全。

继续往下拆，客户端的核心状态分属三个彼此独立的层级：

- **工作区（Workspace）**：管窗口、标签页（Tab）与分屏布局；
- **终端会话（Terminal Session）**：管具体的 Shell 进程、PTY 通道与命令输出块；
- **AI 会话（AI Conversation）**：管任务（Task）、对话消息、请求快照与工具执行状态。

这三层状态可以互相引用，比如在一次 AI 提问里附带某个分屏的命令输出，但各自的 ID 体系、落盘表结构和生命周期彼此独立。看明白这点，后面做百炼直连时就不会踩坑。光改 HTTP 请求远远不够，还得给直连对话单独配一套会话驱动（Conversation Driver）。不然终端好好活着，云端 AI 会话的同步和恢复逻辑却可能在后台拿本地临时 ID 去找服务端麻烦。

---

## 三、终端路径：无结构字节流怎样变成可操作的 Block？

理解了状态分层，再回到终端主业。Shell 吐出来的只是一串无结构的原始字节流，要把它变成能由 GPU 高速渲染、又能一键塞进 Agent 上下文的命令块（Block），必须先做一轮结构化解析。客户端会把 PTY 原始输出和 Shell 钩子注入的控制序列汇进同一条解析管线：

![Warp 从无结构 PTY 字节流到结构化 Block 的数据流](/images/diagrams/app-warp-pty-block-pipeline.svg)

*图中展示的是运行时数据流向，跨阶段通过 `AppContext` 脏标记与前端唤醒事件衔接，并非单一同步调用栈。*

顺着这条管线读源码，可以看到它重点解了两个挺硬的工程问题。

第一个问题是高吞吐输出与界面响应之间的平衡。打开 [`EventLoop::pty_read`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_terminal/src/local_tty/event_loop.rs#L201)，后台读取线程从 PTY 拿到一批字节后，会先获取终端状态锁，再调用 `state.parser.parse_bytes(...)`。底层实现在 [`model/ansi/mod.rs`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_terminal/src/model/ansi/mod.rs) 里，由 `Processor` 包装 VTE 解析器，`Performer` 把控制序列转译成 `crates/warp_terminal/src/model/grid/` 上的网格变更，顺便把需要回传终端的控制响应放进写队列。试想一下，如果执行 `cat huge.log` 吐出几百兆日志，`pty_read` 死抱着状态锁一口气解析到文件尾，主线程根本抢不到锁画界面。因此 `pty_read` 做了定量分批：每消化一定字节就主动让出锁，只要产生可见变更，就给前端发唤醒事件，让渲染帧插空执行。

第二个问题是命令边界怎么精确切出来。Warp 没走“拿正则去屏幕文本里猜提示符”这条弯路。它靠 Shell 集成脚本，在命令即将开始、刚刚结束这些节点，主动往输出流里插一段带外标记，也就是设备控制字符串（Device Control String，DCS）转义序列。解析侧的 [`dcs_hooks.rs`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_terminal/src/model/ansi/dcs_hooks.rs) 捕获这些钩子后，通知上层 `app/src/terminal/model/`（维护 `TerminalModel`、`Session` 与 `BlockList`）。有了这层带外信号，客户端就能准确切分出每次执行的命令文本、标准输出、工作目录和退出码，组装成结构化的 Block。反过来，如果连上一台没装 Shell 集成的裸远端机器，或者切进全屏 TUI 程序，能收集到的元数据也会跟着退化。

这也道出了 Warp 和经典 `iTerm2 + tmux` 工作流在根子上的差别。`tmux` 把会话持久化和分屏复用留在终端字节流协议内部，和远端服务器脚本配合得严丝合缝；Warp 则把命令块、富文本输入框和 AI 上下文都抬到了客户端的应用状态层。所以当你点中一段编译失败的 Block 追问 Agent 时，送过去的是自带边界的结构化对象，而不是从字符网格里生抠出来的纯文本。

---

## 四、Agent 路径：为什么配了自定义密钥还会撞上 `Out of credits`？

铺垫完终端和状态模型，终于可以回到开头的谜团：在原生 Agent 输入框敲下回车，请求究竟飞去了哪里？额度门禁又卡在哪一层？

先从配置层查起。Warp 给模型身份拆了四层：内部引用的 Endpoint 配置 ID、关联底层能力的 `config_key`、发给模型服务商的真实 `slug`，以及界面展示的别名（Alias）。`get_active_base_model` 和 `get_preferred_base_model` 决定当前该用哪个模型时，还会叠算当前分屏（Pane）的局部选择、Profile 默认值和回退策略，所以只改 Profile 默认模型，已经打开的分屏未必会跟着切。

凭据存放也分了两处。[`ApiKeyManager`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/ai/src/api_keys.rs) 把 Endpoint 元数据放在普通设置里，把敏感密钥存进 macOS 钥匙串（Keychain），临发请求再拼成 `custom_model_providers`。排查时甚至能看到，部分旧的可用性检查还在读历史遗留的 `ApiKeys.custom_endpoints`，而新注册逻辑已经迁到了另一套结构里。

不过，比配置结构更关键的，是从敲下回车到屏幕出字这条完整的跨网络调用链：

![Warp 原生 Agent 从输入到流式展示的调用链](/assets/images/warp-source-notes/native-request-flow.svg)

*图中涵盖输入快照、异步流回调与视图重绘构成的完整闭环，箭头代表数据与事件流向，并非单一同步调用栈。*

顺着图里的编号往下走，每一段都在回答“额度拦截和协议绑定到底发生在哪”。

先看步骤 1～3 的发包前门禁与请求快照。用户在输入框敲下回车，[`Input::input_enter`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/terminal/input.rs#L13924) 识别出 Agent 模式，经 `submit_ai_query_with_routing` 路由进 `submit_ai_query_local`（注意：函数名里的 `local` 指当前客户端本地分屏路由，用来区分共享会话转发，跟本地跑模型无关）。在任何网络请求发出之前，`AIRequestUsageModel` 和 `PromptAlert` 会先做一轮可用性与配额预检，单靠客户端本地的账户配额状态，就足以提前把提交拦下来。

通过预检后，新会话与存量会话汇入 `BlocklistAIController::send_query`。`input_for_query` 和 `input_context_for_request` 先按选中项、权限与脱敏规则把引用的命令块、工作目录或附件封装成 `AIAgentInput`；接着 `RequestInput` 与 `send_request_input` 把本轮参数冻结成不可变的 `RequestParams` 快照，同时拉起 `ResponseStream`。冻结快照的用意很直接，就是防止等网回包期间用户随手改了界面设置，把这一轮请求污染掉。

真正的分水岭出现在步骤 4～5。[`generate_multi_agent_output`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/agent/api/impl.rs#L16) 把冻结好的快照打包成 Protobuf 格式的 `warp_multi_agent_api::Request`。里面不仅装着 Prompt、任务历史和可用工具声明，还把你在设置里填好的自定义 Endpoint 地址与密钥（`custom_model_providers`）一并塞了进去。紧接着，[`warp_multi_agent_client`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_multi_agent_client/src/lib.rs#L48) 带上 Warp 账号鉴权令牌，统一 POST 到 Warp 云端的 `/ai/multi-agent` 接口。云端跑完多智能体编排并调完上游模型后，再把结果编码成私有事件流推回客户端。

走到步骤 6～8，客户端开始解码服务端事件流并驱动界面。云端推回来的虽然也是服务端发送事件（Server-Sent Events，SSE，即在长连接上按事件分块推送文本的协议），但载荷经过了 Base64 URL-safe 与 Protobuf 编码。客户端解出来的是 `ResponseEvent`，和 OpenAI 兼容接口里常见的 `choices[].delta.content` 不是一回事。消费链路的分层倒是很干净：

```text
ResponseStream（消费 SSE，经 Base64 与 Protobuf 解码出 ResponseEvent）
    → BlocklistAIController::apply_response_event
    → AIHistoryModel::apply_client_actions
    → AIConversation::apply_client_action
        ├─ AddMessagesToTask       在任务下创建用户与助手消息槽位
        └─ AppendToMessageContent  按消息 ID 与字段掩码追加增量文本
    → UpdatedStreamingExchange / history events
    → AIBlock::render（驱动原生 Markdown 流式视图重绘）
```

到这里，开头的疑问就解开了。原生的“自定义 Endpoint”在架构上属于**服务端托管转发（Cloud-orchestrated BYOK）**，不是客户端本机直连。只要链路还穿过本地额度预检和云端 `/ai/multi-agent` 编排层，哪怕你自己的百炼账户里余额充足，碰上官方配额策略照样会弹出 `Out of credits`。

好消息是，这条链路也露出了一个很干净的解耦点：模型层与视图层之间的 `ClientActions` 事件契约。`AIBlock::render` 并不关心网线那头连的是 Warp 云端还是别的服务，它只认 `AIConversation` 里的状态变更。只要在本地写一个轻量 HTTP 客户端，直连百炼拿到标准 SSE 文本增量，就能当场把它翻译成符合顺序和 ID 约束的 `AddMessagesToTask`、`AppendToMessageContent` 与完成事件。把这些事件喂给 `ResponseStream`，原生的输入框、代码高亮、流式滚动和多轮追问界面照常运转。

不过，如果一开始就想把本地工具调用也一并接管，复杂度会猛地涨一大截。在原版闭环里，`ClientActions` 一旦包含执行 Shell 命令或读写文件的动作，就会交给 `action_model.rs` 和 `action_model/execute.rs` 里的 `try_to_execute_action` 去排队、弹审批窗并在本地执行。执行完，再由 `send_follow_up_for_conversation` 把结果编成下一轮输入发回服务端。也就是说，`ClientActions` 同时背着“纯 UI 消息追加”和“带副作用的工具调用”两副担子。要是第一步就把工具循环也搬进客户端，马上得接手工具 Schema 维护、权限弹窗对接、中断时子进程清理以及断流防重放这一整套状态机。所以首期只复用消息类 `ClientActions`，先跑通纯文本多轮直连，是验证原生 UI 解耦最利落的切口。

对照下面这八个源码锚点，可以跳过几千行 Controller 代码，直接顺完整条 Agent 调用链：

| 阶段 | 关键函数 | 源码定位 |
| --- | --- | --- |
| 输入与路由 | `input_enter`、`submit_ai_query_with_routing`、`submit_ai_query_local` | [input.rs:13924](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/terminal/input.rs#L13924)、[4598](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/terminal/input.rs#L4598)、[15057](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/terminal/input.rs#L15057) |
| 模型解析 | `get_active_base_model`、`get_preferred_base_model` | [llms.rs:908](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/llms.rs#L908) |
| 凭据序列化 | `custom_model_providers_for_request` | [api_keys.rs:1125](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/ai/src/api_keys.rs#L1125) |
| 发送快照准备 | `send_query`、`send_request_input` | [controller.rs:775](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/controller.rs#L775)、[3047](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/controller.rs#L3047) |
| 请求构造与发送 | 两层 `generate_multi_agent_output` | [api/impl.rs:16](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/agent/api/impl.rs#L16)、[client/lib.rs:48](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/crates/warp_multi_agent_client/src/lib.rs#L48) |
| 异步流生命周期 | `ResponseStream::new`、`spawn_request`、`spawn_generate` | [response_stream.rs:374](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/controller/response_stream.rs#L374) |
| 事件写入历史 | `apply_response_event`、`apply_client_actions`、`apply_client_action` | [controller.rs:3616](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/controller.rs#L3616)、[history_model.rs:2044](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/history_model.rs#L2044)、[conversation.rs:2875](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/agent/conversation.rs#L2875) |
| 界面渲染与工具回传 | `AIBlock::render`、`send_follow_up_for_conversation` | [view_impl.rs:873](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/block/view_impl.rs#L873)、[controller.rs:2155](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/blocklist/controller.rs#L2155) |

---

## 五、第三方接入的四条路线与 `ConversationDriver` 边界

在动手改代码之前，还得先分清“在 Warp 里接第三方模型”到底有哪几条路。平时聊天容易把四种改造深度完全不同的做法混为一谈，把它们摊到同一张表里，各自的边界一眼就能看清：

| 接入方式 | 复用了 Warp 的哪一层 | 需要适配或重写的环节 | 运行边界 |
| --- | --- | --- | --- |
| **在终端分屏里直接跑 Codex / Pi 等 CLI** | 本地 PTY、Shell 渲染与分屏管理 | 仅需配置 CLI 自身的鉴权与模型路由 | 纯终端子进程交互，不经过 Warp 原生 Agent 面板 |
| **在设置里填原生自定义 Endpoint** | 原生输入框、任务历史、工具闭环与云端协议 | 按提供商要求填写 Schema、模型映射与密钥 | 请求仍发往 Warp `/ai/multi-agent` 云端，受配额与服务端策略约束 |
| **通过外部 Harness（如 ACP）接入** | 部分原生消息结构与 `AIBlock` 展示组件 | 会话生命周期、事件映射、工具归属与同步裁剪 | 仓库虽有 ACP 转换层，但关联模块仍带有绑定云端会话与上传记录的逻辑 |
| **客户端原生推理直连（本次百炼 PoC）** | 原生输入框、多轮文本历史与流式渲染 UI | 新增 HTTP/SSE 客户端、事件翻译器与独立会话驱动 | 客户端直接请求百炼接口；首期仅支持纯文本内存会话，暂不含工具与持久化 |

为了区分不同接入方的权责，Warp 源码里专门抽了一个枚举 [`ConversationDriver`](https://github.com/warpdotdev/warp/blob/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1/app/src/ai/agent/conversation_driver.rs#L5)。它用六项行为开关把一套会话的边界定死：谁掌控轮次生命周期？谁在本地执行工具？要不要从消息流重建输入？要不要向云端上报任务状态？界面是不是只读？会话要不要落盘持久化？

这六个开关看着不起眼，踩错一个就会出麻烦。比如 `ExternalHarness` 虽然自己管事件和工具，默认却仍可能触发任务状态上报或本地落盘。如果做直连改造时图省事，硬套了一个看似相近的现有枚举，本地随手生成的任务 ID 就可能被拿去调云端同步接口，或者在重启恢复时撞上云端 `conversation_token` 校验报错。

顺着这六个开关再往外看，还会碰到两道横切边界：本地存储和账号门禁。

- **持久化与云同步各自独立**：`crates/persistence/` 里的 SQLite（Diesel Schema 与 Migrations）管本地落盘，`app/src/drive/`、`app/src/auth/` 和 GraphQL 模块管云端资产与账户同步。直连会话既然没有云端颁发的 `conversation_token`，最稳妥的起步办法就是单独定义一套 `DirectBailian` 驱动，关掉云端上报和重启恢复，让会话先只待在内存里。代价是关掉应用后直连历史会清空，但从源头避开了脏 ID 污染本地数据库。
- **推理直连不等于客户端免登录离线化**：GUI 启动时的引导流程，以及原生 Agent 面板能不能用（对应 **Settings → Agents → Warp Agent** 总开关），依然受账户登录态和基础设置控制。把推理 HTTP 请求切到百炼，解决的是“谁跑模型、扣谁的 Token”，客户端自带的账号入口门禁还留在原地。

---

## 六、原生直连百炼 PoC：截流、SSE 协议翻译与驱动隔离

前两条路要么绕不开 `/ai/multi-agent` 云端中转，要么放弃了原生对话卡片。因此最直接的改法，就是在 `generate_multi_agent_output` 构造云端请求之前劈出一条本地直连分支。这条分支固定对接百炼 Token Plan 上的 `deepseek-v4.1-flash`，把返回的流式增量翻译成原生 `ResponseEvent`，让原生 UI 在纯文本多轮对话里脱离官方中转独立运转。

![百炼直连分支与原生 UI 事件适配](/assets/images/warp-source-notes/direct-bailian-flow.svg)

整套改造拆成三个环环相扣的模块：请求快照截流、SSE 协议与事件状态机翻译，以及独立会话驱动隔离。

### 1. 显式进程开关与请求前截流

新增的 `app/src/ai/direct_bailian.rs` 负责进程级开关和凭据快照。只有启动环境里显式设了 `WARP_DIRECT_BAILIAN=1`，直连模式才会打开，平时走默认路径时完全零侵入。构造请求快照时，`DirectBailianRequest::snapshot` 先读进程环境变量 `LLM_API_KEY`；没设的话，再回退去当前构建渠道的 `ApiKeyManager` 里找 URL 匹配百炼 Token Plan 的配置项，把快照冻结进本轮的 `RequestParams`。

执行流走到 `api/impl.rs::generate_multi_agent_output` 时，代码在拼装 Protobuf 请求和拿 Warp 云端令牌**之前**，先检查这份快照：

- 只放行不带引用块、文件或图片附件的纯文本 `UserQuery`；如果用户开了输入脱敏策略，照常先过一遍客户端既有的脱敏函数。
- 哪怕外层 Controller 自动采集了终端输出或环境上下文，直连分支也不会把这些额外载荷透传给百炼。
- 一旦遇到不支持的输入类型，或者试图在旧的云端会话上混用直连模式，直接返回明确报错，绝不悄悄回退去调 Warp 官方模型。

### 2. 独立客户端：从百炼 SSE 字节流到 `AppendToMessageContent`

HTTP 通信、SSE 分片解析和 Warp 事件翻译全收在新增的独立 Crate `crates/warp_bailian_client/` 里。请求侧直接对齐百炼的 OpenAI 兼容接口（接口规范与模型开通条件见[百炼 DeepSeek API 文档](https://help.aliyun.com/zh/model-studio/deepseek-api)）：

```text
POST https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions
model: deepseek-v4.1-flash
stream: true
stream_options.include_usage: true
enable_thinking: false
max_tokens: 2048
tools: 不发送
```

组装请求体时，`request_body` 会扫一遍当前单一任务里已有的 `UserQuery` 和 `AgentOutput`，还原成标准的 `user` / `assistant` 消息数组，再在最前面加上一条说明纯文本助手边界的 `system` 提示词。还原过程中会自动剥离模型标记等内部元数据；要是检测到多任务或含工具历史，直接拒绝发送。这样第二轮提问就能自然带上第一轮的上下文。

网络层这边设了 120 秒超时，并禁止 HTTP 重定向。遇到非 200 响应时，只向上报状态码、不拼原始响应正文；同时给 `Config` 手写了脱敏版 `Debug` 实现，防止密钥或敏感报错不小心落进日志。

响应侧要按字节流仔细处理百炼 SSE 的各种边界（参见[官方流式输出说明](https://help.aliyun.com/zh/model-studio/stream)）。增量正文藏在 `choices[].delta.content` 里，开了 `include_usage` 之后，末尾统计帧的 `choices` 可能是空数组，整条流最后以 `[DONE]` 收尾。解析器直接在字节缓冲区上处理跨 TCP 分片的 UTF-8 多字节字符、`LF` / `CRLF` 换行、多行 `data:` 拼接和注释行，同时给单个事件卡了 1 MiB 体积上限。

拿到增量文本只是前半步。真正的难点在本地适配层：怎么把多轮角色映射、SSE 增量还原、未授权 `tool_calls` 拦截和原生 `ResponseEvent` 重建串成严格保序的时序闭环。整个翻译过程如下：

![Warp 百炼直连中的流式协议与状态动作翻译时序](/images/diagrams/app-warp-stream-translation.svg)

对照图里的三个阶段，适配层在每个流状态节点都要守住对应的状态机不变量：

| 百炼流状态 | 翻译出的 Warp 原生事件 | 必须维持的状态机不变量 |
| --- | --- | --- |
| HTTP 200 且响应头为事件流 | `Init` | 生成本地唯一的 `request_id`，绝不伪造云端 `conversation_token` |
| 首包准备落位 | 按需发 `CreateTask`，紧接 `AddMessagesToTask` | 回显本轮用户消息并预先建好空的助手消息槽位，锁定 `message_id` |
| 收到 `choices[].delta.content` | `AppendToMessageContent` | `FieldMask` 精确指向 `agent_output.text`，复用同一个 `task_id` 与 `message_id` |
| 收到正常 `stop` 且读到 `[DONE]` | `Finished(Done)` | 只有停止原因与流结束标记双双齐全，才算本轮成功闭合 |
| 触发 `length` 截断、工具调用或提前断流 | 错误事件 | 拒绝把半截回复当成功；关闭自动重试，防止已上屏的半截文字被重复刷一遍 |

每次追加文字时，协议里都要带一张字段掩码（`FieldMask`），相当于告诉上游“只改这条消息的文本字段，别碰其他属性”。核心的增量翻译浓缩在下面几行 Rust 代码里：

```rust
yield client_actions(vec![Action::AppendToMessageContent(AppendToMessageContent {
    task_id: task_id.clone(),
    message: Some(message(message_id.clone(), MessageKind::AgentOutput(AgentOutput { text }))),
    mask: Some(prost_types::FieldMask { paths: vec!["agent_output.text".to_owned()] }),
})]);
```

正因为每次 yield 都带着同一个 `message_id` 和指向 `agent_output.text` 的 `FieldMask`，上游 `AIHistoryModel` 才知道把新字接在刚才那条助手气泡后面，`AIBlock::render` 也就照常实时拉长 Markdown 视图。另外，只要上层把这条流丢弃（Drop），底层的 HTTP 连接也会立刻中止。

### 3. `ConversationDriver::DirectBailian`：切断不匹配的云端副作用

回到前面盘过的 `ConversationDriver` 边界，我在 `conversation_driver.rs` 里新增了 `ConversationDriver::DirectBailian`，把六项行为开关逐一钉死：

| 会话行为谓词 | PoC 设定 | 这样设计的工程原因 |
| --- | --- | --- |
| 掌控本轮生命周期 | **是** | 由本机直连流全权负责发起、流式推进与中止收尾 |
| 本机执行工具调用 | **否** | 首期锁定纯文本范围，不开放命令与文件副作用 |
| 从消息流重建输入 | **否** | 直接沿用当前本地输入快照组装请求 |
| 上报任务状态 | **否** | 本地生成的任务 ID 在 Warp 云端并不存在，禁止向后台同步 |
| 界面只读模式 | **否** | 保持底部原生输入框可用，支持同会话连续多轮追问 |
| 本地落盘持久化 | **否** | 暂不写入 SQLite，避开云端恢复协议冲突（代价是退出进程后 PoC 会话即清空） |

围着这个新驱动，外围几处副作用也要一并切断。`conversation.rs` 不再给它分配服务端身份，`local_agent_task_sync_model.rs` 跳过后台状态上报，Controller 禁止把它和旧会话或共享会话混用，`ResponseStream` 也关掉了面向云端断流的自动重连。与此同时，`request_usage_model.rs` 和 `prompt_alert.rs` 在 `WARP_DIRECT_BAILIAN=1` 时放行本地的官方额度拦截。`llms.rs` 则把界面上的模型标签固定显示为 `deepseek-v4.1-flash · 百炼直连 PoC`，抬头一眼就能确认当前走的是直连路由。

至于账号入口门禁，首期刻意保留原状。实测里，如果启动 GUI 时跳过账号登录，整个 AI 菜单会直接置灰。即便正常登录，也还得去 **Settings → Agents → Warp Agent** 打开总开关（对应 `settings/ai.rs::is_any_ai_enabled` 与引导状态检查）。也就是说，这刀只精准切开了模型推理与额度计费路径，还没去拆桌面产品自己的账号体系。

---

## 七、从代码到可运行的 macOS GUI：凭据传递、Metal 工具链与终端防护

源码写通以后，真要在 macOS 上弹出一个能交互的 GPU 窗口，前面还横着三道环境与构建关卡。

### 1. 把远端开发机的凭据安全送进本地 GUI 进程

我的百炼密钥原本存在远端 SSH 开发机（别名 `dev1`）的 `~/.env` 里。远端 Shell 的环境变量自然不会飘到本机桌面进程，在本机随便开个终端敲 `export` 也影响不了已经跑起来的 GUI。再加上商业版 `Warp.app` 和源码编译出的 `WarpOss.app` 应用身份不同、钥匙串命名空间隔离，商业版配过的 Keychain 条目未必能被开源渠道读到。

为此，我写了个本地启动脚本 `script/run-bailian`。传入 `--from-dev1` 时，父进程通过 SSH 只把远端的 `LLM_API_KEY` 这一个变量读进内存，立刻注入即将拉起的 `warp-oss` 子进程环境。全程不落盘、不改配置文件，也不顺手带进其他无关变量；如果密钥原本就在本机环境或开源渠道能读到的 Keychain 里，省掉 `--from-dev1` 就行：

```sh
# 使用当前终端环境中的 LLM_API_KEY（或 OSS 渠道 Keychain），直接启动已构建好的应用包
./script/run-bailian --no-build

# 从远端 SSH 主机 dev1 按需读取密钥并启动已构建好的 GUI（复现时需替换为自己的 SSH 别名）
./script/run-bailian --no-build --from-dev1
```

这里的 `--no-build` 会通过 `cargo metadata` 找到已打包好的 macOS Debug 应用目录，直接拉起里面的 `warp-oss` 可执行文件。这样既省去反复编译签名，又保证每次跑的是同一份已核验二进制；脚本还留了 `--smoke` 参数，用来单独跑命令行真机连通性测试。

### 2. 拆掉“空 Metal 库”假象，把锁定编译与打包签名解耦

本机环境是一台 Apple M4 Pro（24 GiB 内存，macOS 15.5）。起初机器上只装了 Command Line Tools，顺着仓库里已有的 `WARP_LOCAL_SKIP_METAL` 环境变量，确实能把 `cargo check` 跑绿。可翻开构建脚本才发现，那个开关只是往产物里塞了一个空的占位 `.metallib` 来糊弄类型检查，真要弹 GPU 窗口肯定崩溃。

对照 macOS 15.5 的版本兼容矩阵（见 [Apple Xcode 系统要求](https://developer.apple.com/xcode/system-requirements)），我补装了 Xcode 16.4 并配齐 Metal `32023.620` 工具链。随后切到仓库锁定的 Rust `1.92.0` 与 `cargo-bundle` `0.11.0` 重新编译。切回真机构建前，记得先把 `warpui` 之前留下的空着色器缓存清掉，同时显式取消 `WARP_LOCAL_SKIP_METAL`：

```sh
# 清除此前跳过 Metal 类型检查时留下的空着色器构建缓存
cargo clean -p warpui

env -u WARP_LOCAL_SKIP_METAL \
  RUSTUP_TOOLCHAIN=1.92.0 CARGO_BUILD_JOBS=6 FRAMEWORK_OVERRIDE=dev \
  cargo build -p warp --bin warp-oss --features gui --locked
```

这一轮编完后，构建目录产出了 `31,233` 字节的真实 Metal 着色器库，并核实已经嵌进最终可执行文件。

紧接着打包应用又撞上一个小坑：`cargo-bundle 0.11.0` 不认识 `--locked` 参数。解决办法是把“锁定依赖编译”和“目录封装签名”拆成两步。上面已经用 `--locked` 编出了确定性的二进制，打包阶段挂上 `CARGO_BUNDLE_SKIP_BUILD=1` 跳过二次编译即可。同时补上 `--dont-open`、`GENERATE_SCHEMA=false` 和 `SKIP_SETTINGS_SCHEMA=1`，避免打包脚本中途拉起尚未报备的新二进制去生成配置文件：

```sh
RUSTUP_TOOLCHAIN=1.92.0 CARGO_BUNDLE_SKIP_BUILD=1 \
  WARP_BIN_NAME=warp-oss WARP_CHANNEL=oss FEATURES=gui \
  GENERATE_SCHEMA=false SKIP_SETTINGS_SCHEMA=1 \
  ./script/macos/run --dont-open
```

由于 `cargo-bundle` 第一次压出来的 DMG 早于外层脚本后续的资源拷贝、`Info.plist` 修正和 ad-hoc 签名，我等全部后处理跑完后再重新压了一遍最终镜像，并用 `hdiutil verify` 做了校验。最终产出的 arm64 `WarpOss.app` 通过了 `codesign --verify --deep --strict` 检查，主可执行文件 SHA-256 固定为：

```text
51fa14d5a63c9a9a4e838e5a3f0a46cd16f0240456810606643b17e867499e4d
```

### 3. 企业终端防护拦截带来的验证顺序调整

打包期间还有个挺真实的插曲。早期我写了一个独立的会话驱动测试二进制，一跑就异常退出。我第一反应以为是 ad-hoc 签名没打好，直到桌面弹出企业终端安全防护的拦截提示，才明白是未报备的新增可执行文件触发了执行管控。

看清原因后，我马上停掉了那个临时测试程序并清掉产物，没去碰企业安全策略，而是调整了验证顺序。先把单元测试、静态检查和固定产物的完整打包全在编译期跑完，再拿着上面那串确定的二进制哈希按正常流程报备；审批放行后，全程只用 `--no-build` 跑同一份已报备的 `WarpOss.app`。把“编译通过”“签名合法”和“安全策略放行”三件事分开看，后面省了不少折腾。

---

## 八、分层验证、GUI 实测与补丁复现

为了让每一层改动都有凭有据，整套验证从底向上拆成了五层推进：

| 验证层级 | 实跑结果 | 覆盖的验证边界 |
| --- | --- | --- |
| `warp_bailian_client` 单元测试 | `cargo nextest run -p warp_bailian_client` 15 项全绿 | 跨分片 UTF-8、CRLF、多行 `data:`、1 MiB 上限、空 `choices` 统计帧、停机带正文、拒接工具调用、截断报错、401 不重试、缺 Key 拦截及 `Init/Add/Append/Finished` 全链路翻译 |
| 静态代码检查 | 客户端严格 Clippy 通过；主应用定向检查通过 | 新增客户端零告警（主应用检查时仅针对基线遗留的 `unnecessary_unwrap` 局部放宽，未触碰无关源码） |
| 命令行真机连通（Smoke） | 两轮真实请求返回 `OK` 并准确回忆数字 `42` | 证实 HTTP/TLS、鉴权与 SSE 解析器对百炼线上接口真实可用（两次短请求观测首字延迟约 `1.21` 秒与 `0.84` 秒） |
| GUI 锁定编译与打包校验 | Rust `1.92.0` + 真实 Metal + 严格签名与镜像校验通过 | 确认 arm64 `WarpOss.app` 携带真实 GPU 着色器且包结构完整 |
| 原生 GUI 多轮流式交互 | 同会话两轮记忆与流式增量渲染实测通过 | 在已报备的同一哈希二进制上完成端到端桌面交互闭环 |

*注：早期单元测试与命令行 Smoke 在安全拦截提示前基于本机 Rust `1.94.1` 跑通，随后切回工作区锁定的 Rust `1.92.0` 完成兼容性对齐与完整 GUI 构建。独立驱动测试程序因上述终端管控未执行，留待后续补跑。*

报备放行后，我用 `./script/run-bailian --no-build --from-dev1` 拉起 `WarpOss.app`，核对启动前后主程序 SHA-256 一致。登录账号并打开 Warp Agent 开关后，在新建的原生 Agent 面板里连测了两轮：

1. **第一轮写入上下文**：在原生输入框发送 `请记住测试代号“青竹-7319”。只回复：已记住。`，界面干净地返回 `已记住。`。
2. **第二轮检验多轮记忆与增量流式渲染**：不再提代号，直接让模型回忆刚才的测试代号，并接着生成 20 条带编号的终端使用技巧。模型第一句准确报出 `青竹-7319`，随后一条接一条向下滚动吐出列表。

为了确认界面是真正的逐块增量渲染，而不是等全文收完才一次性刷屏，我在第二轮生成中途截了一次图。画面里列表正停在还没写完的第 17 条，底部亮着 `Warping...` 动画和停止按钮；稍等片刻，第 20 条补齐并切回完成态。与此同时，我每隔约 `0.25` 秒对 GUI 主进程采了一次 TCP 连接，连续采了 30 秒。其中两个采样点准确命中了百炼 Token Plan 域名解析出的 IPv6 地址与 `443` 端口（旁边还伴随客户端原有的常规后台连接），两轮对话全程没再弹出 `Out of credits`。

### 改动清单与补丁复现

这次 PoC 涉及的全部源码文件和各自守住的边界整理在下面。随附补丁里包含完整实现、15 项客户端测试和启动脚本，不含任何密钥或个人环境数据：

| 文件 / 模块 | 本次改动内容 | 后续扩展需守住的不变量 |
| --- | --- | --- |
| `Cargo.toml`、`Cargo.lock`、`app/Cargo.toml` | 注册 `warp_bailian_client` 工作区成员与依赖 | 保持 `--locked` 确定性构建可复现 |
| `app/src/ai/direct_bailian.rs`、`mod.rs` | 实现 `WARP_DIRECT_BAILIAN=1` 开关与凭据快照 | 未开启时零侵入默认路径，`Debug` 输出严禁泄露密钥 |
| `agent/api.rs`、`agent/api/impl.rs` | `RequestParams` 携带直连快照，在云端序列化前分流 | 直连报错直接终止本轮，绝不隐式回退至 Warp 云端 |
| `crates/warp_bailian_client/` | 封装百炼 HTTP 请求、字节级 SSE 解析与 `ClientActions` 翻译 | 维持 `task_id` / `message_id` 稳定，仅在 `stop` + `[DONE]` 时标记成功 |
| `conversation_driver.rs`、`conversation.rs` | 新增 `DirectBailian` 驱动，剥离服务端会话身份与落盘 | 本地生成的 ID 绝不冒充云端 `conversation_token` |
| `controller.rs`、`response_stream.rs` | 约束会话接续边界、透传取消信号、关闭云端断流重放 | 禁止与旧云端会话混用，防止半截流重放产生重复文本 |
| `local_agent_task_sync_model.rs` | 按 `ConversationDriver` 谓词跳过后台状态上报 | 无云端身份的本地会话不触发同步请求 |
| `request_usage_model.rs`、`prompt_alert.rs` | 在显式直连模式下绕开客户端本地配额弹窗拦截 | 仅放行本地 UI 配额预检，不影响百炼侧真实鉴权与计费 |
| `llms.rs` | 将直连模式下的有效模型显示为 `deepseek-v4.1-flash · 百炼直连 PoC` | 界面诚实反映固定模型路由，避免下拉框产生虚假切换预期 |
| `script/run-bailian` | 封装环境变量 / SSH 凭据注入、Smoke 测试与 `--no-build` 启动 | `--no-build` 直接运行已核验产物，不触发重编译改写签名 |

如果想在本地检出同一份源码快照试试，或者接着往下改，下载[本地 PoC 补丁](/assets/code/warp-bailian-direct-poc.patch)后按这三步应用即可：

```sh
git checkout 1e6c3ae
git apply --check /path/to/warp-bailian-direct-poc.patch
git apply /path/to/warp-bailian-direct-poc.patch
```

站到“原生纯文本流式直连已跑通”这个台阶上往后看，后面的路线也就清楚了：

- **近期加固（纯文本闭环内）**：实机补测点 GUI 停止按钮时 HTTP 连接是不是立刻中断，再把 `401` / `429`、中途断网和超长上下文截断这些异常交互测齐。等会话驱动测试补跑完，再把写死的 `deepseek-v4.1-flash` 抽成下拉框可切换的配置列表。
- **深水区演进（走向完整本地 Agent）**：跨出纯文本问答后，有三块硬骨头绕不开。第一是把 OpenAI `tools` Schema 接到 Warp 本地动作审批和 `send_follow_up_for_conversation` 的多轮工具循环里；第二是在 SQLite 中给直连会话单设一套落盘与重启恢复协议；第三是把账号登录门禁和云同步开关摸透，算清真正离线解耦的成本。在此之前，遇到改文件、跑命令或者长周期恢复这类重活，直接在 Warp 终端分屏里跑成熟的 CLI 工具，依然是最省心的搭配。

---

> **源码与实验基线说明**：文中源码链接与模块路径固定在 [`warpdotdev/warp`](https://github.com/warpdotdev/warp/tree/1e6c3ae465d6a925a9b97ae03877aaadd159b8f1) 上游提交 `1e6c3ae`（源码阅读与实机验证日期为 2026-10-24）。仓库涵盖客户端 GUI、TUI 与共享 Rust Crates，不含 Warp 闭源云端 `/ai/multi-agent` 服务端实现。百炼原生直连改动见本地补丁 [`warp-bailian-direct-poc.patch`](/assets/code/warp-bailian-direct-poc.patch)，本机编译与实测环境为 Apple M4 Pro（24 GiB 内存，macOS 15.5）、Xcode 16.4、Metal `32023.620`、Rust `1.92.0` 与 `cargo-bundle` `0.11.0`。
