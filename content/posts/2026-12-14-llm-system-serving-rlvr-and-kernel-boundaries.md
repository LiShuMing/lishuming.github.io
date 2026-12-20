---
title: "【实践】从 Mini-vLLM 到真实 Qwen3 GRPO 闭环：推理引擎、RLVR 融合与底层机制的三道物理边界"
slug: "llm-system-serving-rlvr-and-kernel-boundaries"
date: 2026-12-14T14:10:00+08:00
lastmod: 2026-12-14T14:10:00+08:00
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

两笔相隔三周的真机实测，把大模型基础设施里最容易被割裂看待的两个世界狠狠撞在了一起。

第一笔发生在 RTX 5070 Ti（WSL2）上。我们在自研的迷你推理引擎里把 `0.6B` 草稿模型与 `4B` 目标模型塞进同一张 16 GB 显卡，跑通了精确无损的投机解码（Speculative Decoding）。按教材公式，只要草稿接受率够高、目标模型调用次数腰斩，生成就该明显提速。结果实测一出来，即使目标调用次数从 48 次压到了 22 次，端到端耗时反而从 `2238 ms` 暴涨到 `4564 ms`——非但没加速，还退化成了 **`0.49×`**。根因非常朴素：在 WSL2 Python Eager 模式下，24 层小模型每一步也要交掉约 `45 ms` 的宿主发核税（Launch Tax），跑 4 步草稿光发核就烧掉了 `180 ms`，几乎和直接跑一次 4B 目标模型一样贵。

第二笔发生在 24 GB 统一内存的 Apple M4 Pro 上。我们在上一篇[单机可验证推理实验台（`reasoning-lab`）](/2026/11/13/verifiable-reasoning-lab-sft-grpo-and-rlvr-evolution/)的基础上，把真实 `Qwen3-0.6B` 的 Countdown SFT 权重拉起来跑 90 秒组相对策略优化（Group Relative Policy Optimization, GRPO）。剖析耗时明细后发现，整个训练周期里有 **`63.3%` 的墙钟时间（57 秒）全耗在串行采样（Rollout）上**：每道题只敢采 `G = 4` 条候选、吞吐仅 `146.6 tok/s`，更扎心的是，**`60.9%` 的采样题目因为 4 条候选全对或全错（零方差死组）被白白扔掉**，根本没贡献任何梯度。

这两笔实测暴露出同一个结构性盲区：**推理引擎（Serving）如果不面对真实的后训练负载，很容易停留在“纸面机制对拍”；后训练（RLVR）如果不引入现代推理引擎的页式显存、连续批处理与定制核函数，就只能在低并发采样里白烧算力；而两者往下再挖一层，最终都要直面注意力内存墙、多卡因果负载倾斜与固定状态容量上限这三道物理边界。**

