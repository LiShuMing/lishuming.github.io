---
title: "Bubblewrap：五千行 C 代码如何构建 Linux 用户态沙箱"
date: 2026-08-24T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-bubblewrap"
categories:
  - AI Infra
  - 操作系统与内核
tags:
  - Bubblewrap
  - Linux
  - Sandbox
  - Namespace
  - Seccomp
  - Agent
description: "结合 Bubblewrap 0.13.x 源码，分析声明式挂载操作、User/Mount/PID Namespace、双重 pivot_root、mount_setattr 与 openat2、Capability 收敛、进程监管、Seccomp 与安全策略边界。"
draft: false
toc: true
---

让一个 AI Agent 在开发机或云端工作区里自动跑 `pytest` 或 `cargo check`，每次命令只执行几百毫秒，却又不能放任它随意读写宿主机。这时候“怎么用几毫秒开销把一次子进程关进笼子里”，就成了 AI 基础设施绕不开的基本功。

重量级虚拟机隔离最强，但每跑一条百毫秒的命令都拉起一台 VM 太沉重。完整的容器引擎（Docker / containerd）又背着镜像分层、CNI 网络栈和常驻守护进程，显得杀鸡用牛刀。于是很多工程师第一次做沙箱时，都会动起同一个念头：Linux 内核不是现成给了 `chroot` 和 `unshare` 吗，自己写两百行代码调几个系统调用，把目录和命名空间隔开不就行了？

可真把这套朴素沙箱放进真实环境试一圈，很快就会发现它处处漏风。先说目录隔离：`chroot` 只改了进程解析绝对路径的起点，原宿主根目录依然挂在内核挂载树上。只要进程手里还握着切根前打开的目录文件描述符（FD），或者有局部权限再调一次 `chroot`，几行代码就能逃回宿主根目录。接着是挂载传播的坑。现代 systemd 发行版默认把根挂载点设为共享传播（`MS_SHARED`），不同命名空间的挂载事件会互相广播；如果 `unshare(CLONE_NEWNS)` 之后忘了先切断传播，沙箱里的挂载或卸载动作就会原样传回宿主机。等你千辛万苦把 `/usr` 挂成只读，又会踩进 Linux 递归挂载的老坑。传统的 `mount(src, dst, MS_BIND | MS_REC | MS_RDONLY)` 不会把 `MS_RDONLY`、`MS_NOSUID`、`MS_NODEV` 自动压进嵌套的子挂载点，目录树深处依然可能留着可写或带 Setuid 的口子。

就算把文件系统全补齐，进程与终端的侧门照样防不胜防。不隔离 PID 命名空间就挂 `/proc`，等于把宿主机所有进程信息直接摊给沙箱看。不脱离宿主机控制终端，恶意代码只需对标准输入调一次 `ioctl(TIOCSTI)`（经典的 CVE-2017-5226），就能往宿主父 Shell 的输入队列里塞按键，等沙箱退出后由父 Shell 代为执行。普通用户靠 User Namespace 拿到局部 `CAP_SYS_ADMIN` 完成挂载后，如果不在 `execve` 前清干净能力集、封死嵌套命名空间，反而给内核漏洞敞开了口子。而一旦外层调用方意外崩溃，沙箱派生的后台孙进程还会脱离监管，长驻在宿主机上。

从桌面端 Flatpak 底层演化出来的 **Bubblewrap（`bwrap`）**，干的就是把这些暗坑一个个焊死的活。它不管镜像，不配跨机网络，也不替上层拍板安全策略，只用约五千六百行克制的 C 代码（仅强依赖 `libcap`），把命令行声明的挂载和隔离意图编成一条**单向不可逆的内核收敛流水线**：

![Bubblewrap 的启动阶段与不可逆收敛点](/images/bubblewrap-lifecycle.svg)

