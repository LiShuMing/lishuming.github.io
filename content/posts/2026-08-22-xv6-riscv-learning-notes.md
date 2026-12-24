---
title: "源码｜RISC-V xv6 内核：启动、调度、中断与分页"
slug: "xv6-riscv-learning-notes"
aliases:
  - "/2026/08/22/源码risc-v-xv6-启动调度中断与分页源码学习笔记/"
date: 2026-08-22T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 操作系统与内核
tags:
  - xv6
  - RISC-V
  - WSL
  - QEMU
  - GDB
  - 操作系统
description: "在 x86_64 WSL2 上构建和运行 xv6-riscv，结合本地开发环境改造、失败诊断与源码阅读，梳理启动、调度、中断和 Sv39 分页机制。"
draft: false
toc: true
math: false
---

在 WSL2 里敲下 `make qemu`，终端不到一秒就会滚出 `xv6 kernel is booting` 和熟悉的 `$ ` 提示符。可如果把画面倒回到 CPU 刚通电复位的那一刻，机器里其实什么抽象都没有：没有进程，没有虚拟内存，甚至连调用一个普通 C 函数的条件都不具备。程序计数器（PC）孤零零地停在物理地址 `0x80000000`，所有寄存器都处在权限最高的机器态（Machine Mode），栈指针 `sp` 里装的还是毫无意义的旧值。

我这次重读 MIT 的 `xv6-riscv` 源码，没有按目录逐个文件背模块，而是顺着这条真实的硬件控制流往下追。一路走下来，真正卡住理解的其实只有三个很具体的问题：裸机连合法的栈都没有，第一行 C 代码是怎么跑起来的，又凭什么把权限一步步降到用户态？用户态写个 `while(1);` 死循环死占着 CPU 不放时，不在运行的内核靠什么硬件机关抢回控制权？同一个虚拟地址在不同进程眼里指向不同的物理内存，偏偏在切换页表的刹那，CPU 接着取下一条指令为什么不会踩空崩溃？

把这三个问题放到寄存器、栈指针、控制状态寄存器（CSR，CPU 用来读写硬件状态与开关特性的专用槽位）和三级页表的每一次易手上逐个核对，整座内核的骨架就自然浮出来了。

---

## 一、从 `0x80000000` 到首个 Shell：两次“伪造返回”驱动的冷启动

执行 `make qemu` 拉起 xv6 时，QEMU 会模拟出一块 RISC-V `virt` 开发板，配了 128 MiB 物理内存和 3 个硬件线程（`hart`，对应 `-smp 3`）。每个 `hart` 都可以理解成一颗独立取指的物理核执行单元。命令里加上 `-bios none` 跳过外部固件，链接脚本 `kernel/kernel.ld` 直接把内核镜像装到物理地址 `0x80000000`，三颗 `hart` 同时从这里开始取指。

从裸机复位到屏幕上打出第一个 `$ ` 提示符，执行流要依次穿过三层硬件特权级。最底层是权限不受限制的机器态（M-mode），供固件和最底层硬件初始化使用；中间是操作系统内核常驻的监管态（S-mode）；最外层则是受页表和指令约束的用户态（U-mode）：

![xv6-riscv 冷启动特权级跃迁：从 0x80000000 裸机复位到用户态 /init](/images/diagrams/aug-sys-xv6-boot-modes.svg)

### 1. `entry.S`：给每个物理核划出第一块 4 KiB 栈

内核的第一行代码必须写成汇编，原因很直接。C 编译器一进函数体，就会生成向栈上保存返回地址和局部变量的指令；没有合法的 `sp`，第一条访存就可能踩坏未知物理内存。`kernel/entry.S` 的核心逻辑只有寥寥几行：

```asm
la   sp, stack0
li   a0, 1024*4
csrr a1, mhartid
addi a1, a1, 1
mul  a0, a0, a1
add  sp, sp, a0
call start
```

