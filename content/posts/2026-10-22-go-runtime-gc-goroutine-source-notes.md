---
title: "源码｜Go Runtime：内存分配、Goroutine 调度与 GC"
slug: "go-runtime-gc-goroutine-source-notes"
date: 2026-10-22T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 操作系统与内核
tags:
  - Go
  - Runtime
  - GC
  - Goroutine
  - Linux
  - 源码分析
description: "从高并发短命任务的资源矛盾出发，基于 Go 1.26.2 源码拆解逻辑处理器 P 如何串起无锁 mcache 分配、GMP 调度与阻塞 syscall 交接、Green Tea GC 局部性扫描与页归还，并用三组本机实验逐一验证。"
draft: false
toc: true
math: true
---

设想一台常见的高并发服务端机器：几十万条网络连接同时挂着，每秒冒出上百万个只活几毫秒的短任务。每个任务分配十几个 32 字节或 64 字节的小对象，在管道或套接字上等一次 I/O，拼完响应就结束。

如果用最直白的办法来搭这套运行时——每个任务绑一个操作系统线程，堆内存走全局 `malloc/free`，回收时全量暂停（Stop-The-World，STW）做标记清扫——用不了多久就会在三处同时卡壳。

首先是线程本身太重。操作系统线程默认要预留数 MB 虚拟栈，每次阻塞和唤醒都得陷入内核改调度队列，几十万个还在等 I/O 的任务光切换上下文就能把 CPU 耗干。其次是内存分配器的本地缓存没地方放。成熟的 C 分配器（像 `tcmalloc`、`jemalloc`）为了避开全局堆锁，会给每个线程配一块私有缓存；但在 Go 里，这块缓存挂给谁都不合适。挂给每个 goroutine（`G`），一百万个挂起的 `G` 会把空闲内存碎片死死扣在兜里。挂给每个系统线程（`M`），一旦几百个线程因为阻塞系统调用或 Cgo 卡进内核，手里的本地缓存一样会被白白冻住。最后是并发回收和接口尾延迟的拉扯。为了不卡住业务请求，垃圾回收（Garbage Collection，GC）必须和业务代码并发跑。可业务协程一边高速造新对象、一边改写旧指针，随时可能把存活对象藏进扫描盲区，或者分配得比回收还快。

把这几件事放到一起看，就能理解 Go Runtime 的核心取舍。它没有把分配器、调度器和 GC 拆成三个独立模块，而是专门造出了一个贯穿全局的枢纽——逻辑处理器 `P`（Logical Processor）。

`GOMAXPROCS` 限制的既不是 goroutine 总数，也不是系统线程总数，而是同时执行普通 Go 代码的 `P` 的数量。Runtime 把小对象无锁缓存 `mcache`、本地可运行队列 `runq`、GC 标记工作区 `gcWork` 以及写屏障缓冲区 `wbBuf` 统统绑在了 `P` 身上：

![Go runtime 中执行、分配、标记、清扫和页回收的关系](/images/go-runtime/runtime-memory-cycle.svg)

顺着这张图往下看，原本散落在源码各处的机制一下子咬合成了闭环。goroutine 只要拿到 `P`，就能免锁分配小对象。底层线程 `M` 万一卡进慢系统调用，`P` 可以带着整套本地缓存和任务队列转交给其他 `M`。并发标记（Concurrent Marking）直接作为调度任务从 `P` 手里分走 CPU，阶段切换靠极短的 STW 同步写屏障。最后再由并发清扫（Concurrent Sweeping）和后台页回收器（Scavenger）分步把空间还给堆和操作系统。

为了把这笔账算实，我沿着 `go1.26.2` 源码把一个对象从诞生、跨阻塞存活到回收归还的轨迹翻了一遍，也在本机跑了三组对照实验。下面一步步摊开来看。

---

## 一、堆分配快路径：为什么本地缓存必须挂在 P 上