这张图画出了从参数解析到最终 `execvp()` 的四段主干与不可回退的安全闸门，也可以打开[交互式启动流程与权限收敛视图](/diagrams/bubblewrap-startup.html)按节点查源码依赖。下面沿着 [`bubblewrap.c`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/bubblewrap.c) 的真实执行轨迹，看它怎样逐一堵住前面那几道缺口。

---

## 一、解析与执行分离：把命令行编译成 `SetupOp` 与 FD 契约

和消费现成 Rootfs 镜像与 `config.json` 的 OCI 容器运行时（`runc` / `crun`）不同，Bubblewrap 允许调用方直接在命令行上像搭积木一样，现场拼出一棵根文件系统：

```bash
bwrap \
  --ro-bind /usr /usr \
  --symlink usr/lib64 /lib64 \
  --proc /proc --dev /dev \
  --perms 0600 --file 3 /run/token \
  --size 67108864 --tmpfs /tmp \
  --unshare-all --new-session --die-with-parent \
  -- /usr/bin/python3 script.py
```

如果一边解析命令行参数、一边顺手去调 `mount()` 或 `mkdir()`，一旦半路遇到非法参数组合，进程就会卡在半成型的命名空间与挂载状态里，进退两难。所以 [`main()`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/bubblewrap.c) 做的第一件事并不是触碰内核，而是调用 `parse_args_recurse()`，把所有挂载和目录指令先编成一条单向链表中间表示 **`SetupOp`**：

```c
struct _SetupOp {
  SetupOpType type;      // SETUP_RO_BIND_MOUNT / SETUP_MOUNT_PROC / SETUP_MOUNT_DEV ...
  const char *source;
  const char *dest;
  int fd;
  SetupOpFlag flags;
  int perms;
  size_t size;
  SetupOp *next;
};
```

先编译成操作计划、进命名空间后再交给 `setup_newroot()` 顺序执行，这步拆分顺手理顺了三件很棘手的细节。

首先是前缀修饰符的作用域。像 `--perms 0600` 或 `--size 67108864` 这类修饰项，只放在解析器的瞬态变量里，被紧随其后的那一条创建指令消费后就立刻归零。如果后面跟了不匹配的操作（比如给 `--ro-bind` 加 `--size`），或者传入了空路径字符串，程序在碰任何内核命名空间之前就会直接报错退出。

其次是切根前的源路径解析。进程一旦切进新根，宿主机上那些绝对符号链接的指向就会失真，部分 FUSE 挂载也只认真实用户 UID。因此源码特意安排在 `raw_clone()` 之后、切根之前调用 `resolve_symlinks_in_ops()`，按宿主语义把所有源路径一次性解析固定下来。

最后是用已打开的 FD 取代容易发生竞态的字符串路径。如果只传一个文件路径字符串，从校验权限到真正挂载之间隔着几微秒，攻击者可能趁机把路径指向的文件掉包（即 TOCTOU 竞态）。Bubblewrap 因此鼓励调用方先在可信环境打开对象、核对完权限，再把纯文件描述符递进来。传超长参数列表的 `--args FD`（上限 `MAX_ARGS = 9000`）、注入敏感凭据的 `--file FD` / `--bind-data FD`，以及加载系统调用过滤器的 `--seccomp FD`，走的都是这套契约。处理 `--bind-fd` 时，它甚至会在挂载完成后再核对一次源 FD 与目标路径的 `st_dev / st_ino`（设备号与 Inode 号），防止读取 `/proc/self/fd/N` 到完成挂载那几微秒间发生路径偷换。

---

## 二、文件系统换根：双重 `pivot_root` 与七百行 Bind Mount 防线

拿到编译好的 `SetupOp` 链表，并借助 `raw_clone(CLONE_NEWNS | ...)` 落入独立挂载命名空间后，Bubblewrap 开始搭建沙箱的文件系统。整套步骤环环相扣，顺序一步都不能颠倒：

![Bubblewrap 文件系统隔离流水线：从 MS_SLAVE 断连到双重 pivot_root](/images/diagrams/aug-sys-bwrap-mount-pivot.svg)

