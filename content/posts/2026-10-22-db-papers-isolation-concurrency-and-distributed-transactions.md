---
title: "事务隔离、千核并发与分布式存储精读：Adya 隔离模型、Abyss、Percolator、Megastore、HLC、PACELC 与 Anna"
date: 2026-10-22T13:20:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "db-papers-isolation-concurrency-and-distributed-transactions"
description: "从跨核缓存一致性抖动与跨洲广域网光速延迟两条物理约束出发，串联精读 Adya 广义隔离级别、千核并发控制评估、Percolator 跨行快照事务、Megastore 实体组 Paxos、混合逻辑时钟 HLC、PACELC 定理与 Anna 无协调格存储。"
categories: ["数据库"]
tags: ["论文精读", "事务隔离", "并发控制", "分布式事务", "一致性"]
series: ["数据库经典论文精读"]
toc: true
math: true
---

> 本系列第 9/10 篇 · [数据库经典论文精读总索引]({{< relref "2026-10-22-database-papers-source-reading.md" >}}) · [上一篇：存储结构与缓冲管理演进]({{< relref "2026-10-22-db-papers-lsm-rum-and-modern-buffer-managers.md" >}}) · [下一篇：分布式共识协议演进]({{< relref "2026-10-22-db-papers-paxos-raft-and-consensus-evolution.md" >}})

如果整个数据库永远跑在一条单线程循环里，数据全装在一块永不掉电的本地内存芯片上，并发控制和分布式一致性其实根本不存在。事务按先后顺序排着队跑完，前一个改完所有行，后一个再读，既不会有脏读和幻读，也不会有陈旧副本。

现实麻烦在于，业务迟早会撑破单核吞吐或单机房容灾的边界。一旦拆开，两道绕不开的物理约束立刻就冒出来了。

第一道约束在单机芯片内部。当并发工作线程从 8 核铺到 64 核乃至 1,000 核，哪怕每个事务读写的数据行完全不重叠，麻烦照样会出现。只要引擎里还留着全局单调递增的时间戳计数器（同一条 64 字节缓存行上的原子 `fetch-and-add`），或者共用一张带桶闩锁（Latch）的全局锁表，多核就会撞在同一个点上。所有核心轮番改写同一块缓存行，片上互连网络很快会被缓存失效消息塞满。协调元数据本身消耗的硬件通信，反而吃掉了新增的算力。

第二道约束在机房之外。为了避免单个机房断电或光缆中断导致服务停摆，数据必须复制到相距数千公里的多个地域。不管网络此刻有没有发生故障，光信号在跨洲光纤里跑一个来回（RTT）就需要 50–150 ms。如果每次读写都要跨洋等多数派握手，或者为了兜住机器间的物理时钟误差而额外停顿，在线应用的尾延迟很快就会失控。

想要在这两道约束之间找出路，先得把一个前置问题讲透：**到底哪些并发交错算真正的语义错误，哪些只是特定加锁方式人为造出来的假冲突？** 如果连隔离级别的定义都绑死在悲观两阶段锁（2PL）上，多版本并发控制（MVCC）、乐观校验（OCC）和无锁异步合并连上场对比的资格都会被剥夺。

## 从单核互斥到跨洲复制：七篇经典论文的协调税地图

在逐篇翻开论文之前，先在白板上过两个只有两行数据的极简场景。把“语义底线”和“硬件代价”摆在一起，后面的七篇文献就串成一条线了。

### 切片一：两行排班表击穿锁时代隔离标准

假设医院值班表 `Duty(doctor, on_call)` 里只有两行：`('Alice', true)` 和 `('Bob', true)`，医院规矩要求任何时刻至少留一名医生在岗。现在两个并发事务 \(T_1\) 和 \(T_2\) 同时发起请假：

```sql
-- 事务 T1（Alice 请假）                  -- 事务 T2（Bob 请假）
SELECT COUNT(*) FROM Duty               SELECT COUNT(*) FROM Duty
 WHERE on_call = true;  -- 读到 2         WHERE on_call = true;  -- 读到 2
UPDATE Duty SET on_call = false         UPDATE Duty SET on_call = false
 WHERE doctor = 'Alice';                 WHERE doctor = 'Bob';
COMMIT;                                 COMMIT;
```

在多版本快照隔离（Snapshot Isolation, SI）下，\(T_1\) 和 \(T_2\) 各自读到一份一致的快照，都看到有 2 个人在岗。随后 \(T_1\) 改 `Alice`，\(T_2\) 改 `Bob`，两边改的不是同一行，于是双双顺利提交。等提交完一看表里，在岗人数变成了 `0`，业务约束就这么破了。

奇怪的是，翻遍 ANSI SQL-92 里关于脏读（\(P_1\)）、不可重复读（\(P_2\)）和幻读（\(P_3\)）的条文，这种写偏斜（Write Skew）竟然一条都不沾。反过来，如果某个乐观并发引擎允许 \(T_1\) 和 \(T_2\) 先在各自私有缓冲里试写同一行、提交时再回滚败者，执行结果明明完全可串行化，却会被 Berenson 等人按字面定义的脏写禁令 \(P_0\) 直接判死刑。没有一套脱离锁实现的形式化模型，数据库连“什么算对”都说不清楚。

### 切片二：一次跨行更新从缓存行抖动到跨洋 RTT 的代价跃迁

看清语义之后，再看为了拦住这些异常，不同硬件尺度上都要付什么代价：
- **单机 1,000 核共享内存**：给 \(T_1\)、\(T_2\) 分配事务时间戳时，1,000 个核排队抢同一个原子变量，一次跨核缓存失效往返大约耗掉 100 个时钟周期，1 GHz 下每秒最多发 1,000 万个戳。如果改成每线程一次批发 100 个戳，一旦碰到时间戳排序冲突重启，工作线程反而会把手里那批过期时间戳逐个撞死耗尽。
- **单机房分布式表格**：Alice 和 Bob 落在不同机器的分片上，底层存储只提供单行原子修改。想让两行要么同生要么同死，又不想引入挂掉就卡住全场的外部协调节点，就得把协调状态直接塞进某一行自己的元数据列里。
- **跨洲多机房部署**：哪怕网络全年 99.9% 的时间都畅通，只要承诺“机房掉电不丢数据、任意机房不读旧值”，每次写入还是得跨洋同步副本或失效远端缓存。想绕开这笔开销，要么用混合逻辑时钟（HLC）省掉中心授时等待，要么像 Anna 那样把业务状态改造成满足结合律、交换律和幂等律的半格（Semilattice），让冲突更新在本地核内直接折叠消化。

下面精读的 7 篇经典论文，正是沿着这条线一路展开：从形式化隔离语义、单机千核瓶颈、跨行与跨机房事务机制，一直走到广域网时钟和零协调格存储。

| 论文与年份 | 锚定问题域 | 协调粒度与核心抽象 | 稳态路径关键代价 | 语义与工程边界 |
| :--- | :--- | :--- | :--- | :--- |
| **Adya 等 (2000)** `#65` | 脱离锁实现定义隔离级别 | 对象全序版本链 \(\ll\) + 直接串行化图 `DSG(ww/wr/rw)` | 纯形式化历史判定，兼容乐观与多版本引擎 | `PL-3` 刻画已提交历史冲突可串行化，不含实时外部顺序与中止事务运行态不透明性 |
| **Staring into the Abyss (2014)** `#67` | 1,000 核共享内存并发可扩展性 | 7 类 CC 算法统一压测与 6 维耗时拆解 | 原子授时约 100 周期/次；锁表等待与校验复制随核数陡增 | 盲目批分配时间戳诱发 `TIMESTAMP` 连续重试空转；全分区锁畏惧跨区事务 |
| **Percolator (2010)** `#66` | 在单行原语上叠加跨行分布式事务 | Bigtable 三列布局 + `TSO` + `Primary Lock` 原子提交点 | 读接近原生（`0.94x`），写因多步落盘降至 `0.23x` | 提供快照隔离（防写写冲突，仍放行写偏斜 `G2-item`），吞吐受 `TSO` 授时制约 |
| **Megastore (2011)** `#54` | 跨洲高可用交互存储与本地低延迟读 | 细粒度 `Entity Group` 独立 Paxos + 本地 `Coordinator` 栅栏 | 同组写约 1 次广域网 RTT（100–400 ms），健康态强一致读纯本地（~20 ms） | 组内串行写入上限仅每秒数次；跨组退化为异步消息队列或高开销两阶段提交 |
| **HLC (2014)** `#37` | 无原子钟硬件下的全局因果快照授时 | 双分量 `(l, c)` 字典序时间戳（48 位物理上取整 + 16 位计数） | 零额外网络阻塞，误差严格受限于 NTP 偏置 \(\epsilon\)，99% 以上 `c <= 4` | 单向蕴含因果序（并发事件可平局）；跨带外信道的严格外部一致性仍需通知等待 |
| **PACELC (2012)** `#36` | 澄清 CAP 盲区，刻画常态复制权衡 | `If Partition (A vs C) Else (Latency vs Consistency)` 双分支分类 | 揭示 99.9% 无故障时间里“防灾复制”强加的读写延迟税 | \(R + W > N\) 异步重叠不等同于完整线性一致性；同一分类码下故障回滚细节各异 |
| **Anna (2018)** `#34` | 彻底消灭跨核锁与跨节点同步协调 | 单核私有内存 Actor + 可组合有界半格（`ACI Lattice`）异步交换 | 热键更新可在发送端按结合律就地折叠，高争用吞吐反超共享内存引擎数量级 | 仅覆盖无需同步仲裁的弱隔离模型；低争用过度复制时后台 gossip 占满 CPU |

