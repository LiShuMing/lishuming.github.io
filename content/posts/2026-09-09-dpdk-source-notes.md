---
title: "DPDK：从 PCIe、DMA 与 Descriptor 到 PMD 快路径"
slug: "dpdk-source-notes"
date: 2026-09-09T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 分布式系统
tags:
  - DPDK
  - Linux
  - PCIe
  - DMA
  - VFIO
  - NUMA
  - PMD
  - Network
description: "从高速网卡每包仅数十纳秒的硬件物理预算出发，基于 DPDK 主干源码逐层拆解 PCIe/DMA/VFIO 地址翻译、mbuf/mempool/ring 缓存行布局，以及 ethdev 与 ixgbe PMD 的收发内存序协议。"
draft: false
toc: true
math: true
---

先算一笔物理时间账。以太网物理线上，一个最小的 64 字节数据帧还要带上 8 字节前导码与帧起始定界符，再留出 12 字节帧间距，一共占 84 字节（672 比特）。

把一块 100 Gbps 网卡跑到满载，每秒涌进来的小包有 **1.488 亿个（148.8 Mpps）**。平摊到每个包，留给系统的处理时间只有 **6.72 纳秒**，在一颗 3 GHz CPU 上大约只够跑 20 个时钟周期。哪怕退回经典的 10 Gbps 网卡（14.88 Mpps），单包预算也不过 **67.2 纳秒**，合 200 个时钟周期左右。

这 67.2 纳秒如果交给通用 Linux 内核网络栈，很快就会花光。数据包到达网口后，网卡先触发硬中断，或者唤醒 `ksoftirqd` 跑 NAPI 软中断轮询。接着内核驱动要动态分配并初始化一个两百多字节的 `sk_buff` 控制块，把报文送过 TCP/IP 协议层和 `netfilter` 钩子排进 socket 队列。最后，应用还得靠系统调用做一次 `copy_to_user`，把字节拷进用户态缓冲区。

把这条通用路径与 DPDK 的用户态快路径摆到同一张图里对照，开销分界会非常清楚（也可以点开[交互式路径对比视图](/diagrams/sys-dpdk-kernel-bypass.html)分步追踪两边流程）：

![Linux 通用内核网络栈与 DPDK 用户态轮询快路径对比](/images/diagrams/sys-dpdk-kernel-bypass.svg)

通用内核栈之所以走这么长，并不是代码写得慢，而是它要同时兜住多进程隔离、完整 POSIX/TCP/IP 语义、公平调度和空闲省电这些通用诉求。可到了负载均衡、虚拟交换机（vSwitch）、NFV 网关或高性能存储网络里，局面就变了。光是一次中断上下文切换、一次跨核锁争用，或者动态分配 `sk_buff` 引起的一次缓存未命中（Cache Miss），耗时动辄几百纳秒。数据包还没见到业务代码，时间预算就已经透支了。

DPDK 换了另一条路：和操作系统、硬件重新签一份偏向吞吐与确定性的契约。它把工作线程（`lcore`）绑死在独占物理核上，将网卡收发队列直接映射进用户态。这样就能**用轮询驱动（Poll Mode Driver，PMD）替代中断切换，用 NUMA 本地大页上的定长对象池替代动态分配，再靠按批收发（Burst）摊薄固定开销**。

当然，签下这份契约也有代价：缓冲区生命周期、内存屏障顺序和背压丢包，全部由应用程序自己扛下来。读 DPDK 源码时，我发现最不容易迷路的走法，就是跟着一个数据包从物理网口进出用户态的全过程，一层一层拆开看这些环节怎么咬合在一起。

---

## 一、硬件与地址契约：PCIe、MMIO、DMA 与双视角地址翻译

刚开始翻网卡驱动代码时，我最容易混为一谈的两件事，是“CPU 读写网卡寄存器”和“网卡搬运数据包字节”。在硬件上，它们走的是两条完全不同的通道。

- **控制与门铃通道（PCIe 配置空间与 BAR/MMIO）**：插在主板上的 PCIe 设备有一段配置空间，里面写着厂商 ID、能力列表和基地址寄存器（BAR）。系统把 BAR 映射到内存地址空间后，CPU 就能像读写普通内存一样操作网卡内部寄存器，也就是内存映射 I/O（MMIO）。不过每次 MMIO 都要跨 PCIe 总线且不能走缓存，延迟很高，绝不能拿来逐字节搬数据包。快路径上只用它干一件事：**按门铃（Doorbell）**，也就是改写队列尾指针寄存器，提醒网卡“有新活了”。
- **数据与契约通道（DMA 与 Descriptor Ring）**：真正的数据包字节不经 CPU 中转，由网卡内置的直接内存访问（DMA）引擎直接读写主存。CPU 和网卡怎么对账？靠主存里一块共享环形数组，叫作**描述符环（Descriptor Ring）**。数组里每个槽位像一张小派工单，写着缓冲区的 DMA 地址、长度、状态位和硬件卸载（Offload）标志。

以一次收包（RX）为例，软件和网卡在描述符环上的握手流程非常直接：

```text
                CPU / PMD                         NIC
                    │                              │
从内存池取出空 mbuf │                              │
将缓冲区 IOVA 填入 ─┼──→ RX descriptor ring        │
写 RDT 门铃寄存器 ──┼─────────────────────────────→│（把空闲描述符交还网卡）
                    │                         数据包到达网口
包缓冲区（主存）    │←────────────── DMA 直接写入包字节
描述符状态字        │←────────────── DMA 写回长度/Hash/完成位(DD)
轮询发现 DD 置位    │                              │
```

