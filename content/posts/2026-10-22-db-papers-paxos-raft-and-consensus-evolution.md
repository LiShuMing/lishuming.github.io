---
title: "分布式共识协议演进精读：Paxos 泛化与 Quorum 弱化、Generalized Consensus、Raft 证明边界与 Ark 工程实践"
date: 2026-10-22T13:30:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-paxos-raft-and-consensus-evolution"
description: "从 FLP 不可能定理与异步网络脑裂防线出发，串联精读 Heidi Howard 非对称 Quorum 与 Paxos 泛化、单次写寄存器统一共识与无主可交换命令、Raft 强领导者与 Figure 8 幽灵回滚反例、Ongaro 博士论文成员变更与线性化读边界，以及 MongoDB 前身 Ark 的拉式复制确认栅栏。"
categories: ["数据库"]
tags: ["论文精读", "分布式共识", "Paxos", "Raft"]
series: ["数据库经典论文精读"]
toc: true
math: true
---

> 本系列第 10/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：事务隔离与分布式存储]({{< relref "2026-10-22-db-papers-isolation-concurrency-and-distributed-transactions.md" >}})

设想机架上只摆着两台数据库服务器 `N1` 和 `N2`，中间隔着一台随时可能丢包、或者把数据包卡住 10 秒的普通以太网交换机。这时客户端甲连上 `N1` 写 `x = 1`，客户端乙连上 `N2` 写 `x = 2`。在没有全局共享时钟的异步网络里，`N1` 等不到 `N2` 的回音，永远分不清对面究竟是拔电烧毁了，还是活得好好的、只是回包堵在路由器队列里。

面对这种两难，两种最直白的规则都会出问题。要是允许 `N1` 和 `N2` 在失联时各自拍板提交，两台机器马上分裂出 `x = 1` 和 `x = 2` 两个平行版本（脑裂，Split-Brain），账本直接作废。反过来，要是规定必须凑齐 `N1` 和 `N2` 两张赞成票才能提交，任意一台重启维护，整个库就当场停摆，连单节点故障都扛不住。

1985 年的 **FLP 不可能定理**（Fischer-Lynch-Paterson）把这层困境定成了数学上限。在完全异步、允许哪怕 1 个节点崩溃的网络里，不存在确定性算法能同时守住安全性（Safety，绝不达成冲突决议）和活性（Liveness，有限步内结束）。只要系统快要跨过决策临界点，敌手调度器就能精准延迟一条关键消息，把集群永远拖在左右摇摆的双价态（Bivalent State）里。

纯异步确定性共识既然无解，现代分布式数据库靠什么立住脚跟？答案是一刀清楚的切分。**安全性与物理时间完全剥离，只依赖单调递增的逻辑纪元（Epoch / Ballot / Term）和必然相交的法定人数集合（Intersecting Quorums）。** 活性则交给部分同步假设下的随机化超时或稳定主节点去争取。 哪怕全网时钟错乱、消息卡上三天，系统顶多暂时选不出主而停写，却绝不会吐出半字节自相矛盾的脏决议。

## 走出教科书的两个思维定式：对称多数派与“过半即安全”

引入“至少 3 节点取多数派（\(\lfloor N/2 \rfloor + 1\)）加单一 Leader 串行复制日志”这套范式后，很多工程师对共识的理解就停在这里了。可真正走进广域网和生产级存储引擎，两条流传最广的直觉其实经不起推敲。

第一条定式是觉得“Paxos 必须处处用 \(\lfloor N/2 \rfloor + 1\) 的对称多数派，且必须靠单一主节点给所有命令排全序”。其实不然。在单值共识里，同一个纪元内部之所以不会写出两个冲突值，靠的是“每个纪元唯一归属一个提议者”，压根没用到法定人数相交。法定人数相交真正派上用场的时刻，只有新纪元的第一阶段（读历史）去撞旧纪元的第二阶段（已写状态）。看穿这层之后，稳态写完全可以只等极少数节点（比如 5 节点只等 2 台），互不干扰的并发写甚至不用主节点排序，1 次网络往返（1 RTT）就能落盘。

第二条定式更危险：“只要一条日志落盘到了 \(\lfloor N/2 \rfloor + 1\) 个多数派节点，它就铁定提交、绝不会回滚。”这也是错的。不管是在强领导者推式复制的 Raft（著名的 `Figure 8` 反例），还是异步拉式链状复制的 MongoDB / Ark（`Problem 3.1` 缺陷）里，都会出现反直觉一幕。一条已经躺在 5 台机器中 3 台磁盘上的旧任期日志，依然可能被持有更高任期的新主合法抹平。

作为这十篇系列的收官篇，我通读了 `lonng/db-papers` 共识专题下的 5 篇文献，其中包括两部合计超过 400 页的剑桥与斯坦福博士论文。下面顺着 Quorum 集合论泛化，一路看到工业界每道状态机护栏的来历：

| 论文与年份 | 切入维度 | 打破的隐含假设或工程盲区 | 核心数学不变式 / 协议原语 | 现实系统落点与代价边界 |
| :--- | :--- | :--- | :--- | :--- |
| **Howard (2018/19)** `#32` | Paxos 理论重构与非对称 Quorum | 推翻“同阶段 Quorum 必须相交”与“选值必取最高纪元” | 跨阶段定向交集 \(\forall f < e:\; Q_1^e \cap Q_2^f \neq \emptyset\)（计数特例 \(q_1 + q_2 > N\)）与排除不可能旧多数派的 `V_dec` | 稳态复制可缩减 \(Q_2\) 降延迟，代价是新主选举恢复需凑齐更大的 \(Q_1\) |
| **Howard & Mortier (2019)** `#30` | 共识底层抽象统一与 1-RTT 快路径 | 剥离选主/角色术语，统一经典、Flexible、Fast 与主备重配 | 无限单次写持久寄存器序列 \(\{R_0, R_1, \dots\}\) + 四条写规则 + 共享纪元三元交集 \(A \cap B \cap C \neq \emptyset\) | 与 Lamport 可交换命令图（`c-structs`）互补，无冲突 1 RTT 直写，冲突退回协调 |
| **Raft Extended (2014)** `#33` | 可理解性强领导者状态机复制 | 消除乱序日志空洞，揭示“按副本数提交旧任期日志”的覆写灾难 | `(lastLogTerm, lastLogIndex)` 选举门禁 + **仅对 `currentTerm` 日志计数提交**并借匹配性质间接封存前缀 | 日志严格单向流动极易实现，但跨任期提交依赖当前任期新项（或上任 `no-op`）锚定 |
| **Ongaro PhD (2014)** `#31` | 共识从论文原型走向生产全栈闭环 | 补齐动态扩缩容脑裂防护、免写盘强一致读、快照与形式化证明边界 | 单步增删节点 \(C_{\text{old}} \to C_{\text{new}}\)、`Pre-Vote` 租约护栏、`ReadIndex` 心跳栅栏与 400 行 TLA+ 规约 | 诚实划定 TLA+ 仅覆盖固定成员核心安全性；成员变更与快照耦合处仍需严防工程越界 |
| **Ark (2014)** `#35` | 生产级拉式链状复制与动态写关注 | 揪出副本投赞成票后继续向旧主回传复制 `Ack` 导致 `majority` 写回滚的漏洞 | 词典序 `GTID` + 持久化 `maxVotedTermId` + **投赞成票后禁向低任期旧主发 `Ack` 栅栏** | 完美适配异步拉取与可逆回滚存储，直接奠定 MongoDB `pv1` 共识升级蓝图 |

---

## 打破同构多数派迷思：Paxos 泛化、寄存器公理与 1-RTT 快速共识

Leslie Lamport 的经典 Paxos 让几代工程师望而生畏，不只是因为古希腊城邦议会的隐喻。更实质的原因在于，它把几个本来可以正交拆开的设计决策——对称多数派、两阶段对称交集、单主独占槽位和按最高纪元机械搬运旧值——拧成了一个整块。剑桥大学 Heidi Howard 的系列研究，把这些绑在一起的假设一层层拆解了开来。

![Paxos 共识泛化谱系：从对称多数派到跨阶段非对称 Quorum 与 1-RTT 冲突恢复](/images/diagrams/paper-cons-flexible-generalized-quorums.svg)

### Howard（2018/2019）：Distributed Consensus Revised——拆解 Paxos 的三重隐含冗余 {#paper-32}

- **论文来源**：Heidi Howard, *Distributed Consensus Revised*, University of Cambridge PhD Dissertation (Tech Report UCAM-CL-TR-935), 2018/2019 · [原始 PDF（共 151 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/distributed-consensus-revised.pdf)（经典 Paxos 持久化顺序引理见 Lemma 7–8 PDF p. 40；跨阶段非对称 Quorum 见 Revision A PDF p. 76；纪元定向交集与历史复用见 Revision B–C PDF pp. 81–94；`V_dec` 五节点算例见 PDF p. 105；共享纪元三元交集见 PDF pp. 122–138）。

