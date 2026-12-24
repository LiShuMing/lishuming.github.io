---
title: "执行引擎深水区三题：COW Column 内存所有权、多列 Runtime Filter 与分布式精确 Count Distinct"
date: 2026-11-22T18:10:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "cow-column-multicolumn-rf-and-exact-count-distinct"
categories:
  - 数据库
tags:
  - 执行引擎
  - Copy-on-Write
  - Runtime Filter
  - StarRocks
  - ClickHouse
  - DuckDB
  - Velox
description: "结合 StarRocks BE/FE 源码与生产缺陷复盘，并横向对照 ClickHouse、Doris、DuckDB、Velox、Trino、Snowflake、Databricks Photon、BigQuery 与学术界 Predicate Transfer，深入剖析执行引擎中 COW Column 内存所有权、多列全局 Runtime Filter 跨 Exchange 路由下推，以及大规模分布式精确 COUNT(DISTINCT) 的多阶段拓扑与抗倾斜设计。"
draft: false
toc: true
math: true
---

在一套 30 TB 级的分布式向量化 MPP 引擎上，下面这条分析查询并不算稀奇：

```sql
SELECT
    l.country,
    COUNT(DISTINCT l.user_id)   AS uv,
    COUNT(DISTINCT l.device_id) AS dv,
    COUNT(map_keys(l.ext_tags)) AS tag_cnt
FROM fact_events l
JOIN dim_campaigns r
  ON l.campaign_id = r.campaign_id
 AND l.event_date  = r.event_date
WHERE r.channel = 'search'
GROUP BY l.country;
```

SQL 只有十来行，可顺着它在执行引擎里的流转路径往下走，每跨一步都会撞上一道不好绕的工程坎。

最先遇到的是列内存怎么传。`map_keys(l.ext_tags)` 既要往后保留原本的 `ext_tags`，又要构造出它的键数组列。一批批数据（`Chunk`）在 `Scan → Project → Filter → Join → Aggregate` 之间高速流转，如果算子每次改一列都整块深拷贝，大量 CPU 周期会白烧在 `memcpy` 上。反过来，如果放任裸指针或普通智能指针就地修改，CTE 共享、常量列展开或 `MapColumn` 子列复用处又可能悄悄写坏兄弟列，酿成极难复现的线上崩溃。

接着走到表连接。`dim_campaigns` 过滤完 `channel = 'search'` 后只剩极少数据，但连接键是双列 `(campaign_id, event_date)` 且走 Shuffle Join。每个 Join Build 实例手里只拿着按 `hash(campaign_id, event_date) % N` 路由到自己的那一小撮键。要想把运行期过滤器推过 `ExchangeNode`、在进网络前先把 99% 无效事实行掐掉，Scan 端就得同时凑齐所有分区列算联合哈希。可偏偏列存引擎习惯延迟物化（先解码过滤列、筛完行号再读其余列），单列索引谓词根本摸不到还没解码的另一列。

最后卡在聚合。`COUNT(DISTINCT user_id)` 和 `COUNT(DISTINCT device_id)` 不像 `SUM` 那样能在各节点算完直接相加，必须在某个节点把相同的 `(country, user_id)` 聚到一起。一旦 `country = 'CN'` 占了 80% 流量，按 `country` 分区的三阶段聚合很快就会单点 OOM。要是为了一次算两个去重而把每行粗暴复制两份（`Expand`），30 TB 表的 Shuffle 流量马上翻倍，遇到五列去重就是五倍放大。

表面上看，**Copy-on-Write Column（写时复制列）**、**多列 Runtime Filter（运行时过滤）**和**分布式精确 `COUNT(DISTINCT)`** 分属内存模型、连接剪枝与聚合规划三个模块。退后一步，它们其实在回答同一个底层问题：数据在多阶段算子和跨节点流水线里流动时，怎么把多余的内存拷贝、无效扫描和网络搬运压下来，同时守住隔离性、路由正确性和抗倾斜三条底线？

我顺着 StarRocks FE/BE 的真实源码和几次历史 PR（包括落地后的线上崩溃与默认回退复盘）把这条线捋了一遍。同时横向对照了 ClickHouse、Apache Doris、DuckDB、Meta Velox、Apache Arrow/DataFusion 和 Trino 等开源引擎。云数仓里的 Snowflake、Databricks Photon、BigQuery，以及学术界的 LIP、Predicate Transfer、RPT+ 也会放进同一张坐标系。下面按执行顺序，把这三道题的设计空间和暗礁逐个摊开。

---

## 一、执行引擎的内存所有权博弈：从 COW Column 源码到真实崩溃复盘

### 1.1 为什么非要在“深拷贝”和“原地写”之间走钢丝？

向量化引擎按批（`Chunk` / `Block` / `DataChunk` / `RecordBatch`，通常 1024–4096 行）在算子间传递列数组。一个很自然的问题是：既然怕写坏别人的数据，算子每次要改一列——比如做 `filter()` 压实存活行、给 `NullableColumn` 补空值位图，或者把 `ConstColumn` 展开成普通列——之前，老老实实 `column->clone()` 深拷贝一份不就行了吗？

StarRocks 源码里自带一份专门测拷贝开销的微基准 `be/src/bench/cow_bench.cpp`。在 104 核 3.2 GHz 机器上，拿 4096 行的标准 Chunk 对比 `column->clone()` 深拷贝和 `Column::mutate(std::move(col))` 写时复制独占迁移，差距非常直观：

| 列类型与规模（单 Chunk 行数） | `column->clone()` 深拷贝 CPU 耗时 | `Column::mutate()` 独占复用 CPU 耗时 | 延迟差距 |
| :--- | ---: | ---: | ---: |
| `BIGINT`（4,096 行） | 2,028 ns | 302 ns | ~6.7× |
| `DECIMAL`（4,096 行） | 23,267 ns | 299 ns | ~77.8× |
| `VARCHAR(10)`（4,096 行） | 33,013 ns | 402 ns | ~82.1× |
| `VARCHAR(100)`（4,096 行） | 224,828 ns | 1,022 ns | **~220×** |
| `VARCHAR(1000)`（4,096 行） | 2,219,392 ns | 1,242 ns | **~1,787×** |
| `JSON`（4,096 行） | 47,770 ns | 480 ns | ~99.5× |
| `STRUCT<VARCHAR, UINT64>`（4,096 行） | 24,549 ns | 566 ns | ~43.4× |
| `VARCHAR(100)`（4,096,000 行大块） | 256,827,582 ns（256.8 ms） | 3,313 ns（3.3 µs） | **~77,521×** |

