---
title: "两代 VLA 架构拆解与真机消融：从 OpenVLA 256-bin 离散自回归到 LeRobot Diffusion Action Chunking"
slug: "vla-architecture-openvla-to-lerobot-diffusion-action-chunking"
date: 2026-12-20T19:00:00+08:00
lastmod: 2026-12-20T19:00:00+08:00
categories:
  - 具身智能
  - AI Infra
tags:
  - Embodied AI
  - VLA
  - OpenVLA
  - LeRobot
  - Diffusion Policy
  - Flow Matching
description: "从系统延迟、动作表征与控制频率的第一性原理出发，剖析第一代离散自回归 VLA（OpenVLA 7B）的源码边界与量化陷阱，并基于 Apple M4 Pro 上 LeRobot v0.7.2 Diffusion Policy 的 ENV 归一化 A/B、16 组 DDPM/DDIM 与 Action Chunking 真机消融实测，完整推演现代 VLA 走向 Flow Matching 与 500Hz 力控解耦的必然路径。"
draft: false
toc: true
math: true
---

如果你把一个 7B 参数的视觉-语言大模型（VLM）直接接到机械臂的控制环里，让它看一眼摄像头、读一句自然语言指令，再逐个吐出末端执行器的 7 个自由度（\((x, y, z, \text{roll}, \text{pitch}, \text{yaw}, \text{gripper})\)），在最朴素的自回归范式下，很快会同时撞上三堵硬物理墙：

1. **串行解码延迟墙**：机器人操作不是聊天。一个动作需要连续解码 7 个 Token，如果要规划未来 8 步轨迹就得串行跑 56 次自回归前向——在端侧算力上耗时轻易飙到 `460 ms` 以上，机械臂在两帧之间僵直近半秒，根本跟不上接触物理的瞬态变化。
2. **离散量化与离群点坍塌**：为了塞进语言模型词表，连续物理坐标被迫切成 256 个离散桶；一旦数据里混入 1% 的传感毛刺，朴素 `[min, max]` 归一化会把正常动作挤进区区十几个桶里，精度瞬间坍塌 15 倍。
3. **多峰轨迹平均与重采样抖动**：人类演示绕过障碍物时，一半从左边推、一半从右边推。如果模型每一步都重新采样一次单步动作，机械臂会在“向左”和“向右”两个合法模态间来回横跳；反之，如果一次规划太长且完全闭眼执行（开环 1.2 秒），积木稍微打滑旋转就彻底推偏。

过去两年，具身智能（Embodied AI）的 Vision-Language-Action（VLA）架构之所以从第一代 **OpenVLA（离散 256-bin 自回归）** 迅速演进到第二代 **LeRobot / Diffusion Policy / Flow Matching（连续流动作专家 + Action Chunking）**，核心驱动力不是换了个更时髦的论文名词，而是为了逐一击穿这三道物理边界。

本文基于我在 [Xlab `labs/vla-lab`]({{< relref "/projects/xlab" >}}) 中完成的 OpenVLA 源码离线解剖与 Apple M4 Pro（24 GB MPS）上 LeRobot `v0.7.2` 的 16 组受控消融实测，把两代 VLA 的动作表征、采样动力学、执行视野拐点，以及它们和 500 Hz 底层力控与多模态黑匣子数据的边界一次拆透。

![两代 VLA 架构与双系统频率解耦全景：从 OpenVLA 256-bin 离散自回归到 LeRobot 连续流 Action Chunking 与 500Hz 力控黑匣子](/images/diagrams/embodied-vla-two-generations-architecture.svg)

---

## 一、第一代自回归 VLA：OpenVLA 的极简巧思与四道源码边界

OpenVLA 的核心构想极具吸引力：既然大语言模型最擅长“看上下文预测下一个 Token”，那就不要设计单独的动作头，直接把 7-DoF 连续动作离散成 256 个桶，**原位覆写 Llama-2 词表末尾最少用到的 256 个 Token**，把机器人控制完整变成一个标准 VLM 的 Next-Token Prediction 任务。

