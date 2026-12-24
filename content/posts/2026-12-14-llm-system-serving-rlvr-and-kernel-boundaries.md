---
title: "从 Mini-vLLM 到真实 Qwen3 GRPO 闭环：推理引擎、RLVR 融合与底层机制的三道物理边界"
slug: "llm-system-serving-rlvr-and-kernel-boundaries"
date: 2026-12-14T14:10:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
categories:
  - AI Infra
tags:
  - LLM Serving
  - vLLM
  - PagedAttention
  - Metal
  - Triton
  - GRPO
  - RLVR
  - Speculative Decoding
  - FlashAttention
  - RingAttention
  - Mamba
description: "基于 xlab/labs/llm-system 四层实验台，从两条反直觉真机实测切入，完整复盘迷你推理引擎（Paged KV、COW、动态投机解码、原生 Metal MSL/Triton PagedAttention、Sparse MoE）、零拷贝接入真实 Qwen3-0.6B GRPO 的 3.25× 提速与等预算准确率实测，以及 FlashAttention-2、Ring/Striped Attention 与 Selective SSM 的三组极小对拍实验，并与 vLLM、SGLang、veRL、EAGLE-3 及 Hybrid 架构深度对照。"
toc: true
math: true
---

相隔三周的两笔真机实测，让我重新看清了大模型基础设施里两个常被分开讨论的世界。

第一笔发生在 RTX 5070 Ti（WSL2）上。我在自己写的迷你推理引擎里，把一个 `0.6B` 草稿模型和一个 `4B` 目标模型塞进同一张 16 GB 显卡，跑通了投机解码（Speculative Decoding）。这套做法的思路是让小模型先连猜几步，再让大模型一次并行验收，保证输出分布无损。按教材公式，只要接受率够高、目标模型调用次数腰斩，生成就该明显变快。可实测一出来，虽然目标调用次数从 48 次压到了 22 次，端到端耗时却从 `2238 ms` 拉长到了 `4564 ms`，不快反慢，只有 `0.49×`。回头查时间花在哪，原因非常朴素：在 WSL2 Python Eager 模式下，CPU 把每一层细碎算子提交给 GPU 排队都有固定的宿主发核税（Launch Tax）。一个 24 层小模型单步就要交约 `45 ms`，连跑 4 步草稿光发核就花掉 `180 ms`，几乎和直接跑一次 4B 目标模型一样贵。

第二笔发生在 24 GB 统一内存的 Apple M4 Pro 上。我在前一篇[单机可验证推理实验台（`reasoning-lab`）](/2026/11/13/verifiable-reasoning-lab-sft-grpo-and-rlvr-evolution/)的基础上，拉起真实 `Qwen3-0.6B` 的 Countdown SFT 权重，跑了 90 秒 GRPO（组相对策略优化）。GRPO（Group Relative Policy Optimization）的做法是对同一道题采样一组候选答案，用程序判对错，再拿组内高分和低分的差距做策略更新。剖析耗时后发现，整个训练周期里有 `63.3%` 的墙钟时间（57 秒）全耗在串行采样（Rollout）上：每道题只敢采 `G = 4` 条候选，吞吐只有 `146.6 tok/s`。更无奈的是，高达 `60.9%` 的采样题目因为 4 条候选全对或全错（组内零方差死组），算不出相对优势，最后连一点梯度都没贡献就被扔掉了。

这两笔账指向同一个断层。推理引擎如果不接真实后训练负载，很容易停留在纸面机制对拍；而可验证奖励强化学习（RLVR）如果不借用现代推理引擎的页式显存、连续批处理和定制核函数，就只能在低并发采样里空转算力。顺着这两层再往下挖，最终又会碰到注意力显存墙、多卡因果负载倾斜和固定状态容量上限三道底层边界。

