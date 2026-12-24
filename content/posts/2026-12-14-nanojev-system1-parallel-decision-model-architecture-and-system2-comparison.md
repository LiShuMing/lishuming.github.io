---
title: "NanoJev 并行 System-1 决策模型剖析：零解码架构、Apple Silicon 实机验证与 System-2 范式对照"
slug: "nanojev-system1-parallel-decision-model-architecture-and-system2-comparison"
date: 2026-12-14T14:10:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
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

假设你正在写一个自动化研发 Agent 或线上风控流水线。每条请求进来，系统都要同时做三件判断：这次变更要不要升级人工深审（是非判断），从动态变化的 8 个专业工具里挑一个（多路路由），再给严重度打 0 到 2 分的等级。

如果按今天最顺手的做法，把状态和选项拼成一段 Prompt 发给自回归大语言模型（Autoregressive LLM），让它吐一段 JSON，跑不了多久就会遇上一连串拧巴的问题。明明只要 1 bit 的布尔值，模型也得在十几万词表里逐 Token 采样，偶尔顺手多包一层 Markdown 代码块或半句解释，下游解析就报错。把多选题的 A/B/C/D 顺序打乱重排，模型的偏好还会跟着位置漂移（Position Bias）。

更棘手的是概率和扩展成本。单点采样只吐一个字符串，哪怕硬抠选项字母首 Token 的 Logits，也很难拿到整个候选空间校准良好的概率分布，也就没法放心写一条“置信度低于 0.7 就升级慢模型”的工程门禁。要是同一状态下挂了几十个动态候选或并行问题，串行调用延迟太高，硬拼进一个长上下文又会互相干扰。