沿着 OpenVLA 源码（原生 Prismatic 轨 `prismatic/models/vlas/openvla.py` 与 HuggingFace 兼容轨 `prismatic/extern/hf/modeling_prismatic.py`）走一遍前向链路，输入侧用 **DINOv2（ViT-L/14，抓空间几何）+ SigLIP（ViT-SO400M/14，抓高层语义）** 提取倒数第二层的 256 个视觉 Patch，在通道维拼接后经 3 层 `FusedMLPProjector` 投射进 Llama-2 7B 嵌入空间，训练时只在末尾 7 个动作 Token 与 `</s>` 上计算交叉熵损失。

这套设计的优雅之处在于零改动复用全部 LLM 预训练生态（FSDP、LoRA、FlashAttention），但真把 `ActionTokenizer` 和 `predict_action` 拆到行号级，会暴露出四个极容易踩坑的硬工程边界：

### 1.1 覆写词表尾部 256 槽位与 HF 64 倍数对齐陷阱

Llama-2 的 SentencePiece 词表共有 `32,000` 个 Token 且按语料频次排序，末尾 `256` 个槽位（ID `31744..31999`）几乎不会在机器人指令里出现。原位覆写让 `embed_tokens` 和 `lm_head` 维度分毫不差（`prismatic/vla/action_tokenizer.py:13-48`）。

但工程细节藏在 HuggingFace 兼容轨里（`modeling_prismatic.py:503-505`）：训练时为了喂饱 GPU Tensor Core，词表会被 pad 到 64 的倍数（`32,064`）。因此 `OpenVLAForActionPrediction` 解码动作 ID 前，必须先减去 `pad_to_multiple_of`（`32064 - 64 = 32000`），否则动作索引会整体漂移 64 格，输出全变成乱码。

### 1.2 256 个边界点、255 个区间中心与 `+1.0` 越界折叠

`ActionTokenizer` 用 `np.linspace(-1, 1, 256)` 切出 **255 个等宽区间**，单个区间宽度为：

$$\Delta = \frac{2}{255} \approx 0.00784, \qquad \epsilon_{\max} = \frac{\Delta}{2} \approx 0.00392$$

这意味着即便模型预测 100% 完美，256-bin 离散化本身也存在约 `±0.39%` 的量化底噪。更微妙的是边界折叠：当输入动作恰好等于 `+1.0` 时，`np.digitize` 返回索引 `256`（对应 Token ID `31744`），解码时必须经 `np.clip(discretized - 1, 0, 254)` 将其安全折回最后一个区间中心 `+0.99608`；而 `action_token_begin_idx = 32000 - (256 + 1) = 31743` 刻意多减 1，正是为了让训练监控条件 `action_gt > action_token_begin_idx` 严格包含最小动作 Token `31744`。

### 1.3 `[q01, q99]` 分位数归一化：为什么不能用 `[min, max]`？

在 Open X-Embodiment（OXE）跨本体数据集上，遥操作偶发的传感器抖动或急停毛刺极为常见。我们在 `openvla-study/t1_action_tokenizer.py` 里跑了一组受控实测：对正常分布在 `[-0.03, +0.03] m` 的末端位移混入 `1%` 的 `±0.50 m` 离群毛刺：
- 使用朴素 `[min, max]` 归一化时，正常动作被压缩到仅占 **`17 / 256` 个桶**，有效控制分辨率直接坍塌 **15 倍**；
- 改用 OpenVLA 默认的 `[q01, q99]` 分位数截断（`BOUNDS_Q99`，见 `rlds/utils/data_utils.py:76-101`）后，正常动作完整保留 **`255 / 256` 个桶**，同时通过 `zeros_mask` 对未使用自由度（`min == max`）强制清零、通过 `mask[-1] = False` 保护二值夹爪维度，并在推理时按数据集 `unnorm_key` 反算回真实机械臂物理尺度。