盯着这张握手图，有一条底线必须先记牢：**描述符环是硬件 ABI。网卡根本不认识 C 语言里的 `struct rte_mbuf *` 指针，它只认描述符里填的 DMA 地址。**

这就引出了用户态驱动要过的第一道坎。同一块物理内存（PA，Physical Address），CPU 看到的地址和网卡 DMA 引擎看到的地址，本来就不是一回事：

```text
CPU 访存指令视角：   VA（进程虚拟地址）  ── MMU 页表翻译 ──→ PA（物理内存页）
网卡 DMA 引擎视角：  IOVA（I/O 虚拟地址）─ IOMMU 翻译隔离 ─→ PA（物理内存页）
```

把网卡交给用户态进程后，立刻会产生一个安全问题：进程需要把 `IOVA` 填进描述符，可万一用户态程序出错或者带恶意，随手填一个内核物理地址，网卡岂不是直接把内核内存写坏了？现代 Linux 用 **IOMMU** 硬件加 **VFIO** 内核框架堵住了这个洞，由 IOMMU 给设备划定可访问的地址边界，并负责把 `IOVA` 翻译成真正的物理页。

回到 DPDK 源码，这套双地址视角直接落在内存段结构 [`rte_memseg`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/include/rte_memory.h)（以及上层命名连续区 [`rte_memzone`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/include/rte_memzone.h)）上。每一段内存同时记着两份地址：给 CPU 用的虚拟地址 `addr`，和给设备 DMA 用的 `iova`，旁边再附带长度、大页尺寸和所属 NUMA `socket_id`。翻开 [`eal_vfio.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/linux/eal_vfio.c) 与 [`pci_vfio.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/bus/pci/linux/pci_vfio.c) 可以看到具体步骤：Linux EAL 启动时先调 `VFIO_GROUP_SET_CONTAINER` 绑定设备组，再用 `VFIO_SET_IOMMU` 选定后端，最后通过 `VFIO_IOMMU_MAP_DMA` 把大页的 `vaddr / iova / size` 注册进 IOMMU 页表。

在此基础上，DPDK 提供了两种地址模式。早期的 **IOVA-as-PA** 直接把物理页地址填作 DMA 地址。现代环境更常用 **IOVA-as-VA**：借助 IOMMU 的重映射能力，把进程的虚拟地址数值原样登记为 `IOVA`。这样做的好处是两边数值相同，省掉了软件查表转换。但要留意一个常见误解：这绝不代表虚拟地址直接变成了物理地址，底层的物理页依然要分别经过 MMU 和 IOMMU 翻译。

说完地址翻译，顺理成章会问第二个问题：为什么这套内存底座还要强制用 **Hugepage（大页）**？CPU 里的 TLB 和网卡侧的 IOTLB 都是用来缓存地址翻译结果的小容量快表，装不下太多页表项。

算一笔页表账就明白了。假设包缓冲池和流表加起来占 1 GiB 内存，按常规 4 KiB 小页切分，一共要 **262,144 个页表项**。网卡和 CPU 在几十万个随机包缓冲区之间来回跳，TLB 和 IOTLB 很快就会因为频繁未命中而抖动。换成 2 MiB 大页后，只需要 **512 个页表项**；如果用 1 GiB 大页，更是只占 **1 项**。而且大页默认锁定在物理内存中（Pinned），不会被内核悄悄换出到磁盘导致 DMA 写空，也能明确绑定到指定 NUMA 节点。

---

## 二、把普通进程变成数据面运行时：EAL 初始化与 PCI 设备接管

大页内存、IOMMU 映射和独占物理核，普通 Linux 进程默认一样都没有。DPDK 的环境抽象层（EAL）负责在进程启动时把这些条件一一铺平。翻开入口函数 [`rte_eal_init()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/linux/eal.c)，表面上看初始化步骤很多，其实彼此咬得很紧，顺序不能乱：

```text
解析启动参数与日志系统
  → 探测 CPU、MMU 与 NUMA / lcore 物理拓扑
  → 加载动态插件、初始化共享配置与多进程通信通道
  → rte_bus_scan()：先扫描总线设备，收集各驱动对 IOVA 模式的硬件限制
  → 敲定 IOVA 模式（VA 或 PA）、收集大页信息并建立 VFIO 容器
  → rte_eal_memory_init()：映射大页 memseg / memzone 与 NUMA 堆分配器
  → 绑定主线程（main lcore），创建并绑核所有 worker pthreads
  → rte_bus_probe()：在内存与 VFIO 就绪后，正式匹配驱动、映射 PCI BAR 并拉起 PMD
```

我第一次看这段流程时，觉得奇怪：总线相关的事，为什么非要拆成一头一尾的 `rte_bus_scan()` 和 `rte_bus_probe()` 两步？顺着依赖倒推一下就通了。程序必须先扫描总线，弄清楚机器上插了哪些卡、它们的 DMA 地址位宽有没有限制，中间才敢敲定 IOVA 模式并把大页注册进 VFIO。只有等 DMA 内存底座全部就绪，最后一步 `rte_bus_probe()` 才能安全地把网卡 BAR 映射进进程，让驱动去分配描述符环。

在这套运行时里，常说的 `lcore` 并不是某种专用硬件，本质上就是通过 `pthread_setaffinity_np` 钉在固定物理核上的 POSIX 线程。当你调用 [`rte_eal_remote_launch()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/common/eal_common_launch.c) 派发数据面主循环时，系统并不会临时拉起新线程。所有工作线程早就驻留在 [`eal_thread_loop()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/eal/common/eal_common_thread.c) 里待命，主线程用 Release/Acquire 内存序把函数指针和参数发布过去，再往控制管道写一个字节，就把对应线程唤醒开跑了。

此外，DPDK 还支持主从多进程（Primary/Secondary）模式。从进程通过共享文件映射同一片大页配置区，再借 Unix 域套接字和主进程协同，常用于旁路观测或进程级故障隔离。如果单进程够用，加上 `--in-memory` 纯内存参数就会主动关闭这套多进程通道。

内存和线程都到位后，具体网卡驱动是怎么被拉起来的？拿经典的万兆网卡驱动 Intel `ixgbe` 来看，它在 [`ixgbe_ethdev.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/net/intel/ixgbe/ixgbe_ethdev.c) 里通过宏向 PCI 总线登记了自己的身份：

