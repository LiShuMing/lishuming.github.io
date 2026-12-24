---
title: "高并发查询为什么打不满 CPU：从 StarRocks 历史案例到多核 Linux Off-CPU 受控实测"
slug: "high-concurrency-query-off-cpu"
date: 2026-10-18T10:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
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

线上查询变慢，并发已经推到几百上千，机器的 CPU 利用率却始终停在 `20%–35%` 上不去。遇到这种现场，很多团队的第一反应是线程池还不够大，于是继续加并发。结果往往相反：线程加上去之后，CPU 依然没打满，尾延迟却翻倍往上走。

道理其实很朴素：多塞进来的线程只会加入抢锁的队伍，不会凭空变出更多可并行的有效计算。面对“高并发却低 CPU”的问题，盯着火焰图看“线程在 CPU 上算什么”往往找不到线索，真正该先问的是：**线程离开 CPU 之后，时间究竟花在了哪条等待路径上？**

下面分两部分来拆这个问题。前半部分把查询 Profile、Off-CPU 堆栈和系统上下文切换串成一条可复用的排查链。再结合 StarRocks 的三笔公开补丁（[#13373](https://github.com/StarRocks/starrocks/pull/13373)、[#13593](https://github.com/StarRocks/starrocks/pull/13593)、[#13604](https://github.com/StarRocks/starrocks/pull/13604)），还原高并发短查询里反复出现的三类“算子外围热点”。

后半部分，我写了一套独立开源的 C++17 多核 Linux 受控实验（[`offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)），在真实 88 核级服务器上复现了这些竞争形态。实测数据还顺带揭示了一个现场常看反的误区：怎样单靠自愿切换（`nvcsw`）和非自愿抢占（`nivcsw`），把“等锁阻塞造成的 Off-CPU”和“CPU 配额打满造成的调度等待”一眼分开。

![高并发低 CPU 排查证据链：从查询 Profile 到 Off-CPU 堆栈与系统上下文切换](/images/diagrams/sys-offcpu-diagnostic-chain.svg)

---

## 一、先分清“正在计算”与“离开 CPU 的两种等待”

平时最常用的 On-CPU 采样（例如 `perf record -e cpu-clock`）像一台只拍跑步选手的相机，只能看见正在执行指令的线程。一旦线程因为互斥锁、读写锁、磁盘或网络 I/O、条件变量而主动交出处理器去睡觉，它在 On-CPU 火焰图里就会“隐身”。

要看清这些“睡着的时间”，必须切到 **Off-CPU 分析**，常用工具包括 BCC 的 [`offcputime`](https://github.com/iovisor/bcc/blob/master/tools/offcputime.py) 或 Linux 内核暴露的 `/proc/<pid>/task/<tid>/schedstat`。它们的原理很直接：在调度器把线程切离 CPU 时记下当时的调用栈，等线程重新被调度回 CPU 时，把中间睡掉的时长累加上去。

不过，拿到 Off-CPU 数据后别急着下结论，有两条口径边界得先对齐：

1. 多线程累计等待可以远超采集窗口。如果 32 个执行线程在 30 秒采样窗口里各自平均有 20 秒睡在 `futex_wait`（Linux 线程抢锁失败后进入内核休眠的等待路径）上，折叠栈里的累计时间就会显示成 `640 秒`。这是窗口内全部线程的等待总和，不能直接读成“单条查询卡了 640 秒”。
2. 宽等待栈只是定位入口，不等于锁持有时间。一条调用栈在 Off-CPU 图里很宽，只能说明很多线程在这里排队；至于根因是临界区太长、锁粒度太粗，还是上游根本没喂饱任务队列，还得把查询 Profile（`ScheduleTime` / `PendingTime`）和系统计数器拼在一起裁决。

实际采集时，命令保持克制就够了。先确认目标进程、线程角色和采样窗口，再核对最宽的路径是否与业务现象吻合：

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

把上面的采样链路放到真实的分析型数据库（OLAP）高并发点查或小查询场景里，比如 2048 并发的单 Fragment 短查询、每节点 16 vCPU 却只跑到约 30% CPU，排查过程往往像剥洋葱。一层层拨开之后，最先撞上的通常不是计算算子本身，而是三类锁死并发扩展的外围设施。

### 2.1 对象生命周期撞上全局资源池

在分布式查询引擎里，一条查询会被拆成若干执行片段（Fragment Instance），每个片段都会构造并销毁自己的运行时状态对象 `RuntimeState`。当单条查询要跑好几秒时，初始化和销毁阶段去全局资源账本 `ResourcePool` 加一把锁、登记再注销，这点开销微不足道。

可一旦换成几十微秒到几毫秒的短查询，情况就反过来了。成百上千个线程每秒都在反复创建和析构 `RuntimeState`，原本面向长查询设计的集中式账本就会退化成全局串行点。这时 Off-CPU 折叠栈里最宽的一条柱子，往往直指 `RuntimeState::~RuntimeState() → futex_wait`。

StarRocks 公开补丁 [PR #13373](https://github.com/StarRocks/starrocks/pull/13373) 正是移除了已不再需要的全局 `ResourcePool` 注册与注销逻辑。背后的教训很实在：适合百毫秒级长任务的集中式管理设施，放到高并发微秒级短任务上，管理开销本身就会反超算子计算。

### 2.2 “已经分片”却因哈希偏斜沦为单桶热点

拆掉第一把全局锁并重新采样后，原本被压在底下的第二层竞争才会露头。这时往往能看到，执行期算子（例如 `ScanOperator`）会再次回查全局 `QueryContextManager` 来取查询上下文。哪怕这个管理器已经把锁拆成了 64 个分片读写锁（sharded `pthread_rwlock`），线程还是大面积堵在 `pthread_rwlock_rdlock` 和 `pthread_rwlock_wrlock` 上。

为什么拆了 64 把锁依然抢成一团？问题出在两层叠加。第一层是多余的重复查表：Fragment 准备阶段其实已经拿到了 `QueryContext`，执行阶段直接往下传即可，没必要再回全局表里找一次。第二层更隐蔽，出在分片索引的哈希分布上。如果分片槽位只取低位掩码（如 `hash(query_id.lo) & _slot_mask`），短时间内递增生成或低位对齐的 ID 就容易扎堆落进极少数热点槽位，64 个分片名存实亡。

StarRocks [PR #13593](https://github.com/StarRocks/starrocks/pull/13593) 同时动了两刀：准备阶段提前把上下文传给 `ScanOperator`，并改进了 `QueryContextManager` 的分片哈希混合方式。读代码时不能看到“64 个分片”就默认竞争已经摊平，落桶是不是均匀必须拿数据说话。

### 2.3 观测与统计设施在收尾路径制造锁争用

前两层清干净以后，高并发短查询的最后一道卡点常常藏在看似无害的可观测代码里。查询结束析构 `RuntimeProfile` 或刷新指标计数器时，如果顺手去更新了一份全局共享的 Profile 状态，所有收尾线程又会重新挤到同一把锁前面。StarRocks [PR #13604](https://github.com/StarRocks/starrocks/pull/13604) 就是通过移除未使用的全局 `RuntimeProfile` 注册路径、改用更轻量的计数方式，解开了这层争用。

可观测性同样有成本账要算。任何代码进热路径或请求收尾路径前，最好过一遍三个问题：这项统计现在还有人在看吗？能不能先记在线程局部（Thread-Local）计数里再聚合？高并发短请求下会不会碰到全局共享锁？

### 2.4 为什么光看 Off-CPU 宽栈还不够？

除了上面这种长阻塞的大柱子，现场还有一类更隐蔽的故障叫“短而频繁的同步”。单次等待时间很短，在 Off-CPU 火焰图上未必聚得出刺眼的宽栈，但系统层面的上下文切换频率会冲到每秒几十万次，比如执行线程和 I/O 线程高频争抢同一条任务队列。

因此，排查高并发退化不能只看一张火焰图。把 Off-CPU 堆栈、自愿与非自愿上下文切换（`nvcsw` / `nivcsw`）以及机器负载基线摆在同一张表里对照，才能避免看偏。

---

## 三、多核 Linux 受控复现实验：四组实现从 1 到 64 线程的真实物理曲线

由于历史生产压测的环境与原始火焰图已无法还原，我不补造任何历史收益数字，而是写了一套零第三方依赖的 C++17 受控实验（[`static/code/off-cpu-lab/offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)）。任何人在普通 Linux 机器上花 10 秒就能跑完，四个实验臂严格对应前面拆出的四类机制：

1. `global_mutex`：每个约 `5.6 µs` 的短任务在首尾两次获取同一把全局 `std::mutex`，模拟全局 `ResourcePool` 或 `RuntimeProfile` 的生命周期登记。
2. `biased_sharded_rwlock`：准备 64 个按 64-byte 缓存行对齐的 `pthread_rwlock_t` 分片，执行首尾加写锁、中间加读锁，但故意用低位对齐的 `query_id & 63` 做槽位映射，模拟哈希低位碰撞退化成单热点桶。
3. `mixed_sharded_rwlock`：与上一组完全相同的 64 分片 `pthread_rwlock_t`，仅把索引函数换成混合更均匀的 `splitmix64(query_id) & 63`，单变量检验哈希打散的独立收益。
4. `passed_ctx_local`：准备阶段预传上下文，统计全收口到线程局部状态，热路径零共享锁，代表三笔修复全部落地后的稳态上界。

实验跑在一台空载多核 x86_64 Linux 服务器上（内核 `4.19`，`GCC 9.2 -O2`，每档运行 `1,000 ms`），横扫 `1 / 4 / 8 / 16 / 32 / 64` 线程。吞吐、P50/P99、有效 On-CPU/Off-CPU 占比、自愿与非自愿切换以及运行队列等待，全部直接取自内核 `getrusage(RUSAGE_SELF)` 和每线程 `/proc/self/task/<tid>/schedstat`。

![高并发短任务 Off-CPU 与锁竞争受控复现实验：1→64 线程扩展曲线与两类低 CPU 特征对比](/images/diagrams/sys-offcpu-lock-contention-benchmarks.svg)

下面先看两个关键并发档位的实测对照：32 线程尚未触及容器核数配额上限，纯粹反映锁与哈希机制的差异；64 线程则越过了可用核数上限，用来观察配额不足时的调度表现。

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

把这几行数据横向对比，能看清四个很有意思的现象。

先看 **偏斜分片读写锁的负扩展**。`biased_sharded_rwlock` 在 1 线程时跑到 `173.8K QPS`，4 线程勉强爬到 `602K`，之后越加线程反而越慢。到了 32 线程，吞吐跌回 `322.3K QPS`，CPU 跌到 `32.3%`（Off-CPU 占到 `67.7%`）。推到 64 线程更进一步掉到 `253.6K QPS`，CPU 只剩 `20.8%`，P99 延迟拉长了 `246×`（`6.16 → 1,516.2 µs`），自愿上下文切换达到 `51 万次/秒`。这正好复现了文章开头那种“并发越高、CPU 越低、吞吐倒退”的现场。

再看只改一行哈希混合的收益。同样是 64 把读写锁、临界区代码一字未动，把低位取模换成 `SplitMix64` 后，`mixed_sharded_rwlock` 在 32 线程下把 QPS 从 `322.3K` 直接拉到 `4.78M`（`14.8×`）。对应的 P99 从 `520.4 µs` 降到 `15.6 µs`（`-97.0%`），自愿切换也从 `47.7 万/s` 降到 `3.3 万/s`（`-93.1%`）。如果再进一步去掉热路径查锁（`passed_ctx_local`），32 线程吞吐升至 `5.45M QPS`（相对偏斜锁 `16.9×`），P99 稳在 `6.16 µs`（与单线程 `6.15 µs` 持平），自愿切换减少了 `99.986%`，只剩 `66 次/秒`。

顺着表格往下看，32 线程的 `global_mutex` 藏着一个反直觉的对照：它的账面 CPU 高达 `95.6%`，Off-CPU 只有 `4.4%`，为什么吞吐（`687K QPS`）还是比无锁路径慢了 `7.9×`？把 `global_mutex`（`274K nvcsw/s`）和 `biased_sharded_rwlock`（`On-CPU 32.3%`、`322K QPS`、`477K nvcsw/s`）放在一起就明白了。这是不同锁原语的“伪装形态”：临界区很短时，`std::mutex` 大量时间花在内核 `futex` 自旋唤醒，以及多核反复抢写同一个 64 字节缓存行带来的跨核同步（缓存行乒乓）上。结果账面 CPU 看着高达 `95%`，实际都在内核态 `sys%` 空转，有效吞吐依然比无锁慢了近 8 倍；而 `pthread_rwlock_t` 在读写混争下更早把线程送进睡眠队列，直接把账面 CPU 拉低到了 `32%`。所以 CPU 看着高不代表没有锁竞争，还得同时盯住 `nvcsw/s` 和 `sys%`。

最后一行 `passed_ctx_local`（64 线程）则给出了最容易看反的一组信号。此时热路径完全无锁，自愿切换只有 `107 次/秒`，但 Off-CPU 占比却跳到了 `39.6%`。原因藏在表格最右两列：非自愿抢占切换（`nivcsw/s`）升到 `52,546 次/秒`，64 个线程在内核就绪队列里的累计等待（`schedstat wait_ns`）达到 `25.2 秒`。这台测试环境受容器与宿主可用核数配额限制，有效算力约 ~39 核；64 个持续满算的线程超配之后，只能轮流在运行队列里等时间片。

这两组数字把“离开 CPU 的两种等待”分得一清二楚。线程主动等锁时，表现为高自愿切换（`nvcsw`）和低非自愿抢占（`nivcsw`）。线程等 CPU 配额时则刚好相反，表现为低自愿切换、高非自愿抢占外加高运行队列等待。

---

## 四、把排查沉淀成一套可复用的判断矩阵

不管是数据库执行引擎、RPC 网关、AI 推理调度器还是实时机器人控制环路，遇到“并发高、吞吐卡死”的问题，都可以按下面这张最小核对表一步步收口：

| 排查问题 | 核心证据入口 | 典型量化特征 | 必须避开的误判 |
| :--- | :--- | :--- | :--- |
| **算子慢还是调度慢？** | 查询 Profile (`ScheduleTime` / `PendingTime`) | 执行时间占比低，等待调度/初始化占比高 | 不同阶段计时器可能重叠，不可机械相加 |
| **锁阻塞还是缺 CPU 配额？** | `getrusage` (`nvcsw` vs `nivcsw`) + `schedstat` | 锁阻塞：**高 `nvcsw` + 低 `nivcsw`**；核数超配：**低 `nvcsw` + 高 `nivcsw` + 高 `rq_wait`** | 把容器 CPU throttling 误当成代码锁竞争，或反过来盲目调大线程数 |
| **线程究竟睡在哪把锁上？** | `offcputime` 折叠栈 + `perf stat` | 宽栈直指 `futex_wait` / `pthread_rwlock_*` / `~RuntimeState` | 把多线程累计等待秒数误写成单条请求延迟 |
| **修复到底赚了多少？** | 同负载重采（QPS / P99 / CPU% / `nvcsw`） | 剥掉第一层锁后，重采确认是否暴露第二层热点 | 用“单张火焰图变窄”代替完整吞吐与 P99 验收 |

---

## 五、实验环境、源码复现与公开参考

- 历史公开补丁参考（仅用于还原机制脉络，未复跑历史 StarRocks 集群）：[StarRocks PR #13373](https://github.com/StarRocks/starrocks/pull/13373)（移除 `RuntimeState` 全局 ResourcePool 锁）、[PR #13593](https://github.com/StarRocks/starrocks/pull/13593)（上下文预传与 `QueryContextManager` 分片哈希改进）、[PR #13604](https://github.com/StarRocks/starrocks/pull/13604)（移除全局 RuntimeProfile 争用）。
- 延伸参考：Brendan Gregg [Off-CPU Analysis](https://www.brendangregg.com/offcpuanalysis.html) · BCC [`offcputime.py`](https://github.com/iovisor/bcc/blob/master/tools/offcputime.py) · 站内关联阅读：[查询并行度的三次决策]({{< relref "2026-09-12-dive-dop.md" >}})、[Linux 内核性能原语：从 rseq 到 sched_ext]({{< relref "2026-11-21-linux-kernel-performance-primitives-rseq-to-sched-ext.md" >}})。
- 本次受控实验基线与一键复现：多核 x86_64 Linux（内核 `4.19`，`GCC 9.2`，`-O2 -std=c++17`，空载单进程执行），完整源码已随文开源至 [`/code/off-cpu-lab/offcpu_bench.cpp`](/code/off-cpu-lab/offcpu_bench.cpp)：
  ```bash
  g++ -O2 -std=c++17 -pthread static/code/off-cpu-lab/offcpu_bench.cpp -o offcpu_bench
  ./offcpu_bench --work-iters 2500 --duration-ms 1000
  ```