动刀改造 Paxos 之前，Howard 先在第二章把单值经典 Paxos 的磁盘持久化前提抠到了字节级（Lemma 7–8，PDF p. 40）。每个 Acceptor 要持久存两个状态：承诺不再理会更低编号的纪元上界 `e_pro`，以及已接受提案的纪元和值 `(e_acc, val)`。为什么落盘必须死守 \(e_{\text{pro}} \ge e_{\text{acc}}\)？看一次反顺序刷盘的断电事故就懂了：

1. 3 节点集群 `{A1, A2, A3}` 里，`A1` 和 `A2` 收到纪元 `5` 的提案 `(5, x)`。假如实现里为了省一次 `fsync`，`A2` 先把 `(e_acc=5, val=x)` 写进数据文件，还没来得及把元数据文件里的 `e_pro` 从 `3` 改成 `5` 就断电了。
2. 这时 `(5, x)` 已经在 `{A1, A2}` 凑齐多数派并回复客户端成功，紧接着 `A1` 断网隔离。
3. `A2` 重启后，磁盘上是矛盾的 `e_pro = 3, e_acc = 5`。此时迟到的旧提议者带着纪元 `4` 发来 `Propose(4, y)`：因为 `4 >= e_pro(3)`，`A2` 竟然合法放行并用 `(4, y)` 倒退覆盖了 `(5, x)`，联手 `A3` 把已提交的 `x` 改成了 `y`。

所以每次接受更高纪元提案时，必须把 `e_pro` 和 `(e_acc, val)` 放进同一条原子落盘记录，或者严格先刷 `e_pro` 再刷 `e_acc`。夯实这层地基后，论文沿着“安全性到底在哪一步真正用到了集合相交”做了三次递进松绑。

#### 第一重松绑（Revision A）：同阶段互不相交与 Flexible Paxos（PDF p. 76）

