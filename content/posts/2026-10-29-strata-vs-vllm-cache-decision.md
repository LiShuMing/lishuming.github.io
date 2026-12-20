---
title: "决定点在哪：Strata 的周期性换出 vs vLLM 分配内的顺带淘汰"
date: 2026-10-29T00:00:00+08:00
slug: "strata-vs-vllm-cache-decision-points"
categories:
  - AI Infra
tags:
  - MoE
  - Expert Cache
  - LLM Serving
  - KV Cache
  - vLLM
  - Strata
description: "以 Strata 的 core::ExpertCache 与 vLLM 的前缀缓存为例，比较容量不足时两边按什么单位切分、在什么时刻做淘汰决定、手里有什么信息，以及错误决策的代价落在哪里；所有性能数字按实测、帮助文本记录、源码注释转述三档标注。"
toc: true
math: false
draft: false
---

缓存讨论里最容易滑过去的一步，是把“淘汰策略”当成一个名字：LRU、LFU、FIFO，好像选一个就结束了。真正决定系统行为的，是三个更靠前的问题：容量按什么单位切，决定在什么时刻做，做决定时手里有什么信息。

以专家缓存（expert cache）和 KV 页缓存（KV cache）为例。Strata 的 `core::ExpertCache` 把一个 `(layer, expert)` 的完整专家权重作为一个槽位（slot），48 层 × 512 个专家共用一张常驻表（residency table）；vLLM 的前缀缓存（prefix cache）把一段 token 的 KV 切成固定大小的块（block），`scheduler_block_size` 与 `hash_block_size` 还可以不同。两边都说“放不下”，但放不下的单位、检查的时机和失败的代价都不一样。

Strata 的准入发生在第一次用到某个专家时：有空槽位就占，没有就返回 `kNotResident`，这次计算落回 CPU 专家池（CPU expert pool）。它不在准入路径上换出。替换在另一个位置：开启自适应后，每隔若干轮，按衰减后的路由（routing）计数，把最热的缺失专家换进最冷的常驻槽位；默认每 4 个解码轮次（decode round）一次、每轮最多 96 次，候选的计数还要比牺牲者高出 1.5 才换。

vLLM 的路径相反。请求结束时，块的引用计数归零，进入空闲队列；前缀哈希不立刻删除。等到 `get_new_blocks` 把这个块交给下一个请求，`_maybe_evict_cached_block` 才清掉哈希项。淘汰因此是分配的副产物，不是一次独立的策略扫描。空闲队列的位置同时承载新旧顺序，前缀哈希只回答“这段 token 之前算过没有”。

两条路线都合理，差别在于把决定放在哪里。Strata 把决定推迟到一个周期批处理，能利用跨请求累计的路由统计，代价是替换的搬运和一轮的延迟；vLLM 把决定塞进分配路径，没有额外扫描，代价是没有单项价值判断，而且前缀是一段链，前面缺一块，后面的命中全部作废。

下面按四个问题展开：容量按什么单位切、决定在什么时刻做、手里有什么信息、错误决策的代价落在哪里。最后给出两种设计的适用边界和本文的证据边界。Strata 一侧只讨论 `core::ExpertCache` 与它的周期自适应轮，不覆盖同仓库里带 LRU/LFU 的 RAM 层，也不覆盖弹性显存缩容；vLLM 一侧只讨论前缀缓存与块分配路径。

## 容量单位：一个专家 blob，还是一段 token

Strata 的缓存单位是不可再分的专家权重，vLLM 的单位是固定 token 段。前者让容量不足以“整个专家缺席”的形式出现，后者把不足摊到块粒度，但块的身份由前缀哈希链决定，复用要服从链条。

Strata 的 `ExpertCache::open(n_slots, n_layers, n_expert, blob_bytes)` 分配 `n_slots × blob_bytes` 的显存和一张 `n_layers × n_expert` 的常驻表；`slot_of(layer, expert)` 只回答这个 pair 落在哪个槽位，或者 `kNotResident`（`expert_cache.hpp:97-100, 156-160`）。默认的 `open` 给每个槽位同样的 `blob_bytes`，`open_sized` 允许按层给不同大小（`expert_cache.hpp:100`）。模型是 48 层、每层 512 个专家（`expert_cache.hpp:6`），共 24,576 个 pair；`--expert-cache 256` 最多装 256 个，占 1.04%。一个槽位不能只装某个专家的一半，也不能把同一段显存拆给两个专家——专家整体进、整体出。