光看定长整型就差出近 7 倍；一旦碰上变长字符串、JSON 或嵌套 `STRUCT`/`MAP`，深拷贝从纳秒级直接滑进毫秒级，而且每次分配还会刷穿 L2/L3 缓存，把内存分配器搅得很不安生。

可反过来，如果干脆放弃隔离，让所有算子拿着 `std::shared_ptr<Column>` 随意原地改，下面四种常见现场随便撞上一个就会出事故：

- **Multicast CTE / Broadcast 分叉**：同一个 `Chunk` 同时发给下游两条 Pipeline，消费者 A 原地 `filter()` 改短了数组长度，消费者 B 紧接着就越界读崩溃。
- **表达式公共子列复用**：同一个 `Chunk` 里 `Project` 把上游列原样直通，同时拿它算新列，或者 `map_keys(c2)` 零拷贝借走了 `MapColumn` 内部的子列。
- **常量列与字典列共享**：表达式缓存了常量 `ColumnPtr`，下游一原地改动，后面所有批次全被污染。
- **哈希表/排序缓冲驻留**：`HashJoin` Build 侧或 `ChunksSorter` 长期抓着输入列指针，上游如果复用缓冲区原地覆写，结果就会静默算错。

两边都走不通，中间解就很自然地浮了出来：**Copy-on-Write（写时复制，COW）**。共享时一律只读；真要修改之前，先看一眼引用计数是不是 1。只有自己一个人用，就零拷贝原地改；还有别人共享，再掏钱深拷贝出一份独占副本。

### 1.2 解剖 StarRocks `Cow<Derived>`：编译期契约与运行期分流

StarRocks 在 `#56286`、`#56287`、`#56662` 等提交中，借鉴 ClickHouse 和 Rust 的所有权思路，在 `be/src/common/cow.h` 写了侵入式写时复制基类 `Cow<Derived>`。`class Column : public Cow<Column>` 从 C++ 类型层面就把“只读共享”和“独占可变”切开了。

![执行引擎内存所有权模型：COW Column 状态机、三大生产暗礁与竞品分层对照](/images/diagrams/exec-cow-column-ownership-and-traps.svg)

整套设计靠四个部件咬合在一起：

1. **侵入式原子引用计数 `RCPtr<T>` 与 `_use_count`**：把计数（`std::atomic<uint32_t>`）直接塞进 `Column` 对象头里，省掉 `std::shared_ptr` 额外堆分配控制块和二次解引用的开销。
2. **独占可变指针 `MutPtr<T>`（别名 `MutableColumnPtr`）**：显式删除了拷贝构造函数（`MutPtr(const MutPtr&) = delete;`），只许 `std::move` 交接所有权。新 `create()` 出来的列默认都是 `MutablePtr`，编译器直接拦住“把可变列偷偷复制出第二份引用”的写法。
3. **只读共享指针 `ImmutPtr<T>`（别名 `ColumnPtr`）**：底层攥着 `const T*`，可以随便拷贝共享（递增 `_use_count`），但只能调 `const` 方法。更关键的是 `ImmutPtr(const MutPtr<U>&) = delete;` 堵死了“手里留着可变句柄、同时又拷贝出只读句柄”的后门：想发布成共享只读列，必须 `std::move(mut_ptr)` 把可变权交出去。
4. **变色龙包装指针 `ChameleonPtr<T>`（别名 `WrappedPtr`）**：专管嵌套复合列里的子列字段，比如 `NullableColumn` 的 `_data_column` / `_null_column`、`ArrayColumn` 的 `_elements` / `_offsets`，以及 `ConstColumn` 的 `_data`。它借着 C++ 的 `const` 重载做权限传染：外层只读时它退化成只读 `ImmutPtr`，外层安全转成可变后它才露出可变指针。

算子手里拿着只读 `ColumnPtr`、确实需要改动时，入口是 `Column::mutate(std::move(ptr))`：

```cpp
// be/src/column/column.h
static MutablePtr mutate(Ptr ptr) {
    MutablePtr res = ptr->try_mutate(); // ref==1 时不克隆，此时 use_count 临时变为 2
    ptr.reset();                        // 立刻释放旧句柄，use_count 降回 1
    res->mutate_each_subcolumn();       // 浅层遍历子列，对 _data/_null/_elements/_offsets 各自触发 COW
    return res;
}
```

这段四行代码藏着一个容易看漏的细节。`try_mutate()` 返回 `res` 那一刻，形参 `ptr` 还没析构，所以哪怕原本独占，`_use_count` 也会短暂从 1 跳到 2。紧接着 `ptr.reset()` 必须抢在 `res->mutate_each_subcolumn()` 和返回前把计数压回 1。要是少了这句，调用方拿到 `res` 时计数还是 2，下一次再 `mutate` 就会白白多做一次深拷贝。

为了照顾高频热路径，在开发者确信生命周期安全的地方，`Cow` 还留了一扇逃生舱：`as_mutable_raw_ptr()` 和 `as_mutable_ref()`，用来跳过原子计数增减。可恰恰是这扇逃生舱加上存量代码的惯性，埋下了后面的三座大坑。

### 1.3 从落地到默认关闭：StarRocks COW 踩过的三座真实暗礁

光看设计文档，COW Column 几乎挑不出毛病。可我翻了一遍 StarRocks 的提交历史，看到的却是一条很扎心的曲线。最早在 `#56286`/`#56287` 引入 COW，随后经 `#66037`/`#66740` 加固语义，接着在 `#66805` 修 `ChunkPtr` 冲突、在 `#67314` 修 `mutate` 后的 Heap-Use-After-Free。到了 2026 年 5 月的 `#73480`，团队把 `enable_cow_optimization` 的默认值改回了 `false`，提交标题写得很直白：`Disable COW optimization due to design flaws causing crashes`。

这三次真实故障，把“事后给存量可变引擎嫁接 COW”会踩的坑暴露得一清二楚。

**第一座暗礁是容器层和列层的双层所有权失明（`#66805`）**。StarRocks 流水线里传来传去的是 `ChunkPtr`（即 `std::shared_ptr<Chunk>`），`Chunk` 里面再装着一组 `ColumnPtr`。问题来了：一旦某个 `ChunkPtr` 被 Multicast CTE 或缓存复制了一份，此时外层 `chunk_ptr.use_count() == 2`，但里面的每一列 `Column` 依然只被这一个 `Chunk` 指向——`column->use_count()` 明晃晃地等于 `1`。消费者 A 调 `try_mutate()` 时只盯着列自己的计数，以为只有自己一个主人，直接原地覆写内存，把消费者 B 正在读的同一份 `Chunk` 给毁了。只要 `Chunk` 壳层允许共享，单看列层引用计数就判不出真正的独占性。