### 1. 第一铁律：`MS_SLAVE` 断连与两次 `pivot_root`

子进程进入新 Mount Namespace 后的第一行挂载代码不是建新根，而是立刻切断反向传播：

```c
mount(NULL, "/", NULL, MS_SLAVE | MS_REC, NULL);
```

在内核的挂载传播模型里，把整棵继承来的挂载树改成从属模式（Slave），意思是“只进不出”：宿主机后续的挂载变更仍能单向同步进来，但沙箱内部接下来做的任何挂载与卸载，**绝不会反向泄漏回宿主机**。

切断传播之后，为什么不能在某个目录搭好环境就直接 `chroot` 进去，非要折腾两次 `pivot_root`？因为 `chroot` 只改了进程查 `/` 的起点，原宿主根目录还挂在那里；而 `pivot_root` 可以把当前根和旧根对调，再把旧根整棵卸掉。顺着源码看，它把这事拆成了四步。

第一步是借**第一次 `pivot_root`** 搭一块干净的施工跳板。代码先在 `/tmp` 上挂一块带 `nodev,nosuid` 的小型 `tmpfs`，在里面建好 `newroot` 和 `oldroot` 两个子目录，接着调 `pivot_root("/tmp", "/tmp/oldroot")`。这一刀切完，当前命名空间的 `/` 变成了那块空白 `tmpfs`。原宿主的所有文件退居在 `/oldroot` 下面，准备交付给沙箱的新根则在 `/newroot` 下面施工，源与目标两套坐标互不打架。同时代码会把 `/oldroot/proc` 临时递归绑定到 `/proc`，供施工阶段通过 `/proc/self/fd/N` 操作句柄。

跳板搭稳后，第二步就由 `setup_newroot()` 沿着 `SetupOp` 链表逐条施工，并顺手遮住敏感的内核接口。遇到 `--proc` 时，开了新 PID 命名空间就挂全新的 `procfs`，否则绑定宿主 `proc`。但无论走哪条路，紧接着都会把 `/proc/sys`、`/proc/sysrq-trigger`、`/proc/irq` 和 `/proc/bus` 全部覆写成只读，堵住篡改内核参数的通道。遇到 `--dev` 时则绝不直接映射宿主 `/dev`。它会在全新的 `tmpfs` 上按白名单只绑定 `null`、`zero`、`full`、`random`、`urandom`、`tty` 六个基础设备，再用 `newinstance` 挂出隔离的伪终端 `devpts`。

施工过程还藏着一个路径陷阱：往 `/newroot` 里建目标目录时，如果沙箱目录树里混进一条指向外部的恶意符号链接，程序一不留神就可能沿着链接把东西挂到外面去。第三步就是堵死这个缺口——Bubblewrap 从 `crun` 引入了 [`safe_openat.c`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/safe_openat.c)，优先调用 Linux 5.6+ 的 `openat2(RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS)`。由内核在系统调用层把所有符号链接解析锁死在目标根目录内，同时每次重新打开根 FD，避免 `--bind / /` 覆盖顶层挂载后旧的 `O_PATH` 句柄失效。

等 `/newroot` 全部拼装完毕，就轮到第四步拆跳板、毁旧根。代码先把 `/oldroot` 设为 `MS_PRIVATE`，再调用 `umount2("/oldroot", MNT_DETACH)` 把整棵原宿主挂载树剥离出去。随后 `chdir("/newroot")`，调一次经典的无子目录技巧 `pivot_root(".", ".")`，把 `/newroot` 扶正为最终的 `/`，顺带用 `MNT_DETACH` 卸掉刚才垫脚的那块 `tmpfs`。走到这里，原宿主文件系统在当前命名空间里已经不留任何残影。

### 2. 为什么一个只读 Bind Mount 要写七百多行代码？

