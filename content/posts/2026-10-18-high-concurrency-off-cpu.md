---
title: "高并发查询为什么打不满 CPU：从 StarRocks 历史案例到多核 Linux Off-CPU 受控实测"
slug: "high-concurrency-query-off-cpu"
date: 2026-10-18T10:00:00+08:00
lastmod: 2026-12-20T09:30:00+08:00
categories:
  - 操作系统与内核
  - 工程实践
tags:
  - Off-CPU
  - 性能优化
  - StarRocks
  - Linux
  - eBPF
  - 锁竞争
description: "拆解高并发短查询 CPU 打不满背后的两类完全不同的 Off-CPU 根因：结合 StarRocks 公开 PR（#13373 / #13593 / #13604）外围锁热点案例，并用独立可复现的 C++17 多核 Linux 受控实验，实测对比全局互斥锁、偏斜分片读写锁、均匀分片与预传上下文在 1–64 线程下的吞吐、P99 延迟、On/Off-CPU 占比与上下文切换。"
draft: false
toc: true
math: false
---

线上查询变慢、并发已经推到几百上千、机器的 CPU 利用率却始终卡在 `20%–35%` 上不去——遇到这种现象，工程团队最常见的本能反应是“线程池还不够大，再加并发”。结果往往适得其反：加完线程后 CPU 依然没打满，尾延迟却成倍飙升。

原因其实很朴素：**增加参与抢锁的线程数，并不会凭空变出更多可并行的有效计算。** 面对“高并发却低 CPU”的现场，真正该问的第一句话不是“线程在 CPU 上算什么”，而是 **“线程离开 CPU 之后，时间究竟花在了哪条等待路径上”**。