```c
static struct rte_pci_driver rte_ixgbe_pmd = {
    .id_table = pci_id_ixgbe_map,
    .drv_flags = RTE_PCI_DRV_NEED_MAPPING | RTE_PCI_DRV_INTR_LSC,
    .probe = eth_ixgbe_pci_probe,
    .remove = eth_ixgbe_pci_remove,
};

RTE_PMD_REGISTER_PCI(net_ixgbe, rte_ixgbe_pmd);
```

到了 `rte_bus_probe()` 阶段，一旦扫到的 PCI 厂商和设备 ID 命中了 `pci_id_ixgbe_map`，总线框架就会校验 IOVA 兼容性，并调 `rte_pci_map_device` 映射 BAR 空间。紧接着执行 `eth_ixgbe_pci_probe`，创建上层统一的 `rte_eth_dev` 端口实例，把控制面操作表 `dev_ops` 和快路径收发函数指针挂好。分工很清晰：`ethdev` 层只管统一接口与配置编排，真正下场跟硬件描述符打交道的，始终是底层的 PMD。

---

## 三、Cache Line 上的包生命周期：`rte_mbuf`、`rte_mempool` 与 `rte_ring`

回到开头算的那笔时间账：万兆线速单包 67.2 纳秒，百 G 线速更是只剩 6.72 纳秒。现代 CPU 读取内存不是按字节搬，而是以 **64 字节缓存行（Cache Line）** 为最小单位。如果每收一个包都去全局堆申请内存，或者跨核传递时去抢一把带锁队列，光是一次跨核缓存一致性（Cache Coherence）乒乓就能吃掉四五十纳秒。

DPDK 最核心的三个数据结构——`rte_mbuf`、`rte_mempool` 和 `rte_ring`，全都是照着 64 字节缓存行抠出来的。

先看代表单个数据包的软件控制块 [`struct rte_mbuf`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/mbuf/rte_mbuf_core.h)。它把收包热路径上最常读写的元数据紧凑塞在最前面的缓存行里，后面紧跟着一段预留的头部空白区（Headroom，方便原地加封装头而不必搬数据），再往后才是实际包字节：

```text
rte_mbuf 软件元数据（按 Cache Line 对齐排布）
├── buf_addr ──────────────→ 包缓冲区的 CPU 虚拟地址（VA）
├── buf_iova ──────────────→ 包缓冲区的网卡 DMA 地址（IOVA）
├── data_off ──────────────→ 有效包头相对 buf_addr 的起始偏移（默认留出 Headroom 便于加封装头）
├── data_len / pkt_len      当前分片长度 / 整条分片链总长度（巨型帧或分散收包可跨多个 mbuf）
├── nb_segs / next          多段链式报文（Scatter-Gather）分片数与下一节点指针
├── port / packet_type      入向端口号与硬件识别出的二三四层协议类型
├── ol_flags                双向卸载标志：RX 记录硬件校验/VLAN 结果，TX 声明校验和/TSO 请求
├── hash.rss                网卡算好的 RSS 流哈希值
└── refcnt / pool           共享引用计数与释放时归还的目标 rte_mempool
```

看明白 `rte_mbuf` 的内存排布，就能给常被神化的“零拷贝（Zero-Copy）”祛祛魅。DPDK 省掉的，其实是“内核缓冲区拷到用户态缓冲区”那一次整包字节拷贝。在真实转发过程中，网卡依然要靠 DMA 把字节写进主存，CPU 也得把 `buf_addr + data_off` 所在的包头缓存行拉进 L1 Cache 解析改写。如果业务把 `mbuf` 指针转手给了另一个物理核，这行缓存的独占所有权照样要跨核迁移。