---

## 隔离语义基线与单机千核并发墙

早期商业数据库把“隔离级别”和“怎么加锁”直接画上了等号。读已提交就是读共享锁用完即放、写排他锁持到提交；可串行化就是读写锁加谓词范围锁全持到事务结束。这套说法在单核悲观锁年代很省心，可放进多版本快照引擎或千核内存库之后，就会同时碰上理论误判和硬件拥堵。

![从 Adya 依赖图与千核瓶颈到 Percolator / Megastore 分布式事务演进](/images/diagrams/paper-txn-adya-dsg-to-percolator.svg)

### Adya 等（2000）：广义隔离级别定义与直接串行化图（DSG） {#paper-65}

- **论文来源**：Atul Adya, Barbara Liskov, Patrick O'Neil, *Generalized Isolation Level Definitions*, ICDE 2000 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/generalized-isolation-level-definitions.pdf)（ANSI 锁隔离对照见 `Figure 1` PDF p. 3；三类直接冲突与 `DSG` 图例见 `Figure 2–3` PDF p. 8；混合隔离图 `MSG` 见 PDF p. 11）。

Adya、Liskov 与 O'Neil 开篇就指出了 ANSI SQL-92 的病根。当年标准起草者想用不提锁的语言重述 System R 的锁级别，结果写出的事件禁令两头不讨好：既漏掉了快照隔离里的写偏斜，又把乐观并发和多版本引擎无辜拦在门外：

> "Phenomenon P0 can occur in optimistic implementations since there can be many uncommitted transactions modifying local copies of the same object concurrently; if necessary, some of them will be forced to abort so that serializability can be provided. Thus, disallowing P0 can rule out optimistic implementations." *(PDF p. 3)*

为了让悲观锁、乐观校验和多版本引擎站在同一把标尺下接受检验，论文把数据库运行过程拆成两样东西。一边是客户端看得到的读写事件历史 \(H\)，另一边是引擎为每个对象的已提交版本排出的**全序版本链（Version Order，\(\ll\)）**。这步拆解很关键：\(x_i \ll x_j\) 只代表系统逻辑上认定版本 \(x_j\) 排在 \(x_i\) 后面，不必等于物理写操作发生的墙钟先后。比如时间戳并发控制完全可以把晚到达、但事务开启更早的写，逻辑上插到早到达的写前面（PDF p. 5）。

光有单行读改写还覆盖不了真实 SQL。为了把 `INSERT`、`DELETE` 和范围查询全部装进同一套图模型里，作者补了三块设定（PDF pp. 4–7）：
1. **对象全生命周期版本**：虚设一个初始事务 \(T_{\text{init}}\)，给所有可能出现的对象预置不可见的 `unborn` 初始版本。`INSERT` 负责翻出第一个可见版本（删掉后再插同主键，逻辑上当成带独立标识的新对象），`DELETE` 则生成不可见的 `dead` 终结版本。
2. **谓词读版本集 `Vset(P)`**：任何按条件扫描的查询（哪怕是只返回行数的 `SELECT COUNT(*) WHERE dept = 'Sales'`），执行时都绑定了全库对象的一组逻辑快照 `Vset(P)`。只有当另一个事务写的新版本真正改变了谓词 \(P\) 的匹配集合时（比如把部门从 `'Eng'` 改成 `'Sales'`，而不是只改了无关的 `phone` 列，PDF p. 7），才算和这次谓词读有实质冲突。
3. **三类直接冲突边与 `rw` 的非对称条款**：在所有已提交事务上建一张直接串行化图 `DSG(H)`，里面只画三种有向边：
   - **直接写依赖（\(T_i \xrightarrow{ww} T_j\)）**：\(T_i\) 写了 \(x_i\)，\(T_j\) 紧接着写出同一对象在 \(\ll\) 链上的下一版本 \(x_j\)；
   - **直接读依赖（\(T_i \xrightarrow{wr} T_j\)）**：\(T_i\) 写了 \(x_i\)，\(T_j\) 按项读到了 \(x_i\)，或者在谓词 `Vset(P)` 里依赖了改变匹配结果的 \(x_i\)；
   - **直接反依赖（\(T_i \xrightarrow{rw} T_j\)）**：\(T_i\) 先读了旧态，\(T_j\) 随后写出新版本推翻了这份旧态。这里藏着全文最容易读漏的一处非对称定义：

> "For item-anti-depends, the overwriting transaction must produce the very next version of the read object, while for predicate-anti-depends it simply produces a later version that changes the matched tuples of the predicate." *(PDF p. 7)*

为什么按项 `rw` 只连“紧邻的下一版本”，而谓词 `rw` 要连“任意后续改变匹配集的版本”？走一遍三事务的小链条就明白了。设员工对象 \(z\) 的版本顺序是 \(z_0(\text{Eng}) \ll z_1(\text{Eng, 仅改电话}) \ll z_2(\text{Sales})\)。如果 \(T_1\) 按主键读了 \(z_0\)，\(T_a\) 写出紧邻的 \(z_1\) 给出 \(T_1 \xrightarrow{rw} T_a\)，\(T_2\) 写出 \(z_2\) 给出 \(T_a \xrightarrow{ww} T_2\)，传递路径 \(T_1 \to T_a \to T_2\) 已经通了，没必要多连跨跳边。可如果 \(T_1\) 做的是谓词扫描 `WHERE dept = 'Sales'`，\(T_a\) 只改电话没动销售部名单，图里根本没有 \(T_1 \to T_a\) 这条边。要是谓词反依赖只看紧邻下一版本，真正插进幻影行的 \(T_2\) 就会从图里漏掉。

建好 `DSG(H)` 之后，原本混乱的隔离异常被收束成四级干脆利落的图环禁令（PDF pp. 8–11）：

| 广义级别 | 新增禁止现象 | 图结构与历史约束精髓 | 典型放行或拦截案例 |
| :--- | :--- | :--- | :--- |
| **`PL-1`** | `G0`（脏写环） | `DSG` 中不含纯由 `ww` 边组成的有向环 | 防止 \(T_1, T_2\) 在对象 \(x, y\) 上交叉覆盖形成 \(x_1 \ll x_2\) 却 \(y_2 \ll y_1\)；允许并发写私有缓冲 |
| **`PL-2`** | `G1a`, `G1b`, `G1c` | 禁读中止版本（`G1a`）、禁读未提交中间态（`G1b`），且 `DSG` 不含仅由 `ww`/`wr` 构成的环（`G1c`） | 对应广义读已提交；允许乐观流水线提前读对方最终版本（只要写者先提交） |
| **`PL-2.99`** | `G2-item`（项反依赖环） | `DSG` 不含任何带有按项 `rw` 边的有向环 | 拦截不可重复读与双行写偏斜（\(T_1 \xrightarrow{rw} T_2 \xrightarrow{rw} T_1\)），但仍允许纯谓词 `rw` 幻读环 |
| **`PL-3`** | `G2`（任意反依赖环） | `DSG` 完全无环（禁止含按项或谓词 `rw` 边的任何环） | 等价于已提交事务冲突可串行化；混跑弱级别时可用 `MSG` 裁剪非必要冲突边 |

拿这张表回头看篇首的医生排班例子，一切都很清楚。\(T_1\) 读了 `Bob=true`，随后 \(T_2\) 把它改成 `false`，留下 \(T_1 \xrightarrow{rw} T_2\)；同时 \(T_2\) 读了 `Alice=true`，随后 \(T_1\) 把它改成 `false`，留下 \(T_2 \xrightarrow{rw} T_1\)。两条 `rw` 边合出一个 `G2-item` 二元环。快照隔离（SI）只拦写写冲突、不管 `rw` 环，所以它的位置刚好卡在 `PL-2` 和 `PL-2.99`/`PL-3` 之间。

再看 `PL-2.99` 和 `PL-3` 之间那 `0.01` 到底差在哪。假设银行对账事务 \(T_{\text{audit}}\) 先扫纽约分行总额 `SELECT SUM(bal) FROM Acct WHERE branch = 'NYC'`（谓词读），再去读汇总控制表 `Summary.nyc_total`（按项读）。就在这两步之间，并发开户事务 \(T_{\text{open}}\) 插入一张余额 `$100` 的纽约新账户 \(a_{\text{new}}\)（把它的 `unborn` 版本翻成可见版本，改变了谓词匹配集），再把 `Summary.nyc_total` 加上 `$100` 并提交。

如果引擎只在已存在的行上加行锁（也就是 `PL-2.99` 的能力），\(T_{\text{audit}}\) 扫描时 \(a_{\text{new}}\) 还没落表，行锁根本无处可挂。结果 \(T_{\text{audit}}\) 前半段汇总漏了这 `$100`，后半段读控制表却读到加过 `$100` 的新总额，平白报出账实不符。画进 `DSG(H)`，两条边正好咬合成一个 `G2` 环：