这里的命中数容易被读成容量：`--expert-cache 256` 下注释记录 1781/60000 = 2.97%（`expert_cache.hpp:177`）。它不是 256/24,576 的容量比例，而是命中比例；差额来自全局计数器按到达顺序分配槽位。一个 position 在 48 层里各看 10 个专家，256 个槽位只够铺满约 26 层的 POSITION 0（`expert_cache.hpp:171-175`），后面的层没有位置。`--expert-cache-per-layer` 把槽位按层切成 `[l*q, (l+1)*q)`，`q = slots()/n_layers`，最后一层拿余数；某一层满了只拒绝该层，其他层照常准入，淘汰仍然不存在（`expert_cache.cpp:740-748`）。默认关闭（`generate.cpp:644`）。

同一份 routing 的离线评分（`Memory/cache_allocation.py`，脚本不在仓库）记录 8 slots/层 = 384 slots 时 21.4%，64 slots/层 = 3,072 slots 时 70.4%。这两组和 2.97% 的 256 slots 全局不是同容量，不能并成“同规模对照”，也不能读成“容量越大命中越高”。

vLLM 的分配单位是块，一个块覆盖固定数量的 token。`KVCacheManager` 同时接收 `scheduler_block_size` 和 `hash_block_size`（`kv_cache_manager.py:136-137`）：前者是调度粒度，取各 KV cache group 块大小的最小公倍数；后者是计算块哈希的粒度（`single_type_kv_cache_manager.py:88-91`，`block_pool.py:147-150`）。两者可以不同：实际分配的块通常是 `hash_block_size` 的整数倍；查找时若 `alignment_tokens == hash_block_size < block_size`，先按整块找最长命中，再在第一个未满块内部从高到低探测哈希边界（`single_type_kv_cache_manager.py:776-831`）。容量仍按块算，身份却可以细到块内的一段 token。

| 维度 | Strata `core::ExpertCache` | vLLM 前缀缓存 |
| --- | --- | --- |
| 容量单位 | 1 个槽位 = 1 个 `(layer, expert)` 权重块 | 1 个块 = 固定 token 段 |
| 单位是否可再分 | 否；专家整体准入、整体 miss | 分配按块；查找可按 `hash_block_size` 细到块内 |
| 容量不足的表现 | 该专家落 CPU 专家池 | 前缀在第一个缺失块处断开，后续块不命中 |
| 容量规划问的问题 | 能装多少个专家 | 能装多少个块，每块多少 token |

两边都受显存约束，但短缺的形状不同：Strata 的短缺是离散的“这个专家不在”，vLLM 的短缺是一个区间“前缀还能命中多少块”。能采取的动作也不同——前者只能等下一轮替换或改层配额，后者由分配顺序和前缀链共同决定。

## 决策时点：准入不淘汰，淘汰不在准入

Strata 把“谁能进来”和“谁该出去”拆成两个时刻——准入在第一次路由时，替换在周期批量轮；vLLM 把“释放容量”和“让缓存失效”拆成两个时刻——请求结束进空闲队列，哈希项等到块被重新分配才清。

Strata 的 `admit(layer, expert)` 只做三件事：已常驻就返回原槽位；否则取 `next_free_++`；`next_free_ >= slots_` 时返回 `kNotResident`（`expert_cache.cpp:733-752`）。注释写明“full: no eviction, deliberately”，理由是淘汰策略本身要用测量决定，先用占位策略会把下游的命中率定死（`expert_cache.hpp:156-160`）。miss 的专家交给 CPU 专家池计算，不是错误路径（`expert_source.cpp:5278-5306`）。

替换发生在 `adapt()`：每 `adapt_every` 个解码轮次（默认 4）做一轮；候选是未常驻且衰减计数 `>= 2.0` 的专家，牺牲者是常驻者里计数最低的，只有候选比牺牲者高出 `adapt_min_gain = 1.5` 才换；一轮最多 `adapt_swaps = 96` 次，轮末整表 `usage *= 0.7`（`generate.cpp:765-773, 801, 11348-11372, 11505`）。这是一次基于累计路由统计的批量决策，不是请求结束时的即时回收。两个直接后果：一个变热的缺失专家最多要等一个周期（默认 4 个解码轮次）才可能进来；计数每轮乘 0.7，半衰期约 1.9 轮（`ln 0.5 / ln 0.7`），即默认约 8 个解码轮次后旧计数只剩一半。1.5 的增益门槛要求候选在衰减后仍显著高于牺牲者，分布漂移快时这一轮就可能空转——这条是推论，不是源码注释里的实测。

