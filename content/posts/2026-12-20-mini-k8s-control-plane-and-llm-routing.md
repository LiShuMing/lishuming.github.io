---
title: "从零手写迷你 Kubernetes 控制面：MVCC Watch、零分配 Workqueue、期望门控与 LLM 集群路由实测"
slug: "mini-k8s-control-plane-and-llm-routing"
date: 2026-12-20T11:30:00+08:00
lastmod: 2026-12-24T15:05:00+08:00
categories:
  - 分布式系统
  - AI Infra
tags:
  - Kubernetes
  - 控制面
  - MVCC
  - Go
  - LLM Serving
  - 路由调度
description: "基于纯 Go 零第三方依赖的 xlab/labs/k8s-lab 源码与基准实测，从第一性原理拆解声明式控制面的四块承重墙——MVCC 乐观锁与慢消费 Watch 断链、0-alloc 脏集合去重与最小堆指数退避 Workqueue、防扩容雪崩的 Expectations 门控，以及延伸到多实例 LLM Serving 的 Prefix-Aware 与 PD 分离集群路由实测。"
draft: false
toc: true
math: true
---

如果要从零写一个“维持 60 个 Pod 始终存活”的集群控制器，最顺手的写法几乎一定是同步 RPC 链。用户调用 `Scale(60)`，控制器直接发 60 次 `CreatePod` 给调度器，调度器再通知节点拉起容器，全部成功就返回 200。

这套同步命令式设计在演示环境里很清爽，但放到真实分布式集群中，第一次节点抖动就会露出破绽。假如建到第 37 个 Pod 时控制器重启了，或者第 19 个节点刚好网络超时，系统到底已经建了多少个 Pod？盲目重试会不会多拉出一倍的幽灵副本？两个运维同时修改副本数，又该算谁覆盖谁？

有人会想到换成消息队列：订阅事件流，收到一条 Pod 删除事件就补建一个。可只要网络丢过一条消息，或者重放了一条旧通知，实际副本数就会永久偏离目标，再也追不回来。

Kubernetes 控制面用一套非常克制的架构绕开了这些泥潭。它把所有组件解耦到一张带单调版本号的中心状态表（APIServer + MVCC Store）两侧。事件流只充当“门铃”，提醒你该干活了。每个控制器则永远对照当前世界的最新快照做幂等纠偏（水平触发，Level-Triggered Reconciliation），缺几个补几个，多几个删几个。

