---
title: "Strata 本地部署实践：Windows 源码构建、分层推理与 64K 上下文验证"
date: 2026-10-22T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "strata-windows-tiered-inference"
categories:
  - AI Infra
tags:
  - Strata
  - LLM
  - MoE
  - CUDA
  - 性能优化
  - OpenCode
  - Benchmark
description: "从单台工作站的显存、内存与 NVMe 物理带宽层次出发，拆解 Strata 如何在一张 16 GB 显卡与 32 GB 内存上跑通 117B MoE 模型与 64K 长上下文，并复盘 Windows 原生构建、排障、评测与 15 MiB 内存水位边界。"
draft: false
toc: true
math: false
---

我手头这台日常 Windows 工作站的配置不算豪华：一张经 OCuLink 外接的 RTX 5070 Ti（16 GB 显存）、32 GB 系统内存，外加一块 1 TB NVMe 固态盘。最近我想在这台机器上把一个约 117B 参数的代码大模型跑起来，还打算顺手把上下文窗口推到 64K tokens。

按常规推理思路算一笔物理账，这件事看起来根本跑不通。这次选用的 [`Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF`](https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF)（`IQ1_M` 档位）已经裁掉了一半路由专家（Routed Experts），保留权重压到了约 `3.5 bpw`，逐层 n-gram 查表压到了约 `4.5 bpw`。即便如此，落盘的两个 GGUF 分片加起来依然有 `58.4 GB`。

全塞进显卡？16 GB 显存连三分之一都装不下。退一步把权重放进主机内存，每生成一个 Token 再跨总线搬进 GPU 算？我这台机器的 OCuLink 外接链路，实测主机到设备（Host-to-Device）带宽只有 `7.2 GB/s`。而且 32 GB 内存扣掉系统、WSL 和 KV Cache 后，本来也装不下 58.4 GB 的完整副本。要是干脆靠操作系统文件映射硬抗 SSD 缺页，微秒级的随机读盘就会直接串进逐层矩阵乘法的内循环里，解码速度很快掉到个位数。

可实际把 Strata 引擎拉起来以后，结果很反直觉。在连续 20 个短请求里，这套配置跑出了 **`38.65 tok/s`** 的加权生成吞吐；把窗口翻倍到 64K 之后，它还准确答出了 `64,977 tokens` 长文本里首、中、尾三处随机密钥。

能把这笔账算平，靠的是混合专家模型（Mixture of Experts，MoE）天然的访问不对称性。这个模型每层保留了 256 个路由专家（48 层共 12,288 个），但每个 Token 实际只激活其中 10 个，而且真实代码和问答请求总是反复踩中那一小撮热点专家。只要不再把整个模型当成铁板一块搬来搬去，而是按存储层级分工，局势就变了：高频热专家留在显存里，次热专家钉在主机内存里由多核 CPU 原地算完，体量最大的稀疏查表留在 NVMe 固态盘上走异步直读。显存容量不够的死局，就这样转成了一道缓存命中率和异构流水线的调度题。

下面我按实际动手的顺序把全过程复盘一遍。从 Windows 11 原生编译 Strata、排查外接显卡掉线和坏分片讲起，再聊接入 WSL 代码审查、OpenCode 客户端和隔离评测，最后看一路压测到 64K 极限（可用物理内存一度只剩 `15 MiB`）时踩到的边界。

---

## 一、从存储层次推导 Strata 的分层推理架构

动手敲命令之前，先分清三个容易混在一起的名字。`Qwen3.8-Flash-Next` 是基础模型架构家族，`GSQ-RCO Coder` 是面向编码场景裁减路由专家并保留 n-gram 表的压缩权重制品。**Strata** 则是专门针对这类异构权重布局编写的 C++/CUDA 分层推理（Tiered Inference）引擎。

我平时写代码和跑脚本都在 WSL Ubuntu 里，WSL 里也能直接调用 CUDA，但这次我还是决定把 Strata 引擎本体留在 Windows 11 宿主上原生运行。原因很现实：当时 WSL 拿到的可用内存上限只有大约 16 GB，而分层推理非常依赖宿主侧那 32 GB 物理内存（系统可见约 `31.12 GiB`）去兜住 CPU 侧的专家权重。同时，[Strata 官方安装说明](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/docs/AI_SETUP.md)也提到了 WSL 在特定 I/O 与流式路径上的限制。最干净的边界，就是让权重和 C++ 推理进程原生跑在 Windows 上吃满硬件，代码仓、OpenCode 和评测脚本留在 WSL 里，两边通过本机回环 `127.0.0.1:8080` 的 HTTP 接口对话。

| 软硬件维度 | 本机实测配置 |
| --- | --- |
| **宿主与开发环境** | Windows 11 原生运行引擎；WSL Ubuntu 承载开发仓库、评测与客户端 |
| **处理器与内存** | AMD Ryzen AI 9 HX 370（12 核 24 线程），32 GB 内存（可用总量约 31.12 GiB） |
| **显卡与互联链路** | NVIDIA RTX 5070 Ti 16 GB（`sm_120`，驱动 `610.62`），经 **OCuLink** 外接（实测 H2D `7.2 GB/s`） |
| **底层存储** | Kingston SNV3S1000G（1 TB NVMe SSD，存放 `C:\AI\Strata-data`） |
| **原生编译工具链** | Visual Studio 2022 Build Tools（MSVC `19.44`）+ CUDA Toolkit `13.0.2`（`nvcc 13.0.88`） |
| **模型与上下文配置** | `Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF`（`IQ1_M`），`int8` KV，先后验证 `32,768` 与 `65,536` 上下文 |