### 1.4 推理时漏补空 Token `29871`（`▁`）导致 7 维整体错位

训练样本里的提示词形如 `"In: What action should the robot take to ...?\nOut: <actions>"`，Llama-2 SentencePiece 会把 `"Out:"` 后面紧跟的空格单独切成 Token `29871`（`▁`）。可推理时构造的提示词恰好以 `"Out:"` 结尾，末尾少了这个空格！如果推理入口不显式补上 `29871`（`openvla.py:58-64`、`modeling_prismatic.py:510-515`），模型第一步就会先吐出 `29871` 充数，导致后面整个 7 维动作集体右移错位一维——这种静默 bug 不会报错，只会让真机做出匪夷所思的偏移。

### 1.5 性能天花板：为什么社区很快转向并行 Chunk 与频域压缩？

即便把上述四个工程细节全部修严，原生自回归 VLA 依然绕不开“逐 Token 串行前向”的物理税。在 Apple M4 Pro（MPS）的微型同构对照实验（`t6_architecture_evolution.py`）中：
- **OFT 风格并行解码**（单次前向直接并行吐出 8 步 Action Chunk）耗时 **`19.45 ms`**，而原生 OpenVLA 自回归串行生成 8 步耗时 **`460.17 ms`**——并行 Chunk 带来 **`23.7×`** 的解码加速；
- **FAST 风格频域压缩**（DCT-II + 量化）处理一条 50 Hz、32 步 × 7 维的连续轨迹，可将 `224` 个离散动作 Token 压缩到仅 **`60` 个非零频域系数**（压缩 **`3.7×`**，尚未叠加 BPE）。

这把问题推向了第二代 VLA 的核心：放弃“用语言模型一个字一个字蹦动作”，改用**连续动作分布 + 一次生成一整段轨迹块（Action Chunking）**。

---

## 二、第二代连续流策略：LeRobot Diffusion Policy 16 组真机消融实测

为了不只停留在纸面公式上，我们在 Apple M4 Pro（14 核 / 24 GB 统一内存 / PyTorch `2.15.0` MPS / LeRobot `v0.7.2`）上，使用 `PushT-v0`（`lerobot/pusht_keypoints`，206 条人类演示 / 24,208 个滑动窗口）和官方 `4.22M` 1D-UNet `DiffusionPolicy`（`n_obs_steps=2`、`horizon=16`、EMA 权重），跑完了完整的训练对照与 **16 组固定 20 种子（`seed 1000..1019`）零重训消融矩阵**。

![LeRobot Diffusion Policy 真机受控实测：ENV 归一化 A/B、去噪调度帕累托与 Action Chunk 倒 U 曲线](/images/diagrams/embodied-lerobot-diffusion-ablation-benchmarks.svg)

### 2.1 实验一：漏配 `ENV` 归一化引发的 250× FiLM 饱和踩坑

实测一开始就撞上了一个极具代表性的具身数据工程坑：按照 `DiffusionConfig` 默认配置训完 3,000 步，Loss 明明从 `0.0991` 降到了 `0.0473`，可放进仿真里机械臂只会胡乱晃动，10 个固定种子平均最高重合奖励 `avg_max_reward` 卡死在 **`0.206`（成功率 `0%`）**。

顺着 `src/lerobot/policies/diffusion/configuration_diffusion.py` 和 `modeling_diffusion.py` 追下去，根因一针见血：
- 默认 `normalization_mapping` 只配置了 `VISUAL`（`MEAN_STD`）、`STATE`（`MIN_MAX`）和 `ACTION`（`MIN_MAX`），**漏掉了 `FeatureType.ENV`**；
- 当任务输入包含 16 维积木关键点（`observation.environment_state`）时，`NormalizerProcessorStep` 直接跳过它，把原始像素坐标 **`[23.2, 518.9]`** 原封不动送进网络——比归一化到 `[-1, 1]` 的推杆自身状态 `STATE` 整整大了 **250 倍**；
- 在 `DiffusionConditionalResidualBlock1d.forward()` 中，条件向量 `cond = cat([timesteps_embed, global_cond])` 经 `Mish -> Linear` 拆成 `scale` 和 `bias` 做 FiLM 调制（`out = scale * out + bias`）。250 倍的量级失衡瞬间饱和了 FiLM 通道，彻底淹没了推杆位置与扩散时间步信息！