这时候分页尚未开启，所有地址都是实打实的物理地址。由于 3 个 `hart` 同时执行这段代码，共用一个栈肯定会互相踩烂栈帧。代码先通过 `csrr` 读出硬件只读寄存器 `mhartid`（编号 `0, 1, 2`），在全局字节数组 `stack0` 里为每颗核切出一段互不重叠的 4096 字节空间。因为栈向低地址生长，`sp` 必须指向各自区间的顶端，也就是 `stack0 + (mhartid + 1) * 4096`。栈站稳脚跟之后，一条 `call start` 把返回地址写进 `ra`，执行流这才正式踏进 C 语言世界。

### 2. `start.c`：借 `mret` 实施第一次“伪造返回”降权

进了 `start()` 以后，CPU 依然处于无所不能的 M-mode。可现代内核为了利用硬件分页保护与中断委托机制，主体逻辑都运行在次一级的 S-mode。有意思的是，RISC-V 并没有一条叫“向下跳进监管态”的普通跳转指令。想体面地降权，标准做法是**伪造一次从异常返回的现场，再执行机器态异常返回指令 `mret`**。

在 `kernel/start.c` 的 `start()` 函数里，每个 `hart` 都会依次完成这组硬件握手：

- 把 `mstatus` 寄存器的 `MPP`（Machine Previous Privilege）字段写成 `S-mode`，相当于告诉硬件“刚才我是从监管态陷入进来的”。
- 把 C 函数 `main` 的入口地址塞进机器态异常程序计数器 `mepc`，指定返回之后该跳去哪里继续取指。
- 把页表根寄存器 `satp` 清零暂时关闭分页。接着配置物理内存保护（PMP，M-mode 用来约束下级权限可访问物理范围的机制），放行 S-mode 访问全部物理空间，再通过 `medeleg` 和 `mideleg` 把绝大多数同步异常与中断委托给 S-mode 处理。
- 在 `timerinit()` 中写入 `stimecmp = r_time() + 1000000` 并打开 `MIE_STIE`，埋下时间片抢占的第一颗定时闹钟；随后把 `mhartid` 存进 `tp` 寄存器，方便内核随时通过 `cpuid()` 识别自己在哪个核上运行。

所有寄存器铺垫完毕，一行内联汇编 `asm volatile("mret")` 落地。硬件原子地把特权级降为 S-mode，顺手把 PC 拨向 `main()`。

### 3. `main.c` 到 `/init`：多核屏障与第二次“伪造返回”

三颗核一脚踏进 `kernel/main.c`，首先得解决多核分工问题。物理页空闲链表（`kinit`）、内核页表（`kvminit`）、进程数组（`procinit`）、磁盘与块缓存都是全局共享结构，绝不能初始化三次，因此整段初始化只交给 `hart 0` 一人包揽：

```c
if(cpuid() == 0){
  consoleinit();
  printfinit();
  kinit();            // 回收内核末尾 end 到 PHYSTOP 的空闲物理页
  kvminit();          // 构建内核直接映射页表
  kvminithart();      // 写 satp 并执行 sfence.vma，正式开启 Sv39 分页！
  procinit();
  trapinit();
  trapinithart();     // 将 stvec 指向 kernelvec
  plicinit();
  plicinithart();
  binit();
  iinit();
  fileinit();
  virtio_disk_init();
  userinit();         // 捏造出系统中第一个 RUNNABLE 进程
  __sync_synchronize();
  started = 1;
}
```

倒数第二行的内存屏障 `__sync_synchronize()` 很容易被忽略，但它防着一个真实的并发风险。在弱内存序架构下，写内存对其他核可见的顺序未必严格跟代码一致。如果少了这道屏障，`hart 1` 和 `hart 2` 可能先在缓存里看到 `started == 1` 就冲出等待循环，此时 `hart 0` 对内核页表或 `proc[]` 数组的写入却还没同步到位。穿过屏障之后，其余两颗核只需各自调用 `kvminithart()`、`trapinithart()` 和 `plicinithart()` 装载本核硬件寄存器，最后三颗核殊途同归，一头扎进永不返回的 `scheduler()`。

顺着这条线往下想，很快会冒出一个疑问：`userinit()` 捏出来的第一个进程从来没在 CPU 上跑过，调度器怎么把它启动起来？答案依然是伪造返回现场。`allocproc()` 在分配进程槽位时，刻意写下了两行关键赋值：