于是我把原先拆开维护的迷你推理引擎和可验证推理实验台合并重构为 [xlab/labs/llm-system](https://github.com/LiShuMing/xlab/tree/main/labs/llm-system)。整个仓库按“推理引擎（`engine/`）→ 后训练（`training/`）→ 零拷贝桥接（`bridge/`）→ 核心机制对拍（`mechanisms/`）”搭成四层实验台，用统一环境和单 `Makefile` 驱动（可打开[交互式四层架构图](/diagrams/ai-llm-system-architecture.html)查看模块边界和跨层数据流）。

![labs/llm-system 四层一体化架构](/images/diagrams/ai-llm-system-architecture.svg)

下面我按从引擎底座到 GRPO 闭环、再到物理边界的顺序，把这次动手实现、跨硬件真机数据和踩过的数值坑摊开讲清楚。最后也会拿它和工业界的 `vLLM`、`SGLang`、`veRL`、`EAGLE-3`、`DeepConf` 以及 `Hybrid SSM` 对照一遍。

---

## 一、从零搭一台双后端迷你推理引擎（`engine/`）：每一项优化的硬件前提

学大模型推理时，很多人习惯把 PagedAttention、Chunked Prefill、Prefix Cache、Speculative Decoding 背成一张“默认全开清单”。可只要把同一份代码同时放到 RTX 5070 Ti（WSL2 CUDA）和 Apple M4 Pro（原生 Metal / MPS）上交叉跑基准，很快就能看到另一面。脱离发核延迟、内存拓扑和并发规模去谈优化，经常会得出完全相反的结论。

为了在 Mac 上也能像在 CUDA 上一样写原生核函数、测真实内存墙，我先抽了一层很薄的跨后端封装（`device.py`）。它在保留 `torch.cuda.CUDAGraph` 与 `Triton` 路径的同时，把 Apple Silicon 的原生 `MPS` 和 `torch.mps.compile_shader`（Metal Shading Language, MSL）也做成了一等公民。下面几节就是这套 `engine/` 在两套硬件上的核心对照和 Phase 3 演进实测。

### 1.1 KV Cache 演进：从 `torch.cat` 拷贝，到页式池化与真尾块 COW

最朴素的解码写法，每吐一个新 token 就对所有层做一次 `torch.cat([past_k, k_new], dim=2)`。序列一长，这种写法会触发 \(O(L^2)\) 级别的显存反复申请和整段搬运。第一步改造是 `StaticKVCache`：提前按最大长度分配好 `[B, KVH, max_len, D]` 定长缓冲，每步只往空位原地写入。

但对照实测马上给了我第一条反直觉经验。在短上下文（Prompt=256, Gen=128）的 `0.6B BF16` 模型上，RTX 5070 Ti WSL2 跑 `StaticKVCache` 的中位单步解码延迟（ITL）是 `45.78 ms`。换到没有虚拟化转发开销的 Apple M4 Pro 原生 Metal 上，同样模型一步只要 `6.94 ms`（`139.8 tok/s`，快了 `6.6×`）。`StaticKVCache` 真正的价值并不在短序列上省几微秒拷贝，而在于显存地址固定不变——这是 `CUDA Graph` 捕获和静态调度图能够成立的前提。

不过定长预分配很快会撞上内部碎片。假设总 KV 预算是 `8,192` 个 token，单请求最大长度 `max_len = 1024`。`StaticKVCache` 只能按最坏长度硬切给 8 条并发请求，实际平均长度只有一百多 token，显存浪费率高达 `89.0%`。换成按固定页大小 `block_size = 16` 借还物理页的 `PagedKVCache` 和引用计数管理器（`BlockManager`）后，同一份显存预算下的并发数直接升到 38 条（`4.75×`），内部碎片压到了 `1.74%`。

到了 RLVR 组采样（比如 Pass@k 或 GRPO，同一道题并发分叉出 \(n\) 条轨迹），光靠只读共享前缀还不够。举个例子：假设 prompt 长 56 个 token，不是 `block_size = 16` 的整数倍。最后一块物理页里就只填了 8 个 prompt token，剩下 8 个空槽会被 \(n\) 条子轨迹用来各自写第 1 个生成 token。如果不做写入隔离，所有子轨迹会互相写花同一块物理页。

所以我在 `paged_kv.py` 里补齐了**非整块尾部的真写时复制（Copy-on-Write, COW）**。`fork_sequence` 分叉时不拷贝任何张量，只复制逻辑页表并给所有块加引用计数。直到某条轨迹真正要写入 `refcount > 1` 的未满尾块时，`allocate_slots_with_cow` 才动态申请新物理块，跨层拷走原内容，再把旧块引用计数减 1。同时，调度准入函数 `blocks_needed_for_append` 会提前给共享尾块多留 `+1` 块预算，防止写到一半无块可分造成死锁。在 `8 prompts × n=16`（128 路轨迹，Prompt=256, Gen=64）的 GRPO 组采样负载下，`SequenceGroup` 共享 Prefill 加 COW Fork 把 Prefill 计算量严格压低 `16.0×`（`32,768 → 2,048` tokens）。峰值 KV 块也从 `320` 降到 `80`（`-75.0%`），端到端提速 `1.27×`。

### 1.2 调度与前缀缓存：Chunked Prefill 的翻盘、LFU 抗污染与 SJF 治长尾

连续批处理（Continuous Batching）把请求拆成了 token 级迭代，请求进出不用等整批结束。可真把长短不一、重复度不同的混合负载放进去，立刻会冒出三类很具体的调度矛盾。

第一类矛盾是**长 Prefill 卡住在线 Decode**，这也是 Chunked Prefill 的硬件分水岭。把 6 条 Decode 请求和 2 条 384-token Prefill 混跑时，不分块（`budget=2048`）会让长 Prefill 一口占满整步，把 Decode 的 P99 ITL 拖高。可切成 `budget=64` 小块后，两块硬件给出了相反的结果。在发核税很高的 WSL2 上，切碎反而多交了好几次发核费，P99 ITL 从 `181.2 ms` 涨到了 `208.9 ms`。而在发核很轻的 Apple M4 Pro 原生 Metal 上，完全相同的 `budget=64` 把 Decode P99 ITL 从 `113.18 ms` 压到了 `44.09 ms`（`-61.0%`）。这个跨硬件对照把 Chunked Prefill 生效的充要条件讲得很清楚：单步调度和发核成本必须远小于被切开的 Prefill 计算时间。

第二类矛盾是**共享系统提示词被一次性扫描冲出缓存**。我把完成 `is_prefill_done` 的完整物理块挂进按块哈希索引的前缀树（`RadixPrefixCache`），并守住两条不变量：活跃序列额外持有一份引用计数（pin 住不可淘汰），只有 `refcount == 1` 的叶子节点才允许淘汰。当热点系统提示词穿插大量一次性长扫描请求时，纯 LRU 很容易把热点踢出去，命中率掉到 `58.1%`（29 次淘汰）。换成频率感知的 LFU 后，热点前缀被稳稳保住，命中率回到 `68.6%`（淘汰降到 18 次），热点请求的 TTFT 从 `38.34 ms` 砍到 `18.27 ms`（`2.10×`）。

第三类矛盾是**长短 CoT 混跑时的队头阻塞**。推理模型上线后很常见的一幕，是几条 4096-token 的深度思考链把十几条短问答堵在队列后面。我在 `scheduler.py` 里加上了可插拔调度策略，在 16 短加 6 长的混合负载下对比了 FIFO、SJF 和 Decode-Priority。最短作业优先（SJF）把短请求的 P50 TTFT 从 `923.6 ms` 压到 `335.9 ms`（`-63.6%`），P99 TTFT 从 `1824.8 ms` 压到 `616.1 ms`（`-66.2%`），平均端到端延迟降了 `44.7%`。当然天下没有免费午餐：长 CoT 尾段被往后挪了，整批墙钟时间拉长了 `17.5%`，交互尾延迟和批总吞吐之间的取舍一目了然。

顺便也测了抢占恢复时 Recompute 和 CPU Swap 的硬件差异。在走 PCIe 总线的独立显卡（RTX 5070 Ti）上，把 KV 页拷到主机内存再拷回要花 `103 ms`。而在 Apple Silicon 统一内存上，Swap-out/in 总耗时只有 `53.9 ms`，几乎省去一半。结果 Swap（`1285.6 ms`）和 Recompute（`1281.8 ms`）打成了平手。

### 1.3 投机解码破局：4 层浅草稿 + 熵感知动态 \(\gamma\) 跑出 `2.80×`

回到开头那笔 `0.49×` 的投机解码负加速，背后的时间不等式其实很简单：

$$\gamma T_{\text{draft}} + T_{\text{verify}}(\gamma + 1) < (1 + \mathbb{E}[\text{accept}]) \cdot T_{\text{target}}$$

左半边是连猜 \(\gamma\) 步草稿加上大模型并行验收一次的成本，右半边是靠这些被接受的 token 原本需要单独跑目标模型的成本。想要不等式真正成立，必须同时从草稿开销和步长控制两边动手。

首先要把 \(T_{\text{draft}}\) 压薄（M3.3）。之前拿 24 层的 `0.6B` 当草稿，层数和目标一样深，发核次数根本没省下来。改用 4 层极浅草稿（`QWEN_SHALLOW_DRAFT_CONFIG`，仅 `104 MB`）去配 24 层 `4B` 目标模型（`3170 MB`），单步草稿开销立刻轻了一大截。

其次要省掉满接受时的多余发核，并让步长 \(\gamma\) 随模型把握程度自动伸缩（M3.1）。旧实现在一轮草稿全部通过后，会额外单独跑一次 `draft` 把最后一个草稿 token 补进 KV 再开下一轮；我把它们合并成长度为 2 的 `draft_pending_tokens = [draft_tokens[-1], bonus_token]` 塞进下一轮首步，省掉一整次发核。与此同时，草稿每猜一步都顺手算一下词表分布的香农熵 \(H(p)\)：熵高说明模型自己都拿不准下一个词，一旦 \(H > 0.672\) 就立刻停手让大模型来；熵很低（\(H < 0.1\)）说明处在确定性推理段，步长就自动从 \(\gamma=4\) 拉到 `max_gamma = 8`。

写这组对拍时，我还撞上一个很有意思的 16-bit 数值坑。最初我用 `bfloat16` 跑随机初始化的 4B 合成权重对拍，接受率莫名其妙掉到了 `11.1%`，第 21 个 token 就和目标基准分叉了。一步步追张量才看明白：随机权重经过 24 层后，词表 top-1 和 top-2 的 logit 间隔局部只有 `~0.015`，而 `bfloat16` 只有 7-bit 尾数（`eps ≈ 0.0078`）。单步解码 `T=1` 走的是矩阵乘向量（GEMV），投机验证 `T=5` 走的是矩阵乘矩阵（GEMM），两条算子路径在 24 层累加后会产生 `0.03–0.05` 的舍入差，刚好把贪婪 `argmax` 翻了过去。换成同样占 2 字节带宽、但有 10-bit 尾数精度的 `float16` 后，所有组都实现了 100% 逐 token 精确对拍（`parity_ok = True`），真实收益这才露出来：

| 投机解码方案（4B Target `3170 MB`，FP16，M4 Pro MPS） | 墙钟耗时 | 吞吐 | 接受率 | 平均 \(\gamma\) | Target 调用 | Draft 调用 | 加速比 | 对拍 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Target-Only（4B，64 tokens） | `1220.6 ms` | `52.4 tok/s` | — | — | `64` | `0` | `1.00×` | 基准 |
| 24L `0.6B` Draft · 75% 对齐（48 tokens 组） | `669.4 ms` | `71.7 tok/s` | `72.9%` | `4.00` | `13` | `49` | `1.38×` | `PASS` |
| 4L 浅草稿（`104 MB`）· 75% 对齐（48 tokens 组） | `377.0 ms` | `127.3 tok/s` | `72.9%` | `4.00` | `13` | `49` | **`2.41×`** | `PASS` |
| 4L 浅草稿 · 80/20 CoT 固定 \(\gamma=4\)（64 tokens） | `581.8 ms` | `110.0 tok/s` | `59.2%` | `4.00` | `20` | `77` | `2.10×` | `PASS` |
| **4L 浅草稿 · 80/20 CoT 动态 \(\gamma \in [1, 8]\)** | **`435.7 ms`** | **`146.9 tok/s`** | **`87.9%`** | **`4.46`** | **`14`** | **`59`** | **`2.80×`** | **`PASS`** |
| 4L 浅草稿 · 0% 接受固定 \(\gamma=4\) | `2221.2 ms` | `28.8 tok/s` | `0.0%` | `3.90` | `64` | `247` | `0.55×` | `PASS` |
| **4L 浅草稿 · 0% 接受动态 \(\gamma \in [1, 8]\)** | **`1425.9 ms`** | **`44.9 tok/s`** | `0.0%` | **`1.00`** | `64` | **`64`（`-74.1%`）** | **`0.86×`** | **`PASS`** |

数据很直观：4 层浅草稿比 24 层 Draft 快了 `1.75×`。再叠上熵感知动态 \(\gamma\) 后，在 80% 低熵推理段加 20% 高熵分支段上，端到端加速冲到了 `2.80×`（4B 目标调用从 64 次降到 14 次）。就算掉进最坏的 0% 接受场景，第一步高熵就会触发熔断，直接省掉 `74.1%` 的无效草稿调用。

### 1.4 零拷贝原生 Metal MSL / Triton PagedAttention 与 Sparse MoE 带宽墙

Paged KV 把显存碎片压平了，但解码算子如果不跟着改，新瓶颈会马上出现。朴素写法是每步解码先用 Python 循环把每条序列散落的物理页 `gather` 拼回连续张量，再调 `F.scaled_dot_product_attention`。Batch 一大，逐序列搬运和串行发核会把分页省出来的优势吃得一干二净。

我在 `paged_attention.py` 里写了一个单文件双后端的 **Online-Softmax PagedAttention Decode Kernel**。CUDA 路径走 `Triton`，Apple Silicon 则靠 `torch.mps.compile_shader` 在 Python 里即时编译原生 Metal Shading Language（MSL）。内核把整个 Batch 的 `(B × H)` 个查询头映射为并发 Threadgroup，每个线程组按 `block_tables[seq_id, logical_blk]` 直接跳读物理页池。分组查询注意力（GQA）映射、Online Softmax 归约和 \(V\) 加权求和都在片上寄存器与 Threadgroup 共享内存里完成，全程零临时张量分配，也没有任何 gather 拷贝。

在 Apple M4 Pro（0.6B BF16，`ctx = 256`）上实测的结果，把 GPU 并行的脾气照得很清楚：

| Batch 大小 | Gather + SDPA 单层 | **Metal MSL 单层** | 单层加速 | 数值最大误差 | 24 层 Gather+SDPA | **24 层 Metal MSL** | **24 层整步加速** |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `B = 1` | `0.201 ms` | `0.550 ms` | `0.37×` | `0.0e+00` | `10.62 ms` | `21.80 ms` | `0.49×` |
| `B = 8` | `1.695 ms` | **`0.504 ms`** | **`3.36×`** | `0.0e+00` | `44.60 ms` | **`23.56 ms`** | **`1.89×`** |
| `B = 16` | `3.200 ms` | **`0.510 ms`** | **`6.27×`** | `2.0e-06` | `77.48 ms` | **`26.03 ms`** | **`2.98×`** |

看 `Metal MSL` 这一列就明白了。因为 `(B × H)` 个线程组是同时铺在 GPU 上并行跑的，从 `B=1` 涨到 `B=16`，单层耗时几乎纹丝不动，一直稳在 `0.51 ms` 左右。而逐序列 Gather+SDPA 随着 Batch 线性膨胀了 16 倍（`0.20 → 3.20 ms`），到了 `B=16` 就拉出了单层 `6.27×`、24 层完整解码步 `2.98×` 的差距。

在同一个 `model.py` 里，我还接了一个 `8 Experts Top-2` 的稀疏混合专家层（Sparse MoE FFN，`656 MB` BF16），用来观察路由分布和显存带宽墙。在均衡路由（`uniform`）下，Batch 从 1 扩到 64，单步延迟只涨了 `1.87×`（`18.25 → 34.05 ms`），吞吐却拉升了 `34.3×`（`54.8 → 1879.8 tok/s`）。原因在于从 `B=4` 开始，8 个专家权重就已经 100% 全被搬过一遍显存带宽，只有继续拉大 Batch 才能把权重搬运摊薄。相比之下，热点倾斜路由（`skewed`）始终只用到 `25%` 的专家，单卡 `B=64` 吞吐虽然冲到了 `3007.6 tok/s`，可一旦放到多卡专家并行（EP）集群里，就会很快酿成跨卡热点失衡。

把上面几组数字收拢回一条 Roofline 物理账会更透彻。对一块体积为 \(W\) 字节的 16-bit 权重矩阵（2 字节/参数），每处理 \(B\) 个解码 Token 大约要做 \(2 \cdot B \cdot (W / 2) = B \cdot W\) 次浮点运算，同时必须从显存完整读一遍 \(W\) 字节权重，所以解码步的算术强度近似是 \(\text{AI} \approx B\text{ FLOPs/Byte}\)。在 `B = 1` 时，不管是 Apple M4 Pro 的统一内存带宽还是 RTX 5070 Ti 的 GDDR7 带宽，矩阵计算单元都远远吃不饱。PagedAttention 核函数、Continuous Batching 和 MoE 扩批其实都在做同一件事。它们把更多并发 Token 压进同一次权重与 KV 搬运窗口里，把有效算术强度抬上去。

---

## 二、打破 Serving 与 RLVR 的围墙（`bridge/`）：真实 `Qwen3-0.6B` GRPO 闭环实测

引擎单测全绿之后，真正要验证的问题才开始：把它接进 `training/` 的真实 `Qwen3-0.6B (+ LoRA)` GRPO 训练循环里，到底能提速多少？不同内核会不会惹出 Train-Infer 数值漂移？提速之后，同等时间里能不能真的换来更高的答题准确率？

先看 `training/` 原生 `generate_batch` 在做什么。它每次只处理一道题，先把 `batch=1` 的 prompt KV 用 `.expand(group_size, ...).contiguous()` 硬拷 \(G\) 份，再在 28 层里每步做 `torch.cat`。它既不能跨题做 Continuous Batching，也没法复用跨题公共前缀，更没有原生 PagedAttention 核函数。

为了不动训练主逻辑就能无缝替换采样层，我在 `bridge/` 里写了两个很薄的组件：

1. **`Qwen3PagedAdapter`（`qwen3_adapter.py`）**：直接包住内存里活体的 `reasoning_lab.model.Qwen3` 实例，零权重拷贝。前向时直接复用它内部的 `q_norm / k_norm`、真实 `head_dim = 128`（注意 Qwen3-0.6B 的 `16 × 128 = 2048 != hidden_size = 1024`）、精确 RoPE 旋转以及 FP32 `LoRALinear` 旁路。只要 `optimizer.step()` 原地更新了 LoRA 的 `A/B` 矩阵，下一轮 Rollout 立刻读到新权重。同时我给 `forward_paged` 补上了 `last_token_indices` 切片，避免 Prefill 时把整段 prompt 都投影成 `[seq_len, 151936]` 的超大词表张量。
2. **`PagedRolloutEngine`（`grpo_rollout.py`）**：把多道题乘以 `group_size` 打包进同一个 `ContinuousBatchingEngine`。它用 Prefix-Aware Priming（先让首题跑完 Prefill 写进 `RadixPrefixCache`，再放行同批其余题目）、共享 Prefill 加真尾块 COW Fork 和 EOS 实时释放 KV，对外保持与 `training/` 完全一致的 `Sample(token_ids, log_probs, finish_reason, token_seconds)` 输出接口。每次 `optimizer.step()` 之后，它都会强制调用 `invalidate_prefix_cache()` 清掉旧权重留下的过期前缀 KV（完整数据流见[交互式 GRPO Rollout 闭环视图](/diagrams/ai-llm-system-grpo-rollout-flow.html)）。

![单步 GRPO Paged Rollout 与 Train-Infer 一致性闭环](/images/diagrams/ai-llm-system-grpo-rollout-flow.svg)

### 2.1 真实 `Qwen3-0.6B` 64 路 Rollout：端到端 `3.25×` 提速与一个 `block_size` 细节

先在本地真实 `Qwen3-0.6B`（28 层，`H=16, KVH=8, D=128, vocab=151,936`，BF16）上跑了 8 道真实 Countdown 题乘以 `group_size=8`（共 64 条轨迹，`max_new_tokens=32`, `temperature=0.7`）：

| 实现路径（真实 `Qwen3-0.6B` BF16，Apple M4 Pro） | 总耗时 | 生成吞吐 | 生成总 Token（EOS 结束数） | 并发 64 路峰值 KV 槽位 |
| --- | --- | --- | --- | --- |
| `training` 原生 `generate_batch`（逐题 `expand` + `torch.cat`） | `7,933.8 ms` | `184.9 tok/s` | `1,467`（`34`） | 逐题串行（若并发需 `5,824` 槽） |
| **`bridge` `PagedRolloutEngine`（Continuous Batching + COW + Metal MSL）** | **`2,439.1 ms`** | **`601.0 tok/s`** | `1,466`（`34`） | **`134` 块（`2,144` 槽，省 `63.2%`）** |
| **提升对比** | **`3.25×` 加速** | **`3.25×` 吞吐** | 分布高度一致 | 56 次尾块真 COW，零 `torch.cat` |

跑这组数据时我还意外抓到一个很贴近生产的细节：跨题 `RadixPrefixCache` 的命中率居然是 `0%`。翻开 prompt 一看马上懂了——Countdown 的模板在第 12 个 token 左右就塞进了每道题不同的数字列表，早于第一个 `block_size = 16` 的物理页边界，导致第 0 块哈希就对不上。这其实很直接地提醒了提示词工程和推理引擎的耦合：想吃到跨题前缀缓存，要么把固定的系统指令和 Few-shot 放最前面凑满整块，要么在短模板场景下把 `block_size` 调小。

### 2.2 等时间预算（90s）真实 GRPO 三臂对照：速度怎么真正变成准确率？

把 `rollout_backend="paged"` 和 `rollout_prompt_batch_size` 接进 `training.py` 后，真正检验闭环价值的实验开始了。我从同一个 Countdown SFT 检查点（`dev-40 Pass@1 = 56.9%`, `Pass@4 = 65.0%`）出发，在 Apple M4 Pro BF16 上给三个实验臂各批 90 秒严格墙钟预算。三组全部开启 `accumulation = 4`、`skip_zero_variance = True` 和 Dr. GRPO `loss_norm = "max_tokens"`，完整记下步数、跳过率、Train-Infer 数值漂移和训后验证集准确率：

| 实验臂（90s 等时间预算，Countdown SFT 热启动） | Rollout 吞吐 | Rollout 占总时间 | 完成步数 | 零方差跳过率 | BF16 `gap_mean / max` | 训后 `Pass@1` | 训后 `Pass@4` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SFT 基线 | — | — | `0` | — | — | `56.9%` | `65.0%` |
| `naive_g4` (`G=4, B_p=1`) | `146.6 tok/s` | `63.3%` (`57.0s`) | `23` | `60.9%` (`143/235`) | `0.0097 / 0.473` | `58.8%` | `70.0%` |
| `paged_g4_b4` (`G=4, B_p=4`) | **`207.8 tok/s` (`1.42×`)** | `53.9%` (`48.5s`) | **`29` (`+26.1%`)** | `59.0%` (`167/283`) | `0.0103 / 0.675` | `56.9%` | `70.0%` |
| **`paged_g12_b4` (`G=12, B_p=4`)** | **`372.3 tok/s` (`2.54×`)** | **`32.5%` (`29.3s`)** | `16`（单步 `3×` 样本） | **`39.0%`（`-21.9pp`）** | **`0.0105 / 0.464`** | **`60.0%`（`+3.1pp`）** | **`70.0%`** |

这张表里有三条非常扎实的信号。

第一条是**瓶颈反转**。在 `naive_g4` 里，Rollout 吃掉了 `63.3%` 的墙钟时间。切到 48 路并发的 `paged_g12_b4` 后，Rollout 吞吐提速 `2.54×`，时间占比降到 `32.5%`，系统瓶颈成功从采样推回了反向传播。

第二条是**把速度红利换成大组探索，比单纯多跑小步有效得多**。停留在 `G=4` 时，哪怕 `paged_g4_b4` 在 90 秒里多跑了 `26.1%` 步数，还是有将近六成题目因为全对或全错被跳过。可一旦把省下的采样预算投进 `group_size = 12`，难题至少采出一条正解的概率明显提高，零方差死组跳过率从 `60.9%` 降到 `39.0%`（`-21.9pp`）。组内优势估计更稳，最后跑出了全场最高的 `Pass@1 = 60.0%`（比 SFT 高 `+3.1pp`，`Pass@4 = 70.0%`）。

第三条则是必须正视的 **BF16 Train-Infer Mismatch（训练-推理数值漂移）**。最初我把 `max_logprob_gap` 门禁卡在 `0.5`，结果 `paged_g4_b4` 跑到第 19 步，因为单个罕见尾词冒出 `gap_max = 0.675` 触发了熔断。把三臂的漂移摊开一比，挺有意思：连原生 PyTorch 的 `naive_g4` 自己在 BF16 下也撞出了 `gap_max = 0.473`（`gap_mean = 0.0097`）。接上自定义 Metal MSL PagedAttention 内核后，`paged` 组的均值漂移几乎完全重合（`0.0103–0.0105`，额外均值差 `< 0.001`）。而在 FP32 单测里，两者的 `gap` 与 `ratio_drift` 都严格为 `0.0`。这说明低精度异构前向（Decode 核函数 vs Training SDPA）总会在低概率尾词上蹦出偶发尖峰。工程上既不能指望用单点最大值一刀切卡死，也不能盲信零漂移，合理的做法是用均值监控配截断重要性采样（TIS）或关键路径 FP32 兜底。

![labs/llm-system 真机定量实测：Metal MSL 并行扩展与 90s 等预算 GRPO 瓶颈反转](/images/diagrams/ai-llm-system-empirical-benchmarks.svg)

### 2.3 生成期置信度早停的真实帕累托前沿（Phase A4）

前面的引擎优化全是无损加速，而 M3.2 的生成期低置信度早停，属于“算法乘以系统”的有损剪枝。思路很朴素：如果一条采样轨迹连续几步都极其不自信（滑动窗口里 top-5 均值对数概率持续偏低），干脆提前中止它，把算力和 KV 省给更有希望的分支。我在 40 道真实 Countdown 开发题乘以 `n = 8`（320 条轨迹）上，用滑动窗口 `window = 8` 扫了四档校准后的阈值：

| 策略（40 题 × `n=8`，`window=8`） | 阈值 | 剪枝占比 | 总耗时 | 峰值 KV 块 | `Pass@1` | `Pass@8` | **`Maj@8`（多数投票）** |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `baseline_no_abort` | — | `0.0%` | `4,468.9 ms` | `191` | `53.4%` | `87.5%` | `50.0%` |
| `prune_p25` | `-10.478` | `9.1%` | `4,036.2 ms` (`-9.7%`) | `183` (`-4.2%`) | `52.2%` | `80.0%` | `50.0%` |
| `prune_p50` | `-10.021` | `22.2%` | `3,968.3 ms` (`-11.2%`) | `181` (`-5.2%`) | `51.9%` | `77.5%` | `50.0%` |
| **`prune_p75`** | `-9.623` | `33.1%` | **`3,884.0 ms` (`-13.1%`)** | **`176` (`-7.9%`)** | `51.9%` | `77.5%` | **`55.0%`（`+5.0pp`）** |

这组权衡非常诚实。剪掉 `33.1%` 的低置信度轨迹后，墙钟时间降了 `13.1%`，峰值 KV 块降了 `7.9%`。它还顺带清掉了投票池里的噪声分支，让无判题器时的多数投票 `Maj@8` 从 `50.0%` 升到了 `55.0%`（`+5.0pp`）。可代价同样明摆着：它也会误杀一些“开头犹豫、后面算对”的解法，把带外部验证器的 `Pass@8` 从 `87.5%` 拉低到了 `77.5%`。另外 Countdown 算式本身很短（平均约 10 token），早停省下的 token 比例只有 `5.8%`。这远不如在几百 token 的长 CoT 上划算——M3.2 合成长链实测可以省下 `33.3%` token 和 `28.6%` 峰值 KV。

---

## 三、往底层再追一步（`mechanisms/`）：三组 30–60 行的核心机制对拍

把单机 Serving 和 RLVR 闭环接通后，我心里还留着三个绕不开的底层问题：Prefill 阶段长序列的 \(O(N^2)\) 注意力矩阵是怎么从显存里省掉的？上下文长到单卡装不下、切到多卡序列并行时，为什么因果掩码会让一半 GPU 闲着？折腾了这么久 KV Cache，能不能干脆用 Mamba 这类状态空间模型把 KV Cache 去掉？

我在 `labs/llm-system/mechanisms/` 里写了三组 30–60 行的最小代码，把这三个问题都做成可精确对拍的真机实验。

### 3.1 FlashAttention-2 Forward：把算术强度从 `7.9` 推到 `2,048 FLOPs/Byte`

前面在 `engine/` 里手写的是 Decode 阶段的 1D PagedAttention（\(Q\) 只有 1 个 token，只需要切 \(K/V\)）。到了 Prefill 阶段，\(Q\) 和 \(K/V\) 都很长，朴素算一遍 \(Q K^T\) 会在显存里落出一张巨大的 \(O(N^2)\) 矩阵。FlashAttention-2 的解法是 **2D 分块（同时切 \(Q\) 和 \(K/V\)）加上因果块提前跳过**：每次只把一小块搬进 GPU 片上 SRAM 算完，绝不把整张注意力分数矩阵写回 HBM。

我在 `flash_attention.py` 里先用 30 行纯 PyTorch 显式维护每一块查询的局部最大值 \(m_i\)、归一化分母 \(l_i\) 和输出累加器 \(O_i\)：

$$m_{\text{new}} = \max(m_i, m_{\text{blk}}), \quad \alpha = \exp(m_i - m_{\text{new}}), \quad P_{\text{blk}} = \exp(S_{\text{blk}} - m_{\text{new}})$$

$$l_i \leftarrow \alpha l_i + \sum P_{\text{blk}}, \quad O_i \leftarrow \alpha O_i + P_{\text{blk}} V_{\text{blk}}$$

接着把它翻译成 60 行原生 Metal MSL（把 `K_blk / V_blk` 协作加载进 Apple GPU 32 KB 的 `threadgroup` 片上 SRAM）和 60 行 Triton Forward 核函数。以 PyTorch `_sdpa` 为真值，在非块对齐的 `N = 147` 上跑通了 FP32 `< 1e-5`、BF16 `< 1e-3` 的对拍。在 Apple M4 Pro（\(B=1, H=8, D=64\), Causal BF16）上扫描序列长度 \(N = 512 \sim 8192\)：

| 序列长度 \(N\) | 标准 \(O(N^2)\) 额外矩阵 | 标准 HBM 流量 | **Flash HBM 流量** | **HBM 压缩比** | 标准算术强度 | **Flash 算术强度** | 标量 MSL / 原生 SDPA |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `512` | `16 MB` | `34 MB` | `2 MB` | `17×` | `7.53` | `128 FLOPs/B` | `6.41 / 0.12 ms` |
| `2048` | `256 MB` | `520 MB` | `8 MB` | `65×` | `7.88` | `512 FLOPs/B` | `40.28 / 0.80 ms` |
| `4096` | `1,024 MB` | `2,064 MB` | `16 MB` | **`129×`** | `7.94` | **`1,024 FLOPs/B`** | `149.75 / 3.01 ms` |
| `8192` | `4,096 MB` | `8,224 MB` | **`32 MB`** | **`257×`** | `7.97` | **`2,048 FLOPs/B`** | `599.59 / 11.37 ms` |

这张表把 FlashAttention 跑得快的原因拆成了很清楚的两半。第一半是算法上的 IO 感知：标准注意力的算术强度一直锁在 `~7.9 FLOPs/Byte`，牢牢卡在 HBM 带宽屋檐下；2D 分块在 `N=8192` 上把 HBM 流量压低了 `257×`，把算术强度拉进了计算受限区。第二半藏在最后一列。我手写的 60 行标量 Metal MSL 核虽然已经省掉了 4 GB 的 \(O(N^2)\) 显存分配，耗时（`599.6 ms`）却依然远慢于 Apple 原生 SDPA（`11.37 ms`）。原因正是后者调用了硬件矩阵乘单元（Apple GPU 的 `simdgroup_matrix`，对应 NVIDIA 的 Tensor Core `mma.sync`）。IO 感知负责“搬得少”，Matrix Core 负责“算得快”，缺哪一半都不行。

### 3.2 单机 40 行 RingAttention vs Striped Attention：把 `6.95×` 负载倾斜压到 `1.01×`

看懂了 Online Softmax 的分块归约，多卡超长上下文并行（Context Parallelism）就不再神秘。RingAttention 其实就是把 FlashAttention 的内层 \(K/V\) 循环拆到了 \(P\) 张卡上。每张卡守着分给自己的 \(Q_i\)，一边更新局部的 \((O_i, m_i, l_i)\)，一边把手里这一块 \((K_j, V_j)\) 沿着环形拓扑传给 `(rank + 1) % P`。

我在 `ring_attention.py` 里用 40 行纯 Python 单机模拟了 \(P = 4\) 张卡、序列长度 `N = 512` 的 Causal Attention：

| 切分策略（\(P=4, N=512\), Causal） | 相对全量 SDPA 最大误差 | 各卡有效计算对数（Rank 0 → 3） | 各卡活跃通信步数 | **负载不均衡比（max/min）** |
| --- | --- | --- | --- | --- |
| 连续切分（Contiguous Ring） | `5.0e-7` | `[8256, 24640, 41024, 57408]` | `[1, 2, 3, 4]` | **`6.953×`** |
| **交错条纹切分（Striped Attention）** | **`6.0e-7`** | **`[32640, 32768, 32896, 33024]`** | **`[4, 4, 4, 4]`** | **`1.012×`** |

扫一眼有效计算对数就明白为什么连续切分会失衡了。按连续切片分给 4 张卡时，Rank 0 拿到的是序列最开头那段 token。受因果掩码限制，它只能看自己那一块小三角，算完第 1 步后后面 3 步全在干等；而 Rank 3 要看前面全部历史，工作量接近 Rank 0 的 7 倍。换成 Striped Attention，让每张卡 Rank \(r\) 改拿交错下标 \(\{r, r+P, r+2P, \dots\}\)，环形通信代码一行不用动。输出和全量注意力依然保持 `6e-7` 精确一致，四张卡的计算负载比却从 `6.953×` 压平到了 `1.012×`。

### 3.3 40 行 Selective SSM（Mamba）与“大海捞针”的容量边界

最后一组实验（`selective_ssm.py`）瞄准那个最诱人的念头：既然 KV Cache 随长度线性膨胀，用 Mamba 的选择性状态空间模型（Selective SSM）把它换成一个定长隐状态行不行？

我写了约 40 行输入依赖离散化的 S6 递推：\(A = -\exp(a_{\log}) < 0\)，\(\Delta_t = \text{softplus}(x_t W_\Delta)\)，\(\bar{A}_t = \exp(\Delta_t A)\)，\(\bar{B}_t = \Delta_t B_t\)。每来一个新 token，模型只原地更新固定形状 `[B, D, N]` 的隐状态 \(h_t = \bar{A}_t h_{t-1} + \bar{B}_t x_t\)，并输出 \(y_t = \sum_n h_{t,n} C_{t,n} + D x_t\)。核对完单步流式 `.step()` 与全序列扫描误差 `< 1e-5` 之后，跑出了两张很有说服力的对照表。

第一张表展示的是 SSM 最直观的甜头（\(D=1024, N=16\)，M4 Pro MPS）：

| 上下文长度 \(L\) | 单层 BF16 KV Cache | 单层 FP32 SSM 状态 | 显存倍差（KV / SSM） | Attention 单步耗时 | SSM 单步耗时 |
| --- | --- | --- | --- | --- | --- |
| `256` | `512 KB` | `64 KB` | `8×` | `0.019 ms` | `0.099 ms` |
| `1,024` | `2,048 KB` | `64 KB` | `32×` | `0.027 ms` | `0.107 ms` |
| `4,096` | `8,192 KB` | `64 KB` | `128×` | `0.074 ms` | `0.119 ms` |
| **`16,384`** | **`32,768 KB`** | **`64 KB`** | **`512×`** | **`0.360 ms`** | **`0.096 ms`（快 `3.75×`）** |

上下文拉到 `16,384` 时，KV Cache 已经胀到 SSM 恒定状态的 `512×`。Attention 单步延迟也跟着涨了 19 倍，被稳在 `~0.1 ms` 的 SSM 反超了 `3.75×`。

第二张表则量出了 SSM 的硬上限。实验任务是随机 6 位验证码回忆（Associative Recall）：上下文里埋进 \(K\) 组互相独立的随机 `(Key, 6位数字验证码)`，拿完整 KV Cache 注意力去对比一个维度为 \(N\) 的固定状态压缩器。为了排除训练不充分的干扰，这里直接给压缩器开了数学上理论最优的最小二乘秩-\(N\) 写入 `pinv(K) @ V`，而且不加时间衰减（\(\gamma=1\)）：

| 状态维度 \(N\) | 随机验证码条数 \(K\) | 负载因子 \(K / N\) | KV Cache 精确召回 | 最优秩-\(N\) 固定状态召回 | 固定状态数字 MSE |
| --- | --- | --- | --- | --- | --- |
| `16` | `4` | `0.25` | `100.0%` | `100.0%` | `0.0000` |
| `16` | `16` | `1.00` | `100.0%` | `100.0%` | `0.0000` |
| `16` | `64` | `4.00` | `100.0%` | **`0.0%`** | `5.3632` |
| `64` | `64` | `1.00` | `100.0%` | `100.0%` | `0.0000` |
| `64` | `128` | `2.00` | `100.0%` | **`0.0%`** | `3.8808` |

这条 \(K/N = 1\) 的陡降背后没有玄学，纯属线性代数。一个维度固定为 \(N\) 的状态矩阵，最多只能无损张成 \(N\) 维线性子空间。一旦上下文塞进超过 \(N\) 份高熵、不可压缩的随机键值（比如十万 token 前的 6 位验证码或 UUID），任何定长状态都躲不过串扰和覆盖。同一条信息论底线，也解释了为什么纯 Mamba 在超长上下文大海捞针上始终追不上全注意力。像 DeepSeek-OCR 这样把大段文本压进固定数量视觉 token 的方案也是同理：概括语义时顺风顺水，一碰密集随机字符和精确数字还原，就会撞上同一堵压缩墙。

---

## 四、对照工业界前沿：单机实验台与生产系统的同构映射

把 `labs/llm-system` 的四层放到今天工业界主流开源系统旁边对齐，能看到几乎每一块机制都是一一对应的，同时也能看清单机闭环和千卡生产集群之间隔着什么真实工程鸿沟：

| 机制维度 | `labs/llm-system` 实现 | 工业界代表系统 / 论文 | 单机闭环 vs 千卡生产的真实差距 |
| --- | --- | --- | --- |
| **分页显存与前缀复用** | `PagedKVCache` + 尾块真 COW + `RadixPrefixCache (LFU)` + Prefix-Aware Priming | **vLLM**（PagedAttention / APC）、**SGLang**（RadixAttention + Cache-Aware Routing） | 工业界还需处理多级池化（HBM → DRAM → NVMe/RDMA，如 Mooncake / HiCache）与跨机前缀感知路由 |
| **解码与预填充核函数** | 原生 **Metal MSL** + **Triton** PagedAttention Decode & FlashAttention-2 Forward | **FlashAttention-2/3**、**FlashInfer**、**MLA（DeepSeek）** | 生产核广泛使用 Tensor Core / `simdgroup_matrix`、异步 `TMA` 双缓冲、FP8 低精度与 Split-KV Decode 并行 |
| **投机解码** | 4 层浅草稿 + 合并满接受批 + 熵感知动态 \(\gamma\) | **EAGLE-2/3**（特征层浅草稿头 + 树状验证）、**Medusa**、**DeepSeek MTP** | 工业界把草稿做成共享主干隐藏态的轻量预测头 + Tree Attention 并行验多条分支，省去独立草稿的重复特征提取 |
| **Serving × RLVR 融合** | `Qwen3PagedAdapter` 零权重拷贝 + `PagedRolloutEngine` + `step` 后清前缀缓存 | **veRL**（3D-HybridEngine）、**OpenRLHF**、**SGLang-RL** | 单卡同进程可以直接共享活体权重；多机集群则需要 FSDP/Megatron 训练切分到 TP 推理切分的异步权重重排（Weight Resharding）与 NCCL 广播 |
| **RLVR 数值与早停治理** | `skip_zero_variance` + Dr. GRPO `max_tokens` + `gap/ratio_drift` 监控 + M3.2 滑窗置信度早停 | **DAPO**、**Dr. GRPO**、**DeepConf**、**TIS（Truncated Importance Sampling）** | 大规模集群在 BF16/FP8 Rollout 与 Trainer 之间普遍用 TIS 截断重要性比率防发散，并把早停与动态长度预算深度耦合进调度器 |
| **长上下文与非二次方架构** | Ring/Striped Attention（\(P=4\)）+ Selective SSM 秩容量边界实验 | **Striped Attention**、**Mamba-2**、**Jamba**、**Qwen3-Next**、**DeepSeek NSA** | 工业界普遍走向 **Hybrid（如 3:1 或 7:1 的线性/SSM 层混排少量全注意力层）** 或原生稀疏注意力，用 \(O(1)\) 状态承接主体计算、用周期性全注意力兜住精确检索 |

### 4.1 线上与实验排障速查：把症状锚回物理指标

平时遇到推理服务变慢或者 RLVR 训不动，对照上面这几条边界先抓物理指标，往往比盲调超参快得多：

| 典型异常现象 | 优先采集的诊断指标 | 第一性原理根因 | 首选工程调节手段 |
| :--- | :--- | :--- | :--- |
| **开启投机解码反变慢（`< 1.0×`）** | 单步 Launch Tax、Draft/Target 延迟比、平均接受长度 | 浅模型步开销被 Python/驱动发核税吃掉，违背投机速度不等式 | 压浅 Draft 层数、启用 CUDA Graph / 合并满接受步、引入熵阈值动态熔断 \(\gamma\) |
| **混跑长 Prompt 时 Decode P99 飙升** | Prefill chunk 耗时 vs 单步调度/发核耗时 | 大 Prefill 占满单步计算槽阻塞在线 Decode（或低端切得过碎放大发核税） | 在低发核开销后端启用 Chunked Prefill，高发核开销环境放大 `budget` 或做 PD 分离 |
| **跨题 Prefix Cache 命中率意外归零** | 首个差异 Token 位置 vs `block_size` | 动态变量写在首块边界之前，导致第 0 块哈希即失配 | 把固定系统指令与 Few-shot 前置凑满整块，或缩小 `block_size` 并启用 LFU 抗扫描污染 |
| **RLVR 吞吐升了但准确率不涨** | 零方差死组占比、Rollout 墙钟占比、`gap_mean / gap_max` | `group_size` 过小导致大量难题全错无梯度，或 BF16 异构漂移污染重要性比率 | 把采样加速红利优先投入放大 `group_size` + `skip_zero_variance`，叠加 TIS 截断护栏 |
| **纯线性/SSM 长文精准召回塌方** | 高熵独立键值条数 \(K\) vs 状态维度 \(N\) | 固定秩状态越过 \(K/N=1\) 信息论容量上限引发串扰覆盖 | 切换 Hybrid 周期性全注意力层，或配合外置精确检索工具兜底 |

---

## 五、把准确率、延迟与架构放在同一张账本上的四点思考

从手写 Metal 核一路做到真实 Qwen3 GRPO 闭环，回头看“怎么同时把大模型做快又做准”，有四条体会比单个技巧更耐用。

**第一，准确率提升有四条正交路径，系统加速不会替算法背锅，但能实实在在放大算法。** 监督对齐（Answer-Only SFT）解决格式与基础能力；强化学习（GRPO、程序奖励、死组跳过、去长度偏置）解决试错泛化。推理时扩展（`Pass@k` / `Maj@k` 配置信度早停）则在固定权重下抬高解题上限。推理引擎本身是无损的，可一旦它把 Rollout 提速 `2.54×–3.25×`、把 KV 显存砍掉 `63.2%`，你就敢把 `group_size` 从 4 扩到 12。死组率随之压低 `21.9pp`，最终在同等时间预算里换来更高的 `Pass@1`。

**第二，脱离硬件前提的优化结论都很脆弱。** 同一个 Chunked Prefill，在 WSL2 高发核税下让 P99 变慢，在原生 Metal 上却把 P99 压低 `61%`。同一个 CPU Swap，在离散 PCIe 上不划算，在 Apple Silicon 统一内存上却和 Recompute 打平。同一个 Metal MSL 零拷贝 PagedAttention，`B=1` 时还跑不过原生 SDPA，到 `B=16` 才拉出 `6.27×` 优势。动手优化之前先量一遍目标硬件的发核税、带宽和并发拐点，能省掉不少弯路。

**第三，Train-Infer Mismatch 是低精度异构算子的物理常态，靠“写得更小心”消不完。** 就算在同一张卡上共享同一份内存权重，PyTorch 自己的 `no_grad` 解码和 `enable_grad` 重算在 BF16 下都会冒出 `0.47` 的单 token 尾差。接上定制 Metal/Triton 核后，均值误差几乎没变（`0.0097 → 0.0104`），单点尾差也还在。稳妥的工程姿态是可观测加护栏：FP32 做严格对拍保证逻辑零错，BF16 实训盯住均值漂移和重要性比率偏移，必要时叠上 TIS 截断。

**第四，KV Cache 的显存膨胀和 SSM 的状态遗忘，是信息论里同一枚硬币的两面。** 想无损记住十万 token 前的随机 6 位验证码，就得为每个不可预测的事实付 \(O(L)\) 的索引空间；想把解码开销压回 \(O(1)\)，就必须接受定长状态在 \(K > N\) 时的有损覆盖。看清这条底线，再去看今天层出不穷的 Hybrid Attention-SSM、MLA 压缩和稀疏检索，就不用被缩写牵着走了。大家都在“用尽量少的显存比特，保住尽量多的高熵关键信息”这条曲线上找更合适的落点。

---

## 六、实验环境与源码基线

- **代码仓库**：[xlab/labs/llm-system](https://github.com/LiShuMing/xlab/tree/main/labs/llm-system)（目录统一提交基线 `57019a1`，本轮新增 Phase A GRPO 接入与 Phase B/C `mechanisms/` 实验均通过全量 79 项测试：`engine` 19 + `training` 50 + `ruff` + `bridge` 4 + `mechanisms` 3 + 仓库隔离守卫 3）。
- **主力实测硬件**：Apple M4 Pro（24.0 GiB 统一内存，macOS，Python `3.11.15`，PyTorch `2.15.0` 原生 MPS + `torch.mps.compile_shader`）；跨硬件对照基线为 NVIDIA GeForce RTX 5070 Ti（`sm_120`, 15.92 GiB GDDR7, WSL2 `6.6.87`, PyTorch `2.10.0+cu128`）。
- **关联阅读**：关于 `training/`（原 `reasoning-lab`）的判卷器形式化设计、三阶段迷宫证伪实验与 0.333 对数概率裂缝排查，详见前篇[《24GB 单机可验证推理实验台：从 Qwen3 SFT/GRPO 实测到工业级 RLVR 演进》]({{< relref "2026-11-13-verifiable-reasoning-lab-sft-grpo-and-rlvr-evolution.md" >}})；关于同底座 `Qwen3-0.6B` 零解码并行 System-1 范式对照，见[《NanoJev 并行 System-1 决策模型剖析》]({{< relref "2026-12-14-nanojev-system1-parallel-decision-model-architecture-and-system2-comparison.md" >}})；关于多级 KV Cache 与 DeepSeek 集群软硬协同，见[《侵入式 C++ 缓存与 LLM KVCache 演进》]({{< relref "2026-11-18-intrusive-cpp-cache-and-llm-kvcache-evolution.md" >}}) 与 [《解剖 DeepSeek 开源技术栈》]({{< relref "2026-11-22-deepseek-open-source-infra-and-data-infra-perspective.md" >}})。
- **一键复现入口**（在 `labs/llm-system/` 下执行）：
  ```bash
  make setup             # 由 training/uv.lock 构建统一虚拟环境
  make test              # 跑完全部四层单测与 ruff 检查
  make bench-engine && make report   # 推理引擎 M2.1–M3.5 全套基准与离线 HTML 报告
  make bench-bridge      # 真实本地 Qwen3-0.6B 64 路 GRPO Rollout 实测
  make bench-mechanisms  # FlashAttention-2 / Ring+Striped / Selective SSM 基准
  ```