仅补上一行 `"ENV": NormalizationMode.MIN_MAX` 做 A/B 对照（同 `seed 1000..1009`，`DDIM-15` 阶段评测），收敛轨迹立刻天壤之别：

| 训练步数 | Epochs | 未归一化 `ENV` · Loss | 未归一化 `ENV` · `maxR` | 补齐 `ENV: MIN_MAX` · Loss | 补齐 `ENV: MIN_MAX` · `maxR` | 补齐后成功率 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 0.5 | 0.0991 | 0.088 | 0.0839 | 0.115 | 0% |
| 500 | 2.6 | 0.0896 | 0.091 | 0.0654 | 0.142 | 0% |
| 1,000 | 5.3 | 0.0670 | 0.139 | **0.0399** | **0.564** | 0% |
| 2,000 | 10.6 | 0.0597 | 0.221 | **0.0353** | **0.778** | 0% |
| 3,000 | 15.9 | 0.0473 | 0.206 | **0.0209** | **0.752** | 10% (1/10) |
| 5,000 | 26.4 | — | — | 0.0253 | **0.941** | 10% (1/10) |
| 7,000 | 37.0 | — | — | 0.0249 | **0.889** *(20ep DDIM-10: 0.955)* | **30%** *(20ep DDIM-10: 55%)* |

同一随机种子 `seed=1000` 从冒烟测试的 `0.0162 FAIL` 一举跳升至 **`1.0000 PASS`（258 步精准推入目标）**。训练吞吐侧也有一条典型的系统教训：在 `batch_size=256, num_workers=0` 下直接通过单线程 DataLoader 逐行读 `2.25 MB` 的 Parquet 数据集，95% 的时间卡在 Python `__getitem__` 解析上，吞吐只有 **`2.1 step/s`**；把归一化后的张量（仅 `25 MB`）整体常驻 MPS 统一内存后，训练速度直接跃升至 **`16.1 step/s`（`7.5×` 提速）**。

### 2.2 实验二：去噪调度器 × 步数帕累托（不重训加速 9.7× 与 2 步崩盘悬崖）

拿着同一份 `step=7000` EMA 权重，**完全不重新训练**，仅在推理时替换去噪调度器（随机 SDE `DDPM` vs 确定性 ODE `DDIM`）与采样步数（固定 `n_action_steps=8`，20 固定种子）：

| 调度器 | 推理步数 | 成功率 (20ep) | 平均 `maxR` | 平均步数 | 单 Chunk 延迟 (B=1 MPS) | 摊薄每步 | 理论上限 Hz |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DDPM | 100 | 35.0% (7/20) | 0.956 | 256.6 | 741.8 ms | 92.72 ms | 10.8 Hz |
| DDPM | 50 | 45.0% (9/20) | 0.972 | 251.2 | 371.6 ms | 46.45 ms | 21.5 Hz |
| DDPM | 20 | 35.0% (7/20) | 0.978 | 267.6 | 150.5 ms | 18.81 ms | 53.2 Hz |
| DDPM | 10 | **15.0% (3/20)** | 0.954 | 282.9 | 75.7 ms | 9.47 ms | 105.6 Hz |
| DDPM | 5 | 20.0% (4/20) | 0.899 | 273.2 | 38.7 ms | 4.83 ms | 206.9 Hz |
| DDIM | 50 | 20.0% (4/20) | 0.971 | 289.0 | 371.2 ms | 46.40 ms | 21.6 Hz |
| DDIM | 20 | 35.0% (7/20) | 0.970 | 266.1 | 149.8 ms | 18.72 ms | 53.4 Hz |
| **DDIM ★** | **10** | **55.0% (11/20)** | **0.955** | **252.9** | **76.1 ms** | **9.51 ms** | **105.2 Hz** |
| DDIM | 5 | 25.0% (5/20) | 0.932 | 282.0 | 38.7 ms | 4.84 ms | 206.7 Hz |
| DDIM | 2 | **0.0% (0/20)** | **0.333** | 300.0 | 16.5 ms | 2.06 ms | 484.7 Hz |