经典 Paxos 要求所有第一阶段（Prepare/Promise）和第二阶段（Propose/Accept）的法定人数集一律取多数派 \(\lfloor N/2 \rfloor + 1\)，保证任意两集合相交。可仔细拆开问两句：
- 两个不同纪元的第一阶段集合 \(Q_1, Q'_1\) 需要相交吗？不需要，Phase 1 只负责探路读历史，不拍板决议。
- 两个不同纪元的第二阶段集合 \(Q_2, Q'_2\) 需要直接相交吗？也不需要。同一纪元里只有一个独占提议者，自己不会跟自己打架；跨纪元 \(f < e\) 的安全交接，全靠高纪元 \(e\) 的第一阶段集合 \(Q_1\) 撞见低纪元 \(f\) 的第二阶段集合 \(Q_2\) 里至少一个知情节点来传递：

> "There is no need to require that phase one quorums intersect with each other nor that phase two quorums intersect with each other. Since no intersection is required within phases, quorums within each phase of Classic Paxos can be disjoint." *(PDF p. 76)*

写成数学公理，经典同构多数派就松绑成了 **Flexible Paxos** 的跨阶段交集条件：

$$\forall Q_1 \in \mathcal{Q}_1,\; \forall Q_2 \in \mathcal{Q}_2:\quad Q_1 \cap Q_2 \neq \emptyset \qquad (\text{按节点计数特例：}\; q_1 + q_2 > N)$$

把几种常见的法定人数几何排进同一张账本里，这颗旋钮在真实集群里的威力一眼就能看出来：

| 法定人数构造方案 | 节点总数 \(N\) | 选主探测集 \(Q_1\) | 稳态复制集 \(Q_2\) | 稳态复制等待代价 | 稳态可容忍宕机数 | 选主恢复可容忍宕机数 |
| :--- | :---: | :---: | :---: | :--- | :---: | :---: |
| **经典对称多数派** | `5` | 任意 `3` 节点 | 任意 `3` 节点 | 需等跨机房第 3 快节点 | `2` 台 | `2` 台 |
| **非对称写加速（Flexible）** | `5` | 任意 `4` 节点 | 任意 **`2`** 节点 | **主 + 本地最近 1 从即提交！** | **`3` 台** | `1` 台（\(5 - 4 = 1\)） |
| **大规模非对称写加速** | `9` | 任意 `7` 节点 | 任意 **`3`** 节点 | 9 副本仅等最近 3 节点 | **`6` 台** | `2` 台（\(9 - 7 = 2\)） |
| **二维网格 Quorum（Grid）** | `9` (`3×3`) | 任意 `1` 整列（`3` 台） | 任意 `1` 整行（`3` 台） | 行列必交于 1 点，**双阶段均仅需 3 台！** | 最坏 `2` 台（整行挂） | 最坏 `2` 台（整列挂） |
| **共享纪元快路径（Fast）** | `5` | 任意 `4` 节点 | 任意 **`4`** 节点 | 无主 1 RTT 直写，需三元交集 \(4+8>10\) | `1` 台（退慢路径可抗 `2` 台） | `1` 台（若 \(q_1=3\) 则快写需 `4` 台） |

盯住第二行 \(N = 5, q_2 = 2, q_1 = 4\) 这个配置。主节点稳态下跑成千上万次的都是 Phase 2 日志复制，Phase 1 选主只在主挂了的时候偶发跑一次。把 \(q_2\) 压成 `2` 后，主节点只和同机架或同城可用区的 1 台从节点握手就能回客户端，直接省掉跨大洲 RTT。换来的代价很明确：万一主节点宕机，重选新主时得凑齐 4 台存活节点。

#### 第二重松绑（Revision B & C）：纪元定向交集与排除“不可能旧多数派”的 `V_dec`（PDF pp. 81–105）

顺着时间轴再往前看一步：纪元 \(e\) 的第一阶段其实不用跟未来更高纪元的 \(Q_2\) 相交，只要与所有严格小于它的历史纪元 \(f < e\) 的第二阶段相交就行：

> "We require only that a phase one quorum of the epoch e (Qe1) intersects with the phase two quorums (Qf2) for all smaller epochs, {f ∈ E|f < e}" *(PDF p. 81)*

这条推论立刻带出两个实用结果。首先，最小初始纪元 \(e_{\min}\) 前面空无一人（\(\{f \mid f < e_{\min}\} = \emptyset\)），只要它归属唯一默认主节点，天生就可以跳过 Phase 1。其次是历史复用（Revision C，PDF pp. 92–94）。如果新提议者在纪元 \(e\) 第一阶段收到某节点报来的已接受记录 `(f, v)`，说明提议者 \(f\) 当年提 `v` 前已经查清并封存了所有 `< f` 的老纪元。这样一来，当前只需覆检的区间就从 \([0, e)\) 收窄成了 \((f_{\max}, e)\)。

更让人拍案的是 PDF p. 105 的 5 节点算例，它直接拆穿了“Paxos 第一阶段必须机械采纳最高已接受纪元值（Highest-Epoch Rule）”的常见误解。设 5 个 Acceptor \(\{A_1, A_2, A_3, A_4, A_5\}\) 采用常规 3 节点多数派（\(q_2 = 3\)），纪元 `4` 的提议者收到了前 4 个节点的 Promise 回执（\(A_5\) 超时未回）：

| 节点 | 承诺纪元 `e_pro` | 汇报已接受 `(e_acc, val)` | 对各历史纪元可能投票情况的反推证据 |
| :---: | :---: | :---: | :--- |
| `A1` | `4` | `(3, b)` | 在纪元 `3` 接受了 `b`；**同时在被 `(3, b)` 覆盖前，它也可能曾在纪元 `1` 或 `2` 投过票！** |
| `A2` | `4` | `(2, a)` | 在纪元 `2` 接受了 `a`；因 `e_acc = 2 < 3`，**铁定从未在纪元 `3` 投过赞成票！** |
| `A3` | `4` | `(1, a)` | 在纪元 `1` 接受了 `a`；因 `e_acc = 1 < 2`，**铁定从未在纪元 `2` 或 `3` 投过赞成票！** |
| `A4` | `4` | `nil` | **在纪元 `1, 2, 3` 从未接受过任何提案！** |
| `A5` | （未响应） | `?` | 未知，最坏保守假设它在纪元 `1, 2, 3` 全都投过赞成票 |

按经典最高纪元规则，提议者看到 `A1` 报了最高纪元 `(3, b)`，就会照搬旧值 **`b`**。可拿集合论逐个历史纪元 \(f \in \{1, 2, 3\}\) 验算一遍“谁当年真有可能凑齐过 3 票”——凡是汇报等于 \(f\)、汇报大于 \(f\)（可能覆盖了旧记录）或未响应的节点，都算可能投过票：

- **验算纪元 `3` 的 `b`**：可能投过赞成票的只有 `{A1, A5}`，最多 2 台，凑不够 3 台（`A2, A3, A4` 已经作证自己在纪元 `3` 没投过）。所以 `b` 绝不可能在纪元 `3` 达成过决议。
- **验算纪元 `2` 的 `a`**：可能投过赞成票的包括 `A2`（现存 `(2, a)`）、`A1`（现存 `(3, b)`，之前可能写过 `(2, a)`）和沉默的 `A5`，刚好凑成 `{A1, A2, A5}` 满 3 台。真正潜在已决的候选值是 **`a`**（\(V_{\text{dec}} = \{a\}\)）。

那为什么经典单主 Paxos 当年选 `b` 也没闯祸？因为在经典规则下，纪元 `3` 的提议者如果当初发现 `a` 可能已决，它自己就会被迫提 `a`，写不出 `b`。可一旦迈入多提议者共享纪元、或者放宽了冗余约束的泛化协议，盲选最高纪元的 `b` 就会把已决的 `a` 覆盖掉。反过来，假如上例里 `A2` 报的也是 `nil`，那纪元 `2` 和 `1` 也都凑不够 3 台，\(V_{\text{dec}} = \emptyset\)，纪元 `4` 的提议者就能直接写客户端新请求，不用替失败的前任搬运废案 `b`。

#### 第三重松绑：共享纪元与 1-RTT 冲突恢复三元交集（PDF pp. 122–138）

既然初始纪元能跳过 Phase 1，干脆让所有客户端共享同一个快速纪元 \(f\)、不经主节点直接 1 RTT 并发写 Acceptor 行不行？一旦放开同纪元直写，\(A_1, A_2\) 可能收到甲的 `a`，\(A_3, A_4\) 收到乙的 `b`。等后续恢复纪元 \(e > f\) 进来收拾残局时，普通二元交集 \(Q_1(e) \cap Q_2(f) \neq \emptyset\) 就不够用了，因为恢复者得分辨到底是 `a` 还是 `b` 有可能凑满过快速法定人数。论文证明充要条件必须升格为**三元交集（Triple Intersection）**：

$$\forall Q_1 \in \mathcal{Q}_1(e),\; \forall Q_{2a}, Q_{2b} \in \mathcal{Q}_2(f):\quad Q_1 \cap Q_{2a} \cap Q_{2b} \neq \emptyset$$

对称计数场景下，设恢复读集大小为 \(q_1\)、快写集大小为 \(q_2\)，拿鸽巢下界算一下公共节点数：

$$|Q_1 \cap Q_{2a} \cap Q_{2b}| \;\ge\; |Q_1| + |Q_{2a}| + |Q_{2b}| - 2N \;=\; q_1 + 2q_2 - 2N$$

要保证交集至少留 1 个公共见证节点，计数条件就是：

$$q_1 + 2q_2 > 2N \quad\Longleftrightarrow\quad q_2 > N - \frac{q_1}{2}$$

代入两组常见工程参数，经典数字立刻对上号：
- 如果系统要容忍 \(f\) 台机器永久宕机后还能恢复选主，恢复集最多取 \(q_1 = N - f\)，代入得 \(q_2 > \frac{N + f}{2}\)。结合 \(N \ge 2f + 1\)（最紧容错比 \(N = 3f + 1\) 时取 \(q_1 = 2f + 1, q_2 = 2f + 1\)），当恢复用经典多数派 \(q_1 = \lfloor N/2 \rfloor + 1\) 时，快写下界就落在著名的 **\(\lceil 3N/4 \rceil\)** 附近。
- 如果两阶段取同等规模 \(q_1 = q_2 = k\)，则 \(3k > 2N \implies k = \lfloor 2N/3 \rfloor + 1\)（例如 \(N = 5\) 时快写和恢复都取 `4` 台）。另外论文第 3.3 节还给了一个实用的第二阶段旁路优化（Phase-Two Bypass，PDF p. 55）：如果提议者在 Phase 1 发现已经有足够多节点在同一历史纪元接受了同一个值 `v`，说明 `v` 早已达成决议，不用再广播 Phase 2，直接宣布已决。

### Howard & Mortier（2019）与广义共识双翼：单次写寄存器公理 vs 可交换命令图 {#paper-30}

- **论文来源**：Heidi Howard, Richard Mortier, *A Generalised Solution to Distributed Consensus*, arXiv:1902.06776, 2019 · [原始 PDF（共 20 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/a-generalised-solution-to-distributed-consensus.pdf)（持久单次写寄存器与四条正确性规则见 `Figure 1–3` PDF p. 3；客户端状态判定表见 `Figure 5` PDF p. 5；快速冲突与提前终止算例见 `Figure 13–14` PDF pp. 9–10；主备直写零停顿重配见第 6 节 PDF pp. 10–11）。

把 `#32` 的拆解再往前推到底，能不能连 Proposer、Acceptor、Promise、Accept 这些用了三十年的术语也全扔掉？Howard 和 Mortier 用这篇 20 页的论文给出了一个异常干净的统一模型：**分布式共识不过是一组客户端，在各台服务器的无限单次写持久寄存器数组 \(\{R_0, R_1, R_2, \dots\}\) 上按四条铁律填表。**

> "each has a infinite series of write-once, persistent registers, {R0, R1, . . . }. Clients read and write registers on servers" *(PDF p. 2)*

每台机器上的第 \(i\) 号寄存器 \(R_i\) 一生只能从 `Unwritten` 单向改写一次：要么写进哨兵 `Written(nil)` 表示“我封死第 \(i\) 行了”，要么写进业务提案 `Written(v)`。所有机器上编号相同的第 \(i\) 个寄存器凑成第 \(i\) 个寄存器集（Register Set），各自配有法定人数簇 \(\mathcal{Q}(i)\)。它分两种模式：客户端独占型（Client-restricted，只许指定客户端写非空值）和全员开放型（Quorum-intersecting，允许任意客户端 1 RTT 直写）。

整个共识协议的安全性，全部收拢进 `Figure 3`（PDF p. 3）的四条写规则和 `Figure 5`（PDF p. 5）的四态判定表里：
1. **Rule 1（单次写持久性）**：写过的寄存器绝不改写；若已被写过其他值，直接把当前已存值原样返回。
2. **Rule 2（独占写资格）**：往独占型寄存器集写非空值 `v`，必须是分到该编号的唯一合法客户端。
3. **Rule 3（同集值唯一性）**：独占型集天然满足；开放型快速集允许客户端直接盲写请求值，靠三元交集兜底。
4. **Rule 4（跨前缀历史继承）**：除了开放型盲写，任何客户端往第 \(i\) 行写非空值 `v` 之前，必须先用 `Written(nil)` 封死 `0` 到 `i-1` 每一行的至少一个有效法定人数，防止旧行再凑齐新决议，再逐行查判定表核对历史。

把服务端单次写接口和客户端回溯逻辑写成伪代码（对照 `Figure 3 & 5`，PDF pp. 3–5），广义共识内核满打满算不过二十行：

```python
# 服务端原语：每个槽位 r 仅允许从 Unwritten 单向写入一次（持久化落盘）
def server_write_once(r: int, val_or_nil) -> Value:
    if R[r] == Unwritten:
        R[r] = Written(val_or_nil)  # Rule 1: 一旦写入永不更改
        persist(R[r])
    return R[r]  # 返回该寄存器最终锁定的真实值（可能是先前别人写入的值）

# 客户端在独占寄存器集 i 提案新值 client_val 前的历史封锁与判定（Rule 4）
def client_propose_at_row(i: int, client_val):
    # 1. 向前缀 0 .. i-1 每一行的读取封锁集 Q1(i) 广播 server_write_once(r, nil)
    prefix_views = seal_and_read_prefix(rows=range(0, i), quorum=Q1(i))
    # 2. 自顶向下（从 i-1 倒查回 0）对照判定表寻找可能已决的历史值
    chosen = client_val
    for r in reversed(range(0, i)):
        status = evaluate_decision_table(r, prefix_views[r], Q2_family=Q2(r))
        if status == Decided(v):
            return v  # 历史行已达成完整法定人数决议，直接返回结果！
        if status == Maybe(v):
            chosen = v  # 发现最早需要保护的潜在决议，强制继承！
            break       # 更高行的 Maybe 已包含更早行的继承链，无需继续下探
    # 3. 安全向第 i 行的写入法定人数 Q2(i) 写入最终选定的 chosen
    return write_quorum(row=i, val=chosen, quorum=Q2(i))
```

对照论文 `Figure 13–14`（PDF pp. 9–10），放到 4 服务器 \(\{S_0, S_1, S_2, S_3\}\) 上看具体填表过程。设开放型快速行 \(R_0\) 的法定人数大小为 `3`，独占恢复行 \(R_1\) 的封锁集大小也为 `3`（满足三元交集 \(3 + 3 + 3 > 2 \times 4\)），客户端不用死等慢节点就能解开冲突：

| 场景切片 | `S0` 的 `R0` | `S1` 的 `R0` | `S2` 的 `R0` | `S3` 的 `R0` | 恢复客户端写 `nil` 探测结果与 `Figure 5` 判定 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **场景 A：提前判定空行 (`Fig. 13`)** | `Written(a)` | **`Written(nil)`** | **`Written(nil)`** | （慢节点未回） | 无需等 `S3`！因已有 `2` 个 `nil`，存活非 `nil` 节点至多剩 `{S0, S3}` 共 2 台 < 3 台，当场判定 **`None`**，自由提案新值！ |
| **场景 B：并发双写冲突 (`Fig. 14`)** | `Written(a)` | `Written(a)` | `Written(b)` | （慢节点未回） | 封锁集 `{S0, S1, S2}` 看到两个 `a`、一个 `b`：即使 `S3` 写了 `b` 也只有 `{S2, S3}` 2 台 < 3 台；而若 `S3` 写了 `a` 则 `{S0, S1, S3}` 已满 3 台！唯一判定 **`Maybe a`**，必须在 `R1` 继承写 `a`！ |

站到这张寄存器矩阵上面看，过去花样繁多的共识变种全都退化成了配置表里的几行参数（PDF pp. 7–11）：

> "quorum intersection is required only between the phase one quorum for register set r and the phase two quorums of register sets 0 to r − 1." *(PDF p. 8)*

第 6 节还展示了一个极漂亮的例子：**零停顿主备重配（Reconfigurable Primary-Backup，PDF pp. 10–11）**。在传统印象里，“双机全同步主备（写满 `{S0, S1}` 才提交）”和“三节点多数派 Paxos”像是两个物种，前者主库 `S0` 一挂就得请外部协调服务（比如 ZooKeeper）切主。可放进单次写寄存器矩阵，只要把前后两段寄存器集排好参数，就能原生自举切主：

| 寄存器集区段 | 独占写入客户端 | 写入法定人数 \(\mathcal{Q}_2(r)\) | 后续行封锁集 \(\mathcal{Q}_1\) 对本行的交集要求 | 实际运行物理表现 |
| :--- | :---: | :---: | :--- | :--- |
| **`r = 0 .. k-1`（日常主备段）** | 主节点 `S0` | **`{{S0, S1}}`**（双全集） | 只需命中 `S0` **或** `S1` 任意 1 台即可封锁！ | `S0` 直接 1 RTT 写 `{S0, S1}`，闲置冷备 `S2` 零负载旁观 |
| **`r = k`（`S0` 故障接管行）** | 备节点 `S1` | **`{{S1, S2}}`**（切换新双集） | `S1` 仅读**自己本地磁盘**的 `0..k-1` 行写 `nil`！ | 因 `{S1} ∩ {S0, S1} = {S1} ≠ ∅`，**`S1` 零网络读即满足 Rule 4**，把未决状态安全搬入 `{S1, S2}`！ |
| **`r >= k + 1`（新稳态或多数派）** | 新主 / 任意节点 | `{{S1, S2}}` 或三节点多数派 | 与前序所有行的 \(\mathcal{Q}_2\) 逐行保持非空交集 | 彻底废除旧主 `S0` 写权限，传统主备复制与 Paxos 共识在同一张数学表格里融为一体！ |

收尾理论泛化前，还得补上 Generalized Consensus 在多命令维度上的另一只翅膀。这条路线来自 Leslie Lamport（2005）的命令历史结构（`c-structs`）和后来的 Egalitarian Paxos（EPaxos）。下一节 `#31` 博士论文第 11.5 节（PDF p. 184）也专门做过对比。把这两个正交维度放在一起看，现代低延迟广域共识的骨架就全清了：

| 泛化维度 | 单槽位寄存器与 Quorum 几何泛化 (`#32` / `#30`) | 多命令交换律与偏序图泛化 (Lamport `c-structs` / EPaxos) |
| :--- | :--- | :--- |
| **消除的冗余税** | 消除同阶段 Quorum 相交冗余与无冲突时的 Phase 1 选主 RTT | 消除**互不干扰命令**被迫排在单主后面串行领号的单点与跨洲转发瓶颈 |
| **核心代数工具** | 单次写持久寄存器集 + 跨阶段二元/三元集合交集 | 命令等价商集（若 \(C_1 \circ C_2 \equiv C_2 \circ C_1\)，则两顺序映射为同一个抽象 `c-struct`） |
| **1-RTT 快路径条件** | 客户端并发直写开放型寄存器集，无并发碰撞时 1 RTT 落盘 | 并发客户端各自修改不相交键（如 `k1` 与 `k2`），即使乱序抵达不同副本也因**可交换**而零冲突 1 RTT 提交 |
| **冲突恢复慢路径** | 同集撞车写出 \(v_a \neq v_b\) 时，升入更高寄存器集靠三元交集仲裁 | 仅当并发命令真正读写同一键（不可交换）时，才触发协调轮敲定二者偏序依赖边 |

两条路其实指向同一件事：凡是不影响状态机外部观测结果的顺序分歧和节点等待，都可以从稳态关键路径上剥出去。顺便体会一个小细节：“两条命令能不能交换”不只看它们改的是不是同一个键，还要看操作本身的代数语义。比如面对同一行库存 `x = 10`：
- 两个客户端并发盲写 `SET(x, 5)` 和 `SET(x, 3)`，先 5 后 3 得到 3，先 3 后 5 得到 5（\(C_1 \circ C_2 \neq C_2 \circ C_1\)），不可交换，撞车就得走慢路径排全序。
- 可如果发来的是无返回值增量扣减 `ADD(x, -2)` 和 `ADD(x, -3)`，先减 2 再减 3 还是反过来，最终库存都是 `5`（满足 \(C_1 \circ C_2 \equiv C_2 \circ C_1\)）。在 `c-struct` 下，哪怕打在同一个热点键上，纯可交换操作依然能绕开单主排序，走 1-RTT 快路径收敛。

---

## 强领导者范式与生产深水区：Raft 安全反例、博士论文扩展与 Ark 拉式复制

理论泛化把协议自由度拉到了最大，可在工程一线，自由度太大往往意味着隐蔽 Bug 满地爬。Multi-Paxos 允许不同日志槽位并发乱序达成决议，日志中间随时会出现空洞（Log Holes）；新主上台后还得逐槽补洞，还得小心别让状态机越过空洞乱序回放。

2014 年的 Raft 和同期的 Ark 选了一条相反的路：主动收紧协议不变量，把复杂性关进单向流动的强领导者管道和清晰的任期栅栏里。

![Raft 提交与成员变更安全边界及 Ark 拉式复制确认栅栏](/images/diagrams/paper-cons-raft-fig8-and-membership.svg)

### Ongaro & Ousterhout（2014）：Raft 强领导者解耦与 Figure 8 幽灵覆写反例 {#paper-33}

- **论文来源**：Diego Ongaro, John Ousterhout, *In Search of an Understandable Consensus Algorithm (Extended Version)*, USENIX ATC 2014 扩展技术报告 · [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/in-search-of-an-understandable-consensus-algorithm-%28extended-version%29.pdf)（浓缩协议全集见 `Figure 2` PDF p. 4；旧任期多数派回滚反例见 `Figure 8` PDF pp. 8–9；联合共识成员变更见 `Figure 10–11` PDF p. 11；快照与随机化选举超时压测见 `Figure 12–16` PDF pp. 12–15）。

Ongaro 和 Ousterhout 给 Raft 立下的头号规则，是强领导者（Strong Leader）单向数据流。日志永远只从 Leader 流向 Follower，Leader 绝不删改自己的日志，Follower 冲突的后缀则无条件被 Leader 截断覆写。

这句话马上引出一个绕不开的问题：既然新当选的 Leader 绝不向 Follower 拉补缺失日志，凭什么保证新主手里一定已经拿着之前所有已提交的日志（Leader Completeness）？

Raft 把这道安检直接挪到了拉票阶段（`RequestVote` RPC，PDF p. 8）。选民只要发现候选人的日志没有自己“新（up-to-date）”，当场拒绝投票。比谁更新的标尺是字典序：先比最后一条日志的任期号，任期一样再比日志长度：

> "If the logs have last entries with different terms, then the log with the later term is more up-to-date. If the logs end with the same term, then whichever log is longer is more up-to-date." *(PDF p. 8)*

乍一想，已提交日志占了多数派，新主选票也要拿多数派，交集里的公共节点似乎总能拦住落后候选人。但作者在 `Figure 8`（PDF pp. 8–9）里放出一幕五节点交错反例，证明如果新主按直觉“看到旧任期日志凑够 3/5 多数派就标已提交”，已提交的数据照样会被合法抹掉。

拿 5 台机器 `{S1, S2, S3, S4, S5}` 逐帧走一遍（假设索引 `1` 处全员已有 `term 1` 的初始日志）：

| 时刻与动作切片 | `S1` 日志 | `S2` 日志 | `S3` 日志 | `S4` 日志 | `S5` 日志 | 关键因果与危险信号剖析 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`(a)` `S1` 任 `term 2` 主** | `[1, 2]` | `[1, 2]` | `[1]` | `[1]` | `[1]` | `S1` 将 `(idx=2, term=2)` 复制给 `S2` 后断联（仅 `2/5` 副本） |
| **`(b)` `S5` 赢 `term 3` 主** | `[1, 2]` | `[1, 2]` | `[1]` | `[1]` | **`[1, 3]`** | `S5` 获 `{S3, S4, S5}` 3 票当选（尾日志同为 `[1]`），本地写 `(idx=2, term=3)` 后立刻断联 |
| **`(c)` `S1` 重启赢 `term 4` 主** | `[1, 2]` | `[1, 2]` | **`[1, 2]`** | `[1]` | `[1, 3]` | `S1` 凭尾任期 `2 > 1` 获 `{S1, S2, S3, S4}` 选票当选，接着把旧项 `(idx=2, term=2)` 补推给 `S3`！ |
| **`(d)` 致命陷阱分支** | 崩溃 | **`[1, 3]`** | **`[1, 3]`** | **`[1, 3]`** | **`[1, 3]`** | 在 `(c)` 末尾 `(idx=2, term=2)` **已占满 `{S1, S2, S3}` 过半多数派**！若此时算作已提交且 `S1` 崩溃，`S5` 随后在 `term 5` 拉票：因 `S5` 尾任期 **`3 > 2`**，`S2` 与 `S3` **必须合法投票给 `S5`**！`S5` 上台将全网 `idx=2` 覆写为 `term 3`，已提交数据灰飞烟灭！ |
| **`(e)` Raft 正确锚定分支** | `[1, 2, 4]` | `[1, 2, 4]` | `[1, 2, 4]` | `[1]` | `[1, 3]` | `S1` 在 `term 4` 绝不直接提交旧项 `2`，而是追加一条当前任期新项 `(idx=3, term=4)` 并复制到 `{S1, S2, S3}`；此刻三节点尾任期升至 **`4 > 3`**，`S5` 彻底丧失当选资格，旧项 `2` 被顺带永久锁死！ |

漏洞出在 `(c) -> (d)` 这一跳。`S3` 虽然存了 `(idx=2, term=2)`，可它的结尾任期 `2` 还是比不过 `S5` 手里那条从没复制出去的孤本 `(idx=2, term=3)`。因为新鲜度比较先看任期号，“旧任期日志占了多数派副本”并不等于“锁住了未来多数派选票”。（读原文 p. 9 时留意一处小笔误：正文第 9 行写成了 `as in 8(d)`，实际指正确提交分支 `8(e)`。）所以 Raft 补上了那条铁律：

> "Only log entries from the leader’s current term are committed by counting replicas; once an entry from the current term has been committed in this way, then all prior entries are committed indirectly because of the Log Matching Property." *(PDF p. 9)*

为什么加上“只对当前任期计数提交”，后面的新主就绝不会丢已提交日志？论文 `Figure 9`（PDF p. 9）的反证法非常漂亮，拆成四步很顺畅：

1. 假设任期 \(T\) 的主节点 \(\text{leader}_T\) 提交了当前任期日志 \(e\)，但后来有更高任期的主节点手里居然缺了 \(e\)。挑其中**任期编号最小**的失忆主节点，记为 \(\text{leader}_U\)（\(U > T\)）。
2. \(e\) 提交时占了某个复制多数派，\(\text{leader}_U\) 当选时拿了某个选票多数派，两边交集里至少有一个公共节点 `voter`。按最小反例假设，\(\text{leader}_U\) 之前没人缺过 \(e\)，所以 `voter` 投票给 \(\text{leader}_U\) 之前一定已经收存了 \(e\)。
3. 既然 `voter` 手里已经有 `(index(e), term = T)` 却还是投给了不含 \(e\) 的 \(\text{leader}_U\)，按选举新鲜度规则，\(\text{leader}_U\) 的最后一条日志只有两种可能：要么结尾任期严格大于 `voter`（至少 \(\ge T + 1\)），要么结尾任期同为 \(T\) 且日志不短于 `voter`。
4. 如果是后一种，凭日志匹配性质（Log Matching Property），\(\text{leader}_U\) 必然一字不差地包含 \(e\)，矛盾。如果是前一种，\(\text{leader}_U\) 带着一条任期 \(T' \in (T, U)\) 的尾日志，可造出这条日志的 \(\text{leader}_{T'}\) 任期小于 \(U\)、按最小反例必定持有 \(e\)，追加它时早就把前缀里的 \(e\) 一并传给了 \(\text{leader}_U\)，还是矛盾。证毕。

对照论文 `Figure 2`（PDF p. 4）的完整状态机规约，真写代码实现 Raft 时，最容易写出线上事故的两处护栏就在下面这二十行里：

```go
// 护栏 1（Follower 处理 AppendEntries 第 3 步）：仅在同位置任期冲突时截断！
// 严禁写成“无条件截断 prevLogIndex 之后的全部本地日志”——否则乱序迟到的旧心跳包
// 会把 Follower 已经收妥甚至已提交的更长日志后缀当场误删！
for i, entry := range req.Entries {
    idx := req.PrevLogIndex + 1 + i
    if idx <= len(log) && log[idx].Term != entry.Term {
        log = log[:idx] // 发现真实同下标异任期冲突，才截断冲突后缀
    }
    if idx > len(log) {
        log = append(log, entry)
    }
}

// 护栏 2（Leader 推进 commitIndex 规则）：必须严验 log[N].Term == currentTerm！
// 漏掉右边这个等号，就会在生产环境一模一样地复现 Figure 8(d) 的已提交数据丢失事故！
for N := len(log); N > commitIndex; N-- {
    if countReplicated(N) > len(peers)/2 && log[N].Term == currentTerm {
        commitIndex = N // 借日志匹配性质一次性间接封存 1..N 全部前缀
        break
    }
}
```

教学对照实验里，43 名高年级学生同堂测试，Raft 平均拿到 `25.7` 分，高于 Paxos 的 `20.8` 分（`Figure 14` PDF p. 14）。除此之外，论文第 5.6 节（PDF p. 10）还写明了保障活性的定量时序阶梯。安全性固然不看时间，但想在真实网络里选得出主、稳得住主，广播往返耗时 `broadcastTime`、选举超时 `electionTimeout` 和单机平均无故障时间 `MTBF` 必须隔开至少一个数量级：

$$\text{broadcastTime} \;\ll\; \text{electionTimeout} \;\ll\; \text{MTBF}$$

常见数据中心里 `broadcastTime` 大约 `0.5–20 ms`，把 `electionTimeout` 设在 **`150–300 ms`** 均匀随机区间，既不会因为正常心跳波动误重选，也能打破选票平分活锁。`Figure 16`（PDF p. 15）的 5 节点宕机压测表明，不加随机抖动时活锁超过 `10 s` 收敛不了，而只加 `12–24 ms` 随机宽度就能把平均故障接管压到 **`35 ms`**。

### Ongaro 博士论文（2014）：单步成员变更、ReadIndex 线性化读与 TLA+ 证明边界 {#paper-31}

- **论文来源**：Diego Ongaro, *Consensus: Bridging Theory and Practice*, Stanford University PhD Dissertation, Aug 2014 · [原始 PDF（共 258 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/consensus%3A-bridging-theory-and-practice.pdf)（时间与安全性分离原则见第 3 章 PDF p. 45；单节点成员变更与 `Pre-Vote` 扰动防御见第 4 章及第 9.6 节 PDF pp. 51–62, 155；日志快照与数组越界教训见第 5 章 PDF pp. 69–75；`ReadIndex` 线性化读与会话语义见第 6 章 PDF pp. 87–92；TLA+ 规约证明边界见第 8 章 PDF p. 134；与 Multi-Paxos \(\alpha\) 窗口及 EPaxos 对比见第 11 章 PDF pp. 175, 184）。

18 页会议论文讲透了 Raft 主干，而决定 etcd、TiKV、Consul、LogCabin 这些工业系统能不能稳跑的细节，全在 Ongaro 258 页的博士论文里。全书反复强调一条底线：物理时钟和超时只能影响快慢，绝不能碰对错：

> "One of our requirements for Raft is that safety must not depend on timing: the system must not produce incorrect results just because some event happens more quickly or slowly than expected. However, availability (the ability of the system to respond to clients in a timely manner) must inevitably depend on timing." *(PDF p. 45)*

沿着这条线，博士论文补齐了生产落地绕不开的四块深水区。

#### 1. 在线成员变更脑裂陷阱、单步增删与 `Pre-Vote` 孤岛免疫（第 4 章 & 第 9.6 节）

为什么不能直接一条广播把 3 节点配置 \(C_{\text{old}} = \{S_1, S_2, S_3\}\) 一步切成 5 节点 \(C_{\text{new}} = \{S_1..S_5\}\)？因为消息没法在所有机器上同一纳秒落地。设某一刻 \(S_1, S_2\) 还认 \(C_{\text{old}}\)，而 \(S_3, S_4, S_5\) 已经切到了 \(C_{\text{new}}\)：\(S_1\) 凑 `{S1, S2}`（`2/3` 旧多数派）就能当选旧主，同一毫秒 \(S_3\) 凑 `{S3, S4, S5}`（`3/5` 新多数派）也能当选新主，双主脑裂直接发生。

会议论文用双阶段联合共识（\(C_{\text{old,new}}\) 同时要求新旧两套配置过半）解开了这个结，而博士论文第 4.1 节更推荐**单节点变更（Single-Server Membership Changes）**：
- 每次配置变更最多只加或删 1 台机器（比如先 \(3 \to 4\) 提交，再 \(4 \to 5\) 提交）。这样相邻两代配置的多数派在算术上必然相交（\(N=3\) 的 `2` 加 \(N=4\) 的 `3` 大于 `4`；\(N=4\) 的 `3` 加 \(N=5\) 的 `3` 大于 `5`），省掉了复杂的联合中间态。唯一硬条件是：上一条成员变更日志还没提交前，Leader 绝不能发下一条。
- 另一个常见事故来自孤岛节点。被移出集群或单向断网的旧节点收不到心跳，会反复超时自增 `currentTerm`，重连后一封高任期拉票就会把健康真主打回 Follower（`Figure 4.7` PDF p. 61）。论文第 4.2.3 节和第 9.6 节（PDF p. 155）给出双保险：一是最小选举超时租约屏蔽，Follower 只要刚收到过合法 Leader 心跳，就丢弃任何 `RequestVote` 且不涨任期；二是 `Pre-Vote` 预投票，候选人在真自增持久 `currentTerm` 前先发试探请求，确定能拿到过半准许票才正式升任期参选。

#### 2. 免写盘强一致线性化读 `ReadIndex` 与客户端会话幂等（第 6 章 pp. 87–92）

如果连 `GET` 查询都写进 Raft 日志走一轮落盘，读吞吐立刻腰斩。可要是让 Leader 直接读本地内存返回，万一它刚被网络分区隔离、外面早已选出新主改了数据，客户端就会读到过期旧值。不依赖会漂移的物理时钟租约，怎么零写盘做严格线性化读？论文给出了如今广为采用的四步 **`ReadIndex` 协议**（PDF p. 90）：
1. **新主 `no-op` 锚定**：Leader 必须在当前任期至少提交过一条日志。为此新主上台第一件事就是写一条空 `no-op` 日志，因为受 `Figure 8` 限制，在这之前它连全局最新 `commitIndex` 推进到哪都不敢确定。
2. **锁定读水位**：把此刻的 `commitIndex` 记下来，作为本批读请求的 `readIndex`。
3. **纯内存心跳验主**：向集群发一轮不落盘的轻量心跳（并发读可以打包共用同一轮），拿到过半节点回执，证明记录 `readIndex` 之后还没有更高任期的新主出现。
4. **等状态机追平**：等本地 `lastApplied >= readIndex` 后直接读内存返回。再配合随快照持久化的客户端序列号去重表（Session Table），写请求超时重试也不会重复扣款。

把 `ReadIndex` 和第 5 章 `InstallSnapshot` 最容易写漏的护栏落成伪代码，结构就很清晰了：

```go
// Leader 处理线性化只读查询（免写 Raft 磁盘日志，支持成百上千并发读共享单轮心跳）
func (r *Raft) LinearizableRead(ctx Context, key Key) (Value, error) {
    if !r.hasCommittedEntryInCurrentTerm() {
        r.waitUntilInitialNoOpCommitted(ctx) // 必须等上任首条 no-op 锚定最新 commitIndex
    }
    readIdx := r.commitIndex
    // 发起纯内存轻量心跳，证明记录 readIdx 这一刻之后本节点依然握有多数派领导权
    if !r.broadcastHeartbeatQuorumAck(ctx) {
        return nil, ErrNotLeader
    }
    r.stateMachine.WaitUntilApplied(readIdx) // 等本地状态机追至 >= readIdx
    return r.stateMachine.Get(key), nil
}

// Follower 接收 InstallSnapshot 护栏（博士论文第 5.1 节 PDF p. 71）
func (r *Raft) HandleInstallSnapshot(snap Snapshot) {
    if snap.Term < r.currentTerm || snap.LastIndex <= r.commitIndex {
        return // 忽略网络中乱序迟到的过期快照！
    }
    // 关键护栏：若本地在快照边界处拥有同任期日志且后缀更长，必须保留后续日志条目！
    if r.log.HasEntry(snap.LastIndex, snap.LastTerm) {
        r.log.TruncatePrefixUpTo(snap.LastIndex) // 仅裁剪已入快照的前缀，绝不清空后缀
    } else {
        r.log.ResetEmptyAt(snap.LastIndex, snap.LastTerm)
        r.stateMachine.RestoreFrom(snap.Data)
    }
}
```

第 6.3 节（PDF pp. 88–89）还补了一个业务研发常忽略的内存边界：状态机里的客户端 Session 去重表不能无限涨，必须按容量或超时淘汰不活跃条目。万一失联很久的客户端重发旧序列号写请求，发现它的 Session 已经被驱逐：
- 系统绝不能静默当新请求再执行一遍，否则非幂等转账会扣两次款；
- 必须明确返回确定性的 `SESSION_EXPIRED` 错误，把不确定性诚实交回业务对账；而幂等只读请求压根不用占 Session 槽位。

#### 3. 并行刷盘网络流水线、独立快照陷阱与形式化证明的诚实边界（第 5、8、10、11 章）

在吞吐优化上，博士论文第 10 章（PDF p. 162）拆解了参考实现 LogCabin 的并行路径。Leader 收到写请求后，不傻等自己本地磁盘 `fsync` 完才发包，而是把“本地异步刷盘”和“向 Follower 并发推 `AppendEntries` 并在远端刷盘”完全重叠。加上批处理（Batching）和流水线（Pipelining，逐 Follower 维护 `nextIndex` 与 `matchIndex`），3 节点万兆网 100 并发写 1 KB 跑出了约 **19,500 ops/s**。

日志快照（第 5 章 pp. 69–75）由各节点独立生成，打包 `(lastIncludedIndex, lastIncludedTerm, 最新成员配置, 客户端会话表)`。作者专门记下了早期 LogCabin 的教训：代码隐式假设日志数组从下标 `1` 连续驻留内存，快照截断后频发越界崩溃（PDF p. 74）。第 11 章也点破了 Multi-Paxos 把并发窗口参数 \(\alpha\) 存进状态机本身时，前序空洞会引出死锁循环（PDF p. 175）。

最值得细读的，是第 8 章（PDF p. 134）对约 400 行 TLA+ 规约覆盖范围的坦诚说明：

> "We leave specifying and proving cluster membership, log compaction, and client interaction to future work, along with liveness and availability properties" *(PDF p. 134)*

TLA+ 锁死的只是固定成员集下的核心日志安全性，动态成员变更、快照截断、客户端会话和活性都在边界之外。果然论文发表次年，Ongaro 就在社区复盘了一处细微漏洞：如果允许尚未在当前任期提交 `no-op` 的新主直接追加第二条单节点变更，两步变更叠加仍能撬开交集缺口。形式化证明只担保模型以内的代码，跨模块拼接处永远要重新核对不变式。

### Kasheff & Walsh（2014）：Ark——异步拉式 Oplog 复制下的确认栅栏与工程闭环 {#paper-35}

- **论文来源**：Zardosht Kasheff, Leif Walsh, *Ark: A Real-World Consensus Implementation*, arXiv:1407.4765, 2014 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/ark%3A-a-real-world-consensus-implementation.pdf)（拉式链状复制与动态写关注背景见 PDF pp. 1–3；`Problem 3.1` 多数派确认回滚漏洞见 PDF pp. 4–5；`GTID`、持久化投票上界与禁 `Ack` 栅栏见 PDF pp. 6–8；三机房否决权扩展见 PDF p. 10）。