**第二座暗礁是包装列析构与裸指针悬空引发的 Heap-Use-After-Free（UAF，即内存已释放、裸指针还在继续读写，`#67314`）**。早期代码里有一处典型写法：`unfold_const_column(ColumnPtr&& column)` 先 `auto mut_column = Column::mutate(std::move(column))`，把常量列展开后返回 `const_column->data_column()->as_mutable_ptr()`。另一处 `OlapTableSink::_validate_data` 更隐蔽：先抓出裸指针 `auto* column_ptr = chunk->get_column_raw_ptr_by_slot_id(...)`，紧接着调 `chunk->update_column(nullable->data_column(), desc->id())` 用内部数据列顶掉外层 `NullableColumn`。旧的 `NullableColumn` 一析构，前面握着的裸指针或没移交好所有权的子列引用就悬空了，后面一碰就 UAF。

**第三座暗礁是复合列子列跨列别名与逃生舱失控（`#73480`）**。看看 `#73480` 里附带的极简复现用例 `test/sql/test_map/T/test_map_function_cow`：

```sql
SELECT count(c1), count(c2), count(mp)
FROM (SELECT *, map_keys(l.c2) mp FROM test_map l) t
WHERE mp[1] + c1 < 1000 AND mp[1] + c1 > 100;
```

为了零拷贝，`map_keys(l.c2)` 直接把 `MapColumn c2` 肚子里的 `_keys` 和 `_offsets` 子列指针装进了新拼出的 `ArrayColumn mp`。现在同一个 `Chunk` 里并排住着 `c2` 和 `mp`：两个外壳的引用计数都是 `1`，但里面的 `_keys` 和 `_offsets` 引用计数是 `2`。等到后面的 `WHERE` 过滤整块 `Chunk` 时，只要链路上有一处老代码用 `as_mutable_raw_ptr()` 绕过了 `try_mutate()`，或者 `mutate_each_subcolumn()` 只做浅检查、漏掉深层嵌套（如 `Nullable(Array(Nullable(String)))`），隐患就会爆发。原地删改 `c2` 的 `_offsets` 会把 `mp` 的偏移数组一并改乱，下一行读出来直接段错误。

把这三件事串起来，核心教训就很清楚了。为什么 ClickHouse 和继承其内核的 Apache Doris 跑 `COW<IColumn>` 常年稳当，StarRocks 事后改造却步步惊心？因为 ClickHouse 从第一天就定死了规矩：容器 `Block` 按值传递而非 `shared_ptr` 共享，而且所有算子入口拿到的列默认只读 `ColumnPtr`，代码库里没有大面积绕开 COW 的历史 `mutable` 路径。而在一个演化多年的大型可变引擎上事后补装 COW，哪怕只剩 1% 的旧算子还在偷偷调 `as_mutable_raw_ptr()`，也足以击穿整条所有权防线。

### 1.4 开源、闭源与学术界引擎的六大内存所有权路线横评

跳出单个引擎往外看，整个数据库生态在“列内存所有权”上其实分化出了几条很不一样的设计哲学：

| 引擎 / 体系 | 共享与保护粒度 | 写入前动作 | 嵌套列 / 切片共享处理 | 原子引用计数开销 | 核心工程权衡 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **ClickHouse / Apache Doris** | 对象级（`COW<IColumn>`，`boost::intrusive_ptr`） | 显式 `IColumn::mutate(std::move(col))`，按值传递 `Block` 杜绝容器双层共享 | `WrappedPtr` 递归 `mutate` + 禁止隐式裸可变指针 | 每次列传递 / 拷贝均需原子增减 | 从 Day 1 强制不可变契约时非常优雅；跨线程高频传递短命列时原子操作有轻微缓存行争用 |
| **StarRocks** | 对象级（`Cow<Column>`，自研 `RCPtr`） | `Column::mutate()` + 存量逃生舱 `as_mutable_raw_ptr()` | `mutate_each_subcolumn()` 浅层解引用，遇 `ChunkPtr` 共享与 `map_keys` 别名易失守 | 提供 raw ptr 规避部分计数 | 事后改造存量可变引擎风险极高，目前默认关闭 `enable_cow_optimization` 回到显式防御拷贝 |
| **Meta Velox** | **Buffer 级**（`BufferPtr` / `AlignedBuffer`，挂接 `MemoryPool`） | 写前检查 `buffer->isUnique()`；不唯一则向 `MemoryPool` 分配新缓冲拷贝 | `Vector` 只是轻量外壳，Dictionary / Slice / Flat 全部共享底层 `BufferPtr`，天然杜绝壳层 ref=1 但数据共享的假象 | Buffer 级原子计数，但比对象树层次更扁平 | **公认最干净的 C++ COW 分层**：把所有权下沉到物理字节缓冲，算子可自由重组 `Vector` 视图而不破坏隔离 |
| **Apache Arrow / DataFusion / Trino** | **严格不可变**（Arrow `Buffer` / Trino `Block`） | **禁止原地写**；一切转换要么零拷贝 `slice()` / 挂过滤位图，要么用 Builder 构造新不可变列 | 零拷贝共享任意子数组与偏移切片，绝无写坏风险 | Rust `Arc` / Java GC 引用 | 安全性最高、天然跨进程/跨语言零拷贝 IPC；代价是稠密算子链路下临时内存分配与 GC/Allocator 压力偏高 |
| **DuckDB** | **算子局部独占**（`DataChunk`）+ 显式借用（`Vector::Reference`） | 算子输出 `DataChunk` 归属自身复用；过滤/投影靠 `SelectionVector` 间接索引延迟物化 | `VectorBuffer` 管理变长字符串堆生命周期，`UnifiedVectorFormat` 统一读取扁平/字典/常量向量 | 极大削减热路径原子引用计数 | 单机多核吞吐与 L1/L2 缓存局部性登峰造极；要求开发者严格遵守 `DataChunk::Reset()` 与借用生命周期纪律 |
| **Umbra / HyPer / Databricks Photon / Snowflake** | 流水线编译帧（Register / Tuple-at-a-time）或 Arena 微批独占 | 算子融合把列留在寄存器或紧致 L1 缓冲，物化边界（Hash/Sort）才写入专用 Arena | 编译期/微批边界静态划清所有权，极少跨算子共享可变列 | 几乎为零 | 性能天花板最高，但对工程架构（代码生成或严密算子状态机）要求也最重 |

如果从零开始写一套 C++ 向量化内核，我更倾向的选型很明确：别把 COW 搭在沉重的 `Column` 对象继承树上。不如像 Velox 那样把 COW 下沉到平坦的 `BufferPtr` 字节层，再配一套 DuckDB 式的 `SelectionVector` 间接索引延迟物化，尽可能连 `mutate()` 都少触发。

