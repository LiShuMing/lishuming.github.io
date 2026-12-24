---
title: "Ray：把对象当货币，从任务提交、对象生命周期到扩容预算"
slug: "ray-object-as-currency-source-notes"
date: 2026-11-10T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 分布式系统
tags:
  - Ray
  - 分布式计算
  - Ray Data
  - 调度
  - Object Store
  - GCS
  - 源码分析
description: "基于本地 Ray 源码 d3febe73 与 13 个可复现实验，追踪一次任务提交在哪里停住、对象位置由谁维护、扩容预算与需求的先后关系，再把 Ray Data 放回 Spark、Dask、Daft 与 MPP 引擎的谱系里，说明哪些经验可以迁移、哪些不能。"
toc: true
math: false
---

我最初把 Ray 理解成“带状态管理的分布式函数调用”。按这个直觉，`@ray.remote` 就像一次远程过程调用（Remote Procedure Call, RPC），把参数序列化送出去、再把结果传回来，Actor 不过是把无状态函数换成了带状态的对象。照这么推演，提交八个远程任务就该落进八个进程，调用五次 Actor 方法也该冒出五份状态。

可本地实验的第一批输出，立刻把这个直觉推翻了一半：

```text
tasks（8 次 square 调用）      pid = 158440, 158439, 158440, 158439, ...
actor_calls（5 次 add 调用）   pid = 158578, 158578, 158578, 158578, 158578
```

八个任务只落在两个进程上，Actor 的五次调用全锁在同一个进程里。进程数既不由任务数决定，也不由调用数决定。我原本以为自己在看“远程调用”，实际看到的却是**一次资源租约换来的执行机会**：租约批给了谁，谁就跑；能批出几张，取决于调度账目，而不是我提交了多少次。

顺着这个偏差继续往源码里翻，Ray 越来越不像一套 RPC 框架，反倒像一套以对象为计价单位的资源经济。任务不是“发出去立刻跑”，而是先在本地登记依赖、拿到队列位置，再向节点申请执行租约。对象也不是“返回值的简单包装”，它同时是所有权凭证和位置查询入口。就连集群扩容也不是被动响应负载，而是先划定预算，再在预算里安置需求。

整篇文章绕着一个问题展开：Ray 用什么抽象把分布式执行变成了可以局部推理的东西，这套抽象又在哪些边界上会失效？

接下来我沿着任务提交、对象所有权、扩容预算三条源码链路往下追，每条链路都对应到代码落点和本地实测数据。走完内核之后，再把 Ray Data 放回 Spark、Dask、Daft 与大规模并行处理（Massively Parallel Processing, MPP）引擎的谱系里。最后盘点一下，我从数据库引擎带过来的经验哪些可以直接迁移，哪些必须重学（完整源码基线、机器配置和测量边界统一附在文末）。

![Ray 任务提交四道闸门、对象所有权目录与预算优先扩容](/images/diagrams/sys-ray-submit-and-ownership.svg)

## 链路一：一次 SubmitTask 在哪里停住

第一条链路来自一个具体现象：我往本地集群提交 100 个各耗时 1 秒的任务，把每类租约的在途请求上限压到 1，总耗时停在 25.7 秒。单个任务并没有变慢，慢下来的是派发节奏。要解释它为什么被按住了，得先看清一次提交路上到底设了几道闸门。

