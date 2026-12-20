---
title: "【源码与实测】NanoJev 并行 System-1 决策模型剖析：零解码架构、Apple Silicon 实机验证与 System-2 范式对照"
slug: "nanojev-system1-parallel-decision-model-architecture-and-system2-comparison"
date: 2026-12-14T14:10:00+08:00
lastmod: 2026-12-14T14:10:00+08:00
categories:
  - AI Infra
tags:
  - NanoJev
  - System-1
  - 决策模型
  - Set Attention
  - Qwen3
  - Apple Silicon
  - GRPO
  - Prefix Cache
  - LLM Serving
description: "从第一性原理拆解 NanoJev 零自回归解码并行决策架构与 SetAttention 集合头设计，记录在 Apple M4 Pro 上的跨平台适配、MPS/CPU 对拍与 Maze/Snake 闭环实测，并与同底座 Qwen3-0.6B 自回归 RLVR 系统（llm-system）做深度对照，梳理 System-1 决策模型在业界技术版图中的定位与演进方向。"
draft: false
toc: true
math: true
---

假设你正在写一个自动化研发 Agent 或线上风险控制流水线，每条请求进入时都需要同时做三件事：判断这次变更是否需要升级人工深审（是非判断），从动态变化的 8 个专业工具里挑出最合适的一个（多路路由），再给故障或变更严重度打一个 0 到 2 分的等级。

如果按今天最常见的做法，把状态和选项拼成一段 Prompt 发给自回归大语言模型（Autoregressive LLM），让它输出一段 JSON，很快就会连续撞上四堵物理墙。第一堵墙是**解码延迟与格式税**：哪怕你只需要 1 bit 的布尔结果，模型也得在十几万词表里逐 Token 自回归采样，一旦模型顺手加上 Markdown 代码块、解释文字或隐式思考链，下游 JSON 解析随时报错。第二堵墙是**位置偏置（Position Bias）**：把多选题的 A/B/C/D 顺序打乱重排，自回归模型的选择分布经常发生漂移。第三堵墙是**概率失真**：单点采样输出一个字符串，或者只看选项字母首 Token 的 Logits，很难得到对整个候选语义空间校准良好的完整概率分布，也就无法做“置信度低于 0.7 就升级给慢模型”的工程门禁。第四堵墙是**扩展成本**：当一个状态下有几十个动态候选或并行问题时，串行调用延迟爆炸，拼在一个长上下文里又会相互干扰。