---

## 二、多列 Runtime Filter：跨 Exchange 的分区路由难题与全行业演进

聊完单机算子怎么省内存拷贝，往查询计划的下一站走就是表连接。Runtime Filter（运行时过滤器，简称 RF）要解决的是另一笔大账：做跨表 Join 时，别把注定配不上的 99% 无效事实行全读进内存，更别傻傻地塞进网络 Shuffle。

### 2.1 第一性原理：为什么单列 RF 很简单，一到多列 Shuffle Join 就立刻卡壳？

单列 Broadcast Join 下的 RF 非常直观。小表 `dim` 广播到每个节点建完哈希表后，顺手把连接键塞进一个 Bloom Filter 或 MinMax Filter，直接递给本机扫大表 `fact` 的 Scan 算子提前筛掉无关行就行。

可只要把连接换成开篇那条多列 Shuffle Join，情况马上变复杂：

```sql
SELECT ... FROM fact_events l
JOIN [SHUFFLE] dim_campaigns r
  ON l.campaign_id = r.campaign_id
 AND l.event_date  = r.event_date
```

这里一下子冒出两个完全不同、却常被混在一起聊的难题。

#### 难题 A：多列分区路由的全局 RF（Multi-Column Partitioned Global RF）

在 Shuffle Join 里，右表 `dim_campaigns` 按 `hash(campaign_id, event_date) % N` 被打散到了 \(N\) 个并发 Build 实例上。

要是 Merge Node 把这 \(N\) 个实例的 Bloom Filter 强行按位或（OR）合并成一个全局大过滤器，两个问题会一起冒出来。过滤器被填得太满，假阳性率跟着飙升；而且单个过滤器体积一大就装不进 CPU L3 Cache，探测速度大跌。

所以 StarRocks 这类现代 MPP 引擎采用**多分区过滤器（Multi-Partitioned Runtime Filter）**。Merge Node 不把 \(N\) 个子过滤器搅成一锅，而是按顺序排成一个数组 `_hash_partition_bf[0 .. N-1]`，每个子块都是独立紧凑的 `SimdBlockFilter`，再整包广播给所有 Scan 节点。

真正的转折就在这里。Scan 节点拿到这个分桶数组，想在进 `ExchangeNode` 之前提前过滤事实表，它得先知道当前这一行应该去查第几个桶 `_hash_partition_bf[bucket_idx]`。

如果连接键只有单列 `campaign_id`，算 `bucket_idx = hash(l.campaign_id) % N` 一列就够。可一旦分区键是双列 `(campaign_id, event_date)`，Scan 节点就必须同时取出 `l.campaign_id` 和 `l.event_date` 算出联合哈希 `hash(l.campaign_id, l.event_date) % N`，先定位到正确的 `bucket_idx`，再拿 `l.campaign_id` 去探查 `_hash_partition_bf[bucket_idx]`。只要少了任何一个分区列，算出来的桶号就全错，本该匹配的结果行会被无声无息地筛掉，酿成静默数据错误。

#### 难题 B：多个独立单列 RF vs 复合键联合过滤（Composite Joint Filter）

就算解决了跨 Exchange 路由，只给 `campaign_id` 和 `event_date` 各自建一个单列 Bloom Filter，碰上列间强相关的分布还是会白忙活。看一个两行反例就明白：

- Build 侧过滤完只剩两条合法组合：`(campaign_id = 101, event_date = 2026-11-22)` 和 `(campaign_id = 202, event_date = 2020-01-01)`。
- Probe 侧大表里堆着 10 亿条历史无效数据，全是 `(campaign_id = 101, event_date = 2020-01-01)`。

跑一遍独立单列过滤看看：单列 RF 1 查 `101 ∈ {101, 202}`，放行；单列 RF 2 查 `2020-01-01 ∈ {2026-11-22, 2020-01-01}`，也放行。两道过滤器合起来的过滤率是 0%。

想拦住这种交叉组合，只能把 `(c0, c1)` 联合哈希进同一个 **Tuple Bloom Filter（复合键联合过滤器）**，`(101, 2020-01-01)` 才会被拦在门外。代价也很直接：一旦合成联合哈希，就丢掉了单列 Min/Max 区间语义，也没法下推给存储层的单列 ZoneMap（按数据块记录最大/最小值的摘要索引）。

### 2.2 StarRocks 源码拆解：跨 Exchange 门禁、多分区探测与存储下推红线

翻开 StarRocks `#57269`（`Enable multi columns in global runtime filter by default`）及其周边链路的代码，工业级多列全局 RF 的完整边界就浮现出来了。

![多列全局 Runtime Filter 跨 Exchange 路由与下推边界，以及学术界 Predicate Transfer 演进](/images/diagrams/exec-multicolumn-rf-routing-and-pushdown.svg)

先看 **FE 侧的跨 `ExchangeNode` 门禁（`ExchangeNode.canCrossExchangeNode`）**。并不是所有多列 Join 的 RF 都值得推过网络：每多推一个 Global RF，Build 端就多建一份过滤器，网络多传一份合并包，Scan 端还可能多等一会儿。StarRocks FE 在这里划了三条清楚的界线：

- Broadcast Join 或单等值键（`equalCount == 1`）：永远允许跨 `ExchangeNode` 下推。
- 多等值键但按单列分区（`equalCount > 1 && partitionByExprs.size() == 1`）：只放行 `probeExpr` 恰好等于那个唯一分区列的 RF，刻意拦住其余列的 Global RF，防止多个 GRF 叠在一起拉长 Scan 等待时间。
- 多等值键且按多列分区（`partitionByExprs.size() > 1`）：要求全部 `partitionByExprs` 都是 `SlotRef`（确保能稳妥映射回下游 Scan 槽位，避免复杂表达式重复求值或类型漂移），且 `probeExpr` 属于其中之一，然后把整份 `partitionByExprs` 列表绑在 `RuntimeFilterDescription` 里一起下推。

接着看 **BE 侧的两级组合过滤结构（`be/src/runtime/runtime_filter.h`）**。StarRocks 用 `ComposedRuntimeFilter` 把轻量的 `MinMaxRuntimeFilter` 和成员测试类 `RuntimeMembershipFilter`（子类涵盖 `TRuntimeBloomFilter`、`RuntimeBitsetFilter`、`RuntimeEmptyFilter`）包在一起。`evaluate()` 先跑几乎免费的 `MinMax` 砍掉范围外数据，再对剩下的行算多列联合分区哈希 `bucket_idx`，查 `_hash_partition_bf[bucket_idx].test_hash(hash)`。如果 Build 侧键空间很紧凑（`max - min` 较小），`RuntimeFilterFactory` 还会自动升级为 `ComposedRuntimeBitsetFilter`，拿零假阳性的紧凑位图替掉 Bloom Filter。

