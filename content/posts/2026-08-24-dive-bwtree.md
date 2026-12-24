---
title: "深入 Bw-Tree：Mapping Table、Delta Chain 与无锁结构变更"
date: 2026-08-24T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-bwtree"
categories:
  - 数据库
tags:
  - Bw-Tree
  - B+Tree
  - Lock-Free
  - Index
  - Concurrency
description: "从多核 B+Tree 闩锁耦合的缓存行乒乓与单字 CAS 跨页原子性困局出发，结合 Open BwTree 源码拆解 Mapping Table、Delta Chain、两阶段协作分裂、Epoch 回收，以及它为何在现代 CPU 上被乐观锁耦合反超。"
draft: false
toc: true
---

把一棵教科书里的内存 B+-Tree 搬到 64 核 NUMA 服务器上跑高并发负载，如果按最朴素的方式写，第一步会在哪里撞墙？

经典并发协议的做法叫**闩锁耦合（Latch Crabbing）**：线程从根往叶子走，先给父页加一把共享读闩锁（Shared Latch），拿到子页读闩锁后再放掉父页的锁。听起来读锁之间互不阻塞，纯只读负载应该能随核数线性扩展。可在现代多核 CPU 的 MESI 缓存一致性协议眼里，“加读锁”其实是一次原子写内存操作。不管底层是递增 `reader_count` 引用计数，还是改写锁字状态，都会发出 `LOCK XADD` 或 `CAS` 指令。它会强行抢走这 64 字节缓存行（Cache Line）的独占权（Modified/Exclusive 状态），把其他几十个核心 L1/L2 里的同一行副本全部作废。由于所有查询都绕不开根节点和上层内部页，哪怕全表一条写入都没有，光靠并发读者反复争抢根页锁字引发的**缓存行乒乓（Cache-Line Ping-Pong）**，就足以让多核吞吐早早撞上天花板。

既然原地加锁会打爆缓存一致性总线，很自然的念头就是扔掉页面闩锁，改用硬件原生的无锁原子指令 `CAS`（Compare-And-Swap）。可真写上十行代码，第二堵物理墙就会横在面前：现代 64 位 CPU 只支持对单个 8 字节机器字做原子 `CAS`。而在 B+-Tree 里，一次页内插入要搬动几十上百字节的有序数组，一次节点分裂更得同时改动左子页、右兄弟页和父节点三个不同内存地址。单字 `CAS` 根本无法横跨多个地址完成原子提交。

