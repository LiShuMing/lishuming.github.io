---
title: "源码｜QwenPaw 拆解：记忆的三条路径与权限默认值"
date: 2026-11-18T00:00:00+08:00
slug: "qwenpaw-memory-and-permission-defaults"
categories:
  - AI Infra
tags:
  - Agent
  - QwenPaw
  - Memory
  - Sandbox
  - Tool Guard
description: "拆开 QwenPaw 的三层记忆与四道权限关卡：工作窗口、history.db、ReMe 各存什么，Tool Guard、File Guard、Skill Scanner 与 Sandbox 的默认值又把边界放在哪里。"
toc: true
math: false
draft: false
---

周二下午让它查过一次线上故障的根因，周四早上再问同一个问题。它能不能把当时的结论、命令输出和你的追问一起找回来，取决于三件很具体的事：被挤出上下文窗口的那些轮次有没有落盘、落盘之后保留多久、召回时走哪条查询路径。同样，当它准备执行一条 `rm -rf build` 时，谁来判断这条命令危不危险、在哪个进程里执行、被拒绝之后还有没有别的路可以绕过去，也各自对应一段代码。

QwenPaw 的 README 用两句话承诺了这两件事：三层记忆（three-layer memory）和内置安全（security built in）。承诺本身不解释行为，默认值才解释。下面沿着“一条消息进来”和“一次工具调用出去”两条链路，把这两句话拆到具体的类和默认配置上。

## 一条消息进来之后，谁在管上下文

QwenPaw 的地基是 AgentScope 2.0.10，`QwenPawAgent` 继承它的 `Agent` 类（`src/qwenpaw/agents/react_agent.py:235-244`）。继承之后加的东西分三层：内置工具与动态技能加载、记忆与自动压缩、以及 tool-guard 安全。前两层通过中间件（middleware）挂进模型调用，第三层通过工具包装器挂进每一次工具执行。

这里有一个容易读错的地方。`QwenPawAgent` 在构造完成后把 AgentScope 自带的权限引擎设成了 `PermissionMode.BYPASS`（`react_agent.py:319-322`），注释写得很清楚：QwenPaw 用自己的 `PolicyGuardedTool.check_permissions`。所以在这套代码里查“权限”，读 AgentScope 的配置不会得到答案，真正的判定在 `qwenpaw.security.tool_guard` 和 `qwenpaw.governance` 里。

中间件按洋葱模型组装，最外层先处理工具结果裁剪，然后依次是工具调用生命周期、插件注册的中间件、发给模型前的视觉压缩，最内层是模式贡献的中间件（`src/qwenpaw/runtime/builder.py:1338-1357`）。记忆中间件由 memory manager 的 `build_middlewares()` 动态加入（`builder.py:1389-1404`），它只负责三件事：把记忆提示注入系统提示、每个用户轮次检索一次记忆并临时注入模型调用、回复后调度记忆落盘（`src/qwenpaw/agents/middlewares.py:95-105`）。

工具包装器二选一：有 governor 时用 `PolicyGuardedTool`，否则用 `GuardedFunctionTool`（`builder.py:1253-1266`）。前者多了沙箱执行和审批重试，后者直接走 Tool Guard 引擎的判定。后面讲权限时，两条路都会出现。

## 前两层记忆：窗口负责快，SQLite 负责全

上下文窗口（context window）是有限且按 token 计费的，完整对话历史是无限且便宜的。QwenPaw 的解法不是把更多历史塞进窗口，而是把“记住”这件事搬到一个可以按需查询的本地数据库。

默认的上下文策略是 `scroll`（`src/qwenpaw/config/config.py:1363-1369`）。名字来自它的行为：窗口像一卷纸，新的轮次从一端进入，旧的轮次从另一端被卷出去。实现上分两条路径。

写入是写穿（write-through）：每个进入窗口的轮次都立刻持久化到 SQLite 的 `conversation_history` 表（`src/qwenpaw/agents/context/scroll/manager.py:1-16, 253`）。这一步不做摘要，原文照存。压缩发生在 token 超过阈值之后：保留最近的一段尾部与当前轮，更新一份续接摘要（continuation summary），把被挤出的中段折进上下文里的驱逐索引（eviction index）（`manager.py:1-16`）。索引里记的是这些轮次在 `history.db` 里的位置和主题，不是原文。摘要只是状态缓存，原文仍在库里。

压缩流程被拆成九级压力管线：持久化、判断是否触发、预折叠已完成的工具结果、切分、更新摘要、把中段加入索引、按剩余压力继续折叠工具结果、折叠推理、折叠当前轮的已读结果（`manager.py:435-470`）。顺序有讲究：可恢复的工具输出最先被折叠，对话原文最后才动。原因很直接——工具输出通常能从文件或日志重新拿到，对话原文不能。