为了把纸面原理里的并发边界和性能账真正算清楚，我在 [`xlab/labs/k8s-lab`](https://github.com/LiShuMing/xlab/tree/main/labs/k8s-lab) 用纯 Go 标准库从零实现了一套迷你控制面。整个工程零第三方依赖，10 个内部包的语句覆盖率落在 `80.5%–98.0%`，`go test -race -count=3` 全部通过。写完基础闭环后，我又把这套控制面抽象延伸到了多实例大模型推理的集群路由仿真里，下面顺着数据流一环一环拆开看。

![迷你 Kubernetes 控制面全链路状态所有权与水平触发纠偏闭环](/images/diagrams/sys-k8s-control-plane-reconcile-loop.svg)

---

## 一、MVCC Store 与 Watch：为什么“唯一真源”比组件间 RPC 更抗抖动

声明式调度的前提，是所有组件对“此刻世界是什么状态”有一份唯一共识。在 `internal/store/store.go` 中，我用不到 500 行 Go 代码还原了 etcd 暴露给 Kubernetes 控制器的三条核心契约。

第一条是**全局递增的版本号与乐观并发控制**。你可以把存储看成一本每次改动都会盖流水号的账本，`revision` 从 `1` 起步（刻意避开零值歧义）。每次 `Create`、`Update` 或 `Delete` 都在写锁保护下把全局 `revision` 加一，并把新编号刻在对象的 `resourceVersion` 上。调用方执行 `Update` 时，必须报出自己刚才读回来的旧 `resourceVersion`。如果这期间已有别人改过该对象，`Store` 直接返回 `ErrConflict`，逼调用方重新读取最新快照再算一次 diff，绝不默默覆盖他人的修改。

第二条是 **Spec 与 Status 的双写路径隔离**。在 `internal/apiserver` 中，用户只写 `Spec`（期望副本数），控制器只通过独立的 `Status` 子资源更新观察到的计数（`Replicas` / `ReadyReplicas`），创建和删除子对象（Pod）则走另一套资源接口。三类写路径各守各的边界，控制器回写状态时就不会撞翻用户的扩缩容提交。

第三条是**两阶段 Watch 投递与慢消费断链自保**。如果服务端在持有写锁时直接往每个订阅者的 channel 发事件，只要有一个消费者卡住，整张控制面的写入都会跟着停摆。因此 `store.go` 把投递拆成两段：`commit()` 在锁内只按严格的修订号顺序，把事件追加到每个 `watcher.pending` 切片里；真正的发送由每订阅者独立的 `pump` 协程异步排入 `ch`。

同时，服务端维护了一段 `4096` 容量的环回事件日志，允许客户端从指定 `resourceVersion` 断线续传。一旦某个慢消费者的 `pending` 积压超过 `maxPending = 1024`，服务端干脆直接关闭这条 Watch 流。这会逼下游 Informer 触发一次全量 `Relist` 追平，用单点重同步换取控制面整体的内存与延迟安全。

这套机制的开销在单机压测里非常直观。带 MVCC 校验与 DeepCopy 隔离的 `store_put_get_update` 只需 `989.8 ns/op`（`go test -bench`，6 次分配 / 1,047 B；独立端到端压测为 `1,214.5 ns/op`）。而一次扫描 256 个对象的 `store_list_256` 需要 `96.5 µs`（258 次分配 / 75.3 KiB）。两者差出近两个数量级，这正好解释了为什么真实 Kubernetes 严禁控制器频繁轮询 `List`，必须靠 Informer 本地缓存加 Watch 增量流，把读放大压下去。

---

## 二、零分配 Workqueue 与指数退避：把风暴压平，把并发锁死在单对象粒度

拿到 Watch 事件流之后，写控制器最容易踩的第二个坑，是在 Informer 回调函数里直接调 `CreatePod` 或起 goroutine 并发处理。这种写法一遇上批量变更就会出两件事：突发风暴直接把 APIServer 打满，而且同一个 ReplicaSet 的两条相邻事件可能被两个 Worker 同时处理，逼得你在业务逻辑里塞满细粒度锁。

怎么既合并重复通知，又保证同一对象不会被并发踩踏？`internal/workqueue/queue.go` 复刻了 `client-go` 的双集合状态机（`dirty` 和 `processing`）加环形切片缓冲区（`queue []string`），不到 180 行代码就守住了三条不变量：

- **突发去重**：事件回调只往队列里投递对象的 `namespace/name` 键，不塞整包事件载荷。只要这个键已经在 `dirty` 集合里，连续涌入 64 次重复事件，也会自动合并成 1 次待处理记录。
- **单对象串行隔离**：`Get()` 取出一个键时，把它从 `dirty` 挪进 `processing`。如果 Worker 还在处理这个对象、外面又来了新事件，`Add()` 只把它重新标进 `dirty`，并不放回可执行队列。等 Worker 干完活调用 `Done(key)` 时，队列发现它仍在 `dirty` 里，才重新入队一次。这样一来，就算开了多个并发 Worker，同一个对象在任意时刻至多只有一个 Worker 在动。
- **零堆分配热路径**：`queue.go` 的环形缓冲区弹出元素后会立刻清零槽位，避免底层数组残留字符串指针拖慢 GC；容量不超过 64 时直接复用切片不反复释放。在 `go test -bench=. -benchmem` 实测下，完整的 `Add → Get → Done` 周期耗时 `217.2 ns/op`、`0 allocs/op`、`0 B/op`。把 64 次突发入队去重折叠成 16 个唯一键也只需 `6,248 ns`，依然保持 `0 allocs/op`。

解决了去重和隔离，还得防另一种故障：万一某个配置非法的“毒丸对象”次次处理都失败，如果失败后立刻放回队首重试，很快就会把 Worker 池占满，饿死其他健康对象。

为此，我在 `internal/workqueue/ratelimiter.go` 里叠加了一层 `RateLimitingQueue`。它用 `ExponentialFailureRateLimiter`（默认 `5 ms` 起步、指数翻倍、上限 `1 s`）给每个失败键单独计次，一旦成功就调 `Forget(key)` 清零。底层的延迟调度也没给每个任务单开 `time.AfterFunc` 协程，而是用一把 `waitMu` 保护的最小堆（`container/heap`）配一条惰性启动的后台 `waitingLoop` 协程统一托管。如果同一个键收到了更早的到期时间，直接在堆上原地 `heap.Fix` 提前唤醒。

在用 `go test -race -count=3 ./...` 反复折腾这套队列与 Informer 时，我顺手揪出并修了两处很有代表性的并发测试竞态（commit `14f88a5`）。

第一处出在 `TestRelistOnWatchBreak` 的 List 与 Watch 衔接窗口上。`Informer.WaitForSync()` 在初始 `List` 填完本地缓存后就返回了，但此时后台协程还没建好第一条 `Watch` 连接。测试如果紧跟着调 `breakLatestWatch()`，就会打在空气上。补齐“等待 Watch 注册就绪”的同步点之后，断链重连验证才真正稳了下来。

第二处是 `TestAddWhileProcessingRequeuesOnce` 里的协程泄漏抢消费。旧版 `getWithTimeout` 另起一条协程阻塞在 `q.Get()` 上验证超时，超时返回后却没把这条协程收掉。紧接着主协程调用 `q.Done("a")` 触发重入队时，那条滞留协程先一步把 `"a"` 抢走了，导致断言 `q.Len() == 1` 偶发失败。后来改成让同一条阻塞协程直接承接 `Done()` 唤醒后的唯一一次交付，既消了泄漏，又把语义测扎实了。

---

## 三、Expectations 门控：消灭水平触发控制器最隐蔽的“扩容雪崩”

按理说，有了 MVCC、Informer 和去重 Workqueue，手写一个 `ReplicaSetController` 应该很稳了。可真正跑起来，还是会撞上一个最隐蔽的真实 Bug。

我们把慢镜头放出来看一遍。假设 `replicas = 20` 刚提交进来，第一轮 Reconcile 查本地 Informer 缓存，看到当前归属 Pod 数是 `0`，于是向 APIServer 连续发出 20 个 `CreatePod` 请求后返回。

注意这里藏着几十微秒的时序差：这 20 个 Pod 已经写进服务端 `Store`，可对应的 20 条 Pod `Add` Watch 事件还在路上，还没全部落进本地 `podCache`。假如就在这个窗口里，第 1 个 Pod 的 `Add` 事件先抵达，又把 ReplicaSet 推进了工作队列，麻烦就来了。第二轮 Reconcile 查本地缓存只看见 `1` 个 Pod，就会误以为还差 `19` 个，顺手再多建 `19` 个 Pod。这就是水平触发控制器里常见的超发雪崩（Over-Provisioning Storm）。

真实 Kubernetes 用 `ControllerExpectations` 堵住了这个口子，我在 `internal/controller/replicaset.go` 里按原语义还原了这套记账门控：

- 控制器批量发出 `N` 个 `CreatePod`（或 `DeletePod`）之前，先调 `exp.expectCreations(rsKey, N)` 记一笔在途账：“还有 `N` 个刚发出去的创建没回传”。
- 每当 Pod Informer 的 `AddFunc` 收到一个归属该 ReplicaSet 的 Pod 事件，就调 `exp.creationObserved(rsKey)` 把在途计数减 `1`。
- 只要 `exp.satisfied(rsKey)` 还没满足（说明本地缓存尚未追平自己刚发出的写操作），Reconcile 就跳过本次扩缩容计算，只同步状态并等待后续事件。直到所有在途变更都被缓存看见，才允许算下一轮 `desired - observed` 差值。

我接着补上了 `internal/metrics`，用纯 Go 标准库实现了 Counter、Gauge 和 Histogram，并支持 Prometheus `/metrics`、`/debug/vars`、`/debug/pprof/` 与 `bench-report-v1.1` 导出。随后我在同一台 48 核 Xeon 上压测了全链路闭环。整条链路串起 APIServer、Store、Informer、RateLimitingQueue、ReplicaSetController、Scheduler 和 Kubelet。测试配置为 2 Workers、零模拟启动延迟：

![迷你 Kubernetes 控制面原语延迟、ReplicaSet 闭环收敛与 LLM 集群路由尾延迟实测](/images/diagrams/sys-k8s-control-plane-and-routing-bench.svg)

| 端到端场景 | 收敛总耗时 (ms) | 等效吞吐 (pods/s) | Reconcile 次数 | Expectations 拦下超发次数 | P50 / P99 Reconcile (µs) | 乐观锁冲突 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `scale_20_pods`（0 → 20 Pod Ready） | **`2.40`** | `8,334.8` | `29` | **`2`** | `20.2 / 162.1` | `0` |
| `scale_60_pods`（0 → 60 Pod Ready） | **`5.22`** | `11,496.9` | `35` | **`1`** | `59.6 / 1,802.5` | `0` |
| `self_heal_5_pods`（强杀 5/60 Pod 自愈） | **`1.59`** | `3,138.4` | `8` | **`2`** | `61.9 / 1,802.5` | `0` |

请特别看“Expectations 拦下超发次数”那一列。哪怕在全内存、单机微秒级 Watch 链路下，`scale_20_pods`、`scale_60_pods` 和 `self_heal_5_pods` 三次压测依然**每次都真实触发了 1–2 次 Expectations 拦截**。如果没有这 40 行记账代码，哪怕在单机内存里，这几毫秒内也会发生明显的 Pod 过量创建再销毁抖动。加了门控之后，全流程保持了 `0` 次乐观锁冲突，60 个 Pod 从零建到全部就绪只花 `5.22 ms`。

---

## 四、把控制面抽象延伸到多实例 LLM Serving 集群路由

在上一篇[《从 Mini-vLLM 到真实 Qwen3 GRPO 闭环》]({{< relref "2026-12-14-llm-system-serving-rlvr-and-kernel-boundaries.md" >}})里，我测的是单机单卡上的 Paged KV 和 Continuous Batching。一旦推理服务扩到多副本 GPU 集群，路由控制面立刻会碰上传统无状态 Web 负载均衡器完全看不见的物理约束。

这约束源于大模型推理两阶段截然不同的硬件胃口。收到请求后，引擎先要把几千字的输入提示词一次性读完、算出键值缓存（Prefill 阶段，极度吃算力），然后再逐个往外吐字（Decode 阶段，主要吃显存带宽）。更麻烦的是，每张卡显存里还沉淀着昂贵的历史前缀缓存（KV Prefix Cache）。如果把两种工作混在同一张卡上，一个长 Prompt 突然冲进来做 Prefill，同卡上所有正在吐字的请求就得被迫暂停，把字间延迟（Inter-Token Latency，ITL）直接拉爆。

为了把这笔集群账算清楚，我在 `labs/k8s-lab/internal/routing/routing.go` 里搭了一套确定性离散事件仿真器。实验配了 4 个 GPU 实例和 400 条泊松到达请求（`seed=42`），混合 70% 共享系统提示词多轮会话、18% 长 Prompt Prefill 突发和 12% 一次性提示词。单卡 Prefill 算力设为 `6,000 tok/s`，基础 Decode ITL 为 `10 ms`，每副本配 64 块 4,096 token KV 缓存。四代集群路由策略的实测如下：

| 路由策略 | Prefix Cache 命中率 | 平均 TTFT (ms) | **P99 TTFT (ms)** | 平均 Decode ITL (ms) | **P99 Decode ITL (ms)** | 副本负载偏斜比 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `round_robin`（盲轮询） | `83.00%` | `59.06` | `566.71` | `12.81` | `55.00` | `1.00` |
| `least_loaded`（最短队列） | `83.00%` | **`47.71`** | `294.50` | `11.48` | `37.08` | `1.41` |
| `prefix_aware`（带 `250ms` 过载守卫） | `84.75%` | `56.96` | `311.41` | `13.41` | `46.59` | `1.31` |
| **`pd_disaggregated`（2P + 2D 分离）** | **`86.00%`** | `65.89` | **`256.36`** | **`10.83`** | **`15.00`** | **`1.10`** |

把四行结果竖着比一遍，多实例 LLM 路由的两层核心权衡就非常清楚了。

先看 `round_robin`。它把请求数量分得绝对均匀（偏斜比 `1.00`），可一旦一个 2,000-token 的长 Prefill 随机砸中正在吐字的副本，整张卡的队列就会被堵住。结果 P99 TTFT 被拖到 `566.71 ms`，P99 Decode ITL 涨到 `55.0 ms`，足足是基础 ITL 的 `5.5×`。

再看 `prefix_aware`。它的本意是把带相同前缀的请求路由到已经缓存了热数据的温卡上，配合 `MaxSkewMs = 250 ms` 的过载守卫后，前缀命中率确实升到了 `84.75%`。但问题也跟着来了：热前缀往同一张卡扎堆时，同卡 Decode 依然会被长 Prefill 打断。它的 P99 ITL 落在 `46.59 ms`，反而不如完全不看缓存、只挑闲卡的 `least_loaded`（`37.08 ms`）。

最后看 Prefill/Decode 分离（PD Disaggregation）。把 4 张卡拆成 2 张 Prefill 加 2 张 Decode，两池之间通过模型化的高速互联传输 KV 块（\(\alpha = 1.5\text{ ms},\ \beta = 15\ \mu\text{s/tok}\)）。多出一步 KV 传输，确实让平均 TTFT 从 `47.71 ms` 涨到了 `65.89 ms`。但因为长 Prefill 突发再也挡不住 Decode 池吐字，**P99 Decode ITL 从 `55.0 ms` 压到了 `15.0 ms`（-72.7%）**，P99 TTFT 也降到全组最低的 **`256.36 ms`**。同时 Prefill 池专心缓存热点前缀，命中率反而进一步抬高到 **`86.0%`**。

---

## 五、单机控制面实验 vs 生产 Kubernetes 集群的边界

把这套迷你控制面拿去和生产级 Kubernetes 对齐，再对照 vLLM Production Stack、SGLang Router 和 Gateway API Inference Extension。哪些部分已经语义等价、哪些差距属于下一层工程账单，界限分得很清。

在机制层面，有五块核心原语和生产 `client-go` / `kube-controller-manager` 是同构的。它们分别是 MVCC 单调 `resourceVersion` 乐观锁、Informer 本地缓存加 Watch 断链 Relist、`dirty/processing` 双集合单对象串行 Workqueue、最小堆指数退避 `RateLimitingQueue`，以及防缓存滞后超发的 `ControllerExpectations`。

真正拉开距离的是生产环境的物理与规模边界。生产 etcd 跑在跨节点 Raft 共识日志上，单次写延迟会从本机的 `1.2 µs` 跳升到毫秒级磁盘 `fsync` 与跨机 RTT。生产 APIServer 还要扛 Protobuf/JSON 编解码、Webhook 准入、APF（API Priority & Fairness）限流以及分片 Watch Cache。而生产 PD 分离推理路由，除了调度策略本身，还得直面真实 PCIe/RDMA 拥塞、非对称 KV 传输失败重试，以及随流量波峰波谷变化的动态 P:D 弹性配比。

---

## 六、几条可迁移的系统设计结论

回看从 MVCC Store 到 LLM 集群路由这一整趟实现，有四条规律不只属于 Kubernetes，放到其他分布式控制系统里一样成立：

1. **水平触发（Level-Triggered）要求每个写动作天然幂等。** 事件流只管喊醒 Worker，不要在回调里直接做业务决策。只要把判断依据收口回“最新缓存加服务端 CAS”，丢事件、重复事件和进程崩溃重启就会自然收敛成同一条恢复路径。
2. **异步缓存架构必然带着读后写滞后，必须用显式在途账本封口。** 哪怕全内存单机延迟低到微秒级，本机压测依然次次触发 `Expectations` 拦截。凡是缓存与主存储之间存在异步复制延迟的控制闭环（不论是 K8s 控制器还是湖仓元数据调度器），都需要类似的在途计数或版本栅栏来挡住重复下发。
3. **高吞吐控制面的第一原则，是不被慢下游和毒丸任务拖垮。** 服务端给每个 Watch 划定积压上限并在超限时果断断链，客户端用单协程最小堆指数退避隔离失败键。这两道防线决定了集群在大规模抖动时，是稍微变慢还是连锁 OOM。
4. **LLM 集群调度不能照搬无状态 Web 均衡器的指标。** 只要 Prefill 和 Decode 共卡部署，平均延迟看着很平稳时，P99 ITL 也可能早已翻车五倍。把 KV 缓存亲和度（Prefix-Aware）与计算/访存阶段解耦（PD 分离）一起纳入控制面视图，才是治理大模型推理集群的正解。

---

## 附录：实验环境、源码基线与一键复现

- **硬件与工具链**：Intel Xeon Platinum 8163（48C/96T），Linux 4.19 x86\_64，Go 1.26.2（零第三方依赖）。
- **源码基线**（[`LiShuMing/xlab`](https://github.com/LiShuMing/xlab)，commit `14f88a5` / `3c52e7b`）：
  - MVCC Store：`labs/k8s-lab/internal/store/store.go`
  - 去重与指数退避队列：`labs/k8s-lab/internal/workqueue/queue.go`、`ratelimiter.go`
  - ReplicaSet 控制器与 Expectations：`labs/k8s-lab/internal/controller/replicaset.go`
  - 指标导出与 LLM 路由：`labs/k8s-lab/internal/metrics/metrics.go`、`labs/k8s-lab/internal/routing/routing.go`
  - 完整数据记录：`labs/k8s-lab/RESULTS.md`
- **复现命令**：

```bash
# 1. 全量竞态检测与覆盖率验收（11 个包，重复 3 轮）
cd labs/k8s-lab && go test -race -cover -count=3 ./...

# 2. 运行控制面原语 Go Micro-Benchmarks（查看 0 allocs/op）
cd labs/k8s-lab && go test -bench=. -benchmem ./internal/store ./internal/workqueue

# 3. 端到端 ReplicaSet 收敛 + LLM 路由基准并导出 bench-report-v1.1 JSON
python3 tools/lab.py bench k8s-lab
```