```c
memset(&p->context, 0, sizeof(p->context));
p->context.ra = (uint64)forkret;
p->context.sp = p->kstack + PGSIZE;
```

等某颗核上的 `scheduler()` 扫到这个处于 `RUNNABLE` 状态的初始进程，就会调 `swtch` 换上它的 `context`。`swtch` 末尾执行 `ret` 时，CPU 顺着预设好的 `ra` 第一次跳进内核函数 `forkret()`，在那里完成依赖进程睡眠机制的文件系统初始化与根程序加载。紧接着控制流走 `prepare_return() -> userret`，把预先填进 `trapframe` 的 ELF 入口地址与用户栈恢复出来，最后靠一条监管态返回指令 `sret` 降权进入 U-mode，跑起 `/init` 并拉出交互式 `sh`。

---

## 二、强行夺回 CPU：跳板页、双现场与 `swtch` 对称切栈

现在 `/init` 派生的用户进程已经在 U-mode 下跑起来了。假设某个用户程序写了个纯算术死循环 `while(1);`，既不发系统调用，也不主动睡眠。已经把执行权交出去的内核，靠什么把它从 CPU 上拉下来？

答案藏在硬件定时器和两套彼此独立的寄存器保存区（`trapframe` 与 `context`）的接力配合里。下面这张全链路控制流图串起了从用户态陷入、内核分发到跨栈切换的每一步。如果想把两条路径分开对照，可以点开[交互式陷阱与上下文切换路径视图](/diagrams/aug-sys-xv6-trap-swtch.html)，在右上角切换“时钟抢占切换路径”与“系统调用/缺页直返路径”：

![xv6-riscv 跨态陷阱、时钟抢占与双栈上下文切换全链路](/images/diagrams/aug-sys-xv6-trap-swtch.svg)

### 1. 硬件只做最小动作，剩下全靠 `trampoline.S` 走钢丝

在 RISC-V 硬件里，有一只单调递增的 `time` 计数器。只要它追平 `start.c` 设下的 `stimecmp` 阈值，无论用户进程愿不愿意，CPU 都会在两条指令之间强制触发一次监管态时钟中断（Supervisor Timer Interrupt）。

不过 RISC-V 硬件在陷入时非常克制。它不会替软件把 32 个通用寄存器压栈，也不会自动切换页表 `satp` 或栈指针 `sp`，因为硬件认为在每次陷阱里强行写内存既慢又缺乏灵活性。陷入发生时，硬件只原子地干四件事：

1. 把被打断的那条用户指令地址存进 `sepc`。
2. 把中断原因写入 `scause`（时钟中断对应 `0x8000000000000005L`）。
3. 在 `sstatus` 里记下陷入前的特权级（U-mode）并关闭 S-mode 中断。
4. 将当前特权级切到 S-mode，然后把 `pc` 直接设为 `stvec` 指向的 `trampoline.S:uservec`。

走到 `uservec` 第一条指令时，处境其实很惊险。此时特权级虽然切到了 S-mode，但 `sp` 里装的仍是不可信的用户栈地址，31 个通用寄存器里全都是用户态现场，连一个空闲临时寄存器都腾不出来；更棘手的是，`satp` 里挂着的依然是用户页表。

xv6 是怎么在钢丝上把这套现场换过来的？整个动作分三步接力：