![Strata 的准入路径与周期替换路径](/images/strata-admission-vs-adapt.svg)

图中把 Strata 的两个时刻分开：上半部分是每个路由项都走的 `admit()`，下半部分是每 4 个解码轮次一次的批量替换。箭头表示控制关系，不是数据流；候选与牺牲者的比较、1.5 的增益门槛和轮末 0.7 的衰减写在图的下半部分。per-layer 配额和启动 profile 两条路径没有画，正文对应小节分别说明。

还有第三个决策时刻在第一个请求之前：`--expert-profile` 按离线排名在启动时填槽，profile 给出的 pair 数达到 `slots()` 时缓存直接填满，之后 decode 期的 `admit` 找不到空位，未列入 profile 的专家全部走 CPU（`generate.cpp:7190-7210`）。

vLLM 的路径是释放与失效分离。开启前缀缓存时，请求的最后一个引用释放、引用计数归零，块进入空闲队列，但哈希不立刻删除；`get_new_blocks` 把块从队列取出后才调用 `_maybe_evict_cached_block`，后者清掉哈希元数据（`block_pool.py:669-703, 732-752`）。淘汰因此是分配的副产物，没有独立扫描，也没有对单个块的价值估计。队列位置承担新旧顺序：无哈希块前插，注释称为 LIFO 复用、保 GPU 局部性；有哈希块后插，注释称为 FIFO 复用、近似 LRU（`block_pool.py:774-805`）。命中时 `touch` 把块从空闲队列移除并加引用（`block_pool.py:757-772`）。`evict_blocks(block_ids)` 是另一条显式失效路径，供 KV connector 按块 ID 清哈希，不是稳态淘汰（`block_pool.py:810-828`）。

![vLLM 的块生命周期与前缀断点](/images/vllm-block-lifecycle.svg)

图中上半部分是块的释放与失效：哈希项在请求结束时保留，到 `get_new_blocks` 取块时才清；下半部分是前缀链，B1 缺失后 B2、B3 仍在缓存中，但对这条请求不可达。`scheduler_block_size` 与 `hash_block_size` 不同时的细粒度查找没有画，正文「容量单位」一节说明。

两种时点的代价正好相反。推迟到周期轮，能利用跨请求累计的路由统计，代价是滞后和一次批量搬运；塞进分配路径，没有额外扫描，代价是没有单项价值判断，保留窗口由分配压力决定——块空闲后哈希能留多久，取决于下一个请求什么时候来取空闲块，而不是计时器或计数阈值。

## 决策依据：衰减计数，还是队列位置

Strata 用一张按 `(layer, expert)` 累计、按轮衰减的计数表做排序；vLLM 用精确的前缀哈希和空闲队列位置做匹配。两边都没有“重算这个对象要花多少”的估计，区别在于 Strata 的输入是聚合频率，vLLM 的输入是精确身份加新旧顺序。

Strata 的 `usage` 是 `n_layers × n_expert` 个 float，开启自适应时清零（`generate.cpp:17835`）。每处理一个路由项，`usage[layer * n_expert + expert] += 1`（`expert_source.cpp:4857-4859`）；每个适应轮末整表乘 0.7（`generate.cpp:11505`）。它统计的是“需求”，不是“miss”：常驻专家被路由也计数，所以热的常驻者会自动留在高位，热的缺失者才会成为候选。这个设计的信息成本很低——24,576 个 float，约 96 KiB。

它的局限也在这里。增益是计数差 `cand - vict`，不乘 blob 字节数，也不估 CPU 重算时间（`generate.cpp:11348-11372`）。`open_sized` 允许不同层的 slot 大小不同（`expert_cache.hpp:100`），一个大的专家 blob 和一个小的 blob 在计数相同时被视为等价；这是推论，不是源码里的测量结论。候选门槛 2.0 和增益门槛 1.5 都是绝对计数，不按窗口长度或 batch 大小归一，负载（workload）的 token 密度一变，同样的门槛含义就变了。