搞清楚包长什么样，下一个问题就是谁来反复供应和回收这些 `mbuf`。答案在 [`rte_pktmbuf_pool_create()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/mbuf/rte_mbuf.c) 和 [`rte_mempool_generic_get/put`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/mempool/rte_mempool.h) 里。它在启动时把整块内存切成定长对象池，并在共享底层环（Backend Ring）前面，给每个 `lcore` 单独配了一层纯私有的**每核本地缓存（Per-lcore Cache）**：

```text
申请（get）：优先从当前 lcore 的 L1 热缓存数组直接弹出（零原子指令、零跨核竞争）
             └─ 本地缓存见底时，才向共享 Backend 批量进货（Refill）；超大批量请求直走 Backend
归还（put）：优先追加回当前 lcore 本地缓存
             └─ 本地缓存触顶溢出时，才把较冷的一半批量冲刷（Flush）回共享 Backend
```

有了这层本地数组，99% 以上的收包补洞与发包释放根本碰不到共享头尾指针，几乎消掉了原子指令争用。不过使用这套两级池有两个工程边界得留神。

第一，空闲 `mbuf` 可能零散滞留在其他核的本地缓存里。遇到某个核去共享池领对象返回 `-ENOENT` 时，全局未必真的耗尽了，往往只是对象卡在空闲核手里没冲刷回来。第二，**NUMA 亲和性非常关键**。调用 `rte_pktmbuf_pool_create(..., socket_id)` 时，网卡所挂的 PCIe Root、轮询该队列的 `lcore`、描述符环和 `mempool` 必须落在同一个 NUMA 节点上；一旦错配，每次收发都要变成昂贵的跨 Socket 远端访存。

如果业务确实需要把 `mbuf *` 指针从一个核交给另一个核，就轮到无锁环形队列 [`struct rte_ring`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/ring/rte_ring_core.h) 出场了。如果生产者和消费者的进度指针挨在同一个 64 字节缓存行里，两边各自改自己的字段也会把整条缓存行扯来扯去，这叫伪共享（False Sharing）。所以 `rte_ring` 先用填充字节把生产者和消费者状态隔在不同缓存行里，再用单调递增的无符号 32 位整数配合位掩码回绕来定位槽位。

在默认的多生产/多消费（MP/MC）模式下，无锁入队不是一条 CAS 指令就能搞定的，而是严谨的**三段式发布协议**：

```text
1. 预留区间（Reserve head）：多个生产者通过 CAS 竞争推进 prod.head，各自领走一段独占槽位区间；
2. 写入指针（Write slots） ：各生产者并发把 mbuf 指针写进自己领到的数组槽位；
3. 顺序发布（Publish tail）：严格按前序区间完成的先后顺序，用 Release 语义推进 prod.tail！
```

为什么第三步一定要等排在前面的生产者写完，才能推公共的 `prod.tail`？道理很简单：假设后到的生产者跑得快，抢先越级推了 `tail`，消费者通过 Acquire 语义看到新 `tail` 就会把前面还没填好的空槽位当成有效指针读走，马上引发野指针崩溃。

这也反过来说明了拓扑选型的价值。只要业务明确是“单核生产、单核消费”，就应该显式开 **SP/SC** 模式，把第一步的 CAS 和第三步的自旋等待直接省掉。反过来，如果在线程数超过物理核数（超额订阅）的场景下多核抢同一个环，则可以考虑 `RTS` 或 `HTS` 同步变体，避免被切走的慢线程卡住整条尾指针。

---

## 四、走进 PMD 收发热循环：`ethdev` 分派与 `ixgbe` 内存序协议

底座搭好之后，就能看真实的数据面主循环了。翻开官方最小骨架 [`examples/skeleton/basicfwd.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/examples/skeleton/basicfwd.c)，里面配了 1024 个收发描述符、8191 个 `mbuf`、大小 250 的每核缓存和 32 包 `burst`。整条数据面主循环缩到只剩四步：`rte_eth_rx_burst` 收一批包，做业务处理，`rte_eth_tx_burst` 发出去，最后把没发出去的包显式释放。

`rte_eth_rx_burst` 是面向所有网卡的通用接口，按理说多一层抽象就会多一层开销，它为什么能跑得这么快？点开 [`rte_ethdev.h`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/ethdev/rte_ethdev.h) 的内联实现，再对照 [`ethdev_private.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/ethdev/ethdev_private.c) 中的 `eth_dev_fp_ops_setup()`，答案就在这三行里：

```c
p = &rte_eth_fp_ops[port_id];
qd = p->rxq.data[queue_id];
nb_rx = p->rx_pkt_burst(qd, rx_pkts, nb_pkts);
```

设备在控制面启动时，就已经把所有硬件分支都提前算完了。它会先检查当前有没有开分片（Scatter）、大包合并（LRO）或复杂卸载，再看宿主机 CPU 支持哪档 SIMD 向量宽度。确认完条件后，代码在标量（Scalar）、批量（Bulk）和 SSE / AVX2 / AVX-512 向量路径里挑出最短的收发函数（见 `ixgbe_set_rx_function` 与 `ixgbe_set_tx_function`）。随后，这个专用函数指针连同队列私有指针一起，被拷进缓存行对齐的紧凑数组 `rte_eth_fp_ops` 里。到了热循环中，CPU 既不用去解引用庞大的设备配置结构体，也不用每收一个包都跑一遍 `if/else` 能力判断。

顺着这个函数指针跳进 [`ixgbe_rxtx.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/net/intel/ixgbe/ixgbe_rxtx.c)，能看到 `ixgbe_dev_rx_queue_setup()` 给每个队列准备了一套**双环结构**。一张是给 CPU 看的软件环，存着 `rte_mbuf *` 指针；另一张是通过 DMA 一致性内存划出来给网卡看的硬件描述符环，存着 `IOVA`，旁边再挂上指向 MMIO 尾指针寄存器 `RDT` 的地址。