这组实测把扩散策略的三个底层机理照得清清楚楚：
1. **线性内核调度延迟律（`~7.4 ms / 步`）**：在 `DiffusionModel.conditional_sample()` 中，特征编码只执行一次，但 `for t in timesteps:` 必须串行跑 \(N\) 次完整 UNet1D 前向。在 `B=1` 端侧 MPS 上，延迟几乎严格由每步的 Kernel Launch 税主导（`100 步 = 741.8 ms`、`10 步 = 76.1 ms`、`5 步 = 38.7 ms`）。
2. **SDE 跳步崩溃 vs ODE 确定性提速**：强行把随机采样 `DDPM` 压到 10 步时，大步长违背了局部高斯近似且每步继续注入随机噪声，成功率跌到 **`15%`**；换用确定性概率流 ODE 采样 **`DDIM-10`**，既把延迟砍掉 **`9.7×`**（`741.8 → 76.1 ms`，摊薄控制上限跃升至 `105.2 Hz`），又消除了末端精细微调时的随机抖动，成功率反而从 `35%` 跃升至 **`55%`**。
3. **`DDIM-2` 的断崖归零揭示弯曲路径物理上限**：一旦压到 2 步，余弦加噪表构造的弯曲扩散概率流会产生剧烈的离散化截断误差，把样本直接甩出合法动作流形——`maxR` 从 `0.955` 断崖跌到 `0.333`，成功率瞬间归 **`0%`**。

### 2.3 实验三：Action Chunk 执行视野（`n_action_steps`）的倒 U 曲线

固定 `DDIM-10`（预测窗口 `horizon=16`、`n_obs_steps=2`，单次最大可执行 `16 - 2 + 1 = 15` 步），在相同 20 个种子上扫描实际执行长度 `n_action_steps`：

| `n_action_steps` | 10 Hz 仿真时长 | 成功率 (20ep) | 平均 `maxR` | 推理次数/回合 | 摊薄每步 | 理论上限 Hz | 物理控制行为 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| 1 | 0.1 s | 30.0% (6/20) | 0.905 | **271.2 次** | 76.18 ms | 13.1 Hz | 每步重采样在多峰人类模态间横跳 + 算力暴涨 `8.5×` |
| 2 | 0.2 s | 30.0% (6/20) | 0.939 | 135.0 次 | 38.08 ms | 26.3 Hz | 高频重规划，发力连贯性仍不足 |
| 4 | 0.4 s | 20.0% (4/20) | 0.957 | 69.2 次 | 18.94 ms | 52.8 Hz | 精细接触阶段频繁切向 |
| **8 ★** | **0.8 s** | **55.0% (11/20)** | **0.955** | **32.0 次** | **9.45 ms** | **105.9 Hz** | **最优甜点**：0.8 s 连贯承诺 + 及时闭环纠偏 |
| 12 | 1.2 s | **15.0% (3/20)** | 0.922 | 24.4 次 | 6.34 ms | 157.7 Hz | 开环 1.2 s 盲推，积木接触旋转打滑后彻底偏航 |
| 15 | 1.5 s | 30.0% (6/20) | 0.925 | 17.9 次 | 5.04 ms | 198.3 Hz | 算力最省但丧失末端微调反应速度 |

