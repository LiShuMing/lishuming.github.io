---
title: "异步化框架：从 Seastar、stdexec 与 brpc 源码理解调度"
slug: "seastar-stdexec-brpc-async-execution"
date: 2026-08-16T10:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
draft: false
categories:
  - 操作系统与内核
  - 数据库
tags:
  - C++26
  - stdexec
  - Seastar
  - brpc
  - Async
  - Scheduler
  - Reactor
  - Sender Receiver
description: "结合 Seastar、NVIDIA stdexec 与 Apache brpc 源码，从接口、状态机、调度、资源所有权和工程边界理解异步执行，并讨论它们在数据库与高性能服务中的不同选择。"
summary: "stdexec、Seastar 和 brpc 并不是同一层的竞争方案：一个标准化异步组合协议，一个以 shard-per-core 重塑应用，一个用 M:N bthread 容纳同步 RPC 代码。本文从源码解释三者的调度与本质差异。"
toc: true
---

我第一次在大型工程里写全链路异步代码，是在参与构建分析型数据库引擎的阶段。系统底层跑在 Seastar 之上，查询处理顺着 `future/promise` 链一路往下串。后来引入了 C++20 协程（Coroutine），总算把层层嵌套的 `.then(...)` 拉直成了接近顺序写法的 `co_await`。

可代码写顺手之后，心里反而积了一串没想透的疑问。Seastar 的低尾延迟究竟来自 `future`、事件循环，还是每核独占（Thread-per-Core）的数据分片？既然 C++20 已经给了 `co_await`，为什么 C++26 还要费劲引入 `std::execution`（`P2300`）？而在另一套跑在线上的高并发服务里，Apache brpc 允许工程师像写普通同步函数一样发 RPC，吞吐同样很高。这三套方案到底是在解同一道题，还是各自站在不同的系统层面上？

先把所有框架术语放到一边，回到一个数据库存储网关里每天发生上亿次的普通场景。网关收到一条客户端查询，需要并发向 Shard A 和 Shard B 发起两次读取（扇出，Fan-Out），再把两份结果合并返回。整个请求挂着 50 毫秒的超时预算，一旦超时或任一分支报错，就得立刻取消另一路未完成的操作，并安全释放上下文。

用最朴素的“每请求一内核线程（Thread-per-Request）”来写，局部变量稳稳躺在操作系统线程栈上，代码最直观。但并发连接涨到十万级时，光是线程栈内存和内核态上下文切换（Context Switch），就会把机器拖慢。

反过来，退回最原始的 `epoll` 加裸回调，问题会立刻换成另一种形态。每次发请求前，你都得把还没用完的局部变量手工打包进 `std::shared_ptr` 扔到堆上。更麻烦的是取消竞态：50 毫秒定时器先一步触发、准备销毁状态块时，Shard B 的网卡回包可能正好在另一颗 CPU 核上触发回调。为了防止内存释放后被误读（悬垂指针，Use-After-Free），状态块不得不套上原子引用计数和互斥锁。结果多核反复争夺同一块缓存行的修改权（缓存行乒乓，Cache-Line Bouncing），刚省下来的线程切换开销，转眼又赔进了堆分配和锁争用里。

说到底，所有异步框架都在回答同一个物理问题。当一个请求在等网络回包或磁盘 I/O、需要把当前物理核让给别的活干时，**它还没走完的局部变量、回调现场和取消信号，到底归谁持有、放在哪块内存、醒来后又该回到哪颗核上恢复执行？**

Seastar、NVIDIA `stdexec`（`std::execution` 参考实现）与 Apache `brpc`，正是针对这道“挂起态内存归属、跨核恢复放置与取消生命周期”难题给出的三种不同解答：

![C++ 异步三大模型：同一次 RPC 扇出请求的状态归属与调度路径](/images/diagrams/aug-sys-async-three-models.svg)

顺着这张全景图往下拆解源码，就能看清它们各自的发力点与代价边界。