下文分两部分展开：前半部分把查询 Profile、Off-CPU 堆栈与系统上下文切换串成一条可复用的排查证据链，并结合 StarRocks 的三笔公开补丁（[#13373](https://github.com/StarRocks/starrocks/pull/13373)、[#13593](https://github.com/StarRocks/starrocks/pull/13593)、[#13604](https://github.com/StarRocks/starrocks/pull/13604)）还原高并发小查询中反复出现的三类“算子外围热点”；后半部分用一套独立开源的 C++17 多核 Linux 受控实验（[`offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)），在真实 88 核级服务器上完整复现这几类竞争形态，并实测揭示一个极易被忽略的现场误区——**如何仅靠自愿切换（`nvcsw`）与非自愿抢占（`nivcsw`）一眼区分“锁阻塞导致的 Off-CPU”和“CPU 配额打满导致的调度等待”**。

![高并发低 CPU 排查证据链：从查询 Profile 到 Off-CPU 堆栈与系统上下文切换](/images/diagrams/sys-offcpu-diagnostic-chain.svg)

---

## 一、先分清“正在计算”与“离开 CPU 的两种等待”

On-CPU 采样（如 `perf record -e cpu-clock`）只能看见正在跑指令的线程；一旦线程因为互斥锁、读写锁、磁盘/网络 I/O 或条件变量主动让出处理器，它在 On-CPU 火焰图里就会“隐身”。此时必须切到 **Off-CPU 分析**（如 BCC 的 [`offcputime`](https://github.com/iovisor/bcc/blob/master/tools/offcputime.py) 或内核 `/proc/<pid>/task/<tid>/schedstat`）：在调度器切换离开 CPU 的瞬间记录调用栈，并在重新被调度上 CPU 时累计耗时。

使用 Off-CPU 数据前，有两条口径边界必须先划清：

1. **多线程累计等待可以远超采集窗口**：如果 32 个执行线程在 30 秒采样窗口里平均各有 20 秒睡在 `futex_wait` 上，折叠栈里看到的累计时间是 `640 秒`——它是窗口内全部线程的合计等待，绝不能直接读成“单条查询卡了 640 秒”。
2. **宽等待栈是定位入口，不等于锁持有时间**：一条栈在 Off-CPU 里很宽，只说明大量线程在这里排队；究竟是临界区太长、锁粒度太粗，还是上游根本没喂饱任务队列，需要把查询 Profile（`ScheduleTime` / `PendingTime`）和系统计数器（上下文切换频率、IPC、运行队列等待）拼在一起裁决。

基础采集命令保持克制即可——先确认进程、线程类别与窗口，再看最宽路径是否与业务症状吻合：

```bash
# 1. 进程级 Off-CPU 折叠栈（30s，需 BCC/eBPF 权限）
sudo /usr/share/bcc/tools/offcputime -df -p <pid> 30 > offcpu.stacks

# 2. 聚焦单个可疑工作线程
sudo /usr/share/bcc/tools/offcputime -d -t <tid> 30

# 3. 捕获“短而频繁”的同步与队列争用（无需 eBPF 也可运行）
perf stat -e task-clock,context-switches,cpu-migrations,cycles,instructions -p <pid> -- sleep 10
```

---

## 二、高并发小查询的三类典型“算子外围热点”

在经典分析型数据库（OLAP）的高并发点查或小查询场景里（例如 2048 并发单 Fragment 短查询、每节点 16 vCPU 却只跑到 ~30% CPU），排查往往会像剥洋葱一样逐层暴露三类**完全不在计算算子内部、却彻底锁死并发扩展的外围设施**：

### 2.1 对象生命周期撞上全局资源池

每个 Fragment Instance 都会构造并析构自己的 `RuntimeState`。当单个查询只跑几十微秒到几毫秒时，如果初始化与销毁路径每次都要向一个全局 `ResourcePool` 加锁注册和注销，原本为长查询设计的集中式资源账本就会在高并发短查询下瞬间退化为全局串行瓶颈——Off-CPU 折叠栈里最宽的一条路径往往直指 `RuntimeState::~RuntimeState() → futex_wait`。

StarRocks 公开补丁 [PR #13373](https://github.com/StarRocks/starrocks/pull/13373) 正是移除了已不再需要的全局 ResourcePool 注册/注销机制。这里的架构教训很明确：**适合百毫秒级长任务的集中式管理设施，放到高并发微秒级短任务上，管理开销本身就会反超算子计算。**

### 2.2 “已经分片”却因哈希偏斜沦为单桶热点

拆掉第一把全局锁并**重新采样**后，原本被掩盖在下面的第二层竞争才会浮出水面：执行期算子（例如 `ScanOperator`）再次回查全局 `QueryContextManager` 获取上下文，即使管理器本身已经做了分片读写锁（sharded `pthread_rwlock`），线程依然大面积堵在 `pthread_rwlock_rdlock` / `pthread_rwlock_wrlock` 上。

问题出在两层叠加：第一层是**可避免的重复查表**——Fragment 准备阶段其实已经拿到 `QueryContext`，执行阶段完全可以直接透传；第二层是**分片哈希低位分布不均**——如果分片索引只用原始低位掩码（如 `hash(query_id.lo) & _slot_mask`），短时间内递增或低位对齐生成的 ID 很容易扎堆落进极少数热点槽位。StarRocks [PR #13593](https://github.com/StarRocks/starrocks/pull/13593) 同时做了两刀手术：准备阶段提前把上下文传给 `ScanOperator`，并改进 `QueryContextManager` 的分片哈希混合方式。**千万别因为代码里写了“64 个分片”就默认锁竞争已经被均匀摊开。**

### 2.3 观测与统计设施在收尾路径制造锁争用

前两层清理完后，高并发短查询的最后一刀常常落在看似无害的可观测代码上：`RuntimeProfile` 销毁或计数器更新时触碰了全局 Profile 共享状态。StarRocks [PR #13604](https://github.com/StarRocks/starrocks/pull/13604) 移除了未使用的全局 RuntimeProfile 注册路径，改用轻量化计数方式承载必要吞吐指标。

可观测性同样有成本模型：在进入热路径或请求收尾路径前，值得逐一核对三个问题——这项统计还在被消费吗？能否从线程局部（Thread-Local）计数聚合派生？高并发短请求下会不会触碰全局共享锁？

### 2.4 为什么光看 Off-CPU 宽栈还不够？

另一类同样常见却更隐蔽的现场是“**短而频繁的同步**”：单次阻塞极短，Off-CPU 火焰图上未必能聚成一根刺眼的大柱子，但系统计数器里的上下文切换频率会突然飙到每秒几十万次（例如执行线程与 I/O 线程高频争抢同一条任务队列）。因此排查高并发回退必须把 **Off-CPU 堆栈 + `nvcsw` / `nivcsw` 上下文切换 + 缓存/机器基线** 放在同一张表里核对，而不能只看单张图。

---

## 三、多核 Linux 受控复现实验：四组实现从 1 到 64 线程的真实物理曲线

由于历史生产压测的环境与原始火焰图已无法还原，我们不补造任何历史收益数字，而是编写了一套零第三方依赖、任何人都能在普通 Linux 机器上 10 秒复现的 C++17 受控实验（[`static/code/off-cpu-lab/offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)），严格对应上文拆出的四类机制：

1. **`global_mutex`**：每个约 `5.6 µs` 的短任务在首尾两次获取同一把全局 `std::mutex`（模拟全局 `ResourcePool` / `RuntimeProfile` 生命周期登记）；
2. **`biased_sharded_rwlock`**：64 个按 64-byte 缓存行对齐的 `pthread_rwlock_t` 分片，但使用低位对齐的 `query_id & 63`（模拟分片哈希低位碰撞退化成单热点桶，执行首尾写锁 + 中间读锁）；
3. **`mixed_sharded_rwlock`**：完全相同的 64 分片 `pthread_rwlock_t`，仅将索引函数替换为 `splitmix64(query_id) & 63`（单变量验证哈希均匀化的独立收益）；
4. **`passed_ctx_local`**：准备阶段预传上下文、统计全部收口到线程局部状态，热路径零共享锁（对应三笔修复全部落地后的稳态上界）。

实验在一台空载多核 x86_64 Linux 服务器（内核 `4.19`，`GCC 9.2 -O2`，每档运行 `1,000 ms`）上扫完 `1 / 4 / 8 / 16 / 32 / 64` 线程，直接从内核 `getrusage(RUSAGE_SELF)` 与每线程 `/proc/self/task/<tid>/schedstat` 读取真实吞吐、P50/P99、有效 On-CPU/Off-CPU 占比、自愿/非自愿上下文切换与运行队列等待时长：

![高并发短任务 Off-CPU 与锁竞争受控复现实验：1→64 线程扩展曲线与两类低 CPU 特征对比](/images/diagrams/sys-offcpu-lock-contention-benchmarks.svg)

先看 **32 线程（未触及容器核数配额上限、纯粹反映锁与哈希机制差异）** 以及 **64 线程（触及核数配额上限）** 的完整实测对照：

| 实验臂 | 线程数 | 吞吐 (QPS) | P50 (µs) | **P99 (µs)** | **On-CPU %** | **Off-CPU %** | **自愿切换 (`nvcsw/s`)** | **非自愿抢占 (`nivcsw/s`)** | 运行队列等待 (ms) |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `biased_sharded_rwlock` | `1` | `173,769` | `5.67` | `6.16` | `100.0%` | `0.0%` | `2` | `0` | `0.0` |
| `biased_sharded_rwlock` | `16` | `380,163` | `20.26` | `199.14` | `48.3%` | **`51.7%`** | `356,484` | `207` | `349.5` |
| **`biased_sharded_rwlock`** | **`32`** | **`322,291`** | `39.45` | **`520.35`** | **`32.3%`** | **`67.7%`** | **`477,244`** | `360` | `570.9` |
| `biased_sharded_rwlock` | `64` | `253,624` | `93.02` | **`1,516.21`** | **`20.8%`** | **`79.2%`** | **`510,064`** | `1,254` | `1,153.9` |
| `global_mutex` | `8` | `831,308` | `7.57` | `33.22` | `95.5%` | `4.5%` | `89,333` | `140` | `48.4` |
| **`global_mutex`** | **`32`** | **`687,088`** | `37.71` | **`173.94`** | `95.6%` | `4.4%` | **`274,065`** | `3,807` | `394.8` |
| `global_mutex` | `64` | `580,612` | `83.30` | `447.00` | `91.2%` | `8.8%` | `220,409` | `33,320` | `3,980.0` |
| **`mixed_sharded_rwlock`** | **`32`** | **`4,779,703`** | `6.11` | **`15.62`** | `98.9%` | `1.1%` | `33,122` | `751` | `62.7` |
| `mixed_sharded_rwlock` | `64` | `6,659,181` | `6.34` | `58.82` | `80.0%` | `20.0%` | `201,686` | `39,498` | `4,306.3` |
| **`passed_ctx_local`** | **`32`** | **`5,451,647`** | `5.85` | **`6.16`** | **`99.7%`** | **`0.3%`** | **`66`** | `472` | `69.9` |
| **`passed_ctx_local`** | **`64`** | `6,436,423` | `5.87` | `11.20` | **`60.4%`** | **`39.6%`** | **`107`** | **`52,546`** | **`25,211.7`** |

这组真实数据里藏着四条比教材深刻得多的工程发现：

1. **偏斜分片读写锁完整重现了“并发越高、CPU 越低、吞吐倒退”的经典症状**：`biased_sharded_rwlock` 在 1 线程跑到 `173.8K QPS`，4 线程勉强涨到 `602K`，随后一路负扩展——到 32 线程跌回 **`322.3K QPS`**、CPU 跌到 **`32.3%`**（**Off-CPU 高达 `67.7%`**），到 64 线程更暴跌至 **`253.6K QPS`**、CPU 只剩 **`20.8%`**、P99 恶化 **`246×`**（`6.16 → 1,516.2 µs`），自愿上下文切换冲破 **`51 万次/秒`**！
2. **只改一行哈希混合（`SplitMix64`），吞吐立涨 `14.8×`**：同样 64 把读写锁、完全相同的临界区代码，`mixed_sharded_rwlock` 在 32 线程下把 QPS 从 `322.3K` 直接拉到 **`4.78M`（`14.8×`）**，P99 从 `520.4 µs` 砸到 **`15.6 µs`（`-97.0%`）**，自愿切换从 `47.7 万/s` 骤降至 `3.3 万/s`（`-93.1%`）。进一步去掉热路径查锁（`passed_ctx_local`）后，32 线程冲到 **`5.45M QPS`（相对偏斜锁 `16.9×`）**，P99 纹丝不动地钉在 **`6.16 µs`**（与单线程 `6.15 µs` 持平），自愿切换暴跌 **`99.986%`**（仅 `66 次/秒`）。
3. **反直觉对照：`global_mutex` 为什么 CPU 显示 `95.6%` 却依然慢了 `7.9×`？** 对比 32 线程的 `global_mutex`（`On-CPU 95.6%`, `687K QPS`, `274K nvcsw/s`）与 `biased_sharded_rwlock`（`On-CPU 32.3%`, `322K QPS`, `477K nvcsw/s`），可以看到不同锁原语的“伪装形态”：在极短临界区下，`std::mutex` 底层大量时间耗在内核 `futex` 自旋/唤醒与缓存行乒乓上，导致账面 CPU 看起来高达 `95%`，实际都在烧 `sys` 内核空转，有效吞吐依然比无锁路径慢了近 **8 倍**；而 `pthread_rwlock_t` 在读写混争下更早进入睡眠队列，直接把账面 CPU 砸到了 `32%`。**所以 CPU 看起来高不代表没有锁竞争，必须同时盯住 `nvcsw/s` 和 `sys%`。**
4. **最精彩的一笔对照出现在 64 线程的 `passed_ctx_local`**：此时热路径完全无锁（自愿切换只有 **`107 次/秒`**），但 Off-CPU 占比却突然跳到了 **`39.6%`**！看最后两列就瞬间破案——非自愿抢占切换（`nivcsw/s`）暴涨到 **`52,546 次/秒`**，64 个线程在运行队列里的累计排队等待（`schedstat wait_ns`）飙到 **`25.2 秒`**。原因非常硬核：运行环境受容器/宿主可用核数配额制约（约 ~39 核有效算力），64 个持续满算的线程超配后被迫在内核就绪队列里排队轮转。**仅仅对比 `nvcsw` 与 `nivcsw` + `rq_wait`，就能 1 秒区分“线程在等锁（高自愿切换）”和“线程在等 CPU 配额（低自愿切换 + 高非自愿抢占 + 高运行队列等待）”。**

---

## 四、把排查沉淀成一套可复用的判断矩阵

面对任何高并发系统（数据库执行引擎、RPC 网关、AI 推理调度器或实时机器人控制环路）的“并发高、吞吐卡死”故障，都可以按这张最小核对表收口：

| 排查问题 | 核心证据入口 | 典型量化特征 | 必须避开的误判 |
| :--- | :--- | :--- | :--- |
| **算子慢还是调度慢？** | 查询 Profile (`ScheduleTime` / `PendingTime`) | 执行时间占比低，等待调度/初始化占比高 | 不同阶段计时器可能重叠，不可机械相加 |
| **锁阻塞还是缺 CPU 配额？** | `getrusage` (`nvcsw` vs `nivcsw`) + `schedstat` | 锁阻塞：**高 `nvcsw` + 低 `nivcsw`**；核数超配：**低 `nvcsw` + 高 `nivcsw` + 高 `rq_wait`** | 把容器 CPU throttling 误当成代码锁竞争，或反过来盲目调大线程数 |
| **线程究竟睡在哪把锁上？** | `offcputime` 折叠栈 + `perf stat` | 宽栈直指 `futex_wait` / `pthread_rwlock_*` / `~RuntimeState` | 把多线程累计等待秒数误写成单条请求延迟 |
| **修复到底赚了多少？** | 同负载重采（QPS / P99 / CPU% / `nvcsw`） | 剥掉第一层锁后，重采确认是否暴露第二层热点 | 用“单张火焰图变窄”代替完整吞吐与 P99 验收 |

---

## 五、实验环境、源码复现与公开参考

- **历史公开补丁参考**（仅用于还原机制脉络，未复跑历史 StarRocks 集群）：[StarRocks PR #13373](https://github.com/StarRocks/starrocks/pull/13373)（移除 `RuntimeState` 全局 ResourcePool 锁）、[PR #13593](https://github.com/StarRocks/starrocks/pull/13593)（上下文预传与 `QueryContextManager` 分片哈希改进）、[PR #13604](https://github.com/StarRocks/starrocks/pull/13604)（移除全局 RuntimeProfile 争用）。
- **延伸参考**：Brendan Gregg [Off-CPU Analysis](https://www.brendangregg.com/offcpuanalysis.html) · BCC [`offcputime.py`](https://github.com/iovisor/bcc/blob/master/tools/offcputime.py) · 站内关联阅读：[查询并行度的三次决策]({{< relref "2026-09-12-dive-dop.md" >}})、[Linux 内核性能原语：从 rseq 到 sched_ext]({{< relref "2026-11-21-linux-kernel-performance-primitives-rseq-to-sched-ext.md" >}})。
- **本次受控实验基线与一键复现**：多核 x86_64 Linux（内核 `4.19`，`GCC 9.2`，`-O2 -std=c++17`，空载单进程执行），完整源码已随文开源至 [`/code/off-cpu-lab/offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)：
  ```bash
  g++ -O2 -std=c++17 -pthread static/code/off-cpu-lab/offcpu_bench.cpp -o offcpu_bench
  ./offcpu_bench --work-iters 2500 --duration-ms 1000
  ```