这条经典的**倒 U 型曲线**戳破了两个常见误区：
- **不是越闭环（`chunk=1`）越好**：人类操作数据是多模态的，每 0.1 秒重采一次独立噪声样本，反而让策略在“绕左侧推”和“绕右侧推”之间反复摇摆，同时推理开销飙升 `8.5×`；
- **也不是越开环（`chunk=12`）越好**：一旦连续盲执行超过 1 秒，物理接触里的微小摩擦滑移就会把状态推离预测轨迹。`chunk=8`（`0.8 s`）正好平衡了**时序一致性承诺**与**闭环纠偏频率**。

---

## 三、必然演进：为什么现代 VLA 全面转向 Flow Matching 与双系统频率解耦？

看完上面两组实验——`DDIM-2` 的弯曲路径截断崩盘，以及 `B=1` 步数线性延迟——现代 VLA（如 `π₀` / `π₀.₅` / `SmolVLA` / `GR00T`）的架构选型就水落石出了。直接对照 LeRobot `v0.7.2` 仓库里 `policies/diffusion/modeling_diffusion.py` 与 `policies/common/flow_matching.py`、`policies/smolvla/modeling_smolvla.py` 的源码实现，可以看到四项极其精准的工程升级：

| 演进维度 | Diffusion Policy (`modeling_diffusion.py`) | 现代 VLA Flow Matching (`flow_matching.py` / `modeling_smolvla.py`) |
| :--- | :--- | :--- |
| **条件注入与 KV 复用** | 视觉/状态压成 1D `global_cond`，经 FiLM 调制 UNet1D | **System-2 VLM** 对图像、语言与状态做**单次 Prefill 产出前缀 KV Cache** |
| **动作专家架构** | 1D 卷积 UNet（`DiffusionConditionalUnet1d`） | 轻量 Transformer **Action Expert**（如 `gemma_300m`），每次积分步复用前缀 KV 并在步末调用 `layer.crop()` 复位后缀缓存 |
| **概率路径与训练目标** | 非线性余弦加噪表，预测噪声 \(\epsilon\)，积分流线弯曲 | 线性插值 \(x_t = t \cdot \epsilon + (1 - t) \cdot a\)，直接回归恒定速度场 \(u_t = \epsilon - a\) |
| **推理积分与异步部署** | DDPM (100 步) / DDIM (10 步)，`≤2` 步即崩盘；队空时阻塞停顿 76 ms | 极简前向欧拉积分 `x_t = x_t + dt * v_t`（`euler_integrate`），路径近似直线，5–10 步稳定收敛，且原生嵌入 **RTC（Real-Time Chunking）** 前缀引导实现云边无停顿异步拼接 |

这里还能看到它和 LLM Infra 惊人的同构性——我们在[《NanoJev 并行 System-1 决策模型剖析》]({{< relref "2026-12-14-nanojev-system1-parallel-decision-model-architecture-and-system2-comparison.md" >}})里讨论过的 **System-2 / System-1 双系统解耦**，在现代 VLA 里变成了最实在的显存与时钟账本：笨重的 VLM（System-2）低频做一次视觉-语义 Prefill 并把特征冻结在 KV Cache 里；轻量的 Action Expert（System-1）在几十毫秒内复用这份 KV Cache 跑完几步直路径欧拉积分，吐出一整段连续 Action Chunk。

### 3.1 更深一层：105 Hz 策略 Chunk 依然替代不了 500 Hz 底层力控与 Data Infra

不过，把端侧策略推到 `105 Hz` 并不意味着“大模型直接端到端控电机”就万事大吉了。在接触密集型工业任务（例如金属工件打磨、精密插拔）里，末端一旦撞上一条 `6.5 mm` 的合模线凸起毛刺，接触力在几毫秒内就会飙升过载——哪怕策略每 `76 ms` 算出一块新轨迹，也早就晚了。