把视线接回上一篇 `#36` Abadi 在 PACELC 里点名批评过的早期 MongoDB（以及同源分支 TokuMX）。2014 年 Raft 论文已经公开发表，这类成熟文档数据库为什么不直接把旧复制层推倒换成标准 Raft？

Tokutek 的两位工程师 Kasheff 和 Walsh 在 Ark 论文开头列出了三条绕不开的存量包袱（PDF pp. 1–3）：
1. **拉式链状复制（Pull-based Chained Replication）**：和 Raft 主节点主动推日志不同，MongoDB 和 TokuMX 的从节点（Secondary）自己挑上游数据源（可以是 Primary，也可以是离自己更近的另一个 Secondary）拉取 `oplog`，组成多跳复制链分担主库跨机房出口带宽。
2. **先乐观入库，切主时反向回滚（Optimistic Apply + Rollback）**：从节点拉到 `oplog` 不等全局提交就直接应用到本地引擎，给弱一致从库读用；真切了新主发现自己多出一截未提交尾巴，再靠反向补偿把多出的事务剥掉。
3. **逐请求动态写关注（Per-Operation Write Concern）**：同一集群里，埋点日志可以传 `w: 1`（主库落盘即回），核心扣款则传 `w: majority`（等过半副本同步完并回 `Ack` 才报成功，承诺绝不回滚）。