---

## 一、先对齐标尺：异步协议、状态载体与运行时架构

聊异步框架时经常鸡同鸭讲，根源在于“异步”这个词在硬件、内核、语言和分布式系统里被反复借用。拨开包装，异步最小的语义其实只有一件事：把“发起操作”和“观察完成”在时间上拆开。调用方提交请求后不用原地干等，有限的 CPU 可以先去推进其他就绪任务来隐藏延迟，再靠有界队列和背压（Backpressure，即下游忙不过来时向上游传递减速信号）衔接上下游的速度差。

理清这条最小语义后，还有两层常见误解得先分开。

第一层在内核里，**就绪通知和完成通知不是一回事**。`epoll` 属于就绪模型（Readiness），内核只告诉你“现在非阻塞 `read` 不会返回 `EAGAIN`”，真正把字节从内核搬到用户态还得靠 CPU 调一次系统调用。`io_uring` 则通过提交队列（SQ）与完成队列（CQ）表达完成模型（Completion），配合注册缓冲区和轮询能减少系统调用。不过普通用法依然有内核切换，而且 `write()` 返回只代表数据进了页缓存（Page Cache），离真正落盘持久化（`fsync`）还隔着设备缓存。

第二层在语言里，**C++20 协程只管“函数怎么暂停”，不管“在哪跑、怎么组合”**。编译器遇到 `co_await` 时，会自动把局部变量打包进一个堆上或内联的协程帧（Coroutine Frame），再生成一张状态机跳转表。至于标准 `task<T>` 类型、线程池、事件循环、跨设备调度器句柄，以及 `when_all` 和超时取消这类并发组合算法，C++20 标准刻意留了白。

所以一套能跑在线上的完整异步体系，自顶向下其实包含五个可以独立替换的层次：

| 系统层次 | 解决的核心问题 | Seastar 的选择 | `stdexec` (`P2300`) 的选择 | Apache `brpc` 的选择 |
| --- | --- | --- | --- | --- |
| **1. 控制流表达** | 代码写成顺序还是链式？ | `.then(...)` 链或 `co_await` | Sender 管道（亦可桥接 `co_await`） | 普通同步函数调用（亦支持异步回调） |
| **2. 完成与取消通道** | 结果、错误、停止如何通知？ | `future<T>` 值或异常 + `abort_source` | `set_value / set_error / set_stopped` 三通道 | `Controller` 错误码 + `bthread_join` |
| **3. 挂起期状态载体** | 未走完的现场存在哪块内存？ | 本核定制堆上的 `continuation` / 协程帧 | 编译期嵌套的 `operation_state` 树 | 独立分配的用户态调用栈 + `TaskMeta` |
| **4. 调度与核放置** | 唤醒后在哪颗物理核执行？ | 绑死原物理核（Shard Affinity），禁迁移 | 由轻量值语义 `Scheduler` 显式指定 | 本地队列 + 跨 `pthread` 工作窃取（Work Stealing） |
| **5. I/O 与背压治理** | 网卡/磁盘事件谁轮询？过载怎么拦？ | 每核 Reactor + `vruntime` 份额 + 信号量 | 不内置运行时，交由后端 Context 实现 | `EventDispatcher` + 最大并发限流器 |

看清这张分层表，开篇的困惑就解开了一大半。三者并不是站在同一层互相替代的对手。Seastar 是从内存分配器、网络磁盘 I/O 到数据分片全盘接管的应用架构与运行时。`brpc` 则是面向微服务、靠可迁移有栈协程接住海量同步代码的 RPC 运行时。至于 `stdexec`，它压根不打算内置唯一的线程池或事件循环，而是定义夹在“底层运行时之上、业务并发算法之下”的跨库异步组合协议。

顺着这五个层次，我们先看管得最宽、也把硬件边界压得最紧的 Seastar。

---

## 二、Seastar：把数据分片一路延伸到物理 CPU 核