保留期默认 30 天。启动与 agent 拆除时清理过期行；配置成 `0` 表示永久保留，代价是无界增长，库超过 1 GiB 时只打一条告警（`config.py:1288-1297`；`src/qwenpaw/agents/context/scroll/history.py:1183`；`src/qwenpaw/agents/context/__init__.py:62, 108-112`）。README 说的“完整逐字历史”，在这个默认值下是“最近 30 天的完整逐字历史”。

## 第三层：ReMe 存的是被蒸馏过的 Markdown

第三层常被读成“把聊天记录也扔进向量库”，代码不是这样分工的。ReMe 的配置只监听两个目录：`daily_dir` 和 `digest_dir`，后缀只收 `.md`。注释写明了理由：原始对话日志的检索归 scroll 的 `recall_history`，ReMe 只索引蒸馏后的记忆 Markdown，两套系统不重复建索引（`src/qwenpaw/agents/memory/reme_config.py:57-62`）。

所以三层不是同一份数据的三份拷贝，而是三种粒度、三个写入者：

| 层 | 存什么 | 谁写入 | 默认生命周期 |
| --- | --- | --- | --- |
| 工作窗口 | 当前上下文里的轮次 | 运行时 | 超出 token 阈值即压缩 |
| `history.db` | 逐字对话与工具输出 | 每轮写穿 | 30 天 |
| ReMe 知识库 | daily/digest 两类 Markdown | 记忆整理任务 | 跟随文件 |

![QwenPaw 的三层记忆与两条召回路径](/images/qwenpaw-memory-layers.svg)

图中上半部分是每个轮次都走的写穿与压缩，下半部分是 ReMe 的独立索引；中间 `history.db` 的两条召回路径共用同一个库，但一条是参数化 SQL，另一条执行模型写的 Python，沙箱要求也因此不同。

这份知识库通过 `MemoryMiddleware` 接回运行时：每个用户轮次的第一次模型调用前，按最新一条外部用户消息做一次 `auto_memory_search`，把命中的记忆消息临时注入消息列表，同一轮的后续调用复用缓存；自动化来源的请求跳过这一步（`src/qwenpaw/agents/middlewares.py:125-181`）。注入是临时的，轮次切换时缓存被替换，不会把检索结果写回长期记忆。

“自进化”（self-evolving）在这个结构里的含义也就具体了：每天或每次整理产生的 Markdown 不断进入 `daily_dir` / `digest_dir`，ReMe 重建索引，下一次检索就能命中。它不等于模型自己改写权重，也不等于把全部聊天记录自动变成知识。

## 召回的两条路：一条不需要沙箱，一条必须有

被压缩掉的轮次要靠召回工具找回来。QwenPaw 提供了两个入口，安全边界完全不同。

第一个是结构化的 `recall_history`，支持 `expand`、`search` 等参数化操作。它执行的是一条绑定了参数的只读 SQL，在进程内跑，没有沙箱，也没有审批，注册为 `internal` 治理类型（`src/qwenpaw/agents/context/scroll/recall_tool.py:1-15`）。代码注释解释了为什么可以这样：模型只能控制标量参数，控制不了 SQL 文本和要执行的代码，没有需要隔离的东西。

第二个是 `recall_history_python`，给“列会话、写自定义聚合、建临时表”这类逃逸需求用。它执行的是模型自己写的 Python，沙箱（sandbox）是唯一的隔离边界；拿不到沙箱配置时默认拒绝运行（fail-closed），除非部署层环境变量 `QWENPAW_ALLOW_UNSANDBOXED_RECALL` 与 agent 配置同时放行（`src/qwenpaw/agents/context/scroll/repl.py:95-115`；`src/qwenpaw/agents/context/__init__.py:37-53`）。放行的含义是“以 agent 用户身份在宿主机执行任意代码，零隔离”，注释建议只用于可信的本地开发环境。

这条分界比“工具可不可信”更可操作：决定要不要沙箱的不是工具名字，而是模型能不能控制被执行的代码。参数化查询不需要，模型写的 Python 需要。

## 权限链：四个关卡，一个默认级别

一次工具调用要过四道关：执行级别、guardian 检查、自动拒绝规则、审批。任何一道给出 DENY 或 ASK，后面的行为就变了。