早期协议的设计者以为，选新主要过半投票，`w: majority` 写也要过半落盘确认，两个多数派必然相交，那报过成功的 `w: majority` 写怎么可能被回滚？

论文第 3.1 节（`Problem 3.1`，PDF pp. 4–5）在 5 节点集群 `{A, B, C, D, E}` 上戳穿了这个错觉。根源出在异步拉式架构的一个盲区：**“投票选新主”和“拉取确认旧主日志”是两条互不通气的独立通道。** 对照下面这张表，能一眼看清旧版怎么弄丢一笔 `w: majority` 扣款，以及 Ark 怎么把口子封住：

| 时序步骤 | 事件与消息交错 (`5` 节点 `{A,B,C,D,E}`) | 旧版无栅栏复制表现 (`Problem 3.1`) | Ark 禁 `Ack` 栅栏表现 (`PDF p. 7`) |
| :---: | :--- | :--- | :--- |
| **1** | `A`（`term 1` 旧主）心跳偶发丢包，`B` 发起 `term 2` 选举，获 **`{B, C, D}`** 3 票当选新主（日志均停在 `op 100`） | `C, D` 投完赞成票，但后台拉取线程仍连在 `A` 上且无任期约束 | `B, C, D` 持久化 `maxVotedTermId = 2`，**立即关闭对 `< 2` 旧主的 `Ack` 资格！** |
| **2** | 客户端向尚不知情的旧主 `A` 发送关键写 `op 101`（指定 `w: majority`） | `A` 本地写入 `(1, 101)`（计 1 票），等待另外 2 台从节点拉取确认 | `A` 本地写入 `(1, 101)`（计 1 票），等待另外 2 台从节点拉取确认 |
| **3** | 从节点 `C, D, E` 的后台拉取链路从 `A` 拉走 `(1, 101)` 并试探应用到本地引擎 | `C` 与 `D` 顺着拉取链路向 `A` 回传 **`Ack(101)`**！`A` 凑齐 `{A,C,D}` 3 票，**向客户端返回 `majority` 成功！** | `C, D` 虽拉取试探应用了 `(1, 101)`，但因 `1 < maxVotedTermId(2)` **扣住 `Ack` 拒不回传**！仅 `E` 回 `Ack`，`A` 卡在 2 票超时报错！ |
| **4** | 网络恢复，`C, D, E` 切向真主 `B`（已写 `(2, 101')`），回滚旧分叉 `(1, 101)` | **严重事故**：客户端已拿到 `w: majority` 成功回执的扣款被静默回滚抹除！ | **安全闭环**：客户端从未收到虚假成功承诺，试探脏尾被干净回滚，持久契约毫发无损！ |