- **借 `sscratch` 腾出第一个落脚寄存器**：进用户态前，`prepare_return()` 早就把该进程 `trapframe` 的虚拟地址藏进了专用交换寄存器 `sscratch`。`uservec` 第一条指令跑 `csrrw a0, sscratch, a0`，把用户的 `a0` 暂存进 `sscratch`，同时让 `a0` 拿到 `trapframe` 基址，随后一口气把全部 32 个用户寄存器妥妥存进 `p->trapframe`。
- **切上内核栈与内核页表**：用户现场保住后，代码从 `trapframe` 预设槽位读出该进程专属的内核栈顶赋给 `sp`，再读出物理核编号赋给 `tp`。接着把内核根页表写进 `satp`，并执行 `sfence.vma` 刷新快表（TLB，缓存虚实地址翻译结果的硬件加速表）。
- **靠跳板页保住取指不踩空**：`csrw satp` 改掉页表后的下一拍，CPU 要去取 `PC + 4` 处的指令，为什么不会触发页错误崩溃？因为 xv6 在构建每一张用户页表和全局内核页表时，都把同一页物理 `trampoline` 代码映射到了完全相同的最高虚拟地址 `TRAMPOLINE`，并且不置 `PTE_U` 位，防止用户态触碰或篡改。页表在脚下抽换掉了，新旧两张地图上 `PC + 4` 这个虚拟坐标指向的仍是同一块物理机器码，控制流得以平稳跨进 C 函数 `usertrap()`。

### 2. 为什么需要 `trapframe` 和 `context` 两套现场？

初读 `kernel/proc.h` 时，我最先犯迷糊的问题就在这里：既然 `p->trapframe` 已经保存了整整 32 个寄存器，为什么 `struct proc` 里还要再塞一个 14 寄存器的 `p->context`？