以 TypeSafe 推出的 Jev 以及开源极简复刻项目 [NanoJev](https://github.com/TianyuCodings/NanoJev) 为代表的 System-1 决策模型（System One Model），干脆换掉了输出范式。它不再逐字生成文本，而是把“状态 + 问题 + 动态候选集”送进 0.6B 级底座。靠零自回归解码（0 output-token decoding）的单次前向，模型直接吐出类型安全的完整概率分布。

为了摸清这套路子在本地工程里的真实成色，我在 Apple M4 Pro 上完成了 NanoJev 的 Fork 适配和独立构建环境。接着我拿官方 2.39 GB 权重（`unified-games-v1`）跑完了端到端验证和本地路由实验，并把它与手头同样基于 `Qwen3-0.6B` 的自回归推理与 RLVR 实验台（`xlab/labs/llm-system`）摆到同一张台面上，做了一次细致的横向对照。

---

## 一、NanoJev 核心原理：把“做决策”从生成改造成集合判别

如果最直接地改一个 0.6B 语言模型来做分类，大多数人的第一反应是在末尾接一个固定维度的分类头 `Linear(hidden, N)`。可这条路放进软件工程很快走不通：真实的路由目标、候选动作和评估维度一直在变。今天有 4 个工具，明天新增了 2 个；迷宫里这一步有 3 个未探索方向，下一步可能只剩 2 个。固定分类头既接不住动态候选数 \(K\)，也看不懂新选项的自然语言描述。

NanoJev 的拆法很利落：把每个候选选项的自然语言描述直接编进输入路径里，让主干分别提取语义，再接一个轻量决策头在候选集合上互相看一眼、统一打分。不管把候选选项的顺序怎么打乱，每个选项拿到的分数都只跟它自己和同场对手的内容有关，不会因为排在前面就占便宜——这种性质叫置换等变（Permutation-Equivariant）。整个编码、SetAttention 与原子规划闭环可以打开[交互式架构视图](/diagrams/ai-nanojev-parallel-decision-architecture.html)逐步查看。

![NanoJev 并行 System-1 决策架构与原子规划闭环](/images/diagrams/ai-nanojev-parallel-decision-architecture.svg)

### 1.1 三种类型安全原语与 Leaf Path 独立编码

NanoJev 在 `scripts/predict_toy_decisions.py` 里定了一套严格的请求契约 `{"states": [{"id", "state", "questions": {...}}]}`，把所有软件决策收敛成三种原生类型：

- **`boolean`（二元命题）**：可选附带 `false` / `true` 判据，返回 `[P(false), P(true)]` 与 `p_true`；
- **`choice`（动态多选）**：支持 2 至 255 个具名候选（选项 ID 与描述均作为语义输入），返回每个候选的完整概率分布与 `choice`；
- **`score`（有序评分）**：支持 2 至 10 个有序等级描述，返回各等级概率分布、argmax `level` 以及期望分 \(\sum_{i} i \cdot p_i\)。

关键动作发生在编码函数 `prepare_examples` 里：对每个问题的每一个候选，系统都会单独拼出一条叶子路径（Leaf Path）：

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

这么拼带来两条很稳的工程不变量。第一，传输 ID 和内容完全隔离：请求的 `state.id` 与问题键名 `qid` 根本不进 Token 序列。随便重命名 ID，或者在同一次请求里增删重排其他无关问题，现有候选的叶子 Token 序列逐字节不变，前向计算也不存在跨问题 Attention。第二，候选位置偏置自然消失。`choice` 的每个候选各自成路、各自过 Backbone，打乱选项顺序不会改变任何一条路径的输入。`score` 的每个等级也不带索引号和相邻等级文本，防止模型死记位置而不是理解语义。

不过源码里也把当前原型的性能留白写在了明面上。同一 `State + Question` 下如果有 \(K\) 个候选，现在的实现是把公共前缀原封不动拼 \(K\) 份，打包成普通 Batch 塞进 Backbone，返回元数据里直接标着 `prefix_sharing: false`。共享前缀 KV Cache 和树状注意力（Tree Attention）还挂在仓库 Roadmap 里，后面的 M4 Pro 延迟实测会非常诚实地画出这条线性代价曲线。

### 1.2 `DecisionModel` 结构：0.6B Backbone + 置换等变 `SetAttention`

翻开 `scripts/train_toy_decisions.py`，整个 `DecisionModel` 不到 60 行标准 PyTorch 代码，没有任何自定义 CUDA 算子：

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

一次前向传播顺着四步走完：

1. **并行特征提取**：把当前 Batch 中所有问题的全部叶子路径打包，送进拆掉 LM Head 的 `Qwen3-0.6B` 主干（`use_cache=False`, `attn_implementation="sdpa"`），取出每条路径最后一个有效位置（`lengths - 1`）的隐状态向量 \(h \in \mathbb{R}^{d}\)。
2. **基础标量打分**：经过 `LayerNorm(h)` 和 `Linear(d, 1)`，给每条路径算出一个基础 Logit \(z_j\)。对 `boolean` 题更省事，只构造 1 条语义路径、算出 1 个标量 \(z\)，再拼成二元 Logits \([0, z]\)，数学上等价于直接对命题真值做 Sigmoid。
3. **候选集合交互（`SetAttention` 残差头）**：各走各路虽然消掉了位置偏置，可单看一条候选时，模型并不知道同场竞争的其他对手有多强。所以对 `choice` 题，NanoJev 把该题下 \(K\) 个候选的表征 \(h_j\) 各自拼上候选数对数 \(\log(K)\)，投影到 128 维后做一层 4-Head 无位置编码的自注意力（用 `key_padding_mask` 盖住填充位）。接着经 \(\tanh(u + \text{mixed})\) 和零初始化的 `set_output` 线性层吐出残差 \(\Delta z_j\)，加回基础分 \(z'_j = z_j + \Delta z_j\)。因为这层自注意力不吃序列位置，整个头对候选顺序严格满足置换等变；而末层全零初始化让微调起步时平滑退化回独立打分，不会一上来就把预训练表征冲乱。
4. **类型化概率归一化**：把无效候选位置填 `-1e9` 屏蔽掉，再统一做 Softmax，直接返回完整概率分布，全程零自回归解码步。

### 1.3 训练目标与“原子规划（Atomic Planning）”思想

看清前向结构后，训练目标也很直观。NanoJev 在完整问题上算交叉熵损失：

$$\mathcal{L} = -\sum_{j=1}^{K} t_j \log \text{softmax}(z')_j$$

这里的目标分布 \(t\) 既可以是专家动作的硬标签（One-hot），也可以是教师模型（比如 Jev API）吐出的完整软概率分布（Soft Target Distillation）。软标签能把“哪些选项之间其实很接近”这类不确定性信息完整留下来。仓库还实现了直接惩罚过度自信误差的 Brier / TD-Brier 校准目标，以及按任务权重分层的混合采样。官方 `unified-games-v1` 权重基于 `Qwen/Qwen3-0.6B`（`c1899de`），在 A100 80GB 上用 FP32 参数存储加 BF16 前向 Autocast 全参微调 400 步（Backbone 学习率 `1e-5`，决策头学习率 `1e-4`）。它一共混合训练了 10,893 条有效样本，覆盖 Maze 1/3、Snake 1/3、ViZDoom Basic 1/6 和 ViZDoom Predict Position 1/6。

不过更值得留意的，其实是仓库在 `docs/ATOMIC_PLANNING.md` 里反复强调的**原子规划（Atomic Planning）**思路。它不强迫一个 0.6B 小模型一眼看完整个 50×50 迷宫并一次性吐出全局路线，而是把复杂控制拆成两半：模型提供可校准的局部概率直觉，外部代码包一层确定性搜索外壳。模型每步只看 5×5 局部视野和紧凑的边记忆掩码，给当前几个未试方向打概率。外面的确定性代码则负责记下走通的开边和撞过的死墙；一旦走进死胡同，直接用 BFS 沿着已走通的安全边退回最近的未探索前沿。

---

## 二、Apple Silicon 工程适配与端到端实机验证

### 2.1 为什么原版不能在 Mac 上开箱即跑，以及最小适配方案

从代码结构看，`DecisionModel` 核心网络没有任何 CUDA 定制算子，2.39 GB 的 FP32 权重放进 24 GB 统一内存的 Apple M4 Pro 里也绰绰有余。但拉下代码直接跑，还是被入口脚本里的几处 CUDA 硬编码拦了下来：

- `scripts/predict_toy_decisions.py` 在构造 `DecisionPredictor` 时直接拦截了非 CUDA 设备（`if device.type != "cuda" or not torch.cuda.is_available(): raise ValueError(...)`），后面紧跟着调用 `torch.cuda.set_device`、`torch.cuda.is_bf16_supported()`、`torch.backends.cuda.matmul.allow_tf32 = False` 以及写死的 `torch.autocast("cuda", ...)`；
- README 默认启动命令带的 `--disable-native-triton` 会导入 `torch._native.triton_utils`，在非 CUDA 平台直接报错；
- `scripts/serve_decisions.py` 没暴露 `--device` 参数，`scripts/evaluate_unified_checkpoint.py` 和 `train_unified_games.py` 里也散落着不少 `torch.cuda.*` 直接调用。

于是我在自己的 Fork 仓 `feat/macos-mps-support` 分支上做了最小跨平台改造，同时保持 CUDA 路径原样兼容。首先新增 `resolve_device()` 和 `resolve_precision()`：让 `--device auto` 按 `cuda:0` → `mps` → `cpu` 自动探测，`--precision auto` 在支持 BF16 的 CUDA 卡上沿用 `bf16`，在 MPS 和 CPU 上默认用数值最稳妥的 `fp32`。接着把 `torch.cuda.*` 设置和 `--disable-native-triton` 全部收进 `device.type == "cuda"` 分支里，并把推理和评测中的 `autocast("cuda", ...)` 改成按实际 `device.type` 动态构造，`fp32` 时走 `contextlib.nullcontext()`。最后在 `xlab/labs/nanojev/` 里用 `uv` 搭好独立 Python 3.12 环境与 `Makefile` 入口，涵盖权重断点续传下载、HTTP 契约校验、游戏闭环 E2E 和本地路由器示例。

### 2.2 全链路 E2E 校验、数值对拍与批处理扩展性

改造完之后，我在 Apple M4 Pro（24 GB 统一内存，macOS 15.5，PyTorch 2.15.0 `mps: True`）上加载官方 `unified-games-v1` 权重启动本地常驻服务。权重加载耗时 10.18 s，6 组端到端校验一次全部跑绿：

| 校验项 | 结果 | 实测关键指标 |
| :--- | :---: | :--- |
| 健康检查 & Web 静态路由 | **PASS** | `/api/health` 及 4 个前端演示页全 200；路径穿越 `/../.env` 返回 404 |
| 重复请求确定性 | **PASS** | 同请求二次调用 `max_abs_prob_delta = 0.0`，`autoregressive_decode_steps = 0` |
| `choice` 选项置换不变性 | **PASS** | 反转 4 候选顺序后选中项不变，逐项概率最大偏差 **`0.0`** |
| 传输 ID 隔离性 | **PASS** | 重命名 `state.id` 与 `qid` 后概率最大偏差 **`0.0`** |
| 异常与安全护栏 | **PASS** | 空 `states`、重复 JSON 键、跨源 `Origin`、超 255 候选全部返回 400 |
| **MPS vs CPU 数值对拍** | **PASS** | 三原语 argmax **100% 一致**，`max_abs_prob_diff = 1.49e-7`；同 8-path 请求 MPS **169.5 ms** vs CPU **710.6 ms**（**MPS 快 4.2×**） |

紧接着我测了不同 Batch 规模在 MPS FP32 下的延迟扩展性，每档做 1 次预热加 3 次计时取均值：

| 批处理规格 | States | Questions | Candidate Paths | HTTP 均值 (ms) | Server 均值 (ms) | 单路径均摊 (ms/path) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 题 4 选 1 | 1 | 1 | 4 | 80.24 | 79.06 | 19.76 |
| 1 状态三原语并行 | 1 | 3 | 8 | 170.78 | 169.52 | 21.19 |
| 4 状态批量并行 | 4 | 12 | 32 | 642.07 | 640.80 | 20.03 |
| 8 状态批量并行 | 8 | 24 | 64 | 1289.44 | 1288.42 | 20.13 |

这组数据很直白。从 4 条路径扩到 64 条路径，单路径均摊耗时一直钉在 `~20 ms/path` 上下，几乎没有摊薄。这正好印证了前面源码里标明的 `prefix_sharing: false` 代价：同一个 `State + Question` 前缀被原样算了 \(K\) 遍，Batch 放大 16 倍也没吃到任何前缀复用红利。

### 2.3 真实闭环游戏 E2E 与本地 System-1 路由应用

协议校验过关后，我直接拿 NanoJev 官方的 `UnifiedMazeEnv` 和 `UnifiedSnakeEnv` 模拟器，按训练时的 `POLICY_QUESTION` 闭环调本地 MPS HTTP 服务，跑了 8 局真实游戏：

| 任务 | 测试规格 | 通关率 | 步数与碰撞特征 | 累计模型调用 | 平均单步延迟 |
| :--- | :--- | :---: | :--- | :---: | :---: |
| **Maze** | 6×6 `corridor` / `tree`、8×8 `loops` / `random_obstacle`（4 拓扑全覆盖） | **4/4 (100%)** | 7 / 10 / 21 / 66 步；碰撞 1 / 4 / 7 / 20 次 | 81 | **424.6 ms** |
| **Snake** | 6×6 & 8×8（目标吃 2–3 个食物） | **4/4 (100%)** | 13 / 9 / 14 / 27 步；**0 死亡碰撞** | 63 | **320.2 ms** |

顺着同一个 HTTP 接口，我还写了一个本地工程示例 `system1_router.py`。脚本把生产表 `DROP COLUMN` PR、推理 Worker OOM 告警和 README 拼写修复打包进 1 次前向（3 states / 9 questions / 24 paths）。整个请求在 MPS 上耗时 867.0 ms，0 解码步：

| 工程场景 | 零样本 `choice` 路由 | 置信度 / Margin | 零样本 `severity` (0–2) | 零样本 `escalate_gate` |
| :--- | :--- | :---: | :---: | :---: |
| 生产表 `DROP COLUMN` PR | **`schema_guard`**（Top-1 命中） | 0.3278 / +0.0923 | level 2（期望 1.318） | 0.7951 |
| 推理 Worker OOM CrashLoop | **`memory_oom_diagnose`**（Top-1 命中） | 0.3125 / +0.0708 | level 1（期望 1.003） | 0.7744 |
| README 拼写修复 | **`docs_linter`**（Top-1 命中） | 0.3328 / +0.0889 | level 1（期望 1.135） | 0.8386 |

单条 SQL 倾斜排查路由（4 路径）只花了 `140.4 ms`，以 `0.5744`（领先次优 `+0.3543`）命中 `sql_diag`。不过上面这张表也老老实实暴露了一个现实问题。因为 `unified-games-v1` 只在游戏策略数据上微调过（`outcome_questions = 0`），底层 `Qwen3-0.6B` 虽然留住了不错的零样本排序能力（3/3 路由排第一），但 4 选 1 的分布熵仍高达 `~1.98 / 2.00 bits`。更明显的是，`README 拼写修复` 这种低风险任务在未校准的 `boolean` 门禁上也拿到了 `0.8386` 的高升级概率。这说明零样本排对序不等于概率已经校准，真要拿 System-1 做生产级自动放行门禁，域内软标签蒸馏和温度校准这一步省不掉。

---

## 三、同底座深度对照：为何 NanoJev 的 Maze 是 100%，而 `llm-system` 只有 17.25%？

有意思的对照来了。在同一个 `xlab` 仓库里，我还有另一套基于 `Qwen3-0.6B` 的实验台 `labs/llm-system`。里面装着手写 Paged KV 推理引擎 `engine/`、真实模型 LoRA SFT/GRPO 后训练 `training/`、Serving×RLVR 融合桥接 `bridge/` 以及底层算子对拍 `mechanisms/`。巧的是，`llm-system/training` 里恰好也跑过三轮 Maze 迷宫实验（4×4 最短解 SFT、3×3 课程学习、一题多解加 GRPO）。可最好成绩一直卡在 `pass@1 = 17.25%`（4×4 SFT 为 `16.0%`，Base 为 `0%`）。

同样的 `Qwen3-0.6B` 底座、同样的迷宫题材，为什么 NanoJev 在 8×8 上能跑出 `100%`，`llm-system` 在 4×4 上却卡在 `17.25%`？这两个系统到底该怎么比（可以打开[System-1 × System-2 混合交互视图](/diagrams/ai-system1-vs-system2-hybrid-architecture.html)查看快慢双轨分工与融合路径）？

![System-1 (NanoJev) 与 System-2 (llm-system) 双轨对照及融合路径](/images/diagrams/ai-system1-vs-system2-hybrid-architecture.svg)

把两边的代码和评测规则摊开看，答案其实很清楚。两边的裸通关率不能直接横比，因为考场规则、容错机制和训练信号量级完全不同；但也恰恰是这套差异，把“System-1 判别加外壳”与“System-2 自回归生成”的边界照得很透亮：

| 对比维度 | NanoJev (`labs/nanojev`) | `llm-system/training`（原 `reasoning-lab`） |
| :--- | :--- | :--- |
| **任务协议** | **闭环单步选择（Closed-loop）**：每步从当前 2–4 个未试方向里选 1 步 | **开环整条规划（Open-loop）**：看一眼 4×4 ASCII 网格，一口气吐出整条 6 步动作串 |
| **容错与外部代码** | **允许撞墙 + 边记忆 + 确定性 BFS 前沿重定位**（8×8 `random_obstacle` 撞墙 20 次仍通关） | **零容错、无工具**：任何一步撞墙当场判 `wall` 死亡（59.2% 的失败死在第 1–2 步） |
| **输出空间** | 2–4 个合法候选动作并行打分，**零格式错误** | 151,936 词表自回归生成；Base 800/800 全死在 `format`，SFT 陷入“4×4 恒吐 6 字符”长度模板 |
| **训练投入与信号** | **全参微调（0.6B）** + `SetAttention`；10,893 样本 + **教师 Jev 软概率密集蒸馏**；A100 400 步 (`batch=24`) | **LoRA rank=16（~1.7% 参数）**；每题仅 4 Token 硬标签；单机 MPS 200 步 SFT + 100 步 GRPO（dev 上 78% 题全错无组内方差梯度） |
| **实测表现** | 6×6 & 8×8 闭环 **4/4 (100%)**；**剥离外壳后的单步判断裸准确率 75%–78%** | 4×4 开环 Maze **`17.25%`**；但同框架下 SQL SFT **`100%`**，Countdown GRPO **`60.0% Pass@1 / 70.0% Pass@4`** |

这里还藏着一笔吻合度高得让人会心一笑的数学账。NanoJev 官方在 `ATOMIC_PLANNING.md` 里专门测过“不让外部外壳救场、只看模型单步安全判断”的裸准确率，在固定路线评测集上大约是 `75%–78%`。如果把一个单步准确率 \(p \approx 0.75\) 的策略，直接放进 `llm-system` 的 4×4 开环零容错考场，要求它没有任何反馈连续走对 6 步，联合成功率正好是：

$$0.75^6 \approx 17.8\%$$

这个数字和 `llm-system/training` 实测出来的 `16.0%–17.25%` 几乎严丝合缝。把前面测到的线性路径耗时和这条开环指数衰减画在同一张对照图里，System-1 架构的工程短板和闭环优势一目了然：

![NanoJev 实测定量分析：无前缀共享的线性扩展代价与开环指数衰减 vs 闭环原子规划边界](/images/diagrams/ai-nanojev-empirical-scaling.svg)

换句话说，`llm-system` 的 `17.25%` 不是框架写差了，而是诚实量出了无 CoT 的 0.6B 模型在单次开环生成里做二维图搜索的容量上限。同一套 `llm-system` 框架在规则可组合的 SQL 任务上直接跑到了 `100%`。在 Countdown 算术推理上接进自研 `PagedRolloutEngine`（COW Fork 加 Metal MSL PagedAttention）后，它把 64 路 GRPO Rollout 提速 `3.25×`、峰值 KV 槽位省下 `63.2%`。同等 90 秒预算下的组内零方差死组率随之压低 `21.9pp`，`Pass@1` 也推到了 `60.0%`。

所以两个系统根本不是谁替代谁，而是各守各的战场。`llm-system` 代表 System-2 生成和底层基础设施：面对写代码、写 SQL、长思维链推理这类开放输出空间，关键是把自回归解码的 KV 显存、Rollout 吞吐和 RLVR 稳训打磨到位。`NanoJev` 代表 System-1 判别和原子规划：面对路由、风控门禁、局部动作打分这类有限结构化决策，关键是去掉自回归格式脆弱性、拿到校准概率，把确定性状态追踪和搜索交还给代码。

---

## 四、业界参考坐标：System-1 决策模型落在技术版图的哪里？

把视线往外拉远一点，NanoJev 并不是冒出来的孤立小巧思，而是四条已经跑通的技术脉络在 2025–2026 年交汇出来的产物。

### 1. System-1 原生决策模型与评测基准

TypeSafe AI 推出的 Jev 率先把“面向软件而非面向人类聊天”的 System One 模型做成产品。配套提出的 RLCD（*Reinforcement Learning for Calibrated Decisions*），直接拿概率校准质量而不是文本流畅度做强化学习目标。随后开源社区衍生出 NanoJev、面向任务的 JevHarness，以及 2026 年 10 月发布的 System1-Arena（`arXiv:2610.21244`）。这套评测在 9.2 万+ 类型化决策题和闭环交互环境里，系统回答了哪些决策可以放心交给 System-1、哪些必须留给慢思考模型。它的结论和我本地跑出来的很一致：在非长链推理的分类、分诊和路由上，System-1 能用很低延迟追平甚至超过快档位闭源大模型，校准也更好。但一旦遇到开放式多步规划，还是得靠 System-2 或外部搜索外壳兜住。

### 2. 受限解码（Constrained Decoding） vs 判别式集合头

以前工程上解决 LLM 结构化输出，主流手段是受限解码（Constrained Decoding）。典型代表 Outlines 和 XGrammar（Dong et al., 2024）现已深度集成进 vLLM 和 SGLang。它们的思路是把上下文无关文法（CFG）预编译成词表掩码，每生成一步就挡掉不合法的 Token，用接近零的额外开销保证输出 100% 符合 JSON Schema。

可受限解码只管住了语法合法，逐 Token 串行解码、选项顺序偏置和概率未校准三个老毛病还在。NanoJev 走的是另一条纯判别式路线：把结构化选项前移到输入侧。它借用 DeepSets（Zaheer et al., NeurIPS 2017）和 Set Transformer（Lee et al., ICML 2019）的置换等变思路，用极轻的 `SetAttention` 残差头在候选集合内部比较一次，直接吐出联合校准分布。

### 3. 模型路由与级联（Model Routing & Cascades）

在大模型成本控制里，FrugalGPT（Chen et al., 2023）和 RouteLLM（Ong et al., 2024，基于偏好数据训强弱模型路由器）都走级联思路。我前文[解剖 LOTUS 语义算子引擎](/2026/12/12/lotus-source-architecture-experiments-and-data-infra-evolution/)里实测过的 LOTUS Model Cascades 也是同一路线。整套体系能不能省钱又保准，命门都压在一件事上：代理模型吐出来的置信度分数到底是不是单调、连续且校准良好的。前面测 LOTUS 时我亲眼见过，一旦代理模型的输出极端两极化（挤在 0 和 1 两头），统计学双阈值会直接失灵。NanoJev 这类天生拿交叉熵和 Brier 校准当训练目标的 System-1 小模型，刚好补上了模型级联里最缺的那块本地代理器拼图。

### 4. 共享前缀注意力与推理系统优化

前面在 M4 Pro 上测出来的 `~20 ms/path` 线性扩展瓶颈，在推理系统界其实早有成熟解法。Hydragen（Juravsky et al., 2024）把共享前缀注意力拆成“共享前缀批处理矩阵乘 + 独立后缀注意力”，把受显存带宽限制的矩阵-向量乘变成算力密集的矩阵-矩阵乘。FlashInfer Cascade Inference 则用分层共享 Prefix KV 与 Suffix KV 的融合算子，专门加速 Tree-of-Thoughts 和多候选并行打分。到了引擎调度层，SGLang RadixAttention（2024）以及我在[从侵入式缓存到 LLM KV Cache 演进](/2026/11/18/intrusive-cpp-cache-and-llm-kvcache-evolution/)里拆过的 Radix Tree / Paged KV 前缀复用，也能自动复用各分支的公共前缀。

一旦把这些成熟算子接进 NanoJev，同一 `State + Question` 下评 64 个候选的计算量就会从 \(O(K \cdot (L_{\text{prefix}} + L_{\text{cand}}))\) 骤降到 \(O(L_{\text{prefix}} + K \cdot L_{\text{cand}})\)。在带着上千 Token 上下文的长状态路由场景里，这一下就能把吞吐抬上一个量级。

---

## 五、架构思考与下一步演进

把 NanoJev 从头拆解、移植、跑通 E2E，再和 `llm-system` 摆在一起对拍完，有四点工程体会挺值得留下来。

**第一，别把小模型当成“缩小版聊天机器人”。** 0.6B 模型放进开放自回归生成里，很容易被格式错误、长程遗忘和幻觉一起拖垮。可只要把问题重塑成“校准过的局部概率直觉 + 确定性代码外壳”，它在普通笔记本的 24 GB 内存里也能以百毫秒级延迟稳稳干重活。工程上真正稀缺的，往往不是把所有任务都扔给一个超大模型，而是划清哪里该让神经网络出概率、哪里该让确定性数据结构兜底。

**第二，零样本排对序只是起点，域内软蒸馏和温度校准才是上线门票。** 在 `system1_router.py` 的实测里，游戏权重已经能把 3 个研发场景的正确工具排第一，却分不清高危 PR 和 README 错别字的升级门槛。要让 System-1 真正接管线上分流，得先算清一笔选择性升级（Selective Escalation）的物理延迟账。设 System-1 单次前向耗时 \(T_{\text{sys1}}\)，慢速 System-2 推理耗时 \(T_{\text{sys2}}\)，低置信升级比例为 \(r \in [0, 1]\)，则混合系统的期望延迟为：

$$T_{\text{hybrid}} = T_{\text{sys1}} + r \cdot T_{\text{sys2}}, \qquad \text{产生净加速的必要条件：} r < 1 - \frac{T_{\text{sys1}}}{T_{\text{sys2}}}$$

把实测 4 路径耗时 \(T_{\text{sys1}} \approx 80\text{ ms}\) 和典型 \(T_{\text{sys2}} \approx 1,500\text{ ms}\) 代进去算一笔账就很清楚。只要过一遍域内 Teacher 软标签蒸馏，并在独立验证集上做温度缩放（Temperature Scaling）\(p_i(T) = \text{softmax}(z'_i / T)_i\)，就能把分布熵压实。当至少 `70%` 的常规请求在快路径高置信放行（\(r \le 0.30\)），端到端平均延迟就能从 `1,500 ms` 压到 `~530 ms`（`2.8×`），同时把真正棘手的 `30%` 灰区交给慢模型。反过来，如果像未校准零样本那样，连 `README 拼写修复` 都打成 `0.8386` 升级概率，\(r\) 会逼近 `1.0`，快路径就只剩白加出来的额外延迟。

**第三，打通 `labs/llm-system` 和 `labs/nanojev` 的双向闭环。** 这两个实验台躺在同一份代码库里，正好互补。接下来最值得做的第一件事，是把 `llm-system/engine` 验过的 Paged KV、COW Fork 和 Radix Cache 接进 NanoJev 多候选前向，把 64 路延迟从线性的 `1.29s` 压进亚秒级。第二件事则是做一场拉齐考场的对照实验：把 `llm-system` 的 `Qwen3-0.6B` 也装进 `UnifiedMazeEnv` 的单步外壳，在同一个脚手架下纯测“自回归单步生成 vs 判别式 `SetAttention` 头”的延迟、碰撞率和样本效率。

**第四，从软件路由再看远一点，它和具身智能的双系统架构其实是同构的。** NanoJev 走出的是“低延迟局部直觉（System-1）+ 确定性搜索与安全外壳 + 慢速深思（System-2）升级”。这和今天具身智能（Embodied AI）里的双系统 VLA 架构如出一辙：5–10 Hz 的慢速视觉语言规划器配 50–200 Hz 的快速 Action Expert 动作块执行，外加确定性的运动学与碰撞安全护栏。不管是在 8×8 迷宫里躲死胡同，还是在物理世界里稳住机械臂 100 Hz 实时控制环路，核心工程题都是同一道：把神经网络的概率直觉装进确定性边界和可观测延迟预算里。

---

## 附录：实验环境与源码基线

- **实测硬件与运行时**：Apple M4 Pro（arm64）、24.0 GB 统一内存、macOS 15.5；独立 `uv` 环境 Python `3.12.13`、PyTorch `2.15.0`（`mps: True`）、Transformers `5.27.1`、Safetensors `0.8.0`。
- **NanoJev 源码与权重基线**：上游仓库 `TianyuCodings/NanoJev` 基线提交 `45b6292`，本地 Fork 适配分支 `feat/macos-mps-support`；公开权重 `C-Tianyu/NanoJev`（tag `unified-games-v1`，底座 `Qwen/Qwen3-0.6B` 提交 `c1899de`，`best.safetensors` 2.39 GB FP32）。
- **本地实验台与复现入口**：构建调度、E2E 校验套件、Maze/Snake 闭环脚本与 System-1 路由应用均沉淀于 `xlab/labs/nanojev/`（`make setup` / `make download-model` / `make serve` / `make e2e` / `make e2e-games` / `make demo-router`）；对照用的自回归与 RLVR 数据来自同仓 `xlab/labs/llm-system/`。