明明两边都够了多数派，交集 `{C, D}` 甚至有两台机器，旧版为什么还是丢了数据？因为 `C` 和 `D` 违背了时间契约：它们先在选举通道里发誓拥立新主 `B`（当时 `B` 的日志里还没有 `op 101`），转头却在复制通道里替旧主 `A` 的新写入盖了确认章。

找准病根，Ark 的三项改造非常克制（PDF pp. 6–8）：

1. **全局词典序 `GTID = (electionTermId, opid)` 与持久化 `maxVotedTermId`**：严禁对 `<= maxVotedTermId` 投赞成票（保证单任期单主），并对日志比自己旧的候选人投否决票 `veto`（同时照顾 3 机房 9 副本下的自定义跨机房写关注，PDF p. 10）。
2. **解耦“拉取试探应用”与“持久确认签收”的禁 `Ack` 栅栏（PDF p. 7）**：从节点在更高任期投出 `"yes"` 后，立刻截断对所有旧任期主节点的 `Ack` 回执，但数据拉取照常进行，以兼容选举流产的情况：

> "To solve Problem 3.1, we make one more simple change: a replica never acknowledges an update from a primary after it votes “yes” in a later election." *(PDF p. 7)*

> "Note that a replica may still copy and apply oplog entries from any member of the set, knowing that it may roll them back at any point in the future." *(PDF p. 7)*