在数据库内核工程师眼里，[Seastar 的 Shared-Nothing 架构](https://seastar.io/shared-nothing/)非常眼熟。它没有把精力花在“怎么造一个更快的全局并发队列”上，而是直接把分布式数据库的分区键（Partitioning Key）搬进了单机内部，让每一颗物理 CPU 核变成一个独立的分片（Shard）。

进程启动时，Seastar 在每颗物理核上拉起一条绑核线程，独自管着本核的事件循环（Reactor）、内存分配器、任务队列、磁盘 I/O 队列和业务数据分片。回到开头的双分片扇出查询：假设核 0 收到了请求，需要同时读取核 0 的 Shard A 和核 2 的 Shard B。在 Seastar 里，核 0 不能直接加锁去翻核 2 的内存表，必须通过 [`smp.hh`](https://github.com/scylladb/seastar/blob/master/include/seastar/core/smp.hh) 里的 `smp::submit_to(2, fn)` 发消息。消息经由一对专供“核 0 写、核 2 读”的有界无锁队列（单生产者单消费者，SPSC `smp_message_queue`）把闭包递给核 2 执行，算完再把结果传回核 0 汇合。

### 1. Reactor 主循环与协作式抢占契约

顺着核内执行路径翻开 [`src/core/reactor.cc`](https://github.com/scylladb/seastar/blob/master/src/core/reactor.cc)，`reactor::do_run()` 的主干非常紧凑：

```cpp
while (true) {
    _cpu_sched.run_some_tasks();       // 按调度组份额执行本核已就绪的 continuation / 协程任务

    if (_stopped) {
        break;
    }

    if (!poll_once() && !have_more_tasks()) {
        wait_and_process_events();     // 轮询网络、磁盘、定时器与跨核消息队列；无活可干才休眠等待
    }
}
```

在这颗核上，无论是网卡收包完成、NVMe 落盘回调还是跨核调用返回，最终都只是把对应的 `task` 塞回本核的就绪队列，交由同一条线程顺序执行。因为普通分片对象只被本核读写，热路径上的互斥锁、原子引用计数和跨核缓存行乒乓也就跟着消失了。

但这份性能不是白捡的。操作系统内核可以靠时钟中断强行切走正在跑的线程，Seastar 不会这么干，它依赖协作式调度。`task_queue::run_tasks()` 每跑完一小段就会检查 `scheduler_need_preempt()`，默认时间片配额 `task-quota-ms` 是 0.5 毫秒。可这个检查点只在 `future` 边界、`co_await` 挂起点或显式调用 `maybe_yield()` 时才生效。如果某段解析或压缩循环一口气跑了 20 毫秒却没有任何挂起点，这颗核上所有的网络收发和前台查询都会跟着卡住 20 毫秒。

### 2. Future 的真实内存账单与资源份额隔离

理清了单核循环怎么转，接下来再算一笔初学 Seastar 时常算错的账：这套 `future` 链到底要不要堆分配？先看用 [`future.hh`](https://github.com/scylladb/seastar/blob/master/include/seastar/core/future.hh) 写双分片扇出合并的样子，代码本身很顺滑：

```cpp
return seastar::when_all_succeed(
           query_local_shard(req.key_a),
           seastar::smp::submit_to(2, [k = req.key_b] { return query_local_shard(k); }))
    .then([](shard_data a, shard_data b) {
        return merge_result(std::move(a), std::move(b));
    });
```

不少人以为 Seastar 的 `future` 链是“零堆分配”的。真去读源码里的 `future::schedule(...)` 就会发现并非如此：只要上游还没就绪，比如正在等跨核返回或磁盘读取，Seastar 依然需要 `new continuation<...>` 把后续闭包挂到 `promise` 上。换成 C++20 协程（[`coroutine.hh`](https://github.com/scylladb/seastar/blob/master/include/seastar/core/coroutine.hh)）后，`promise_type` 直接继承自 `seastar::task`，暂停现场同样落在协程帧里。Seastar 真正省钱的地方在两处。上游已经就绪时直接走内联快路径（Ready-Future Fast Path），免分配顺着往下跑。就算躲不开堆分配，走的也是纯单线程无锁的本核分配器，还省去了维护引用计数的原子指令。

对数据库而言，光跑得快还不够，后台的 Compaction 和刷盘绝不能把前台点查的 P99 尾延迟拖垮。为了在单核内给不同业务划分资源，Seastar 引入了调度组 `scheduling_group`。`task_queue_group::run_tasks_impl()` 会像 Linux CFS 那样按虚拟运行时间（`vruntime`）和权重份额（Shares）挑任务，磁盘侧则配了独立的 I/O Priority Class。

在此之上，运行时还把工程治理的零部件配齐了：`semaphore` 限制在途并发度，`abort_source` 传递超时中断，`gate` 保证停服排空时没有半路悬空的任务。甚至在 `smp_service_group` 的源码注释里，作者还专门提醒：跨核嵌套调用必须构成有向无环图（DAG），否则核 A 等核 B、核 B 反过来又等核 A 时，有界消息队列一旦塞满就会死锁。

这套配合很契合 ScyllaDB、Redpanda 这类从零掌控全栈存储与网络的基础软件。可反过来，如果你的服务不得不链接大量第三方同步阻塞 SDK，或者业务存在严重的单 Key 热点倾斜，Seastar 严格的绑核契约就会束缚手脚。比如核 0 忙不过来时，空闲的核 3 也没法把核 0 的分片任务偷过去分摊。

---

## 三、`stdexec`（`P2300`）：用编译期组合拆掉中间堆分配与取消竞态

Seastar 是在掌控全栈的前提下把延迟压到了极致。可换个角度想：既然 `future` 用起来已经挺顺手，C++ 标准委员会为什么不直接把类似 `seastar::future` 或增强版 `std::future` 放进 C++26，反而端出了满屏模板味道的 [`P2300R10`](https://wg21.link/P2300R10)（`std::execution`）？

这得算清传统 `Future` 跨越不同库边界时的两笔硬账。

第一笔账来自**急切启动（Eager）带来的同步与堆分配税**。传统 `Future` 代表一个“已经发出、正在后台跑”的操作。当你调 `async_read()` 拿到 `Future` 的那一刻，I/O 可能已经在另一条线程上跑完了，而主线程的 `.then(callback)` 还没来得及挂上去。为了协调“结果先到”和“回调先挂”的数据竞争，`Future/Promise` 共享状态里只能塞进互斥锁或原子状态机，而且每一次 `.then()` 拼接都要在堆上动态分配新节点。

第二笔账则是**结构化并发与取消收敛的缺失**。回到开头的双分片扇出加 50 毫秒超时场景：只靠传统 `Future`，超时触发时很难统一通知尚未跑完的底层算子撤销操作，更难保证“外层栈上的共享缓冲区一定等两个子分支全部停稳后才析构”。

NVIDIA 的 [`stdexec`](https://github.com/NVIDIA/stdexec) 是 `P2300` 的实验性参考实现。它的解法很干脆：把整个异步生命周期切成**惰性构图（Sender）**和**状态物化启动（Operation State）**两个严格分开的阶段。

![stdexec (P2300) 两阶段状态机与结构化取消生命周期](/images/diagrams/aug-sys-stdexec-lifecycle.svg)

### 1. `connect` 与 `start`：为什么父子状态树能直接嵌在栈上

在 `stdexec` 里，用管道符拼出来的 `Sender` 只是一棵纯静态的“执行计划描述树”。写完下面这段代码时，还没有任何 I/O 被提交，也没有分配运行期回调块：

```cpp
auto fanout_pipeline =
    stdexec::when_all(
        stdexec::starts_on(io_sched, async_read_shard(req.key_a)),
        stdexec::starts_on(io_sched, async_read_shard(req.key_b)))
  | stdexec::continues_on(cpu_sched)
  | stdexec::then([](shard_data a, shard_data b) {
        return merge_result(std::move(a), std::move(b));
    })
  | stdexec::upon_error([](std::error_code ec) {
        return make_fallback_result(ec);
    });
```

真正让这棵树落地的动作，发生在消费者（比如 `sync_wait`、`async_scope` 或协程 `co_await` 适配器）内部的两行核心协议：

```cpp
auto op = stdexec::connect(std::move(fanout_pipeline), std::move(receiver)); // 1. 物化完整状态树
stdexec::start(op);                                                          // 2. 无异常正式启动
```

翻开 [`__connect.hpp`](https://github.com/NVIDIA/stdexec/blob/main/include/stdexec/__detail__/__connect.hpp) 与 [`__operation_states.hpp`](https://github.com/NVIDIA/stdexec/blob/main/include/stdexec/__detail__/__operation_states.hpp)，这套设计最关键的物理属性藏在 `op` 的内存布局和三条规则里：

1. **内联嵌套取代逐层堆分配**：`when_all` 生成的父 `operation_state` 结构体里，直接以值成员（By-Value Member）的形式内嵌了左分支、右分支以及下游 `then` 的子 `operation_state`。编译器在编译期就能算出整条流水线的精确字节数，一次性放在调用方栈帧、协程帧或内存池里，省掉了中间每次组合的堆分配和虚函数擦除。
2. **地址固定不可移动（Immovable Lvalue）**：`operation_state` 一旦构造完成就禁止拷贝和移动，`start(op)` 也只接收左值引用并承诺 `noexcept`。正因为地址焊死在原地、绝不搬家，底层 `io_uring` 提交项、侵入式链表节点或定时器回调可以直接把裸指针指进 `op` 内部，不需要再套一层 `shared_ptr` 引用计数。
3. **先连好线再通电，从根源避开竞态**：所有回调关系在 `connect` 阶段就已经静态焊死，直到 `start(op)` 调起之后，底层操作才真正发出。Eager Future 里“结果比 `.then()` 先到”的原子同步开销，到这里自然就不存在了。

当然，免除组合层的强制堆分配，并不代表整个程序永远零堆分配。一旦跨越动态库边界需要隐藏具体模板类型（类型擦除，Type-Erased Sender）、面临动态数量的并发扇出，或者底层 I/O 驱动要注册环形缓冲区，该花的存储依然少不了。差别在于，分配权从框架强制摊派，回到了库作者可控的 `Environment` 手里。

### 2. 三通道完成签名与协作式结构化取消

解决了内存和启动竞态之后，再看取消收敛怎么落地。传统 C++ 函数只有“返回值”和“抛异常”两条出口，把超时取消塞进异常既贵，又容易被通用的 `catch` 误吞。[`__receivers.hpp`](https://github.com/NVIDIA/stdexec/blob/main/include/stdexec/__detail__/__receivers.hpp) 把异步出口扩充为三条互斥且均为 `noexcept` 的完成通道：

```cpp
stdexec::completion_signatures<
    stdexec::set_value_t(merged_response),     // 主数据通道：成功交付结果
    stdexec::set_error_t(std::error_code),     // 错误通道：明确类型化的失败原因
    stdexec::set_stopped_t()                   // 停止通道：超时或取消后干净短路
>;
```

这三条通道怎么化解开篇的“扇出超时取消竞态”？`when_all` 启动左右两条分片读取时，会在自己的 `operation_state` 里造一个 `inplace_stop_source`，再通过 `Receiver` 的环境查询接口（`Environment`）把对应的 `stop_token` 顺着调用树传下去。你可以把这根 `stop_token` 理解成一根沿着树枝往下垂的急停拉绳。

假设 Shard A 在第 5 毫秒突然返回 `set_error`，或者外层 50 毫秒定时器拉响了 `request_stop()`，整条链路会按固定次序收尾：

- `when_all` 立刻置位 `inplace_stop_source`，唤醒 Shard B 预先挂在 `stop_token` 上的取消回调，向 `io_uring` 投递 `IORING_OP_ASYNC_CANCEL` 或摘除套接字等待事件。
- Shard B 拿到内核撤销确认后，跳过后续的 `merge_result`，顺着第三通道干净地调用 `set_stopped()`。
- **最关键的安全不变量**：`when_all` 内部记着在途子操作的计数。必须等 Shard A 和 Shard B 双方都走完各自的完成回调（包括被取消的那一路归还句柄），它才会向上游发最终完成信号，放行外层析构 `op`。所谓结构化并发，就是从协议上堵死了“父请求超时返回并销毁栈内存，迟到的子回调却还在往里写”的事故。

### 3. `Scheduler` 只是位置句柄，异构切换要算局部性账

既然 `Sender` 只管描述要干什么，那“到底在哪颗核、哪张卡上干”由谁决定？在 [`__schedulers.hpp`](https://github.com/NVIDIA/stdexec/blob/main/include/stdexec/__detail__/__schedulers.hpp) 里，`Scheduler` 只是一个轻量、可拷贝的值类型句柄，核心职责是通过 `schedule(sched)` 产出一个能在目标上下文唤醒下游的 Sender。标准还特意区分了两个原语：`starts_on(io_sched, sndr)` 决定源头操作在哪里发起，`continues_on(sndr, cpu_sched)` 决定上游完成后切去哪里跑后续计算。

这种抽象让同一套 `then / when_all / bulk` 算法既能跑在 `exec::static_thread_pool` 上，也能对接 `exec::io_uring_context` 甚至 NVIDIA `nvexec` 的 CUDA Stream。但写高性能存储或计算引擎时，有一笔硬件账不能糊涂：协议上能随意组合，不代表切换上下文是免费的。每一次 `continues_on` 跨调度器跳转，背后往往伴随着跨核队列投递和同步唤醒；原本留在上一颗核 L1/L2 缓存里的热数据，切核后新核只能重新拉取。而且 `stdexec` 只管协议，不管公平份额和过载背压；真拿它写数据库，底层的线程绑核、I/O 优先级队列与并发限流器还得由运行时自己补齐。

---

## 四、Apache `brpc`：用可迁移的有栈 `bthread` 容纳真实工程世界

回过头看前两套方案：Seastar 要求整座大厦按无锁分片蓝图重画，`stdexec` 也需要用数据流管道或协程改写异步边界。可现实里还有大量存量 C++ 微服务，代码里到处是深层函数调用、循环分支、RAII 锁守卫和改不动签名的同步接口。[Apache `brpc`](https://brpc.apache.org/docs/overview/) 面对的正是这个很实际的问题：怎么在不把业务代码改得面目全非的前提下，把多核并发榨出来？

`brpc` 给出的解法是 M:N 用户态有栈协程库 `bthread`。它把成千上万个自带独立调用栈的用户态协程，多路复用到固定数量的内核 `pthread` 工作线程上。

### 1. 保留完整同步调用栈与 Work Stealing 动态均衡

仍用开头的双分片查询来看。在 `brpc` 的服务处理函数里，代码可以直接写成最直观的同步控制流：

```cpp
// 异步或后台拉起第一路子调用
bthread_t sub_tid;
ShardReadArgs left_args{&cntl_a, &req_a, &resp_a};
bthread_start_background(&sub_tid, nullptr, issue_shard_rpc, &left_args);

// 当前 bthread 直接发起第二路同步 RPC（内部在 butex 上挂起，不阻塞底层 pthread）
cntl_b.set_timeout_ms(50);
stub_b.Read(&cntl_b, &req_b, &resp_b, nullptr);

// 等待第一路汇合，栈上局部变量天然存活
bthread_join(sub_tid, nullptr);
if (!cntl_a.Failed() && !cntl_b.Failed()) {
    merge_result(resp_a, resp_b, response);
}
```

为什么这段同步代码不会把底层内核线程卡死？翻开 [`src/bthread/task_group.h`](https://github.com/apache/brpc/blob/master/src/bthread/task_group.h) 与 [`task_control.h`](https://github.com/apache/brpc/blob/master/src/bthread/task_control.h) 就能看到底座怎么转。每条 `pthread` 工作线程各自持有一个线程本地的 `TaskGroup`，里面装着一个无锁环形工作窃取队列 `WorkStealingQueue` 和一条远端唤醒队列。

当 `stub_b.Read` 发出网络包并等待回包时，它挂起在用户态同步原语 `butex` 上——你可以把 `butex` 理解成协程版的等待点，只让出当前协程、不阻塞操作系统线程。此时 `TaskGroup::sched()` 会把当前寄存器和栈顶指针存进 `TaskMeta`，立刻切去跑本地队列里的下一个就绪 `bthread`。如果本地队列空了，空闲工作线程就调 `task_control.steal_task(&next_tid)`，从其他繁忙核的队列尾部偷任务过来分摊负载：

```cpp
if (!local_run_queue.pop(&next_tid)
    && !task_control.steal_task(&next_tid)) {
    next_tid = main_tid;               // 全场无就绪任务时切回 worker 主栈等条件唤醒
}
sched_to(current_group, next_tid);     // 汇编级切换栈指针与被调用者保存寄存器
```

网络侧同样配合着少绕弯路。Linux 下的 [`EventDispatcher`](https://github.com/apache/brpc/blob/master/src/brpc/event_dispatcher_epoll.cpp) 用边缘触发（Edge-Triggered，只在状态变化时通知一次）的 `epoll_wait` 收割套接字事件。回包解析完后，直接唤醒等在 `butex` 上的 `bthread`，尽量省去传统“固定网络线程收包、再跨队列倒手给业务线程池”的多余跳转。

### 2. 栈内存账单、跨核迁移陷阱与伪非阻塞边界

独立调用栈加工作窃取换来了开发效率和动态负载均衡，但也带来了三笔很实在的代价：

1. **在途高并发下的栈内存开销**：无栈协程或 `stdexec` 的 `operation_state` 往往只有百字节大小，而每个挂起的 `bthread` 都背着一块独立调用栈。正如官方在《[异步接口还是 bthread](https://github.com/apache/brpc/blob/master/docs/cn/bthread_or_not.md)》里算的那笔账，平均在途并发数遵循利特尔法则（`Concurrency ≈ QPS × Latency`）。下游一旦变慢、在途请求积到数万甚至数十万，全用同步 `bthread` 挂起会吃掉可观的内存，也会拉高缓存未命中率；这类纯转发扇出节点改用半同步或异步回调反而更划算。
2. **跨 `pthread` 恢复的语义与局部性代价**：`bthread` 从 `butex` 醒来时，很可能被另一条空闲的 `pthread` 偷走继续跑。如果代码里用了依赖底层 `pthread` 线程本地存储（`__thread` / `thread_local`）的状态，并且这个状态跨过了挂起点，就容易踩中隐蔽的串线 Bug。同时，跨协程共享的可变状态依然得靠 `bthread_mutex_t` 或原子操作保护，缓存局部性不如 Seastar 固定分片那样稳定。
3. **兼容阻塞不等于消灭阻塞**：只有调用 `bthread` 感知的等待原语（RPC、`butex`、`bthread_usleep`），才会只挂起当前协程而放行底层 `pthread`。如果业务代码在 `bthread` 里直接调了阻塞式磁盘 `read()`、`std::mutex` 或慢速同步 C 客户端，承载它的那条内核 `pthread` 照样会被钉住。一旦并发慢调用把 `N` 条工作线程全占满，整个进程连心跳和收包都会跟着停摆。

---

## 五、系统落地的共性底线：背压治理与协议桥接

把三套源码并排看完，会发现一条超越语法和流派之争的工程底线：**异步化只是让单台机器更容易在短时间内堆积出十万个未完成任务，它本身不会凭空变出系统容量。**

当入口流量长期超过磁盘带宽或下游处理速率，一百万个挂起中的 Seastar `continuation`、`stdexec` `operation_state` 或 `brpc` `bthread`，无非是用三种不同的内存结构堆着一百万份积压账单。如果缺少有界准入（Admission Control），最终结局同样是内存耗尽（OOM）或全链路超时雪崩。健康的异步服务至少要守住三道防线：

1. **入口准入与在途上限**：像 `brpc` 的自适应最大并发限流（Concurrency Limiter）或 Seastar 入口信号量那样，在解析请求的最外层就把超出处理能力的洪峰拦在门外。
2. **多租户与前后台公平份额**：把前台低延迟查询和后台批处理隔开，比如用 Seastar 的 `scheduling_group` 与 I/O Queue，或为不同业务池隔离 `TaskControl` / `Scheduler`。
3. **端到端截止时间与取消排空**：超时预算必须跟着请求树往下传（`stop_token` / `abort_source` / `Controller` Deadline），父作用域在确认子分支全部停稳、归还资源前，绝不提前释放共享内存。

顺着这套边界再往前想一步：实际架构演进时，能不能让 Seastar 或 `brpc` 接入 C++26 的 `stdexec` 生态？从协议层看完全可行，但远不是包一层 `schedule()` 那么简单。

如果要把 Seastar 适配成 `stdexec` Scheduler，跨核 `schedule` Sender 必须通过 `smp::submit_to` 投递 `operation_state` 指针，并确保跨核消息在途期间 `operation_state` 绝不析构。除此之外，还得把 `scheduling_group` 和分片归属塞进 Receiver `Environment`，把 Seastar 异常与 `abort_requested_exception` 准确映射成 `set_error` 和 `set_stopped`。就算走了内联完成快路径，也依然要守住 Reactor 的 0.5 毫秒抢占检查点。

如果要把 `brpc` 异步调用封装成 `stdexec` Sender，第一步就得把原本调用即发出的 `Channel::CallMethod` 推迟到 `operation_state::start()` 里触发。好处也很直接：`Controller`、请求与响应 Protobuf 对象以及 `google::protobuf::Closure` 回调对象都可以内嵌在 `operation_state` 结构体里，省去每次 RPC 单独 `new DoneClosure` 的开销。取消链路则要在 `stop_token` 触发时调用 `StartCancel()`；最后别忘了，回调触发线程未必是下游期望的执行上下文，必要时得显式接上 `continues_on` 切回目标调度器。

回到文章开头的那个问题，答案也就很清楚了。从零构建一套压榨 NVMe 与网卡潜能、能掌控全栈非阻塞代码的存储或流引擎，Seastar 的分片绑核模型依然给出最强的尾延迟确定性。在存量庞大的微服务体系里兼顾开发效率与多核吞吐，`brpc` / `bthread` 依然是非常务实的工具。而当你编写需要跨越线程池、`io_uring` 与 GPU Stream 复用的基础库算法，又希望拿到内联状态组合和协议级结构化取消时，`stdexec`（`std::execution`）终于把 C++ 标准库缺失多年的这块异步底座补齐了。

---

> **源码基线说明**：这组源码走读固定在三份仓库快照。其中 `scylladb/seastar` 为提交 `169810b9`（`seastar-25.05.0` 后开发线），`NVIDIA/stdexec` 为提交 `e92245d5`（`nvhpc-26.05` 后开发线，对应 C++26 [`P2300R10`](https://wg21.link/P2300R10) 草案演进），`apache/brpc` 为提交 `771de31e`（`1.16.0` 后开发线）。文中指向仓库默认分支的文件链接便于跳转阅读，核对具体行号与实现细节时请切回对应提交。