**System-1 决策模型（System One Model）**——以 TypeSafe 推出的 **Jev** 以及开源极简复刻项目 **[NanoJev](https://github.com/TianyuCodings/NanoJev)** 为代表——直接从输出范式上掀翻了这张桌子：不再让模型逐字生成文本，而是把“状态 + 问题 + 动态候选集”送入一个 0.6B 级底座，**用零自回归解码（0 output-token decoding）的单次前向传播，直接输出类型安全的完整概率分布**。

为了验证这套范式在本地工程环境里的真实成色，我们在 Apple M4 Pro 上完成了 NanoJev 的 Fork 适配、独立构建环境搭建、官方 2.39 GB 权重（`unified-games-v1`）端到端实机验证与本地路由应用实验，并把它与我们手头同样基于 `Qwen3-0.6B` 的自回归推理与 RLVR 实验台（`xlab/labs/llm-system`）放到同一张解剖台上做了横向对照。

---

## 一、NanoJev 核心原理：把“做决策”从生成改造成集合判别

如果最朴素地改造一个 0.6B 语言模型来做分类，大多数人的第一反应是在模型末尾接一个固定维度的分类头 `Linear(hidden, N)`。可这条路立刻就会在软件工程里撞墙：现实中的路由目标、候选动作和评估维度是**动态变化**的——今天有 4 个工具，明天新增了 2 个，迷宫里这一步有 3 个未探索方向，下一步可能只剩 2 个。固定分类头既无法处理动态候选数 \(K\)，也看不懂新选项的自然语言描述。

NanoJev 的解法非常干净：把候选选项的语义直接编码进输入路径，再用一个**置换等变（Permutation-Equivariant）**的轻量决策头在候选集合上做一次交互打分（可打开[交互式架构视图](/diagrams/ai-nanojev-parallel-decision-architecture.html)逐步查看编码、SetAttention 与原子规划闭环）。

![NanoJev 并行 System-1 决策架构与原子规划闭环](/images/diagrams/ai-nanojev-parallel-decision-architecture.svg)

### 1.1 三种类型安全原语与 Leaf Path 独立编码

NanoJev 在 `scripts/predict_toy_decisions.py` 中定义了严格的请求契约 `{"states": [{"id", "state", "questions": {...}}]}`，所有软件决策收敛为三种原生类型：

- **`boolean`（二元命题）**：可选附带 `false` / `true` 判据，返回 `[P(false), P(true)]` 与 `p_true`；
- **`choice`（动态多选）**：支持 2 至 255 个具名候选（选项 ID 与描述均作为语义输入），返回每个候选的完整概率分布与 `choice`；
- **`score`（有序评分）**：支持 2 至 10 个有序等级描述，返回各等级概率分布、argmax `level` 以及期望分 \(\sum_{i} i \cdot p_i\)。

关键在编码阶段（`prepare_examples`）：对于每个问题的每个候选，系统都会拼出一条独立的叶子路径（Leaf Path）：

```text
State:
<state>
Question type: <type>
Question:
<instructions>
Candidate:
<candidate_text>
Decision:<EOS>
```

这个编码方式带来两个极硬的工程不变量：

1. **传输 ID 与内容彻底隔离**：请求的 `state.id` 与问题键名 `qid` 完全不进入 Token 序列。重命名任意 ID、或在同一次请求里增删重排其他无关问题，现有候选的叶子 Token 序列逐字节不变，前向计算也不存在跨问题 Attention。
2. **天然消除候选位置偏置**：`choice` 的每个候选独立成路，各条路径各自过 Backbone，**打乱选项顺序不会改变任何一条候选路径的输入内容**；`score` 的每个等级同样不包含自身索引号或相邻等级文本，防止模型死记位置而非语义。

不过源码里也清晰暴露了当前原型的性能留白：同一 `State + Question` 下如果有 \(K\) 个候选，当前实现是把前缀**重复拼接 \(K\) 份**打包成一个常规 Batch 送入 Backbone（返回元数据中明确标示 `prefix_sharing: false`）。共享前缀 KV Cache 与树状注意力（Tree Attention）尚在仓库 Roadmap 中，这一点在后面的实测基准里会直接体现为一条教科书级的线性延迟曲线。

### 1.2 `DecisionModel` 结构：0.6B Backbone + 置换等变 `SetAttention`

翻开 `scripts/train_toy_decisions.py`，整个 `DecisionModel` 只有不到 60 行标准 PyTorch 代码，**不包含任何自定义 CUDA 算子**：

```python
class DecisionModel(nn.Module):
    def __init__(self, backbone, set_head):
        super().__init__()
        self.backbone = backbone
        hidden = backbone.config.hidden_size
        self.norm = nn.LayerNorm(hidden)
        self.scalar = nn.Linear(hidden, 1)
        self.set_head = set_head
        if set_head == "attention":
            self.set_project = nn.Linear(hidden + 1, 128)
            self.set_attention = nn.MultiheadAttention(128, 4, dropout=0.0, batch_first=True)
            self.set_output = nn.Linear(128, 1)
            nn.init.zeros_(self.set_output.weight)
            nn.init.zeros_(self.set_output.bias)
```

一次前向传播完成四步计算：

1. **并行特征提取**：将当前 Batch 中所有问题的全部叶子路径打包，调用去掉了 LM Head 的 `Qwen3-0.6B` 主干（`use_cache=False`, `attn_implementation="sdpa"`），取出每条路径最后一个有效位置（`lengths - 1`）的隐状态向量 \(h \in \mathbb{R}^{d}\)。
2. **基础标量打分**：经 `LayerNorm(h)` 与 `Linear(d, 1)` 为每条路径产出基础 Logit \(z_j\)。对于 `boolean` 题，模型只构造 1 条语义路径、算出 1 个标量 \(z\)，再拼成二元 Logits \([0, z]\)，等价于直接对命题真值做 Sigmoid。
3. **候选集合交互（`SetAttention` 残差头）**：单看一条候选路径时，模型并不知道“同场竞争的其他选项有多强”。因此对 `choice` 题，NanoJev 把该题下 \(K\) 个候选的表征 \(h_j\) 各自拼上候选数量的对数 \(\log(K)\)，投影到 128 维后做一层 4-Head 无位置编码的自注意力（带 `key_padding_mask` 屏蔽填充位），再经 \(\tanh(u + \text{mixed})\) 与零初始化的 `set_output` 线性层输出残差 \(\Delta z_j\)，叠加回基础分 \(z'_j = z_j + \Delta z_j\)。因为自注意力不依赖序列位置，整个决策头对候选顺序严格满足置换等变性；而末层零初始化保证了微调初期模型平滑退化到独立打分，不会破坏预训练表征。
4. **类型化概率归一化**：对有效候选位置做 Mask（无效位填 `-1e9`）后统一 Softmax，直接返回完整概率分布，全程零自回归解码步。

### 1.3 训练目标与“原子规划（Atomic Planning）”思想

在训练侧，NanoJev 采用完整问题上的交叉熵损失：

$$\mathcal{L} = -\sum_{j=1}^{K} t_j \log \text{softmax}(z')_j$$

目标分布 \(t\) 既可以是专家动作的硬标签（One-hot），也可以是教师模型（例如 Jev API）给出的**完整软概率分布（Soft Target Distillation）**；仓库还实现了 Brier / TD-Brier 校准目标以及按任务人口权重分层的混合采样。官方发布的 `unified-games-v1` 权重基于 `Qwen/Qwen3-0.6B`（`c1899de`），在 A100 80GB 上以 FP32 参数存储 + BF16 前向 Autocast 全参微调 400 步（Backbone 学习率 `1e-5`，决策头学习率 `1e-4`），混合训练了 10,893 条有效样本（Maze 1/3、Snake 1/3、ViZDoom Basic 1/6、ViZDoom Predict Position 1/6）。

更值得留意的是 NanoJev 在 `docs/ATOMIC_PLANNING.md` 中强调的**原子规划（Atomic Planning）**范式：不强迫一个 0.6B 小模型一口气看全图解 50×50 迷宫，而是把复杂控制问题拆解为“**局部可校准概率直觉 + 外部确定性搜索外壳**”。模型每步只观察 5×5 局部视野和紧凑边记忆掩码，输出当前几个未尝试方向的概率；外部确定性代码负责记录已验证的开边与死墙，陷入死胡同时用 BFS 沿已走通的安全边自动回到最近的未探索前沿。

---

## 二、Apple Silicon 工程适配与端到端实机验证

### 2.1 为什么原版不能在 Mac 上开箱即跑，以及最小适配方案

虽然 `DecisionModel` 核心网络没有任何 CUDA 定制算子、2.39 GB 的 FP32 权重在 24 GB 统一内存的 Apple M4 Pro 上也绰绰有余，但原版入口脚本做了几处硬编码绑定：

- `scripts/predict_toy_decisions.py` 在构造 `DecisionPredictor` 时直接硬拦截非 CUDA 设备（`if device.type != "cuda" or not torch.cuda.is_available(): raise ValueError(...)`），随后直接调用 `torch.cuda.set_device`、`torch.cuda.is_bf16_supported()`、`torch.backends.cuda.matmul.allow_tf32 = False` 以及写死的 `torch.autocast("cuda", ...)`；
- README 默认启动命令附带的 `--disable-native-triton` 会导入 `torch._native.triton_utils`，在非 CUDA 平台不可用；
- `scripts/serve_decisions.py` 没有暴露 `--device` 命令行参数；`scripts/evaluate_unified_checkpoint.py` 和 `train_unified_games.py` 也多处直接调用 `torch.cuda.*`。

我们在自己的 Fork 仓 `feat/macos-mps-support` 分支上做了最小侵入式跨平台适配，完整保持 CUDA 向后兼容：

1. 新增 `resolve_device()` 与 `resolve_precision()`：`--device auto` 按 `cuda:0` → `mps` → `cpu` 自动探测，`--precision auto` 在支持 BF16 的 CUDA 卡上沿用 `bf16`，在 MPS/CPU 上默认使用数值最稳妥的 `fp32`；
2. 将 `torch.cuda.*` 设置与 `--disable-native-triton` 全部收敛在 `device.type == "cuda"` 分支内；
3. 将推理与评测中的 `autocast("cuda", ...)` 改为按实际 `device.type` 动态构造，`fp32` 时走 `contextlib.nullcontext()`；
4. 在 `xlab/labs/nanojev/` 中用 `uv` 建立了独立隔离的 Python 3.12 环境与 `Makefile` 调度入口（含权重断点续传下载、HTTP 契约校验、游戏闭环 E2E 与本地路由器应用）。

### 2.2 全链路 E2E 校验、数值对拍与批处理扩展性

在 Apple M4 Pro（24 GB 统一内存，macOS 15.5，PyTorch 2.15.0 `mps: True`）上加载官方 `unified-games-v1` 权重启动本地常驻服务（加载耗时 **10.18 s**），运行全套 6 组端到端校验，全部通过：

| 校验项 | 结果 | 实测关键指标 |
| :--- | :---: | :--- |
| 健康检查 & Web 静态路由 | **PASS** | `/api/health` 及 4 个前端演示页全 200；路径穿越 `/../.env` 返回 404 |
| 重复请求确定性 | **PASS** | 同请求二次调用 `max_abs_prob_delta = 0.0`，`autoregressive_decode_steps = 0` |
| `choice` 选项置换不变性 | **PASS** | 反转 4 候选顺序后选中项不变，逐项概率最大偏差 **`0.0`** |
| 传输 ID 隔离性 | **PASS** | 重命名 `state.id` 与 `qid` 后概率最大偏差 **`0.0`** |
| 异常与安全护栏 | **PASS** | 空 `states`、重复 JSON 键、跨源 `Origin`、超 255 候选全部返回 400 |
| **MPS vs CPU 数值对拍** | **PASS** | 三原语 argmax **100% 一致**，`max_abs_prob_diff = 1.49e-7`；同 8-path 请求 MPS **169.5 ms** vs CPU **710.6 ms**（**MPS 快 4.2×**） |

紧接着我们测试了不同规模 Batch 在 MPS FP32 下的延迟扩展性（每档 1 次预热 + 3 次计时取均值）：

| 批处理规格 | States | Questions | Candidate Paths | HTTP 均值 (ms) | Server 均值 (ms) | 单路径均摊 (ms/path) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 题 4 选 1 | 1 | 1 | 4 | 80.24 | 79.06 | 19.76 |
| 1 状态三原语并行 | 1 | 3 | 8 | 170.78 | 169.52 | 21.19 |
| 4 状态批量并行 | 4 | 12 | 32 | 642.07 | 640.80 | 20.03 |
| 8 状态批量并行 | 8 | 24 | 64 | 1289.44 | 1288.42 | 20.13 |

这组数据非常诚实：从 4 条路径到 64 条路径，单路径均摊耗时几乎纹丝不动地钉在 **~20 ms/path**。这正好量化了前文指出的 `prefix_sharing: false` 代价——同一个 `State + Question` 前缀被原封不动重算了 \(K\) 遍，哪怕 Batch 扩大 16 倍也没有享受到任何前缀复用红利。

### 2.3 真实闭环游戏 E2E 与本地 System-1 路由应用

在协议校验之外，我们直接用 NanoJev 官方的 `UnifiedMazeEnv` 和 `UnifiedSnakeEnv` 模拟器，按训练时的 `POLICY_QUESTION` 闭环请求本地 MPS HTTP 服务，跑了 8 局真实游戏：

| 任务 | 测试规格 | 通关率 | 步数与碰撞特征 | 累计模型调用 | 平均单步延迟 |
| :--- | :--- | :---: | :--- | :---: | :---: |
| **Maze** | 6×6 `corridor` / `tree`、8×8 `loops` / `random_obstacle`（4 拓扑全覆盖） | **4/4 (100%)** | 7 / 10 / 21 / 66 步；碰撞 1 / 4 / 7 / 20 次 | 81 | **424.6 ms** |
| **Snake** | 6×6 & 8×8（目标吃 2–3 个食物） | **4/4 (100%)** | 13 / 9 / 14 / 27 步；**0 死亡碰撞** | 63 | **320.2 ms** |

与此同时，我们基于同一个 HTTP 接口写了一个本地工程应用 `system1_router.py`，把 3 个典型研发场景（生产表 `DROP COLUMN` PR、推理 Worker OOM 告警、README 拼写修复）打包成 **1 次前向**（3 states / 9 questions / 24 paths，MPS 耗时 **867.0 ms**，0 解码步）：

| 工程场景 | 零样本 `choice` 路由 | 置信度 / Margin | 零样本 `severity` (0–2) | 零样本 `escalate_gate` |
| :--- | :--- | :---: | :---: | :---: |
| 生产表 `DROP COLUMN` PR | **`schema_guard`**（Top-1 命中） | 0.3278 / +0.0923 | level 2（期望 1.318） | 0.7951 |
| 推理 Worker OOM CrashLoop | **`memory_oom_diagnose`**（Top-1 命中） | 0.3125 / +0.0708 | level 1（期望 1.003） | 0.7744 |
| README 拼写修复 | **`docs_linter`**（Top-1 命中） | 0.3328 / +0.0889 | level 1（期望 1.135） | 0.8386 |

单条 SQL 倾斜排查路由（4 路径）仅耗时 **140.4 ms**，以 `0.5744`（领先次优 `+0.3543`）命中 `sql_diag`。不过上表同样暴露了一个非常宝贵的工程现实：因为 `unified-games-v1` 只在游戏策略数据上做过微调（`outcome_questions = 0`），尽管底层 `Qwen3-0.6B` 保留了不错的零样本排序能力（3/3 路由排第一），但 4 选 1 的分布熵仍高达 `~1.98 / 2.00 bits`，而且 `README 拼写修复` 这类低风险任务在未校准的 `boolean` 门禁上依然给出了 `0.8386` 的高升级概率。这说明**零样本排序可用不等于概率已经校准**——要拿 System-1 做生产级自动放行门禁，必须过一遍域内软标签蒸馏与温度校准。

---

## 三、同底座深度对照：为何 NanoJev 的 Maze 是 100%，而 `llm-system` 只有 17.25%？

在同一个 `xlab` 仓库里，我们还有另一套完整基于 **`Qwen3-0.6B`** 的实验台 **`labs/llm-system`**（整合了手写 Paged KV 推理引擎 `engine/`、真实模型 LoRA SFT/GRPO 后训练 `training/`、Serving×RLVR 融合桥接 `bridge/` 与底层算子微实验 `mechanisms/`）。有意思的是，`llm-system/training` 里恰好也系统地跑过三轮 **Maze 迷宫实验**（4×4 最短解 SFT、3×3 课程学习、一题多解 + GRPO），最终最好成绩却卡在 **`pass@1 = 17.25%`**（4×4 SFT 为 `16.0%`，Base 为 `0%`）。

同样的 `Qwen3-0.6B` 底座、同样的迷宫题材，为什么一边 8×8 能跑出 **100%**，另一边 4×4 却卡在 **17.25%**？这两个系统到底有没有可比性（可打开[System-1 × System-2 混合交互视图](/diagrams/ai-system1-vs-system2-hybrid-architecture.html)查看快慢双轨分工与融合路径）？

![System-1 (NanoJev) 与 System-2 (llm-system) 双轨对照及融合路径](/images/diagrams/ai-system1-vs-system2-hybrid-architecture.svg)

把两边的代码和评测协议摊开细看，答案瞬间清晰——**裸通关率不能直接横比，因为考场规则、容错机制、训练信号量级完全不同；但正是这套差异，把“System-1 判别 + 外壳”与“System-2 自回归生成”的边界照得透亮**。

| 对比维度 | NanoJev (`labs/nanojev`) | `llm-system/training`（原 `reasoning-lab`） |
| :--- | :--- | :--- |
| **任务协议** | **闭环单步选择（Closed-loop）**：每步从当前 2–4 个未试方向里选 1 步 | **开环整条规划（Open-loop）**：看一眼 4×4 ASCII 网格，一口气吐出整条 6 步动作串 |
| **容错与外部代码** | **允许撞墙 + 边记忆 + 确定性 BFS 前沿重定位**（8×8 `random_obstacle` 撞墙 20 次仍通关） | **零容错、无工具**：任何一步撞墙当场判 `wall` 死亡（59.2% 的失败死在第 1–2 步） |
| **输出空间** | 2–4 个合法候选动作并行打分，**零格式错误** | 151,936 词表自回归生成；Base 800/800 全死在 `format`，SFT 陷入“4×4 恒吐 6 字符”长度模板 |
| **训练投入与信号** | **全参微调（0.6B）** + `SetAttention`；10,893 样本 + **教师 Jev 软概率密集蒸馏**；A100 400 步 (`batch=24`) | **LoRA rank=16（~1.7% 参数）**；每题仅 4 Token 硬标签；单机 MPS 200 步 SFT + 100 步 GRPO（dev 上 78% 题全错无组内方差梯度） |
| **实测表现** | 6×6 & 8×8 闭环 **4/4 (100%)**；**剥离外壳后的单步判断裸准确率 75%–78%** | 4×4 开环 Maze **`17.25%`**；但同框架下 SQL SFT **`100%`**，Countdown GRPO **`60.0% Pass@1 / 70.0% Pass@4`** |

这里有一笔惊人吻合的数学账。NanoJev 官方在 `ATOMIC_PLANNING.md` 中专门测过“不让外部外壳救场、只看模型单步安全判断”的纯模型准确率，在固定路线评测集上大约是 **75%–78%**。如果把一个单步条件准确率 \(p \approx 0.75\) 的策略，直接扔进 `llm-system` 的 4×4 开环零容错考场，要求它没有任何反馈连续走对 6 步，联合成功率正好是：

$$0.75^6 \approx 17.8\%$$

这与 `llm-system/training` 实测的 **`16.0%–17.25%`** 几乎完全重合。把前文测到的线性路径耗时与这条开环指数衰减画在同一张对照图里，System-1 架构的工程瓶颈与闭环优势一目了然：

![NanoJev 实测定量分析：无前缀共享的线性扩展代价与开环指数衰减 vs 闭环原子规划边界](/images/diagrams/ai-nanojev-empirical-scaling.svg)

换句话说，`llm-system` 的 17.25% 并不是“框架写差了”，而是诚实暴露了**无 CoT 的 0.6B 模型在单次开环生成里做二维图搜索的容量天花板**——而且同套 `llm-system` 框架在规则可组合的 SQL 任务上直接跑到 `100%`，在 Countdown 算术推理上接入自研 `PagedRolloutEngine`（COW Fork + Metal MSL PagedAttention）后，不仅把 64 路 GRPO Rollout 提速 **`3.25×`**、峰值 KV 槽位省下 **`63.2%`**，还把同等 90 秒时间预算下的组内零方差死组率压低 `21.9pp`，`Pass@1` 推到 **`60.0%`**。

两个系统不是“谁替代谁”的竞争关系，而是各守半壁江山：
- **`llm-system`** 代表 **System-2 生成与底层基础设施**：面对开放输出空间（写代码、写 SQL、长思维链推理、多步验证），核心课题是把自回归解码的 KV 显存、Rollout 吞吐与 RLVR 稳定训练做到极致；
- **`NanoJev`** 代表 **System-1 判别与原子规划**：面对有限结构化决策（路由、风控门禁、局部动作打分），核心课题是砍掉自回归脆弱性、拿校准概率，并把确定性状态追踪与搜索交还给代码。

---

## 四、业界参考坐标：System-1 决策模型落在技术版图的哪里？

把视野拉远到整个 AI Infra 演进史，NanoJev 并非孤立的巧思，而是四条成熟技术脉络在 2025–2026 年交汇的产物：

### 1. System-1 原生决策模型与评测基准
TypeSafe AI 推出的 **Jev** 率先将“面向软件而非面向人类对话的 System One 模型”产品化，配套提出 **RLCD**（*Reinforcement Learning for Calibrated Decisions*），直接以概率校准质量而非文本流畅度作为强化学习目标。随后开源社区衍生出 **NanoJev**、面向任务的 **JevHarness**，以及 2026 年 10 月发表的 **System1-Arena**（`arXiv:2610.21244`）——在 9.2 万+ 类型化决策题与闭环交互环境中系统回答“哪些决策可以放心交给 System-1，哪些必须留给慢思考推理模型”。其核心结论与我们的本地实验高度一致：在非长链条推理的分类、分诊、路由任务上，System-1 模型能在极低延迟下追平甚至超越快档位闭源大模型并提供更好的概率校准，但在开放式多步规划中仍需 System-2 或外部搜索外壳协同。

### 2. 受限解码（Constrained Decoding） vs 判别式集合头
此前工程界解决 LLM 结构化输出的主流方案是**受限解码（Constrained Decoding）**，例如 **Outlines** 与 **XGrammar**（Dong et al., 2024，已深度集成至 vLLM / SGLang）：通过将上下文无关文法（CFG）预编译为词表掩码，在每一步解码时屏蔽非法 Token，以接近零的额外开销保证输出 100% 符合 JSON Schema。但受限解码只解决了“语法合法”，并未消除逐 Token 串行解码、选项顺序偏置和概率未校准问题。NanoJev 走的是另一条彻底的判别式路线——把结构化选项前置到输入侧，再借鉴 **DeepSets**（Zaheer et al., NeurIPS 2017）与 **Set Transformer**（Lee et al., ICML 2019）的置换等变思想，用极轻的 `SetAttention` 残差头在候选集合内做一次比较，直接给出联合校准分布。

### 3. 模型路由与级联（Model Routing & Cascades）
在大模型成本治理领域，从 **FrugalGPT**（Chen et al., 2023）、**RouteLLM**（Ong et al., 2024，基于偏好数据训练强弱模型路由器）到我们在前文 [解剖 LOTUS 语义算子引擎](/2026/12/12/lotus-source-architecture-experiments-and-data-infra-evolution/) 中深度实测过的 **LOTUS Model Cascades**，整个级联体系成败的命门都系在一件事上：**代理模型的置信度分数是否单调、连续且校准良好**。前文 LOTUS 实测中，我们亲眼见过当代理模型输出极端两极化（接近 0/1）时，统计学双阈值会直接坍缩失效。NanoJev 这类以交叉熵与 Brier 校准为原生训练目标的 System-1 小模型，恰好补上了模型级联里最缺的那块“高质量本地代理器”拼图。

### 4. 共享前缀注意力与推理系统优化
我们在 M4 Pro 上实测出的 `~20 ms/path` 线性扩展瓶颈，在工业界其实早有成熟的算子与调度解法：
- **Hydragen**（Juravsky et al., 2024）将共享前缀的注意力分解为“共享前缀批处理矩阵乘 + 独立后缀注意力”，把受限于显存带宽的矩阵-向量乘转化为算力密集的矩阵-矩阵乘；
- **FlashInfer Cascade Inference** 通过分层共享 Prefix KV 与 Suffix KV 的融合算子，专门加速 Tree-of-Thoughts 与多候选并行打分；
- **SGLang RadixAttention**（2024）与我们在 [从侵入式缓存到 LLM KV Cache 演进](/2026/11/18/intrusive-cpp-cache-and-llm-kvcache-evolution/) 中梳理的 **Radix Tree / Paged KV 前缀复用**，则从引擎调度层自动复用所有分支的公共前缀。

一旦把这些成熟技术接到 NanoJev 上，同一 `State + Question` 下评 64 个候选的计算复杂度就会从 \(O(K \cdot (L_{\text{prefix}} + L_{\text{cand}}))\) 断崖降至 \(O(L_{\text{prefix}} + K \cdot L_{\text{cand}})\)——对包含上千 Token 上下文的长状态路由场景，这是数量级的吞吐跃升。

---

## 五、架构思考与下一步演进

把 NanoJev 完整拆解、移植、跑通 E2E 并与 `llm-system` 对拍之后，有三点思考值得沉淀为后续的工程指南：

1. **别把小模型当成“缩小版聊天机器人”**：0.6B 模型在开放自回归生成里很容易同时被格式、长程记忆和幻觉拖垮；但只要把问题重塑为**校准过的局部概率直觉 + 确定性代码外壳**，它就能在普通笔记本的 24 GB 内存里以百毫秒级延迟稳定干重活。工程上真正稀缺的能力，往往不是把所有活都扔给一个超大模型，而是划清“哪里该用神经网络输出概率，哪里该用确定性数据结构兜底”的边界。
2. **零样本排对序只是起点，域内软蒸馏与温度校准才是生产门票**：在我们的 `system1_router.py` 实测里，游戏权重已经能把 3 个研发场景的正确工具排到第一，却无法靠阈值可靠区分高危 PR 和 README 错别字。要让 System-1 真正接管线上分流，必须算清一笔**选择性升级（Selective Escalation）的物理延迟账**：设 System-1 单次前向耗时 \(T_{\text{sys1}}\)，慢速 System-2 推理耗时 \(T_{\text{sys2}}\)，有比例 \(r \in [0, 1]\) 的低置信样本升级给 System-2，则混合系统的期望延迟为：

$$T_{\text{hybrid}} = T_{\text{sys1}} + r \cdot T_{\text{sys2}}, \qquad \text{产生净加速的必要条件：} r < 1 - \frac{T_{\text{sys1}}}{T_{\text{sys2}}}$$

代入实测 4 路径耗时 \(T_{\text{sys1}} \approx 80\text{ ms}\) 与典型 \(T_{\text{sys2}} \approx 1,500\text{ ms}\)：只要经过域内 Teacher 软标签蒸馏与独立验证集上的**温度缩放（Temperature Scaling）** \(p_i(T) = \text{softmax}(z'_i / T)_i\)，把分布熵压实并让至少 `70%` 常规请求在快路径高置信放行（\(r \le 0.30\)），端到端平均延迟就能从 `1,500 ms` 压到 **`~530 ms`（`2.8×`）**，同时把真正棘手的 `30%` 灰区稳妥交给慢模型兜底；相反，若像未校准零样本那样把 `README 拼写修复` 也打成 `0.8386` 升级概率，\(r\) 会飙近 `1.0`，快路径就沦为了纯额外开销。
3. **打通 `labs/llm-system` 与 `labs/nanojev` 的双向闭环**：这两个实验台在同一个代码库里刚好互补。下一步最具工程含金量的两件事，一是把 `llm-system/engine` 已验证的 **Paged KV + COW Fork / Radix Cache** 接入 NanoJev 的多候选并行前向，把 64 路延迟从线性 `1.29s` 压到共享前缀的亚秒级；二是做一场严格拉齐考场的对照实验——把 `llm-system` 的 `Qwen3-0.6B` 也装进 `UnifiedMazeEnv` 的单步外壳，在相同脚手架下纯测「自回归单步生成 vs 判别式 `SetAttention` 头」的延迟、碰撞率与样本效率。
4. **从软件路由迈向具身智能的双系统同构**：跳出纯软件场景再看一层，NanoJev 展现的 **“低延迟局部直觉（System-1） + 确定性搜索/安全外壳 + 慢速深思（System-2）升级”** 恰恰与今天具身智能（Embodied AI）最前沿的**双系统 VLA 架构**（例如 5–10 Hz 的慢速视觉语言规划器配 50–200 Hz 的快速 Action Expert 动作块执行，外加确定性运动学与碰撞安全护栏）完全同构。无论是在 8×8 迷宫里避免死胡同，还是在物理世界里让机械臂稳住 100 Hz 实时控制环路，核心工程问题都是同一道：**把神经模型的概率直觉装进确定性边界与可观测延迟预算里**。

---

## 附录：实验环境与源码基线

- **实测硬件与运行时**：Apple M4 Pro（arm64）、24.0 GB 统一内存、macOS 15.5；独立 `uv` 环境 Python `3.12.13`、PyTorch `2.15.0`（`mps: True`）、Transformers `5.27.1`、Safetensors `0.8.0`。
- **NanoJev 源码与权重基线**：上游仓库 `TianyuCodings/NanoJev` 基线提交 `45b6292`，本地 Fork 适配分支 `feat/macos-mps-support`；公开权重 `C-Tianyu/NanoJev`（tag `unified-games-v1`，底座 `Qwen/Qwen3-0.6B` 提交 `c1899de`，`best.safetensors` 2.39 GB FP32）。
- **本地实验台与复现入口**：构建调度、E2E 校验套件、Maze/Snake 闭环脚本与 System-1 路由应用均沉淀于 `xlab/labs/nanojev/`（`make setup` / `make download-model` / `make serve` / `make e2e` / `make e2e-games` / `make demo-router`）；对照用的自回归与 RLVR 数据来自同仓 `xlab/labs/llm-system/`。