3. **防流产选举饿死的 `maxKnownTermId` 心跳逼退（PDF p. 8）**：设想 `B` 发起的任期 `5` 选举流产了（只拿到 `{B, C}` 两票未过半）。此时任期 `4` 的旧主 `A` 仍是唯一主节点，可 `B` 和 `C` 已经永久停了对任期 `4` 的 `Ack`；万一 `E` 这时宕机，`A` 的 `w: majority` 写就会永远凑不够 3 票。为此 Ark 在每 2 秒一次的全员心跳里带上 `maxKnownTermId`（全网已知拿过至少 1 票的最高任期）。一旦旧主 `A` 发现 `maxKnownTermId (5) > A.term (4)`，立即主动退位（全链路有界约 12 秒），触发任期 `6` 的干净重选，恢复写入活性。

论文第 4 节（PDF p. 10）还解释了为什么要在普通选票外特意保留**否决票（`veto`）**，用来撑住企业级多机房自定义写关注。设想金融集群跨 `DC1, DC2, DC3` 三个机房，每机房 3 台，共 9 副本（普通多数派是 `5/9`）。一笔核心转账要求“覆盖 `DC1` 全部节点或跨两机房指定组合”，如果只靠 `5/9` 简单多数派选主，候选人可能绕开握有最新数据的局部子集当选。在 Ark 里，只要拉票请求碰到哪怕 **1 台**持有更新 `GTID` 的节点，一张 `veto` 就能直接叫停落后候选人，逼出数据最新的节点接管。

站在客户端视角，Ark 也有两条清晰的语义边界要记牢：
- **零假阳性，但允许网络丢包假阴性**：只要客户端收到 `w: majority` 成功回执，100% 永不回滚；但如果写入其实已在多数派落盘，偏偏回包给客户端时断网超时，这笔写仍可能被新主继承并生效（和 Raft/Paxos 一样，需要客户端序列号幂等去重）。
- **从库默认读的是试探态**：既然从节点会在全局提交前抢先应用 `oplog`，直连 Secondary 默认读到的是可能随切主回滚的乐观快照，必须升级到后来的 `readConcern: majority` 才能干净屏蔽未决尾巴。这套兼顾安全性与存量拉式引擎的方案，最终落成了 MongoDB 3.2 复制集协议 `pv1` 的骨架。

---

## 共识协议设计空间全景：从理论旋钮到主流工业实现

剥掉每篇论文各自的术语外壳，这五篇文献其实都在回答同一个核心状态机方程的四个问题：

1. **谁有资格在当前纪元写新值？（纪元归属与选主门禁）**
   - **Paxos / Howard 路线（`#32`、`#30`）**：允许任意节点带着任意粗糙的日志去跑 Phase 1，靠选上后向旧历史拉取并继承潜在已决值（Rule 4 / `V_dec`）补齐记忆；在开放型快速寄存器集里甚至允许所有客户端共享同一纪元并发盲写。
   - **Raft / Ark 路线（`#33`、`#31`、`#35`）**：反过来把历史完整性检查前置到拉票那一刻，日志不够新（`(lastTerm, lastIndex)` 或 `GTID` 落后）的候选人连当选资格都没有。代价就是像 `Figure 8` 那样，绝不能直接按副本数提交旧任期日志，必须靠当前任期新项间接锁死前缀。

2. **稳态写一笔数据要等几台机器？（Quorum 几何解耦）**
   - 经典方案把选主集 \(Q_1\) 和稳态写集 \(Q_2\) 绑死在 \(\lfloor N/2 \rfloor + 1\)。Flexible Paxos 证明只要满足 \(Q_1 \cap Q_2 \neq \emptyset\) 就够了：可以拿更大的偶发恢复集 \(Q_1\) 换更小的日常复制集 \(Q_2\)，也可以用二维网格把两边同时压到 \(\sqrt{N}\)。如果要开无主 1-RTT 快路径，则要升级到三元交集 \(Q_1 \cap Q_{2a} \cap Q_{2b} \neq \emptyset\) 来消解并发写碰撞。