把一次时钟抢占的后半程走完，答案就明朗了。`usertrap()` 认出 `devintr() == 2`，说明收到的是时钟中断，而 `clockintr()` 已经顺手把下一次闹钟拨到了 `r_time() + 1000000`。于是它调用 `yield()`，锁住进程把状态改回 `RUNNABLE`，再经 `sched()` 落到汇编函数 [`kernel/swtch.S`](https://github.com/mit-pdos/xv6-riscv/blob/riscv/kernel/swtch.S)：

```c
swtch(&p->context, &mycpu()->context);
```

展开看 `swtch.S` 里的 29 行汇编，逻辑其实出奇地干净：

```asm
swtch:
        sd ra, 0(a0)
        sd sp, 8(a0)
        sd s0, 16(a0)
        ...
        sd s11, 104(a0)

        ld ra, 0(a1)
        ld sp, 8(a1)
        ld s0, 16(a1)
        ...
        ld s11, 104(a1)
        ret
```

原来进程进入内核态后，沿着 `usertrap -> yield -> sched -> swtch` 一路调用下来，自己就是一段标准的 C 函数执行流，跑在专属内核栈 `p->kstack` 上。按照 RISC-V 函数调用约定（ABI），`t0-t6`、`a0-a7` 这类调用者保存寄存器（Caller-Saved）早就由编译器按需压进了 `p->kstack` 的调用帧。`swtch` 作为一个被正常 `call` 进来的函数，只要替当前内核流存下返回地址 `ra`、栈顶 `sp` 和被调用者保存寄存器 `s0-s11`（一共 14 个 64 位寄存器），就足以完整冻结住这个内核暂停点。

看懂这一步，另一个常见错觉也顺手打破了：**内核里根本不存在一个在后台跟用户进程并行运转的独立调度线程**。每颗物理核（`struct cpu`）只配有一套专属的调度栈和 `cpu->context`。当核 0 正在跑进程 A 时，核 0 的 `scheduler()` 其实正静静冻结在上一次 `swtch(&c->context, &pA->context)` 那一行里。等进程 A 被时钟中断打进内核并调用 `swtch(&pA->context, &c->context)`，硬件寄存器换回核 0 的调度栈。`scheduler()` 就像刚从普通函数里返回一样醒过来，执行下一行 `c->proc = 0`，继续扫描 `proc[]` 数组寻找下一个 `RUNNABLE` 的进程 B。

选中进程 B 后，调度器再执行 `swtch(&c->context, &pB->context)`。CPU 跳回进程 B 上次在内核里睡着的地方，沿着 `sched -> yield -> usertrap -> usertrapret` 一路倒退回 `trampoline:userret`。在那里换上进程 B 的用户页表，把进程 B 的 `trapframe` 装回 32 个通用寄存器，最后执行 `sret` 回到进程 B 被打断的那条用户指令。

现在两套保存区的分工一目了然：`trapframe` 守在用户态与内核态的城门口，保存跨特权级边界时的完整用户现场；`context` 守在内核态进程栈与调度器栈的交接处，保存两次 `swtch` 协程切换之间的内核函数暂停点。把整条链路里反复出现的三种“返回指令”摆在一起对照，xv6 的硬件控制流边界就全部串通了：

| 指令 | 特权级变化 | 状态恢复来源 | 在 xv6 中的核心使命 |
| --- | --- | --- | --- |
| `mret` | M-mode → S-mode | `mepc`（目标 PC）+ `mstatus.MPP` | 冷启动阶段从 `start()` 首次降权跳入内核 `main()` |
| `ret` | S-mode 内部平级跳转 | 通用寄存器 `ra`（配合新 `sp` 与 `s0-s11`） | 在 `swtch.S` 中完成进程内核栈与每核 `scheduler()` 栈的对称切换 |
| `sret` | S-mode → U-mode（或回 S-mode） | `sepc`（目标 PC）+ `sstatus.SPP` | 在 `trampoline:userret` 末尾完成跨态返回，恢复用户指令执行 |

---

## 三、物理页与虚拟地址解耦：Sv39 三级页表与按需缺页

理顺了控制流切换，再翻 `kalloc.c` 与 `vm.c` 里的内存管理就轻松多了。整套代码的主线只有一句话：把“批一块 4 KiB 物理内存”和“在地址空间里画一条虚拟映射”拆成两件正交的事。

### 1. 借用空闲页自身做节点的物理分配器

xv6 管理的物理 RAM 区间从内核镜像末尾符号 `end`（向上页对齐）一直延伸到 `PHYSTOP`（`0x80000000 + 128 MiB`）。既然空闲物理页里还没装任何有效数据，`kernel/kalloc.c` 干脆连额外的元数据数组都不分配，直接把每页开头的 8 个字节强转成单向链表指针 `struct run *next`：

```c
struct run {
  struct run *next;
};
```

分配时，`kalloc()` 加自旋锁从表头摘下一页，并在调试语义下填满垃圾字节 `0x05`，好让未初始化读取尽早暴露。归还时，`kfree()` 把整页填满 `0x01` 再压回表头。用户代码段、进程内核栈、管道缓冲区，乃至构成页表本身的中间目录页，全都是从这个最朴素的页池里一页页领出来的。

### 2. Sv39 硬件查表流水线与 Lazy `sbrk` 缺页闭环

在 64 位 RISC-V 上，xv6 启用的是 Sv39 分页方案。64 位虚拟地址只用低 39 位，xv6 进一步把最高虚拟地址 `MAXVA` 限制在 `1L << 38`（256 GiB），省去高位符号扩展的麻烦。

为什么页表偏偏做成三级、每级索引偏偏是 9 比特？算一笔整除账就清楚了：一页物理内存是 4096 字节，每条页表项（PTE）占 8 字节，一页正好放下 `4096 / 8 = 512`（即 `2^9`）个条目。低 12 位留作 4 KiB 页内偏移（Offset），剩下的 27 位虚拟页号自然均分成 `VPN[2]`、`VPN[1]`、`VPN[0]` 三段 9 比特索引：

![xv6-riscv Sv39 三级页表地址翻译与高地址特殊页布局](/images/diagrams/aug-sys-xv6-sv39-pagetable.svg)

内核里的 `walk(pagetable, va, alloc)` 函数，几乎就是 CPU 硬件内存管理单元（MMU）查表电路的 C 语言镜像。它从 `satp` 指向的 L2 根页表起步，依次用 `PX(2, va)` 和 `PX(1, va)` 取出 PTE。若有效位 `PTE_V` 为 1，就通过 `PTE2PA(*pte)` 提取 44 位物理页号，拼成下一级页表的物理基址。因为内核页表对物理 RAM 做了 `VA == PA` 的恒等直接映射，内核拿这个物理地址可以直接解引用。若半路发现目录页还没建且 `alloc == 1`，就当场调 `kalloc()` 补齐并清零；最后返回 L0 叶子 PTE 指针，交给 `mappages()` 填入物理页地址和 `PTE_R/W/X/U` 权限位。

把这套页表机制与第二章的陷阱路径合龙，仓库基线（`5474d4b`）中自带的 **Lazy `sbrk`（按需内存分配）** 与 **`exec` 栈保护页** 就能一眼看透。

先看 Lazy `sbrk` 如何用缺页异常推迟物理分配。用户程序调用默认模式的 `sbrk(n)` 申请大块堆内存时，`sys_sbrk()` 并不急着调 `growproc(n)` 去搜刮物理页，而是只把进程逻辑大小 `myproc()->sz += n` 往上记一笔。等到用户指令第一次真正去读写那片新地址，MMU 查表撞上 `PTE_V == 0`，当场触发同步页错误异常（Load/Store Page Fault，`scause` 为 13 或 15，故障虚拟地址记在 `stval` 中）。`usertrap()` 捕获异常后转交 `vmfault()`，核实 `stval` 落在合法堆区间内，这才调用 `kalloc()` 领出一页物理内存，清零并挂入用户页表。最后经 `sret` 回到刚才报错的那条用户指令重试，在用户程序毫无察觉的情况下完成了按需兑现。

再看 `exec` 怎么用清除 `PTE_U` 造出栈溢出护栏。`kexec()` 加载 ELF 镜像并分配两页空间时，只把高地址页设为合法的用户栈，紧贴其下的低地址页故意调 `uvmclear()` 抹掉 `PTE_U` 权限位，充当保护页（Guard Page）。一旦用户递归过深把栈指针踩进护栏页，硬件立刻触发页异常拦截，不会让它静默踩坏下方的堆数据。

---

## 四、跨架构实验与排障实录：QEMU 边界、GDB 断点与演进路线

在 x86_64 宿主机（WSL2）上折腾 `xv6-riscv`，最容易踩的坑是分不清问题到底出在宿主机文件系统、交叉工具链、QEMU 虚拟板卡，还是 xv6 内核代码里。动手前先把层次划清楚：宿主机的 AMD x86_64 处理器根本不认识半条 RISC-V 64 指令。我是用 `riscv64-linux-gnu-gcc` 交叉编译出纯粹的 RV64 ELF 内核镜像。然后由全系统模拟器 `qemu-system-riscv64` 在软件层把整块 `virt` 主板模拟出来，里面包含 3 颗 RV64 核、UART 串口、PLIC 中断控制器和 VirtIO 磁盘。

### 1. 已跑通的构建启动闭环与一次只读镜像排障

装齐交叉工具链与 QEMU 依赖后，执行 `make qemu` 即可看到 3 颗 `hart` 启动并拉起 Shell。因为启用了 `-nographic` 把串口直接复用在当前终端，退出虚拟机不能在 xv6 的 `sh` 里敲 `exit`，要依次按下 `Ctrl-a`，松开后再按 `x`：

```text
xv6 kernel is booting

hart 1 starting
hart 2 starting
init: starting sh
$ echo xv6-learning
xv6-learning
```

在验证过程中，我曾撞见过一次很典型的启动报错：`Could not open 'fs.img': Read-only file system`。当时第一反应以为是构建文件系统的 `mkfs` 脚本出了问题。细查 QEMU 启动参数才意识到，VirtIO 块设备驱动默认以读写模式打开根磁盘镜像 `fs.img`，而当时的工作目录恰好挂在只读路径下。连第一条 `_entry` 汇编都还没开始跑，QEMU 在挂载虚拟外设阶段就直接退出了。这类现象很能说明问题：排障前先划清宿主机、模拟器和客户机内核的边界，往往能省下大半兜圈子的时间。

### 2. 本地 Makefile 的 GDB 回归与三组待执行单步实验

上游基线原本配好了开箱即用的双终端远程调试链路。终端一跑 `make qemu-gdb`，附带 `-S` 让虚拟 CPU 停在复位点，并监听动态计算的 TCP 端口；终端二跑 `gdb-multiarch -x .gdbinit` 即可挂上符号表。

可我在复核本地工作树时执行 `make print-gdbport`，却收到了 `No rule to make target 'print-gdbport'`。查 `git diff` 才发现原因。此前整理本地辅助脚本（包括环境自检 `scripts/check-env.sh`、`clangd` 交叉头文件路径 `compile_flags.txt` 与 `.vscode/tasks.json`）时，一份未收尾的本地 `Makefile` 改动误删了 `qemu-gdb` 目标以及 `CFLAGS` 里的 `-ggdb -gdwarf-2`。

工程配置同样是源码真相的一部分，绝不能把文档里写着的命令当成当前工作树已验证的状态。恢复 `Makefile` 里的 DWARF 调试符号与 `qemu-gdb` 目标后，我列好了三组最值得亲手单步验证的跨边界实验：

1. **单步跨过 `mret` 验证特权级降级**：在 `_entry`、`start`、`main` 下断点，观察各核 `mhartid` 与初始 `sp` 落点。走到 `mret` 指令前后，用 `info registers mstatus mepc satp` 搭配 `si` 单步跨界，亲眼确认硬件完成 PC 跳转与监管态切换。
2. **捕获一次完整的时钟抢占切栈**：依次断在 `clockintr -> yield -> sched -> swtch`，进 `swtch` 前打印当前栈顶 `sp` 与 `ra`。单步穿过 14 个寄存器的保存与恢复后再执行 `bt`，就能看到调用栈从进程内核栈直接切回 `scheduler()`。验证完记得及时 `disable` 高频触发的 `swtch` 断点，否则虚拟机寸步难行。
3. **抓拍 Lazy `sbrk` 缺页兑现现场**：写一个 10 行的小用户程序，调用延迟版 `sbrk` 扩充地址空间但先不读写，再向新区间首字节写入数据。在 `vmfault` 处断下核对 `$scause`（应为 `0xf` Store Page Fault）与 `$stval` 故障地址，确认逻辑扩容与物理 `kalloc` 发生在两个完全分离的时刻。

### 3. 从读懂源码到动手改内核的演进阶梯

顺着依赖拓扑往深处走，从读懂源码过渡到动手改 `xv6-riscv`，最顺畅的顺序是先打通跨态边界，再碰多核锁竞争与崩溃一致性：

- **第一阶（打通跨态链路与统计）**：新增一个只读观测型系统调用，比如打印当前进程三级页表的有效 PTE 或累计运行 tick 数，完整串起 `usys.pl` 用户态桩代码、`ecall`、`syscall.c` 分发表与 `copyout`。
- **第二阶（整合陷阱、页表与引用计数）**：实现写时复制（Copy-on-Write `fork`），让父子进程先共享只读物理页，并用自定义软件保留位标记 COW。等到写保护触发 `vmfault` 时，再按需拷贝新页并刷 `sfence.vma`。
- **第三阶（多核并发与持久化事务）**：把 `kalloc.c` 那把所有核争抢的全局自旋锁拆成 Per-CPU 空闲链表加跨核窃取；随后深入 `bio.c -> log.c -> fs.c -> virtio_disk.c`，追踪一行 `echo hello > file` 如何穿过预写日志（WAL）事务落入磁盘中断。

以后每翻开一组新的内核文件，其实只要盯住四个不变量就够了。其一是控制权由谁交出、又由谁接手；其二是进出边界时 `pc`、`sp`、特权级和 `satp` 各自指向谁。其三是状态归属物理核还是归属进程；其四是哪几行在读写普通内存，哪几行在拨动 CSR 或内存映射外设寄存器（MMIO）的硬件开关。捏住这四条线，哪怕面对体量百倍于 xv6 的生产级内核，也不容易在代码里迷失方向。

---

> **学习环境与源码基线**：源码基于 MIT `xv6-riscv` 仓库 `riscv` 分支提交 `5474d4b`（已内置 Lazy `sbrk` / `vmfault` 按需分配路径）。本地编译与运行实验在 x86_64 主机（AMD Ryzen AI 9 HX 370，WSL2 Linux `6.6.87.2`）上完成，工具链版本为 `riscv64-linux-gnu-gcc 13.3.0`、`qemu-system-riscv64 8.2.2` 与 `gdb-multiarch 15.1`。