$$T_{\text{audit}} \xrightarrow{\text{predicate-}rw\;(a_{\text{new}}:\;\text{unborn} \ll a_{\text{new},1})} T_{\text{open}} \xrightarrow{\text{item-}wr\;(\text{Summary})} T_{\text{audit}}$$

这也解释了为什么看不住谓词反依赖边的引擎只能停在 `PL-2.99`，必须连同谓词 `Vset(P)` 上的反依赖一起拦住，才算真正走到 `PL-3`。

不过在真实业务里，让后台统计查询也全都跑在 `PL-3` 代价太高。论文第 5 节（PDF p. 11）专门定义了**混合串行化图（Mixed Serialization Graph, `MSG`）**，说明强弱级别事务同库混跑时哪些边该留、哪些边可以裁掉：
- **写依赖边（`ww`）**：所有事务间的 `ww` 边一律保留，守住最底线的 `PL-1` 版本次序；
- **读依赖边（`wr`）**：只保留射向 `PL-2` 或 `PL-3` 事务的入边（`PL-1` 本来就容忍脏读）；
- **反依赖边（`rw`）**：只保留从 `PL-3` 事务射出的出边。

举个混跑场景就明白这条规则为什么省事。假设核心转账事务 \(T_{\text{bank}}\) 跑在 `PL-3`，先写账户 A 再写账户 B；旁边的监控查询 \(T_{\text{dash}}\) 跑在 `PL-2`（读已提交），先读到新 A、后读到旧 B。从 \(T_{\text{bank}}\) 到 \(T_{\text{dash}}\) 有一条 A 上的 `wr` 入边；虽然 B 上客观存在“\(T_{\text{dash}}\) 先读旧 B、随后被 \(T_{\text{bank}}\) 覆盖”的反依赖，但因为 \(T_{\text{dash}}\) 只是 `PL-2`，它的出向 `rw` 边不会画进 `MSG`。图里没有成环，\(T_{\text{dash}}\) 不用加长读锁拖住 \(T_{\text{bank}}\)，而 \(T_{\text{bank}}\) 自身仍等价于全局串行执行。

同时也要看清 `PL-3` 的适用边界：它只要求**已提交事务子图**无环。它不保证中止事务在回滚前没看过不一致的中间快照（运行态不透明性 Opacity），也不要求串行化顺序和墙钟先后一致（严格可串行化 Strict Serializability）。

### Yu 等（2014）：凝视千核深渊——1000 核并发控制全面评估 {#paper-67}

- **论文来源**：Xiangyao Yu, George Bezerra, Andrew Pavlo, Srinivas Devadas, Michael Stonebraker, *Staring into the Abyss: An Evaluation of Concurrency Control with One Thousand Cores*, PVLDB 2014 · [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/staring-into-the-abyss%3A-an-evaluation-of-concurrency-control-with-one-thousand-cores.pdf)（Graphite 1,024 核瓦片模拟器与物理机校准见 `Figure 1–3` PDF pp. 4–5；时间戳分配与批处理死循环见 `Figure 6–7` PDF p. 7；YCSB 与 TPC-C 全谱系压测见 `Figure 8–17` PDF pp. 8–11）。

拿到了 Adya 给出的语义标准，悲观锁、时间戳排序、多版本和乐观校验都能在各自约束下做到 `PL-3`。可那些在 32 核服务器上跑得很顺的算法，放进单芯片 1,000 核的共享内存机器里会怎样？MIT 和 CMU 团队搭了一套剥离磁盘日志与网络栈噪声的内存测试台。他们基于经 Intel Xeon E7-4830 实机校准的 1,024 核 2D-Mesh 片上网络模拟器 Graphite，把 7 种经典算法拉到同一块场地做了压测：

> "With hundreds of threads running in parallel, the complexity of coordinating competing accesses to data will become a major bottleneck to scalability, and will likely dwindle the gains from increased core counts." *(PDF p. 2)*

模拟器把每个硬件线程的总时钟周期 \(T_{\text{total}}\) 拆成六笔互斥的账：

$$T_{\text{total}} = T_{\text{useful}} + T_{\text{abort}} + T_{\text{ts\_alloc}} + T_{\text{index}} + T_{\text{wait}} + T_{\text{manager}}$$

只有 \(T_{\text{useful}}\) 是真正读写业务字段的有效计算，剩下五项全是并发协调收走的系统税：`abort` 是冲突回滚、`ts_alloc` 是领全局时间戳、`index` 是哈希探测、`wait` 是等锁或等校验、`manager` 是维护锁表和私有读写集。七大流派在千核压力下各自的瓶颈一目了然：

| 并发控制方案 | 核心协调机制 | 只读 YCSB 表现 (`Fig. 8`) | 高争用热点表现 (`Fig. 10 / 16`) | 千核深渊下的头号崩溃机制 |
| :--- | :--- | :--- | :--- | :--- |
| **`DL_DETECT`** | 2PL + 中央有向等待图死锁检测 | 受锁表桶闩锁拖累 | 几百核后彻底归零 | 死锁检测线程与跨核锁队列等待（Lock Thrashing）双重卡死 |
| **`NO_WAIT`** | 2PL + 遇锁立即中止重启 | 同上，免除等待队列 | 吞吐断崖暴跌 | 热点行冲突触发海啸级 `abort` 回滚空转，白烧 CPU 周期 |
| **`WAIT_DIE`** | 2PL + 时间戳定序（老等新退） | 叠加强时间戳分配税 | 吞吐坍塌 | 开局必抢全局时间戳，叠加锁等待队列传导阻塞 |
| **`TIMESTAMP`** | 单版本基本时间戳排序（BTO） | **极差**（读亦写 `last_read_ts`） | 批分配下疯狂空转 | 纯读操作写共享元数据引发缓存行风暴；批授时导致连续重启失效 |
| **`MVCC`** | 多版本时间戳排序（MVTO） | **近线性扩展至 1000 核** | 热点写仍受挫但读稳健 | 历史版本链维护与中心化授时开销（批授时可显著缓解） |
| **`OCC`** | 私有读写集拷贝 + 提交期逐项校验 | **差**（私有拷贝 + 重扫校验） | 集中校验连环爆破 | 长读集拷贝耗内存带宽；提交期校验失败把已完成计算全额报废 |
| **`H-STORE`** | 按分区单线程独占 + 粗粒度分区锁 | **无跨区时线性扩展** | 4 仓库全卡在 4 个核上 | 倾斜热点无法借用空闲核；一旦跨分区事务占比上升，整区陪等远程核 |

这组实验里有两处反直觉的微观发现，读完很受启发。

第一处是**批量时间戳分配（Timestamp Batching）在不同算法上的两极表现**（`Figure 6–7`，PDF p. 7）。单点原子 `fetch-and-add` 每次跨瓦片缓存同步大约要花 100 周期，1 GHz 下封顶也就 \(10^7\) 次/秒。很自然的优化是让每个工作线程每次原子加 \(B\)，一口气领走一段连续号段。给 `MVCC` 开了批分配之后，\(B\) 越大吞吐越高；可给单版本 `TIMESTAMP`（BTO）打开批分配，中等争用下吞吐反而掉到了零。原因就卡在冲突重启的号段复用上：

> "This is because when a transaction is restarted due to a conflict, it gets restarted in the same worker thread and is assigned the next timestamp in the last batch. But this new timestamp will also be less than the one for the other transaction that caused the abort, and thus it will continually restart until the thread fetches a new batch." *(PDF p. 7)*

具体走一遍就明白了：线程 A 领了 `[1000, 1999]`，线程 B 领了 `[2000, 2999]` 并先用 `2001` 写了热点行。当线程 A 拿 `1000` 撞车中止后，它在原地重试，顺手从手里存量里摸出 `1001, 1002, ..., 1999`。这些号全都比 `2001` 小，于是线程 A 硬生生连撞 1,000 次墙，直到把整批旧号烧干才去领新号段。

第二处是把**锁抖动（Lock Thrashing）和死锁剥离开的对照实验**（`Figure 4`，PDF p. 6）。很多人默认 2PL 高并发下慢是因为死锁多。作者特意让所有事务严格按主键升序加锁，从数学上把死锁归零，可吞吐照样在几百核之后垮掉。道理像高速公路上的一辆慢车：只要某个持有很多锁的事务在片上网络里慢了一拍，所有碰触它手里任意一把锁的线程就会连环排起长队，持锁者不松手，整片核心跟着干等。

再看贴近真实 OLTP 的混合负载 TPC-C（`Figure 16–17`，PDF p. 11），瓶颈随并行度漂移的现象更有意思：
- **4 仓库极端热点态（`Figure 16`）**：1,000 个线程挤在 4 个 `Warehouse` 行上给 `Payment` 累加 `W_YTD`。这时 `H-STORE` 最多只能动用 4 个分区线程，剩下 996 个核全闲着；悲观锁方案超过 90% 的周期都花在 `wait` 和 `abort` 上；即便换成 `MVCC`，写写冲突也让有效算力跌得很低。
- **1,024 仓库充足并行态（`Figure 17`）**：每个核分到独立仓库后，`Payment` 热点消失，瓶颈马上转到 `NewOrder` 事务上（每次访问 5–15 个商品项，频繁动二级索引和历史链）。如果商品全在本地仓库，`H-STORE` 零锁零时间戳，跑得最快；可一旦按标准 TPC-C 掺进 **10% 的跨仓库远程商品行**，`H-STORE` 粗粒度的分区排他锁会让协调分区干等远程核完工，吞吐大幅回落。反倒是做过时间戳批处理的 `MVCC` 和轻量无等待方案，在混合压力下更稳健。