执行级别（execution level）有五个值：`STRICT` 全部审批，`SMART` 低风险放行、中高风险审批，`JEV` 在 SMART 之上加一次决策模型预检，`AUTO` 只检查受保护工具，`OFF` 全关（`src/qwenpaw/security/tool_guard/execution_level.py:15-55`）。agent 配置里的默认值是 `AUTO`（`src/qwenpaw/config/config.py:2582-2585`）。`SMART` 在注释里自称 “recommended”，但它不是默认值。

两者的差别在处置而不是覆盖面。同一次 `read_file` 只命中低风险发现时，`AUTO` 仍会弹审批，`SMART` 直接放行（`src/qwenpaw/runtime/tool_guard.py:282-300`）。如果部署里没有人盯着审批弹窗，`AUTO` 的效果是让这类调用停在等待上；`SMART` 的效果是让它过去。选哪个不是安全强度问题，是“谁来承担误判”的问题。

级别解析的顺序是：会话级覆盖 → 特定会话强制 `STRICT` → `agent.json` 的 `approval_level` → 没有绑定 `agent_id` 或配置读取失败时回退 `"bypass"`（`src/qwenpaw/runtime/tool_guard.py:85-127`）。回退到 bypass 时，工具调用直接放行，理由是“没有 agent 身份可归属”。这意味着通过 API 创建、构造时没传 `agent_id` 的工具实例会绕过整套判定；判断一个部署的实际级别，要看工具构造路径，不能只看 `config.json` 的默认值。

`AUTO` 的实际覆盖面由 `guarded_tools` 决定。内置默认集合是八个工具：`execute_shell_command`、`read_file`、`write_file`、`edit_file`、`append_file`、`send_file_to_user`、`view_text_file`、`write_text_file`（`src/qwenpaw/security/tool_guard/utils.py:19-29`）。不在集合里的工具仍会经过常驻守护者（guardian）的检查，只是不走完整规则集（`runtime/tool_guard.py:239-248`）。默认的四个 guardian 是共享安全（SharedSafety，灾难命令与系统权力）、文件路径（FilePath）、规则（RuleBased）和 shell 逃逸（ShellEvasion）（`security/tool_guard/engine.py:91-122`）。

检查出问题之后，流程分三支：命中自动拒绝规则直接 DENY；`SMART` 下低风险直接放行；其余请求用户审批（`runtime/tool_guard.py:278-305`）。自动拒绝规则默认只有一条 `SAFETY_CHECKS_DESTRUCTIVE_COMMAND`，注释限定为“灾难性的 wipe、mkfs、dd”（`config.py:3152-3162`）。也就是说，`AUTO` 下普通的风险发现不会静默放行，会弹审批；但只有灾难命令会被无条件拒绝。

File Guard 是路径匹配的另一层。它默认开启，但 `sensitive_files` 为空，默认只覆盖工作区的 `.secret` 目录和用户目录下的 `.qwenpaw.secret`、旧版 `.copaw.secret`；“允许预览工作区外文件”默认是 `True`（`config.py:3169-3174`；`security/tool_guard/guardians/file_guardian.py:36-67`；`constant.py:103-113`）。它保护的是“明确列出的敏感路径”，不是“所有工作区外的读”。

Skill Scanner 是技能落盘前的扫描。模式默认 `warn`：扫描、记录、但不阻止（`config.py:3196-3202`）。有效模式按环境变量、配置、后备值依次解析，配置读不到时才回退到 `block`（`security/skill_scanner/__init__.py:97-109`）。扫描器本身是 YAML 正则签名匹配（`analyzers/pattern_analyzer.py:232-243`），只有 `block` 模式才会抛错阻止技能安装（`skill_scanner/__init__.py:397-433`）。

## 沙箱：默认关闭，而且可以经批准绕过

沙箱的执行开关 `sandbox_enabled` 默认是 `False`。配置注释把两种情况都写明了：开启时，没有命中规则的 shell 工具在沙箱里执行，不弹审批；关闭时，这类调用直接在宿主机执行，也不弹审批。两种情况都不影响已有的敏感文件与危险命令拦截（`config.py:3224-3234`）。

后端按平台选择：macOS 用 Seatbelt，Linux 优先 Bubblewrap，其次 Landlock（5.13+），都没有则 `NONE`；Windows 使用原生隔离。生命周期是每次工具调用创建并销毁（`src/qwenpaw/sandbox/__init__.py:3-15`；`src/qwenpaw/sandbox/config.py:665-670`）。每次重建的代价是重复做进程与命名空间设置，好处是上一次调用的文件描述符、环境变量和挂载状态不会留给下一次。探测不到 Bubblewrap 或 Landlock 时，结果是 `NONE`，此时 `sandbox_enabled=True` 也不会产生隔离效果；配置开关和后端能力是两件事，部署时要分别确认。