于是我们把原先独立的迷你推理引擎与可验证推理实验台合并重构为 [xlab/labs/llm-system](https://github.com/LiShuMing/xlab/tree/main/labs/llm-system)，按“推理引擎（`engine/`）→ 后训练（`training/`）→ 零拷贝桥接（`bridge/`）→ 核心机制对拍（`mechanisms/`）”搭成了一套统一环境、单 `Makefile` 驱动的四层实验台（可打开[交互式四层架构图](/diagrams/ai-llm-system-architecture.html)逐步查看模块边界与跨层数据流）。

![labs/llm-system 四层一体化架构](/images/diagrams/ai-llm-system-architecture.svg)

下面按从底层到闭环、再到物理边界的脉络，逐层拆解这套系统的实现思路、真机数据、踩过的数值坑，以及它与工业界 `vLLM`、`SGLang`、`veRL`、`EAGLE-3`、`DeepConf` 和 `Hybrid SSM` 的同构关系。

---

## 一、从零搭一台双后端迷你推理引擎（`engine/`）：每一项优化的硬件前提

很多人学大模型推理，习惯把 PagedAttention、Chunked Prefill、Prefix Cache、Speculative Decoding 背成一张“必开优化清单”。但把同一份代码同时放到 **RTX 5070 Ti（WSL2 CUDA）** 和 **Apple M4 Pro（原生 Metal / MPS）** 上交叉跑一遍基准，立刻就会明白：**脱离发核延迟、内存拓扑和并发规模谈优化，往往会得出完全相反的结论。**

为了在 Mac 上也能像在 CUDA 上一样真刀真枪地写核函数与测内存墙，我们先抽出一层极薄的跨后端抽象（`device.py`），在保留 `torch.cuda.CUDAGraph` 与 `Triton` 路径的同时，把 Apple Silicon 的原生 `MPS` 与 **`torch.mps.compile_shader`（Metal Shading Language, MSL）** 纳入一等公民支持。以下是同一套 `engine/` 在两套硬件上的核心对照与 Phase 3 演进实测。

### 1.1 KV Cache 演进：从 `torch.cat` 拷贝，到页式池化与真尾块 COW

最朴素的解码实现每吐一个新 token 就对所有层做一次 `torch.cat([past_k, k_new], dim=2)`。随着序列变长，这种写法会触发 \(O(L^2)\) 级别的显存重分配与整段拷贝。第一步改造是 `StaticKVCache`：预分配 `[B, KVH, max_len, D]` 定长缓冲，每步只做原地切片写入。

但对照实测马上给出了第一条反直觉经验：在短上下文（Prompt=256, Gen=128）的 `0.6B BF16` 模型上，RTX 5070 Ti WSL2 跑 `StaticKVCache` 的中位单步解码延迟（ITL）是 `45.78 ms`，而在原生 Metal 无虚拟化转发税的 Apple M4 Pro 上，同样模型一步仅 **`6.94 ms`（`139.8 tok/s`，快了 `6.6×`）**。`StaticKVCache` 真正的工程价值不在于短序列上省几微秒拷贝，而在于**固定显存地址——它是 `CUDA Graph` 捕获与静态调度图成立的前提**。

预分配定长槽位很快又会撞上第二堵墙：内部碎片。给定 `8,192` 个 token 的总 KV 预算、最大长度 `max_len = 1024`，`StaticKVCache` 只能按最坏长度硬切给 **8 条并发请求**，实际平均长度只有一百多 token，显存浪费率高达 **`89.0%`**。引入固定页大小 `block_size = 16` 的 `PagedKVCache` 与引用计数块管理器（`BlockManager`）后，同一份显存预算下的并发数直接跳到 **38 条（`4.75×`）**，内部碎片骤降至 **`1.74%`**。

进一步面对 RLVR 组采样（Pass@k / GRPO，同一道题并发分叉出 \(n\) 条轨迹）时，光有只读共享前缀还不够：如果 prompt 长度（例如 56 个 token）不是 `block_size = 16` 的整数倍，最后一块物理页里只填了 8 个 prompt token，剩下 8 个空槽将被 \(n\) 条子轨迹各自写入不同的第 1 个生成 token。如果不做写时隔离，所有子轨迹会互相踩脏同一块物理页。

我们在 `paged_kv.py` 里实现了完整的**非整块尾部真写时复制（Copy-on-Write, COW）**：`fork_sequence` 分叉时零张量拷贝，仅复制逻辑页表并对所有块加引用计数；只有当某条轨迹真正要写入一个 `refcount > 1` 的未满尾块时，`allocate_slots_with_cow` 才动态申请新物理块、把原块内容跨层拷过去并将旧块引用计数减 1（同时在调度准入 `blocks_needed_for_append` 里提前为共享尾块预留 `+1` 块预算，防止写入中途死锁）。实测 `8 prompts × n=16`（128 路轨迹，Prompt=256, Gen=64）的 GRPO 组采样负载下，`SequenceGroup` 共享 Prefill + COW Fork 把 Prefill 计算量严格压缩 **`16.0×`**（`32,768 → 2,048` tokens），峰值 KV 块从 `320` 砍到 **`80`（`-75.0%`）**，端到端提速 **`1.27×`**。

### 1.2 调度与前缀缓存：Chunked Prefill 的翻盘、LFU 抗污染与 SJF 治长尾

连续批处理（Continuous Batching）把请求拆到 token 级迭代，但在混合负载下立刻出现三类经典调度矛盾：

1. **长 Prefill 阻塞在线 Decode（Chunked Prefill 的硬件分水岭）**：6 条 Decode 与 2 条 384-token Prefill 混跑时，不分块（`budget=2048`）会让 Decode 的 P99 ITL 飙升。在 WSL2 上因为每步发核税极高，切分成 `budget=64` 反而把 P99 ITL 拖慢了（`181.2 → 208.9 ms`）；而在低发核开销的 Apple M4 Pro 原生 Metal 上，完全相同的 `budget=64` 把 Decode P99 ITL 从 `113.18 ms` 狠狠压到了 **`44.09 ms`（`-61.0%`）**！这个跨硬件对照干净地证明了 **Chunked Prefill 生效的充要条件：单步调度/发核成本必须远小于被切开的 Prefill 计算时间**。
2. **共享 System Prompt 遭遇一次性扫描污染（Radix Prefix Cache：LRU vs LFU）**：把 `is_prefill_done` 完成的完整物理块挂进按块哈希索引的前缀树（`RadixPrefixCache`），并保持“活跃序列持有额外引用计数（pin 住不可淘汰）、仅叶子节点 `refcount == 1` 可淘汰”的不变量。在热点系统提示词穿插大量一次性长扫描请求的负载下，纯 LRU 命中率掉到 `58.1%`（29 次淘汰），而频率感知的 **LFU** 保住了热点前缀，命中率抬到 **`68.6%`**（淘汰降至 18 次），热点请求 TTFT 从 `38.34 ms` 砍到 **`18.27 ms`（`2.10×`）**。
3. **长短 CoT 混合下的队头阻塞（FIFO vs SJF vs Decode-Priority）**：推理模型上线后最痛的是“几条 4096-token 的深度思考链把十几条短问答堵死在队列里”。我们在 `scheduler.py` 加入可插拔策略，实测 16 短 + 6 长混合负载下，**最短作业优先（SJF）**把短请求的 P50 TTFT 从 `923.6 ms` 压到 **`335.9 ms`（`-63.6%`）**，P99 TTFT 从 `1824.8 ms` 压到 **`616.1 ms`（`-66.2%`）**，平均端到端延迟下降 `44.7%`；代价是长 CoT 尾段延后使整批墙钟时间拉长 `17.5%`，把交互尾延迟与批总吞吐的权衡摊在了明面上。

顺带一提抢占恢复（Recompute vs CPU Swap）的硬件差异：在离散 PCIe 显卡（RTX 5070 Ti）上，把 KV 页拷到主机内存再拷回要花 `103 ms`；而在 Apple Silicon 统一内存下，Swap-out/in 总耗时只有 `53.9 ms`（几乎腰斩），使得 Swap（`1285.6 ms`）与 Recompute（`1281.8 ms`）打成平手。

### 1.3 投机解码破局：4 层浅草稿 + 熵感知动态 \(\gamma\) 跑出 `2.80×`

文章开头提到的 `0.49×` 投机解码负加速，背后的速度不等式非常清晰：

$$\gamma T_{\text{draft}} + T_{\text{verify}}(\gamma + 1) < (1 + \mathbb{E}[\text{accept}]) \cdot T_{\text{target}}$$

想要真正跑出正加速，必须同时从分子和分母动刀：
- **把 \(T_{\text{draft}}\) 压到极薄（M3.3）**：不再拿同样 24 层深的 `0.6B` 当草稿，改用 **4 层极浅草稿（`QWEN_SHALLOW_DRAFT_CONFIG`，仅 `104 MB`）**去配 24 层 `4B` 目标模型（`3170 MB`）。
- **消除满接受时的冗余发核并按熵动态伸缩 \(\gamma\)（M3.1）**：当一轮草稿全部被接受时，旧实现会单独跑一次 `draft` 把最后一个草稿 token 补进 KV 再进入下一轮；我们将其合并成长度 2 的 `draft_pending_tokens = [draft_tokens[-1], bonus_token]` 塞进下一轮首步，省去一整次发核。同时在草稿每步计算分布香农熵 \(H(p)\)：遇到高熵分叉词（\(H > 0.672\)）立刻熔断停草稿，遇到低熵确定性推理段（\(H < 0.1\)）自动把步长从 \(\gamma=4\) 拉长到 `max_gamma = 8`。

这里也踩出了一个极有教学价值的 **16-bit 数值坑**：最初在 `bfloat16` 下用随机初始化的 4B 合成权重跑对拍时，接受率莫名其妙塌到了 `11.1%`，第 21 个 token 就和目标基准分叉了。排查后发现原因很硬核——随机权重 24 层输出的词表 top-1 与 top-2 logit 间隔局部只有 `~0.015`，而 `bfloat16` 只有 7-bit 尾数（`eps ≈ 0.0078`），导致单步解码 `T=1`（GEMV）与投机验证 `T=5`（GEMM）在 24 层累加后产生 `0.03–0.05` 的舍入差，直接翻转了贪婪 `argmax`。换成**同等 2-byte 内存带宽、但拥有 10-bit 尾数精度的 `float16`** 后，所有对比组立刻实现 **100% 逐 token 精确对拍（`parity_ok = True`）**，真实性能水落石出：

| 投机解码方案（4B Target `3170 MB`，FP16，M4 Pro MPS） | 墙钟耗时 | 吞吐 | 接受率 | 平均 \(\gamma\) | Target 调用 | Draft 调用 | 加速比 | 对拍 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Target-Only（4B，64 tokens） | `1220.6 ms` | `52.4 tok/s` | — | — | `64` | `0` | `1.00×` | 基准 |
| 24L `0.6B` Draft · 75% 对齐（48 tokens 组） | `669.4 ms` | `71.7 tok/s` | `72.9%` | `4.00` | `13` | `49` | `1.38×` | `PASS` |
| 4L 浅草稿（`104 MB`）· 75% 对齐（48 tokens 组） | `377.0 ms` | `127.3 tok/s` | `72.9%` | `4.00` | `13` | `49` | **`2.41×`** | `PASS` |
| 4L 浅草稿 · 80/20 CoT 固定 \(\gamma=4\)（64 tokens） | `581.8 ms` | `110.0 tok/s` | `59.2%` | `4.00` | `20` | `77` | `2.10×` | `PASS` |
| **4L 浅草稿 · 80/20 CoT 动态 \(\gamma \in [1, 8]\)** | **`435.7 ms`** | **`146.9 tok/s`** | **`87.9%`** | **`4.46`** | **`14`** | **`59`** | **`2.80×`** | **`PASS`** |
| 4L 浅草稿 · 0% 接受固定 \(\gamma=4\) | `2221.2 ms` | `28.8 tok/s` | `0.0%` | `3.90` | `64` | `247` | `0.55×` | `PASS` |
| **4L 浅草稿 · 0% 接受动态 \(\gamma \in [1, 8]\)** | **`1425.9 ms`** | **`44.9 tok/s`** | `0.0%` | **`1.00`** | `64` | **`64`（`-74.1%`）** | **`0.86×`** | **`PASS`** |

数据把逻辑讲得明明白白：4 层浅草稿比 24 层 Draft 快 **`1.75×`**；叠加上熵感知动态 \(\gamma\) 后，在 80% 低熵推理段 + 20% 高熵分支段上端到端冲到 **`2.80×`**（4B 目标调用从 64 次砍到 14 次），即便落入最坏的 0% 接受场景也能在第一步熔断，砍掉 **`74.1%`** 的无效草稿调用。

### 1.4 零拷贝原生 Metal MSL / Triton PagedAttention 与 Sparse MoE 带宽墙

Paged KV 解决了显存碎片，但如果解码时还像朴素版本那样，先用 Python 循环把每条序列散落的物理页 `gather` 拼回连续张量再调 `F.scaled_dot_product_attention`，随着 Batch 增大，逐序列搬运与串行发核会立刻吃光所有收益。

我们在 `paged_attention.py` 里手写了单文件双后端 **Online-Softmax PagedAttention Decode Kernel**：CUDA 上走 `Triton`，Apple Silicon 上直接通过 `torch.mps.compile_shader` 在 Python 里即时编译原生 **Metal Shading Language（MSL）**。内核把整个 Batch 的 `(B × H)` 个查询头映射为并发 Threadgroup，每个线程组按 `block_tables[seq_id, logical_blk]` 直接跳读物理页池，在片上寄存器与 Threadgroup 共享内存里完成 GQA 分组映射、Online Softmax 归约与 \(V\) 加权求和，**全程零临时张量分配、零 gather 拷贝**。

在 Apple M4 Pro（0.6B BF16，`ctx = 256`）上的实测极其直观：

| Batch 大小 | Gather + SDPA 单层 | **Metal MSL 单层** | 单层加速 | 数值最大误差 | 24 层 Gather+SDPA | **24 层 Metal MSL** | **24 层整步加速** |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `B = 1` | `0.201 ms` | `0.550 ms` | `0.37×` | `0.0e+00` | `10.62 ms` | `21.80 ms` | `0.49×` |
| `B = 8` | `1.695 ms` | **`0.504 ms`** | **`3.36×`** | `0.0e+00` | `44.60 ms` | **`23.56 ms`** | **`1.89×`** |
| `B = 16` | `3.200 ms` | **`0.510 ms`** | **`6.27×`** | `2.0e-06` | `77.48 ms` | **`26.03 ms`** | **`2.98×`** |

看 `Metal MSL` 这一列就能感受到 GPU 并行的物理本质：因为 `(B × H)` 个线程组铺满整颗 GPU 并行执行，从 `B=1` 涨到 `B=16`，单层耗时几乎纹丝不动地钉在 **`0.51 ms`**；而逐序列 Gather+SDPA 随 Batch 线性膨胀了 16 倍（`0.20 → 3.20 ms`），最终在 `B=16` 上拉开 **单层 `6.27×`、24 层完整解码步 `2.98×`** 的真实差距。

同一套 `model.py` 里我们还接入了 `8 Experts Top-2` 的 **Sparse MoE FFN（`656 MB` BF16）**来观察路由与内存带宽墙：在均衡路由（`uniform`）下，Batch 从 1 扩到 64，单步延迟只涨了 `1.87×`（`18.25 → 34.05 ms`），而吞吐暴涨 **`34.3×`**（`54.8 → 1879.8 tok/s`）——因为 `B=4` 起 8 个专家权重就已 100% 全部被搬进显存带宽，只有拉大 Batch 才能把权重加载成本摊薄。对比之下，热点倾斜路由（`skewed`）始终只触达 `25%` 专家，单卡 `B=64` 吞吐虽冲到 `3007.6 tok/s`，但放到多卡专家并行（EP）集群里就会瞬间酿成致命的跨卡热点失衡。

把上面几组数字收拢回一条 Roofline 物理账就更透彻了：对一块体积为 \(W\) 字节的 16-bit 权重矩阵（2 字节/参数），每处理 \(B\) 个解码 Token 执行约 \(2 \cdot B \cdot (W / 2) = B \cdot W\) 次浮点运算，却必须从显存完整读一遍 \(W\) 字节权重，因此解码步的算术强度近似为 \(\text{AI} \approx B\text{ FLOPs/Byte}\)。在 `B = 1` 时，无论是 Apple M4 Pro 的统一内存带宽还是 RTX 5070 Ti 的 GDDR7 带宽，矩阵单元都远远吃不饱；**PagedAttention 核函数、Continuous Batching 与 MoE 扩批本质上都在做同一件事——把更多并发 Token 压进同一次权重/KV 搬运窗口里，强行抬高有效算术强度**。

---

## 二、打破 Serving 与 RLVR 的围墙（`bridge/`）：真实 `Qwen3-0.6B` GRPO 闭环实测

引擎单测全部跑绿后，最关键的问题来了：**把它真正接到 `training/` 的真实 `Qwen3-0.6B (+ LoRA)` GRPO 训练循环里，到底能提速多少？会不会引发 Train-Infer 数值漂移？最终能不能换来更高的答题准确率？**

先看 `training/` 原生 `generate_batch` 在做什么：每次只处理一道题，先把 `batch=1` 的 prompt KV 用 `.expand(group_size, ...).contiguous()` 硬复制 \(G\) 份，再在 28 层里每步做 `torch.cat`。它既不能跨题做 Continuous Batching，也没法复用跨题公共前缀，更没有原生 PagedAttention 内核。

为此我们在 `bridge/` 中实现了两个极薄的组件：

1. **`Qwen3PagedAdapter`（`qwen3_adapter.py`）**：直接包装内存里的活体 `reasoning_lab.model.Qwen3` 对象——**零权重拷贝**，直接调用其内部的 `q_norm / k_norm`、真实 `head_dim = 128`（注意 Qwen3-0.6B 的 `16 × 128 = 2048 != hidden_size = 1024`）、精确 RoPE 旋转以及 FP32 `LoRALinear` 旁路。只要 `optimizer.step()` 原地更新了 LoRA 的 `A/B` 矩阵，下一步 Rollout 立即生效。同时我们给 `forward_paged` 补上了 `last_token_indices` 切片，避免在 Prefill 阶段为整段 prompt 物化 `[seq_len, 151936]` 的超大词表投影。
2. **`PagedRolloutEngine`（`grpo_rollout.py`）**：把多道题 × `group_size` 打包进同一个 `ContinuousBatchingEngine`，通过 **Prefix-Aware Priming**（先让首题跑完 Prefill 写入 `RadixPrefixCache`，再放行同批其余题目）、共享 Prefill + 真尾块 COW Fork、EOS 实时释放 KV，以及与 `training/` 完全兼容的 `Sample(token_ids, log_probs, finish_reason, token_seconds)` 输出接口，在每次 `optimizer.step()` 后强制调用 `invalidate_prefix_cache()` 清除旧权重产生的过期前缀 KV（完整数据流见[交互式 GRPO Rollout 闭环视图](/diagrams/ai-llm-system-grpo-rollout-flow.html)）。

![单步 GRPO Paged Rollout 与 Train-Infer 一致性闭环](/images/diagrams/ai-llm-system-grpo-rollout-flow.svg)

### 2.1 真实 `Qwen3-0.6B` 64 路 Rollout：端到端 `3.25×` 提速与一个 `block_size` 细节

先在真实本地 `Qwen3-0.6B`（28 层，`H=16, KVH=8, D=128, vocab=151,936`，BF16）上跑 `8 道真实 Countdown 题 × group_size=8`（64 条轨迹，`max_new_tokens=32`, `temperature=0.7`）：

| 实现路径（真实 `Qwen3-0.6B` BF16，Apple M4 Pro） | 总耗时 | 生成吞吐 | 生成总 Token（EOS 结束数） | 并发 64 路峰值 KV 槽位 |
| --- | --- | --- | --- | --- |
| `training` 原生 `generate_batch`（逐题 `expand` + `torch.cat`） | `7,933.8 ms` | `184.9 tok/s` | `1,467`（`34`） | 逐题串行（若并发需 `5,824` 槽） |
| **`bridge` `PagedRolloutEngine`（Continuous Batching + COW + Metal MSL）** | **`2,439.1 ms`** | **`601.0 tok/s`** | `1,466`（`34`） | **`134` 块（`2,144` 槽，省 `63.2%`）** |
| **提升对比** | **`3.25×` 加速** | **`3.25×` 吞吐** | 分布高度一致 | 56 次尾块真 COW，零 `torch.cat` |

这里还顺带抓到了一个非常贴近生产实际的细节：这次 Countdown 基准里跨题 `RadixPrefixCache` 命中率是 `0%`。查明原因后恍然大悟——Countdown 的提示词把每道题不同的数字列表写在了第 12 个 token 左右，**早于第一个 `block_size = 16` 的物理页边界**！这直接提醒了提示词工程与系统设计的耦合：如果希望跨题 Prefix Cache 生效，必须把固定的系统指令与 Few-shot 放在最前面凑满整块（或在短模板下缩小 `block_size`）。

### 2.2 等时间预算（90s）真实 GRPO 三臂对照：速度怎么真正变成准确率？

把 `rollout_backend="paged"` 与 `rollout_prompt_batch_size` 接进 `training.py` 后，最硬核的检验开始了。我们从完全相同的 Countdown SFT 检查点（`dev-40 Pass@1 = 56.9%`, `Pass@4 = 65.0%`）出发，在 Apple M4 Pro BF16 上给三个实验臂各批 **90 秒严格墙钟预算**（均开启 `accumulation = 4`、`skip_zero_variance = True` 与 Dr. GRPO `loss_norm = "max_tokens"`），完整记录步数、跳过率、Train-Infer 数值漂移与训后验证集准确率：

| 实验臂（90s 等时间预算，Countdown SFT 热启动） | Rollout 吞吐 | Rollout 占总时间 | 完成步数 | 零方差跳过率 | BF16 `gap_mean / max` | 训后 `Pass@1` | 训后 `Pass@4` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SFT 基线 | — | — | `0` | — | — | `56.9%` | `65.0%` |
| `naive_g4` (`G=4, B_p=1`) | `146.6 tok/s` | `63.3%` (`57.0s`) | `23` | `60.9%` (`143/235`) | `0.0097 / 0.473` | `58.8%` | `70.0%` |
| `paged_g4_b4` (`G=4, B_p=4`) | **`207.8 tok/s` (`1.42×`)** | `53.9%` (`48.5s`) | **`29` (`+26.1%`)** | `59.0%` (`167/283`) | `0.0103 / 0.675` | `56.9%` | `70.0%` |
| **`paged_g12_b4` (`G=12, B_p=4`)** | **`372.3 tok/s` (`2.54×`)** | **`32.5%` (`29.3s`)** | `16`（单步 `3×` 样本） | **`39.0%`（`-21.9pp`）** | **`0.0105 / 0.464`** | **`60.0%`（`+3.1pp`）** | **`70.0%`** |

这张表里的四条信号，每一条都直指 RLVR 系统优化的本质：

1. **瓶颈反转**：在 `naive_g4` 下，Rollout 吃掉了 **`63.3%`** 的训练墙钟时间；切到 `paged_g12_b4`（48 路并发轨迹）后，Rollout 吞吐飙升 **`2.54×`**，占比骤降到 **`32.5%`**——系统瓶颈成功从采样推回了反向传播。
2. **把速度红利换成大组探索，远比单纯多跑小步有效**：在 `G=4` 下（哪怕 `paged_g4_b4` 多跑了 `26.1%` 步数），约六成的题仍然因为全对或全错被跳过；一旦把省出来的采样预算投入到 **`group_size = 12`**，难题采出至少一条正解的概率暴涨，**零方差死组跳过率从 `60.9%` 断崖降到 `39.0%`（`-21.9pp`）**，组内优势估计方差更低，最终跑出全场最高的 **`Pass@1 = 60.0%`**（`+3.1pp` over SFT，`Pass@4 = 70.0%`）。
3. **直面 BF16 Train-Infer Mismatch（训练-推理数值漂移）**：测试过程中我们一开始把 `max_logprob_gap` 门禁设在 `0.5`，结果 `paged_g4_b4` 在第 19 步因单个罕见尾词的 `gap_max = 0.675` 触发了门禁熔断。把三臂的漂移数据摊开对照一看非常有意思：**连原生 PyTorch 的 `naive_g4` 在 BF16 下自身也撞出了 `gap_max = 0.473`（`gap_mean = 0.0097`）**，而启用了自定义 Metal MSL PagedAttention 内核的 `paged` 组均值漂移几乎完全重合（`0.0103–0.0105`，额外引入的均值误差 `< 0.001`；而在 FP32 单测里两者的 `gap` 与 `ratio_drift` 均严格为 `0.0`）。这印证了一个关键的工业事实：**低精度下异构前向（Decode 内核 vs Training SDPA）总会在低概率尾词上出现偶发尖峰，工程上不能靠“一刀切卡单点最大值”或“盲目信任无漂移”，而需要均值监控配合截断重要性采样（TIS）或 FP32 关键路径兜底。**

![labs/llm-system 真机定量实测：Metal MSL 并行扩展与 90s 等预算 GRPO 瓶颈反转](/images/diagrams/ai-llm-system-empirical-benchmarks.svg)

### 2.3 生成期置信度早停的真实帕累托前沿（Phase A4）

纯引擎加速是无损的，而 M3.2 的**生成期低置信度早停**则属于“算法 × 系统”的有损剪枝。我们在 40 道真实 Countdown 开发题 × `n = 8`（320 条轨迹）上，以滑动窗口 `window = 8` 扫描了四档校准后的 top-5 均值对数概率阈值，结果呈现出一个教科书般的精度-召回权衡：

| 策略（40 题 × `n=8`，`window=8`） | 阈值 | 剪枝占比 | 总耗时 | 峰值 KV 块 | `Pass@1` | `Pass@8` | **`Maj@8`（多数投票）** |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `baseline_no_abort` | — | `0.0%` | `4,468.9 ms` | `191` | `53.4%` | `87.5%` | `50.0%` |
| `prune_p25` | `-10.478` | `9.1%` | `4,036.2 ms` (`-9.7%`) | `183` (`-4.2%`) | `52.2%` | `80.0%` | `50.0%` |
| `prune_p50` | `-10.021` | `22.2%` | `3,968.3 ms` (`-11.2%`) | `181` (`-5.2%`) | `51.9%` | `77.5%` | `50.0%` |
| **`prune_p75`** | `-9.623` | `33.1%` | **`3,884.0 ms` (`-13.1%`)** | **`176` (`-7.9%`)** | `51.9%` | `77.5%` | **`55.0%`（`+5.0pp`）** |

结果很诚实：剪掉 `33.1%` 的低置信度轨迹，不仅把推理墙钟时间降了 `13.1%`、峰值 KV 块降了 `7.9%`，还因为从投票池里清除了胡言乱语的噪声分支，把无判题器场景下的多数投票 **`Maj@8` 从 `50.0%` 抬升到了 `55.0%`（`+5.0pp`）**；但它同时也会误杀一部分“开头犹豫但最终算对”的罕见解法，把有外部验证器的 **`Pass@8` 从 `87.5%` 拉低到了 `77.5%`**。而且 Countdown 表达式本身很短（平均 ~10 token），早停省下的 token 比例只有 `5.8%`，远不如在数百 token 的长 CoT（M3.2 合成长链实测省 `33.3%` token、`28.6%` 峰值 KV）上划算。

---

## 三、往底层再追一步（`mechanisms/`）：三组 30–60 行的核心机制对拍

打通了单机 Serving 与 RLVR 闭环后，还有三个绕不开的根本问题：
1. Prefill 阶段长序列的 \(O(N^2)\) 注意力矩阵是怎么从显存里彻底消失的？
2. 当上下文突破单卡显存、切到多卡做序列并行时，为什么因果掩码会让一半的 GPU 闲着？
3. 我们花这么大劲去折腾 KV Cache，能不能干脆用 Mamba 这类状态空间模型把 KV Cache 彻底消灭掉？

我们在 `labs/llm-system/mechanisms/` 里用三组极简的 30–60 行代码，把这三个问题全部做成了可精确对拍的真机实验。

### 3.1 FlashAttention-2 Forward：把算术强度从 `7.9` 推到 `2,048 FLOPs/Byte`

我们在 `engine/` 里手写的是 Decode 阶段的 1D PagedAttention（\(Q\) 只有 1 个 token，只需切 \(K/V\)）；而 Prefill 阶段的 FlashAttention-2 需要 **2D 分块（同时切 \(Q\) 和 \(K/V\)）+ 因果块提前跳过**。在 `flash_attention.py` 中，我们用 30 行纯 PyTorch 显式维护每一块查询的局部最大值 \(m_i\)、归一化分母 \(l_i\) 与输出累加器 \(O_i\)：

$$m_{\text{new}} = \max(m_i, m_{\text{blk}}), \quad \alpha = \exp(m_i - m_{\text{new}}), \quad P_{\text{blk}} = \exp(S_{\text{blk}} - m_{\text{new}})$$

$$l_i \leftarrow \alpha l_i + \sum P_{\text{blk}}, \quad O_i \leftarrow \alpha O_i + P_{\text{blk}} V_{\text{blk}}$$

随后将其翻译成 60 行原生 **Metal MSL**（把 `K_blk / V_blk` 协作加载进 Apple GPU 32 KB 的 `threadgroup` 片上 SRAM）与 60 行 **Triton** Forward 内核，以 PyTorch `_sdpa` 为真值在非块对齐的 `N = 147` 上跑通 FP32 `< 1e-5`（BF16 `< 1e-3`）精确对拍。在 Apple M4 Pro（\(B=1, H=8, D=64\), Causal BF16）上扫描序列长度 \(N = 512 \sim 8192\)：

| 序列长度 \(N\) | 标准 \(O(N^2)\) 额外矩阵 | 标准 HBM 流量 | **Flash HBM 流量** | **HBM 压缩比** | 标准算术强度 | **Flash 算术强度** | 标量 MSL / 原生 SDPA |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `512` | `16 MB` | `34 MB` | `2 MB` | `17×` | `7.53` | `128 FLOPs/B` | `6.41 / 0.12 ms` |
| `2048` | `256 MB` | `520 MB` | `8 MB` | `65×` | `7.88` | `512 FLOPs/B` | `40.28 / 0.80 ms` |
| `4096` | `1,024 MB` | `2,064 MB` | `16 MB` | **`129×`** | `7.94` | **`1,024 FLOPs/B`** | `149.75 / 3.01 ms` |
| `8192` | `4,096 MB` | `8,224 MB` | **`32 MB`** | **`257×`** | `7.97` | **`2,048 FLOPs/B`** | `599.59 / 11.37 ms` |

数据同时揭示了 FlashAttention 真正跑得快的**两半原因**：第一半是算法上的 IO 感知——标准注意力的算术强度被锁死在 `~7.9 FLOPs/Byte`（彻底卡死在 HBM 带宽屋檐下），而 2D 分块在 `N=8192` 上把 HBM 读写压低了 **`257×`**，把算术强度直接拉进了计算受限区；第二半藏在最后一列里——我们手写的 60 行标量 Metal MSL 核虽然已经彻底消灭了 4 GB 的 \(O(N^2)\) 显存分配，但耗时（`599.6 ms`）依然远慢于 Apple 原生 SDPA（`11.37 ms`），原因正是后者调用了 GPU 硬件矩阵乘单元（Apple GPU 的 `simdgroup_matrix` / NVIDIA 的 Tensor Core `mma.sync`）。**IO-Awareness 解决“搬得少”，Matrix Core 解决“算得快”，缺一不可。**

### 3.2 单机 40 行 RingAttention vs Striped Attention：把 `6.95×` 负载倾斜压到 `1.01×`

理解了 Online Softmax 的块归约后，多卡超长上下文并行（Context Parallelism）就变得非常透明：**RingAttention 本质上只是把 FlashAttention 的内层 \(K/V\) 循环拆到了 \(P\) 张卡上**——每张卡拿着自己分到的 \(Q_i\)，一边做局部 Online Softmax 更新 \((O_i, m_i, l_i)\)，一边把当前持有的 \((K_j, V_j)\) 沿着环形拓扑顺时针传给 `(rank + 1) % P`。

我们在 `ring_attention.py` 中用 40 行纯 Python 单机模拟了 \(P = 4\) 张卡在 `N = 512` 下的 Causal Attention：

| 切分策略（\(P=4, N=512\), Causal） | 相对全量 SDPA 最大误差 | 各卡有效计算对数（Rank 0 → 3） | 各卡活跃通信步数 | **负载不均衡比（max/min）** |
| --- | --- | --- | --- | --- |
| 连续切分（Contiguous Ring） | `5.0e-7` | `[8256, 24640, 41024, 57408]` | `[1, 2, 3, 4]` | **`6.953×`** |
| **交错条纹切分（Striped Attention）** | **`6.0e-7`** | **`[32640, 32768, 32896, 33024]`** | **`[4, 4, 4, 4]`** | **`1.012×`** |

看一眼有效计算对数就彻底明白了：按连续切片分给 4 张卡时，Rank 0 拿的是序列最前面的 token，在因果掩码下只能看自己那一块小三角，算完第 1 步后后面 3 步全部空转；而 Rank 3 要看前面全部历史，工作量是 Rank 0 的近 **7 倍**！把切分方式改成 **Striped Attention**——让 Rank \(r\) 拿交错下标 \(\{r, r+P, r+2P, \dots\}\)——不需要改一丁点 Ring 通信代码，输出与全量注意力依然 `6e-7` 精确一致，四张卡的计算负载瞬间从 **`6.953×` 压平到了 `1.012×`**。

### 3.3 40 行 Selective SSM（Mamba）与“大海捞针”的容量断崖

最后一组实验（`selective_ssm.py`）直面那个最诱人的问题：既然 KV Cache 这么费显存，用 Mamba 的选择性状态空间模型（Selective SSM）彻底去掉 KV Cache 行不行？

我们写了约 40 行输入依赖离散化的 S6 递推：\(A = -\exp(a_{\log}) < 0\)，\(\Delta_t = \text{softplus}(x_t W_\Delta)\)，\(\bar{A}_t = \exp(\Delta_t A)\)，\(\bar{B}_t = \Delta_t B_t\)，每步只更新固定形状 `[B, D, N]` 的隐状态 \(h_t = \bar{A}_t h_{t-1} + \bar{B}_t x_t\)，并输出 \(y_t = \sum_n h_{t,n} C_{t,n} + D x_t\)。在验证了单步流式 `.step()` 与全序列扫描误差 `< 1e-5` 后，跑出两张直击本质的实测表：

**第一张表是 SSM 的绝对爽感（\(D=1024, N=16\)，M4 Pro MPS）**：

| 上下文长度 \(L\) | 单层 BF16 KV Cache | 单层 FP32 SSM 状态 | 显存倍差（KV / SSM） | Attention 单步耗时 | SSM 单步耗时 |
| --- | --- | --- | --- | --- | --- |
| `256` | `512 KB` | `64 KB` | `8×` | `0.019 ms` | `0.099 ms` |
| `1,024` | `2,048 KB` | `64 KB` | `32×` | `0.027 ms` | `0.107 ms` |
| `4,096` | `8,192 KB` | `64 KB` | `128×` | `0.074 ms` | `0.119 ms` |
| **`16,384`** | **`32,768 KB`** | **`64 KB`** | **`512×`** | **`0.360 ms`** | **`0.096 ms`（快 `3.75×`）** |

长度走到 `16,384` 时，KV Cache 膨胀到了 SSM 恒定状态的 **`512×`**，而且 Attention 单步延迟暴涨 19 倍，被恒定 `~0.1 ms` 的 SSM 反超了 **`3.75×`**。

**第二张表则是 SSM 的物理上限（随机 6 位验证码回忆，Associative Recall）**：假设上下文中埋入了 \(K\) 组相互独立的随机 `(Key, 6位数字验证码)`，我们拿完整 KV Cache 注意力去对照一个维度为 \(N\) 的固定状态压缩器（哪怕给予数学上理论最优的最小二乘秩-\(N\) 写入 `pinv(K) @ V`，且不加时间衰减 \(\gamma=1\)）：

| 状态维度 \(N\) | 随机验证码条数 \(K\) | 负载因子 \(K / N\) | KV Cache 精确召回 | 最优秩-\(N\) 固定状态召回 | 固定状态数字 MSE |
| --- | --- | --- | --- | --- | --- |
| `16` | `4` | `0.25` | `100.0%` | `100.0%` | `0.0000` |
| `16` | `16` | `1.00` | `100.0%` | `100.0%` | `0.0000` |
| `16` | `64` | `4.00` | `100.0%` | **`0.0%`** | `5.3632` |
| `64` | `64` | `1.00` | `100.0%` | `100.0%` | `0.0000` |
| `64` | `128` | `2.00` | `100.0%` | **`0.0%`** | `3.8808` |

这条 \(K/N = 1\) 的断崖不需要任何玄学解释：**一个维度固定为 \(N\) 的状态矩阵最多只能无损张成 \(N\) 维线性子空间；一旦上下文中出现了超过 \(N\) 份高熵、不可压缩的随机键值（比如十万 token 前的一段随机 6 位验证码或一串 UUID），任何固定大小的有损状态都必然发生串扰与遗忘。** 同样是这条信息论底线，既解释了为什么纯 Mamba 在超长上下文大海捞针任务上始终打不过全注意力，也解释了为什么像 **DeepSeek-OCR** 这类把海量文本压缩进固定数量视觉 token 的方案，在概括语义时游刃有余、但面对密集随机字符与精确数字还原时会撞上同一堵有损压缩墙。

---

## 四、对照工业界前沿：单机实验台与生产系统的同构映射

把 `labs/llm-system` 的四个层次拉到今天工业界最前沿的开源系统旁边对齐，会发现几乎每一块设计都一一对应，同时也能看清“教学/单机闭环”与“千卡生产集群”之间的真实工程鸿沟：

| 机制维度 | `labs/llm-system` 实现 | 工业界代表系统 / 论文 | 单机闭环 vs 千卡生产的真实差距 |
| --- | --- | --- | --- |
| **分页显存与前缀复用** | `PagedKVCache` + 尾块真 COW + `RadixPrefixCache (LFU)` + Prefix-Aware Priming | **vLLM**（PagedAttention / APC）、**SGLang**（RadixAttention + Cache-Aware Routing） | 工业界还需处理多级池化（HBM → DRAM → NVMe/RDMA，如 Mooncake / HiCache）与跨机前缀感知路由 |
| **解码与预填充核函数** | 原生 **Metal MSL** + **Triton** PagedAttention Decode & FlashAttention-2 Forward | **FlashAttention-2/3**、**FlashInfer**、**MLA（DeepSeek）** | 生产核广泛使用 Tensor Core / `simdgroup_matrix`、异步 `TMA` 双缓冲、FP8 低精度与 Split-KV Decode 并行 |
| **投机解码** | 4 层浅草稿 + 合并满接受批 + 熵感知动态 \(\gamma\) | **EAGLE-2/3**（特征层浅草稿头 + 树状验证）、**Medusa**、**DeepSeek MTP** | 工业界把草稿做成共享主干隐藏态的轻量预测头 + Tree Attention 并行验多条分支，省去独立草稿的重复特征提取 |
| **Serving × RLVR 融合** | `Qwen3PagedAdapter` 零权重拷贝 + `PagedRolloutEngine` + `step` 后清前缀缓存 | **veRL**（3D-HybridEngine）、**OpenRLHF**、**SGLang-RL** | 单卡同进程可以直接共享活体权重；多机集群则需要 FSDP/Megatron 训练切分到 TP 推理切分的异步权重重排（Weight Resharding）与 NCCL 广播 |
| **RLVR 数值与早停治理** | `skip_zero_variance` + Dr. GRPO `max_tokens` + `gap/ratio_drift` 监控 + M3.2 滑窗置信度早停 | **DAPO**、**Dr. GRPO**、**DeepConf**、**TIS（Truncated Importance Sampling）** | 大规模集群在 BF16/FP8 Rollout 与 Trainer 之间普遍用 TIS 截断重要性比率防发散，并把早停与动态长度预算深度耦合进调度器 |
| **长上下文与非二次方架构** | Ring/Striped Attention（\(P=4\)）+ Selective SSM 秩容量边界实验 | **Striped Attention**、**Mamba-2**、**Jamba**、**Qwen3-Next**、**DeepSeek NSA** | 工业界普遍走向 **Hybrid（如 3:1 或 7:1 的线性/SSM 层混排少量全注意力层）** 或原生稀疏注意力，用 \(O(1)\) 状态承接主体计算、用周期性全注意力兜住精确检索 |

### 4.1 线上与实验排障速查：把症状锚回物理指标

当推理服务或 RLVR 训练出现反常性能/精度退化时，沿着本文实测过的四条边界可以迅速定位根因，而不是盲调超参：

| 典型异常现象 | 优先采集的诊断指标 | 第一性原理根因 | 首选工程调节手段 |
| :--- | :--- | :--- | :--- |
| **开启投机解码反变慢（`< 1.0×`）** | 单步 Launch Tax、Draft/Target 延迟比、平均接受长度 | 浅模型步开销被 Python/驱动发核税吃掉，违背投机速度不等式 | 压浅 Draft 层数、启用 CUDA Graph / 合并满接受步、引入熵阈值动态熔断 \(\gamma\) |
| **混跑长 Prompt 时 Decode P99 飙升** | Prefill chunk 耗时 vs 单步调度/发核耗时 | 大 Prefill 占满单步计算槽阻塞在线 Decode（或低端切得过碎放大发核税） | 在低发核开销后端启用 Chunked Prefill，高发核开销环境放大 `budget` 或做 PD 分离 |
| **跨题 Prefix Cache 命中率意外归零** | 首个差异 Token 位置 vs `block_size` | 动态变量写在首块边界之前，导致第 0 块哈希即失配 | 把固定系统指令与 Few-shot 前置凑满整块，或缩小 `block_size` 并启用 LFU 抗扫描污染 |
| **RLVR 吞吐升了但准确率不涨** | 零方差死组占比、Rollout 墙钟占比、`gap_mean / gap_max` | `group_size` 过小导致大量难题全错无梯度，或 BF16 异构漂移污染重要性比率 | 把采样加速红利优先投入放大 `group_size` + `skip_zero_variance`，叠加 TIS 截断护栏 |
| **纯线性/SSM 长文精准召回塌方** | 高熵独立键值条数 \(K\) vs 状态维度 \(N\) | 固定秩状态越过 \(K/N=1\) 信息论容量上限引发串扰覆盖 | 切换 Hybrid 周期性全注意力层，或配合外置精确检索工具兜底 |

---

## 五、把准确率、延迟与架构放在同一张账本上的四点思考

做完这一整轮从手写 Metal 核到真实 Qwen3 GRPO 的闭环，回头再看“如何系统性地把大模型做快又做准”，有四点体会比任何单个技巧都更耐用：

1. **准确率提升有四条正交路径，不要拿系统加速去背算法锅，也不要忽视系统对算法的反向放大。** 监督对齐（Answer-Only SFT）解决格式与基础能力；强化学习（GRPO + 程序奖励 + 死组跳过 + 去长度偏置）解决试错泛化；推理时扩展（`Pass@k` / `Maj@k` + 置信度早停）在固定权重下抬高解题上限；而推理引擎本身是无损的，但它把 Rollout 压快 `2.54×–3.25×`、把 KV 显存砍掉 `63.2%` 之后，让 `group_size` 从 4 扩到 12、让死组率直降 `21.9pp`，**最终实打实转化成了同等时间预算下更高的 `Pass@1`**。
2. **任何脱离硬件前提的优化结论都是脆弱的。** 同样的 Chunked Prefill，在 WSL2 高发核税下让 P99 恶化，在原生 Metal 上却把 P99 砍掉 `61%`；同样的 CPU Swap，在离散 PCIe 上吃力不讨好，在 Apple Silicon 统一内存上却和 Recompute 打平；同样的 Metal MSL 零拷贝 PagedAttention，在 `B=1` 时还跑不过原生 SDPA，到了 `B=16` 才拉出 `6.27×` 的绝对优势。写基准之前先标定硬件的发核税、带宽与并发拐点，能省掉大量南辕北辙的调优。
3. **Train-Infer Mismatch 是低精度异构算子的物理宿命，不是靠“写得更小心”就能彻底消灭的 bug。** 哪怕在同一张卡上、同一份内存权重，PyTorch 自己的 `no_grad` 解码与 `enable_grad` 重算在 BF16 下都会冒出 `0.47` 的单 token 尾差；接入定制 Metal/Triton 核后，均值误差几乎没涨（`0.0097 → 0.0104`），但单点尾差依然存在。工程上正确的姿态是**可观测 + 有护栏**（FP32 严格对拍验证逻辑零错、BF16 实训监控均值漂移与重要性比率偏移、必要时叠加 TIS 截断）。
4. **KV Cache 的显存膨胀与 SSM 的状态遗忘，是信息论里同一枚硬币的两面。** 想无损回忆十万 token 前的随机 6 位验证码，就必须为每一个不可预测的事实付出 \(O(L)\) 的索引空间；想把解码成本压回 \(O(1)\)，就必须接受固定维度状态在 \(K > N\) 时的有损覆盖。看清这条物理边界，再去看今天行业里百花齐放的 Hybrid Attention-SSM、MLA 压缩与稀疏检索，就不会迷失在层出不穷的论文缩写里——大家本质上都是在 **“用最少的显存比特，尽可能保住最高熵的关键信息”** 这条帕累托曲线上寻找更优的折中点。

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