这份详实的微架构周期账单，基本宣告了传统中心化锁表和单点原子授时在千核时代的上限，也直接把后续研究推向了去中心化周期授时（Silo）和按数据项动态算提交戳（TicToc）。

---

## 单行原语之上的跨行快照与实体组复制

单机共享内存卡在片上缓存一致性，而跑在数千台商用服务器上的分布式存储起点更严酷。像 Bigtable 或 HBase 这类宽表引擎，为了方便弹性分裂与迁移，**底层原生只保证单行原子性**。业务既要跨表同时改多行索引，又要跨大洲容灾、还能在本地低延迟读，该怎么办？`Percolator` 和 `Megastore` 分别在“跨行两阶段快照”和“细粒度实体组共识”上给出了两条影响深远的路线。

### Percolator（2010）：在单行 Bigtable 上构建跨行快照隔离与增量计算 {#paper-66}

- **论文来源**：Daniel Peng, Frank Dabek, *Large-scale Incremental Processing Using Distributed Transactions and Notifications*, OSDI 2010 · [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/large-scale-incremental-processing-using-distributed-transactions-and-notifications.pdf)（快照写偏斜示例见 `Figure 3` PDF p. 3；Bigtable 三列布局与转账轨迹见 `Figure 4–5` PDF p. 4；核心事务伪代码见 `Figure 6` PDF p. 5；读写性能与故障恢复曲线见 `Figure 8–10` PDF pp. 10–12）。

Google 当年想把网页索引更新从“每次重跑整套 MapReduce 批处理（延迟按天算）”改造成“抓到新网页就增量更新相关链接和重复页（延迟按秒算）”。要撑住这件事，Percolator 得在数千台机器的 Bigtable 上跑出每秒数万次随机跨行 ACID 事务。麻烦在于没有全局锁管理器，发起事务的客户端随时可能断电重启，怎么避免两阶段提交（2PC）留下一地没人管的悬挂锁？

Peng 与 Dabek 的做法非常巧妙。与其引入一个可能单点挂掉的外部协调者，不如从本事务要改的那些行里任挑一行当“总开关”。具体做法是把每个业务列 `c` 展开成同一行里的三个物理列族：`c:data` 存真实值，`c:lock` 存未决锁和主锁位置，`c:write` 存提交可见时间戳到数据时间戳的指针。整个跨行事务到底算提交还是回滚，全部系在这个**主键锁（Primary Lock）**所在行的那一次 Bigtable 单行原子修改上。

看论文 `Figure 5`（PDF p. 4）的“Bob 向 Joe 转账 7 美元”例子就非常清楚。初始时时间戳 `5` 上 Bob 有 `$10`、Joe 有 `$2`，下面按步骤观察底层三列如何翻转：

| 执行阶段 | 目标行键 | `bal:data` 多版本列 | `bal:lock` 持久锁列 | `bal:write` 提交可见列 | 对外读取可见状态 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **0. 初始稳态** | `Bob` / `Joe` | `Bob: 5:$10`；`Joe: 5:$2` | 空 | `Bob: 5:data@5`；`Joe: 5:data@5` | 读任意 `ts >= 5` 见 `$10` 与 `$2` |
| **1. `Prewrite` 预写 (`start_ts=7`)** | `Bob` (选为 **Primary**)<br>`Joe` (Secondary) | 新增 `7:$3`<br>新增 `7:$17` | `7: I am primary`<br>`7: primary @ Bob.bal` | 仍为 `5:data@5`<br>仍为 `5:data@5` | `ts < 7` 读旧值；`ts >= 7` 撞见 `lock@7` 需等待或探主 |
| **2. `Commit` 主键翻牌 (`commit_ts=8`)** | 仅改 **`Bob`** 单行 | `7:$3`, `5:$10` | **原子擦除 `7` 号锁** | **原子写入 `8:data@7`** | **全局原子提交生效！** `ts >= 8` 读 Bob 顺指针拿 `$3` |
| **3. 异步清理次级锁** | `Joe` 单行 | `7:$17`, `5:$2` | 擦除 `7` 号锁 | 补写 `8:data@7` | Joe 行恢复免阻塞直读 `$17` |

把 `Figure 6`（PDF p. 5）里的客户端两阶段提交骨架代码摆出来，每个时间窗口怎么防并发冲突一目了然：

```cpp
bool Prewrite(Write w, Write primary) {
  Column c = w.col;
  bigtable::Txn T = bigtable::StartRowTransaction(w.row);
  // 1. 若在 (start_ts, ∞) 已有新提交，触发快照隔离 First-Committer-Wins 中止
  if (T.Read(w.row, c + ":write", [start_ts_ + 1, ∞])) return false;
  // 2. 若任意时间戳存在残留锁，放弃本次预写以避免锁重叠
  if (T.Read(w.row, c + ":lock", [0, ∞])) return false;
  T.Write(w.row, c + ":data", start_ts_, w.value);
  T.Write(w.row, c + ":lock", start_ts_, {primary.row, primary.col});
  return T.Commit(); // Bigtable 原生单行原子提交
}

bool Commit() {
  Write primary = writes_[0];
  for (Write w : writes_) if (!Prewrite(w, primary)) return false;
  int commit_ts = tso_.GetTimestamp(); // 严格满足 commit_ts > start_ts
  // 3. 单点原子提交锚点：仅当 Primary Lock 仍在时，擦锁并写 write@commit_ts
  bigtable::Txn P = bigtable::StartRowTransaction(primary.row);
  if (!P.Read(primary.row, primary.col + ":lock", [start_ts_, start_ts_]))
    return false; // 已被其他恢复事务回滚清退！
  P.Write(primary.row, primary.col + ":write", commit_ts, start_ts_);
  P.Erase(primary.row, primary.col + ":lock", start_ts_);
  if (!P.Commit()) return false;
  // 4. 跨过提交点后，异步把所有次级锁翻转为 write@commit_ts
  for (Write w : tail(writes_)) AsyncReplaceLockWithWrite(w, commit_ts, start_ts_);
  return true;
}
```

这里的每一步检查都在互相兜底：

> "The write record indicates to readers that committed data exists in this cell; it contains a pointer to the start timestamp where readers can find the actual data. Once the primary’s write is visible (line 58), the transaction must commit since it has made a write visible to readers." *(PDF p. 5)*

想象一个很棘手的故障时序：原客户端刚做完 Bob 和 Joe 的 `Prewrite` 挂锁就网络假死了。另一边，在 `ts = 9` 读 Joe 余额的读者撞上了超时的 `lock @ 7`。这时读者不用瞎猜，直接顺着锁里留下的地址 `primary @ Bob.bal` 去查 Bob 行：

> "A transaction that encounters a lock can distinguish between the two cases by inspecting the primary lock: if the primary lock has been replaced by a write record, the transaction which wrote the lock must have committed and the lock must be rolled forward, otherwise it should be rolled back" *(PDF p. 6)*

如果 Bob 行已经翻成了 `write @ 8 -> data @ 7`，说明主开关已经按下，读者顺手把 Joe 行的 `lock @ 7` 改成 `write @ 8`（惰性前滚）。如果 Bob 行上还挂着 `lock @ 7`，读者就对 Bob 行发起单行原子删锁（惰性回滚）。哪怕原客户端恰好在这一刻醒来冲过来提交 Bob 行，Bigtable 的单行串行化也会裁定“删锁回滚”和“擦锁写 `write` 提交”只能赢一个，绝不会出现一半提交一半回滚。

再配合读取侧的 `Get()` 代码（`Figure 6` PDF p. 5），就能明白为什么写端必须先挂完所有锁再去领 `commit_ts`：

```cpp
bool Get(Row r, Column c, string* value) {
  while (true) {
    bigtable::Txn T = bigtable::StartRowTransaction(r);
    // 1. 检查 [0, start_ts] 窗口内有无悬而未决的并发锁
    if (T.Read(r, c + ":lock", [0, start_ts_])) {
      BackoffAndMaybeCleanupLock(r, c); // 等待或顺藤摸瓜探查 Primary 清理死锁
      continue;
    }
    // 2. 取 <= start_ts 的最新已提交 write 记录，按其内部指针跳读对应 data
    Write w = T.ReadLatest(r, c + ":write", [0, start_ts_]);
    if (!w.Exists()) return false;
    *value = T.Read(r, c + ":data", w.data_timestamp());
    return true;
  }
}
```

反过来想一下：如果读者不检查 `[0, start_ts]` 里的 `lock`、直接读 `write`，会出什么事？设写事务 \(T_w\) 以 `start_ts = 5` 挂完所有锁，向 `TSO` 领到 `commit_ts = 8`，刚翻完主键 Bob 行，还没来得及清次级 Joe 行的锁。此时读事务 \(T_r\) 从 `TSO` 拿到更大的 `start_ts = 9`，先读到 Bob 扣完钱的新余额，转头去读 Joe。如果它无视 Joe 行上挂着的 `lock @ 5`（\(5 \le 9\)，正好落在检查窗里），就会漏看 Joe 尚未翻牌的 `write @ 8`，读到转账前的旧余额，总金额平白少了 7 美元。正是“先全员挂锁 → 再领 `commit_ts` → 读者必拦 `<= start_ts` 未决锁”这套时序闭环，把跨行原子快照守得死死的。