关键的一段在 `PolicyGuardedTool` 的执行路径上。沙箱里的执行返回 DENIED 时，它会请求用户批准；用户批准后，代码去掉 `sandbox_config`、把 `_qp_sandbox_mode` 置回 `False`，在宿主机上重试同一次调用（`src/qwenpaw/governance/tool_adapter.py:517-527, 632-637`）。沙箱在这里是默认执行环境，不是不可绕过的强制边界。能说服用户，就能出箱。

![工具调用经过的四道关卡](/images/qwenpaw-tool-permission-chain.svg)

图中把审批与沙箱的关系画成两条回路：guardian 发现风险时走审批，沙箱执行被拒时也走审批；后者批准后的落点是宿主机，不是沙箱内的放行。

## 这些默认值假设了什么

把默认值连起来看，QwenPaw 假设的部署形态是清楚的：单用户、本机、输入基本可信。审批的人就是机器的使用者，所以 `AUTO` 加弹窗足够；沙箱默认关闭，因为用户自己就是信任边界；技能扫描默认只告警，因为技能来源是用户自己挑的。README 的“安全内置”描述的是这些能力存在，不是它们默认全开。

这个假设在两种场景下会失效。第一种是多用户或多租户部署：审批人不再等于数据所有者，`AUTO` 下“弹给当前用户”的判定就不够了。第二种是把 18 个消息渠道接到同一个实例上：外部群聊、私信、邮件都成了输入，模型可能被外部内容诱导去调用 shell 或读文件，而默认的 skill 扫描不阻断、沙箱不启用。仓库确实带了 18 个官方频道适配器（`src/qwenpaw/plugins/official_channel_catalog.py:9-134`），这意味着“本地个人助理”的默认值会被拿来跑“对外服务”的负载。

保留期也是同样的问题。30 天对个人机器是“上周说过什么还能查”，对共享机器则是“任何能读 `history.db` 的进程都能看到最近 30 天的原文”。设为 `0` 把窗口拉长到无限，代价是库无界增长，只有 1 GiB 时的一条告警。这个值同时是功能参数和数据保留策略，改之前要同时想清楚查询需求和合规要求。

如果要把这套默认值用在可信边界之外，有五个开关值得先改：

1. `security.sandbox_enabled` 设为 `True`，并确认 `probe_sandbox_support()` 实际选到了 Bubblewrap 或 Landlock，而不是 `NONE`。
2. `approval_level` 从 `AUTO` 改成 `SMART` 或 `STRICT`，让低风险之外的发现进入审批。
3. `security.skill_scanner.mode` 改成 `block`，否则扫描只写日志。
4. `security.file_guard.sensitive_files` 显式列出密钥、凭据、SSH 目录等路径；默认集合只有两个 secret 目录。
5. `history_retention_days` 按合规要求显式设置；默认 30 天，`0` 是无界保留。

这些改动不会让系统变成强隔离沙箱。它们只是把默认值从“信任本机用户”挪到“默认怀疑输入”。真正的隔离强度还取决于 Bubblewrap/Landlock 的可用性、宿主机内核版本，以及审批流程会不会被自动化绕过。

## 基线与核对口径

本文为静态源码与默认配置剖析，锚定 QwenPaw 开源仓库提交 `5d4f8fd`（2026-10-29，包版本 `2.3.0b2`；彼时 PyPI 稳定版为 `2.2.2.post1`，最新预发布为 `2.3.0b1`），正文所有 `file:line` 行为与默认值均以该提交为准。文中未执行实机隔离压测，实际沙箱隔离强度取决于部署宿主机的内核版本与 Bubblewrap / Landlock 可用性。

此外，仓库在 ACP 命名上存在一处口径差异：README 写作 Agent Communication Protocol，但实际依赖为 `agent-client-protocol`，服务端代码面向 Zed、OpenCode 的 stdio JSON-RPC 接入（`src/qwenpaw/agents/acp/server.py:1-8`；`pyproject.toml:46`），行为更接近编辑器侧的 Agent Client Protocol；本文按源码实际实现描述。

---

> **站内延伸阅读**：关于 Agent 运行时的前缀缓存边界、分层压缩定量对比与并发安全工具管线，可看[《深入 Coding Agent Runtime 架构原理》]({{< relref "2026-12-20-coding-agent-runtime-architecture-principles.md" >}})；关于工具循环与沙箱底层实现，可看[《OpenAI Codex 源码剖析》]({{< relref "2026-08-22-codex-agent-runtime-source-notes.md" >}}) 与 [《Bubblewrap：五千行 C 代码如何构建 Linux 用户态沙箱》]({{< relref "2026-08-24-dive-bubblewrap.md" >}})。