顺着源码往下翻，Strata 的职责切得很规整，一共三层。最外层的 `setup.py` 和 `tools/iq_pack.py` 负责探测硬件、编译原生引擎，并把 GGUF 分片重排成运行时需要的布局包。中间层的 Python 服务 [`StrataEngine`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/serve/server.py#L533)（`serve/server.py`）接管 HTTP 路由、对话模板渲染和分词，同时用一把串行锁排队处理请求。最底层则是常驻内存的 C++ 推理进程（[`generate.cpp` 服务循环](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/program/generate.cpp#L5034)以及 `src/core`、`src/prefill`、`src/kernels`）。它只加载一次权重，之后通过 `GEN`、逐 Token `T` 和结束统计 `DONE` 三种协议帧与 Python 层通信。

把 NVMe 固态盘、32 GB 系统内存与 16 GB 显存之间的数据路径串起来，整套三级存储协同的数据流就是下面这张图（也可以点开[交互式架构图](/diagrams/gpu-agent-strata-three-tier.html)逐级查看节点与链路细节）：

![Strata 三级存储分层推理数据流：NVMe SSD 异步直读 n-gram 表与专家包，32 GB 锁页内存配合多核 CPU 原地计算未命中专家并经 OCuLink 节流上传，16 GB GPU 显存常驻热专家与 int8 KV Cache 汇合输出](/images/diagrams/gpu-agent-strata-three-tier.svg)

顺着图里的数据流往里看，这套引擎之所以能在 16 GB 显存加 32 GB 内存上转得顺畅，靠的是四项环环相扣的设计。

第一项是**热专家留显存，未命中专家由 CPU 原地算**。传统数据库 Buffer Pool 遇到缓存未命中，必须先把磁盘页读进缓冲池再处理；但大模型单请求逐词生成（Decode）时，每步只算寥寥几个 Token，矩阵乘法的复用度很低。如果每次遇到不在显存里的专家，都要跨 `7.2 GB/s` 的 OCuLink 总线把权重搬进 GPU，传输时间很快就会盖过计算本身的收益。Strata 的做法是反过来：显存里的 [`ExpertCache`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/core/expert_cache.hpp) 按路由画像常驻高频 `(layer, expert)` 槽位（Slot），并在运行期动态调整热度。一旦某轮路由未命中，[`expert_pool_dispatch()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/core/expert_source.cpp#L2281) 只为未命中的专家生成 `ExpertJob`，交给绑核的 [`ExpertPool`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/kernels/cpu/pool.hpp) 在主机内存里直接跑 CPU 量化内核。命中槽位对应的 CPU 输出缓冲会被清零，最后把两边算出来的结果汇合即可。

第二项是**主机内存只存“显存补集”，容量紧时自动降级**。普通进程分配的内存随时可能被操作系统换出到磁盘，为了保证 CPU 原地计算不撞上意外换页，Strata 会把常驻内存的专家权重钉在物理页里，也就是锁页内存（Pinned RAM）。开启 `--resident-experts` 并不是把 58.4 GB 权重在内存里再拷一份，[`FileExpertSource::pin_cache_complement()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/core/expert_source.hpp#L433) 只会为还没进显存的那部分专家建立锁页副本，外加 Prefill 借槽时需要的镜像。更务实的是它的容量兜底：32K 模式首次启动时，完整补集原本需要 `15.12 GiB`，但当时系统可用物理内存是 `14.45 GiB`，可用提交内存（Commit）是 `14.32 GiB`。引擎先扣掉 `4 GiB` 系统安全余量和 `0.25 GiB` 缓冲，按画像热度锁页驻留了前 `5,289` 个补集专家（共 `10.07 GiB`），其余长尾冷专家退回文件映射，交由 OS 页缓存或 SSD 兜底。运行中发生冷热专家晋升和逐出时，再由 `resident_stage_swaps()` 确保过渡期里 CPU 和 GPU 读到同一份权重版本。

第三项是**把 28.8 GB 的 n-gram 表留在 SSD 上做异步直读**。模型第二个分片里装的不是普通 Transformer 层，而是体积高达 28.8 GB 的逐层 n-gram 查表（Lookup Table）。每次推理只需按 Token ID 取出其中几行，根本不值得塞进紧巴巴的内存里。[`PleReader`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/ngram/ple_reader.hpp) 把一次查表拆成 `issue()` 和 `collect()` 两步，底层通过 [`DirectFile`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/platform/direct_file.cpp) 走 Windows 无缓冲异步文件 I/O（Linux 下对应 `O_DIRECT`）。引擎在算词嵌入（Embedding）和前几层网络时就提前把读盘请求发出去，等算到需要查表的位置再收结果，用前序计算把 SSD 延迟遮住。

第四项是**Prefill 批量搬运和 Decode 推测验证各走各的路**。处理长提示词的 [`Prefill`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/prefill/prefill.hpp) 阶段（配置 `--prefill auto`，自动块上限 `8,192 tokens`）一批就有成百上千个 Token，同一个专家会被大量 Token 同时命中。这时候临时借用 `1,800` 个 GPU 缓存槽位（约 `3.40 GiB`），配一个 96 槽位的锁页环形缓冲（Pinned Ring）和独立复制流，把权重成批搬上 GPU 跑矩阵乘法（GEMM）反而最划算。到了逐字生成的 Decode 阶段，则启用独立加载的多 Token 预测草稿层（`--mtp --spec 4`）。[`DraftPolicy`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/include/strata/spec/draft_policy.hpp) 会盯着窗口接受率和实测开销，在 MTP 草稿和后缀查表（Suffix Lookup）之间动态切换，先快速猜出几个候选词，再交由主模型一次性验证。这样既不改主模型的输出分布，又把单步读取权重的成本摊薄到了多个候选 Token 上。

把这三层存储各自扛下的工作列成一张表，整台机器的容量账本就很清楚了：

| 物理存储层级 | 实际驻留的核心数据结构 | 解决的物理瓶颈 |
| --- | --- | --- |
| **GPU VRAM（16 GB）** | Dense / Attention 权重、int8 KV Cache、MTP 草稿层，以及高频热专家缓存（32K 下 `4,360` 个槽位 / `8.30 GiB`） | 把八成以上的计算与权重访存直接留在高带宽显存内 |
| **系统 RAM（32 GB）** | 锁页驻留的次热专家补集（32K 下 `5,289` 个 / `10.07 GiB`）、交换镜像、运行时工作缓冲与 OS 文件缓存 | 让未命中显存的专家由多核 CPU 原地计算，免去频繁跨 OCuLink 搬运 |
| **NVMe SSD（1 TB）** | `28.8 GB` 逐层 n-gram 表、原始 GGUF 分片与 `experts.bin` 连续包，兜底长尾未驻留专家读取 | 用异步无缓冲直读与计算重叠，化解超大稀疏表的容量压力 |

---

## 二、Windows 原生源码构建与制品排障实录

纸面上的容量账算通之后，真要在 Windows 上从零把这套系统搭起来，三天里还是接连撞上了外接显卡掉线、分片哈希损坏和磁盘空间膨胀三个很具体的工程问题。先看整段推进的时间线：

| 时间节点 | 核心推进与现场排障 |
| --- | --- |
| **10 月 6 日（构建准备）** | 安装 MSVC 与 CUDA Toolkit 准备原生编译；中途遭遇外接显卡报 `GPU is lost` 及 NVIDIA App 失联 |
| **10 月 7 日上午（硬件恢复与重下）** | 主机与 OCuLink 显卡坞彻底断电冷启动恢复 PCIe 枚举；双路重下并完整校验 58.4 GB GGUF 分片，生成运行 Pack |
| **10 月 7 日下午（验收与接入）** | 通过三层服务验收（`STRATA_OK`），清理 `85.04 GB` 损坏旧制品；在 WSL 跑通只读代码审查、小样本评测与 OpenCode 2.0.24 |
| **10 月 8 日（64K 极限压测）** | 服务端与客户端同步扩容至 `65,536` 上下文，完成 40K / 65K 随机键长文检索、越界拦截验证与全过程内存采样 |

### 1. 原生 `sm_120` 源码编译与 `iq_pack` 重排

为了让底层 CUDA 内核原生面向 RTX 5070 Ti 的 Blackwell `sm_120` 架构编译，也方便出问题时直接对照源码排查，我选择了本机源码构建。[`setup.py::build_engine()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/setup.py#L2644) 会先计算源码树指纹，再拉起 CMake 和 Ninja 生成独立的原生 C++ 可执行程序。它直接链接所需的 ggml 底层算子，运行期完全不需要拉起 PyTorch 进程。在全新目录 `C:\AI` 里，我用 `--no-start` 把编译打包和服务启动拆成两步，方便中间验数：

```powershell
Set-Location C:\AI
git clone https://github.com/Niko1221/Strata.git
Set-Location C:\AI\Strata
git checkout 82f46a8

cmd /c START-HERE.bat --check
cmd /c START-HERE.bat --build --yes --family coder --model IQ1_M --context 32768 --vision no --no-start
```

编完之后看一眼 `C:\AI\Strata\engine\BUILD.json`，就能确认目标架构和特性边界（这里关掉了视觉编码器，把显存留给代码推理）：

```json
{
  "source": "local",
  "version": "0.1.40",
  "archs": [120],
  "vision": "none",
  "src": "106ece8a3433328b"
}
```

接下来跑的 [`tools/iq_pack.py`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/tools/iq_pack.py) 不是普通的解包动作。它会扫完所有 GGUF 分片，抽出分词器和专家索引，把一部分浮点张量转成引擎原生格式写进 `dense.bin`（转换明细记在 `conversions.json`）。在当前低内存配置下，它还会把零散分布的专家量化块重新排成连续布局的 `experts.bin`（`26.63 GB`），运行时才能直接做锁页映射和按偏移读取。所以部署完之后，`C:\AI\Strata-data` 里会同时留着原始 GGUF 分片和重排后的 Pack 目录，两份文件各有用途，不能随手删掉其中一边。

### 2. 排障插曲一：风扇还在转，为什么报 `GPU is lost`？

10 月 6 日准备编译环境时，外接的 RTX 5070 Ti 突然报了 `GPU is lost`。我重启 Windows 后打开设备管理器，发现不仅显卡变成了隐藏的“非当前存在”设备，连它挂靠的上游 `GPP9` PCIe 根端口也一起从树里消失了，NVIDIA App 跟着打不开。

遇到这种故障，最容易走弯路的是急着卸载重装驱动。我先顺着硬件拓扑从下往上核对了一遍：显卡和上游 PCIe 端口同时从总线上消失，但驱动和 NVIDIA App 二进制文件的数字签名和修改时间都完好无损。这说明问题不在软件栈，而是外接 OCuLink 链路或设备电源状态锁死了。显卡风扇还在转，只说明坞站供电没断，并不代表 PCIe 链路完成了枚举握手。把主机和 OCuLink 显卡坞的交流电源全拔掉，静置一会儿放空残余电荷再冷启动开机，PCIe 端口和显卡马上恢复枚举。后面整个编译和压测阶段，我没重装过一次驱动，也没动过 BIOS，再没掉过线。

### 3. 排障插曲二：揪出“长度达标却内容损坏”的分片与三层验收

拉几十 GB 的大模型分片时，很容易误信两个表面信号：文件大小看着齐了，或者目录里已经出现 `.done` 标记。实际上不少下载器会预先分配等长的空白文件，并发写入期间目录列表里的文件长度刷新也会滞后。我最早拉下来的第一批权重就踩了这个坑：文件体积看着没少，加载起来却连着吐出一长串重复感叹号 `!!!!`，回查才发现哈希根本对不上。

把那批脏文件和旧 Pack 挪到隔离目录后，我用原 HTTP 断点续传配低并发 Xet 重新拉取固定版本（Revision `5348543`）。第 1 片由 HTTP 先下完并校验通过，我立刻停掉了备用的 Xet 暂存进程；第 2 片由 Xet 补齐。这次只认精确字节长度和完整 SHA-256 两项硬标准：

| GGUF 分片 | 精确字节数 | 完整 SHA-256 校验值 |
| --- | ---: | --- |
| `00001-of-00002` | `29,608,446,496` | <code style="overflow-wrap: anywhere; white-space: normal">e11083ba855e7666b48ea3f2db6a9c3a20c18751a012cc24f948de91b7087fad</code> |
| `00002-of-00002` | `28,800,138,432` | <code style="overflow-wrap: anywhere; white-space: normal">316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113</code> |

重新打包并用 `C:\AI\Strata\run-coder-iq1_m.bat` 拉起服务后，我按文件哈希、健康接口（`loaded=true`）和确定性聊天回复（精确返回 `STRATA_OK`）跑完了三层验收（注意带上 `-NoProxy` 绕开系统代理）：

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health -NoProxy
Invoke-RestMethod http://127.0.0.1:8080/v1/models -NoProxy

$body = @{
  model = "qwen3.8-flash-next-coder-iq1_m"
  messages = @(@{role="user"; content="Reply with exactly STRATA_OK and nothing else."})
  max_tokens = 64
  temperature = 0
  reasoning_effort = "none"
} | ConvertTo-Json -Depth 6

Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions `
  -NoProxy -Method Post -ContentType "application/json" -Body $body
```

新服务大约一分钟完成加载，显存稳在约 `14.5 GiB`，空闲时 GPU 计算利用率回到 `0%`。确认无误后，我删掉了先前隔离的两处损坏旧目录，一下腾出 `85.04 GB`。顺手盘了一遍整个工作目录，逻辑占用合计约 `115.7 GB`。其中正式两片 GGUF 占 `58.41 GB`，当前运行 Pack 占 `26.63 GB`，MTP 草稿制备与运行文件占 `6.93 GB`。剩下的是中途停掉的下载暂存残留 `22.23 GB`（`21.14 GB + 1.09 GB`），以及源码和虚拟环境 `1.50 GB`。把正式权重、运行布局包和下载暂存分开记账，磁盘空间花在哪儿才看得明白。

---

## 三、38.65 tok/s 从何而来：热点命中、OCuLink 自适应分流与窗口复用

服务稳下来之后，我最想弄清的是一个很具体的问题：把将近 60 GB 的 117B MoE 模型挂在 `7.2 GB/s` 的外接显卡坞上，实际吐字速度到底能到多少？

我从 10 月 7 日的运行日志（`strata-coder-iq1_m.log` 第 248～335 行）里捞出连续 20 个真实短请求，它们都没有前缀缓存复用。按分子分母各自累加来算加权指标，口径对齐 [`generate.cpp` 计时出口](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/program/generate.cpp#L9782)的 `1000 × produced_n / decode_ms`：

| 统计维度 | 20 个连续请求实测汇总 |
| --- | ---: |
| **提示词长度范围** | `59 ～ 164 tokens`（前缀复用均为 `0`） |
| **累计生成 Token / 累计生成耗时** | `4,503 tokens` / `116.500 秒` |
| **加权生成吞吐（单请求范围）** | **`38.65 tok/s`**（`26.2 ～ 53.6 tok/s`） |
| **GPU 专家缓存加权命中率** | **`82.15%`**（`1,934,371 / 2,354,612`，单请求 `71.6% ～ 87.0%`） |
| **草稿窗口接受率（MTP + 后缀查表）** | **`88.05%`**（`3,219 / 3,656`） |

一张 16 GB 显卡为什么既能接住 64K 长上下文预填充，又能在逐词生成阶段跑到接近 `40 tok/s`？把服务端的预算门禁、分块预填充（Chunked Prefill）借槽批处理和多 Token 推测解码串到一条执行链上，两阶段怎么切换访存策略就看得清楚了：

![Strata 64K 长上下文分块 Prefill 与推测 Decode 执行策略：预算门禁拦截越界请求，Prefill 借用 1,800 个显存槽位配合 Pinned Ring 批量摊薄总线开销，Decode 依托 MTP 草稿窗口实现 GPU 热命中与 CPU 多词权重复用重叠](/images/diagrams/gpu-agent-strata-prefill-decode.svg)

对照引擎日志和源码逐层拆解，`38.65 tok/s` 是四股力量凑出来的。

首先是**帕累托热点效应**：三分之一的显存槽位接住了超八成访问。全模型 48 层共有 `12,288` 个路由专家，显存里的 `ExpertCache` 实际只放得下 `4,360` 个槽位（占 `35.5%`）。第一次跑 4 个 Token 的冷态冒烟测试时，命中率只有 `40.4%`，速度也只有 `8.7 tok/s`。但等路由画像和动态热度调起来之后，这 `35.5%` 的槽位稳稳吃下了 **`82.15%`** 的缓存查找；就算把另外单独走 PCIe 卸载的 `28,588` 次访问算进分母，显存直接命中的比例也有 `81.17%`。每多一次显存命中，就能同时省掉 CPU 算力、DDR5 带宽和外接总线通信三笔账。

其次是**带宽感知的自适应分流**。剩下约 18% 未命中的冷专家，到底是临时跨总线传给 GPU 算，还是留给 CPU 原地算？Strata 没有把比例写死，启动时会先跑一遍 [`probe_pcie_h2d_gbps()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/program/generate.cpp#L1434) 实测锁页内存到显卡的带宽。测出本机 OCuLink 只有 `7.2 GB/s` 后，引擎自动把跨总线卸载份额 `pcie_frac` 从默认的 `0.55` 压到了 `0.20`：

```text
PCIe probe: 7.2 GB/s host->device
→ pcie_frac = 0.55 × min(1, 7.2 / 20) ≈ 0.20 (default 0.55)
```

正是这步探测摸清了外接总线的天花板，整批请求里真正走 PCIe 临时搬运的比例被压到了全部路由访问的约 `1.2%`。其余绝大部分未命中专家全留给 CPU 原地算，避开了外接总线堵车。

第三股力量来自 **`88.05%` 的草稿接受率**，它不仅让 GPU 省了小算子发射开销，更关键的是救活了 CPU 路径的内存带宽。GPU 侧有 [`Verifier::capture()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/core/verify.cpp#L1479) 捕获的 CUDA Graph 压低调度开销；而在 CPU 侧，一次验证窗口里同时有好几个候选 Token，它们常常会命中同一个未驻留专家。[`expert_pool_dispatch_multi()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/core/expert_source.cpp#L2411) 会把这些请求聚合成单个 `ExpertJobMulti`，派给绑在偶数逻辑核 `2,4,6,8,10,12,14` 上的 7 个 Worker（主线程绑核 `0`，等待时也一起算），再由 [`run_split_multi_native()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/kernels/cpu/pool.cpp#L753) 按矩阵行切分并行计算。底层 [`native_expert.cpp`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/kernels/cpu/native_expert.cpp#L98) 会动态启用 AVX-512 或 AVX2，从 [`FileExpertSource::blob()`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/src/core/expert_source.cpp#L2226) 直接拿到锁页指针（只有未驻留长尾才走文件映射）。量化权重从 DDR5 读出来解码一次，就能一口气乘上多个候选 Token 的激活向量，最贵的访存成本立刻摊薄了。

最后还要留心**长思考链和串行锁的真实水位**。启动日志里开了 SSD Keepalive：近期请求窗口里如果超过 `100 ms` 没有读盘，引擎会主动轻触一页，防止固态盘进深度休眠拉高首读延迟。至于任务从短问答切到长思考链时速度会怎么变，日志里另一条真实记录给出了参考：输入 `375 tokens`（复用 `153`）、连续输出 `12,036 tokens`，耗时 `578.395 秒`（约 `20.8 tok/s`，端到端 HTTP 约 `584 秒`）。而且服务端默认是一把单锁串行排队，一旦网页端正在跑这种近十分钟的长思考，旁路发来的短测试请求就只能排在门外等到客户端超时。日常用本地单卡服务时，必须把这笔排队账算进去。

---

## 四、接入 WSL 开发流：只读代码审查与 OpenCode 首轮延迟真相

在 WSL Ubuntu 里执行 `curl --noproxy '*' http://127.0.0.1:8080/health` 确认回环打通后，就可以直接复用本地服务了。Strata 同时暴露了 OpenAI 兼容（`/v1/chat/completions`）和 Anthropic 兼容（`/v1/messages`、`/v1/messages/count_tokens`）两套接口，模型 ID 统一叫 `qwen3.8-flash-next-coder-iq1_m`。不用再套一层 LiteLLM 协议网关，不过它默认没有鉴权，务必只监听 `127.0.0.1`。顺着这套接口，我接通了两条日常开发链路。

### 1. 带源码锚点反查的只读代码审查

让大模型做 Code Review，最让人头疼的毛病是它会煞有介事地编出不存在的行号和函数名。在 [`strata-review` 原型](https://github.com/LiShuMing/xlab/blob/af9a828f668fb042270fdb43c985d8096b5ccf6a/python/projects/strata-review/README.md)里，我给限定范围的 Git Diff 审查加了一道确定性门禁 `validate_review()`。模型吐出结构化 JSON 问题单后，程序会自动回到真实源文件里核对文件名、行号区间和引用的代码片段，只要有一项对不上号，这条幻觉输出就直接拦掉。

正式审真实代码前，我先拿 10 项离线单测和 10 个受控 C/C++ 样本摸了底。6 个带越界或悬空指针的缺陷（经 AddressSanitizer 交叉确认）全部命中，4 个有明确边界检查的正常实现零误报。接着我把项目里真实的 `cc/cclab/src/utils/task_thread.h` 喂给它，开 `low` 档思考跑了约 `79 秒`。模型准确揪出了一个藏得很深的并发死锁：线程停止阶段，主逻辑正拿着一把非递归互斥锁（`std::mutex`）遍历执行延迟回调；如果某个回调内部再次调用 `add()` 投递任务，就会在同一线程上二次请求同一把锁，直接死锁。我照着原始头文件写了一组小复现实验：普通回调很快正常退出，而重入调用 `add()` 的回调在 3 秒截止时间内一直卡死，从源码锚点到复现全部对上了。

### 2. 接入 OpenCode 2.0.24：为什么吐 4 个词却等了将近 80 秒？

和把客户端包成黑盒的做法不同，OpenCode V2 允许把上下文预算、`reasoning_content` 字段映射和细粒度工具权限都明明白白写进配置里（可参考 [OpenCode V2 Providers 文档](https://opencode.ai/v2/docs/providers/)）。我在 WSL 里用不改全局 PATH 的方式装好了 `2.0.24` 版本：

```bash
curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
~/.opencode/bin/opencode --version
```

再把 `~/.config/opencode/opencode.json`（权限 `600`）配成直连本地 Strata 服务。下面贴的是第二天扩容到 64K 后的最终配置，首次接入时里面的 `context` 是 `32768`：

```json
{
  "model": "strata/coder",
  "default_agent": "build",
  "update": "disable",
  "providers": {
    "strata": {
      "name": "Strata local",
      "env": ["STRATA_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8080/v1",
        "apiKey": "strata-local",
        "headerTimeout": 600000,
        "chunkTimeout": 600000,
        "timeout": 600000
      },
      "models": {
        "coder": {
          "modelID": "qwen3.8-flash-next-coder-iq1_m",
          "name": "Qwen Coder IQ1_M local 64K",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"]
          },
          "limit": {"context": 65536, "output": 2048},
          "compatibility": {"reasoningField": "reasoning_content"},
          "body": {"reasoning_effort": "low"},
          "variants": [
            {"id": "none", "body": {"reasoning_effort": "none"}},
            {"id": "low", "body": {"reasoning_effort": "low"}}
          ]
        }
      }
    }
  },
  "compaction": {"auto": true, "keep": {"tokens": 4096}, "buffer": 4096},
  "tool_output": {"max_lines": 120, "max_bytes": 8192},
  "permissions": [
    {"action": "*", "resource": "*", "effect": "ask"},
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "*.env", "effect": "deny"},
    {"action": "read", "resource": "*.env.*", "effect": "deny"},
    {"action": "read", "resource": "*.secrect_key", "effect": "deny"},
    {"action": "shell", "resource": "git push *", "effect": "deny"}
  ],
  "experimental": {
    "policies": [
      {"action": "provider.use", "resource": "*", "effect": "deny"},
      {"action": "provider.use", "resource": "strata", "effect": "allow"}
    ]
  }
}
```

我用这套配置跑了两轮端到端交互。第一轮关掉思考，只让它回复 `STRATA_OK`；第二轮让默认 Agent 调用内置 `read` 工具读 `task_thread.h`，模型准确发起了工具调用，也无误地指出了 `xlab::TaskThread`、`stop_and_join` 和 `thread_->join();` 的位置。

但翻看后台日志时，第一轮冒出一个很有意思的反差：总共只生成了 4 个 Token，Decode 阶段只花 `198 ms`，首轮总等待却拖到了 **`79.543 秒`**。看一眼输入长度就明白了，OpenCode 默认 Agent 在背后一口气塞进了 `15,461 tokens` 的系统提示词、全套工具 JSON Schema 和仓库说明，时间几乎全花在第一次 Prefill 上。到了第二轮多步读文件时，第一步输入 `16,522 tokens`，第二步涨到 `20,824 tokens`。好在前面一万多 Token 没变，引擎靠前缀复用（Prefix Reuse）直接命中了前 `16,610 tokens` 算好的 KV 状态，交互这才快回来。顺带也测出一个小细节：内置 `read` 工具一次吐了 220 行，没受全局 `max_lines: 120` 截断。这组数字提醒得很直接：在本地跑 Coding Agent，拖慢首轮体感的往往不是显卡每秒吐几个词，而是客户端框架暗地里拼进来的上万 Token 固定前缀。

---

## 五、可审计的小样本评测：先修评分器漏洞，再抓数据集错题

把模型接进 [`python/llm_benchmark`](https://github.com/LiShuMing/xlab/blob/af9a828f668fb042270fdb43c985d8096b5ccf6a/python/llm_benchmark/README.md) 跑量化能力摸底前，我顺手读了一遍旧的评测脚手架，先揪出了两个必须修掉的漏洞。一个是数学题评分器太松，只要模型中间草稿里碰巧出现过参考答案那个数字就算对；另一个是旧版 `CodeSandbox` 只是在临时目录起了个普通 Python 子进程，既没有隔离文件系统和网络，也没真正落内存上限。

尺子本身歪着，测出来的分数就没法信。于是我在新增的 `strata` 评测入口里做了两项硬改造，配齐了 88 项单测并全绿通过。

第一项是锁死数据源和判分口径。[GSM8K](https://github.com/openai/grade-school-math)（固定提交 `3101c7d`）和 [HumanEval](https://github.com/openai/human-eval)（固定提交 `6d43fb9`）都做完整 SHA-256 校验，统一用 `random.Random(42).sample` 固定抽样索引，每做完一题就落盘进 `samples.jsonl`。遇到 `finish_reason=length` 一律记作截断失败，顺手也修掉了无 Key 场景下误发空 `Bearer` 请求头的毛病。判分时，GSM8K 只认末尾 `####` 后的最终答案或纯数字回复，HumanEval 单候选老实报 `pass@1`。

第二项是用 Linux 命名空间把代码执行真正关进无根沙箱。新加的 `IsolatedPython` 会把 Ubuntu 官方 [Bubblewrap](https://github.com/containers/bubblewrap#sandbox-security) 二进制解包到项目 `.tools` 目录，给待测代码套上独立的用户、PID 和网络命名空间。同时清空环境变量、只读挂载运行库，顺便挡住宿主机目录和本机 API 端口。资源上限也全部钉死：`256 MiB` 地址空间、`5 秒` CPU 时间、`10 秒` 墙钟超时以及 `8 MiB` `tmpfs` 配额。正式评测前，先让官方标准答案自己过一遍这套沙箱，确认环境没问题再放模型生成的代码进来跑。

整套小样本评测用下面几行命令就能完整复现：

```bash
cd ~/work/xlab/python/llm_benchmark
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'

.venv/bin/llm-bench strata --dataset gsm8k --max-samples 8 --seed 42 --effort none
.venv/bin/llm-bench strata --dataset gsm8k --max-samples 8 --seed 42 --effort low

.venv/bin/python -m llm_benchmark.prepare_bwrap
.venv/bin/llm-bench strata --dataset humaneval --max-samples 8 --seed 42 --effort none
.venv/bin/python -m pytest -q
```

| 评测集与抽样题号 | 思考等级 | 按原始标签得分 | 单题平均端到端耗时 | 超时 / 截断 |
| --- | --- | ---: | ---: | ---: |
| **GSM8K 8 题** `[1309, 228, 51, 563, 501, 457, 285, 209]` | `none` | `7 / 8`（`87.5%`） | `11.38 秒` | `0 / 0` |
| **GSM8K 同一批 8 题** | `low` | `7 / 8`（`87.5%`） | `9.89 秒` | `0 / 0` |
| **HumanEval 8 题** `[163, 28, 6, 70, 62, 57, 35, 26]` | `none` | `pass@1 = 8 / 8` | `5.33 秒` | `0 / 0` |

跑完之后，最有意思的发现不是 HumanEval 八题全过，而是 GSM8K 里唯一被判错的[第 1309 号题](https://github.com/openai/grade-school-math/blob/3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/data/test.jsonl)。我翻开原题一笔一笔对算式：四个人凑钱的数额分别是 `750`、`430`、`700` 和 Sarah 的 `300`，加起来明明是 `2180`。可官方参考解答在最后一步求和时笔误把 Sarah 的 `300` 抄成了 `400`，标出了 `2280`。本地跑的 `IQ1_M` 量化模型在 `none` 和 `low` 两组里都老老实实算出了 `2180`，结果双双被机械比对判了错。归档时我依然严格保留原始标签得分 `7/8`，同时把这道错题单记进了数据质量审计备注。要是没有逐题落盘的可审计记录，这种“模型算对了、标准答案抄错了”的乌龙根本看不出来。

---

## 六、冲击 64K 上下文：当可用物理内存逼近 15 MiB

既然 OpenCode 起手就要吃掉一万五千多个系统 Token，多打开几个头文件很快就会摸到 32K 的顶。于是我接着试了一件事：不换硬件、也不重编引擎，直接把 `strata-coder-iq1_m.json` 里的 `--max-context` 和 OpenCode 的 `limit.context` 双双翻倍到 `65,536`（64K），看看这台 32 GB 内存的机器到底能不能扛住。

先看服务端在 [`serve/server.py`](https://github.com/Niko1221/Strata/blob/82f46a8c8f475f001ad76d92f58f4a4f8ffb0253/serve/server.py#L2791) 里的上下文预算公式，其中 `8` 是固定余量 `CTX_SLACK`：

```text
rendered_input_tokens + requested_output_tokens + 8 ≤ max_context (65,536)
```

按这条公式，如果客户端给输出预留 `2,048` 个 Token，渲染完对话模板后的实际输入上限就是 `63,480 tokens`。为了压到精确边界而不靠字符数盲猜，测试脚本先调 `/v1/messages/count_tokens` 二分校准填充条数，再在合成文档的开头、正中、末尾各埋入一把随机生成的 12 字符密钥。两组测试的密钥完全独立，前缀复用都是 `0`，最大输出设为 `256`。我串行发了约 40K 和 65K 两轮检索请求，同时每隔大约 5 秒采样一次整机显存和内存水位：

| 压测指标 | 40K 档长输入测试 | 65K 极限长输入测试 |
| --- | ---: | ---: |
| **精确输入 / 实际输出** | `39,992 tokens` / `51 tokens` | `64,977 tokens` / `53 tokens` |
| **首、中、尾三处随机键召回** | **3 / 3 逐字全对**（`end_turn`） | **3 / 3 逐字全对**（`end_turn`） |
| **端到端 API 墙钟耗时** | `35.055 秒` | `30.967 秒` |
| **Prefill 耗时（吞吐）** | `32.336 秒`（`1,236.8 tok/s`） | `28.647 秒`（`2,268.2 tok/s`） |
| **Decode 耗时（吞吐）** | `2.438 秒`（`20.9 tok/s`） | `1.897 秒`（`27.9 tok/s`） |

测完正常召回后，我拿同一份 `64,977 tokens` 输入故意把输出上限调回 `2,048`。服务端干脆地返回了 `HTTP 400`，并提示剩余可用输出空间只剩 `551 tokens`（`65536 - 64977 - 8 = 551`）。这说明边界门禁卡得很准，不会静默截断用户的长输入。

不过，真正决定 64K 能不能当日常默认值的，不是上面那张满分检索表，而是下面这条让人捏把汗的内存曲线：

![64K 配置下的测试资源曲线：在约 73 秒的 15 次采样中，可用物理内存从 5.002 GiB 一度降至 0.015 GiB；最低值出现在约 40K 输入的 prefill。](/media/strata-20261022/context64k-available-ram.svg)

把启动快照和这 73 秒里的 15 个采样点拼在一起看，资源挤压的连锁反应就很直观了。

第一层挤压发生在启动时：上下文翻倍到 64K 后，更大的 KV Cache 和运行时状态要抢地盘，GPU 专家缓存只好从 32K 时的 `4,360` 个槽位（`8.30 GiB`）缩到 `4,106` 个槽位（`7.82 GiB`）。主机侧受限于当时的内存余量，锁页驻留的 CPU 专家补集退让得更狠，从 `10.07 GiB` 直接掉到了 `5.86 GiB`。

第二层挤压出现在 Prefill 峰值。整轮压测里显存峰值来到 `14,927 MiB`（核心温度最高 `62°C`），虚拟提交内存（Commit）最低还剩 `18.685 GiB`，所以没有触发进程崩溃（OOM）。但就在跑第一组 `39,992 tokens` 的 Prefill 期间，整机可用物理内存从 `5.002 GiB` 一路掉到了 **`0.015 GiB`（约 `15 MiB`）**。

`15 MiB` 的可用物理内存意味着操作系统已经没有回旋余地，只能不停回收文件页缓存（Page Cache）。别忘了，这时候主机侧锁页专家补集已经缩到 `5.86 GiB`，大量原本指望靠 OS 页缓存兜底的次冷专家，一旦失去页缓存掩护就会退化成实打实的 SSD 缺页读取。如果这时宿主机浏览器多开几个标签页，或者 WSL 里起一次 C++ 编译，整台机器随时会卡进内存换页抖动里。压测能跑通 65K，证明的是这套架构的容量上限；日常该配 32K 还是 64K，看的则是给桌面和开发工具留了多少喘息空间。

---

## 七、本地推理的适用边界与后续演进路线

把 Strata 放回整个本地和服务端推理生态里对照，它的取舍边界很清楚：

| 推理方案 | 核心设计重心 | 在单机大模型场景下的角色差异 |
| --- | --- | --- |
| **[llama.cpp](https://github.com/ggml-org/llama.cpp)** | 覆盖最广的模型家族、量化格式与跨平台硬件后端 | 通用本地推理标杆，支持按层 CPU/GPU 混合卸载；Strata 在底层也复用了部分 ggml 算子生态 |
| **[vLLM](https://github.com/vllm-project/vllm)** | 面向显存充裕环境的高并发吞吐、连续批处理与 PagedAttention | 主攻多请求服务端调度；当单模型体积远超单卡显存数倍时，并非其首要设计甜点 |
| **Strata（本次分层路径）** | 围绕超大规模稀疏 MoE 的访存形态定制三级存储协同 | 在 16 GB 显存 + 32 GB 内存上联合调度 GPU 热专家、CPU 锁页补集原地计算、异步 SSD 查表与推测窗口 |

这几天用下来，在单卡串行、内存紧平衡的本地机器上用这套编码服务，最顺手的习惯可以归成一句话：**小切口喂料、确定性校验**。别把整个仓库一股脑塞进对话，先在本地把符号定义、调用链和报错行号搜准，只把相关的几十行代码或单个类的生命周期送进去，把 Prefill 时间和内存余量花在刀刃上。格式提取、简单问答直接开 `none` 档快回，并发锁序和死锁排查再切 `low` 档；干完一个小问题就收口摘要、重开干净会话，别让多个后台 Agent 挤在同一把引擎串行锁前面互相堵车。

如果要把这套实验环境继续打磨成每天放心依赖的日常底座，后面按优先级有四件事值得做：

1. **补齐 32K 与 64K 的受控内存及缺页对比（P0）**：在固定后台负载下，分别采集两种窗口在启动、Prefill、Decode 阶段的可用 RAM、锁页内存、硬缺页（Hard Page Faults）和页面文件 I/O。借这组数据找出既装得下常用代码上下文、又能给桌面和 WSL 留足几 GB 缓冲的档位。
2. **把 Token 预检和制品哈希门禁前移（P0）**：让 `strata-review` 和评测客户端发请求前统一先调分词接口核算 `input + output + 8`。同时把固定 SHA-256 校验卡在部署脚本的 `iq_pack.py` 解包之前，坏分片第一时间停机报错。
3. **拆开客户端前缀和引擎参数的独立贡献（P1）**：固定权重和采样参数交错做 A/B 测试。分别测清精简 OpenCode 系统提示词（砍掉首轮上万 Token 的 Prefill 等待）、调整 CPU Worker 核数，以及开关 MTP 窗口对 P50/P95 端到端耗时的实际收益。
4. **扩充评测集并补跨层异常回归（P1/P2）**：把 GSM8K 扩到百题级、HumanEval 跑满全集，补上真实跨文件重构题和 OpenCode 临界自动压缩（Compaction）保真度测试。同时针对客户端中途断连取消、Prefill 槽位借还（Cache Lending）和冷热专家交换的并发边界补故障回归。

顺手附上这轮实验在宿主机和 WSL 中留存的核查记录索引（只含结构化摘要与配置指纹，不含隐私会话数据）：

| 阶段产物 | 本机归档路径 |
| --- | --- |
| 引擎构建元数据与服务配置 | `C:\AI\Strata\engine\BUILD.json`、`C:\AI\Strata\strata-coder-iq1_m.json` |
| 首次三层验收与隔离区清理记录 | `C:\AI\Strata-data\validation-20261007-120047`、`cleanup-20261007-131202` |
| OpenCode 2.0.24 连通与工具验证 | WSL `~/.config/opencode/strata-validation.json` |
| 代码审查与隔离评测逐题结果 | `python/projects/strata-review/results`、`python/llm_benchmark/results/strata-20261007` |
| 64K 检索脚本、结果与 15 点资源采样 | `C:\AI\Strata-data\context64k-test-20261008\test_context.py` 及 `run-1\summary.json`、`resources.json` |

---

> **源码与实验基线说明**：这轮实验完成于 2026-10-06 至 10-08（整理于 2026-10-22）。Strata 源码固定于提交 `82f46a8`（本地引擎版本 `0.1.40`），模型权重 `ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF`（`IQ1_M`）固定于版本 `5348543`，代码审查与评测工具位于个人实验仓 `LiShuMing/xlab` 提交 `af9a828`。