这也是我在 `labs/vla-lab/scripts/mujoco_force_blackbox.py` 里特意把 **500 Hz（`2 ms` 周期）原生 MuJoCo 六维接触力导纳闭环**和 **Parquet + MP4 多模态黑匣子**接进同一个实验台的原因：
- **控制面硬分层**：高层 VLA 策略环（`10–100 Hz`）只负责视觉语义理解与宏观轨迹块规划，容忍数十毫秒推理抖动与异步 RTC 拼接；底层伺服/恒力导纳环（`500–1000 Hz`，固定 `2 ms` 节拍）实时读六维力/力矩传感器吸收毛刺冲击，守住硬件安全与接触稳定性。
- **数据面回到 Data Infra 老本行**：一旦把 500 Hz 高频关节/力矩时序与 30 Hz 多路摄像头视频混合落盘，传统逐条 Python 读取和碎文件目录立刻成为瓶颈（正如上文 `2.1 step/s → 16.1 step/s` 的 7.5× Parquet 读取教训）。把高频传感器流按列式 Parquet / Lance 组织、把视频帧与时间戳精准对齐成可按「力超限异常窗口」秒级切片回溯的黑匣子，正是数据库与 Data Infra 工程师切入具身智能最扎实的发力点。

---

## 基线、复现与适用边界

- **硬件与软件基线**：Apple M4 Pro（14 核 / 24 GB 统一内存 / macOS 15.5）、Python `3.12.13`（LeRobot）与 `3.10`（OpenVLA 轻量环境）、PyTorch `2.15.0`（MPS）、LeRobot `v0.7.2`、OpenVLA 开源仓库（`prismatic` / HF 兼容轨）。
- **实验复现入口**（全部脚本、原始 JSON 快照与分析记录位于公开仓库 [`LiShuMing/xlab`](https://github.com/LiShuMing/xlab) 的 `labs/vla-lab/`）：
  ```bash
  cd labs/vla-lab
  make openvla-study        # 复现 OpenVLA 6 专题离线剖析（256-bin / q01-q99 / OFT / FAST）
  make lerobot-train        # 复现 7,000 步 PushT Keypoints EMA 训练（--no-env-norm 可复现踩坑臂）
  make lerobot-ablation     # 复现 20 固定种子 16 组 DDPM/DDIM × Action Chunk 消融矩阵
  make blackbox-compare     # 复现纯位控 vs 500Hz 恒力导纳双臂对拍与 Parquet+MP4 黑匣子检索
  ```
- **适用边界与诚实说明**：
  - LeRobot 16 组消融基于低维关键点基准 `PushT-v0`（`4.22M` 1D-UNet）与 20 组固定随机种子，验证的是归一化、采样器曲率、Kernel 调度与 Action Chunk 视野的普适物理规律，不直接等同于真机 7-DoF RGB 多视角任务上的绝对成功率数字；20 种子样本的二项估计本身存在统计涨落，具体任务调参仍需结合各自传感频率与动力学刚度实测。
  - OpenVLA 6 专题实验使用微型同构权重与源码类在 MPS 上离线验证机制与延迟比例，未在端侧 24 GB 内存上对 7B 全量权重运行大规模 FSDP/OXE 预训练。

---

> **站内关联阅读**：关于 System-1 并行决策模型与 System-2 推理范式的跨架构定量对照，可看[《NanoJev 并行 System-1 决策模型剖析》]({{< relref "2026-12-14-nanojev-system1-parallel-decision-model-architecture-and-system2-comparison.md" >}})；关于端侧 Apple Silicon MPS 的 Metal Kernel 与推理延迟物理边界，可看[《从 Mini-vLLM 到真实 Qwen3 GRPO 闭环》]({{< relref "2026-12-14-llm-system-serving-rlvr-and-kernel-boundaries.md" >}})；关于非结构化多模态数据引用与列存演进，可看[《对象表与 BlobRef：大模型时代的多模态数据管理》]({{< relref "2026-11-22-object-table-and-blobref-in-llm-era.md" >}})。