3. **推式管道还是拉式拓扑？（数据流与控制流分离）**
   - Raft 用强领导者推式连续数组消除了日志空洞和乱序回放。而存量数据库如果要保留多跳链状拉取来省主库跨机房出口带宽，Ark 证明只要把“乐观拉取数据流”和“受 `maxVotedTermId` 约束的 `Ack` 控制流”拆开，拉式引擎照样能守住严谨共识。

4. **不写盘怎么防止陈旧主脏读？（线性化读栅栏）**
   - 上一篇 Megastore Step 4 的 `Coordinator` 失效通知，和本篇 Ongaro 博士论文第 6 章的“上任 `no-op` + `ReadIndex` 轻量心跳验主 + `lastApplied` 等待”，干的其实是同一件事：不赌物理时钟准不准，用一次廉价的内存控制面握手确认“此刻还没有更高纪元的新主”。

把这四组旋钮对照现代主流分布式存储，工业界的取舍一目了然：

| 工业系统 / 引擎 | 共识家族谱系 | 日志流向与乱序模型 | 强一致读路径机制 | 成员变更与特色工程护栏 |
| :--- | :--- | :--- | :--- | :--- |
| **etcd / Consul** | 标准 **Raft** (`#33`/`#31`) | Leader 单向推式连续日志，无空洞 | **`ReadIndex`** 心跳验主（支持批合并） | 单节点步进增删 + `Pre-Vote` + Learner 无投票追赶节点 |
| **TiKV / CockroachDB** | Multi-**Raft** 分片组 | 成千上万 Range 独立跑连续 Raft 日志 | **`ReadIndex`** 或基于物理时钟误差界的 **Leader Lease** 本地读 | 联合共识 / 单步变更 + 快照流控，上层叠 Percolator / HLC 事务 |
| **MongoDB (`pv1`)** | **Ark** + Raft 任期融合 (`#35`) | 从节点**拉式链状 `oplog` 复制** + 乐观回放与反向回滚 | `readConcern: linearizable`（多数派确认屏障）或本地快照读 | **投票后禁旧主 `Ack` 栅栏** + `maxKnownTermId` 心跳退位 + 动态 `w` 写关注 |
| **Google Spanner / Chubby** | Multi-**Paxos** | 单主租约稳态跳过 Phase 1，支持受控流水线并发槽位 | **TrueTime** 有界主租约直接本地读，免跨网心跳 | 细粒度 Paxos 组分裂迁移，严守 `e_pro >= e_acc` 落盘次序 |
| **LogDevice / 广域定制存储** | **Flexible Paxos** 思想 (`#32`/`#30`) | 缩减稳态写集 \(Q_2\)（同可用区极速落盘），放大恢复读集 \(Q_1\) | 依配置走恢复读取交集或状态机水位栅栏 | 利用跨阶段非对称交集 \(Q_1 \cap Q_2 \neq \emptyset\) 削平稳态尾延迟 |

顺着这张表看下来，几乎没有哪套生产级共识引擎是照抄单一论文伪代码写出来的。大家往往先取 Raft 的连续无洞日志和清晰任期做骨架。再按业务延迟目标，嫁接 Flexible Paxos 的 Quorum 弹性、Ongaro 论文的 `ReadIndex` 与 `Pre-Vote` 护栏，或者 Ark 式的控制流确认隔离。

---

## 十篇经典数据库论文精读收官结语

从第 1 篇关系代数地基、第 2–5 篇优化器与基数估计、第 6–7 篇执行引擎与网络协同、第 8 篇存储与缓冲池，一路写到第 9–10 篇千核事务与分布式共识，共覆盖 **67 篇经典论文**。它们不是十个孤立的专题，而是一条 SQL 从解析器入口走到跨机房落盘的完整纵深。

顺着一条普通的跨区订单汇总或扣款语句走一遍，每篇的位置都很清楚：
1. 客户端写的声明式 SQL 不用操心物理布局，靠的是第 1 篇立下的数据独立性边界。
2. 遇到嵌套子查询、外连接和十几张表关联，第 2–3 篇的 Cascades 搜索框架、函数依赖和 Dependent Join 去相关把指数级改写装进多项式 Memo，同时避开 `NULL` 和 `COUNT(*)` 空集坑。
3. 为了让代价模型别把 1 万行估成 1 行，第 4–5 篇的直方图、Sketch、执行反馈（LEO）和学习型基数估计（Naru/NeuroCard）一直在对抗列独立性假设失效。
4. 定好计划后，第 6–7 篇的向量化微批、JIT 融合、ROF 群组预取和 Morsel 调度把 CPU 从虚函数跳转和 LLC 缺失里解放出来，并在开放列存与高速 RDMA 上重新划定算子边界。
5. 落到单机持久化，第 8 篇的五分钟法则、RUM 猜想和指针混洗缓冲池讲清了存储介质如何塑造 B+Tree、LSM-Tree 与 LeanStore/Umbra 的读写空间权衡。
6. 等请求跨上千核内存和跨洲不可靠网络，第 9–10 篇的 Adya 依赖图、Percolator/HLC、Flexible Quorum 与 Raft/Ark 兜住最后一道数学底线：在没有全局完美时钟的世界里，用最少的跨网协调守住不丢数据、不读脏数据的承诺。

如果把这半个世纪的演进压成四条穿过硬件代际的不动点，今天的新话题（云原生湖仓、AI 语义算子、CXL 池化内存）都能迅速找到坐标：
- **抽象边界决定演进空间**：数据独立性、Exchange 并行解耦、Adya 隔离定义、Quorum 几何解耦，能活几十年的设计都是先把“要什么语义”和“怎么物理实现”拆开。
- **误差与代价永远成对出现**：没有免费的最优解。基数估计越准、维护越贵；RUM 三角压低写放大就得给读或空间付账；PACELC 提醒我们就算没有网络分区，一致性和延迟依然要二选一。
- **瓶颈永远沿硬件梯度漂移**：磁盘慢时瓶颈在随机寻道，内存大了瓶颈在 CPU 流水线和缓存行，NVMe 追上内存带宽时瓶颈在缓冲池锁表，RDMA 普及后瓶颈又回到协议序列化和协调轮次。
- **最难的从不是主路径，而是边界和故障路径**：外连接补空、Halloween 自更新、LSM 短寿命文件、千核时间戳批分配死循环、Raft Fig. 8 跨任期覆写——区分教科书原型和生产内核的，全在这些毫厘之间的反例上。

如果想顺着这 67 篇地基继续看近年进展，可以接着翻姊妹篇[《数据库经典与前沿论文导读》]({{< relref "2026-08-23-database-paper-reading-notes.md" >}})或完整[《Database 阅读清单》]({{< relref "2025-08-09-database-reading-list.md" >}})。把这些经典不动点和云原生、Lakehouse、AI-Native 系统对照着读，很多演进脉络会一目了然。

---

## 参考文献与阅读基线

本篇精读的所有论文均对齐 `lonng/db-papers` 仓库基线（Commit `4ff1331`），原始 PDF 与核心图表索引汇总如下：

| 序号 | 论文标题与作者 | 发表年份与出处 | 仓库原始 PDF 与精读重点页码 |
| :--- | :--- | :--- | :--- |
| `#32` | *Distributed Consensus Revised* — Heidi Howard | Cambridge PhD Tech Report 2018/2019 | [原始 PDF（共 151 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/distributed-consensus-revised.pdf) · 持久化顺序 p. 40；Revision A–C pp. 76–94；`V_dec` 算例 p. 105；三元交集 pp. 122–138 |
| `#30` | *A Generalised Solution to Distributed Consensus* — H. Howard, R. Mortier | arXiv:1902.06776 (2019) | [原始 PDF（共 20 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/a-generalised-solution-to-distributed-consensus.pdf) · 单次写寄存器与四规则 p. 3；判定表 p. 5；快速冲突与重配 pp. 9–11 |
| `#33` | *In Search of an Understandable Consensus Algorithm (Extended Version)* — D. Ongaro, J. Ousterhout | USENIX ATC 2014 Tech Report | [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/in-search-of-an-understandable-consensus-algorithm-%28extended-version%29.pdf) · Fig. 2 全集 p. 4；Fig. 8 覆写反例 pp. 8–9；联合共识 p. 11；压测 pp. 14–15 |
| `#31` | *Consensus: Bridging Theory and Practice* — Diego Ongaro | Stanford PhD Dissertation 2014 | [原始 PDF（共 258 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consensus/consensus%3A-bridging-theory-and-practice.pdf) · 单步变更与 `Pre-Vote` pp. 51–62, 155；快照 pp. 69–75；`ReadIndex` pp. 87–92；TLA+ 边界 p. 134 |
| `#35` | *Ark: A Real-World Consensus Implementation* — Z. Kasheff, L. Walsh | arXiv:1407.4765 (2014) | [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/ark%3A-a-real-world-consensus-implementation.pdf) · 拉式背景 pp. 1–3；Problem 3.1 漏洞 pp. 4–5；禁 `Ack` 栅栏与心跳退位 pp. 6–8 |