代码里写下一行 `new(T)` 或对字面量取地址，它会不会真的落到堆上，第一道关口在编译器。逃逸分析（Escape Analysis）会先判断这个对象的生命周期有没有跑出当前函数栈帧，再配合函数内联尽量留在栈上甚至直接消除。只有确认逃逸到堆上的对象，才会在 [`walk/builtin.go`](https://github.com/golang/go/blob/go1.26.2/src/cmd/compile/internal/walk/builtin.go) 里改写成运行时调用，经由 [`runtime.newobject`](https://github.com/golang/go/blob/go1.26.2/src/runtime/malloc.go) 或 [`runtime.makeslice`](https://github.com/golang/go/blob/go1.26.2/src/runtime/slice.go) 汇进核心入口 `mallocgc`。

翻开 [`malloc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/malloc.go)、[`mcache.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mcache.go) 和 [`mcentral.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mcentral.go)，`mallocgc` 按对象大小和内部是否含指针，把堆分配拆成了四条路径：

```text
逃逸到堆的对象 → mallocgc（检查大小、类型指针位图、是否需要清零）
  ├─ 微对象（< 16B 且无指针）：当前 P 的 mcache tiny allocator 拼装共享槽位
  ├─ 小对象（≤ 32 KiB，分 scan / noscan 两类 Size Class）：
  │     当前 P 的 mcache 对应 mspan 空闲 slot
  │       └─ 本地 span 耗尽 → mcentral.cacheSpan（必要时触发按需清扫）→ mheap
  └─ 大对象（> 32 KiB）：直接向全局 mheap 申请连续页 → 不足时经 mmap 向 Linux 扩容
```

这里有两个设计直接决定了后面 GC 的开销。

第一是 `scan` 和 `noscan` 在分配那一刻就分了家。Go 把小对象按不同大小类别（Size Class）切进固定槽位尺寸的连续页段 `mspan` 里，同时给每个尺寸都拆出含指针（`scan`）和不含指针（`noscan`）两套 span class。标为 `noscan` 的对象照样归 GC 回收，但编译器已经能证明它内部没有任何需要继续追查的 Go 指针，比如纯字节切片 `[]byte` 的底层数组。后面 GC 标记碰到它时，只需点亮存活位就行，不用翻开对象内存逐字扫指针。

第二是快路径的无锁靠 `P` 的独占所有权撑起来。一个系统线程 `M` 跑普通 Go 代码时，必然独占绑定一个 `P`，而且分配器在读写本地缓存的关键窗口里会禁止抢占。既然同一时刻绝不会有两个 `M` 争抢同一个 `P` 的 `mcache`，绝大多数小对象分配就退化成了一次本核缓存里的位图查找和指针递增，连全局互斥锁都不用碰。

只有本地 `mspan` 用光、要去 `mcentral` 补货，或者向 `mheap` 申请页与触发 GC 协助时，代码才会走进加锁慢路径。由于活跃 `P` 的数量被 `GOMAXPROCS` 封顶（通常等于 CPU 核数），本地缓存的总膨胀上限天然可控，不会随着 goroutine 涨到百万级而失控。

---

## 二、GMP 调度与阻塞交接：当线程卡进内核，P 怎样金蝉脱壳

对象分配出来以后，拿着它的 goroutine 就要参与并发调度了。打开 [`runtime2.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/runtime2.go)，能清楚看到 `G`、`M`、`P` 三个结构体各自管着什么状态：

| 核心角色 | 持有的关键状态 | 生命周期与职责边界 |
| --- | --- | --- |
| **`G`（Goroutine）** | 用户栈、保存的寄存器现场（`gobuf`）、运行状态、等待原因、`gcAssistBytes` 债务 | 轻量任务实体；挂起时依然持有栈上堆指针，高速分配时需偿还标记债务 |
| **`M`（Machine）** | 底层 OS 线程、调度栈 `g0`、当前运行的 `G`、绑定的 `P` 或暂存的 `oldp` | 真正上 CPU 跑指令的执行体；一旦调阻塞内核接口会连人带线程卡住 |
| **`P`（Processor）** | 本地 `runq`/`runnext`、`mcache`、定时器堆、`gcWork`、写屏障缓冲 `wbBuf` | 逻辑执行许可；把无锁分配、任务调度与并发 GC 的本地工作区拧成一体 |

执行 `go f()` 时，[`proc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/proc.go) 里的 `newproc/newproc1` 会先尝试从空闲列表复用一个 `G`（没有再新建），配好小栈和返回出口，把状态标为 `_Grunnable` 塞进当前 `P` 的本地队列。调度循环把它挑出来后，`execute` 建好 `G` 和 `M` 的双向指针，把状态翻成 `_Grunning`，最后走汇编入口 `gogo` 切到用户栈开跑。

跑着跑着一旦遇到“等数据”，Runtime 会按阻塞发生在用户态还是内核态，走两条完全不同的路。

第一条路是用户态主动让出（`gopark`），常见于 Channel 收发和网络 I/O。在 [`chan.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/chan.go) 里，没等到数据的 goroutine 会包成一个 `sudog` 节点挂进 `sendq` 或 `recvq`（`select` 允许同一个 `G` 同时挂进多个等待队列）。随后它顺着 `gopark → park_m → schedule` 把 `G` 切成 `_Gwaiting`，并与当前 `M` 解绑。Linux 下的非阻塞套接字也是同理：[`netpoll.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/netpoll.go) 和 [`netpoll_epoll.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/netpoll_epoll.go) 遇到 `EAGAIN` 时把 `G` 挂到网络轮询器（Network Poller）上，等 `epoll` 就绪再调 `goready` 排回可运行队列。

走这条路时，底层线程 `M` 压根没在内核里睡着。它攥着原来的 `P` 直接拐进 `findRunnable` 挑下一个活干。顺着 `findRunnable` 的分支顺序往下读，还会发现一个很关键的细节。在查本地 `runnext`/`runq`、抽样全局队列、轮询网络事件以及跨 `P` 工作窃取（Work Stealing）之前，调度器会优先处理 STW 同步、定时器并尝试唤醒后台 GC Worker。换句话说，GC 标记协程就是借着同一个调度器，从 `P` 手里分走 CPU 时间的。

第二条路麻烦得多：内核态线程阻塞（`syscall`）。如果代码直接调阻塞式文件读写或管道 `read`，OS 线程 `M` 会实打实地睡在内核态。标准库 [`syscall.Syscall`](https://github.com/golang/go/blob/go1.26.2/src/syscall/syscall_linux.go) 为此在真正的内核指令前后包了一层调度钩子。

这里顺手提一句，`RawSyscall` 是纯内核封装，不发调度通知。至于 runtime 自己用的 [`cgo_mmap.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/cgo_mmap.go)、[`sys_linux_amd64.s`](https://github.com/golang/go/blob/go1.26.2/src/runtime/sys_linux_amd64.s)、`futex` 和信号处理，常跑在没有 `P`、拿着内部锁或禁止扩栈的 `g0` 上下文里，只能按各自约束单独封装。正常阻塞系统调用的外壳长这样：

```text
runtime.entersyscall
  → RawSyscall6 → internal/runtime/syscall/linux.Syscall6 → SYSCALL 指令陷入内核
runtime.exitsyscall
```

如果在进 `entersyscall` 那一刻就无条件把 `P` 扒走给别的线程，那 `clock_gettime` 或者命中页缓存这类几微秒就返回的短调用，每次都要白白付一笔跨线程交接账。因此 `go1.26.2` 的 `reentersyscall` 选了“乐观滞留 + 异步夺回”的两段式协议（只有明确知道会久睡、主动调 `entersyscallblock` 时才当场交出 `P`）：

1. **进入时暂留 `P`**：`reentersyscall` 先存好用户栈的 `PC/SP/BP` 供 GC 安全扫栈，记下 `m.oldp`，把 `G` 从 `_Grunning` 改成 `_Gsyscall`。只要全局没在等 STW，原线程就先留着 `P` 的关联，短调用返回时直接走 `exitsyscall` 快路径接着跑。因此在这一版源码里，监控侧完全可能看到 `P` 还是 `_Prunning`、上面的 `G` 却已切进 `_Gsyscall`，别拿老版本“进 syscall 必改 `_Psyscall`”的印象去套。
2. **超时由 `sysmon` 夺回并转交**：内核调用要是久久不归，后台监控线程 `sysmon` 在 `retake` 巡检时会结合监控 tick、队列待办任务和空闲资源做判断。它先通过 `setBlockOnExitSyscall` 锁住状态，调 `thread.takeP()` 正式剥离原线程的 `P`，再经 `handoffp` 把这个 `P`（连同它的 `mcache` 和待跑队列）交给其他空闲或新建的 `M`。
3. **返回时重抢或排队**：等原线程从内核醒来走进 `exitsyscall`，要是运气好拿回了 `oldp` 或别的空闲 `P`，就恢复 `_Grunning` 继续执行。如果所有 `P` 都在忙，它只能把 `G` 放回可运行队列，自己休眠等下一次调度。

![阻塞 syscall 期间 P 从 reader 线程交给其他线程的示意](/images/go-runtime/syscall-p-handoff.svg)

### 本机验证一：单 P 下的阻塞管道交接

为了亲眼看看“唯一的 `P` 不会被死锁在阻塞线程手里”，我在实验程序 [`main.go`](/code/go-runtime-lab/main.go) 里把 `GOMAXPROCS` 压到了 `1`。代码用 `syscall.Pipe2` 创建裸阻塞管道描述符，直接调 `syscall.Read` 绕开 `os.File` 默认走的 `netpoll` 路径。接着让 `reader` 协程调 `LockOSThread` 把自己焊死在当前 OS 线程上阻塞读，另一个 `writer` 协程睡 100 ms 后再写入字节 `42`：

```bash
GO="$HOME/work/go/bin/go"
LAB="$HOME/work/lishuming.github.io/static/code/go-runtime-lab"
"$GO" build -o /tmp/go-runtime-lab "$LAB/main.go"
GOMAXPROCS=1 GOGC=100 GOMEMLIMIT=off /tmp/go-runtime-lab \
  -mode syscall -trace /tmp/go-runtime-syscall.trace
"$GO" tool trace -d=parsed /tmp/go-runtime-syscall.trace
```

跑出来的输出（原始记录见 [`syscall.txt`](/code/go-runtime-lab/results/syscall.txt)）清楚记录了两个内核线程 ID 的接力：

```text
reader tid=13860 gomaxprocs=1
writer tid=13858 after=103ms
reader resumed tid=13860 after=103ms byte=42
```

拿 `go tool trace -d=parsed` 解出来的[状态迁移摘录](/code/go-runtime-lab/results/syscall-transitions.txt)把幕后交接还原得很完整：`reader` 在线程 `13860` 上发生 `Running → Syscall` 后，唯一的 `P0` 被摘走挂到了线程 `13858` 上，驱动 `writer` 写完数据。等管道可读、`reader` 从内核醒来，它依次经过 `Syscall → Runnable → Running`，重新拿回 `P0`，并在锁定的原线程 `13860` 上读出了字节 `42`。

---

## 三、并发标记、混合写屏障与 Green Tea GC 的局部性重构

理顺了 `P` 怎么托起分配缓存和协程切换，接下来看 GC 如何在不搬动堆对象的前提下回收垃圾。[`mgc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgc.go) 里的收集器依然是并发、非分代（Non-Generational）、非压缩（Non-Compacting）的标记—清扫（Mark-Sweep）架构。这里补一句细节：堆对象不会为了整理碎片而搬家，但 goroutine 的栈在扩容时会做整体复制搬迁。

沿着 `gcStart → gcMarkDone → gcMarkTermination` 走完一轮周期，核心是两次很短的 STW 边界夹着中间的并发标记协作：

| 阶段 | 核心动作 | 解决的正确性边界 |
| --- | --- | --- |
| **Sweep Termination（STW）** | 清完上一轮残留的未扫 span，把所有 `P` 推进到安全点 | 防止上一周期残留的标记位与新一轮标记混淆 |
| **Mark Start（STW）** | 切入 `_GCmark`，开启写屏障与 Mutator Assist，排队根扫描任务 | 保证所有 `P` 在并发扫描启动前一致看到写屏障已打开 |
| **Concurrent Mark（并发）** | 后台 Worker 与业务分配协程协作扫描根集合与可达对象图 | 应用照常改写指针时，靠写屏障守住三色不变式 |
| **Mark Termination（STW）** | 汇总冲刷所有 `P` 的本地队列，切入 `_GCmarktermination` 完成统计 | 确保任何 `P` 的 `gcWork` 和 `wbBuf` 都不留漏网对象 |
| **Concurrent Sweep（`_GCoff`）** | 关闭写屏障，后台或按需清扫各 `mspan` | 将不可达槽位变回空闲可分配状态，空 span 归还 `mheap` |

这五个阶段背后，有两处并发协议特别值得细看。

第一处是安全点（Safe Point）与终止判定。GC 要扫某个 `G` 的栈，必须先停住它或者拿到栈独占权。[`preempt.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/preempt.go) 把函数序言处的同步栈检查和 Linux 信号驱动的异步抢占结合在了一起：常规安全点靠编译器生成的精确栈指针位图扫描，而异步信号在半道截停的现场则会对寄存器和局部区域做保守处理。到了标记尾声，`gcMarkDone` 绝不能看一眼全局队列空了就收工。它得跨所有 `P` 冲刷本地写屏障缓冲和 `gcWork`，哪怕进了 STW 后只要发现冲出新的灰色对象，还会退回并发标记接着扫。它跑的其实是一套分布式终止检测协议。

第二处是混合写屏障（Hybrid Write Barrier）怎么堵住并发漏标。在三色标记模型里，白色代表还没发现，灰色代表已发现但出边还没扫完，黑色代表已扫完且不能直接指着白对象。

不妨在脑子里走一遍最经典的漏标反例。假设并发标记进行到一半，业务代码做了两步操作。它先把指向白色对象 `X` 的指针写进已经扫黑的对象 `A`（`A.f = X`），紧接着又把还没扫完的灰色栈或对象 `B` 里原来的 `B.f = X` 改成了 `nil`。要是 GC 对这两步一无所知，黑对象 `A` 不会重扫，`B` 轮到扫描时引用已经断了，活生生还在用的 `X` 就会当成白色垃圾被收掉。

[`mbarrier.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mbarrier.go) 用混合写屏障把这条缝封死了。每当堆上发生指针覆写，写屏障同时记下被覆盖的旧目标和新写入的新目标，先攒进当前 `P` 的 [`mwbbuf.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mwbbuf.go) 缓冲区，满了一起刷给标记队列。为了省掉运行期反复查栈扫描状态的同步分支，当前实现对堆写涉及的新旧指针统一做保守着色记录。与此同时，标记期间新分配的对象一律直接涂黑，大不了把本轮刚生又马上死的对象留到下一轮再收。这样既守住了并发可达性，又省去了早期版本在 Mark Termination 阶段重扫大量活跃栈的 STW 停顿。

### Green Tea GC：从“追着指针乱跳”改成“攒满一页顺着扫”

翻 `go1.26.2` 源码时，有个很容易踩进去的误区：看到文件头挂着 `goexperiment.greenteagc` 构建标签，回头跑 `go env GOEXPERIMENT` 又是空的，就以为默认跑的还是老标记器。其实打开 `src/internal/buildcfg/exp.go` 一看，这套自 Go 1.25 引入的新算法在基线配置里早就写死了 `GreenTeaGC: true`。换句话说，Go 1.26.2 默认跑的就是 Green Tea GC（详见 [Go 1.26 发布说明](https://go.dev/doc/go1.26#runtime) 与 [Green Tea 官方设计文章](https://go.dev/blog/greenteagc)）。

Green Tea GC 到底在治什么毛病？回想一下传统三色标记的跑法：每扫出一个灰色指针，就塞进 [`mgcwork.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcwork.go) 的对象队列；Worker 弹一个对象地址出来，去内存里读它的字段，再弹下一个。在经过几轮分配与回收的真实堆里，逻辑上相邻的链表节点或结构体往往散在不同物理页上。每次从队列弹出一个小对象，CPU 几乎都要吃一次末级缓存（LLC）甚至 TLB 未命中，大把周期全烧在了等内存总线上。

[`mgcmark_greenteagc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcmark_greenteagc.go) 的思路，正好踩在第一节 `mallocgc` 搭好的分级页段底座上。微对象（`< 16B noscan`）在 `mcache.tiny` 拼槽免扫，大对象（`> 32 KiB`）直走 `mheap`，而海量的含指针小对象（`≤ 32 KiB`）原本就按 68 级规格整齐码在 `mcache → mcentral → mheap` 切出的连续页段 `mspan` 里。对象图的可达语义一点不用动，只需把小对象的排队粒度从“单个对象”提到“所属的 `mspan`”，就能把跨页随机追指针扭成顺着缓存行的页内批量扫描。

![Go mallocgc 分级堆分配快路径与 Green Tea GC 局部性批扫](/images/diagrams/sys-go-mallocgc-greentea.svg)

落到代码里，`spanInlineMarkBits` 在原有分配位图 `mspan.allocBits` 旁边，多放了 `marks`（已发现可达）和 `scans`（已扫完内部指针）两张位图。`scanSpan` 接手一个 span 后，直接算 `marks &^ scans` 挑出攒起来的所有待扫小对象，顺着连续虚拟地址一口气扫过去。如果这页里刚好只有一个待扫对象，源码还留了单对象快通道；大对象和常规 `gcWork` 队列也继续并存兜底，清扫前再把标记位合并回周期账本。用极小的位图代价，换来了实打实的 CPU 缓存局部性（Cache Locality）。

---

## 四、Pacer 预算与 Mutator Assist：为什么 STW 很短还会拖慢请求

扫法搞明白了，下一个实际问题是：GC 什么时候启动？如果业务分配太猛，后台标记追不上怎么办？这笔账归 [`mgcpacer.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcpacer.go) 里的节奏控制器（Pacer）管。

很多资料喜欢把 `GOGC=100` 一句话带过：“上次存活堆 4 MiB，涨到 8 MiB 就触发 GC。”对照 `mgcpacer.go` 的 `commit` 函数和 [Go GC Guide](https://go.dev/doc/gc-guide#GOGC) 细看，这句话其实漏了两个关键点：

$$\text{gcPercentHeapGoal} = \text{heapMarked} + (\text{heapMarked} + \text{lastStackScan} + \text{globalsScan}) \times \frac{\text{GOGC}}{100}$$

第一，根扫描工作量也在基数里。乘上增长比例的不只是上一轮标活的堆容量 `heapMarked`，还包括上一轮实际扫过的活跃栈 `lastStackScan` 和全局变量指针区 `globalsScan`。如果程序挂着极多协程栈，目标水位也会跟着抬高。

第二，目标水位（Goal）不等于启动阈值（Trigger）。公式算出来的 `Goal` 是希望本轮并发标记结束那一刻，堆大小刚好停住的目标线。为了给并发标记留出跑道（Runway），Pacer 会结合历史扫描速率和分配速率，在远低于 `Goal` 的 `Trigger` 水位就提前吹哨开跑。与此同时，它还受最小堆、清扫距离以及软内存上限 `GOMEMLIMIT`（近似对应 `MemStats.Sys - HeapReleased`）的共同约束。

就算提前吹哨，线上突然来一波分配洪峰时，光靠后台占 25% 左右 CPU 的 GC Worker，依然可能在堆撞破 `Goal` 之前扫不完。这时候分配者协助（Mutator Assist）就会出手：[`malloc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/malloc.go) 的 `deductAssistCredit` 按本次分配字节数扣减当前 `G` 的信用额 `gcAssistBytes`。一旦扣成负的，业务协程当场拐进 [`mgcmark.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcmark.go) 的 `gcAssistAlloc`，自己动手帮 GC 扫够定额的灰色对象，才准拿着新内存返回。

这也就解释了一个线上常见现象：监控里的 STW 明明只有零点几毫秒，接口的 P99 尾延迟却依然在剧烈抖动。不是程序被全局停住了，而是业务协程一边分配、一边被迫替 GC 打工去了。

### 本机验证二：同等保留容量下的指针扫描账单与 GOGC 权衡

为了直观印证“占多少内存”和“让 GC 干多少活”是两笔账，我在实验程序里造了两组总容量几乎一致的负载。程序循环 64 轮，每轮生成约 2 MiB 数据（累计分配约 128 MiB），并用长度 8 的环形窗口留住最近约 16 MiB（配合 `runtime.KeepAlive` 锚定存活区间）。

- **`bytes` 布局**：每轮分配一整块不含指针的 `[]byte`（落进 `noscan` 路径）；
- **`nodes` 布局**：每轮分配 32768 个 64 字节链表节点，头部带一个 `next *node` 指针和 56 字节载荷（落进 `scan` 路径）。

```bash
GOMAXPROCS=2 GOGC=100 GOMEMLIMIT=off GODEBUG=gctrace=1 \
  /tmp/go-runtime-lab -mode gc -kind bytes
GOMAXPROCS=2 GOGC=100 GOMEMLIMIT=off GODEBUG=gctrace=1 \
  /tmp/go-runtime-lab -mode gc -kind nodes
```

读 [`runtime/metrics/description.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/metrics/description.go) 定义的运行期指标，两组单次实验在保留窗口稳定后的对比很鲜明：

| 数据布局 | 保留 `HeapAlloc` / MiB | 可扫描堆（`/gc/scan/heap:bytes`）/ MiB | 自动 GC 轮数 | 累计 Mark Assist CPU / ms |
| --- | ---: | ---: | ---: | ---: |
| `bytes`（无指针切片） | 16.090 | 0.061 | 9 | 0.308 |
| `nodes`（64B 指针链表） | 16.090 | 2.061 | 8 | 16.833 |

两边保留的 `HeapAlloc` 同为 `16.090 MiB`，可扫描账单差得很远。64 字节节点只有起始指针域要追踪，所以 `nodes` 的可扫描堆是 `2.061 MiB`，而 `bytes` 只剩外层切片头和运行时自带的 `0.061 MiB`。反映到业务协程被迫垫付的 Mark Assist CPU 上，`nodes` 拉高到了 `16.833 ms`；`bytes` 因为单次大块分配推进很快，自动 GC 反而跑了 9 轮，Assist 却只有 `0.308 ms`。

保持 `nodes` 指针链表不动，把 `GOGC` 依次设成 `50`、`100`、`200`，就能看出内存预算对 GC 频率和 Assist 抢占的杠杆：

| `GOGC` | 自动 GC 轮数 | 稳定态 `NextGC` / MiB | 累计 Mark Assist CPU / ms |
| --- | ---: | ---: | ---: |
| 50 | 17 | 24.213 | 78.181 |
| 100 | 8 | 32.335 | 16.833 |
| 200 | 4 | 48.580 | 5.106 |

`GOGC` 压到 `50` 后，留给堆增长的跑道缩窄，GC 轮数翻到 17 轮，业务协程帮扫指针消耗的 Assist CPU 涨到了 `78.181 ms`。放宽到 `200` 后，拿更高的 `NextGC` 目标水位换回了仅 4 轮回收和 `5.106 ms` 的协助开销。从 [`nodes-gogc100.gctrace`](/code/go-runtime-lab/results/nodes-gogc100.gctrace) 摘一轮真实日志，正好能把前面讲的阶段耗时一一对号入座：

```text
gc 4 @0.027s 16%: 0.080+14+0.12 ms clock, 0.16+1.7/8.2/9.7+0.24 ms cpu,
15->19->19 MB, 18 MB goal, 0 MB stacks, 0 MB globals, 2 P
```

墙钟时间 `0.080+14+0.12 ms` 可以拆成三段看。两头分别是 Sweep Termination STW（0.080 ms）和 Mark Termination STW（0.12 ms），中间的 14 ms 则是与业务并发运行的标记阶段，绝不是暂停了 14 ms。中间的 CPU 拆解 `1.7/8.2/9.7 ms` 依次记录了业务协程垫付的 Assist CPU、专用后台 Worker CPU 和空闲 Idle 标记 CPU。最后的 `15->19->19 MB` 则是启动水位、标记结束堆大小与存活量（`18 MB goal` 是软目标，不是硬截断线）。

---

## 五、清扫、页归还与栈根保留：对象不可达后内存去哪了

排查线上容器内存时，我常听人纳闷：“大缓存 map 明明清空了，GC 也跑完了，怎么监控上的进程内存半天不掉？”因为从“Go 对象失去引用”到“Linux 收回物理内存页”，中间隔着两道完全异步的闸门。

第一道闸门是代数驱动的并发清扫（[`mgcsweep.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcsweep.go)）。标记结束时只产出了存活位图，并不会立刻逐个擦掉死对象。Runtime 靠全局递增的清扫代数 `sweepgen` 来无锁协调所有权。按 [`mheap.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mheap.go) 的注释，`h.sweepgen - 2` 表示待清扫，`- 1` 表示正在清扫，等于 `h.sweepgen` 表示已扫完，进缓存的 span 还会叠加 `+1`/`+3` 状态编码。真正干活的是后台清扫协程，或者分配慢路径上的 `object reclaimer`（找空槽位）与 `span reclaimer`（找全空页段）。这里要记着非压缩回收的一个天然边界：只要一块 `mspan` 里还钉着哪怕 1 个长期存活的小对象，整块 span 就没法作为全空页段退回 `mheap`，空出来的槽位只能留给后续同尺寸的小对象复用。

第二道闸门是物理页归还（[`mgcscavenge.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcscavenge.go)）。就算整块 span 空出来退回了 `mheap`，它一开始也只是变成 Runtime 捏在手里的空闲页（`HeapIdle`）。后台 Scavenger 会按自己的节奏挑出长期闲置的页，在 Linux 上走 [`mem_linux.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mem_linux.go) 的 `sysUnusedOS` 发一次 `madvise`，通知内核解绑物理页帧，同时保留虚拟地址区间以便日后免 `mmap` 直接复用。

继续看刚才 `nodes`（`GOGC=100`）实验后半程的三次连续快照，两道闸门的分工一目了然（注意 `HeapReleased` 是 `HeapIdle` 中已通知 OS 释放的子集，两者不能相加）：

| 生命周期阶段 | `HeapAlloc` / MiB | `HeapIdle` / MiB | `HeapReleased` / MiB |
| --- | ---: | ---: | ---: |
| 保留窗口稳定态（`retained`） | 16.090 | 34.828 | 3.945 |
| 清空引用并强制 GC 后 | 0.091 | 51.352 | 7.773 |
| 调用 `debug.FreeOSMemory` 主动归还后 | 0.091 | 51.352 | 51.156 |

清空引用跑完 GC 后，活跃对象马上从 `16.090 MiB` 降到 `0.091 MiB`，腾出来的页全转进了 `HeapIdle`（`51.352 MiB`），可这时真正交还给操作系统的 `HeapReleased` 只有 `7.773 MiB`。直到显式调一次 `debug.FreeOSMemory` 强推页回收（这里只是为了实验放大观察，线上交给后台 Scavenger 慢慢扫即可），`HeapReleased` 才跳到了 `51.156 MiB`。

### 本机验证三：挂起 goroutine 如何锁住堆内存

最后把调度器和 GC 合龙，回答开头顺带埋下的一个问题：一个阻塞挂起的 goroutine，对内存和 GC 究竟意味着什么？

被 `gopark` 挂起的 `G` 虽然既不占 `M` 也不占 `P`，但它的用户栈依然是 GC 根集合（Root Set）里实打实的一员。第三组实验起了 2000 个 goroutine，每个分配一块 16 KiB 的 `[]byte`，随后全阻塞在同一个 Channel 接收上。代码在接收语句后放了 `KeepAlive(payload)`，用来模拟“醒来后还要继续用这块缓冲”的业务引用：

```bash
GOMAXPROCS=2 GOGC=100 GOMEMLIMIT=off \
  /tmp/go-runtime-lab -mode roots -goroutines 2000 -payload 16384
```

采样结果（原始数据见 [`roots.jsonl`](/code/go-runtime-lab/results/roots.jsonl)）如下：

| 阶段 | 存活 Goroutine 数 | `HeapAlloc` / MiB | 上轮实际扫栈（`/gc/scan/stack:bytes`）/ MiB |
| --- | ---: | ---: | ---: |
| 初始基线（`baseline`） | 1 | 0.080 | 0.002 |
| 2000 个协程阻塞等待中 | 2001 | 32.487 | 0.734 |
| 关闭 Channel 全部退出并 GC | 1 | 1.046 | 0.002 |

2000 份 16 KiB 载荷本身占了 `31.25 MiB`，叠加上 2000 个 `G` 结构体和 `sudog` 等待节点，`HeapAlloc` 稳稳停在 `32.487 MiB` 一点也收不走。同时每轮 GC 还得额外多扫 `0.734 MiB` 的活跃栈空间，这笔开销又会写进前面的 Pacer 公式。直到关掉 Channel、所有等待协程正常退出，GC 才把这批堆内存收干净（余下约 `1 MiB` 是运行时保留复用的内部结构）。

线上遇到 Goroutine 泄漏（Goroutine Leak）时，真正要命的往往不是那几 KB 协程栈，而是几千个死等栈帧顺藤摸瓜拽住的整片业务堆对象图。

---

## 六、工程排障顺序与源码走读索引

把分配、调度和回收连成一张图之后，再查线上 Go 服务的内存或延迟异常，就能按顺序收窄范围：

1. **先分清涨的是哪一层账本**：先看存活 Goroutine 数，排查有没有退出信号漏掉导致栈根拽着堆不放。再看 `HeapAlloc` 和 `/gc/scan/heap:bytes`，分清是纯字节缓冲变大，还是含指针复杂结构膨胀。最后看 `HeapIdle - HeapReleased`，确认只是空闲页还没被 Scavenger 归还 OS，还是真有泄漏或跨长短命对象的 span 碎片。
2. **查延迟抖动时把调度和 Assist 对齐到同一时间线**：别只盯毫秒级 STW，把 Mutator Assist 耗时和 `Runnable` 排队延迟一起拉出来看。盲目调大 `GOGC` 或手工触发 GC，多半只是在内存上限和 CPU 协助抢占之间来回挪账；减少热路径上的逃逸分配和多余指针嵌套，才是治本的改法。
3. **改或验证 Runtime 核心协议时守住状态机契约**：动 syscall 交接先核对 `_Gsyscall`、`m.oldp` 与 `retake` 的退出握手；动 Green Tea 标记先核对 `marks/scans` 位图和 span 并发所有权。动清扫则要核对 `sweepgen` 奇偶代数转换，再用匹配源码树的工具链跑通针对性单测与并发压测：

```bash
cd "$HOME/work/go/src"
../bin/go test runtime -run 'Test.*(GC|Syscall|Chan)' -count=1
../bin/go test runtime/metrics -count=1
```

如果你想顺着这套脉络亲自翻一遍 `go1.26.2` 源码，下面这张索引表是最短入口。文中用到的完整复现材料（[实验主程序 `main.go`](/code/go-runtime-lab/main.go)、[构建说明与哈希记录](/code/go-runtime-lab/README.md)、[`bytes` 采样](/code/go-runtime-lab/results/bytes-gogc100.jsonl)、[`nodes` GOGC=50](/code/go-runtime-lab/results/nodes-gogc50.jsonl) / [100](/code/go-runtime-lab/results/nodes-gogc100.jsonl) / [200](/code/go-runtime-lab/results/nodes-gogc200.jsonl)、[栈根保留采样](/code/go-runtime-lab/results/roots.jsonl) 与 [syscall 轨迹](/code/go-runtime-lab/results/syscall.txt)）也已随文归档：

| 核心问题 | `go1.26.2` 源码入口 |
| --- | --- |
| 小对象分级分配与 Assist 扣账 | [`src/runtime/malloc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/malloc.go)：`mallocgc`、`deductAssistCredit` |
| Per-P 本地缓存与跨层补货 | [`src/runtime/mcache.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mcache.go)：`refill`；[`src/runtime/mcentral.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mcentral.go)：`cacheSpan` |
| GMP 调度与阻塞 `syscall` 夺回 | [`src/runtime/proc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/proc.go)：`findRunnable`、`reentersyscall`、`retake`、`exitsyscall` |
| GC 周期推进与分布式完成判定 | [`src/runtime/mgc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgc.go)：`gcStart`、`gcMarkDone`、`gcMarkTermination` |
| 栈根扫描与分配者协助打工 | [`src/runtime/mgcmark.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcmark.go)：`markroot`、`scanstack`、`gcAssistAlloc` |
| Green Tea Span 级局部性扫描 | [`src/runtime/mgcmark_greenteagc.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcmark_greenteagc.go)：`spanInlineMarkBits`、`scanSpan` |
| Pacer 目标水位、跑道与软内存上限 | [`src/runtime/mgcpacer.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcpacer.go)：`commit`、`trigger`、`memoryLimitHeapGoal` |
| 代数并发清扫与物理页 `madvise` | [`src/runtime/mgcsweep.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcsweep.go)、[`src/runtime/mgcscavenge.go`](https://github.com/golang/go/blob/go1.26.2/src/runtime/mgcscavenge.go) |

---

> **源码与实验基线说明**：文中源码链接固定在上游标签 `go1.26.2`（`VERSION` 构建时间戳 `2026-03-27T21:58:29Z`，基线默认开启 `GreenTeaGC: true`）。本机验证运行于 WSL2（Linux `6.6.87.2-microsoft-standard-WSL2` `linux/amd64`，`GOROOT=$HOME/work/go`，`GOEXPERIMENT` 为空），其中 GC 与栈根实验采用 `GOMAXPROCS=2`、`GOMEMLIMIT=off`，阻塞管道实验采用 `GOMAXPROCS=1` 配合 `LockOSThread`。本地源码树中 `proc.go`、`mgc.go`、`mgcpacer.go`、`mgcmark_greenteagc.go` 的 SHA-256 校验值均与上游 `go1.26.2` 一致，完整指纹与单次运行原始数据见 [`/code/go-runtime-lab/README.md`](/code/go-runtime-lab/README.md)。