把上一节的 `rte_mempool` 每核缓存和 `ixgbe` 收发双环连在一起，就能看到稳态转发下的全貌。一个 `rte_mbuf` 全程不需要动态内存分配，沿着下面这个闭环周而复始地流转：

![DPDK rte_mbuf 零动态分配收发环生命周期](/images/diagrams/sys-dpdk-mbuf-ring-cycle.svg)

先沿着闭环前半程看通用标量收包函数 `ixgbe_recv_pkts()`。驱动先检查硬件描述符的状态字，确认完成位 `DD`（Descriptor Done）已经被网卡置位，并跨过 Acquire 读屏障。接着从本核缓存弹出一个新的空 replacement `mbuf`，与软件环里装满数据的旧 `mbuf` 原地互换，把新 `mbuf` 的 `IOVA` 写进硬件描述符并清零状态位。然后驱动根据描述符写回的字段，填好旧 `mbuf` 的 `pkt_len / data_len / RSS hash / ol_flags` 并收入 `rx_pkts[]`。等归还的空闲描述符攒够阈值后，再写一次 `RDT` MMIO 门铃，成批交还给网卡。

收包路径上立着**两条不能破的不变量**：

1. **先确认 `DD` 完成并过读屏障，再读其余元数据**：网卡 DMA 写包载荷、写回描述符长度与置位 `DD` 是异步推进的。缺少内存序约束时，CPU 可能乱序预读到旧长度或半截元数据，上层就会拿到坏包。
2. **先补好新空包，再把描述符还给网卡**：绝不能先把描述符还给硬件再去申请内存。万一此刻 `mempool` 耗尽申请失败，驱动必须停在当前槽位并累加 `rx_mbuf_alloc_errors`。宁可队列写满后在网口丢包，也绝不能让网卡往仍在软件手里的缓冲区或悬空地址里写 DMA。

再沿着后半程看发包函数 `ixgbe_xmit_pkts()`，所有权交接和内存屏障方向正好镜像反过来。如果空闲发送描述符低于清理阈值，驱动先去扫描标了 `RS`（Report Status）锚点的 `DD` 完成位，调 `tx_free_bufs` 把网卡已经发完的一批旧 `mbuf` 退回本核 `mempool` 热缓存。接着驱动逐个遍历待发送的 `mbuf` 或分片链。如果开启了新的 Checksum / TSO / VLAN 卸载参数，就先插一条额外的上下文描述符（Context Descriptor）。随后逐段填入各分片的 `IOVA` 与长度，在末段标上 `EOP`（End of Packet），再按清理步长标上 `RS`。最后立一道 `rte_wmb()` 写内存屏障，写 `TDT` MMIO 门铃，通知网卡顺着新尾指针启动 DMA 发送。

发包路径同样守着**两条不能破的不变量**：

1. **按门铃前必须先立 `rte_wmb()` 写屏障**：要确保主存里描述符的 `IOVA`、长度和标志位已经全部落定并对 PCIe 设备可见，之后才能写 `TDT`。否则网卡顺着新尾指针直接拉走半成品描述符，轻则发出错乱字节，重则触发 IOMMU 越界故障。
2. **以返回值 `nb_tx` 为界切分 `mbuf` 所有权**：`rte_eth_tx_burst(port, q, pkts, nb_pkts)` 返回 `nb_tx` 那一刻，前 `0 .. nb_tx-1` 个包正式归 PMD 管。应用不能再碰它们的内存，否则会和正在读主存的网卡 DMA 撞车；等网卡发完置位后，后续发包循环会自动把它们退回池里。至于没挤进发送环的尾部 `nb_tx .. nb_pkts-1` 个包，**仍由应用自己负责**，要么重试，要么像 `basicfwd` 那样立刻调 `rte_pktmbuf_free` 释放。漏写这几行，一旦遇到突发拥塞，整个 `mempool` 很快就会漏光。

顺带提一个容易踩的坑：硬件卸载并不是“能开就全开”。启用复杂的分段或隧道卸载，往往需要额外插入上下文描述符，甚至会迫使发送队列从最快的 AVX 向量路径退回通用标量路径，最终未必更划算。

---

## 五、横向扩展、批处理摊销与硬件流表下推

单核单队列跑顺之后，下一个现实问题就是怎么把吞吐扩展到几十个核和百 G 线速。