在事务层之上，Percolator 又借两列极轻的辅助元数据（`notify` 和 `ack`）搭出了替代批处理 MapReduce 的增量计算框架 **Observer**（PDF pp. 7–8）：
1. **脏格标记与消息折叠（Message Collapsing）**：业务列提交时顺带写下一条 `notify` 时间戳。哪怕热门网页 1 秒里被上游连改 50 次，后台扫描线程看到 `notify` 也只会拉起一次观察者事务重算最新快照，省掉 49 次中间态空算。
2. **用 `ack` 写写冲突防并发重复触发**：如果两个扫描线程同时扫到同一行的 `notify` 并各自拉起观察者，怎么避免重复计算？每个观察者启动时都往对应的 `ack` 列写自己的 `start_ts`。两个事务改同一个单元格，Percolator 自身的写写冲突检测自然保证最多只有一个能提交成功。
3. **热点扇入列的弱通知逃生阀（Weak Notification）**：门户首页往往被数万条反向链接同时指向，如果每次通知都强写 `ack` 锁，观察者会反复冲突回滚。对这类列，Percolator 允许跳过 `ack` 互斥，换取极少量幂等重算来避开扇入热点。

开销账本同样很诚实：一次 Percolator 写需要多次跨网 Bigtable 单行读写，微基准写吞吐降到原生 Bigtable 的 `0.23x`，读吞吐为 `0.94x`（`Figure 8` PDF p. 10）。但在 Google 网页库扩大 3 倍的前提下，单个网页从抓取到可检索的中位延迟缩减了 **100 倍以上**，这笔买卖显然划算。

### Megastore（2011）：实体组 Paxos 分片与可见性栅栏的工程折中 {#paper-54}

- **论文来源**：Jason Baker et al., *Megastore: Providing Scalable, Highly Available Storage for Interactive Services*, CIDR 2011 · [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/rdbms/megastore%3A-providing-scalable%2C-highly-available-storage-for-interactive-services.pdf)（实体组切分与跨组机制见 `Figure 1–2` PDF p. 3；跨机房架构与读写状态机见 `Figure 5` 及第 4.4–4.5 节 PDF pp. 7–8；生产可用性与延迟分布见 `Figure 9–10` PDF p. 10）。

Percolator 跑在单机房高速局域网里，而面向全球用户的在线服务（日均 200 亿次读、30 亿次写、1 PB 核心数据）必须扛住整个机房掉电或断网。数据得实时同步到跨地域的多个数据中心。如果整张大表共用一条全局广域网 Paxos 日志，每秒几次跨洋往返就会把全站写入堵死；如果退回最终一致复制，应用层又得天天收拾丢邮件、日历乱序和悬空索引的烂摊子。

Megastore 的破局思路是顺着业务所有权的自然边界切分**实体组（Entity Group）**。同一个邮箱账号下的邮件和标签、同一本相册下的照片和评论归进一个实体组，物理上紧挨着存在底层 Bigtable 的连续键前缀区间里。在此基础上，**每个实体组各自跑一条轻量级的跨机房 Paxos 日志**（PDF p. 3）：

> "Boundaries that are too fine-grained force excessive cross-group operations, but placing too much unrelated data in a single group serializes unrelated writes, which degrades throughput." *(PDF p. 3)*

这样一来，千万个活跃用户的日常读写就散到了千万条互不干扰的独立 Paxos 实例上，组内直接享有强一致可串行化 ACID 和本地索引。偶尔碰到跨组协同（比如用户 A 给用户 B 发日程邀请），优先走持久化在 Bigtable 里的事务性异步消息队列，极少数必须强原子的场景再动用跨组 2PC。为了省存储成本，除了存完整数据的 `full replica`，系统还引入了只存 Paxos 日志参与投票、不存业务数据的见证副本（`witness replica`）。

Megastore 全文最值得细读的设计，是它怎么做到“**写走跨洲 Paxos 多数派，但常态下的强一致当前读（Current Read）全部走本机房本地直读、零跨洲 RTT**”。

想明白这里面的缝隙，就能体会这套设计的巧劲。假设 A、B、C 三个机房组成 Paxos 组，一笔写在 A 和 B 凑齐多数派投票后就已经持久提交了。可要是此刻直接告诉客户端“写成功了”，紧接着连在机房 C 的用户来读，C 还没收到这笔新日志，直读本地 Bigtable 就会拿到旧值。

为了堵住这道口子、又不让每次读都跨洋问一圈，Megastore 在每个机房放了一个内存守卫进程 `Coordinator`，专门记着“本机房哪些实体组此刻肯定追平了最新提交”。同时，一次写入被硬生生切成了**持久提交点（Step 3）**和**对外可见点（Step 4）**两道关卡（PDF p. 8）：
1. **Step 1–2（选最近主与打包日志）**：每次写入成功时，顺手指定离下一次预期写入最近的副本做下一日志槽位的默认 Leader（预置 `proposal 0`），省掉经典 Paxos 第一阶段 Prepare 的一次跨洋往返。
2. **Step 3（Paxos 多数派投票，即持久提交点）**：并发向各机房发 Accept 投票，过半数副本落盘赞成后，事务在持久性上已经不可撤销。但此时还不能回复客户端，也不能刷进 Bigtable 给读者看。
3. **Step 4（全量副本追平或摘除守卫，即可见性栅栏）**：写入方继续检查所有持有业务数据的 `full replica` 是否都收妥了这笔日志。只要某个远端机房 C 慢了或断联，写入方必须先发 RPC 把机房 C 本地 `Coordinator` 里该实体组的干净标记**显式置为失效（Invalidate）**；如果连 `Coordinator` 进程都联系不上，就等它在 Chubby 上的租约超时自动摘除：

> "In our write algorithm, the commit point is after step 3 when the write has won the Paxos round, but the visibility point is after step 4. Only after all full replicas have accepted or had their coordinators invalidated can the write be acknowledged and the changes applied." *(PDF p. 8)*

只有跨过 Step 4，客户端才会收到写入确认。之后落在健康机房的任何 `Current Read`，只需要在本地内存瞄一眼 `Coordinator` 标记还在，就能放心直读本地 Bigtable。

拿美西（`US-West`）、美东（`US-East`）和欧洲（`EU`）三机房走一遍正常与异常路径，整个状态机就活起来了：
- **常态快速写与本地读**：用户常驻 `US-West`，上次写入已经把 `US-West` 设成槽位 `n` 的默认 Leader。新写入直接发起 `Accept(slot=n, proposal=0)`，三地并行落盘返回确认并刷入本地 Bigtable，全程只花 **1 次跨洲广域网 RTT**。之后三地用户读取该实体组全走本地 `Coordinator`，零跨洋开销。
- **单机房抖动与 `Coordinator` 摘除**：若某次写入时 `EU` 海缆瞬断，`US-West` 和 `US-East` 凑齐 2/3 多数派在 Step 3 敲定提交。紧接着 Step 4 发现 `EU` 没回音，写入方立刻给 `EU` 的 `Coordinator` 发失效指令（完全断网就等 `EU` 的 `Coordinator` 在 Chubby 锁服务上的租约过期放弃守卫权），确认之后才回复 `US-West` 客户端。此时欧洲用户如果发起强一致读，发现本地 `Coordinator` 标记没了，就会自动回退到跨洋多数派读并触发日志补齐（Catchup），不会看到过期数据。
- **铁索连环限流（Chain Gang Throttling，PDF p. 9）**：生产上还冒出过一类微妙的次生问题。当慢机房频繁发起日志追赶读时，如果不加限速地打在健康多数派上，会把原本飞快的多数派磁盘一起拖慢，整条实体组吞吐向最慢节点看齐。Megastore 为此加了副本健康度路由和追赶限速，把慢副本挪出关键路径。

在 `Figure 10`（PDF p. 10）的生产监控里，这套“写时替读背失效栅栏”的机制把百亿级强一致读的平均延迟压在 **~20 ms**，写延迟保持在 100–400 ms 的单次跨洲 RTT 水平。而 Megastore 留下的遗憾——单个实体组每秒只能扛几次写、缺乏完整关系 SQL 和灵活跨组事务——后来直接催生了融合 Paxos 分片与原子钟的 Google Spanner。

---

## 广域网时空账本与消除协调的格存储

Percolator 离不开中心化的 `TSO` 授时。后来的 Google Spanner 则是靠机房级 GPS 和原子钟（TrueTime API），外加每次提交硬等 \(2\epsilon\) 时钟不确定窗口，才换来全球分片的外部一致性。可对于跑在普通公有云 NTP 时钟上的绝大多数数据库，能不能不买原子钟、不在提交时干等，就拿到贴近墙钟的因果一致快照？再往前问一步：常态跨机房复制到底有多少延迟是躲不掉的，又能不能用代数结构把核间锁和跨节点等待一并省掉？

![广域网一致性、混合逻辑时钟 HLC 与 Anna 无协调格合并谱系](/images/diagrams/paper-txn-pacelc-hlc-anna-spectrum.svg)

### Kulkarni 等（2014）：混合逻辑时钟（HLC）与免等待全局一致快照 {#paper-37}