vLLM 的输入是块哈希、引用计数和空闲队列位置。前缀哈希按从序列开头到该块的完整 token 链计算，`get_cached_block` 只做精确查找；命中时 `touch` 把块移出空闲队列并加引用（`block_pool.py:757-772`）。没有频率计数器，也没有单项价值估计：一个块要么精确匹配，要么不匹配；新旧顺序由空闲队列承担。块的成本在一个 KV cache group 内近似相同，所以“不按成本加权”在这里造成的偏差比 Strata 小；跨 group 的块大小可以不同，这一点由 `scheduler_block_size` 和 `hash_block_size` 的分工处理（`single_type_kv_cache_manager.py:88-91`）。

| | Strata 周期轮 | vLLM 分配路径 |
| --- | --- | --- |
| 决策输入 | 每个 pair 的衰减路由计数 | 块哈希、引用计数、空闲队列位置 |
| 识别方式 | 精确 pair，按计数排序 | 精确前缀哈希，逐块匹配 |
| 是否按成本加权 | 否，只看计数差 | 否，块成本在一个 group 内近似相同 |
| 信息维护成本 | 24,576 个 float | 每块一个哈希项加队列节点 |

两边都不预测未来，也都不估重算成本；差别是 Strata 用跨请求的聚合频率换掉了精确身份，vLLM 用精确身份换掉了频率。这个交换决定了它们各自的失败形状。

## 失败模式：错误的代价落在哪里

Strata 的错误淘汰把专家推回 CPU 专家池，代价是 CPU 读权重的时间；vLLM 的错误淘汰让前缀在第一个缺失块处断开，代价是 KV 重算，而且会沿链放大。两边影响的是性能，不是输出正确性。

Strata 的 miss 不是错误路径：`admit` 返回 `kNotResident` 后，该专家交给 CPU 专家池计算（`expert_source.cpp:5278-5306`）。miss 的代价是 CPU 读专家权重的时间，这部分有一条条件相对完整的实测：34 GB 专家集放在 64 GB DDR5 的 6 核机器上，热页缓存（warm page cache）命中后，从第二个 token 起是 DRAM 读，实测 44.14 GB/s；首个 token 的 663.6 MB 走磁盘冷路径，注释要求两者分开报（`expert_source.hpp:690-694`）。头注释另给了一个成本模型：每 token 663.6 MB、约 40 GB/s、16.2 ms，token 总时长约 53 ms，串行残差链只隐藏 1.055/19.035 ms（`expert_cache.hpp:3-5`）；这个模型没有写模型、量化和提示词，只能当量级。两条合起来说明失败代价的形状：miss 越多，CPU 要读的字节越接近每 token 的专家字节数，而读取速度受内存带宽约束。

全局准入的失败有注释记录：256 slots 下命中 2.97%，槽位被前几层占满（`expert_cache.hpp:171-179`）。per-layer 修掉了这个饥饿，但引入了另一种：每层的配额是静态切分，某层热专家少于配额时，剩余槽位不能被其他层借用；另一层满了仍然返回 `kNotResident`，即使全表还有空位（`expert_cache.cpp:740-748`）。这是从代码推出的结论，源码没有对应的测量。

启动 profile 是第三个失败点。`--expert-profile` 在启动时按排名填槽，profile 的 pair 数达到 `slots()` 时缓存直接填满，之后未列入 profile 的专家全部走 CPU（`generate.cpp:7190-7210`）。关闭自适应时这个错误会固定整个 run；开启自适应时，周期轮才可能把它换掉。周期轮本身也有滞后：一个刚变热的缺失专家最坏要等 4 个解码轮次，短请求可能在整个生命周期里都等不到。

vLLM 的失败集中在链上。前缀查找从第 0 块逐块进行，第一块 miss 就 break，注释写明“A missing block implies every later block misses too”（`single_type_kv_cache_manager.py:800-807`）。后面的块可能还在缓存里，但这个请求用不到；对这条请求，缓存里那部分容量是沉默的。淘汰时机又落在分配路径：块在空闲队列里等到被 `get_new_blocks` 取走才清哈希（`block_pool.py:669-703, 732-752`），所以一个长期可复用的前缀块，只要队列位置靠前，就会在内存压力下先被交出去；哈希和队列位置都不包含“这段前缀以后还会不会被用”的信息。

两边都没有正确性问题，错误只表现为重算。判断替换策略有没有讨论价值，有一个便宜的判据：如果 fill-only 和 oracle 的命中率接近，说明 trace 从未超过槽位数，替换策略本身就不是瓶颈。这条判据适用于 Strata 的 `bench_eviction.py`，也适用于任何按容量切的缓存 trace。