打开 [`bind-mount.c`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/bind-mount.c)，整整 736 行代码几乎全在跟 Linux VFS 的历史包袱较劲。问题的根源很具体：在 Linux 里，每个挂载点都维护着自己独立的标志位，递归绑定一个目录时，把顶层设成只读并不会自动传染给下面嵌套的子文件系统。所以当你执行 `--ro-bind / /` 或 `--ro-bind /usr /usr` 时，必须设法把底下每一个子挂载点也刷上只读、禁 `suid` 和禁 `dev` 标志。

在 0.13.x 源码中，`bind_mount_fd()` 为此准备了新旧两条路径。

在支持 Linux 5.12+ 的现代内核上，它走 `mount_setattr` 快路径。完成 `mount(src, dest, MS_BIND | MS_REC)` 后，对目标目录打开一个 `O_PATH` 句柄，直接调一次 `mount_setattr(fd, "", AT_EMPTY_PATH | AT_RECURSIVE, ...)`，把 `MOUNT_ATTR_RDONLY | MOUNT_ATTR_NODEV | MOUNT_ATTR_NOSUID` 原子地刷遍整棵子挂载树。这里的错误处理非常严格：只有内核明确返回 `ENOSYS`（系统调用不存在）时，才允许切去旧版回退路径。一旦返回 `EPERM` 这类权限错误（见修复提交 `9232fa0`），绝不当作“不支持”静默放行，而是当场报错退出。

要是落到没有 `mount_setattr` 的老内核上，就只能走回退路径硬啃 `/proc/self/mountinfo`。`parse_mountinfo()` 会把这份文本读进内存、反转义里面的八进制特殊字符，按 Mount ID 和 Parent ID 重建整棵父子挂载树，并剔除被上层挂载完全遮蔽（Overmounted）的不可见节点。为了应对大小写不敏感文件系统的路径偏差，代码还特意通过 `readlink("/proc/self/fd/N")` 拿到内核认可的规范路径去匹配，最后深度优先地对每个可见子挂载逐一补做 `MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV`。

哪怕是专为非安全隔离场景留的后门选项 `--not-a-security-boundary`，源码也只允许在这条回退路径的子挂载重挂失败时打告警放行（`BIND_FAIL_OPEN`）。换到命名空间创建、切根、降权或 Seccomp 安装这些关键节点，只要出错一律 Fail-Closed 直接退出。

---

## 三、单向权限收敛与三角色进程监管

普通非特权用户之所以能完成上面这一连串 `mount` 和 `pivot_root`，靠的是 Linux **User Namespace** 的授权规则。它允许把宿主机的普通用户（比如 `UID 1000`）映射成新建命名空间里的 `UID 0`。这样一来，进程只在这个新建命名空间管辖的资源范围内拿到 `CAP_SYS_ADMIN` 挂载能力，面对宿主机原本的根文件系统，它依然只是个普通 `UID 1000`。

麻烦随之而来：搭架子时需要这把“局部尚方宝剑”，可真正把控制权交给不可信的业务程序前，必须把宝剑销毁干净。Bubblewrap 把这条不可逆的降权路径，和三进程监管架构绑在了一起：

![Bubblewrap 单向权限收敛与三角色进程监管生命周期](/images/diagrams/aug-sys-bwrap-priv-drop.svg)

### 1. 五道不可逆权限闸门

顺着图里的状态机从左往右走，权限在五个节点上层层收紧，每过一关就不再回头。

第一道闸门卡在程序入口。`acquire_privs()` 先检查并拒绝历史上遗留的 Setuid 位或意外的 File Capability 配置，接着 `main()` 调用 `prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)`。这个内核标志像一道单向封条，一旦置位就会终身跟着进程和它的所有后代。以后哪怕 `execve` 执行带 Setuid 的二进制，也没法再抬升权限；非特权进程加载 Seccomp BPF 过滤器的前置条件，也靠它一并满足。

