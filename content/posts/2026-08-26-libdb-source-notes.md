---
title: "libdb：从 B-Tree 页、WAL 与 MVCC 理解嵌入式 OLTP 引擎"
slug: "libdb-source-notes"
date: 2026-08-26T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
tags:
  - Berkeley DB
  - libdb
  - OLTP
  - B-Tree
  - MVCC
  - SSI
  - WAL
  - CDC
description: "从一次嵌入式 DB->put 面临的页内变长重排、崩溃半写入与并发写偏斜三道物理难题出发，结合 libdb v5.3.34 源码拆解 Slotted B-Tree、WAL 先行法则、页级 MVCC 与 SSI 反依赖环检测。"
draft: false
toc: true
math: false
---

长期在大数据和分析型（OLAP）引擎里打转的人，往往对列式编码、向量化流水线和分布式 Shuffle 如数家珍。反过来，一聊到单机事务型（OLTP）存储引擎，脑子里常会把它压成三句口号：行存适合点查，WAL 用来崩溃恢复，MVCC 让读写互不阻塞。可只要真的把目光压到底层字节和并发时序上，问题立刻就不抽象了。假设自己动手写一个直接链接进业务进程的嵌入式事务引擎，执行一行最普通的 `DB->put("order:1042", payload)`，用最朴素的办法写，第一步会卡在哪里？

先按最直觉的思路试一遍：顺着磁盘 B-Tree 二分找到目标 4 KiB 叶子页，把旧值擦掉、拷入新值，内存紧张时再把脏页 `pwrite` 刷回文件。单线程跑起来似乎没毛病，可一旦碰上真实变长数据和并发，这套做法很快就会散架。把一条 114 字节的订单状态改成 136 字节，页里后面的数据就得整体往后挪；如果此时还有并发游标捏着页内的裸字节偏移量，挪完位它马上就读串了行。更麻烦的是，万一多出来的这 22 字节刚好撑满叶子页、触发一路往父节点蔓延的分裂（Split），刚才从根往下记的搜索路径就全部作废了。要是图省事从根到叶死攥着整条路径的写锁不放，并发做结构修改的线程又会撞成死锁。

就算单页修改和并发分裂先按下不表，进程崩溃也会把朴素实现打回原形。事务还没提交，缓冲池可能就因为内存吃紧，提前把改了一半的脏页换出到磁盘（Steal）；反过来，如果每次提交都强行把随机分布的 4 KiB 数据页 `fsync` 落盘，随机写 I/O 又会把吞吐拖垮。一旦进程在半途遇到 `SIGKILL` 或机器掉电，磁盘文件里既有未提交事务留下的半截脏字节，又缺了已提交事务还留在内存里的改动，重启后光看数据文件根本分不清哪一页该留、哪一页该退。为了不让读请求卡住写事务，通常会加上多版本并发控制（MVCC），让读者读历史快照。可普通快照隔离（SI）放行无锁读之后，又会冒出更隐蔽的问题：两个并发事务在同一快照下读完彼此关联的两页，再各自去改不同的页面。因为没有写写冲突，两边都会顺利提交，业务约束就这样在不知不觉间被击穿，这正是经典的写偏斜（Write Skew）。