真正有意思的是 **存储下推的硬红线（`be/src/exec/olap_scan_prepare.cpp`）**。在把 RF 转成存储引擎 `SegmentIterator` 谓词时，源码里写了四行干脆利落的拦截：

```cpp
// If the runtime filter's partition-by-exprs's size is greater than 1,
// skip to push it down to storage engine.
if (desc->num_partition_by_exprs() > 1) {
    continue;
}
```

为什么非要在这画死红线？根源就是前面提过的延迟物化（Late Materialization）。列存引擎的 `SegmentIterator` 不会一口气把整行所有列全解出来，而是先读第一列 `campaign_id` 的 Page，立刻拿单列 `ColumnPredicate`、ZoneMap 或 Bitmap 索引剪枝，此时 `event_date` 列压根还没解码。如果把依赖 `(campaign_id, event_date)` 联合哈希的分区 RF 硬塞进单列谓词层，读第一列时根本算不出 `bucket_idx`。所以多列分区 RF 必须等 Scan 算子拼出含全部分区列的 `Chunk` 后再执行过滤。虽然省不了读盘，但它依然把过滤挡在了 `ExchangeNode` 前面，省下的是昂贵的跨节点网络 Shuffle、序列化和 Join Probe 探测。

最后一个藏得很深的角落，是 **倾斜 Join（Skew Join）与多列 RF 的协同**。在 `PlanFragment.java` 里可以看到，优化器有时会把倾斜 Shuffle Join 拆成两条分支：热点走 Broadcast Join，非热点走 Shuffle Join。此时两条分支的 Build RF 数量必须严格对齐（`shuffleJoinNode.getBuildRuntimeFilters().size() == hashJoinNode.getBuildRuntimeFilters().size()`）。万一多列剪枝规则把 Shuffle 侧某个 RF 裁掉了，Broadcast 侧却还留着，Merge Node 的合并状态机就会对不上账，陷入不一致甚至永久等待。

### 2.3 开源、闭源与学术界全景对照：从局部 RF 到 Predicate Transfer

各家引擎的架构定位不同（单机还是分布式、存算分离多深、调度模型怎么走），在动态过滤和多列过滤上押的重心也拉开了差距：

| 引擎 / 论文路线 | 动态过滤载体 | 多列 / 跨节点处理方式 | 能否剪枝存储 I/O（文件/RowGroup） | 核心特点与取舍 |
| :--- | :--- | :--- | :--- | :--- |
| **StarRocks** | `MinMax` + `SimdBlockFilter` + `Bitset` + `InFilter` + `TopN` | 全局多分区数组 `_hash_partition_bf[bucket]` 跨 Exchange 携带全量 `partitionByExprs` | 单列/Broadcast RF 可下推 Segment/Parquet/Iceberg 文件；多列分区 RF 止步于 Scan Chunk 层 | 分布式跨节点链路极成熟，支持 Pipeline 级多分区与自适应超时降级 |
| **Apache Doris** | `IN` / `MIN_MAX` / `BLOOM_FILTER` / `IN_OR_BLOOM` | Coordinator/Merge Node 汇总全局 RF，按单列独立下推与自适应选择率监控（`runtime_filter_selectivity.h`） | 支持下推至存储 Segment 与外表分区/文件裁剪 | 动态监测过滤选择率，过滤率过低时运行期熔断止损，减少无效 CPU 探测 |
| **DuckDB** | `JoinFilterPushdownInfo`：`MinMax` + `InFilter` + `BloomFilter` + `PrefixRangeFilter` + `PerfectHashJoinFilter` | 单机多核共享 `DynamicTableFilterSet`，直接与 `JoinHashTable` 内部哈希桶/前缀范围耦合 | 深度下推至 `LogicalGet` 的 RowGroup MinMax 与 Storage Scan | 零网络通信成本，针对整型紧凑键可直接复用 Perfect Hash 与 Prefix Range 实现近乎免费过滤 |
| **Meta Velox** | `VectorHasher` 域值提取 + Range / Bloom / Negated Filter | `HashBuild` 提取键域推给本机同 Task `TableScan`；跨节点依赖上层引擎（Presto/Gluten）桥接 | 直接在 `TableScan` 解码前跳过 Parquet/DWRF RowGroup 与字典页 | 作为可嵌入执行库，局部紧耦合过滤极强，但分布式协调交由宿主框架 |
| **Trino** | Coordinator 收集动态 `Domain`（Range/Discrete Values） | Broadcast 走本机过滤；Partitioned Join 经 Coordinator 汇总回推至 Split 调度层（Dynamic Partition Pruning） | 强项在于**调度期直接剪掉整个 Hive/Iceberg Partition 与文件 Split** | 跨异构湖仓连接器通用性最好，但 Coordinator 汇总有控制面延迟，且大基数下易退化为 Range |
| **ClickHouse** | `BuildRuntimeFilterStep` / `BuildRuntimeFilterTransform`（新 Analyzer） | 侧重单机与局部 Join 过滤下推，复杂跨分片多列分区 RF 仍在演进中 | 支持推至 `MergeTree` 主键/索引预过滤 | 强项在单机极端吞吐，分布式多阶段动态过滤相比 MPP 数仓起步更晚 |
| **Databricks Photon / Snowflake / BigQuery** | Photon：Dynamic File Pruning（DFP）+ 大容量 Runtime Bloom Filter；Snowflake：Micro-Partition 元数据裁剪；BigQuery：Shuffle 阶段动态重平衡过滤 | Photon 突破原生 Spark 10 MB 限制构建大 Bloom Filter 裁剪 Delta 文件；Snowflake 借助 Micro-Partition 天然多列 Min/Max + Search Optimization 协同剪枝 | **全部把重炮打在云对象存储文件级 I/O 裁剪上** | 在存算分离云数仓里，省下一次 S3/OSS 文件读取的收益远大于省几微秒内存探测 |
| **学术界：LIP → Predicate Transfer → RPT+（2017–2025）** | 级联 Bloom Filter 网络（模拟 Yannakakis 半连接消元） | 不再局限于单次 Binary Join，而是在**整张多表连接图**上做前向/后向两趟 Bloom 过滤传递；RPT+（VLDB 2025，DuckDB 实证）引入非对称传递与动态管线，砍掉冗余构造并按运行期选择率自适应调节 | 级联过滤器可直接推到底层基表做块级与行级双重过滤 | 工业界当前大多仍停留在“单跳/局部多跳 RF”，**全局图级的 Robust Predicate Transfer 是下一代优化器与执行引擎融合的明确方向** |