第二道闸门负责安全写入 UID/GID 映射。`write_uid_gid_map()` 严格按内核要求分三步走：先写 `uid_map`，再往 `/proc/self/setgroups` 写入 `"deny"`，最后写 `gid_map`。中间那步 `"deny"` 是为了堵住早年的 CVE-2014-8989，防止进程丢弃辅助组去绕过某些基于组黑名单的目录限制。如果命令行启用了 `--unshare-net`，这里还会顺手调用 [`network.c`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/network.c) 里仅 199 行的原生 `rtnetlink` 客户端，给新网络命名空间里的 `lo` 回环网卡配好 `127.0.0.1/8` 并拉起 `IFF_UP`。

第三道闸门防的是沙箱内部继续“套娃”创建命名空间。嵌套 User Namespace 一直是 Linux 内核提权漏洞的重灾区。用户开启 `--disable-userns` 后，Bubblewrap 先在第一层 UserNS 里把 `user.max_user_namespaces` 设为 `1`，再跳进第二层 UserNS 把自己锁死。更务实的是，写完配置后它并不盲信，而是当场试探调一次 `unshare(CLONE_NEWUSER)`。如果居然成功了，说明内核没兑现限制，立刻报错退出。

等新根目录切完，第四道闸门把手里用完的临时特权全部收回。`drop_privs(true)` 会把 Bounding Set、Permitted/Effective/Inheritable 和 Ambient Set 三层 Capability 集合一并清空。非 Root 调用默认不留任何一项能力。

最后一道闸门卡在 `execvp()` 之前的咽喉位置。为什么 `--seccomp FD` 传入的 BPF 系统调用过滤器，非要拖到关闭内部 FD、设好 `PDEATHSIG` 之后的最后一刻才由 `seccomp_programs_apply()` 装上去？原因很朴素：前面搭沙箱用的 `mount`、`pivot_root`、`clone` 全是高危系统调用。只有卡在 `execvp()` 前一秒落闸（沙箱内的 PID 1 回收进程在进入 `wait()` 前也同步装上同一份过滤器），调用方才能放心地给业务载荷套上极严的系统调用白名单。

### 2. 为什么要拆成 Monitor、PID 1 与 Target 三个进程？

默认开启 PID Namespace 后，一次 `bwrap` 调用会在内核里拉起“祖孙三代”三个进程。它们分别是宿主侧无特权的 **`monitor_child()`**、沙箱内部的 **`PID 1`（`do_init`）**，以及真正执行业务命令的 **`Target`（`PID 2`）**。

这三个角色看着繁琐，其实少了哪一层都会出乱子。

先看沙箱里的 `PID 1`。业务程序（比如编译器或 Shell 脚本）动不动就会 `fork` 后台子进程。新 PID 命名空间里如果没有一个专职 `PID 1` 循环调 `wait()` 收割孤儿，僵尸进程就会一路堆积，锁文件的生命周期也无法和整个沙箱对齐。

可一旦让 `PID 1` 等所有孙进程死光才退，宿主侧马上就会遇到退出码难题。假如业务主进程 `PID 2` 先结束，后面还有孙进程陆续退出，调用方怎么确保拿到的永远是 `PID 2` 的真实退出码，不被孙进程冲掉？Bubblewrap 在宿主侧的 `Monitor` 里用了一个很巧的双句柄循环来解这道题。`Monitor` 先屏蔽异步的 `SIGCHLD`，改用 `signalfd` 把子进程退出信号转成同步可读事件，再和一条 `event_fd` 一起放进 `poll()`。当 `PID 2` 结束时，`PID 1` 把 `exit_status + 1` 写进 `event_fd`（故意加 1，是因为 `eventfd` 写入 0 不会唤醒 `poll` 可读）。`Monitor` 每次被唤醒，都**固定先读 `event_fd` 再处理 `signalfd`**。这样哪怕 `PID 1` 紧跟着在同一毫秒退出，外层拿到的也永远是 `PID 2` 精确的退出状态。