- **论文来源**：Sandeep Kulkarni, Murat Demirbas, Deepak Madeppa, Bharath Avva, Marcelo Leone, *Logical Physical Clocks and Consistent Snapshots in Globally Distributed Databases*, 2014 · [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/logical-physical-clocks-and-consistent-snapshots-in-globally-distributed-databases.pdf)（朴素时钟失控环路见 `Figure 3–4` PDF p. 4；`HLC` 四分支算法与恢复轨迹见 `Figure 5–6` PDF p. 5；`c` 分量分布与 64 位位宽编码见 `Figure 7–12` PDF pp. 9–11）。

如果撤掉中心 `TSO`，直接拿普通服务器的 NTP 物理钟 `pt` 给分布式多版本事务打时间戳，几毫秒到几十毫秒的时钟偏差就会造成因果倒置。比如 \(T_2\) 明明读到了 \(T_1\) 的写入才接着改，却因为所在机器钟慢了 5 ms，领到比 \(T_1\) 更小的时间戳。

有人会想到 Lamport 逻辑时钟的简单混合公式：`l = max(l + 1, pt)`。可这招有个隐蔽的失控死循环（`Figure 4`，PDF p. 4）。只要集群里某台机器的时钟短暂往前跳了一下（比如真实时间 `2` 时误跳到 `10`），哪怕它的 NTP 下一秒就纠回来了，问题也没结束。另外两台高频通信的节点每次收发消息都会做 `+1`，把逻辑时间一路推到 `11, 12, ... 50000`，从此再也回不到物理墙钟。

Kulkarni 等人提出的**混合逻辑时钟（Hybrid Logical Clock, HLC）**把两件事拆开了：时间戳变成按字典序比较的二元组 `(l, c)`。其中 **`l` 只记录因果历史上见过的最大物理钟读数 `pt`，绝不对它做 `+1` 自增**；**`c` 只在物理钟还没往前走、却连续发生因果事件时充当平局计数器**：

```text
// 本地事件或发送消息（当前本地物理钟读数为 pt.j）
l'_j := l_j
l_j  := max(l'_j, pt.j)
if l_j == l'_j then c_j := c_j + 1 else c_j := 0

// 接收携带时间戳 (m_l, m_c) 的消息
l'_j := l_j
l_j  := max(l'_j, m_l, pt.j)
if      (l_j == l'_j) and (l_j == m_l) then c_j := max(c_j, m_c) + 1
else if (l_j == l'_j)                  then c_j := c_j + 1
else if (l_j == m_l)                   then c_j := m_c + 1
else                                        c_j := 0   // pt.j 独占最大，c 立即清零！
```

看一段 5 步乒乓消息序列，就能直观对比“朴素 `max(l+1, pt)`”和“`HLC (l, c)`”在碰到节点 A 时钟尖峰（`pt = 10`）之后的不同走向：

| 步骤与事件流向 | 真实墙钟 | 触发节点本地 `pt` | 朴素混合时钟 `l` | `HLC (l, c)` 状态 | 关键机制解读 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. 节点 A 本地写（时钟故障尖峰）** | `2` | `10` | `10` | `(10, 0)` | `pt=10` 刷新 `l`，`c` 归零 |
| **2. A 发消息至节点 B** | `3` | `3` | `11` | `(10, 1)` | B 的 `pt=3 < 10`，`l` 锁在 `10` 不涨，仅 `c` 增至 `1` |
| **3. B 回消息至节点 C** | `4` | `4` | `12` | `(10, 2)` | 继续靠 `c` 编码 happens-before 因果偏序 |
| **4. C 再发 100 条消息给 B** | `5..9` | `5..9` | `112`（彻底跑偏） | `(10, 102)` | 无论收发多少轮，物理估计分量 `l` 纹丝不动 |
| **5. 墙钟跨过 `11`，B 发生新事件** | `11` | `11` | `113`（永不归位） | **`(11, 0)`** | `pt=11 > 10` 命中 `else` 分支，污染瞬间清零自愈！ |

这一拆解顺手拿到了两条扎实的数学保证（PDF p. 5）。第一，单向因果单调性始终成立：\(e \;\text{hb}\; f \Rightarrow \text{HLC}(e) < \text{HLC}(f)\)。第二，任何时刻只要 \(l.f > pt.f\)，因果链前面一定有个已经发生的事件，它当时的真实物理钟读数正好等于 \(l.f\)。因此只要全网 NTP 时钟误差不超过 \(\epsilon\)，\(|l.f - pt.f| \le \epsilon\) 就永远成立：

> "Theorem 3. l.f denotes the maximum clock value that f is aware of. In other words, l.f > pt.f ⇒ (∃g : g hb f ∧ pt.g = l.f)" *(PDF p. 5)*

为了让 HLC 直接塞进数据库常见的 64 位时间戳字段，论文第 6 节（PDF p. 11）做了位宽切分。它把 64 位 NTP 物理时间**向上取整（Rounding up）**到高 48 位赋给 `l`（保留微秒级精度），低 16 位留给 `c`：

> "This scheme involves restricting l to track only the most significant 48 bits of pt in the HLC algorithm presented in Figure 5. Rounding up pt values to 48 bits l values still gives us microsecond granularity tracking of pt." *(PDF p. 11)*

为什么是向上取整、而不是直接右移截断？因为截断后的 48 位数值可能小于真实 `pt`，破坏 \(l \ge pt\) 这条前提。在 AWS 跨区实测里，超过 99% 的事件 `c <= 4`，16 位空间非常宽裕。有了 HLC，全局快照读不用加跨节点锁，也不用提交等待，直接取各分片满足 \(\text{HLC} \le (T, 0)\) 的最新版本，就能保住跨分片因果不撕裂（`Figure 12` PDF p. 10）。

不过 HLC 和 TrueTime 的能力边界也要划清（PDF p. 11）。假设客户端甲写完分片 1 后，不走数据库、直接打电话通知客户端乙去写分片 2，而分片 2 所在机器物理钟刚好慢了 \(\epsilon\)。因为这条带外信道没携带 HLC 消息头，单靠 HLC 察觉不到这段因果关系。这也是为什么像 CockroachDB 这类基于 HLC 的数据库，在碰到 `[read_ts, read_ts + max_offset]` 不确定窗口里的版本时，仍需要触发一次重启重读来守住严格外部一致性。

### Abadi（2012）：PACELC——为什么 99.9% 的分布式延迟付在常态路径上 {#paper-36}

- **论文来源**：Daniel J. Abadi, *Consistency Tradeoffs in Modern Distributed Database System Design*, IEEE Computer, Feb 2012 · [原始 PDF（共 6 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/consistency-tradeoffs-in-modern-distributed-database-system-design.pdf)（CAP 常态误区剖析见 PDF pp. 1–2；故障发生 vs 故障可能性及三类复制拓扑见 PDF pp. 3–4；PACELC 主流系统分类见 PDF pp. 4–6）。

在 NoSQL 和 NewSQL 争论最热闹的几年里，很多系统动辄拿“CAP 定理证明不能兼得”替自己的弱一致性背书。可问题是，机房网络明明好端端的，不同系统的读写延迟为什么还是差出那么多？Abadi 用一篇仅 6 页的短文指出了概念偷换。**CAP 只管网络真正断开、形成孤岛分区（Partition）那一刻的二选一**；在平时 99.9% 网络健康的日子里，CAP 对系统能力其实没有任何约束：

> "In reality, CAP only posits limitations in the face of certain types of failures, and does not constrain any system capabilities during normal operation." *(PDF p. 1)*

那日常路径上躲不开的延迟到底是谁逼出来的？不是“**故障已经发生（Failure Occurrence）**”，而是“**害怕故障可能发生（Failure Possibility）**”。只要业务怕单机或单机房起火丢数据，系统就必须在风平浪静的每一秒把数据复制到远端。可只要常态下同时维护着多份副本，每次读写就逃不开**延迟（Latency, `L`）和一致性（Consistency, `C`）**的二选一：

> "(Note the important difference between this tradeoff and the CAP tradeoffs: while the occurrence of a failure causes the CAP tradeoffs, the failure possibility itself results in this tradeoff.)" *(PDF p. 3)*

Abadi 把这套完整决策树总结成 **PACELC**——`If there is a Partition (P), how does the system trade off Availability and Consistency (A and C); Else (E), when the system is running normally in the absence of partitions, how does the system trade off Latency and Consistency (L and C)?`

在给各家系统归类之前，文章顺手捅破了一个 Dynamo 系工程里常踩的误区（PDF pp. 3–4）：**光靠配出 \(R + W > N\) 的读写重叠，在没有预协调协议时，依然换不来严格线性一致性。**

用 3 副本 \(\{A, B, C\}\)、配置 \(N = 3, W = 2, R = 2\)（满足 \(2 + 2 > 3\)）走一遍常态无分区的并发交错就看清了（初始值都是 \(v_0\)）：
1. 写客户端并发向 \(A, B, C\) 发送新值 \(v_1\)，还没凑齐 \(W = 2\) 返回；
2. 消息先到 \(A\) 落盘，发往 \(B, C\) 的包还在路上；
3. 读者 \(R_1\) 抽中 \(\{A, B\}\) 读取，拿到 \((v_1, v_0)\)，挑时间戳较新的 `v1` 返回；
4. 1 毫秒后，读者 \(R_2\) 抽中 \(\{B, C\}\) 读取（且没有同步读修复写回），两台机器都还是旧值，于是 \(R_2\) 返回了 `v0`。