---

## 三、分布式精确 `COUNT(DISTINCT)`：代数分解、倾斜打散与多列去重路线对决

COW Column 管的是单机内存效率，Runtime Filter 管的是 Join 前能不能少读少传。走到开篇 SQL 的最后一步，精确 `COUNT(DISTINCT)` 则是分布式聚合里最容易把 30 TB 集群打挂的“内存与网络粉碎机”。

### 3.1 第一性原理：为什么精确 `COUNT(DISTINCT)` 是分布式的“非结合律难题”？

普通聚合函数像 `SUM(x)` 或 `COUNT(x)` 之所以在分布式集群上好算，是因为它们满足可分解性与结合律：

$$\text{SUM}(A \cup B) = \text{SUM}(A) + \text{SUM}(B)$$

不管集群是 10 台还是 1000 台机器，每个节点都可以先在本地把 1 亿行压成 1 个数字，再传一个极小的包到下游加起来。

精确 `COUNT(DISTINCT d)` 把这条好性质打破了，它违背可加性：

$$|A \cup B| = |A| + |B| - |A \cap B| \neq |A| + |B|$$

如果让每个节点留着完整的去重集合 \(A\) 并把整张集合发过网络求并集，千万或亿级基数下网络和内存很快会撑爆。所以执行引擎必须在某个物理节点上把所有相同的 `(g, d)` 强制聚到一起先去重，之后才能退化成可加的 `COUNT` 或 `SUM`。

围绕“什么时候聚、按什么键聚、热点炸了怎么办、同时有 \(k\) 个不同列要去重怎么办”，工业界演化出了一整套物理拓扑谱系。

![分布式精确 COUNT(DISTINCT) 执行拓扑谱系：3/4 阶段、倾斜打散与多列 Distinct 路线对决](/images/diagrams/exec-exact-count-distinct-topology-spectrum.svg)

### 3.2 单列精确 Distinct：二、三、四阶段与 Salting 的精确切换边界

先看最基础的单列查询 `SELECT g, COUNT(DISTINCT d) FROM t GROUP BY g`。结合 StarRocks FE 的 `SplitMultiPhaseAggRule.java` 和 Hologres 30 TB 级查询实战，单列精确去重有四种递进形态。

第一种是**一 / 二阶段聚合**，开销最小但也最挑前提。如果表的数据物理分布早就按 `g` 或 `(g, d)` 分好桶（或做了 Colocate，即相关分桶落在同一节点），又或者没有 `GROUP BY` 且去重列恰好等于分桶键，就不用重新打散。本地去重后直接计数（一阶段），或局部去重再汇总计数（二阶段）就能收工。

多数时候数据分布没这么巧，就得在**三阶段聚合**和**四阶段聚合**之间权衡。

三阶段聚合只做 1 次 Shuffle，怕的是 `g` 倾斜：
- Stage 1（Local Agg）先在各节点按 `(g, d)` 本地预去重，消灭单机内部的重复行。
- 接着按分组键 `(g)` 做一次 Shuffle 重分布。
- 同一 `g` 的所有 `d` 现在都落在同一台机器上，于是在本地直连跑完 Stage 2（Distinct Global，按 `(g, d)` 全局去重）和 Stage 3（Final Global，按 `g` 计数输出），不用再过网络。

当 `g` 基数高、分布匀（比如按 `user_id` 分组算 `COUNT(DISTINCT item_id)`）时，三阶段只付一次网络 Shuffle，速度最快。可一旦 `g` 基数很低（如 `GROUP BY country` 或 `GROUP BY status`），或者冒出大量 `NULL` 和头部热键，那个热键对应的所有 `d` 都会砸向唯一一台机器的哈希表，轻则长尾，重则 OOM。

四阶段聚合多走一次轻量 Shuffle，靠 `d` 的高基数自动把热点 `g` 拆散：
- Stage 1（Local Agg）同样按 `(g, d)` 本地预去重。
- Shuffle 1 改成按 `(g, d)` 联合哈希重分布。就算 `g = 'CN'` 占了 80% 数据，只要 `d = user_id` 有几亿个不同值，热键 `'CN'` 也会被均匀撒到全集群所有节点。
- Stage 2（Distinct Global）和 Stage 3（Distinct Local）在各节点对分到手的 `(g, d)` 完成全局去重，就地算出本节点上每个 `g` 的局部计数 `partial_cnt`。
- Shuffle 2 再按 `(g)` 传出收敛后的 `(g, partial_cnt)`，每个节点每个分组只发一行，网络流量微乎其微。
- Stage 4（Final Global）对 `partial_cnt` 做普通 `SUM`，拿到精确结果。

最后一种常见手段是**分桶打散（Salting / Bucketization）**——它有个特别反直觉的边界：用不对的时候，反而是纯负优化。在 Spark / Hive 调优里，大家常手写 `GROUP BY g, hash(d) % B` 再在外层 `SUM` 来抗倾斜；StarRocks 也在 `GroupByCountDistinctDataSkewEliminateRule.java` 里内置了自动化改写（派生桶列 `mod(murmur_hash3_32(d), bucket_num)`）。

但源码里一段名为 `shouldSkipRewriteSinceDistinctDistributedWell()` 的判断点破了关键。如果优化器本来就要选四阶段聚合（按 `(g, d)` Shuffle），而且统计信息显示 `NDV(d) > bucket_num`，那么按 `(g, d)` 做哈希分发本身就已经把数据打得比 `% bucket_num` 更散了。此时硬套一层 Salting，只会白白多算一次 `murmur_hash3_32`、多带一列分区键并破坏局部性。

所以 Salting 真正管用，只在候选计划可能滑向三阶段按 `g` Shuffle（且存在热键 `g` 倾斜）的时候。还有一种极端场景：业务里冒出超级热键 `d`，比如未登录匿名 `user_id = 0` 占了全表 30% 的行，连按 `(g, d)` 分区都会斜。这时候决定生死的是前置 Local 去重能不能把单机内 1 亿条 `user_id = 0` 在进网络前压成 1 条。只有 Local 阶段因为内存吃紧提前放弃预聚合（即 Streaming Agg Spill/Bypass，直接把明细透传到下游），热键 `d` 才会穿透网络把下游打垮。

### 3.3 多列精确 `COUNT(DISTINCT a), COUNT(DISTINCT b), ...` 的四条工业路线对决