为了看清工业级引擎怎样在几万行 C 代码里把这几件事扣成闭环，我把 Berkeley DB 5.3 社区演进分支 [libdb](https://github.com/berkeleydb/libdb) 的源码从头捋了一遍。它没有独立 Server 进程，也没有 SQL 解析器和分布式调度器挡在前面，就是一个纯粹的嵌入式事务型 KV 引擎。正因如此，引擎的核心拼图都直接摊开在调用者线程面前。从 B-Tree 页组织、预写日志（WAL）、锁管理，到页级 MVCC 和社区新合入的可串行化快照隔离（Serializable Snapshot Isolation, SSI），脉络一目了然。

---

## 一、没有独立 Server 进程，事务与并发状态住在哪里？

初次接触嵌入式引擎，很容易冒出一个直觉。libdb 只是一个被业务 `dlopen` 或静态链接进来的 C 库，没有像 MySQL `mysqld` 那样的常驻守护进程，它的句柄是不是就等于几块进程私有的 `malloc` 结构体？

实情正好相反。libdb 允许同一台机器上的多个独立操作系统进程同时挂载（Attach）同一个数据库环境（Environment），并且安全地并发跑读写事务。要让互不共享地址空间的多个进程协同工作，它把运行时状态切成了寿命与可见域截然不同的三层：

![libdb 嵌入式事务引擎分层架构与共享内存区边界](/images/diagrams/aug-store-libdb-page-architecture.svg)

最上层是调用方线程手里的进程内句柄，包括 `DB_ENV`、`DB`、`DBC`（游标）和 `DB_TXN`。中间层是通过 `mmap` 或系统共享内存建立的 **Environment Shared Regions**，涵盖了 `LOCKREGION`、`TXNREGION`、`MPOOL`、`LOG` 和 `REP` 五大区域。锁对象、活跃事务描述符 `TXN_DETAIL` 和缓冲帧头 `BH` 都住在里面。由于不同进程映射同一块共享内存时拿到的虚拟基地址并不相同，这块区域里绝不保存进程私有的裸指针，对象之间统一靠**共享区相对偏移量（Region Offset）**互相寻址。最底层才是磁盘上的持久化数据页文件、`log.*` 预写日志，以及内存吃紧时用来换出历史旧页的 `__db.freezer.*` 临时冻结文件。

把这三层边界先立住，后面读源码时遇到不少反直觉的现象就能一眼看懂。比如调用 `DB_TXN->commit()` 已经销毁了进程内的 `DB_TXN` 句柄，共享区里的 `TXN_DETAIL` 却可能因为还被 MVCC 页版本链或 SSI 读痕迹引用着而继续存活。又比如 `DB->put()` 明明就在业务线程自己的调用栈里同步执行，却依然能借共享区里的互斥量和逻辑锁去协调跨进程并发。

这套共享环境是怎么一步步拉起来的？翻开 [`src/env/env_open.c`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/env/env_open.c)，可以看到 `DB_ENV->open()` 按 `DB_INIT_MPOOL`、`DB_INIT_LOCK`、`DB_INIT_LOG`、`DB_INIT_TXN`、`DB_INIT_REP` 这组标志，严格按固定次序初始化各个子系统：

```c
__env_attach(env, &init_flags, create_ok, retry_ok);
__mutex_open(env, create_ok);          /* 共享区互斥量必须最先就绪 */
__env_thread_init(env, create_ok);

if (DB_INIT_REP)   __rep_open(env);
if (DB_INIT_MPOOL) __memp_open(env, create_ok);
if (DB_INIT_LOG || DB_INIT_TXN)
                    __log_open(env);   /* 开启事务隐含必须开启日志 */
if (DB_INIT_LOCK)  __lock_open(env);
if (DB_INIT_TXN) {
                    __txn_open(env);
                    __env_init_rec(env, log_version);
}
if (DB_RECOVER)    __db_apprec(...);
```

这段启动顺序直接体现了子系统之间的物理依赖。共享内存互斥量是一切并发结构的前提，必须最先就绪；`mpool` 紧随其后，先注册好页面换入换出的转换钩子（`pgin`/`pgout`），后面的日志与事务恢复才能按正确格式重放页面。源码注释还专门点了一句：“transactions imply logging but do not imply locking”（事务隐含日志，但不隐含锁）。如果业务只是单线程嵌入使用，完全可以只开事务与 WAL 换取崩溃原子性，省掉并发锁表的开销。要是新进程加入一个已经存在的环境，`__env_attach()` 还会强行用共享区里已有的真实配置覆盖新句柄传入的标志，防止不同进程带着不一致的子系统组合混进同一个数据目录。

往单次写入深入之前，先备好下面这张核心模块地图，后面查源码方便对号入座：

| 核心职责 | 关键源码位置 |
| --- | --- |
| 环境挂载与四遍崩溃恢复 | `src/env/env_open.c`、`src/env/env_recover.c` |
| 公共 KV 门面与访问方法分派 | `src/db/db_iface.c`、`src/db/db_am.c`、`src/db/db_method.c` |
| B-Tree 下探、页内修改与分裂 | `src/btree/bt_search.c`、`bt_cursor.c`、`bt_put.c`、`bt_split.c` |
| Slotted 磁盘页物理结构 | `src/dbinc/db_page.h` |
| 缓冲池、MVCC 版本链与页冻结 | `src/mp/mp_fget.c`、`mp_fput.c`、`mp_mvcc.c`、`src/dbinc/mp.h` |
| 逻辑锁表、SSI 冲突与死锁检测 | `src/lock/lock.c`、`lock_deadlock.c`、`src/dbinc/lock.h` |
| 事务生命周期与逆序回滚 | `src/txn/txn.c`、`txn_chkpt.c`、`txn_rec.c` |
| WAL 编码落盘与日志恢复分发 | `src/log/log_put.c`、`log_get.c`、`src/db/db_dispatch.c` |
| 物理日志复制与乱序补洞 | `src/rep/rep_record.c`、`rep_log.c`、`rep_util.c` |

---

## 二、追踪一次 `DB->put`：游标状态机、Slotted Page 与分裂重试

地图摊开后，直接跟着一行 `dbp->put(dbp, txn, &key, &data, 0)` 往下走。看看这团二进制字节怎样一路穿过 API 门面、游标栈、页锁与缓冲池，最终落进 B-Tree 叶子页里：

![libdb DB->put 写入链路：Slotted 页重排、分裂重试与 WAL 先行刷盘](/images/diagrams/aug-store-libdb-put-wal-btree.svg)

### 2.1 两级函数表分派与外层原子门禁

创建 `DB` 句柄时，[`__db_init()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/db/db_method.c) 把 `dbp->put` 绑定到了公共的前置/后置包装器 [`__db_put_pp()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/db/db_iface.c)。这层看起来不起眼的 `_pp` 门面，实际上替底层数据结构守住了两道关键防线：

```c
STRIP_AUTO_COMMIT(flags);
__db_put_arg(dbp, key, data, flags);           /* 校验 API 参数契约 */
ENV_ENTER(env, thread_info);                   /* 登记线程与环境上下文 */

__db_rep_enter(dbp, is_write=1, ...);          /* 复制角色门禁：只读从库在此直接拦截 */
if (IS_DB_AUTO_COMMIT(dbp, txn)) {
    __txn_begin(env, thread_info, NULL, &txn, 0);
    txn_local = 1;
}
__db_check_txn(dbp, txn, ...);                 /* 校验 DB 句柄与事务归属一致性 */
ret = __db_put(dbp, thread_info, txn, key, data, flags);

if (txn_local)
    __db_txn_auto_resolve(env, txn, 0, ret);    /* ret==0 则 commit，失败则完整 abort */
__env_db_rep_exit(env);
ENV_LEAVE(env, thread_info);
```

第一道防线是复制角色拦截：只读从库在触碰任何缓冲页之前就会被直接挡在门外，绝不会等到把内存页改脏了才报错。第二道防线是自动提交（Auto-Commit）的真实语义：B-Tree 内部根本没有免事务后门，包装器只是当场开了一个标准本地 `DB_TXN`。哪怕单次 `put` 中途分裂到一半因磁盘空间耗尽失败，`__db_txn_auto_resolve()` 也能顺着标准逆序日志把半成品完整回滚。

过了这层门面，[`__db_put()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/db/db_am.c) 会创建一个带 `DB_WRITELOCK` 意向的临时游标（`DBC`），先处理关联的二级索引，再由 `__dbc_iput()` 通过第二级函数指针 `dbc->am_put` 跳进具体访问方法。对 B-Tree 而言，这个指针落到 `__bamc_put`；`DB_BTREE`、`DB_HASH`、`DB_HEAP`、`DB_QUEUE` 四种存储组织正是靠这两级分派，复用了同一套外层事务协议。

### 2.2 锁耦合下探、三类并发原语分离与 Root Snapshot 快路

顺着函数指针进到 [`src/btree/bt_cursor.c`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/btree/bt_cursor.c) 的 `__bamc_put()`，就能看到它并不是“找一次叶子、把数据塞进去就完事”，而是一个围绕 `DB_NEEDSPLIT` 循环构建的可重试状态机：

```c
split:
    __bamc_search(dbc, root_pgno, key, DB_KEYLAST, &exact);
    choose_insert_op(exact, duplicates, flags, &iiop);

    switch (__bam_iitem(dbc, key, data, iiop, 0)) {
    case 0:
        break;
    case DB_NEEDSPLIT:
        /* 释放已失效的旧路径页帧与短期锁（示意：实际按 stack 标记选 stkrel 或 DISCARD_CUR） */
        __bam_stkrel(dbc, STK_CLRDBC | STK_NOLOCK);
        cp->pgno = PGNO_INVALID;                     /* 仅在 own == 0 时执行 */
        __bam_split(dbc, key, &root_pgno);
        goto split;                                  /* 跳回起点重新搜索定位 */
    }
```

这里很容易生出一个疑问：既然已经发现叶子页满了，为什么不原地劈开直接把数据塞进去，非得调 `__bam_stkrel()` 扔掉刚才攒下的搜索栈、跳回 `split:` 重搜一遍？原因藏在并发锁粒度里。[`__bam_search()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/btree/bt_search.c) 下探时为了保并发，内部节点拿的只是短期锁；一旦 `__bam_split()` 改写了父节点的分隔键和左右兄弟边界，旧搜索栈里记下的 `(pgno, index)` 物理坐标就已经不再对应原来的键区间。如果死攥着整条搜索栈的锁再去申请跨页分裂锁，又很容易和其他线程撞成死锁。因此，唯有释放旧栈、完成分裂后按新拓扑重搜，才能既收窄锁粒度又保证坐标有效。若开启了按子树计数的记录号功能，甚至不能从局部父页偷懒重搜，必须老实退回真根重新统计沿途计数。

往下细读 [`__bam_search()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/btree/bt_search.c) 时，最容易把人看晕的是代码里同时出现了三套保护机制。其实只要按它们保护的对象切开，逻辑就很干净：

- **逻辑锁（Logical Lock）**：由 `LOCKREGION` 管理，保的是事务隔离语义（哪个事务能读写哪页或哪条记录），写锁通常要一直持有到事务提交或回滚；
- **缓冲闩锁（Buffer Latch / Mutex）**：挂在 `MPOOL` 的缓冲头 `BH` 上，只保护内存中单张 `PAGE` 的字节布局在一次二分或搬移期间不被别的线程改花，用完立刻释放；
- **引用钉住（Pin / Refcount）**：保证调用者拿着 `PAGE *` 指针读字节的短短几微秒里，这块缓冲帧不会被缓冲池淘汰换出。

分清这三层保护，再看内部页上的二分查找就顺眼多了。叶子页每条记录占“键 + 值”两个槽位（步长 `P_INDX = 2`），内部页每个 `BINTERNAL` 分隔项只占一个槽位（步长 `O_INDX = 1`），代码按页类型动态切换步长：

```c
adjust = TYPE(page) == P_LBTREE ? P_INDX : O_INDX;
DB_BINARY_SEARCH_FOR(base, limit, NUM_ENT(page), adjust) {
    __bam_cmp(dbc, key, page, index, compare, &cmp);
    /* 收缩 base/limit 二分窗口 */
}

child_pgno = GET_BINTERNAL(dbp, page, child_index)->pgno;
BT_STK_PUSH(env, cursor, page, child_index, lock, lock_mode, ret);
```

顺着树往下走时，libdb 执行经典的锁耦合（Lock Coupling）：拿到子页保护后，马上放掉只读父页的短期保护。不过此前拆解 Bw-Tree 时也遇到过类似瓶颈，哪怕对共享根页只做短暂的 `pin/latch/unpin`，多核高并发一上来，根缓冲头的引用计数也会变成滚烫的缓存行热点。为此，当前社区分支在 `__bam_search()` 入口处加了一条 **Root Snapshot 乐观快路**。每个 `DB` 句柄在本地私藏一份只读根页拷贝，查询先在本地拷贝上二分挑出第一层子页号 `snap_child`，完全绕开共享根页的 `pin` 与 `latch`。等拿到子页后，再回头瞄一眼共享真根当前的 `LSN(live_root)` 是否仍等于快照记下的 `snap_lsn`。只要根页没发生分裂改写，一次无争用下探就算成了；万一撞上极低概率的根分裂导致 LSN 变化，就释放子页、刷新本地根拷贝，再平滑退回标准锁耦合路径。

### 2.3 Slotted Page 两端生长布局与前缀压缩差异日志

下探抵达叶子页后，就碰上了传统行存引擎最经典的物理载体：定义在 [`src/dbinc/db_page.h`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/dbinc/db_page.h) 里的**分槽页（Slotted Page）**。

```c
typedef struct _db_page {
    DB_LSN    lsn;        /* 最后一次修改本页的日志序号（崩溃恢复与刷脏门禁核心） */
    db_pgno_t pgno;       /* 当前逻辑页号 */
    db_pgno_t prev_pgno;  /* 左兄弟页号（支撑双向顺序扫描） */
    db_pgno_t next_pgno;  /* 右兄弟页号 */
    db_indx_t entries;    /* 当前槽位总数 */
    db_indx_t hf_offset;  /* 高地址侧空闲区上界偏移（High Free Offset） */
    u_int8_t  level;      /* 树层级（叶子为 1） */
    u_int8_t  type;       /* 页类型，如 P_LBTREE / P_IBTREE */
} PAGE;
```

为了在一张 4 KiB 或 8 KiB 的固定页里装下长短不一的键值字节串，`PAGE` 采用了首尾相向生长的布局。低地址紧挨着固定 26 字节页头的，是向高地址方向顺序追加的 2 字节偏移槽数组 `inp[0], inp[1], ...`；在 `P_LBTREE` 叶子页里，偶数槽 `inp[2k]` 指向键，奇数槽 `inp[2k+1]` 指向值。而真正的变长数据体（`BKEYDATA { len, type, data[] }`）从页尾最高地址往低地址倒着堆放，由 `hf_offset` 时刻标出中间那块连续空闲区的上沿。

这套布局正好接住了开头提到的三个页内麻烦：

- 某条记录更新变长需要在页内挪窝时，只要搬移高地址区的数据字节，再原地改掉 `inp[]` 里对应的 2 字节偏移量即可，外部游标持有的 `(pgno, index)` 逻辑槽号完全不受影响；
- 碰上几百 KB 的大 JSON 或二进制块时，绝不硬塞进叶子页把树的扇出率（Fanout）拖成链表。[`__bam_iitem()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/btree/bt_put.c) 一旦发现长度超过 `ovflsize` 阈值，只在叶槽里放一个很小的 `BOVERFLOW { pgno, tlen }` 描述符，正文由 `__bam_ovput()` 拆成独立的溢出页链表（Overflow Page Chain）外置存放；
- 原地覆盖更新已有键值时，[`__bam_ritem()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/btree/bt_put.c) 也不会把整条新旧记录全抄进 WAL。它会从头尾往中间夹逼，算出新旧字节串的公共前缀 `prefix` 和公共后缀 `suffix`，只把真正变动的中间切片写进差异日志：

```c
/* 先向缓冲池申请排他修改权（若开启 MVCC 且非本事务私有页，此处触发整页写时复制！） */
__memp_dirty(mpf, &page, thread_info, txn, priority, 0);

prefix = common_prefix(old_data, new_data);
suffix = common_suffix(old_data + prefix, new_data + prefix);
orig   = old_data[prefix : old_len - suffix];
repl   = new_data[prefix : new_len - suffix];

/* 铁律第一步：先生成含新旧差异与旧 PAGE.lsn 的日志，并将返回的新日志 LSN 写回页头 */
__bam_repl_log(dbp, txn, &LSN(page), PGNO(page), old_page_lsn,
               index, orig, repl, prefix, suffix);

/* 铁律第二步：日志入缓冲并回填 LSN 后，才真正搬移页内字节与偏移数组 */
__bam_ritem_nolog(dbc, page, index, NULL, data, type);
```

盯紧最后这两行调用的先后次序。整套 OLTP 引擎崩溃后还能严丝合缝恢复的秘密，就压在这两步的顺序约束里。

---

## 三、崩溃原子性与持久性：双链 LSN、WAL 先行法则与四遍恢复

为什么 `__bam_repl_log()` 必须卡在 `__bam_ritem_nolog()` 改动页字节之前，而且还要把刚拿到的日志序号当场写进页头的 `LSN(page)`？

顺着这两行调用往下，走进 [`__log_put_record_int()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/log/log_put.c) 的序列化现场就能看清。无论是页内增删 `__db_addrem`、中段替换 `__bam_repl`、节点分裂 `__bam_split` 还是事务提交 `__txn_regop`，都会统一在这里编码。每条落进日志缓冲区的记录，开头都固定带着三个字段：`rectype`（记录类型）、`txnid`（所属事务 ID）和 `prev_lsn`（同一事务上一条日志的 LSN）。后面再紧跟着具体访问方法的文件号、页号、旧页 `prev_page_lsn` 以及差异载荷：

```c
DB_SET_TXN_LSNP(txnp, &record_lsnp, &prev_lsnp);

LOGCOPY_32(env, bp, &rectype);
LOGCOPY_32(env, bp, &txnp->txnid);
LOGCOPY_FROMLSN(env, bp, prev_lsnp);      /* 指向本事务前一条日志，串成单事务逆序回滚链 */

for (field = spec; field->type != LOGREC_Done; ++field) {
    encode_fileid_pgno_dbt_or_page_lsn(bp, field);
}

__log_put(env, record_lsnp, &logrec, flags | DB_LOG_NOCOPY);
*prev_lsnp = *record_lsnp;                /* 推进事务描述符 txn->td->last_lsn */
*ret_lsnp  = *record_lsnp;                /* 返回给调用方写入数据页头 PAGE.lsn */
```

每落下一条 WAL 记录，引擎实际上同时织起了两条正交的因果链：

1. **按事务串联的 `prev_lsn` 逆向链**：如果业务跑到一半显式调用 `DB_TXN->abort()`，或者因为死锁被选为牺牲品，前面做过的非 MVCC 修改或 B-Tree 分裂早已写进了共享缓冲池，绝不能简单释放内存了事。[`__txn_undo()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/txn/txn.c) 会从 `txn->td->last_lsn` 出发，顺着每条记录头部的 `prev_lsn` 一路倒着抓回日志，交给 `__db_dispatch(..., DB_TXN_ABORT)` 逐条逆向抵消（包括回收刚分配的溢出页、撤回叶子槽修改），直到退回 `ZERO_LSN`。
2. **按物理页串联的 `PAGE.lsn` 水位锁**：刚生成日志时，记录只躺在内存 log buffer 里，不必每次改一个槽位就去调昂贵的磁盘 `fsync`。可一旦后台 Checkpoint 或缓冲池淘汰线程想把某张脏数据页 `P` 写回磁盘数据文件，Mpool 会先检查 `P` 页头的 `PAGE.lsn`。只要磁盘上已持久化的 WAL 末尾还没追上这个 `PAGE.lsn`，就必须先把日志缓冲区刷盘到该位点之后，才放行脏数据页写盘。

到这里，数据库教科书里常被混在一起的两条独立法则就清楚分开了。**WAL 先行法则（Write-Ahead Rule）**要求脏页落盘前对应日志必先落盘，它保的是原子性（Atomicity）：哪怕未提交脏页提前落盘，崩溃后也一定有据可查、能干净 UNDO。而**事务提交同步策略**保的则是持久性（Durability）：一旦向客户端返回 Commit 成功，掉电后能不能把还没来得及落盘的数据页 REDO 回来。

在 [`__txn_commit()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/txn/txn.c) 追加 `TXN_COMMIT` 记录时，libdb 把这笔持久性与延迟的取舍拆成了三档明确的故障承诺：

| 提交策略标志 | `commit()` 返回客户端前的物理动作 | 仅业务进程 `SIGKILL` 猝死 | 整机内核崩溃或拔电源掉电 |
| --- | --- | --- | --- |
| `DB_TXN_SYNC`（默认） | 将含 `TXN_COMMIT` 在内的日志刷入存储介质并完成同步 | 已确认事务完整恢复 | 只要底层文件系统与磁盘兑现持久化刷盘语义即可完整恢复 |
| `DB_TXN_WRITE_NOSYNC` | 调用 `write()` 将日志移交操作系统页缓存，省去 `fsync` 阻塞 | 依赖存活的 OS Page Cache 仍可恢复 | 尚在内核缓冲区未落盘的最近几毫秒已确认事务可能丢失 |
| `DB_TXN_NOSYNC` | 提交日志仅留在用户态共享内存日志缓冲区，后台异步刷写 | 随共享内存生命周期而定 | 最近一批已确认事务直接丢失，换取极致内存级提交吞吐 |

当机器真从崩溃中重启、带着 `DB_RECOVER` 打开环境时，[`__db_apprec()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/env/env_recover.c) 会按四遍扫描（4-Pass Recovery）完成收尾：

- **Pass 0 & Pass 1（定锚与点名）**：先找到最近一次 Checkpoint 起点并向前扫描日志，重建文件号到数据库的映射；同时清点出哪些 `txnid` 见到了 `TXN_COMMIT`（赢家 Winner），哪些到日志末尾仍未提交（输家 Loser）；
- **Pass 2（逆向拔除输家脏写）**：从日志末尾向后倒扫，对所有输家事务执行 `DB_TXN_BACKWARD_ROLL`（UNDO）；
- **Pass 3（正向补齐赢家承诺）**：再从起点向前顺扫，对所有赢家事务执行 `DB_TXN_FORWARD_ROLL`（REDO）。

这里还有个更现实的边角问题：崩溃时有些数据页已经刷盘、有些没刷，万一恢复程序自己跑到一半又断电重启怎么办？libdb 的每条页面恢复函数只要核对日志记录里的两个 LSN 和磁盘当前页头的 `page_lsn`，天生就带**严格幂等性（Idempotence）**：

```c
/* 正向 REDO：只有当磁盘页恰好停在本次修改前的旧水位时，才重放后像并推高 page_lsn */
if (REDO && page_lsn == record.prev_page_lsn) {
    apply_after_image_or_operation();
    page_lsn = record_lsn;
}
/* 逆向 UNDO：只有当磁盘页确实包含本次脏修改时，才回退前像并降回 prev_page_lsn */
if (UNDO && page_lsn == record_lsn) {
    apply_before_image_or_inverse_operation();
    page_lsn = record.prev_page_lsn;
}
```

即便恢复过程反复中断十次，已经重放过的赢家页（`page_lsn == record_lsn`）和从未沾染脏写的干净页（`page_lsn == prev_page_lsn`）都会被准确跳过，不多改也不漏改。

---

## 四、从页级 MVCC 到 SSI：不加阻塞读锁，怎样抓出写偏斜？

单写链路和崩溃恢复闭环之后，接下来就到了并发最难啃的一块。在默认锁模式下，读操作为了防止不可重复读而持有的读锁会挡住写者，写者的排他锁又会卡住读者。为此，libdb 提供了由 `DB_MULTIVERSION` 与 `DB_TXN_SNAPSHOT` 开启的多版本缓冲池。而在当前社区分支里，依照 [`RFC 0003`](https://github.com/berkeleydb/libdb/blob/c4811dc87/rfc/0003-ssi-serializable-snapshot-isolation.md)，`DB_TXN_SNAPSHOT` 已经被直接升级为完整的 Cahill 可串行化快照隔离（Serializable Snapshot Isolation, SSI）：

![libdb 页级 MVCC 快照可见性与 SSI 读写反依赖（rw-conflict）环检测](/images/diagrams/aug-store-libdb-mvcc-ssi.svg)

### 4.1 惰性快照获取、整页写时复制（COW）与 Freezer 冷冻换出

PostgreSQL 和 InnoDB 习惯在每条行记录的头部塞入隐藏事务号和回滚指针，因为它们懂表 Schema、知道每行边界在哪里。libdb 的底层核心只是一个不懂行结构的通用页引擎。为了让上层 B-Tree 的二分查找代码一行不改就能用上多版本，它选择直接在缓冲池 `MPOOL` 这一层做**页级写时复制（Page-Level Copy-on-Write）**。

往下翻源码，把这套页级 MVCC 真正跑稳，还要解决三个很具体的工程细节。

第一是快照时间戳 `read_lsn` 的惰性获取（Lazy Snapshot Acquisition）。调用 `__txn_begin()` 时，`td->read_lsn` 和 `td->visible_lsn` 会被初始化成无穷大 `MAX_LSN`。直到该事务（或嵌套子事务溯源找到的顶层父事务）第一次通过 [`__memp_fget()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/mp/mp_fget.c) 真正触碰多版本页面时，引擎才调 `__log_current_lsn_int()` 拍下那一刻的日志水位作为快照上界。这样做的好处很直接：如果事务开启后先做了一堆网络准备或非多版本操作，就不会白白攥着一个过老的快照去拖住历史版本回收。

第二是整页拷贝与防撕裂的可见性判定。当写事务调 `__memp_dirty()` 去改一张还不属于自己私有的多版本缓冲页时，`makecopy` 分支会立刻分配一个新的缓冲头 `alloc_bhp`，把整张 4 KiB/8 KiB 页面原样 `memcpy` 过去。随后它通过 `SH_CHAIN_INSERT_AFTER` 把新页插进该 `(file, pgno)` 版本链 `vc` 的最新端，并把 `td_off` 指到当前写事务；等到写事务提交、把提交日志 LSN 写进 `td->visible_lsn` 之后，这个新版本才对后来者可见。并发读者顺着版本链从新往旧找第一个满足 `BH_OWNED_BY(本事务)` 或 `BH_VISIBLE(read_lsn)` 的缓冲帧时，[`src/dbinc/mp.h`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/dbinc/mp.h) 里的 `BH_VISIBLE` 宏甚至把 `visible_lsn` 拆成文件号与偏移量两次 32 位读取。源码注释专门解释了原因：就算正好撞上写者并发赋值的那一刻、只读到半截 LSN，还没写到的另一半仍停在 `UINT32_MAX`，比较结果会保守地落向“未来不可见”那一侧。

第三是长事务逼出来的 Freezer 冷冻机制。整页 COW 最大的软肋很明显：哪怕只改 10 个字节，也得复制整张 8 KiB 页。要是某个慢查询捏着半小时前的 `read_lsn` 迟迟不结束，它后面攒下的一整串旧 `BH` 就统统不能被标成 `BH_OBSOLETE` 回收，缓冲池很快就会被撑满。为此，[`__memp_bh_freeze()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/mp/mp_mvcc.c) 在内存承压时会把旧版本的页面字节刷进 `__db.freezer.<cache>.<bucket>.<pagesize>` 临时文件，内存里只留一个轻量的 `BH_FROZEN` 空壳头；真有慢读者访问到它时，再按需解冻（Thaw）读回内存。这也顺带暴露了页级 MVCC 的代价传导链：长快照不只是多占内存，还会直接演化成额外的临时盘读写 I/O。

### 4.2 双路径捕获 `rw-antidependency`：在不阻塞读的前提下消灭写偏斜

有了页级 MVCC 快照读，读写互不阻塞的问题是解决了，可开头提到的**写偏斜（Write Skew）**依然能钻空子。拿经典的医院值班表举个例子：规则要求至少留一名医生在岗，当前页 `P_A`（张医生在岗）和页 `P_B`（李医生在岗）的最新可见版本都在 `L20`。事务 T1 和 T2 同时在 `read_lsn = L50` 的快照下读完 `P_A` 和 `P_B`，两边都看到有两个人在岗。于是 T1 安心改写 `P_B` 把李医生改成休假，T2 同时改写 `P_A` 把张医生改成休假。因为它们改的是两张完全不同的物理页，写锁互不冲突，普通快照隔离会放行两边双双提交，结果医院空无一人。

怎么在不退回阻塞式共享读锁的前提下抓出这类异象？Michael Cahill 提出的 SSI 定理给出了一个非常漂亮的判据。所谓“读写反依赖”（`R --rw--> W`），直白讲就是：读者 `R` 读到了某个对象的旧版本，而并发写者 `W` 随后覆写了它的新版本（仿佛 `R` 必须排在 `W` 之前才说得通）。定理证明，任何破坏可串行化的写偏斜，在并发依赖图里必然会出现至少两条首尾相连的反依赖边：`T1 --rw--> T2 --rw--> T3`（其中 `T3` 也可能就是 `T1` 自己）。夹在中间、既充当别人写端又充当另一条边读端的 `T2`，就是这个危险结构的**枢轴（Pivot）**。

对照前文的时序图可以发现，因为“先读后写”和“先写后读”到达现场的先后次序不同，libdb 必须在两个子系统里分别埋点，才能把所有 `rw` 边收齐：

1. **锁表路径（先读后写：`R` 先读留痕，`W` 后到拿写锁）**：[`DB_LOCKOBJ`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/dbinc/lock.h) 原本只维护普通互斥锁的持有队列 `holders` 与等待队列 `waiters`。顺带一提，普通加锁在 [`__lock_get_internal()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/lock/lock.c) 里既要与 `holders` 兼容，也不能插队越过更早排队的冲突 `waiter` 以防写饥饿；若真出现环形等待，则由 `lock_deadlock.c` 构造 `locker × locker` 位图检出环并挑牺牲品返回 `DB_LOCK_DEADLOCK`。为了支持 SSI，锁对象上专门挂了第三条绝不阻塞写者的 `sireaders` 链表：快照读者每读一页，就悄悄挂上一枚 `DB_LOCK_SIREAD` 标记；稍后写者 `W` 来拿 `DB_LOCK_WRITE` 时，顺手把 `sireaders` 扫一遍：

```c
for (siread = obj->sireaders; siread != NULL; siread = next) {
    if (writer == siread->holder)
        remove_own_siread();
    else if (reader_is_still_concurrent(siread, writer)) {
        TXN_SYSTEM_LOCK(env);                 /* 与提交期枢轴判定严格串行化 */
        F_SET(writer_td, TXN_DTL_WCONF);      /* 标记 W 处于某条 rw 边的写入端 */
        F_SET(reader_td, TXN_DTL_RCONF);      /* 标记 R 处于某条 rw 边的读取端 */
        TXN_SYSTEM_UNLOCK(env);
    }
}
```

2. **版本链路径（先写后读：`W` 已写出新版本甚至已提交，旧快照 `R` 后到跳过它）**：在 [`__memp_si_rwconflict()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/mp/mp_fget.c) 里，快照读者顺着 `BH` 版本链找到满足 `visible_lsn <= read_lsn` 的旧版本后，并不会立刻返回。它会掉头沿着版本链向更新（Newer）的方向再回扫一遍：只要发现更新版本的拥有者还在运行，或者是在本读者 `read_lsn` 之后才提交的，就说明自己为了维持旧快照而“跳过了一笔并发新写入”，于是当场补记一条 `R --rw--> W`（置位 `R.RCONF` 与 `W.WCONF`）。

到了 [`__txn_commit()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/txn/txn.c) 准备提交的最后关口，引擎只需在 `TXN_SYSTEM_LOCK` 保护下检查当前事务是否同时亮起了 `TXN_DTL_RCONF` 和 `TXN_DTL_WCONF`。只要两个标志同时命中，就说明它正是危险结构的枢轴，提交被当场拒绝并返回 `DB_SNAPSHOT_CONFLICT`，交由应用层整事务回滚重试。两条捕获路径也会在满足条件时提前收网。锁表路径如果发现读者已带 `WCONF` 且已提交，或者写者自己已带 `RCONF`，就会直接返回 `DB_SNAPSHOT_UNSAFE`。版本链路径如果发现读者已带 `WCONF`（自己就是枢轴），或者新版本写者已带 `RCONF` 且已提交（它成了漏网的枢轴），则会直接返回 `DB_SNAPSHOT_CONFLICT`。提交期的双标志检查算是最后一道兜底。

另外还有两个细节值得留意。一是 `TXN_DETAIL` 的寿命延长：如果读者 `T1` 刚提交并释放句柄，写者 `T2` 才姗姗来迟，引擎不能因此漏记第一条边。挂有 `SIREAD` 标记的 `TXN_DETAIL` 会靠原子引用计数 `si_ref` 续命，直到全局最老快照越界后才交由后台 GC 回收。二是冲突粒度的代价：当前检测建立在物理页（Page Granularity）而非单键上，高并发争抢同一张热点小页时会带来假阳性（False Positive）连坐中止，业务选型时要把这笔吞吐开销算进去。

---

## 五、物理复制、逻辑 CDC 的鸿沟，以及 OLTP 与 OLAP 的设计镜像

顺着 WAL 再往外看一步，libdb 提供了按 LSN 顺序读日志的游标 `DB_LOGC`，还自带一套高可用复制子系统（`src/rep/`）。很多人看到这里自然会问：能不能直接拿 `DB_LOGC` 当现成的业务变更数据捕获（CDC）流来消费？

翻开 [`__rep_apply()`](https://github.com/berkeleydb/libdb/blob/c4811dc87/src/rep/rep_record.c) 的复制状态机，就能看出“物理复制”和“逻辑 CDC”其实是两回事。主库发出的 `REP_LOG` 消息在网络上可能丢包或乱序到达，从库因此维护着两个水位：`ready_lsn`（紧挨着本地持久前缀、下一条期望落盘的日志位点）和 `waiting_lsn`（暂存队列里最早一条超前到达记录的位点）。收到 `incoming_lsn > ready_lsn` 的超前日志时，从库绝不敢跳着应用，而是以 `DB_NOOVERWRITE` 先存进内部临时库 `__db.rep.db`，同时调 `__rep_loggap_req()` 向主库讨要 `[ready_lsn, waiting_lsn)` 这段缺失日志。只有等缺口补齐、`ready_lsn` 追平 `waiting_lsn`，暂存记录才会被连续排空落盘。

为什么物理复制必须死守连续的字节级 WAL 前缀？因为 libdb 的 WAL 面向的是物理页和访问方法恢复，不是面向业务模型的逻辑行事件：

- 一次业务层面的 `DB->put(key, large_val)`，在 WAL 里会拆成分配溢出页、写入多段溢出链、分裂 B-Tree 叶子、更新父页分隔键、前缀压缩替换叶槽等五六条物理记录；
- 一条单独的 `__bam_repl` 日志里只留了截掉首尾公共部分的中段差值，脱离当时的旧页镜像或完整上下文，根本拼不出业务要的完整新旧 JSON；
- 未提交事务的脏日志和最终回滚的日志全都混在同一条物理流里，也没有类似 PostgreSQL Logical Decoding 的复制槽（Replication Slot）与 Schema 注册契约。

因此，如果业务确实需要可靠的事件驱动发布，最稳妥的做法还是在同一个 `DB_TXN` 事务里顺手写一张 Outbox 队列表，把底层物理 WAL 安心留给崩溃恢复和同构从库复制。

读完这套源码回头看，从 OLAP 与大数据系统跨界过来最有意思的收获，就是看清两类引擎在几乎每个设计路口上做出的相反取舍：

| 核心工程矛盾 | OLTP 页式引擎（以 libdb 为代表） | 分析型 OLAP / 湖仓系统（列存与批处理） |
| --- | --- | --- |
| **物理存储与读写基本单位** | 4–8 KiB Slotted 行存页；极力保单键微秒级点查与原地局部修改 | 数 MB 不可变列存块（Parquet / SSTable）；靠字典/RLE 压缩与列裁剪榨干扫描带宽 |
| **并发与结构变更路径** | 前台精细区分逻辑页锁、短时缓冲 Latch、Pin 引用与页分裂栈重试 | 写入生成不可变新文件，靠 Catalog 原子切换快照 Manifest，后台异步做大粒度 Compaction |
| **故障原子性与崩溃恢复** | 严守 WAL 先行法则，靠 `prev_lsn` 与 `PAGE.lsn` 对原地脏页做四遍幂等 REDO/UNDO | 失败任务直接丢弃未发布临时文件，几乎无需原地逆向涂改已有数据块 |
| **隔离性与多版本成本** | 页级 COW 链 + `SIREAD` 反依赖环检测，长事务直接挤压缓冲池并触发 Freezer 换出 | 查询天然绑定不可变历史快照文件，多版本主要体现为对象存储上的空间保留成本 |

把散落在几十个 `.c` 文件里的机制收束起来，整套 libdb 内核其实就是靠十条环环相扣的不变量咬合运转的：

1. 公共 `_pp` 包装器守住环境、复制角色与事务归属边界，自动提交同样走完整本地事务；
2. 无 `pin` 严禁解引用页面内存，无排他 `latch` 严禁改动页面字节，长生命周期逻辑 `lock` 绝不替代前两者；
3. B-Tree 一旦触发跨页分裂，旧搜索栈物理坐标当即作废，必须释放旧栈回退重搜；
4. 任何脏数据页落盘前，其页头 `PAGE.lsn` 对应的 WAL 记录必须已先持久化落盘；
5. 单事务的所有日志通过 `prev_lsn` 严格单调前指，确保中途 `abort` 能逆序撤销每一处物理副作用；
6. 崩溃恢复仅在 `page_lsn == prev_page_lsn` 时正向 REDO、在 `page_lsn == record_lsn` 时逆向 UNDO，天然幂等；
7. 快照读仅可见本事务私有页或 `visible_lsn <= read_lsn` 的已提交页版本，并发读半截 LSN 保守判为不可见；
8. 历史多版本页只有在早于全局最老活跃快照后才允许回收，内存承压时只能冻结换出到 Freezer 而不能强拆可见性；
9. SSI 的 `RCONF / WCONF` 冲突标记写入与提交期枢轴检查受同一把系统锁串行化保护，且 `SIREAD` 痕迹随 `si_ref` 跨越句柄生命周期存活；
10. 物理复制从库只推进无缺口的连续 WAL 前缀，乱序超前记录必须暂存等待补洞，绝不跳号应用。

---

## 源码阅读路线、构建记录与基线说明

如果想亲手切进这份代码库核对上面的闭环，建议按由浅入深的六条小路径单步跟踪。先顺着 `__db_put_pp -> __bamc_put -> __bam_iitem` 走通一次不分裂的原地更新，核对差异日志与 `PAGE.lsn` 回填；再故意塞满一页，观察 `DB_NEEDSPLIT` 释放搜索栈与重试的过程。接着跟踪 `__lock_get_internal` 和 `__lock_detect`，把正常锁排队与位图死锁破环区分开；随后到 `__memp_fget` 和 `__memp_si_rwconflict` 里看整页 COW 与 SSI 双路径冲突捕获。最后对照 `__log_put_record_int`、`__db_apprec` 和 `__rep_apply`，把崩溃恢复与乱序补洞串起来。

在本地 Linux / GCC 环境下编译静态库及配套诊断工具（`db_printlog`、`db_recover`、`db_verify`、`db_archive`）时，有个小坑。`configure` 虽然探测到 POSIX AIO 在 `librt` 里，却没有自动把 `-lrt` 写进最终链接参数，需要手动传入 `LIBS`：

```bash
cd build_unix
../dist/configure --disable-shared --disable-replication
make -j4 LIBS='-lrt -lpthread'
```

编出来的 `db_printlog` 是下一步动手实验最顺手的显微镜。后续可以构造一组并发双事务写偏斜用例，现场触发 `DB_SNAPSHOT_CONFLICT`，再顺手对照一次含大对象溢出与分裂的 `DB->put` 在物理日志里到底展开了哪些记录。

- **源码基线**：[berkeleydb/libdb](https://github.com/berkeleydb/libdb) 社区分支 `v5.3.34`（提交 [`c4811dc8`](https://github.com/berkeleydb/libdb/commit/c4811dc87)）。相比早年 Oracle 官方停更的 5.3.28，该社区基线已合入 [`RFC 0003`](https://github.com/berkeleydb/libdb/blob/c4811dc87/rfc/0003-ssi-serializable-snapshot-isolation.md)（将 `DB_TXN_SNAPSHOT` 升级为 SSI，注意当前 SSI 尚不支持 XA/2PC `prepare()`）、B-Tree Root Snapshot 乐观快路、Cache Cooling 以及 `io_uring`/POSIX AIO 异步后端等关键演进。
- **复核记录（2026-12-03）**：本地快照 HEAD 与文中 pin 同为 `c4811dc87`。逐条核对了 `env_open.c` 的子系统启动顺序与 pgin/pgout 注册、`db_page.h` 的 26 字节页头、`bt_search.c` 的 Root Snapshot 快路与二分步长、`bt_cursor.c` 的 `DB_NEEDSPLIT` 重试循环、`bt_put.c` 的前后缀差异日志、`log_put.c` 的记录头序列化、`txn.c` 的三种提交档位与 `DB_TXN_SNAPSHOT`→`TXN_SNAPSHOT_SAFE` 折叠，以及 `env_recover.c` 的 Pass #0–#3、`mp_fget.c`/`mp_mvcc.c` 的惰性 `read_lsn`、整页 COW 与 Freezer、`lock.c`/`txn.c` 的 SSI 双路径与 `si_ref`、`rep_record.c` 的乱序补洞。主干机制与代码一致；本次只做了两处精确化：`BH_VISIBLE` 是分两次 32 位读取而非“两次校验”，并补记了 SSI 提前中止错误码 `DB_SNAPSHOT_UNSAFE`（锁表路径）与 `DB_SNAPSHOT_CONFLICT`（版本链与提交期）的分工。
- **本次未验证**：没有重新编译 libdb，也没有构造写偏斜用例实跑 `DB_SNAPSHOT_CONFLICT`；构建参数与运行结论仍来自 2026-08 的记录。
