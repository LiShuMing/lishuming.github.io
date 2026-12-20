---
title: "从零手写迷你 Kubernetes 控制面：MVCC Watch、零分配 Workqueue、期望门控与 LLM 集群路由实测"
slug: "mini-k8s-control-plane-and-llm-routing"
date: 2026-12-20T11:30:00+08:00
lastmod: 2026-12-20T14:05:00+08:00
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

如果要你实现一个“维持 60 个 Pod 始终存活”的集群控制器，最直觉的写法几乎一定是同步 RPC 链：用户调用 `Scale(60)` → 控制器直接发 60 次 `CreatePod` 给调度器 → 调度器发给对应节点拉起容器 → 全部成功再返回 200。

这套同步命令式设计在演示环境里很清爽，但放到真实分布式集群中，第一次节点抖动就会把它撕碎：假如创建到第 37 个 Pod 时控制器进程重启了、或者第 19 个节点网络超时，系统到底已经建了多少个 Pod？重试会不会多建出一倍的幽灵副本？两个运维同时修改副本数，谁覆盖谁？如果把重试逻辑改成“订阅消息队列事件，收到一条 Pod 删除事件就补建一个”，只要网络丢过一条事件或重放了一次旧消息，实际副本数就会永久漂移。

Kubernetes 控制面用一套极其克制的架构彻底绕开了这些状态同步泥潭：**把所有组件彻底解耦到一张带单调版本号的中心状态表（APIServer + MVCC Store）两侧，事件只充当“门铃”，每个控制器永远按当前世界的真实快照做幂等纠偏（Level-Triggered Reconciliation）**。为了把纸面原理里的并发边界和性能账算清楚，我们在 [`xlab/labs/k8s-lab`](https://github.com/LiShuMing/xlab/tree/main/labs/k8s-lab) 用纯 Go 标准库（零第三方依赖，全部 10 个内部包语句覆盖率 `80.5%–98.0%`，`go test -race -count=3` 全绿）从零实现了一套完整的迷你控制面，并把这套抽象延伸到了多实例大模型推理的集群路由仿真。

![迷你 Kubernetes 控制面全链路状态所有权与水平触发纠偏闭环](/images/diagrams/sys-k8s-control-plane-reconcile-loop.svg)

---

## 一、MVCC Store 与 Watch：为什么“唯一真源”比组件间 RPC 更抗抖动

一切声明式调度的前提，是所有组件对“此刻世界是什么状态”有唯一共识。在 `internal/store/store.go` 中，我们用不到 500 行 Go 代码还原了 etcd 暴露给 Kubernetes 控制器的三条核心语义契约：

1. **单调递增的全局修订号（`revision`）与乐观并发控制**：存储初始化时 `revision` 从 `1` 起步（刻意避开零值歧义），每一次 `Create` / `Update` / `Delete` 都会在写锁保护下递增全局 `revision`，并把最新版本号盖在对象的 `resourceVersion` 上。调用方执行 `Update` 时必须携带读回来的旧 `resourceVersion`；若期间已有其他写者改动过该对象，`Store` 直接返回 `ErrConflict`，强制调用方重新读取最新快照再算一次 diff，而不是默默覆盖别人的修改。
2. **Spec 与 Status 双写路径隔离**：在 `internal/apiserver` 中，用户只写 `Spec`（期望副本数），控制器只通过独立的 `Status` 子资源更新观察态计数（`Replicas` / `ReadyReplicas`），创建和删除子对象（Pod）则走独立资源接口。三类写路径各守边界，避免控制器回写状态时撞翻用户的扩缩容提交。
3. **两阶段 Watch 投递与慢消费断链自保**：如果写锁持有期间直接往每个订阅者的 channel 发送事件，一个卡死的慢消费者就会锁死整个控制面的写入。`store.go` 把投递拆成两段——`commit()` 在锁内仅把事件按严格修订号顺序追加到每个 `watcher.pending` 切片中，再由每订阅者独立的 `pump` 协程异步排入 `ch`。同时维护一个 `4096` 容量的环回事件日志支持从指定 `resourceVersion` 续传；一旦某个慢消费者的 `pending` 积压超过 `maxPending = 1024`，服务端直接强行关闭该 Watch 流，逼迫下游 Informer 触发一次全量 `Relist` 追平，用单点重同步换取控制面整体的内存与延迟安全。

在单机实测中，带 MVCC 校验与 DeepCopy 隔离的 `store_put_get_update` 仅需 **`989.8 ns/op`**（`go test -bench`，6 次分配 / 1,047 B；独立端到端压测为 `1,214.5 ns/op`），而扫描 256 个对象的 `store_list_256` 需要 `96.5 µs`（258 次分配 / 75.3 KiB）。两者相差近两个数量级，这恰恰解释了为什么真实 Kubernetes 绝对禁止控制器频繁轮询 `List`，而必须通过 **Informer 本地缓存 + Watch 增量流**把读放大压为零。

---

## 二、零分配 Workqueue 与指数退避：把风暴压平，把并发锁死在单对象粒度

拿到 Watch 事件流之后，新手写控制器最容易犯的第二个错误，是在 Informer 的回调函数里直接调用 `CreatePod` 或起 goroutine 并发处理事件。这会瞬间引爆两个问题：突发批量变更会把 APIServer 打挂，而且同一 ReplicaSet 的两个相邻事件会被两个 Worker 并发处理，导致控制器内部不得不塞满细粒度锁。

`internal/workqueue/queue.go` 严格复刻了 `client-go` 的双集合状态机（`dirty` + `processing`）外加环形切片缓冲区（`queue []string`），只靠不到 180 行代码同时守住了三条并发不变量：

- **突发去重**：事件回调只往队列里投递对象的 `namespace/name` 键（而不是事件载荷本身）。只要该键已在 `dirty` 集合里，连续涌入 64 次重复事件都会直接合并为 1 次待处理记录。
- **单对象串行隔离**：`Get()` 取出一个键时，把它从 `dirty` 移入 `processing`。如果 Worker 正在 reconcile 该对象期间又来了新事件，`Add()` 只把它标回 `dirty` 而**不放入可执行队列**；直到 Worker 调用 `Done(key)` 时，队列发现它仍在 `dirty` 中，才将其重新入队一次。这意味着即使控制器开了多个并发 Worker，**同一个对象在任意时刻至多只有一个 Worker 在处理**。
- **零堆分配热路径**：`queue.go` 的环形缓冲区弹出元素后立刻清零槽位（防底层数组长期滞留字符串指针阻碍 GC），且在容量不超过 64 时复用切片不反复释放。在 `go test -bench=. -benchmem` 实测下，完整的 `Add → Get → Done` 周期耗时 **`217.2 ns/op`、`0 allocs/op`、`0 B/op`**；把 64 次突发入队去重折叠成 16 个唯一键也仅需 `6,248 ns`、依然保持 **`0 allocs/op`**。

为了防止某个规格非法的“毒丸对象”每次失败就立刻重试、把 Worker 池打满饿死健康对象，我们在 `internal/workqueue/ratelimiter.go` 之上叠加了 `RateLimitingQueue`：用 `ExponentialFailureRateLimiter`（默认 `5 ms` 起步、指数翻倍、上限 `1 s`）为每个失败键单独计次，成功后立刻 `Forget(key)` 清零；底层用一个受 `waitMu` 保护的**最小堆（`container/heap`）+ 单条惰性启动的后台 `waitingLoop` 协程**统一托管所有延迟重试键（绝不为每个延迟项开一条 `time.AfterFunc` 协程），并在同一键收到更早的到期时间时原地 `heap.Fix` 提前唤醒。

在用 `go test -race -count=3 ./...` 锤炼这套队列与 Informer 时，我们还揪出并修复了两处典型的并发测试竞态（commit `14f88a5`）：
1. **`TestRelistOnWatchBreak` 的 List→Watch 窗口竞态**：`Informer.WaitForSync()` 在初始 `List` 填充完缓存后即返回，但此时后台协程尚未建立第一条 `Watch` 连接；测试若紧接着调用 `breakLatestWatch()`，就会打在空气上。补齐“等待 Watch 注册就绪”同步点后，断链重连验证彻底稳定。
2. **`TestAddWhileProcessingRequeuesOnce` 的协程泄漏抢消费竞态**：旧版 `getWithTimeout` 另起协程阻塞在 `q.Get()` 上验证阻塞行为，超时返回后并未回收该协程；紧接着主协程调用 `q.Done("a")` 触发重入队时，那条滞留协程先一步把 `"a"` 抢走，导致断言 `q.Len() == 1` 偶发失败。改为让同一条阻塞协程直接承接 `Done()` 唤醒后的唯一一次交付，既消除了泄漏又精确验证了“处理中重复 Add 仅重入队一次”的语义。

---

## 三、Expectations 门控：消灭水平触发控制器最隐蔽的“扩容雪崩”

哪怕有了 MVCC、Informer 和去重 Workqueue，手写 `ReplicaSetController` 还是会撞上一个最隐蔽的真实 Bug。

想象 `replicas = 20` 刚被提交。第一轮 Reconcile 读取本地 Informer 缓存，看到当前归属 Pod 数为 `0`，于是向 APIServer 连续发出了 20 个 `CreatePod` 请求并返回。注意此刻的时序差：这 20 个 Pod 已经写进服务端 `Store`，但对应的 20 条 Pod `Add` Watch 事件还在路上，尚未全部抵达控制器本地的 `podCache`！假如就在这几十微秒的滞后窗口里，第 1 个 Pod 的 `Add` 事件先到了并再次触发了 ReplicaSet 入队，第二轮 Reconcile 查本地缓存只看到 `1` 个 Pod，就会误以为还差 `19` 个，立刻再多创建 `19` 个 Pod——瞬间酿成 **超发雪崩（Over-Provisioning Storm）**。

真实 Kubernetes 的解法是 `ControllerExpectations`，我们在 `internal/controller/replicaset.go` 里精确还原了这套门控：
- 控制器在批量发出 `N` 个 `CreatePod`（或 `DeletePod`）**之前**，先调用 `exp.expectCreations(rsKey, N)` 记账“在途创建还剩 `N` 个”；
- 每当 Pod Informer 的 `AddFunc` 收到一个归属该 ReplicaSet 的 Pod 事件，就调用 `exp.creationObserved(rsKey)` 把在途计数减 `1`；
- 只要 `exp.satisfied(rsKey)` 仍为假（意味着本地缓存尚未追平自己刚发出的写操作），Reconcile 直接跳过本次扩缩容计算（仅同步状态并等待后续事件），直到所有在途变更都被缓存观测完毕，才允许做下一轮 `desired - observed` 差值计算。

加上 `internal/metrics`（纯 Go 标准库实现的 Counter / Gauge / Histogram + Prometheus `/metrics` + `/debug/vars` + `/debug/pprof/` + `bench-report-v1.1` 导出）后，我们在同一台 48 核 Xeon 上压测了全链路闭环（APIServer → Store → Informer → RateLimitingQueue → ReplicaSetController → Scheduler → Kubelet，2 Workers，零模拟启动延迟）：

![迷你 Kubernetes 控制面原语延迟、ReplicaSet 闭环收敛与 LLM 集群路由尾延迟实测](/images/diagrams/sys-k8s-control-plane-and-routing-bench.svg)

| 端到端场景 | 收敛总耗时 (ms) | 等效吞吐 (pods/s) | Reconcile 次数 | Expectations 拦下超发次数 | P50 / P99 Reconcile (µs) | 乐观锁冲突 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `scale_20_pods`（0 → 20 Pod Ready） | **`2.40`** | `8,334.8` | `29` | **`2`** | `20.2 / 162.1` | `0` |
| `scale_60_pods`（0 → 60 Pod Ready） | **`5.22`** | `11,496.9` | `35` | **`1`** | `59.6 / 1,802.5` | `0` |
| `self_heal_5_pods`（强杀 5/60 Pod 自愈） | **`1.59`** | `3,138.4` | `8` | **`2`** | `61.9 / 1,802.5` | `0` |

留意“Expectations 拦下超发次数”那一列：即便在全内存单机微秒级 Watch 链路下，`scale_20_pods`、`scale_60_pods` 和 `self_heal_5_pods` 三次压测**每次都真实触发了 1–2 次 Expectations 门控拦截**！如果没有这 40 行记账代码，这几毫秒内就会发生明显的 Pod 过量创建再销毁抖动。同时全流程保持了 `0` 次乐观锁冲突，60 个 Pod 从零建到全部就绪仅耗时 `5.22 ms`。

---

## 四、把控制面抽象延伸到多实例 LLM Serving 集群路由

在上一篇[《从 Mini-vLLM 到真实 Qwen3 GRPO 闭环》]({{< relref "2026-12-14-llm-system-serving-rlvr-and-kernel-boundaries.md" >}})中，我们测的是单机单卡上的 Paged KV 与 Continuous Batching；可一旦推理服务扩到多副本 GPU 集群，路由控制面立刻面临一个传统无状态 Web 负载均衡器完全看不见的物理约束：**每个推理副本的显存里都沉淀着昂贵的 KV Prefix Cache，而且长 Prompt 的计算密集型 Prefill 会直接卡死同卡正在进行的 Decode 生成（拉爆 Inter-Token Latency，ITL）**。

在 `labs/k8s-lab/internal/routing/routing.go` 中，我们用同一套确定性离散事件框架（4 个 GPU 实例、400 条泊松到达请求、`seed=42`，混合 70% 共享系统提示词多轮会话 + 18% 长 Prompt Prefill 突发 + 12% 一次性提示词，单卡 Prefill `6,000 tok/s`、基础 Decode ITL `10 ms`、每副本 64 块 4,096 token KV 缓存），对比了四代集群路由策略：

| 路由策略 | Prefix Cache 命中率 | 平均 TTFT (ms) | **P99 TTFT (ms)** | 平均 Decode ITL (ms) | **P99 Decode ITL (ms)** | 副本负载偏斜比 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `round_robin`（盲轮询） | `83.00%` | `59.06` | `566.71` | `12.81` | `55.00` | `1.00` |
| `least_loaded`（最短队列） | `83.00%` | **`47.71`** | `294.50` | `11.48` | `37.08` | `1.41` |
| `prefix_aware`（带 `250ms` 过载守卫） | `84.75%` | `56.96` | `311.41` | `13.41` | `46.59` | `1.31` |
| **`pd_disaggregated`（2P + 2D 分离）** | **`86.00%`** | `65.89` | **`256.36`** | **`10.83`** | **`15.00`** | **`1.10`** |

这组对照把多实例 LLM 路由的两条核心权衡摆得很透彻：
1. **盲目轮询在长 Prompt 突发面前尾延迟全面失控**：`round_robin` 虽然把请求数分得绝对均匀（偏斜比 `1.00`），但一个 2,000-token 的长 Prefill 随机砸中正在吐字的副本后，直接把 P99 TTFT 拖到 `566.71 ms`、P99 Decode ITL 拖到 `55.0 ms`（基础 ITL 的 `5.5×`）。
2. **`prefix_aware` 必须在“缓存粘性”和“热点排队”之间设过载阈值**：带 `MaxSkewMs = 250 ms` 守卫的 `prefix_aware` 将前缀命中率拉升至 `84.75%`，但如果热前缀扎堆涌向同一块温卡，同卡 Decode 依然会被长 Prefill 干扰（P99 ITL `46.59 ms`，反不如不看缓存的 `least_loaded` `37.08 ms`）。
3. **Prefill/Decode 分离（PD Disaggregation）用微小的均值 TTFT 代价换来了尾延迟的决定性胜利**：把 4 张卡拆成 2 张 Prefill + 2 张 Decode（经由 \(\alpha = 1.5\text{ ms},\ \beta = 15\ \mu\text{s/tok}\) 的 RDMA/NVLink 传 KV 块），虽然 KV 传输让平均 TTFT 从 `47.71 ms` 涨到 `65.89 ms`，但因为长 Prefill 突发再也无法阻塞 Decode 池，**P99 Decode ITL 从 `55.0 ms` 断崖砸到 `15.0 ms`（-72.7%）**，P99 TTFT 同步降至全组最低的 **`256.36 ms`**，同时 Prefill 池专心缓存热点前缀把命中率进一步推高到 **`86.0%`**。

---

## 五、单机控制面实验 vs 生产 Kubernetes 集群的边界

把迷你控制面和生产级 Kubernetes / LLM Router（如 vLLM Production Stack、SGLang Router、Gateway API Inference Extension）对齐时，哪些机制已经完全等价，哪些差距属于下一层工程账单，界限非常清晰：

- **机制等价的部分**：MVCC 单调 `resourceVersion` 乐观锁、Informer 本地缓存 + Watch 断链 Relist、`dirty/processing` 双集合单对象串行 Workqueue、最小堆指数退避 `RateLimitingQueue` 以及防缓存滞后超发的 `ControllerExpectations`——这五块在语义和状态转移上与生产 `client-go` / `kube-controller-manager` 同构。
- **生产级必须补齐的边界**：生产 etcd 是跨节点 Raft 共识日志（写延迟从本机 `1.2 µs` 跳升到毫秒级磁盘 `fsync` + 跨机 RTT）；生产 APIServer 需要 Protobuf/JSON 编解码、Webhook 准入、APF（API Priority & Fairness）限流与分片 Watch Cache；而生产 PD 分离推理路由还会受真实 PCIe/RDMA 拥塞、非对称 KV 传输失败重试以及动态 P:D 弹性配比制约。

---

## 六、几条可迁移的系统设计结论

1. **水平触发（Level-Triggered）不是口号，它要求你的每个写动作都天然幂等。** 事件流只负责喊醒 Worker，绝不在回调里直接做业务决策；一旦把判断依据收口回“最新缓存 + 服务端 CAS”，丢事件、重复事件和进程崩溃重启都会自动退化成同一种恢复路径。
2. **异步缓存架构必然存在读后写可见性滞后，必须用显式在途账本封口。** 哪怕全内存单机延迟低至微秒，本机实测仍每次触发 `Expectations` 拦截；凡是在缓存与主存储之间存在异步复制延迟的控制闭环（不论是 K8s 控制器还是湖仓元数据调度器），都需要类似 `Expectations` 或版本栅栏机制防重复下发。
3. **高吞吐控制面的第一原则是保护自身不被慢下游和毒丸任务拖垮。** 服务端给每个 Watch 划定有界积压上限并在超限时果断断链、客户端用单协程最小堆指数退避隔离失败键，这两道防线决定了集群在大规模抖动时是“降级慢一点”还是“雪崩 OOM”。
4. **LLM 集群调度不能沿用无状态 Web 均衡器的指标。** 只要 Prefill 和 Decode 共卡部署，平均延迟看起来很美时 P99 ITL 也可能早已翻车五倍；把 KV 缓存亲和度（Prefix-Aware）与计算/访存阶段解耦（PD 分离）纳入统一控制面视图，才是大模型推理集群治理的必经之路。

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