单列讲明白了，回到开篇 SQL 里的多列场景。一旦一条查询里同时出现多个 `COUNT(DISTINCT)`（宽表报表里动辄 5–10 个维度一起算），前面单列按 `(g, d)` Shuffle 的招数立刻失灵——你没法把同一行同时按 `(g, a)` 和 `(g, b)` 分给两组不同的节点。

主流引擎为此分出了四条路，各有各的甜点区和死穴。

**路线一是 `Expand / Repeat` 行展开法**（Apache Spark / Hologres / Hive 的经典路径）。它把每条输入行复制 \(k\) 份，挂上一个虚拟列 `gid ∈ {0, 1, ..., k-1}`：第 0 份留 `(g, a, NULL, gid=0)`，第 1 份留 `(g, NULL, b, gid=1)`，以此类推。这样 \(k\) 个 Distinct 就退化成单列 `(g, val, gid)` 的普通去重，只扫一次基表，还能直接复用单列所有的 3/4 阶段抗倾斜机制。死穴在于 30 TB 级大表上，\(k\) 个去重会让 Local Agg 输入和 Shuffle 流量线性放大 \(k\) 倍；一旦 \(k \ge 4\) 且高基数导致本地预去重压不下去，网络带宽和堆内存很快会被拉垮。

**路线二是专用 `MULTI_DISTINCT_COUNT` 算子**（StarRocks `MultiDistinctByMultiFuncRewriter` / Apache Doris）。它不复制输入行，直接把 `COUNT(DISTINCT a), COUNT(DISTINCT b)` 改写成专用聚合函数 `multi_distinct_count(a), multi_distinct_count(b)`。每个分组 `g` 的聚合状态里维护各自的紧凑 `HashSet`（`phmap::flat_hash_set`），局部算完后序列化发给按 `g` 分区的 Global 节点做集合合并。这条路消掉了 \(k\) 倍行膨胀，在单 Tablet（免 Shuffle）或 `g` 基数高、每组内去重元素很少（如按订单或店铺分组）时跑得飞快。反过来，如果全局没有 `GROUP BY` 或者 `g` 严重倾斜，所有节点的 `HashSet` 一起涌向单点合并，极易 OOM，而且也不好直接支持多参数 `COUNT(DISTINCT a, b)`。

**路线三是 CTE 共享扫描 + 拆分支独立聚合 + Join 合流**（StarRocks `MultiDistinctByCTERewriter` / Trino `SPLIT_TO_SUBQUERIES`）。这是 StarRocks 在 `RewriteMultiDistinctRule.java` 里的现代默认思路（碰到多参数 `COUNT(DISTINCT a, b)`、带倾斜 Hint 或高开销场景时优先启用）：把基表扫描（连同 Filter/Join 子树）抽成一次 `CTEProduce`，下游分出 \(k\) 个 `CTEConsume`。每条分支只投影自己要的那一列 `(g, a)` 或 `(g, b)`，各自独立走最优的 3/4 阶段聚合和防倾斜策略，最后在顶端按 `g` 把结果 Join 回一行。它既没有 \(k\) 倍行膨胀，也不会把几张大 `HashSet` 堆死在同一个节点，各路并发度和多参数去重互不打架。代价是多了一次 CTE 缓冲（内存或溢写）和末尾 Join，所以在基表子计划本身很重、或者各路基数高到能摊薄物化成本时最划算。

**路线四是 Trino 的 `MarkDistinct` 与 DuckDB 的同列共享基数表**。Trino 提供了业内最细的开关 `optimizer.distinct-aggregations-strategy`（`AUTOMATIC` / `MARK_DISTINCT` / `SINGLE_STEP` / `PRE_AGGREGATE` / `SPLIT_TO_SUBQUERIES`）。其中 `MarkDistinct` 算子一边让数据流过去，一边按 `(g, d)` 维护哈希集合，只给首次出现的行标上 `is_distinct = true`，下游 `COUNT` 只数标 `true` 的行，不会干扰同一层里其他非 Distinct 聚合（如 `SUM(x)`）。DuckDB 在单机多核场景下通过 `DistinctAggregateCollectionInfo`（`src/include/duckdb/execution/operator/aggregate/distinct_aggregate_data.hpp`）做了一招表级共享。如果一条 SQL 同时算 `COUNT(DISTINCT a)`、`SUM(DISTINCT a)`、`AVG(DISTINCT a)`，`table_map` 会把它们指到同一张 `RadixPartitionedHashTable`。只做一次基数分区去重就喂饱所有同列 Distinct 聚合，把内存和探测开销砍掉大半。

### 3.4 存储协同与“降维打击”：当算法走到物理极限之后

面对百亿行明细、亿级 UV 加上多维度自由上卷（Roll-up），光靠执行引擎在 Shuffle 上辗转腾挪，早晚要撞上带宽和内存的物理墙。生产级云数仓和 OLAP 引擎一般还藏着三把“降维武器”：

1. **全局低基数字典编码（Global Dictionary Encoding）**：在 StarRocks / Doris 里，对高重复字符串列（如 `device_id`、`city`）维护全局有序字典，把 `VARCHAR` 映射成紧凑 `INT32`。执行期精确 `COUNT(DISTINCT)` 退化成整型哈希或定长位图，内存省掉 5–10 倍，还免去了字符串哈希和指针解引用。
2. **Roaring Bitmap 预物化与可结合合并**：Roaring Bitmap 是一种能按数据稀疏度自动切换存储形态的压缩位图。把不可加的 `COUNT(DISTINCT user_id)` 提前编码成精确的 `BITMAP` 列（StarRocks/Doris 的 `BITMAP_UNION` + `BITMAP_COUNT`，Snowflake 官网推荐的 `BITMAP_AGG` + `BITMAP_COUNT`），去重就重新拿回了完美的结合律和幂等律（\(\text{Bitmap}(A \cup B) = \text{Bitmap}(A) \lor \text{Bitmap}(B)\)）。不仅不用再跑 3/4 阶段聚合、不怕多列膨胀，还能直接支撑物化视图增量合并和任意维度上卷——前提是 ID 能映射成连续紧凑的整型，稀疏 UUID 需要先过一道字典映射。
3. **两级外存哈希与近似 Sketch 逃生舱**：ClickHouse 的 `uniqExact` 底层用两级哈希表（Two-Level Hash Table），内存顶到阈值时按哈希前缀桶溢写磁盘再归并，硬保单机精确性。而 BigQuery 和 Snowflake 面对超大规模交互式 UV 统计时，都会在文档里劝业务把账分清：财务级精确走 Exact 或 Bitmap，趋势分析改走基于 HyperLogLog++ 的 `APPROX_COUNT_DISTINCT`，只花几 KB 到几十 KB 常数级内存，换来亚秒级响应和近乎零网络压力。