## 适用边界：两种代价各自成立的条件

周期批处理适合“复用单位贵、路由分布慢漂移、请求流足够长”的场景；分配内惰性淘汰适合“复用单位便宜且精确、请求 churn 高、能接受保留窗口由压力决定”的场景。两边的代价不是对称的，不能只列优点。

Strata 的收益依赖路由统计的稳定性。计数每轮乘 0.7，半衰期约 1.9 轮；如果路由分布的变化比这个半衰期更快，周期轮看到的就是一份过期的排名。`adapt_min_gain = 1.5` 又要求候选在衰减后仍显著高于牺牲者，分布刚漂移时这一轮很可能不换——它宁可不动，也不愿为一个还不确定的趋势付出搬运成本。这个“不动”在稳定负载上是保守，在快速漂移的负载上就是滞后。短请求还会遇到另一个边界：一个刚变热的专家最坏要等 4 个解码轮次，如果请求本身只有两三个轮次，它整个生命周期都等不到替换。

周期轮还有一次批量搬运。源码注释记录的异步路径是“每 4 个窗口约 90 次交换、约 24 ms”（`generate.cpp:11510`），测量条件没有写全，只能当量级。如果这次搬运落在关键路径上，命中率涨了而 p99 不降，是完全可能的结果；判断收益要看端到端延迟，不能只看命中率。

vLLM 的收益依赖前缀的精确复用和内存压力。请求周转（churn）快、前缀短而重复时，惰性淘汰几乎不产生额外扫描，块在空闲队列里等待的时间就是它的保留窗口。代价是保留窗口不可控：一个长期可复用的前缀块，只要在队列里排到前面，就会在压力下来时先被交出去；哈希和队列位置都不包含“以后还会不会被用”的信息。前缀洞则会把一次 miss 放大成一段重算：第一块缺失后，后面的块即使还在缓存里，这条请求也用不到（`single_type_kv_cache_manager.py:800-807`）。

| 条件 | 周期批处理更合适 | 分配内惰性淘汰更合适 |
| --- | --- | --- |
| 复用单位 | 整体对象，加载或重算贵 | 固定块，按前缀精确复用 |
| 路由/前缀分布 | 稳定或慢漂移 | 请求周转快、前缀复用精确 |
| 延迟容忍 | 能接受一轮滞后和一次批量搬运 | 不能接受额外扫描 |
| 错误决策的代价 | 落 CPU 重算，按 miss 比例放大 | 前缀洞，沿链放大 |

两类系统都只影响性能，不影响输出正确性；真正要盯的是尾延迟和重算量，而不是命中率一个数。

## 结论：先问三个坐标，再问策略名

缓存策略的名字是最后一个问题。先问容量按什么单位切：Strata 切到 `(layer, expert)` 的完整 blob，vLLM 切到固定 token 块；再问决定在什么时刻做：Strata 在周期轮，vLLM 在分配路径；最后问做决定时手里有什么信息：Strata 有跨请求累计的衰减计数，vLLM 有精确前缀哈希和队列位置。三个坐标定了，LRU、LFU 只是其中一种填法。

Strata 用滞后换跨请求统计，vLLM 用无价值判断换零额外扫描。两者都合理，差别在于把决定放在哪里，以及错误决策的代价落在哪里。在争论策略名之前，先把容量单位、决策时点和可用信息写下来，再用一条真实 trace 做 fill-only 与 oracle 对照：如果两者接近，说明容量从未成为约束，讨论 LRU 还是 LFU 没有意义；如果差距明显，再按这三个坐标做设计取舍。

## 基线、证据分级与可复现路径

本文以静态源码核对为主，未在 GPU 环境独立复现 Strata 的缓存命中回放，也未对 vLLM 运行基准压测；vLLM 一侧仅分析代码机制，不引用性能数字。为避免把源码注释转述误读为独立实测，文中所有 Strata 数字按证据强度分为三档。