网络完好无损，\(R_2\) 明明晚于 \(R_1\) 发起，却读回了更老的 \(v_0\)。要想堵住这道缝，要么让读修复先同步写回（拉长读延迟），要么在写端跑两阶段或共识协调。看透这一层之后，主流分布式存储的四象限坐标就非常清晰了（PDF pp. 4–6）：

| PACELC 象限 | 分区发生时 (`P`) | 无故障常态下 (`E`) | 代表系统与底层机制 | 容易踩坑的工程细微处 |
| :--- | :--- | :--- | :--- | :--- |
| **`PA / EL`** | 选可用性 `A`（孤岛照常接单） | 选低延迟 `L`（异步复制立返） | Dynamo, Cassandra, Riak | 即便调成 \(R + W > N\)，并发写未落齐窗口内先后两次读仍可能先见新值后见旧值（非严格线性一致） |
| **`PC / EC`** | 选强一致 `C`（少数派拒服） | 选强一致 `C`（同步多数派/锁） | Bigtable/HBase, VoltDB, **Megastore** `#54`, Spanner | 常态写必须吞下跨节点或跨洲复制 RTT（Megastore 靠失效栅栏把 `EC` 读延迟救回本地） |
| **`PC / EL`** | 选强一致 `C`（防版本分叉） | 选低延迟 `L`（本地主写异步传） | Yahoo! PNUTS | 常态写交本地记录主立即返回，远端容忍读略旧时间线；主所在机房断联则宁停写也不许乱序抢主 |
| **`PA / EC`** | 偏向可用性 `A`（旧主曾签收可回滚） | 选强一致 `C`（单主收口无脏读） | 早期默认配置的 MongoDB | 常态读写全走单 Primary 无撕裂；但默认不等多数派落盘即返回，主切换重连时未同步写会被剥进 `rollback` 目录 |

最后一行提到的早期 MongoDB 回滚风险，也正好是下一篇 `#35` Ark 共识协议要解决的直接导火索。

### Wu 等（2018）：Anna——以无共享 Actor 与 ACI 半格通吃任意规模 {#paper-34}

- **论文来源**：Chenggang Wu, Jose M. Faleiro, Yihan Lin, Joseph M. Hellerstein, *Anna: A KVS For Any Scale*, ICDE 2018（扩展技术报告版）· [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/anna%3A-a-kvs-for-any-scale.pdf)（无协调架构与分类表见 Table I PDF p. 6；发送端结合律批合并与 C++ 格组合见 PDF pp. 8–11；安全删除 GC 与 32 核压测反转见 `Figure 6–7` PDF pp. 12–13）。

如果业务在 `PACELC` 坐标里明确站在 `PA/EL` 这一侧——不需要跨行强串行化，只要因果一致性、读已提交或单调读——能不能顺便把 `#67` Abyss 揭示的单机多核缓存行争用也一并清掉？

UC Berkeley 团队的 **Anna** 把“零协调（Coordination-Free）”做到了底。**一台 32 核服务器里的 32 个线程彼此不共享任何业务内存**，连自旋锁、共享原子计数器甚至无锁 `CAS` 重试都不用。 每个核独占一个一致性哈希分片 Actor，核间通信和跨机器通信完全走同一套异步消息多播：

> "each thread is always doing useful work (serving requests), and never waiting for other threads for reasons of consistency or semantics. To that end, coordination techniques such as locking, consensus protocols or even “lock-free” retries [7] need to be avoided." *(PDF p. 4)*

问题随之而来：全异步发消息，包可能乱序、重复、分批到达，怎么保证不同副本合并完结果还一致？Anna 的解法借用了数学里的**有界并半格（Bounded Join-Semilattice）** \((S, \sqcup, \bot)\)。直观地说，底层 Value 的合并函数 \(\sqcup\) 只要守住三条规矩：谁先跟谁合都一样（结合律）、左右调换顺序都一样（交换律）、同一条消息合两遍和合一遍一样（幂等律，合称 **ACI**）。满足这三条，网络怎么抖动乱序，各副本最终都会收束到同一个状态：

$$\forall a, b, c \in S:\quad (a \sqcup b) \sqcup c = a \sqcup (b \sqcup c), \quad a \sqcup b = b \sqcup a, \quad a \sqcup a = a$$

这行看着像离散数学课后题的公理，在单机多核高争用压测里改写了扩展曲线（`Figure 6`，PDF p. 13）。在极端倾斜的 `Zipf = 4` 负载下（100 万次读写几乎全砸在 34 个热点键上），共享内存引擎 `Masstree` 和 `Intel TBB` 因为 32 个核轮番改同一批缓存行，L3 缓存未命中率直线上升，吞吐大跌。而 Anna 把热键复制到所有 32 个线程本地，每个线程在自己的 L1/L2 缓存里无等待读写，等要异步广播之前，先利用**结合律**把攒下的成百上千次更新就地折成一个格状态：

> "Hence batches of associative updates can be merged at a sending replica without affecting results; merging at the sender can dramatically reduce communication overhead for frequently-updated hot keys" *(PDF p. 8)*

热点越集中，发送端折叠率越高，核间消息反而越少，Anna 在最高争用点反超共享内存引擎一个数量级。当然论文也没藏着缺点：在均匀无热点的 `Zipf = 0.5` 负载下（`Figure 7`，PDF p. 13），盲目全核复制会让后台 gossip 消息吃掉 69%–92% 的 CPU。因此 Anna 配套了按访问热度动态伸缩副本数的选择性复制机制。

更精巧的是实现层面的抽象能力（`Listing 1`，PDF pp. 9–12）。Anna 用不到几百行 C++ 模板就拼出了多档弱隔离语义。所有状态类型继承统一的 `Lattice<T>` 基类，覆写 `do_merge` 后就能一层套一层组合出高阶容器：

```cpp
template <typename T> class Lattice {
 protected:
  T element_;
  virtual void do_merge(const T &e) = 0; // 子类仅需实现满足 ACI 的单调合并核
 public:
  void merge(const Lattice<T> &rhs) { do_merge(rhs.reveal()); }
};

// 1. 单调上界格：取 max(a, b)，用作时间戳与版本计数器
class MaxLattice : public Lattice<int> {
  void do_merge(const int &e) override { element_ = std::max(element_, e); }
};
// 2. 映射复合格：对交集键递归调用值类型自身的 merge()，一键拼出向量时钟！
template <typename K, typename V> // V 本身亦是某个 Lattice 子类
class MapLattice : public Lattice<std::unordered_map<K, V>> {
  void do_merge(const std::unordered_map<K, V> &m) override {
    for (const auto &[k, v] : m) element_[k].merge(v);
  }
};
```

靠这几块代数积木，服务端格类型配上无状态客户端代理（Client Proxy），就能拼出好几种隔离级别：
- **最终一致性（Last-Writer-Wins）**：用时间戳 `MaxLattice<TS>` 和值组成 `LWWPairLattice`，全序时间戳大者胜出。
- **多键因果一致性（Causal Consistency）**：拿 `MapLattice<NodeId, MaxLattice<int>>` 拼出向量时钟，再配并发值集合 `SetLattice<V>` 组成因果对格。客户端代理记住当前会话看过的因果历史，防止后继更新先于前驱露面。
- **读已提交（Read Committed，对应 Adya `PL-2`）**：为了拦住脏读（`G1a`/`G1b`），客户端代理把未提交事务的 `PUT` 先攥在本地私有缓冲里，等到收到 `COMMIT` 才打成整批已提交格状态异步发给存储节点。服务端 `SetLattice` 里压根不存未提交值。
- **单键切面隔离与读己之所写（Item Cut Isolation / Read-Your-Writes）**：同一事务两次读键 \(K\)，想避免不可重复读又不想在服务端加锁，客户端代理只要把首次读到的 \(K\) 钉进本地事务读缓存就行。后续再读直接走本地缓存，合并本地未提交写缓冲就顺带拿到了 Read-Your-Writes，服务端全程无感。
- **防复活物理删除回收（Watermark GC，PDF p. 12）**：在只增不减的单调半格里，如果收到 `DELETE(K)` 就直接把键从内存抹掉（退回最小元 \(\bot\)），网上一旦漂来一条迟到的旧更新 \(v_{\text{old}}\)，合并 \(\bot \sqcup v_{\text{old}} = v_{\text{old}}\) 就会让已删数据复活。Anna 的解法是双层水位回收：节点间走有序点对点信道，每个线程定期广播自己收齐的各节点序号向量，用取逐维最小值的下界格算出全集群公认的安全水位线。只有删除墓碑的因果时间戳完全沉到水位线以下（说明全网再也不会有更老的在途包），各线程才把墓碑连同旧数据物理擦除。