---

## 四、把三条主线收束成一张内核设计与排障决策总表

回到开篇那条 30 TB 查询。在真实集群里翻看执行 Profile 时，这三块内核机制很少孤立出现，往往环环相扣、互相放大。COW 没管好，过滤和投影就把 CPU 烧在了拷贝上；多列 RF 没能跨过 Exchange，海量无效行涌进 Shuffle，直接把后面精确 `COUNT(DISTINCT)` 的内存顶爆。而多列去重一旦错选了 `Expand`，又会让本就吃紧的 `Chunk` 内存池雪上加霜。

下面这张决策矩阵，可以直接留作架构选型和线上 Profile 排障时的速查表：

| 排障现场 / 设计目标 | 核心根因判断 | 优先选用的工程解法 | 必须警惕的副作用与反例 |
| :--- | :--- | :--- | :--- |
| **执行期 `clone()` / `memcpy` 占比异常高** | 变长列/嵌套列跨算子防御性深拷贝 | 若自研新引擎：走 **Velox Buffer 级 COW（`isUnique`）+ DuckDB `SelectionVector` 延迟物化**；若用对象级 COW：强制容器按值传递、封死 `as_mutable_raw_ptr` 逃生舱 | 切忌在 `shared_ptr<Chunk>` 共享容器与存量裸可变路径并存的老引擎里硬开对象级 COW（警惕 `#66805` / `#73480` 式别名崩溃） |
| **多列 Shuffle Join 下 Scan 吐出海量行打满网络** | 全局 RF 未跨 `ExchangeNode`，或跨过后过滤率极低 | 启用**多列分区 Global RF**（携带全量 `partitionByExprs` 算 `bucket_idx`）；若两列高度相关且单列选择率差，考虑**复合键 Tuple Bloom Filter** 或推动存储按组合键聚类/分区 | 多列分区 RF 不可下推单列存储索引（违反延迟物化）；且当 `partitionByExprs` 仅 1 列时别盲推其余列 GRF，防 Scan 等待时间反增 |
| **多表星型/雪花连接中间结果爆炸** | 传统双表局部 RF 无法在多跳间提前消元 | 推进 **LIP / Robust Predicate Transfer（RPT+）**，在连接图上用非对称 Bloom 传递提前收缩基表，并加运行期低选择率熔断 | 切忌对高选择率（过滤掉 <10%）或超高 Build 基数表硬建 Bloom Filter，构造与探测开销会反超收益 |
| **单列 `COUNT(DISTINCT)` 某单个节点 OOM / 极度长尾** | 走了三阶段按 `g` Shuffle 且 `g` 存在低基数/热点倾斜 | 切**四阶段按 `(g, d)` Shuffle**；若仍留在三阶段或受限引擎（Spark/Hive），加 **Salting 分桶打散**；确保 Local 阶段未过早跳过预聚合 | 若计划已走四阶段且 `NDV(d) > B`，再叠 Salting 属于纯冗余开销 |
| **多列 `COUNT(DISTINCT a, b, c, ...)` Shuffle 流量与内存雪崩** | `Expand/Repeat` 引发 \(k\) 倍数据膨胀，或 `multi_distinct` 汇聚到单点 | 大表/高基数/倾斜场景优先走 **CTE 拆分 + 独立 3/4 阶段聚合 + Join 合流**（或 Trino `SPLIT_TO_SUBQUERIES`）；小表/单 Tablet/极高 `g` 基数走 `multi_distinct`；稳定报表直接沉淀 **全局字典 + Roaring Bitmap** | CTE 拆分会增加一次物化与末尾 Join 成本；若输入表本身很小，反而比 `multi_distinct` 或 `Expand` 慢 |

绕完这三道深水区，落回来的道理其实很朴素：数据库内核里从来没有无条件更好的银弹，每项优化能站住脚，靠的都是把所有权不变量、路由前提和成本盈亏边界划清楚。写执行引擎如此，设计下一代湖仓和 AI 数据计算引擎也是一样。

---

## 源码基线与参考资料

- **本地核验源码快照**：
  - StarRocks（`a9a9fd7`）：`be/src/common/cow.h`、`be/src/column/column.h`、`be/src/bench/cow_bench.cpp`、`be/src/runtime/runtime_filter.h`、`be/src/exec/olap_scan_prepare.cpp`、`fe/fe-core/.../planner/ExchangeNode.java`、`fe/fe-core/.../rule/transformation/SplitMultiPhaseAggRule.java`、`GroupByCountDistinctDataSkewEliminateRule.java`、`RewriteMultiDistinctRule.java`；历史提交 `#56286`（`cb3f101`）、`#56287`（`f4a3242`）、`#57269`（`227a69c`）、`#66805`（`c9511ca`）、`#67314`（`c1913b9`）、`#73480`（`8dbc74b`）。
  - ClickHouse（`c824bb6`）：`src/Common/COW.h`、`src/Processors/QueryPlan/BuildRuntimeFilterStep.h`。
  - Apache Doris（`5ff9558`）：`be/src/core/cow.h`、`be/src/exec/runtime_filter/runtime_filter_selectivity.h`。
  - DuckDB（`538d289`）：`src/include/duckdb/common/types/vector.hpp`、`src/include/duckdb/execution/operator/join/join_filter_pushdown.hpp`、`src/include/duckdb/execution/operator/aggregate/distinct_aggregate_data.hpp`。
  - Apache DataFusion（`c17c87c`）：Arrow 不可变 `RecordBatch` / `Array` 内存模型。
- **竞品公开资料与学术文献**：
  - Meta Velox 文档：Vector & `BufferPtr` Ownership / `isUnique` 与 `HashBuild` Dynamic Filter Pushdown。
  - Trino 文档：Dynamic Filtering & Dynamic Partition Pruning、`optimizer.distinct-aggregations-strategy`（`MARK_DISTINCT` / `PRE_AGGREGATE` / `SPLIT_TO_SUBQUERIES`）。
  - Databricks Photon（SIGMOD 2022）与 Dynamic File Pruning / Runtime Bloom Filter；Snowflake `BITMAP_AGG` 与 Micro-Partition Pruning；Google BigQuery `APPROX_COUNT_DISTINCT` 与 Shuffle 树聚合。
  - Jianqiao Zhu et al., *Looking Ahead Makes Query Plans Robust* (LIP, SIGMOD 2017)；Yifei Yang et al., *Predicate Transfer: Efficient Pre-Filtering on Multi-Join Queries* (CIDR 2024)；*Robust Predicate Transfer with Dynamic Execution* (RPT / RPT+, VLDB 2025)。