**源码基线**：Strata 锚定 [`46c152a1`](https://github.com/Niko1221/Strata/tree/46c152a1310f77cd2f0ce2c7cd213962df14fe83)（v0.2.7.1，2026-10-28）；vLLM 锚定 `15c1cc12`（2026-10-06），核心路径对应 [`block_pool.py`](https://github.com/vllm-project/vllm/blob/15c1cc12ac50c1fb36fd92978c14ad2e2f865055/vllm/v1/core/block_pool.py)、[`single_type_kv_cache_manager.py`](https://github.com/vllm-project/vllm/blob/15c1cc12ac50c1fb36fd92978c14ad2e2f865055/vllm/v1/core/single_type_kv_cache_manager.py) 与 [`kv_cache_manager.py`](https://github.com/vllm-project/vllm/blob/15c1cc12ac50c1fb36fd92978c14ad2e2f865055/vllm/v1/core/kv_cache_manager.py)。文中 `file:line` 均按上述提交逐条核对。

**A. 仓库内条件较完整的实测记录**

| 数字 | 位置 | 条件 | 能支撑什么 |
| --- | --- | --- | --- |
| 44.14 GB/s | `expert_source.hpp:690-694` | 6 核机器、64 GB DDR5、34 GB 专家集、热页缓存；测的是 DRAM 读 | CPU 池的 miss 成本受内存带宽约束 |
| 36.32 GB/s（5 worker）；33.7 GB/s（整池）；26.9 GB/s（host loop 内） | `include/strata/kernels/cpu/pool.hpp:147-148, 193-194` | 同一台 6 核机器；`host_works` 的 A/B | 池的并行度和 host 放置会改变有效带宽 |

这些是 CPU 池带宽，不是缓存命中率；它们支撑“miss 的代价形状”，不能拿来证明某个替换策略更好。

**B. 命令行帮助文本记录（有 flag 和槽位数，缺模型/量化/提示词/硬件）**

| 数字 | 位置 | 条件 |
| --- | --- | --- |
| 2.97%（1781/60000） | `generate.cpp:1096-1097`；`expert_cache.hpp:169-179` | `--expert-cache 256`，全局准入 |
| 21.4% / 70.4% | 同上 | 同一 routing 的离线评分；8 slots/层 = 384 slots，64 slots/层 = 3,072 slots，**不是 256 slots** |
| 54.4% hits；CPU drain 19.1→10.3 ms/token；端到端 −2.7 ms/token | `generate.cpp:1076-1080` | 4,096 slots + `--expert-cache-per-layer`；另一组 run，不能和 70.4% 画成一条曲线 |

这一档的证据强度高于注释转述，因为 flag、槽位数和 drain 变化绑在一起；但仍缺模型、量化、提示词与硬件记录。引用上述数字时需注意口径边界：54.4%（4,096 slots）与 70.4%（3,072 slots）来自不同实验配置，不能连成同一条容量曲线；21.4% 对应每层 8 slots（共 384 slots），而非 256 slots 全局配额。

**C. 源码注释转述（缺产出脚本或条件不全）**

| 数字 | 位置 | 缺什么 |
| --- | --- | --- |
| h=0.6447 [0.6110, 0.6750]；compulsory-miss 0.4864 | `expert_cache.hpp:11-13, 40-46` | 4,105 slots、ten-fold LOO；`tools/routing_kfold.py` 不在仓库 |
| 663.6 MB/token、~40 GB/s→16.2 ms、token ~53 ms、1.055/19.035 ms | `expert_cache.hpp:3-5` | 模型、量化、提示词、硬件 |
| ~24 ms / 每 4 个窗口 / ~90 swaps | `generate.cpp:11510` | 测量条件和是否在关键路径 |

**独立复现路径**（在具备 GPU 的机器上固定同一模型、量化与提示词）：

```bash
# 1. 记录一次典型 prompt 的路由顺序
strata generate --pack <model-pack> --tokens "<typical prompt>" --dump-routing trace.bin

# 2. 在 CPU 上回放，不需要 GPU
python3 tools/bench_eviction.py trace.bin --slots 4105 --per-layer
```

回放工具会打印 trace 文件名、lookup 数和 distinct-pair 数；引用命中率时应将这三个条件一并附上。若回放结果显示 fill-only 已接近 oracle，则说明当前 trace 并未受限于槽位容量，替换策略本身不是瓶颈。

---

> **站内延伸阅读**：关于 Strata 在 Windows 上的本地编译、分层推理与 64K 上下文实测，可看[《Strata 本地部署实践》]({{< relref "2026-10-22-strata-windows-tiered-inference.md" >}})；关于从侵入式 C++ 缓存淘汰算法到大模型分布式 KV Cache 的长线演进，可看[《从单机侵入式 LRU 到大模型分布式 KV 记忆池》]({{< relref "2026-11-18-intrusive-cpp-cache-and-llm-kvcache-evolution.md" >}})。