收尾还剩两道防失控保险。加上 `--new-session` 会调 `setsid()` 脱离宿主机控制终端，斩断前面提到的 `TIOCSTI` 按键注入通道。加上 `--die-with-parent` 会调 `prctl(PR_SET_PDEATHSIG, SIGKILL)`，一旦上层 Agent 宿主或超时控制器杀掉 `bwrap`，整个沙箱进程树跟着一起结束，不留失控孤儿。在 C 代码工程细节上，[`utils.h`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/utils.h) 还广泛借助编译器属性 `__attribute__((cleanup(...)))` 定义了 `cleanup_free` 和 `cleanup_fd`，让大量早退分支自动释放内存与句柄，从源头减少把意外句柄漏进沙箱的隐患。

---

## 四、安全边界的诚实账本：为 AI Agent 构建沙箱的启示

读完这五千六百行 C 代码，最值得记住的其实不是某个刁钻的系统调用，而是 Bubblewrap 在 [`SECURITY.md`](https://github.com/containers/bubblewrap/blob/0f8073dd9b547e15e8ec9451371f9729830b083d/SECURITY.md) 里对自己能力边界的诚实：**底层机制再严密，也救不了放水或自相矛盾的调用策略。**

如果基于 Bubblewrap 或同类 Linux 命名空间原语为 AI Agent 搭代码执行沙箱，动工前得先把威胁模型列明白。下面四类边界 Bubblewrap 自己并不兜底，必须由上层调用方逐项补齐：

| 风险维度 | 典型暴露面或底层限制 | 具体逃逸/破坏机制 | 调用方必须补齐的工程防线 |
| --- | --- | --- | --- |
| **高权限控制面句柄** | 误挂载 `docker.sock`、SSH Agent、D-Bus 或 X11 套接字 | 无需任何内核漏洞，直接顺着合法 IPC 协议接管宿主容器、盗用密钥签名或注入桌面按键 | 从空白根按最小白名单挂载，严禁透传宿主守护进程套接字与未过滤的继承 FD |
| **外发网络与内网探测** | 直接开启 `--share-net` 共享宿主机网卡 | 恶意脚本可直连云平台元数据地址（`169.254.169.254`）或扫描宿主机本机未鉴权端口 | 强制 `--unshare-net` 仅留回环口，通过受控 Unix Socket 桥接宿主侧域名白名单代理 |
| **资源耗尽（DoS）** | 未套外层 Cgroup 直接运行不可信编译或脚本 | Fork 炸弹耗尽宿主 PID 表、内存分配打爆整机触发 OOM Killer、死循环占满物理核 | 由外层 `systemd` Scope 或 Cgroup v2 联合限制 `pids.max`、`memory.max`、CPU 配额与墙钟超时 |
| **共享宿主内核攻击面** | 默认放开全部系统调用或允许嵌套 UserNS | 载荷在沙箱内再次 `unshare` 获取新命名空间能力，利用 Linux 内核驱动/网络栈提权漏洞穿透隔离 | 开启 `--disable-userns` 锁死嵌套，注入收敛的 `--seccomp` BPF 白名单；高危多租户负载外包 MicroVM |

---

> **源码基线与演进说明**：以上拆解固定在官方仓库 `containers/bubblewrap` 提交 [`0f8073d`](https://github.com/containers/bubblewrap/tree/0f8073dd9b547e15e8ec9451371f9729830b083d)（`v0.13.0-4-g0f8073d`，共 5,640 行 `.c` 源码，核心文件包括 `bubblewrap.c` 3,568 行、`utils.c` 1,137 行、`bind-mount.c` 736 行、`safe_openat.c` 333 行与 `network.c` 199 行）。相较早期的 `0.11.x`（`2f55bae`），`0.13.x` 最关键的变化有四处：Linux 5.12+ 优先采用 `mount_setattr(AT_RECURSIVE)` 原子设置子挂载安全标志（仅在 `ENOSYS` 时回退 `mountinfo` 逐项重挂，见 `9232fa0`）；引入基于 `openat2(RESOLVE_IN_ROOT)` 的 `safe_openat` 防路径逃逸；在首次 `pivot_root` 后临时挂载 `/proc` 支撑句柄挂载；以及严格拒绝空字符串路径参数。