不过翻看论文 `Listing 2`（PDF p. 10）里的 `CausalPairLattice` 教学代码时，我顺手验算过一个很微妙的代数边界。如果按字面代码，只用一个合并后的向量时钟去吞掉被偏序支配的旧对（偏序小者丢弃，不可比并发者把向量逐维取 `max`、值集取并集），设 \(x = ((1,0), \{a\})\)、\(y = ((0,1), \{b\})\)、\(z = ((2,0), \{c\})\)：
- 先算左结合 \((x \sqcup y) \sqcup z\)：\(x, y\) 并发合成 \(((1,1), \{a,b\})\)，再和 \(z((2,0), \{c\})\) 比仍不可比，结果是 `((2,1), {a,b,c})`；
- 再算右结合 \(x \sqcup (y \sqcup z)\)：\(y, z\) 并发合成 \(((2,1), \{b,c\})\)，随后跟 \(x((1,0), \{a\})\) 比时因为 \((2,1) > (1,0)\) 直接把 \(x\) 吞掉了，结果变成 `((2,1), {b,c})`。

两种括号顺序差出一个旧并发值 `a`。问题出在把 \(y\) 和 \(z\) 的向量直接取 `max` 之后，伪造出了“新状态既支配 \(x\) 又包含 \(y\)”的假象。真实工业实现（如 Dotted Version Vectors）里，每个未消解值必须单独带着自己的产生点（Dot）和已观测因果集，才能让合并算子严格守住结合律。这个反例也从侧面提醒我们：一旦把分布式一致性托付给代数定律，合并函数的结合律证明容不得半点偷懒。

---

## 从单机多核到全球分布的演进脉络与选型坐标

把这七篇跨越近二十年的文献合起来看，现代分布式数据库的架构取舍不再是零散的经验口诀，而是一条环环相扣的推演链：

1. **用 `DSG` 冲突图取代锁教条（`#65` Adya）**：看清一款引擎的隔离承诺，只需追问它放行哪类边成环。只禁 `ww` 环是 `PL-1`，禁脏读和 `ww/wr` 环是 `PL-2`（读已提交），禁写写冲突却放行 `rw` 环是快照隔离（如 Percolator），连按项和谓词 `rw` 环一起拦住才是 `PL-3` 可串行化。
2. **警惕百核以上“看似轻量”的全局共享状态（`#67` Abyss & `#34` Anna）**：单点原子授时器、锁表桶闩锁，甚至行上的 `last_read_ts`，核心数一多都会变成缓存一致性拥堵点。出路无非两条：要么去中心化授时，要么在弱隔离场景切到核间无共享 Actor 加发送端结合律折叠，把热点争用变成局部压缩优势。
3. **跨分片与跨机房靠单点翻牌和读写移责破局（`#66` Percolator & `#54` Megastore）**：Percolator 把跨行提交压进 `Primary Lock` 擦锁写 `write` 的单行原子跃迁，让后续读者能无状态自愈清理；Megastore 按 `Entity Group` 拆开广域网 Paxos 竞争，靠写路径 Step 4 的 `Coordinator` 失效栅栏换回读路径零跨洲通信。
4. **在 `PACELC` 常态税下用 `HLC` 锚定因果快照（`#36` Abadi & `#37` Kulkarni）**：防机房掉电的多副本复制，决定了 99.9% 的无故障时间都受 `Else: L vs C` 约束。引入 64 位 `HLC (l, c)` 后，没有原子钟的普通云集群也能免掉中心 `TSO` 跨区取戳和提交停顿，在 NTP 误差界 \(\epsilon\) 内低成本截取全局因果快照。

把这套坐标系投射到今天的工业级分布式数据库上，主流引擎的骨架几乎就是上述组件的组合：

| 现代代表系统 | 隔离语义定位 (`#65`) | 跨行事务提交模型 (`#66`) | 分片复制与本地读优化 (`#54`) | 全局授时与 `PACELC` 坐标 (`#37`/`#36`) |
| :--- | :--- | :--- | :--- | :--- |
| **TiDB / TiKV** | 默认快照隔离 SI，可选悲观锁与可串行化校验 | 直接继承 **Percolator** `Primary Lock` + 异步锁清理与并行一阶段优化 | 按 Key Range 切分独立 Multi-Raft 复制组，支持 Follower Read | 高可用批分配中心 **`TSO`**（单区域低延迟，跨洲部署受限于取戳 RTT），属 **`PC/EC`** |
| **CockroachDB** | 默认 `PL-3` 可串行化（SSI 追踪读写时间戳防 `rw` 环） | 类 Percolator 事务记录（Transaction Record 充当单点原子提交锚点） | Range 级 Raft 复制 + Leaseholder 租约守卫本地强一致读 | **64 位 `HLC`** 免原子钟去中心化授时 + 不确定窗口重读，属 **`PC/EC`** |
| **Google Spanner** | 外部一致性（严格可串行化，超 `PL-3` 实时序） | 跨 Paxos 组两阶段锁 / 快照读 + 协调者两阶段提交 | 继承 **Megastore** 细粒度跨洲 Paxos 分片基因，升级全关系 SQL | GPS + 原子钟 **TrueTime** 配合 \(2\epsilon\) 提交等待，属 **`PC/EC`** |
| **YugabyteDB** | 支持快照隔离 SI 与 `PL-3` 可串行化两档 | 分布式事务状态表（单点原子翻转状态）+ 意图锁（Intents）写入 | Tablet 级 Raft 复制 + Leader 租约本地直读 | **`HLC` 混合逻辑时钟**驱动跨节点多版本快照，属 **`PC/EC`** |
| **Anna / Riak CRDT** | 因果一致、`PL-2` 读已提交、单键切面（弱于 SI） | 无两阶段提交，客户端代理本地缓存批量异步刷出 | 一致性哈希分片 + 核间无共享 Actor + 按热度弹性扩缩副本 | 向量时钟 / 点因果上下文 + **ACI 半格合并**，属极致 **`PA/EL`** |

继续往下拆，不管是 Megastore 的实体组日志，还是 TiKV、CockroachDB 底层成千上万个分片复制组，地基全落在一个共识内核上：怎么在丢包、乱序、节点随时宕机的异步网络里绝不脑裂？下一篇（本系列的收官篇），我会顺着这条线继续拆解 Paxos 泛化定理、Raft 安全性反例和生产级拉式复制协议。

---

## 参考文献与阅读基线

这次精读的七篇论文均对齐 `lonng/db-papers` 仓库基线（Commit `4ff1331`），原始 PDF 与核心图表索引汇总如下：

| 序号 | 论文标题与作者 | 发表年份与会议/期刊 | 仓库原始 PDF 与精读重点页码 |
| :--- | :--- | :--- | :--- |
| `#65` | *Generalized Isolation Level Definitions* — A. Adya, B. Liskov, P. O'Neil | ICDE 2000 | [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/generalized-isolation-level-definitions.pdf) · Fig. 1 锁表 p. 3；版本序与谓词集 pp. 5–7；`DSG` 与 `PL-1..3` pp. 8–11 |
| `#67` | *Staring into the Abyss: An Evaluation of Concurrency Control with One Thousand Cores* — X. Yu et al. | PVLDB 2014 | [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/staring-into-the-abyss%3A-an-evaluation-of-concurrency-control-with-one-thousand-cores.pdf) · Graphite 架构 pp. 4–5；Fig. 6–7 授时陷阱 p. 7；Fig. 8–17 YCSB/TPC-C pp. 8–11 |
| `#66` | *Large-scale Incremental Processing Using Distributed Transactions and Notifications (Percolator)* — D. Peng, F. Dabek | OSDI 2010 | [原始 PDF（共 14 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/transaction/large-scale-incremental-processing-using-distributed-transactions-and-notifications.pdf) · Fig. 4–6 三列布局与伪代码 pp. 4–5；惰性恢复 p. 6；Fig. 8 微基准 p. 10 |
| `#54` | *Megastore: Providing Scalable, Highly Available Storage for Interactive Services* — J. Baker et al. | CIDR 2011 | [原始 PDF（共 12 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/rdbms/megastore%3A-providing-scalable%2C-highly-available-storage-for-interactive-services.pdf) · Fig. 1–2 实体组 p. 3；Fig. 5 与读写栅栏 pp. 7–8；生产延迟 p. 10 |
| `#37` | *Logical Physical Clocks and Consistent Snapshots in Globally Distributed Databases (HLC)* — S. Kulkarni et al. | Tech Report / OPODIS 2014 | [原始 PDF（共 13 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/logical-physical-clocks-and-consistent-snapshots-in-globally-distributed-databases.pdf) · Fig. 3–6 算法与定理 pp. 4–5；Fig. 7 `c` 分布 p. 9；64 位编码与快照 pp. 10–11 |
| `#36` | *Consistency Tradeoffs in Modern Distributed Database System Design (PACELC)* — D. J. Abadi | IEEE Computer 2012 | [原始 PDF（共 6 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/consistency-tradeoffs-in-modern-distributed-database-system-design.pdf) · CAP 误区 pp. 1–2；故障可能性与三类路由 pp. 3–4；PACELC 矩阵 pp. 4–6 |
| `#34` | *Anna: A KVS For Any Scale* — C. Wu, J. M. Faleiro, Y. Lin, J. M. Hellerstein | ICDE 2018 | [原始 PDF（共 18 页）](https://github.com/lonng/db-papers/blob/4ff1331069c7cf52ac97dd769e5f484c1c35c200/papers/consistency/anna%3A-a-kvs-for-any-scale.pdf) · 无共享线程 p. 4；发送端结合律合并 p. 8；格组合与 GC pp. 9–12；Fig. 6–7 压测 p. 13 |