2013 年微软研究院（Microsoft Research）发表的经典论文 [《The Bw-Tree: A B-tree for New Hardware》](https://www.microsoft.com/research/publication/the-bw-tree-a-b-tree-for-new-hardware/)，就是奔着同时绕开这两堵墙去的。顺着上面两条约束往下推，Bw-Tree 的四个核心零件几乎是被一步步逼出来的。想把跨页指针牵连缩成单字原子切换，就得先切断父子节点间的裸物理指针，在中间插一层把逻辑页号（`NodeID`）翻译成物理地址的**映射表（Mapping Table）**。想避开多线程原地搬移有序数组，页内增删就只能封成不可变的**增量记录（Delta Record）**，头插（Prepend）到旧版本前面，靠映射表槽位上一次单字 `CAS` 原子发布。

版本链越挂越长肯定会拖慢查询，于是链深碰到阈值时，就得离线重放并折叠回紧凑的**基节点（Base Node）**，也就是节点整合（Consolidation）。节点分裂也没法一步改完父子两层，所以它借鉴 B-link Tree 的右兄弟与上界键（High Key），拆成“子层先可见、路过线程协助补齐父层”的两阶段协作状态机。最后再配上基于全局代次的延迟垃圾回收（Epoch-Based GC），防止无锁读者撞上已被释放的悬垂指针。

下面顺着 [Open BwTree](https://github.com/wangziqi2013/BwTree/tree/09b7354d419513ac5648980e875e1a3246be396a) 的近万行 C++ 核心实现，把一条键值的插入、整合、分裂到内存回收完整走一遍。文章最后再看一个很有意思的反转：这套精巧的无锁索引，为什么在后来十年的内存与 NVMe 数据库竞争里，反而输给了看似更“保守”的乐观锁耦合（Optimistic Lock Coupling, OLC）？

---

## 一、间接寻址与不可变增量：把任意页修改压进一次单字 CAS

在传统 B+-Tree 里，只要某个叶子因为重整或扩容换了内存地址，拿着它裸指针的父节点和左右兄弟就得同步加锁改指针，跨页锁序和死锁规避随之把整个引擎拖进泥潭。Bw-Tree 的破局点，是把“节点的逻辑身份”和“它在内存里的物理字节”拆开。

打开 [`src/bwtree.h`](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/src/bwtree.h) 可以看到，整棵树的根、父节点分隔项以及叶子层的右向兄弟链，存的全是稳定的 64 位整数 `NodeID`。右兄弟号直接放在 `high_key_p->second` 里，没有反向指针。真正的物理地址统一收归一张全局定长原子指针数组 `mapping_table` 管辖：

```cpp
std::atomic<NodeID> root_id;
NodeID first_leaf_id;

std::atomic<NodeID> next_unused_node_id;
std::array<std::atomic<const BaseNode *>, MAPPING_TABLE_SIZE>
    mapping_table;
```

隔出这层间接寻址后，每个逻辑节点不再是多线程反复涂改的共享缓冲区，而是一条由不可变对象串起的单节点局部版本链。最底下是存放连续有序键值对的只读底座 `BaseNode`，上面叠着零到多个记录单次变更的 `DeltaNode`，每个 Delta 通过 `child_node_p` 指向发布前的旧链头：

![Bw-Tree 逻辑页号间接寻址、CAS Delta 链与节点整合架构](/images/diagrams/aug-store-bwtree-mapping-delta.svg)

拿一次具体的插入走一遍流程会更清楚。假设逻辑叶节点 `NodeID = 2` 的底座存着 `(k1, v1), (k2, v2)`，上一轮刚被人追加了一条遮蔽删除 `LeafDeleteNode(k1, v1)`。现在线程 T1 要插入 `(k3, v3)`：

1. T1 先进入当前 Epoch 保护区，从 `root_id` 一路查 `mapping_table` 定位到叶子 `NodeID = 2`。它读出此时的链头指针 `old_head`（即那条 `LeafDeleteNode`），沿着链确认 `(k3, v3)` 还没出现过。
2. T1 在线程私有堆内存里构造好新的 `LeafInsertNode(k3, v3, child = old_head)`。此时别的线程根本看不见这个新对象，自然不需要任何锁。
3. T1 调用统一发布原语 `InstallNodeToReplace()`，对 `mapping_table[2]` 发起单字 `CAS`：

```cpp
inline bool InstallNodeToReplace(NodeID node_id,
                                 const BaseNode *node_p,
                                 const BaseNode *prev_p) {
  assert(node_id != INVALID_NODE_ID);
  assert(node_id < MAPPING_TABLE_SIZE);
  return mapping_table[node_id].compare_exchange_strong(prev_p, node_p);
}
```

这里的 `compare_exchange_strong` 采用 C++ 默认的顺序一致内存序（`memory_order_seq_cst`），也就是单次索引修改对外生效的唯一线性化点（Linearization Point）。如果返回 `true`，`(k3, v3)` 立刻成为逻辑叶 `2` 的最新状态，父节点里存的 `NodeID = 2` 连一个比特都不用动。如果返回 `false`，说明在 T1 构造新对象的几十纳秒里，线程 T2 已经抢先改掉了 `mapping_table[2]`。这时候 T1 绝不能把基于过期状态拼出的 Delta 硬挂到新链上，只能 `delete` 掉还没对外暴露的候选 `LeafInsertNode`，回到根节点重新遍历。

删除操作（`Delete(k1, v1)`）走的是对称路径。确认键值存在后，线程离线构造 `LeafDeleteNode` 并 `CAS` 推上链头，既不原地擦除 `BaseNode` 里的字节，也不当场回收被遮蔽的旧记录。Open BwTree 按层级把不可变 Delta 分成数据更新和结构更新两类：

| 层级 | 数据更新 Delta | 结构变更（SMO）Delta |
| --- | --- | --- |
| 叶子层（Leaf） | `LeafInsertNode`、`LeafDeleteNode` | `LeafSplitNode`、`LeafRemoveNode`、`LeafMergeNode` |
| 内部层（Inner） | `InnerInsertNode`、`InnerDeleteNode` | `InnerSplitNode`、`InnerRemoveNode`、`InnerMergeNode`、`InnerAbortNode` |

说到追加增量，很多人容易把 Bw-Tree 的 Delta Chain 和 LSM-Tree 或 Kudu 的 Delta Store 混为一谈。其实两者的物理作用域完全不同。LSM-Tree 的 Compaction 跨全键空间对多个有序 SSTable 做全局归并重写，而 Bw-Tree 的 Delta Chain 只局限在单个逻辑页内部。

但这层链表带来了一个直接代价：读一个逻辑页不再是对连续数组做一次干净的二分查找。读者必须顺着指针从最新 Delta 一跳一跳往旧端解释，新插入优先命中，碰到 Delete Delta 就当场遮蔽旧值，最后才落回 `BaseNode` 做二分。链越长，读放大和缓存未命中就越痛。Open BwTree 把内部节点和叶子节点的链长阈值统一设成了 `8`：

```cpp
#define INNER_DELTA_CHAIN_LENGTH_THRESHOLD 8
#define LEAF_DELTA_CHAIN_LENGTH_THRESHOLD 8
```

只要某次遍历发现链深碰到了 `8`，`TryConsolidateNode()` 就会离线分配一块全新的 `BaseNode`。叶子层调用 `CollectAllValuesOnLeaf()`，借用小型有序集 `sorted_small_set.h` 和布隆过滤器 `bloom_filter.h` 快速判重、滤掉被遮蔽的旧项；内部层则调 `CollectAllSepsOnInner()`。整条链折回一块紧凑有序数组后，再靠同一次 `InstallNodeToReplace()` 把 `mapping_table[id]` 原子切向新 `BaseNode`。这一步同样是机会性操作。万一整合中途别的写线程抢先追加了新 Delta 导致 `CAS` 失败，当前线程直接丢弃刚建好的新 `BaseNode` 就好，不伤正确性。被成功替换下来的旧链，则移交给后面的 Epoch 回收队列处理。

---

## 二、两阶段无闩锁结构变更：B-link 容错导航与 ABORT 合并边界

单页更新靠 `Mapping Table + CAS` 就能稳妥落袋。真正的硬骨头出现在整合之后。一旦新 `BaseNode` 的逻辑项数达到上限 `128`（`LEAF_NODE_SIZE_UPPER_THRESHOLD`，判定是 `>=`），或跌破下限 `32`（`LEAF_NODE_SIZE_LOWER_THRESHOLD`，判定是 `<=`），就得做结构变更。不加跨页锁的前提下，怎么把一个节点安全劈成两半，或者把两个节点合二为一？

### 2.1 两阶段分裂与读者 Help-Along 协作推进

假设叶子节点 `L` 存满了 `[10, 90)` 的记录，现在要以 `K = 50` 为界拆出右兄弟 `R` 来承载 `[50, 90)`。因为单字 `CAS` 没法同时改 `mapping_table[L]` 和 `mapping_table[Parent]`，两步之间必然存在一个时间窗口。要是这几纳秒里有个读线程顺着旧 `Parent` 摸进 `L` 找 `key = 65`，岂不是会误判 `65` 不存在？

Bw-Tree 借用了 Lehman-Yao **B-link Tree** 的不变量来化解这个窗口。它在左页挂出一块路牌：标明这里最大只管到 `50`（`high_key`），更大的键去找右边邻居 `R`（`next_node_id`）。靠这块路牌，跨页分裂被拆成两个随时可独立解释的原子阶段，也可以打开[交互式两阶段无闩锁分裂与协作推进流程图](/diagrams/aug-store-bwtree-cooperative-smo.html)逐帧对照：

![Bw-Tree 两阶段无闩锁分裂（Split SMO）与读者协作推进协议](/images/diagrams/aug-store-bwtree-cooperative-smo.svg)

顺着上图看一次分裂和并发查询是怎么打配合的。

**阶段一在子层切分数据，并挂出 B-link 导航桥。** 分裂线程先在离线内存里建好承载 `[50, 90)` 的右半节点 `Base R`，申请新逻辑号 `NodeID = R` 装进 `mapping_table[R]`；此时还没任何路径指向 `R`，写起来完全安全。紧接着，它在左节点 `L` 上用 `CAS` 发布一条 `LeafSplitNode`，把 `L` 的有效上界缩成 `high_key = 50`，右兄弟指针设为 `next_node_id = R`。只要这一步 `CAS` 成功，分裂在数据层就已经生效。哪怕父节点此刻还对 `R` 一无所知，并发查 `65` 的读线程落进 `L` 后，一看 `65 >= high_key(50)`，立刻顺着右兄弟 `NodeID` 横向跳进 `R`，照样能拿到正确结果。

**阶段二负责把新分隔项 `(50, R)` 补进父节点，而且不绑定原线程。** 正常情况下，接下来该往 `Parent` 链头 `CAS` 一条 `InnerInsertNode(50, R)`。可要是原分裂线程刚干完阶段一就被操作系统切走了怎么办？Bw-Tree 引入了 **Help-Along 协作推进协议**：后续走完整路径的线程（`Insert`、`Delete` 以及迭代器的 `LowerBound` 定位）在加载节点后都会调用 `FinishPartialSMO()`。一旦发现链上挂着还没在父节点收敛的 `SplitDelta`，路过线程就会主动替它构造 `InnerInsertNode(50, R)` 并发起 `CAS`。

这里有个容易看漏的实现分支：点查 `GetValue()` 走的是 `TraverseReadOptimized()`，它只处理 `InnerAbortNode` 和 remove 节点（遇到 remove 直接置 `abort_flag` 后重试整条路径），并不会替分裂补父项。因为点查的正确性靠 `high_key` 和右兄弟指针就已经兜住了，父层补齐通常落在写线程身上。即便原分裂线程醒来后再发一次 `CAS`，败者根据父节点最新状态丢弃重复候选即可。唯一的特例是根节点分裂：根没有父节点，代码会新建一个指向左右子页的新根，再通过 `root_id.compare_exchange_strong(old_root, new_root)` 原子切换全局根号。

### 2.2 为什么节点合并难得多：Open BwTree 的 `InnerAbortNode` 妥协

比起顺水推舟的分裂，节点移除与合并（Merge / Remove）在无锁并发下要凶险得多。分裂时父节点就算慢半拍，左页的 `high_key` 和右链总能把走错门的请求导过去。合并却要把待删右节点 `R` 的残余数据并进左兄弟 `L`，再从父节点删掉指向 `R` 的分隔键。万一父节点正巧在这个当口并发发生了另一场分裂或合并，辅助线程拿着过期的父快照一看“分隔键不见了”，根本分不清是“别人已经帮我合完了”，还是“父节点自己搬了家”。

为了堵住这个竞态窗口，Open BwTree 在原始论文之外加了一枚父节点快照冻结标记 `InnerAbortNode`：

```cpp
InnerAbortNode *abort_node_p = new InnerAbortNode{parent_node_p};

bool ret = InstallNodeToReplace(parent_node_id,
                                abort_node_p,
                                parent_node_p);
```

合并线程得先在父节点链头 `CAS` 挂上这枚 `InnerAbortNode`，拦住所有基于旧父快照的并发修改。接着它在待删子节点发布 `LeafRemoveNode` / `InnerRemoveNode`，把迟到的访问重定向给左兄弟。做完这两步，它反而把本轮操作标成 `abort`，调 `RemoveAbortOnParent()` 摘掉 `ABORT` 标记，交回上层重试。至于把数据并入左兄弟（`PostLeafMergeNode` / `PostInnerMergeNode`）和往父节点发 `InnerDeleteNode`，并不由这个线程自己做。它会留给下一个在 `FinishPartialSMO()` 里路过 remove 节点的线程去补齐，和分裂的 Help-Along 共用同一套协作模型。

这处妥协点出了读并发源码时很值得警惕的现实：代码里不见 `std::mutex`，不代表算法满足理论上的严格无锁。有三个常被混为一谈的进展保证（Progress Guarantee），得先掰开看清：

| 进展级别 | 核心判定标准 | Open BwTree (`09b7354`) 的真实表现 |
| --- | --- | --- |
| **无闩锁（Latch-Free）** | 工程实现上不依赖传统的阻塞式页读写互斥锁 | **满足**：全路径采用不可变节点与原子 `CAS` 驱动 |
| **无锁（Lock-Free）** | 即使任意线程在任意指令处永久停顿，系统整体仍不断有其他线程完成操作 | **部分削弱**：仓库 [README](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/README.md) 坦承，`InnerAbortNode` 依赖原发布线程亲自撤销；若该线程刚挂上 `ABORT` 就崩溃或死循环，撞上同一父节点的其他线程将无法继续推进 |
| **无等待（Wait-Free）** | 每一个线程都能在有限步内完成自身操作，绝不饥饿 | **不满足**：热点键上的高频 `CAS` 败者与 SMO 重试均可能反复退避 |

---

## 三、Epoch 延迟内存回收与局部物化迭代器

解决完无闩锁读写和结构变更，还有一个足以让 C++ 程序当场段错误（Segmentation Fault）的悬崖摆在前面。整合线程用 `CAS` 把 `mapping_table[2]` 从旧链头切向新 `BaseNode` 后，那条被摘下来的旧 Delta 链什么时候才能 `delete`？

肯定不能当场 `delete`。读线程全程不加页闩锁，完全可能有个读线程 T_read 在 `CAS` 前 1 纳秒刚从 `mapping_table[2]` 拿走旧链头地址，此刻正准备解引用 `old_head->child_node_p`。要是偷懒给每个 Delta 节点套上 `std::shared_ptr` 原子引用计数，那每次追指针又得写内存改计数，绕了一大圈又退回打爆缓存行的老路。

Bw-Tree 的解法是**基于全局代次的内存回收（Epoch-Based Reclamation）**。思路很像图书馆清架：读者进门登记一下当前是第几代，出门时销号；被换下来的旧节点不急着碎纸，先贴上删除时的代次编号攒在垃圾袋里，等所有还在场读者的最小代次都越过那一代，再统一物理释放。在当前默认启用的 `BwTreeBase` GC 实现里，销毁就是这样拆成“逻辑摘除”和“跨代释放”两步：

![Bw-Tree 基于全局 Epoch 的无锁内存延迟回收生命周期](/images/diagrams/aug-store-bwtree-epoch-gc.svg)

这套协议在源码里靠四条硬规矩撑起来：

1. **线程预注册与缓存行隔离**：所有访问树的线程必须在开工前调用 `RegisterThread()` 领一个独立的 `gc_id`（`gc_id = total_thread_num.fetch_add(1)`）。每线程的 GC 元数据结构体做了严格的 Cache-Line 对齐，避免不同线程改各自活跃代次时互相踩到同一行缓存，也就是规避伪共享（False Sharing）。
2. **受保护临界区**：每次读写入口调用 `JoinEpoch()` 把全局当前代次记入本线程的 `last_active_epoch`，结束时调用 `LeaveEpoch()` 清除标记。任何从 `mapping_table` 取出的裸指针，生命周期都严禁逃出这对括号。
3. **按代次挂入垃圾链**：被整合或 SMO 摘下来的旧链，连同删除时刻的全局代次 `E_del` 一起挂进当前线程私有的垃圾链表。如果是移除节点的 `LeafRemoveNode` / `InnerRemoveNode`，还会一并记下 `removed_id`。
4. **安全水位批量清扫**：当某线程待回收节点数超过 `1024`（`GC_NODE_COUNT_THREADHOLD`，判定是 `>`）时，触发 `PerformGC()` 扫一遍所有已注册线程，算出最小的 `last_active_epoch` 作为安全线。只要垃圾对象的 `E_del < min_active_epoch`，就说明当时可能见过它的在途读者全都离场了，可以放心物理析构。

这套内存回收契约直接决定了范围迭代器 `ForwardIterator`（`Begin()` / `Begin(start_key)`）该怎么写。调用方很可能在两次 `++iter` 之间停顿几百毫秒，迭代器绝不能长期攥着一条裸叶子链指针不放。放任它这么做，要么走出 Epoch 保护区惨遭提前释放，要么一直不调 `LeaveEpoch()` 一个人拖死全局 GC，让短命 Delta 链无限堆到撑爆内存。

所以 Open BwTree 的做法很务实：迭代器进 Epoch 后，一口气把当前逻辑叶子的有序键值对**完整拷贝物化**到私有的 `IteratorContext` 数组里，随即立刻退出 Epoch。等扫完当前页需要跨页时，再凭保存的 `high_key` 重新下探定位下一张逻辑页，顺带还能规避并发合并造成的边界重复。

这也顺理成章划出了存储引擎和上层事务系统的一道分界线：叶子级物化只保迭代器自己的 C++ 内存安全，不提供跨页一致性快照（Snapshot Isolation）。扫完第 1 页去抓第 5 页的路上，要是别的线程改了第 5 页的数据，迭代器照样会读到新值。如果业务需要可重复读或可串行化隔离，必须在 Bw-Tree 上面单独叠加 MVCC 版本可见性或锁管理器。

---

## 四、把单次写入串成闭环：四层正确性与现代硬件的反超

把前面拆开的零件拼回一起，一次高并发 `Insert(k, v)` 全靠三条核心不变量守住底线。

第一条是**发布不变量**：任何新 Delta 或新 `BaseNode` 在 `mapping_table` 单字 `CAS` 成功前都属于线程私有，绝不污染共享状态；`CAS` 败者必须丢弃候选重来，不能把过期链头硬接上去。第二条是**导航不变量**：子节点已经挂出 `SplitDelta`、父节点还没补齐分隔键的窗口期内，`high_key` 和右兄弟 `NodeID` 保证任意查找仍能横向走到正确半区，沿途线程也能幂等协助收敛。第三条是**回收不变量**：从 `mapping_table` 摘除只代表新读者看不见它了，真正析构必须等到全局最小活跃 Epoch 越过删除代次之后。

不过在把无锁索引接进真实数据库内核时，很容易踩进一个思维误区：把“单次 `CAS` 线性化”当成“数据库 ACID 事务已提交”。实际上，从底层数据结构到生产级存储引擎之间，隔着四层完全独立的证明义务：

| 正确性层次 | 核心解决的问题 | Open BwTree 当前覆盖度 |
| --- | --- | --- |
| **1. 单操作线性化** | 单次 `Insert/Delete` 在哪个瞬间对并发线程原子生效？ | 由 `mapping_table[id]` 上的 `CAS` 保证 |
| **2. 结构中间态可导航** | 分裂/合并拆成多步后，并发查找会不会漏键或走丢？ | 靠 `high_key`、右链与 `FinishPartialSMO` 保障（`ABORT` 有停顿阻塞风险） |
| **3. 并发内存安全** | 无闩锁读者遍历旧链途中，内存会不会被提前释放复用？ | 靠预注册线程的 Epoch 延迟回收保障 |
| **4. 多键事务与崩溃持久性** | 多键原子回滚、快照隔离、WAL 顺序与掉电恢复怎么保证？ | **完全未覆盖**（仅实现纯内存索引，不含论文后半部分的日志结构闪存层） |

再往前推一步，就算只论纯内存高并发索引本身，Bw-Tree 发表十余年来也经历了一次很有意思的反转。CMU 的内存数据库 Peloton 当年就选了 Open BwTree 做底层索引。后来团队发表了著名的复盘论文（SIGMOD 2018 *Building a Bw-Tree Takes More Than Just Buzz Words*）。等系统演进到 NoisePage 时，他们反而换回了传统原地修改加乐观锁的 B+-Tree。干掉了根页闩锁争用的 Bw-Tree，为什么在现代多核 CPU 上跑不过改良后的传统 B+-Tree？

账算在现代处理器的缓存层次上，对比表一目了然：

| 索引架构 | 写路径并发机制 | 读路径访存特征（64B Cache Line 视角） | 核心硬件瓶颈与工程代价 |
| --- | --- | --- | --- |
| **传统悲观闩锁 B+-Tree** | 页级读写互斥锁（Latch Crabbing） | 页内连续数组二分查找，局部性好；但每层下探都要原子改写锁字 | 高核数下根与上层内部页锁字发生剧烈**缓存行乒乓** |
| **Bw-Tree（Delta + 映射表）** | 追加不可变 Delta，`Mapping Table` 单字 `CAS` | 先查映射表，再沿多级动态分配的 `DeltaNode` **跨地址追逐指针**，最后才落回 `BaseNode` | 每次指针跳转大概率触发 **L2/L3 缓存未命中（Cache Miss）** 与分支预测失败；频繁短命对象分配、整合拷贝与 Epoch 积压开销沉重 |
| **乐观锁耦合 B+-Tree（OLC / Umbra `Versioned Latch`）** | 写者短暂加页排他锁原地改数组并递增版本号 | 读者**零内存写入**：先读 64 位 `version`（纯共享态缓存命中），直接在连续紧凑页内二分，末尾复核 `version` 未变即放行 | 既彻底消除了只读路径的缓存行失效，又完整保住了连续数组二分的极致 CPU 缓存局部性，冲突时仅局部重试 |

回头看这场对决，道理其实很朴素。Bw-Tree 为了躲开“读者加锁写内存”这一个痛点，付出了放弃原地连续存储的代价，引入了映射表间接跳转和链式 Delta 指针追逐。而在现代 CPU 上，一次跨缓存行的随机指针追逐动辄烧掉一百多个时钟周期的 DRAM 访存延迟。连跳 5 层 Delta 花掉的时间，往往比在紧凑数组里做完整个二分查找还要贵。

后来 Viktor Leis 和 Thomas Neumann 推广的**乐观锁耦合（Optimistic Lock Coupling, OLC）**捅破了这层窗户纸。它的做法很直接：读者根本不用往锁字里写任何东西。进页前先读一眼版本号，无锁扫完连续页面，出门前再核对一眼版本号没变、也没上写锁就放行。这样既避开了缓存行乒乓，又原封不动保住了原地有序数组的硬件预取红利。

当然，这并不妨碍 Bw-Tree 继续作为无锁系统设计的经典样本来读。它把逻辑身份与物理指针解耦、把多地址修改拆成可协作收敛的单字 CAS 状态机，以及面向闪存擦写特性的日志结构页追加，这些思路至今仍在云原生分离式存储和各类无锁数据结构里反复出现。

---

## 源码阅读路径与基线说明

如果要啃这份近万行的 [`src/bwtree.h`](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/src/bwtree.h) 泛型实现，不建议从第一行硬往下翻，按前面拆出的三条主线对照着读会顺手很多。先看 `NodeType`、`BaseNode`、`DeltaNode` 和 `InstallNodeToReplace()`，建立版本链心智模型。接着通读 `Insert()`、`GetValue()`、`Traverse()`，以及配合 [`bloom_filter.h`](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/src/bloom_filter.h)、[`sorted_small_set.h`](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/src/sorted_small_set.h) 实现的 `ConsolidateNode()`。最后再攻克 `AdjustNodeSize()`、`FinishPartialSMO()`、`PostAbortOnParent()` 与 `EpochManager::PerformGC()`。

真打算拿这份开源代码做实验或改造，还得留心三处工程硬边界。第一，`MAPPING_TABLE_SIZE` 被硬编码成定长 `1 << 20`（约 104 万槽位，裸指针数组约占 8 MiB）。而且 `InvalidateNodeID()` 里把废弃 ID 压回 [`atomic_stack.h`](https://github.com/wangziqi2013/BwTree/blob/09b7354d419513ac5648980e875e1a3246be396a/src/atomic_stack.h) 空闲栈的代码是被注释掉的（`// free_node_id_list.SingleThreadPush(node_id);`），长期高频分裂合并会单调耗尽 `next_unused_node_id`。第二，线程池必须在建树前静态完成 `RegisterThread()`，动态临时起停线程会打破 Epoch 水位数组契约。第三，仓库构建脚本仍绑着早年的 `g++-5`、PAPI 与 jemalloc 参数，迁到现代编译器时需要重配工具链，并挂上 ASan/TSan 做长稳并发压测。

- **源码基线**：[wangziqi2013/BwTree](https://github.com/wangziqi2013/BwTree/tree/09b7354d419513ac5648980e875e1a3246be396a)（主干提交 `09b7354`，2018-11-14 之后仓库无新提交）
- **复核记录（2026-12-03）**：本地快照 HEAD 仍为 `09b7354`，仓库处于停更状态，不存在上游漂移。逐条核对 `src/bwtree.h`（9,471 行）后修正三处表述：叶子链只有指向右兄弟的 `high_key_p->second`，不是双向链表；点查 `GetValue()` 走 `TraverseReadOptimized()`，只容忍 remove/`ABORT` 节点、不参与分裂补齐；remove 节点发布后由原线程摘掉 `ABORT` 并中止，实际合并与 `InnerDeleteNode` 由后续线程在 `FinishPartialSMO()` 中补齐。阈值判定同步改为源码里的 `>=` / `<=` / `>`。
- **核心参考文献**：Justin J. Levandoski, David B. Lomet, Sudipta Sengupta, *The Bw-Tree: A B-tree for New Hardware*, [ICDE 2013](https://www.microsoft.com/research/publication/the-bw-tree-a-b-tree-for-new-hardware/)；Ziqi Wang et al., *Building a Bw-Tree Takes More Than Just Buzz Words*, [SIGMOD 2018](https://dl.acm.org/doi/10.1145/3183713.3196895).