第一层靠网卡自带的硬件分流能力 **RSS（Receive Side Scaling）**。在 [`ixgbe_rss_configure()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/net/intel/ixgbe/ixgbe_rxtx.c) 和 [`ixgbe_dev_rss_reta_update()`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/net/intel/ixgbe/ixgbe_ethdev.c) 里，软件会给网卡下发一把哈希密钥和参与计算的字段掩码（例如 IPv4/IPv6 源目地址与 TCP/UDP 端口）。网卡收包时顺手算出 Toeplitz 哈希，取低位查重定向表（RETA），把不同连接直接 DMA 到各自的硬件 RX 队列。这样绑在不同队列上的 `lcore` 就能互不干扰地并行消费。当然，静态哈希挡不住业务倾斜：遇到打满带宽的少数“大象流”，或者隧道外层五元组全一样的流量，单个队列还是会被打爆。

拿到多队列之后，软件架构通常要在 **Run-to-Completion（RTC，一核到底）** 和 **Pipeline（跨核流水线）** 之间做选择：

```text
Run-to-Completion（如 l2fwd）：
  RXQ 0 → Core 0：收包 → 解析 → 查表更新 → 发包（全程不跨核，L1/L2 Cache 最热，延迟最低）

Pipeline（经 rte_ring 串联）：
  RX Core → rte_ring → Worker Cores（重度加解密/复杂规则）→ rte_ring → TX Core
```

只要单包处理耗时比较均匀、流状态也能跟着 RSS 分区留在本地，像 [`l2fwd`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/examples/l2fwd/main.c) 那样的 RTC 往往是第一选择。只有某一步计算特别重且无法均摊，或者确实需要独立扩缩容与保序重组时，才值得付 `rte_ring` 入队出队和缓存行跨核搬运的账单去拆流水线；一旦拆开，还得事先定好下游环满时谁来丢包、谁来释放。

无论选 RTC 还是 Pipeline，你都会看到大家不约而同把 `BURST_SIZE` 设在 `32` 上下，既不用 `1`，也不用 `4096`。原因算一下单包均摊成本就很清楚。记每次收发调用的固定开销为 \(C_f\)（包括函数跳转、读写头尾状态、内存屏障、按一次 PCIe MMIO 门铃和内存池批量补货），逐包解析处理开销为 \(C_p\)，批次大小为 \(N\)，平均每个包的成本大致是：

$$C_{\text{packet}} \approx \frac{C_f}{N} + C_p$$

当 \(N = 1\) 时，每个包都要单独按一次 PCIe MMIO 门铃，CPU 大把时间都耗在总线等待上。把 \(N\) 拉到 `16` 或 `32`，固定开销 \(C_f\) 立刻被摊薄二三十倍；而且紧凑的批处理循环刚好能吃上编译器循环展开、指令预取（Prefetch）和 SIMD 向量化的红利。可如果把 \(N\) 继续拉到几百上千，反作用就会出来。先到的包只能在队列里干等凑批，尾延迟（Tail Latency）跟着变差。同时铺开成百上千个 `mbuf`，还会把只有 32–48 KiB 左右的 L1 Data Cache 直接挤爆。

所以用官方 `app/test-pmd`（`io` / `mac` / `csum` 等模式）做实机定标时，最稳的做法是每次只调一个变量，按下面五个维度交叉摸底：

| 实验控制维度 | 典型扫描梯度 | 核心观测指标与瓶颈信号 |
| --- | --- | --- |
| **包长（Packet Size）** | `64 / 128 / 512 / 1500 B` | 64B 小包测每秒包数（Mpps）与描述符瓶颈；1500B 大包测 PCIe 与链路带宽上限 |
| **批大小（Burst）** | `1 / 8 / 16 / 32 / 64` | 单包周期数（Cycles/pkt）、P99 转发尾延迟、队列丢包率 |
| **队列与核数** | `1 / 2 / 4 / 8` | 多核线性扩展比、RSS 队列计数倾斜度、共享表锁争用 |
| **NUMA 放置** | 本地核/远端核 × 本地池/远端池 | `numastat` 跨节点流量、`perf stat/c2c` LLC Miss 与跨 Socket 互连带宽 |
| **硬件卸载与流表** | Checksum / TSO / `rte_flow` 开关 | PMD 实际选中的收发函数变体、CPU 周期节省量 vs 网卡侧吞吐拐点 |

比固定功能卸载再往前走一步，是把“匹配—动作（Match-Action）”过滤规则直接下推给网卡。在 [`rte_flow`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/lib/ethdev/rte_flow.c) 里，控制面调 `rte_flow_validate / rte_flow_create`，由 `dev_ops.flow_ops_get` 翻译成具体网卡的硬件流表项或固件规则。命中规则的报文还没跨过 PCIe 进主机内存，就能在网口直接丢弃（Drop）、打标（Mark）、计数或定向导流（Queue/RSS）。SmartNIC/DPU 和 GPUDirect RDMA 也是顺着同一条思路，把虚拟交换或显存直通继续往外搬。

不过在生产里用 `rte_flow` 要多留个心眼。`rte_flow` 统一的只是 C 语言接口语法，不同型号网卡底层能跑通的匹配组合差距很大。上线前一定要核实三件事：硬件表项容量、每秒规则下发速率（Rule Insertion Rate），以及硬件表写满后回退到软件慢路径时的一致性语义。

---

## 六、架构对照：`XDP/AF_XDP` 选型边界与向量化数据库同构性

用 DPDK 接管整张物理网卡威力很大，代价也不小：原来的 Linux 路由、容器网络和运维工具链全得绕开或重做。那有没有折中办法，既想要快路径，又想保住 Linux 内核生态？

这就是内核演进出 **XDP 与 `AF_XDP`** 的原因。XDP 允许在网卡驱动刚收到包、还没来得及分配笨重 `sk_buff` 的那一刻，原地跑一段 eBPF 程序做高速丢包或重定向。`AF_XDP` 更进一步，在内核和用户态之间划出共享内存区 UMEM，配齐 RX / TX / FILL / COMPLETION 四条无锁环，把报文直接递给用户态套接字。其实两边根本不是水火不容的阵营：DPDK 源码里就内置了 [`net_af_xdp` PMD](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/drivers/net/af_xdp/rte_eth_af_xdp.c)，既支持从 UMEM 拷贝进 `mbuf` 的兼容模式，也支持直接把 `mempool` 内存注册为 UMEM 的零拷贝模式。

选原生 PCI/VFIO PMD 还是选 Linux XDP / `AF_XDP`，主要看下面五个边界怎么权衡：

| 对比维度 | 原生 PCI/VFIO PMD 的 DPDK | Linux XDP / `AF_XDP` |
| --- | --- | --- |
| **硬件所有权** | 用户态进程独占整张网卡（或 SR-IOV VF）队列 | 内核网卡驱动继续管硬件，按队列/规则分流给用户态 |
| **内核生态融合** | 绕开内核协议栈；路由、ARP、控制面与容器网络需自建或旁路同步 | 原生复用 Linux 路由表、Namespace、cgroup 与 eBPF 可观测工具链 |
| **零拷贝条件** | DMA 直写 `mbuf` 大页是原生基础模型 | 依赖具体内核网卡驱动支持 `AF_XDP` Zero-Copy 模式，否则退回内存拷贝 |
| **CPU 消耗模型** | 常态化独占绑核 100% 忙轮询（也可配合中断休眠混合模式） | 可按负载在软中断驱动与 `SO_PREFER_BUSY_POLL` 之间灵活权衡 |
| **典型适用场景** | 独立硬件网关、电信 NFV、极致吞吐虚拟交换与专用存储目标端 | 云原生容器节点、DDoS 早期清洗、需与内核 TCP/IP 共存的渐进加速 |

整理完这些网络快路径设计后，我顺手把它们和自己平时打交道的列式向量化数据库内核摆在了一起。两个看起来毫不相干的领域，面对同一堵现代 CPU 与内存墙，居然写出了几乎一模一样的解法：

| DPDK 网络快路径 | 向量化数据库执行引擎 | 底层共同解决的物理矛盾 |
| --- | --- | --- |
| 单个 `packet` | 单行元组 `Tuple / Row` | 最小逻辑处理单元；逐个虚函数调用分派开销无法承受 |
| `rx_burst / tx_burst`（如 32 包） | 向量化批处理 `VectorBatch`（如 1024/2048 行） | 用紧凑循环摊薄函数调用、分支跳转与门铃/状态机固定成本 |
| 硬件 `RX Queue` | 数据输入分片 `Partition / Morsel` | 消除共享输入锁，让单个工作线程无竞争连续消费 |
| `RSS + RETA` 哈希分流 | `Hash Partition / Shuffle` | 按键值哈希把相同流/分组路由到固定工作核本地聚合 |
| `rte_mbuf`（元数据与载荷分离） | 列块描述符 / `Selection Vector` | 热循环只扫紧凑元数据与有效行号，推迟笨重的宽载荷搬运 |
| `rte_mempool` 每核缓存 | 算子内存池 `Arena / Thread Cache` | 避开通用分配器锁争用与碎片，保障释放路径确定性 |
| `rte_ring` 跨核无锁环 | 流水线 `Exchange Buffer` | 解耦异构执行阶段，同时引入排队背压与跨核缓存迁移账单 |
| 启动期选定 `rte_eth_fp_ops` 回调 | 编译期/计划期算子特化与 JIT Codegen | 把类型、空值与硬件 SIMD 能力分支踢出数据面最内层循环 |
| `lcore` 绑核与本地大页池 | NUMA 感知调度与 Buffer Pool 绑核 | 守住 L1/L2/LLC 局部性，避免跨 Socket 内存总线拥塞 |
| `rte_flow` 硬件流表过滤 | 存储层谓词下推（Predicate Pushdown / Min-Max） | 在数据跨过 PCIe 或网络进入主 CPU 前就地丢弃无关流量 |

数据库火山模型每次 `Next()` 只吐一行，好比在 DPDK 里把 `BURST_SIZE` 设成 `1`。而向量化引擎在生成物理计划阶段就把类型特化算子选定，和 `ethdev` 在端口启动时把 AVX2 收包函数填进 `rte_eth_fp_ops`，背后的工程直觉完全一样：尽量把控制分支和抽象成本推到热循环外面去。

---

## 七、十条核心不变量、源码阅读地图与七步实验路线

合上源码之前，把前面反复踩到的内存序、所有权和硬件边界收拢成十条系统不变量。线上快路径一旦出问题，按这十条逐项排查，往往比盲目调参数快得多：

1. 硬件描述符里填的永远是 `IOVA`，绝不是软件指针 `rte_mbuf *`；
2. CPU 靠 `VA` 读写包头与元数据，网卡靠 IOMMU 将 `IOVA` 安全翻译到同一物理页 `PA`；
3. **RX 先看完成位再读内容**：观察到描述符 `DD` 置位并跨过 Acquire 屏障后，才能读取网卡写回的长度与校验字段；
4. **RX 先补新包再交门铃**：把新空 `mbuf` 的 `IOVA` 填回描述符之前，绝不能推进 `RDT` 尾指针把槽位还给网卡；
5. **TX 先刷写屏障再按门铃**：描述符全部写妥后必须执行 `rte_wmb()`，随后才能写 `TDT` MMIO 寄存器通知网卡；
6. **TX 按返回值切分所有权**：`rte_eth_tx_burst` 接受的前 `nb_tx` 个包归 PMD 异步回收，剩余未接受的包必须由调用方自行释放或重发；
7. **`rte_ring` 顺序可见性**：多生产者入队必须先写妥槽位指针，再按预留先后顺序用 Release 语义推进 `tail`；
8. **队列独占与 NUMA 同域**：单个收发队列优先绑定唯一 `lcore` 无锁轮询，且队列、核心、`mempool` 与业务流表同处网卡所在的 NUMA 节点；
9. **能力声明不等于实际快路径**：网卡支持某项 Offload、应用开了对应标志，以及 PMD 最终选中的是向量路径还是标量慢路径，三者要分开核实；
10. **脱离丢包与尾延迟谈吞吐没有意义**：做任何优化都要同时盯住 `rx_missed_errors`、`rx_mbuf_alloc_errors`、队列倾斜度、P99 延迟和每包 CPU 周期数。

如果准备自己通读一遍 DPDK 源码，最不建议一上来就钻进 `lib/eal` 几万行的平台兼容代码里。我自己的顺手路线是以最小骨架 [`examples/skeleton/basicfwd.c`](https://github.com/DPDK/dpdk/blob/d55ccd4e6de64e3f797f60de9e81f1d60f849775/examples/skeleton/basicfwd.c) 为起点，顺着收发调用一层层往下剥：

```text
examples/skeleton/basicfwd.c（抓住端口初始化与 RX/TX/Free 闭环）
  → lib/ethdev/rte_ethdev.h + ethdev_private.c（看 rte_eth_fp_ops 快路径分派）
  → lib/mbuf + lib/mempool + lib/ring（看缓存行布局、每核缓存与三阶段无锁环）
  → drivers/net/intel/ixgbe/ixgbe_rxtx.c（精读一个真实 PMD 的双环、屏障与门铃协议）
  → drivers/bus/pci + lib/eal/linux/eal_vfio.c + eal.c（回看设备探测、大页与 IOMMU 映射）
  → RSS / rte_flow / app/test-pmd（扩展到多核分流、硬件规则下推与压测矩阵）
```

手头要是有带独立测试网口的 Linux 机器（切记别把远程 SSH 管理口解绑了），可以按下面七步把纸面推导变成实机手感：

| 阶段 | 动手实验与验证重点 |
| --- | --- |
| **Step 1：摸清物理拓扑** | 跑 `lspci -nn -vv` 与 `numactl --hardware`，画清测试网卡的 BDF 号、所属 PCIe Root 与本地 NUMA 节点基线。 |
| **Step 2：打通大页与 VFIO** | 检查 `/proc/meminfo` 大页预留、IOMMU 分组与 `dpdk-devbind.py --status`，单步跟一遍 `rte_eal_init()` 建立 `VA/IOVA` 映射的现场。 |
| **Step 3：跑通最小所有权闭环** | 改写 `basicfwd` 实现 `RX → 交换源目 MAC → TX`，人为构造发送环打满场景，验证未接受尾部 `mbuf` 的释放逻辑零泄漏。 |
| **Step 4：解剖缓存与无锁环** | 打印多段巨型帧 `mbuf` 的 `pkt_len / data_len / nb_segs`，调节 `mempool` 本地缓存大小并用 `perf` 对比 `rte_ring` 在 MP/MC 与 SP/SC 下的周期开销。 |
| **Step 5：NUMA 2×2 与流水线对照** | 在 `l2fwd` 上做“本地/远端核 × 本地/远端内存池” 2×2 对照实验，观测跨 Socket 带宽惩罚；再搭一条 `rte_ring` 双阶段流水线与 RTC 对比延迟。 |
| **Step 6：卸载路径与 `rte_flow`** | 用 `testpmd` 切换 `io / mac / csum` 模式，通过符号栈确认开启复杂 Offload 前后选中的具体 RX/TX 函数变体，并下发一条 `rte_flow` 硬件丢包/导流规则核对网卡计数器。 |
| **Step 7：端到端剖析一块主力 PMD** | 对照目标生产网卡（`mlx5`、`ice` 或 `ixgbe`），采集满载下的火焰图与 `Cycles/packet` 拆解，将代码热点精确对应回描述符读写与缓存未命中位置。 |

### 延伸参考资料

- [DPDK 官方源码仓库（锚定快照）](https://github.com/DPDK/dpdk/tree/d55ccd4e6de64e3f797f60de9e81f1d60f849775)
- [DPDK Programmer's Guide](https://doc.dpdk.org/guides/prog_guide/) · [Linux Getting Started Guide](https://doc.dpdk.org/guides/linux_gsg/)
- [DPDK Sample Applications User Guides](https://doc.dpdk.org/guides/sample_app_ug/) · [`testpmd` Application User Guide](https://doc.dpdk.org/guides/testpmd_app_ug/)
- [Linux Kernel `AF_XDP` Documentation](https://docs.kernel.org/networking/af_xdp.html)

---

> **源码基线说明**：文中的源码路径与实现细节固定在官方仓库 `DPDK/dpdk` 提交 [`d55ccd4`](https://github.com/DPDK/dpdk/commit/d55ccd4e6de64e3f797f60de9e81f1d60f849775)（对应 `26.11.0-rc0` 开发主干快照，位于 `v26.07` 之后第 8 个提交）。分析主线以 Linux EAL、PCI/VFIO 总线驱动与 Intel `ixgbe` PMD 为例；切换到 `mlx5`、`ice` 等其他网卡时，具体描述符布局与硬件卸载边界需对照对应 PMD 源码核实。