从驱动侧进入 [CoreWorker::SubmitTask](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/core_worker.cc#L2056)，一直到本机节点上的调度守护进程 `raylet` 真正收到 `RequestWorkerLease` 请求，整条路径可以切成三段：

```text
A 段  driver 进程内（core_worker.cc）
     SubmitTask
       ├─ 订阅节点变更
       ├─ 校验调度策略
       ├─ 加入 Placement Group 约束
       ├─ BuildCommonTaskSpec      构造规格
       ├─ AddPendingTask           生成 ObjectRef，登记血缘
       └─ io_service_.post         转投事件循环，函数返回

B 段  driver 进程内（normal_task_submitter.cc）
     SubmitTask（提交器版本）
       ├─ ResolveDependencies      ← 主阻塞点
       └─ 回调：标记依赖完成
                ├─ 失败 → 重试或终止
                ├─ 已取消 → 丢弃
                ├─ 构造 SchedulingKey
                ├─ 首次构造 LeaseSpecification
                ├─ 入队
                ├─ 有空闲 worker → 直接复用
                └─ RequestNewWorkerIfNeeded

C 段  driver 进程内（RequestNewWorkerIfNeeded）
     四道闸门
       ├─ ① 该类在途租约已达上限 → 节流，直接返回
       ├─ ② 该类还有空闲 worker   → 不用再要
       ├─ ③ 队列为空               → 清理账目后返回
       ├─ ④ 队列长度 ≤ 在途租约数  → 不用再要
       └─ 通过 → GetBestNodeForLease → RequestWorkerLease（RPC 到 raylet）
```

A 段代码值得逐句看，因为这里**什么调度判断都没做**。[SubmitTask](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/core_worker.cc#L2126) 根本不检查“这个任务此刻能不能跑”，只管构造规格、登记血缘、扔进事件循环就返回。真正的等待卡在 B 段第一行的 [ResolveDependencies](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/task_submission/normal_task_submitter.cc#L38)。

这里就冒出了第一个核心事实：**Ray 的任务提交路径上没有全局调度决策，只有本地账目，加上一次向节点申请租约的 RPC**。驱动进程并不知道集群里还剩多少空闲核，它只盯着“我自己这一类任务还欠几张租约”。全局或节点级的资源视图留在 `raylet` 手里，不在驱动侧。

### 依赖解析为什么是主阻塞点

往里看 [dependency_resolver.cc](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/dependency_resolver.cc#L97) 的三条分支，能看到 Ray 把输入依赖分成了三种走法：

| 依赖形态 | 处理路径 | 是否阻塞 |
| --- | --- | --- |
| 无依赖 | 同步调用回调 | 不阻塞，立即进入后续流程 |
| 普通对象 | 先查本地是否存在，不存在则异步等待 | 阻塞到对象可本地获取 |
| Actor 句柄 | 等待 Actor 注册完成 | 阻塞到 Actor 可用 |

零依赖任务直接走同步回调，这是一条热路径优化，让常见的纯计算任务免去在异步队列里绕一圈的开销。

而普通对象依赖的“先查本地、再异步等”，则直接带来一条很反直觉的性质：**一个任务能不能入队，先看它的输入对象就位没有，而不是看集群里有没有空算力**。这也解开了我之前反复碰到的困惑：任务明明挂在等待状态，`ray.nodes()` 却显示 CPU 闲着一大片。这时候别光盯着资源看，去查它正在等哪个 `ObjectRef`，往往一眼就能定位卡点。

### 队列身份由依赖决定，不是由函数决定

依赖就绪之后，任务要构造 `SchedulingKey` 才能入队。这个键的组成很有意思，它不仅包含调度类和运行时环境哈希，还把该任务未解析依赖的 ID 列表也塞了进去：

```cpp
const SchedulingKey scheduling_key(task_spec.GetSchedulingClass(),
                                  task_spec.GetDependencies(),
                                  task_spec.GetRuntimeEnvHash());
```

这几行代码在 [normal_task_submitter.cc](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/task_submission/normal_task_submitter.cc#L67) 附近。把依赖 ID 编进队列身份后，哪怕调用的是同一个函数、申请一样的 CPU 核数，只要输入对象不同，也会被划进不同的队列，各自单独记账。

这不是无关紧要的实现细节，它直接决定了节流落在谁头上。如果误以为“同一个函数的所有调用共用一份租约额度”，在输入各不相同的负载上就会完全判错。反过来，这样做也有保护作用：某次调用因为输入数据在特定节点上被卡住了，不至于连累同一函数的其他调用一起丢掉调度机会。

### 四道闸门与节流的真实形态

入队之后，真正决定要不要向 `raylet` 伸手要租约的，是 [同一文件](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/core_worker/task_submission/normal_task_submitter.cc#L260) 里的 `RequestNewWorkerIfNeeded` 四道闸门。第一道就是节流：只要这一类在途租约数顶到 `RAY_max_pending_lease_requests_per_scheduling_category`，函数直接返回，不发任何请求，只按每十秒一条的频率打告警日志：

```text
Task submission is being throttled: pending lease requests (1) reached limit (1),
with 1 tasks waiting for lease requests.
This especially affects workloads submitting many tasks of the same type
to a cluster with few nodes but many cores per node.
```

日志里那句 `few nodes but many cores` 点出了维护者担心的场景。单机多核时批租约只要毫秒级，把上限压低几乎没感觉；可一旦跨节点扩容，每申请一台机器都要走一趟真实网络请求，节流的影响才会显出来。

我实测了两组对照。第一组跑 100 个 0.05 秒短任务、上限设为 1：全程只打出一条告警（在途 1、上限 1、积压 1），提交耗时 0.281 秒，总耗时 1.826 秒。第二组换成 100 个 1 秒任务、4 核、上限同样设 1：一共打出三条告警，间隔大约 10 秒，积压依次报 `1`、`59`、`19`，总耗时 25.7 秒，和“4 核每秒消化 4 个任务”的理论值差不多。

这里我自己还踩过一个小坑。看到积压依次报 `1`、`59`、`19`，我起初误把第三条的 `19` 当成收尾峰值，拿去反推队列行为，怎么算都对不上。后来翻限频宏 `RAY_LOG_EVERY_MS` 才明白，它靠函数内静态时间戳采样，首条必打，之后隔十秒再打一条，真正的峰值可能落在两条采样之间根本没打出来。改用总耗时反推，账才重新对平。

### 判断：调度是分散决策的

把 A、B、C 三段拼起来，Ray 调度的底色就很清楚了：它是**分散决策**的。每个驱动各记各的租约欠账，每个 `raylet` 只对自己手头那点资源决定批还是不批，集群里没有哪个进程掌握全局最优解。

这种取舍一正一反。好处是扩展性和异构兼容性都很顺手：没有中心调度器，加节点不需要到处同步拓扑；短任务、长驻 Actor、流式任务可以各记各的账，互不打架。

坏处则是放弃了全局优化。假设集群有 10 台机器、驱动扔了三种任务进去，Ray 不会像 MPP 引擎那样先排一个全局阶段图去压低数据搬运，只会老老实实一张张要租约。如果数据局部性很要紧，只能由调用方自己挂上亲和性策略（比如 `NodeAffinitySchedulingStrategy`），把优化的担子扛回来。

对照 Spark、Trino 这类阶段式 MPP 批处理引擎，差别就落在调度粒度上。MPP 引擎按阶段（stage）调度，协调者手握全局视图，能按分区定并行度、按代价排连接顺序；Ray 的调度单位则是单次租约，视图天然是局部的。这个底层差异，直接决定了后面 Ray Data 呈现出的所有特点。

## 链路二：对象在哪里，谁说了算

顺着任务继续往下看，任务之间靠对象传数据。如果拿分布式存储的直觉去猜，对象应该像数据块一样有多副本、有中心元数据服务、有专门的路由层。Ray 恰好有基于 Plasma 的节点级共享内存对象存储（Object Store），还提供了位置查询接口 `get_object_locations`，乍看很像那么回事。

为了验这个直觉，我设计了 13 号实验：在 worker 节点上造一个 8 MB 对象，先不消费，再一步步观察它的去向：

| 阶段 | 动作 | `node_ids` | 副本数 | 关键观测 |
| --- | --- | --- | --- | --- |
| 1 | 在 worker 上产生，不消费 | 只有 worker | 1 | 位置就在生产者节点 |
| 2 | 同节点 3 个并发任务消费同一对象 | 只有 worker | 1 | 消费进程只有 2 个，进程复用不改变副本数 |
| 3 | 驱动（在 head 上）取值 | head + worker | 2 | head 的 Plasma 从 7 MiB 涨到 15 MiB，增量 8 MiB |
| 4 | 删除引用并触发回收 | 无 | 0 | head 的 Plasma 从 15 MiB 回落到 0 MiB |

四行结果把三个机制钉得很牢：默认只有单副本，副本粒度是节点而不是任务，复制只在消费方来拉取时才发生。

第三行和第四行最有意思。驱动并没有“发指令要求复制一份”，它只是去取值，取值本身触发了跨节点拉取。删掉引用之后也不是打个“待删除”标记放着，引用计数一归零，各节点就直接把内存清了。

### 位置信息不来自全局控制存储

追到这里，我顺手纠正了一个自己最容易踩中的误解。不少二手文章会说“对象的位置元数据存在 GCS 里”，但源码里并不是这样。

打开 [ownership_object_directory.cc](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/object_manager/ownership_object_directory.cc#L381)，真正负责发布 `WORKER_OBJECT_LOCATIONS_CHANNEL` 的，是**对象所有者（owner）进程自己的本地对象目录**，而不是全局控制存储（Global Control Store, GCS）。GCS 管的是 Actor、Job、节点信息、worker 增量、节点地址和存活状态这些控制面通道。

这个分工细想很合理。对象是谁建的，所有权就归谁，位置信息自然跟着 owner 走。GCS 只需要守住“谁是谁、谁还活着”。要是反过来让所有对象的位置读写都往 GCS 挤，GCS 马上会被数据流量打成瓶颈，背离它作为控制面的角色。

看看 GCS 自己的线程划分，也能印证这个判断。GCS 是单进程、单实例、多线程的，内部按职责拆了 8 个独立事件循环（见 [gcs_server_io_context_policy.h](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/gcs/gcs_server_io_context_policy.h#L80)）。这 8 个循环分别管 `task`、`pubsub`、可观测性 `pubsub`、`ray_syncer`、`ray_event`、`internal_kv`、`node_manager` 和资源负载拉取。但其中只有 4 个参与健康检查，`task_io_context` 被显式摘了出来，注释写得非常直白：

```text
task_io_context only runs GcsTaskManager, which ingests and serves
task-state events (observability) and drops events under load by design.
It is not on the GCS control plane, so a backlog here
(e.g. under a task-event flood) must not flip the server to NOT_SERVING.
```

这是一条很务实的工程设计：**可观测性流量绝不能拖垮控制面的可用性**。短任务一多，任务状态事件涌过来是常有的事。如果让事件积压把就绪探针打挂，KubeRay 就会去重启一个其实活得好好的 GCS，反而把小抖动放大成集群故障。直接把它从健康检查里摘出去，比拼命扩容省心得多。

另外，GCS 的存储后端也有个必须盯紧的默认值。[gcs_server.h](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/src/ray/gcs/gcs_server.h#L130) 里的 `StorageType` 分四档：未知、纯内存、Redis 持久、RocksDB 持久，默认选的是纯内存。意思是只要没显式配持久后端，GCS 一重启，控制面元数据就全没了。这划清了 Ray 默认的容错边界：它能扛住 worker 挂掉，但默认扛不住控制面重启。

### 所有权、引用计数与失效路径

把上面的点连成一条因果链，对象的生老病死一目了然：

```text
worker A 创建对象 obj
  → A 成为 obj 的 owner，持有唯一权威的引用计数
  → A 的本地点对点目录向订阅者广播"obj 在哪里"
  → B 取值：B 向 owner 查询位置，然后从 A 拉一份副本（+1 份）
  → 所有持有者释放引用
  → owner 侧计数归零 → 通知各节点删除 → 数据消失
```

顺着这条链看过去，不同位置挂掉，后果差得很远：

| 失效点 | 后果 | 可恢复性 |
| --- | --- | --- |
| 消费方死掉 | 副本减少 | 可从 owner 重新拉取 |
| 非 owner 节点死掉 | 该节点副本消失 | 可从 owner 重新拉取，代价是重传 |
| owner 死掉且对象仍有引用 | 所有权丢失 | 无 Task 可重算时数据不可恢复 |

第三行正是 Ray 和 Spark 走上两条路的分叉口。Spark 的分区丢失能靠血缘重算，因为分区是从数据源确定性推导出来的。可 Ray 的对象背后常常挂着副作用，比如一个常驻模型 Actor 算出的中间状态，或者正在迭代的参数快照。这类对象根本没有确定性公式可以重放，owner 进程一死，数据就真没了。

所以别把 Ray 当成分布式存储系统来用。它虽然带着 Plasma 共享内存组件，但语义是**带所有权的内存缓存**，不是持久化多副本存储。把关键状态放进去却不做检查点，等于把自己暴露在不可恢复的故障上。05 号实验做了一组很直观的小对照：普通任务进程被杀后自动重试，PID 从 109208 换成 109209，结果照样返回。Actor 则靠持久化恢复，已经提交过（committed）的值 5 找回来了，还没提交的 7 永远丢了。

### 顺带纠正两个 API 层面的误解

做 13 号实验时，我还顺带踩了两个接口层面的小坑。

第一个是 `get_object_locations` 返回字典的键类型。它用的是 `ObjectRef` 对象本身，既不是 `ref.binary()` 也不是十六进制字符串。键传错了只会干巴巴地抛个 `KeyError`，并不会提醒你是类型不对。

第二个是观测对象释放的手段。在 Ray 3.0.0.dev0 里，`ray.internal.free` 和 `ray._private.internal_api.free` 都已经移除了，用户没法手动释放对象。13 号实验只能靠“删掉引用、触发回收，再对比 Plasma 内存前后差值”来间接确认。这也说明了一个现实限制：对象一旦释放就没有句柄了，位置查询和内存追踪都失去了锚点。排查内存泄漏时，必须在引用释放之前就把观测点埋好。

## 链路三：扩容预算先于扩容需求

看完了任务派发和对象生命周期，你会发现 Ray 运行时处处都在做局部决策。可集群总得有个地方算清楚“到底要开几台机器、配什么规格”，这份活落在了自动扩缩容器（autoscaler）头上。第一版 autoscaler 是偏脚本式的，第二版则重构成了一个纯函数式的需求规划器，核心代码在 [scheduler.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/autoscaler/v2/scheduler.py#L1181)。

它的每次规划就是调用一次 `schedule()`，严格按固定次序走完八个阶段：

```text
 1. _terminate_outdated_nodes        清理过时节点
 2. _enforce_min_workers_per_type    每类型最小节点数
 3. _enforce_max_workers_per_type    每类型最大节点数
 4. _enforce_max_workers_global      全局最大节点数
 5. _enforce_resource_constraints    集群资源形状约束
 6. _sched_gang_resource_requests    成组需求（要么全给，要么全不给）
 7. _sched_resource_requests         普通需求（任务与 Actor）
 8. _enforce_idle_termination        回收空闲节点
 → 返回 to_launch / to_terminate / to_ippr / infeasible_*
```

这八步的先后顺序不是随便写的，背后藏着三条硬不变量。

**第一，预算先于需求。** 最小和最大节点数、资源形状约束全排在普通需求前面。当业务需求和集群预算打架时，让步的是需求，它会直接被记进 `infeasible_resource_requests`，约束纹丝不动。立场非常明确：集群形状是前置条件，不是被需求推着走的副产物。

**第二，阶段顺序之间有隐式依赖，不能乱换。** 计算每类节点的剩余可用名额时，代码拿“该类最大节点数减去现有实例数”，却**不过滤那些已经标为终止的实例**。因此第 3 阶段必须死死卡在第 5 阶段前面，否则算出来的可用容量会变成负数，直接把后续逻辑带崩。代码里并没有断言来守这条规矩，全靠顺序和注释维持契约。

**第三，成组需求先于普通需求。** 像分布式训练里必须一起拉起来的一整组进程（gang 需求），要么整批给齐，要么一个不给。把它摆在普通需求前面，才不会被零散小任务把大块容量切碎。

### 容量为什么可以“提前兑现”

顺着规划器继续往下翻 `SchedulingNode` 的构造逻辑，会碰见一件很有意思的反直觉处理：同样叫“可用资源”，具体算什么数要看节点处在哪一阶段：

| 节点状态 | 容量来源 | 语义 |
| --- | --- | --- |
| 已进入 RAY_RUNNING | GCS 上报的真实剩余资源 | 实际可放置 |
| REQUESTED / ALLOCATED / RAY_INSTALLING | 节点配置里的全量规格 | 尚未就绪但被提前兑现 |

机器刚发出去申请、连系统都还没装完，规划器就直接按配置文件把它的全量规格算进可用容量里（见 [scheduler.py 的 `from_node_config`](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/autoscaler/v2/scheduler.py#L537) 和 `is_ray_running_reachable`）。这么做的道理很朴素：防止重复下单。如果只认已经跑起来的真实资源，在“机器已申请但还没就绪”的几分钟窗口里，规划器每轮都会替同一批需求再申请一批新机器，最后酿成雪崩式超配。

不过提前记账也有代价：规划输出只能当成“当前可执行性的下界”，不是最终集群状态的精确预报。你在扩容爬坡时如果反复打印 `to_launch`，会发现它一轮比一轮小，而不是稳在某个数上，原因就是上一轮刚下单、还没就绪的容量已经被提前扣掉了。

同一段代码里还有一处藏得很深的账本隔离。每个节点其实并行记着两份可用资源账：

```python
self.available_resources_for_sched = {
    ResourceRequestSource.PENDING_DEMAND: dict(available_resources),   # 真实剩余
    ResourceRequestSource.CLUSTER_RESOURCE_CONSTRAINT: dict(total_resources),  # 全量
}
```

试算集群形状约束时看后者，安置普通需求时看前者。这样一来，“试算集群形状”就不会把真实任务的剩余额度给占掉。这条约束文档里没提，只有读两份账本初始化的时候才看得出用意。

### 三段式放置与装箱偏好

落到单个需求的放置上，`_try_schedule` 按严格的三个台阶往下试：先往已有节点的空余容量里塞；塞不下再看看能不能给支持原地扩容的节点做 IPPR（原地 Pod 资源扩容）；前两步都不行，最后才申请新节点。

挑已有节点时，打分函数 `_compute_score` 返回一个五元组：标签匹配优先级、GPU 节点是否匹配、参与调度的资源类型数、各资源类型利用率的最小值，以及平均值。算利用率时，代码对每种资源累加的是 `total × util³`。这个三次方是刻意挑的：把节点利用率从 50% 推到 90% 挣到的分，远大于从 10% 推到 50%。

结果就很明显了，规划器天生偏向装箱（binpack）而不是打散（spread），任务会被主动往少数几台机器上挤。所以看到集群里出现“几台跑满、几台闲着”的形态，先别急着当成调度故障，这正是打分函数想要的结果。它对批处理很友好，因为空出来的机器可以整台回收；可换成延迟敏感的在线服务，热点集中反而容易互相拖累。

### 实验 06 把“预算优先”量化为四行

06 号实验直接调规划器函数，只在内存里构造虚拟节点，不碰任何云主机接口。四组测试把“预算优先”的规则跑得很透：

| 场景 | 结果 | 说明 |
| --- | --- | --- |
| 三个各需 1 台的需求 | 申请 3 台，无不可行 | 需求都能满足时按需下单 |
| 需求落在已有节点容量内 | 申请 0 台，无不可行 | 先填已有节点 |
| 每类型上限 2、需求要 3 台 | 申请 2 台，1 个不可行 | 上限优先，需求被截断并记账 |
| 单请求要 2 GPU、节点只有 1 GPU | 申请 0 台，1 个不可行 | 结构性不可行，不浪费申请 |

第四行尤其值得留意。规划器一眼认出“单个请求要 2 张卡，但配置里最大的单节点只有 1 张卡”，当场判成不可行，免得傻傻开出一堆单卡节点让任务永远卡着。这种判断必须卡在规格层，不能推给运行时，因为运行时只看得到“眼前资源不够”，只会一直傻等。

这组实验还顺手验了九态节点状态机（`QUEUED → REQUESTED → ALLOCATED → RAY_RUNNING → RAY_STOP_REQUESTED → RAY_STOPPING → RAY_STOPPED → TERMINATING → TERMINATED`），确认它会拦截非法的状态跳转。规划器只管“规划上能不能满足”，容量真正落地要靠状态机一格一格往前推。这也是为什么返回结果里 `to_launch` 只装待启动项，而 `to_ippr` 和 `to_terminate` 是另外两条独立输出。

最后提个排查时容易中招的陷阱：`infeasible_resource_requests` 把三种根因截然相反的失败全混进了同一个列表。结构性不可行（单请求超过单机上限）、策略性受限（撞上最大节点数天花板）和外部受限（云商配额见底）全躺在一处。线上看到这个列表非空，一定要翻日志核对具体原因，免得把云配额不足误诊成业务需求写错了。

## Ray Data：把 MPP 引擎的能力做成库，代价是什么

走完任务提交、对象所有权和扩容预算三条底层链路，现在可以回答一个更贴近日常工程的问题：拿 Ray Data 写批处理，和用熟悉的 MPP 引擎写，差别究竟在哪？

先摆结论：**Ray Data 里没有“阶段（stage）”这个调度单元**。传统 MPP 引擎里，一个阶段边界同时锁死了三件事——并行度边界、故障重算边界和资源分配边界。Ray Data 只有算子，而且算子融合规则会把这三条边界拆开，让它们各自听命于不同的机制。

### 计划分四段，但物理计划不做代价搜索

调用 `explain_plan` 能看到四段输出：逻辑计划、逻辑优化、物理计划、物理优化。听起来像极了数据库优化器，可一翻 [planner.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/planner/planner.py#L253-L273)，逻辑到物理的转换其实就是一张写死的类型路由表：

```python
_DEFAULT_PLAN_FNS = {
    Read: plan_read_op,
    Filter: plan_filter_op,
    AbstractUDFMap: plan_udf_map_op,
    AbstractAllToAll: plan_all_to_all_op,
    Join: plan_join_op,
    Limit: plan_limit_op,
    ...
}
```

路由表的意思非常直白：**只要逻辑算子的类型定了，物理算子就跟着定了，不看数据规模，也不做代价搜索**。这里没有连接顺序枚举，没有物理实现选型，也没有基于表统计信息的决策。默认 shuffle 走哈希路径，所以 `groupby().agg()` 直接落到 `HashAggregateOperator`，根本不经过 sort-based 的 pull/push 调度器。

这也解释了为什么 Ray Data 的执行计划看着特别“稳”：同样一串 Python API，换大表换小表翻译出来的物理算子几乎一模一样，因为决定它的只有类型。

### 融合把三个边界解耦了

计划生成之后，物理优化里的算子融合会改写算子树的形状。09 号实验里，`read → filter → map` 三步直接被捏成了一个物理算子：

```text
TaskPoolMapOperator[ReadRange->Filter(<lambda>)->Map(<lambda>)]
```

同一组实验也验证了 `repartition` 是一道硬边界，只要往中间插一个重分区，融合当场断成两个算子。这在 MPP 引擎里感受完全不同：MPP 的算子融合发生在阶段内部，重分区只是阶段之间的天然界线，不会反过来把调度单位的概念打散。

融合省出来的两块收益，09 号实验里也量出了具体数字：

| 观测 | 融合后 | 对照 |
| --- | --- | --- |
| 物理算子树中的算子数 | 1 | 3（加 repartition 后断开） |
| 下游 task 数随分区数变化 | 8 个输入块 → 下游 2 或 4 个 task | 上游 task 数保持 8 |
| 流水线时间区间重叠 | 6 对算子区间相交 | 串行下界 1.6 秒，实际 1.214 秒 |

看第三行数字时得留个心眼。实际耗时 1.214 秒低于 1.6 秒的串行下界，只能说明单机上两个算子确实在重叠并发，不能直接拿去外推跨节点也能线性加速。

### 融合的边界是数据契约，不是性能模型

既然融合能省开销，那什么时候会被拒绝？翻开 [operator_fusion.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/logical/rules/operator_fusion.py#L838-L856)，判据只有短短几行：

```python
if (
    upstream_op.can_modify_num_rows
    and not isinstance(upstream_op, MapBatches)
) and downstream_op.min_rows_per_bundled_input is not None:
    logger.debug(... "Skipping fusion")
    return False
```

它盯的是**行数契约**：上游会不会增删行数，以及下游有没有“每批至少要多少行”的硬要求。如果上游过滤掉一半行，而下游指望着每批拿满固定行数，硬融在一起就会把下游的批次假设撞碎，所以直接跳过融合。代码注释里还顺手给 `MapBatches` 开了一道豁免口子，理由很现实：历史版本里它一直被融合，放开豁免是为了不把老用户跑出回归。

我很喜欢这个设计思路：**决定融不融合的尺子是语义正确性，不是玄乎的性能估算**。代码里没有拍脑袋算“融合能省多少微秒”的代价公式，只守一条底线——融合后会不会让下游看到不合契约的批次。

### 我修正过一次关于 task 与 block 的理解

不过正是这条行数契约，让我修正了一个早期的错误直觉。一开始我以为“一个 task 固定处理一个 block”，毕竟早期几个实验里 task 数和 block 数正好严丝合缝。后来发现，那只在 `batch_size=None` 时才成立。

起疑是因为 03 号实验的对账出了岔子：进度条明明写着 16 个 task，可落盘的 Parquet 文件里却数出 32 次 UDF 调用。为了查清楚，我写了个小探针把 `TaskContext.task_idx` 打出来，在一份 1000 行、固定 10 个 block 的数据集上把 `batch_size` 从 `None` 扫到 `3000`：

| batch_size | task 数 | UDF 调用数 | 每 task 消耗的 block 数 |
| --- | --- | --- | --- |
| None | 10 | 10 | 1 |
| 50 | 10 | 20 | 1（内部再切两批） |
| 150 | 5 | 10 | 2（切出 150 + 50） |
| 250 | 4 | 7 | 3（共 300 行） |
| 3000 | 1 | 1 | 10（全部） |

真相就在 [dataset.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/dataset.py#L967-L969) 里。只要 `batch_size` 设成整数，它就会作为 `min_rows_per_bundled_input` 传给执行层。打包队列为了凑足行数，会把多个待处理的 block 捆成一个大 bundle 喂给同一个 task，于是单个 task 的输入签名就成了 `*blocks: Block`。

所以我把原来的理解改成了两句话：**一个 batch 可以跨多个 block，但绝不会跨 task**。切批动作全发生在 task 内部，它看不见别的 task 手里的 block。

更隐蔽的是整数 `batch_size` 带来的第二个连锁反应。它顺手把下游的 `min_rows_per_bundled_input` 填成了非空，于是立刻撞上上一节那条融合判据：`ReadRange → MapBatches` 的融合被打断，实测从 1 个物理算子裂成 2 个，中间白白多出一次把 block 写进对象存储、再读出来的往返。调 `batch_size` 时如果只看 UDF 吃多少行舒服，不顺手看一眼 `explain_plan`，很容易为了局部向量化吃进一笔计划层代价。

### 并行度是算子级的，不是阶段级的

顺着算子拆分的思路继续往下看，并行度同样摆脱了阶段的捆绑。09 号实验里有两组很干脆的对照：

| 场景 | 上游 task | 下游 task |
| --- | --- | --- |
| 8 个输入块、重分区成 2 份 | 8 | 2 |
| 8 个输入块、重分区成 4 份 | 8 | 4 |

上游按自己的输入块数开 8 个并发，下游按重分区数开 2 个或 4 个，两边互不牵制。MPP 引擎里同一阶段的算子绑死在同一个并行度上；Ray Data 放开这种不对称之后，不需要为了迁就并行度硬拆数据，代价则是少了全局负载均衡的统一视图。

09 号实验还顺手测了一个日常写代码常遇到的问题：同一个 `map_batches` 里的 UDF，写成普通函数还是写成类，底层到底差在哪？

| 写法 | 物理算子 | 进程数 | 单进程最多接的批 | 实例内计数器最大值 |
| --- | --- | --- | --- | --- |
| 函数 | `TaskPoolMapOperator` | 1 | 32 | 1 |
| 类 | `ActorPoolMapOperator` | 2 | 16 | 16 |

写成函数时，哪怕 32 个批全都复用同一个 worker 进程，UDF 每次调用还是重新构造的新对象，计数器永远停在 1。写成类时，类实例绑定在常驻 Actor 上，计数器一路涨到 16，状态真的跨批次活了下来。

这条差别在工程上非常实用。加载大模型、初始化分词器这类启动贵、调用轻的活，必须写成类；纯数据清洗写成函数更省资源，免得常驻进程一直占着坑位。表面上调用的都是 `map_batches`，背后选中的却是有状态执行器和无状态算子两条路。

顺着 Actor 池再多看一眼。实验里给 `ActorPoolStrategy(size=2)` 开了两个 Actor，同样的负载有时分出 `16:16`，有时却跑成 `14:2`。翻 [select_actors](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/execution/operators/actor_pool_map_operator.py#L1020) 的代码能看出门道：调度器从小顶堆里挑当前在途任务最少的 Actor（只看不弹，提交后再更新计数）。单批在途上限设为 1 时，谁先干完就立刻接下一批，很容易形成正反馈。不过这块我没加埋点抓时间线，算是源码级推导，不是直接观测结论。

### 反压是可见的，方向有两个

当上游产数据的速度比下游消费快，或者对象存储的预算见底时，执行器需要把上游按住免得内存撑爆，这就是反压（Backpressure）。04 号实验把反压做成了能直接读出数字的观测：我让快生产者吐出约 64 MiB 中间数据，挂一个慢消费者，同时把对象存储调度预算压到 16 MiB：

| 指标 | 数值 | 含义 |
| --- | --- | --- |
| 端到端反压时长 | 10.74 秒 | 生产被消费拖住的总时间 |
| ReadRange 的提交反压 | 4.48 秒 | 提交任务被预算挡住 |
| MapBatches 的提交反压 | 6.09 秒 | 同上，在执行算子侧 |
| MapBatches 的输出反压 | 1.98 秒 | 输出无处可放 |

指标定义在 [op_runtime_metrics.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/execution/interfaces/op_runtime_metrics.py#L408-L437)。这里把反压切成了两个方向，非常清晰：**提交反压**是“想派发任务，但对象存储没预算了”；**输出反压**是“算完了，但下游塞不下”。只有这两个指标大于零，才算真抓到了反压的实锤；光看到消费者睡了很久，并不足以证明上游被反压拖住了。

### 五条 shuffle 路径与一个不能自愈的问题

批处理绕不开的另一个重头戏是 shuffle。10 号实验把 Ray Data 里五种常见的数据重排写法全跑了一遍，对照物理计划：

| 写法 | 物理算子 | 说明 |
| --- | --- | --- |
| 按 key 重分区 | `HashShuffleOperator` | 直接按哈希分区 |
| `groupby().agg()` | `HashAggregateOperator` | 哈希聚合，不走 sort 调度器 |
| 无 key 重分区 | `AllToAllOperator[Repartition]` | 统一 all-to-all 包装 |
| `sort` | `AllToAllOperator[Sort]` | 同上，无专属算子类 |
| 随机打散 | `AllToAllOperator[ReadRange->RandomShuffle]` | 融合进上游 |

跑完这张表，有两个容易走弯路的事实值得记下来。第一，`Sort`、`RandomShuffle` 和不带 key 的 `Repartition` 其实都没有专属物理算子类，全靠一个 `AllToAllOperator` 套一层转换函数实现，所以在源码里搜 `SortOperator` 什么也搜不到。第二，分区数不等于最终输出块数：8 个输入块重分区成 3 份，产出 3 个块；16 个输入块重分区成 3 份，产出的还是 3 个块。分区数管的是上限，空分区不会硬凑空块。

这组实验还顺手钉死了一个反直觉的负面结论：数据倾斜不会靠加分区自愈。同一份带热键的数据，切 4 个分区和切 8 个分区，最大分区的占比纹丝不动，都是 `0.957`。哈希函数永远把同一个热键送进同一个桶，把并行度翻倍也打不散它。这和 MPP 引擎的脾气一模一样，只是经常有人在排查时下意识以为“加大分区数就能摊平”。

### pull 与 push：driver 侧引用的数量级差异

除了默认的哈希路径，Ray Data 的 sort-based 数据交换还配了两种调度策略。按需拉取（pull-based）是等上游 map 全部写完后，每个 reduce 自己去各个上游取块。推送式（push-based）则是边算边按轮次把中间块合并推向目标节点。两者真正的分水岭，在于**谁来背这一大堆对象引用**。

先看 [pull_based_shuffle_task_scheduler.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/planner/exchange/pull_based_shuffle_task_scheduler.py#L54) 里的估算公式：

```python
caller_memory_usage = (
    input_num_blocks * output_num_blocks * CALLER_MEMORY_USAGE_PER_OBJECT_REF
)
```

公式一眼见底：driver 必须先造出并捏着 `N × R` 个对象引用（N 是输入块数，R 是输出分区数），每个 reduce 任务才找得到自己该去哪几个 map 输出里取数。块数一多，光是 driver 上的引用元数据就能把内存吃紧，所以代码里内置了阈值告警，超线就建议切去 push-based。

换成 push-based 后，流水线改由多轮 map 加 merge 接力完成，merge 任务通过 `NodeAffinitySchedulingStrategy(soft=True)` 尽量贴着目标节点跑。这样一来，driver 侧持有的引用量级降到 `N + N·N' + R`（N' 是每轮 merge 的输出数），默认 merge 因子为 2（见 [push_based_shuffle_task_scheduler.py](https://github.com/ray-project/ray/blob/d3febe7397071c9993aafc1b33a0d5059ea2cc4c/python/ray/data/_internal/planner/exchange/push_based_shuffle_task_scheduler.py#L456)）。

当然，天上不会掉馅饼。pull-based 是一道“全部取完再继续”的全局屏障，push-based 把它拆成多轮局部屏障，换来的是多搬一次数据。这是一笔拿网络带宽换 driver 内存的折中，优势要等 `N × R` 涨上去才显出来，数据量小时切 push 反而会变慢。

说到 shuffle 的搬运量，11 号实验还顺手测出了一个只有动手才会疼的账。一份 48 条记录的多模态数据，拿整张宽表直接进 shuffle，输入体积是 130454 字节；要是提前把无用大列剪掉、只留文本列再 shuffle，体积立马降到 1184 字节，差出 110.2 倍。列裁剪放在 shuffle 前还是 shuffle 后，从来不是锦上添花的小技巧，而是直接差两个数量级的生死线。

### 判断：并行度、故障与资源三个边界被解耦

把 Ray Data 和熟悉的阶段式 MPP 引擎并排摆上台面，差异其实全落在这六行里：

| 阶段 | 阶段式 MPP 引擎 | Ray Data |
| --- | --- | --- |
| 逻辑计划 | SQL 抽象语法树转逻辑算子 | Python API 链，`explain_plan` 第一段 |
| 规则优化 | 谓词下推、列裁剪、常量折叠 | 六条规则：Limit/Projection/Predicate 下推、CombineShuffles、CombineDownloads、PushdownCountFiles |
| 物理计划 | 按代价选连接顺序与算子实现 | 类型路由表，无代价搜索 |
| 物理优化 | 阶段内算子打包进同一实例 | 四条规则，`FuseOperators` 把连续 map 合并成一个 task 函数 |
| 并行度 | 由分区数决定整个阶段 | 算子级，每个算子按自己的块数并行 |
| 故障单位 | 阶段内的任务，可整体重算 | 单个算子任务，融合后重算范围变大 |

这六行里，我最在意的是最后一行。融合把三个算子压成一个物理算子后，一旦这个算子半路失败，三段逻辑就得绑在一起重算。MPP 引擎的阶段边界天然对齐重算边界，算得清代价；Ray Data 的重算边界跟着融合规则动态走，计划表面上更紧凑了，真遇上故障时重算账反而没那么一眼看穿。

## 三个补充证据：资源记账、状态驻留与幂等重放

前面三条链路和 Ray Data 拆解主要盯着调度与执行。实验清单里还剩下三个独立案例，虽然不属于前面任何一条主链，但恰好补上了三个日常特别容易想当然的机制。

### 资源声明是记账，不是隔离

02 号实验只声明了 1 张逻辑 GPU，接着启动三个各申请 `num_gpus=0.5` 的 Actor。如果按“物理隔离”的思路猜，最多只有两个能跑起来，而且该各自占着互不干扰的设备切片。实测结果却很骨感：

| 观察点 | 结果 |
| --- | --- |
| 前两个 Actor 的 `gpu_ids` | 都是 `[0]` |
| 前两个的 `CUDA_VISIBLE_DEVICES` | 都是 `0` |
| 第三个 Actor | 等待，直到有资源释放 |
| 释放后的新 Actor | 拿到 `gpu_ids=[0]`，PID 175102 |

前两行把真相抖了出来：`num_gpus=0.5` 在 Ray 里只是一笔可重叠的记账额度，并不是物理切片。两个 Actor 眼里看到的都是同一张 0 号卡，真跑起 CUDA 内核来会互相抢显存。Ray 只替你守着“总账不超卖”，不管“跑起来以后彼此看不看得见”。

对从数据库引擎转过来的人来说，这个反差格外明显。引擎里的资源池往往是提前切好的硬额度，申多少就稳拿多少；Ray 里的声明只是调度契约，管得了你能不能起步，管不了起步后能不能独占。真需要硬隔离，还是得靠容器或者外部设备隔离机制自己托底。

### Actor 的价值在于数据不动，只交换摘要

弄清了资源只是记账，再来看看什么时候真值得为 Actor 付常驻进程的开销。07 号实验用三个 Actor 各守着三分之一份向量分片跑 KMeans：12000 行、8 维、4 簇、3 分片，2 轮收敛，算出的中心点和标签与单进程串行版完全一致。真正让人眼前一亮的是网络流量账：

| 指标 | 数值 |
| --- | --- |
| 输入数值载荷 | 768000 字节 |
| 每轮汇总的逻辑载荷 | 1656 字节 |
| 比值 | 约 1/464 |

每一轮迭代，三个 Actor 只把极小的“局部和与计数”传回驱动，驱动更新完中心点再广播回去，那 768 KB 原始分片自始至终稳稳留在原进程里没动过窝。这才是 Actor 最正宗的用法：**把数据钉在进程里，让算法迁就数据位置**。无状态任务办不到这点，每次派发都得把参数再传一遍。

实验中三个分片的实例 ID 跨两轮纹丝未动，也再次坐实了 Actor 是进程级状态容器。一轮算完它不会主动退场，比普通任务贵就贵在这份持续占用上。

### 重试能成立，靠的是幂等而不是重试本身

最后看故障路径上的状态一致性。08 号实验专门把“确定性拼接 + 幂等写入”拉进崩溃现场验收：先清洗 64 篇文档（留下 58 篇），切成固定长度 64 的训练样本，一共 53 条、3239 个词元。写分片写到一半时，我故意把干活的 Worker（PID 31800）杀掉，看顶上来的重试进程 31810 能不能把结果补全：

| 校验项 | 结果 |
| --- | --- |
| 重放的分片数 | 4 |
| 与串行参照一致 | 是 |
| 逐词元无重复无遗漏 | 是 |

三项全过，但功劳并不在“重试”这个动作本身。调度器能做的只是把挂掉的任务再跑一遍，结果对不对得靠两条前提撑着：分片规则必须是确定的（同一批输入永远落进同一个分片），而且写入必须是幂等的（把同一分片重写一遍不会多出重复数据）。少了这两条，重试只会忠实地把脏数据再写一遍。

这是从数据库世界带过来最通用的一条铁律：**容错从来不是调度器的天赋，而是算子自身的属性**。数据库引擎里叫可重入或幂等提交，换到 Ray 里改叫任务重试，底子上的要求一字未变。

## 把 Ray 放回系统谱系

前面一直在 Ray 内部拆零件，最后不妨跳出来，把它和几个常被拿来一起讨论的系统放到同一张坐标纸上比一比。

很多人爱把 Ray 和 Spark 硬拉到一起比跑分，其实它们从一开始面向的就不是同一类负载。Spark 的核心前提是“一次提交、一张有向无环图（Directed Acyclic Graph, DAG）、跑完退场”，所以它顺理成章地把调度做成中心化、让 shuffle 落盘、靠血缘重算兜底失败。

Ray 瞄准的却是“长生命周期进程 + 高频细粒度交互”。强化学习一轮训练要反复走几千个短步骤，在线推理服务得常驻模型权重，Actor 要跨调用守着内部状态。这类负载硬塞进 Spark 里极其别扭，不是调参能解决的性能问题，而是抽象形状根本对不上。

| 维度 | Ray | Spark | Dask | Daft | MPP 引擎 | Kubernetes |
| --- | --- | --- | --- | --- | --- | --- |
| 调度单元 | 一次资源租约 | 一个阶段的任务集 | 一个任务图节点 | 一个分区任务 | 一个阶段 | 一个 Pod |
| 并行度决定者 | 每个算子自己的块数 | 分区数 | 图节点与分区 | 分区与执行器容量 | 分区数 | 资源请求 |
| 数据交换 | 对象存储按需拉取 | shuffle 落盘 | 内存与磁盘 | 箭头格式分区 | shuffle 服务 | 不涉及 |
| 故障恢复 | 任务重试、Actor 重启、血缘重算 | 血缘重算 | 任务重试、图重算 | 任务重试 | 阶段重算 | 重建 Pod |
| 资源模型 | 逻辑记账，由 raylet 授予 | 执行器槽位 | 工作进程 | 执行器容量账本 | 配额与队列 | 请求与限制 |
| 全局优化器 | 无 | 有（阶段级） | 无 | 有（分布式计划） | 有（代价模型） | 不适用 |

整张表里最见骨相的一行是“全局优化器”。Ray 没有，不是来不及写，而是架构选择的结果：既然调度权已经下放到各个驱动，集群里就不存在握有全局信息的节点去跑统一代价优化，换来的则是异构负载同场共存和任意长度的交互式执行。

我特意把 Kubernetes 也摆进了最后一列，因为现实部署里经常看到“Daft 把任务派给 Ray Actor，Kubernetes 给 Pod 选宿主机”这种三层套娃，特别容易看混。其实三层各管各的账：Kubernetes 决定 Pod 落哪台物理机，Ray 决定 Actor 落哪个 Ray 节点，Daft 决定数据任务落哪个已有 Actor。把数据任务数调大，并不必然触发新起 Actor 或新开 Pod，这是多层调度里最常被读偏的一层关系。

## 能力转移：哪些经验可以搬，哪些必须重学

我过去一直做数据库引擎，把这一趟源码与实验里真正能迁移的经验盘出来，比死记几十个 API 参数划算得多。

**可以直接搬的：规则优化。** 谓词下推、列裁剪、常量折叠的套路和具体引擎无关。Ray Data 的六条逻辑规则在结构上和 MPP 引擎的规则集同构，只是作用对象从关系代数节点换成了 Python 算子链。11 号实验里提前列裁剪砍掉 110.2 倍 shuffle 体积（从 `130454` 字节压到 `1184` 字节），这个量级和列存数据库里的手感完全一致。

**需要改造的：并行度直觉。** 做惯了引擎，脑子里并行度天然是阶段级的，改一个数整条阶段一起动；换到 Ray Data，每个算子各按各的块数跑。刚转过来第一反应总觉得“上下游并行度不一致是不是浪费了”，其实并不浪费，只是得把脑子里“阶段是个整体”的默认假设卸掉，改用“一串各自独立算子”的视角去看。

**必须重学的：代价模型与全局视图。** 引擎里的习惯是“只要统计信息和代价模型准，优化器自己会选对连接顺序和物理算法”。Ray Data 压根没有代价搜索，只有一张类型路由表。所以在 Ray 上调性能，重心不在指望优化器变聪明，而在把输入数据的形状理顺去配合默认计划：尽早做列裁剪、拿捏好块大小、在恰当的位置手动放重分区。

反过来，Ray 身上也有三处做法值得带回数据库引擎里琢磨。第一是把反压拆成方向明确的一等指标：`task_submission_backpressure_time` 和 `task_output_backpressure_time` 把“没预算派不出去”和“下游收不动”分得一清二楚，而不少引擎监控全揉成了一个模糊的“等待时间”，排障时丢了一半线索。第二是按需拉取替代主动推送：省掉了写端决定“往哪写”的负担，代价由读端的拉取延迟承担。第三是幂等的声明式重算：autoscaler v2 每轮都从全量状态重新规划，不维护脆弱的增量缓存，天然避免了状态漂移，只是节点涨到上千台后要留神单轮重算开销。

最后再顺手记两条写实验时反复提醒自己的直觉修正：
- **别把参数当成孤立旋钮**：`batch_size` 看着只管一批喂多少行，实际上会牵动 task 数量、最小行数契约和算子融合开关，调一个参数得顺着 `explain_plan` 连看三处。
- **别把观测接口当成理所当然**：Ray 3.0 移除了主动 `free` 接口，对象全靠删引用自然回收；想查内存账，必须在引用松手前先把观测点埋进去。

## 实验基线与复核边界

文中的所有源码路径都固定在 `ray-project/ray` 提交 `d3febe73`（2026-09-14）。本地 `raylab` 实验（编号 01–11、13，均在断言通过后落盘 `result.json`）跑在单机环境上：Python 3.11.4、源码树 `Ray 3.0.0.dev0`、限制 4 核 CPU（宿主机 96 核可见）、无 GPU。对象存储默认 256 MiB（13 号双节点实验为单节点 160 MiB），`/dev/shm` 为 64 MiB。

解读文中数据时，需要留意三条物理边界：
- **单机双节点不等于跨机网络**：13 号实验借 `127.0.0.2` 和本机网卡起了两个真实 Ray 节点，只验证对象位置语义，不能拿来外推跨机带宽或远端溢写延迟。另外，10 号小数据实验里 hash shuffle（1.67 秒）慢于无键 all-to-all（0.22 秒），主要花在聚合器 Actor 启动开销上，不代表大表 shuffle 吞吐差距。
- **记账与规划器未覆盖外部基础设施链路**：02 号实验只验了逻辑 GPU 记账排队，没有真实 CUDA 显存争抢；06 号实验只在内存里模拟节点状态，不含云接口配额和镜像拉取；GCS 纯内存故障和大规模集群行为则属于源码级推导。
- **延伸对比**：想继续看 Ray Data 如何与 Daft（Rust + Swordfish/Flotilla）、Spark、StarRocks 在多模态 AI 时代走上不同架构，可以接着读[《从 Ray 到 Daft：AI 多模态数据引擎的架构演进与技术横评》]({{< relref "2026-11-20-ray-to-daft-multimodal-engine-evolution.md" >}})。

## 源码索引

以下行号对应 `ray-project/ray` 提交 `d3febe73`（切到更新的分支后行号可能略有偏移）：

| 主题 | 位置 |
| --- | --- |
| 任务提交入口 | `src/ray/core_worker/core_worker.cc`，`SubmitTask`（L2056） |
| 任务规格构造 | 同上，`BuildCommonTaskSpec`（L1954） |
| 依赖解析与入队 | `src/ray/core_worker/task_submission/normal_task_submitter.cc`（L34 起） |
| 租约四道闸门 | 同上，`RequestNewWorkerIfNeeded`（L260 起） |
| 依赖解析器 | `src/ray/core_worker/dependency_resolver.cc`（L97 起） |
| 对象位置发布 | `src/ray/object_manager/ownership_object_directory.cc`（L381、L443） |
| GCS 存储后端 | `src/ray/gcs/gcs_server.h`，`StorageType`（L130） |
| GCS 事件循环拆分 | `src/ray/gcs/gcs_server_io_context_policy.h`（L80 起） |
| 扩容规划主流程 | `python/ray/autoscaler/v2/scheduler.py`，`schedule`（L1181 起） |
| 节点容量双语义 | 同上，`from_node_config`（L537）、`is_ray_running_reachable`（L531） |
| 放置打分 | 同上，`_compute_score`（L631 起） |
| 逻辑到物理路由 | `python/ray/data/_internal/planner/planner.py`（L253-L273） |
| 融合判据 | `python/ray/data/_internal/logical/rules/operator_fusion.py`（L838-L856） |
| 批大小到最小行数 | `python/ray/data/dataset.py`（L967-L969） |
| Actor 选择 | `python/ray/data/_internal/execution/operators/actor_pool_map_operator.py`（L1020 起） |
| 反压指标定义 | `python/ray/data/_internal/execution/interfaces/op_runtime_metrics.py`（L408-L437） |
| pull shuffle 引用估算 | `python/ray/data/_internal/planner/exchange/pull_based_shuffle_task_scheduler.py`（L54 起） |
| push shuffle 合并因子 | `python/ray/data/_internal/planner/exchange/push_based_shuffle_task_scheduler.py`（L456） |
| raylet 工作进程池 | `src/ray/raylet/worker_pool.h`，`PopWorker`（L217） |
| raylet 调度策略族 | `src/ray/raylet/scheduling/policy/`（hybrid / spread / node-affinity / bundle 等） |

如果时间有限、只打算先翻一处源码，我建议直接读 `RequestNewWorkerIfNeeded` 的那四道闸门。它把 Ray 调度的全部张力收进了短短四十行代码里：想跑快就得多要租约，可账目上限、空闲 worker、队列长度和拓扑各有各的理由拦你。看透这四道闸门为什么少一道都不行，比泛泛翻十个模块更能明白 Ray 为什么长成了今天的样子。
