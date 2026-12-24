---
title: "Column Encoding：从信息表示到 Encoding-aware Execution"
date: 2026-08-25T00:00:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
slug: "dive-encoding"
categories:
  - 数据库
tags:
  - Column Encoding
  - Compression
  - Parquet
  - Apache Arrow
  - Velox
  - DuckDB
description: "从信息冗余与 CPU 内存带宽墙出发，拆解 Dictionary、RLE/REE、Delta-BitPacking、FSST、ALP 与 Roaring Bitmap 的物理机制，剖析编码感知执行、延迟物化与跨算子物理属性代数。"
draft: false
toc: true
math: true
---

先看一条电商看板里再常见不过的查询，它要扫描一张 100 万行的行为明细表：

```sql
SELECT country, sum(amount)
FROM events
WHERE event_type = 'purchase'
GROUP BY country;
```

表里 `event_type` 只有 8 种枚举字符串，其中 `'purchase'` 仅占 4%；`country` 也只有 200 个国家代码。在磁盘上的 Parquet 文件里，这两列早就被字典编码（把重复字符串换成短整数编号）加上位打包（按实际比特宽度紧挨着排布）压成了不到 1.5 MiB 的紧凑整数流，整个码流本来塞得进 CPU 的 L3 缓存。

可一旦交给传统的“先解压、再计算”读取器，整条链路就会走出一连串折返跑。Scan 刚一读出数据，就老老实实把 100 万个 `event_type` 编号和 100 万个 `country` 编号全还原成 UTF-8 变长字符串切片（`16B StringView + 字符缓冲区`）。原本不到 1.5 MiB 的数据立刻膨胀到三十多兆字节，一路冲出 L3 缓存，把 DRAM 内存通道塞满。

更冤的还在后面两步。`WHERE event_type = 'purchase'` 逐行跑了 100 万次字节比较（`memcmp`），筛完只剩 4 万行；前面替 `country` 和 `amount` 提前解压、分配内存的那 96 万行数据，连下游聚合算子的面都没见着就被丢掉了。幸存下来的 4 万个 `'US'`、`'CN'` 字符串进了 `GROUP BY`，算子还得重算字符串哈希、探测哈希表、在 Arena 里拷贝字符串键。其实只要留着那张 200 项的字典，分组聚合连哈希表都不用建，开一个长度 200 的定长数组直接按整数编号累加 `sum[code] += amount` 就结束了。

算下来，在这条朴素链路上，超过 80% 的 CPU 指令周期与内存带宽都耗在了“把紧凑结构拆散成冗余字节，再从冗余字节里费力找回结构”上。Apache Arrow 团队在[毫秒级查询 Parquet 的实测报告](https://arrow.apache.org/blog/2022/12/26/querying-parquet-with-millisecond-latency/)里展示过这笔账的真实量级。仅仅在 Parquet 到 Arrow 的读取边界保住 `DictionaryArray`、不提前展开成 UTF-8 字符串，端到端吞吐就能拉出超过 60 倍的差距。

1948 年，Claude Shannon 在《[A Mathematical Theory of Communication](https://doi.org/10.1002/j.1538-7305.1948.tb00917.x)》里做过一次影响深远的剥离。他把消息的“业务意义”与承载消息的“物理编码”分开，用信息熵刻画统计冗余允许把表示压到多短。七十多年后，现代分析型数据库（OLAP）每天面对的仍是同一道题，只不过瓶颈早已不只是磁盘容量，而是悬殊的内存带宽墙与解压开销。数据库看待列式编码（Column Encoding）的出发点，从来不是单一的 `min(磁盘字节数)`，而是压低端到端总代价：

$$
C_{\text{total}} = C_{\text{io}} + C_{\text{decode}} + C_{\text{mem\_bw}} + C_{\text{operator}} + C_{\text{shuffle\_serde}} + C_{\text{rewrite}}
$$

下面顺着这条成本方程往里拆：先厘清语义编码与黑盒压缩的分界，再逐一拆解六大编码家族的物理构造，最后深入编码感知执行（Encoding-Aware Execution）、跨算子解码边界与十余套主流工业系统的工程取舍。

---

## 一、语义编码 vs 字节流压缩：为什么高压缩比未必跑得快？

在 Parquet 或 Apache Doris 的写入管线里，一列逻辑数据落盘前通常会穿过两道工序。第一道是列式编码（Column Encoding），按列值分布套上 Dictionary、RLE、Delta 或 Byte Stream Split 等语义编码。第二道才是通用页压缩（Page Compression），把编好的字节缓冲区交给 LZ4、Snappy 或 ZSTD 做通用字节块压缩。两道工序虽然前后串联，角色却截然不同，核心分界在于数据结构对计算引擎是否透明。

通用压缩（LZ4 / ZSTD / Gzip）是个字节级黑盒。它靠滑动窗口找重复串（LZ77）和熵编码（Huffman / ANS）消除任意字节流的冗余，对上层算子完全不暴露元素边界。哪怕查询只想读页里的第 37 行，或者判断哪些值大于 `100`，也得先把整块压缩页全量解回连续内存。在云原生数据湖里，随着 NVMe SSD 带宽突破数 GB/s、对象存储并发吞吐走高，SIGMOD 2023 的 [BtrBlocks](https://www.cs.cit.tum.de/fileadmin/w00cfj/dis/papers/btrblocks.pdf) 实测指出，重度通用解压很容易反过来把原本 I/O 受限的扫描顶成 CPU 解压瓶颈。

列式编码（Dictionary / RLE / FOR / FSST / ALP）走的是另一条对计算透明的路。同一列相邻元素天然同类型、同分布，编码器利用这种统计规律，把宽重或变长的逻辑域映射成定长、稠密、保结构的整数或位流域。只要映射守住等值关系（`a == b <=> code(a) == code(b)`）或大小顺序（`a < b <=> code(a) < code(b)`），过滤、哈希、分组乃至连接算子就能直接留在编码域里闭环运算，把单次操作复杂度从 `O(行数)` 降到 `O(唯一值数)` 或 `O(游程数)`。

这套理念最早由 C-Store（VLDB 2005）和 MonetDB/X100（CIDR 2005）探路。随后 Abadi 等人在 SIGMOD 2006 发表经典论文 [《Integrating Compression and Execution in Column-Oriented Database Systems》](https://www.cs.umd.edu/~abadi/papers/abadisigmod06.pdf)，把压缩与执行一体化的地基系统性地立了起来。列存真正的红利绝不只是“少读没用到的列”，而是物理排序（Sort Key / Clustering）、轻量语义编码与 SIMD 向量化批处理三者的乘积效应。比如 `country` 列如果随机混排写入，`['US', 'CN', 'JP', 'US', 'CN']` 只能靠字典把字符串压成整数。一旦表按 `(country, event_date)` 聚簇排好序，磁盘上就变成连续十万个 `'CN'` 紧接二十万个 `'US'`；这时再叠加游程编码（RLE），几十万行在算子眼里就坍缩成了两条轻量记录。

---

## 二、六大列编码家族：数据分布如何决定物理表示？

没有任何一种编码能通吃所有数据分布。成熟的存储与执行内核会根据基数（NDV）、连续重复度、数值跨度、子串相似性与稀疏度，把不同列路由到对应的轻量结构里。

![从数据分布冗余特征到列式编码及编码域执行原语的映射谱系](/images/diagrams/aug-exec-encoding-taxonomy.svg)

### 2.1 常量与游程家族：Constant、RLE 与 Arrow Run-End Encoding（REE）

有些微分区（Micro-partition）或数据页里的所有值完全相同，比如按天分区的 `dt = '2026-08-25'` 或刚新增的默认列。面对这种场景，Constant Encoding 只存 `1` 个字面值加上总行数 `N`，对应 DuckDB 的 Constant 压缩段与 Velox 的 `ConstantVector`。作用在这种常量向量上的确定性谓词或表达式，只需拿单值算一次：结果为真就整批 4,096 行全量放行，结果为假就整批短路清零。

如果列值并非全等，而是按维度排好序后呈现大段连续重复（如 `['A', 'A', 'A', 'A', 'B', 'B', 'B', 'C', 'C']`），传统游程编码（Run-Length Encoding, RLE）会把它记作 `[(A, 4), (B, 3), (C, 2)]`。Parquet 用 RLE / Bit-Packing 混合编码紧凑存放字典索引与嵌套层级，ORC RLEv2 则细分成定长、直接、打补丁（Patched Base）与差分子模式。不过只存“段长”有个随机访问的痛点：想查第 `k` 行是什么值，得从头累加前缀和。为此，[Apache Arrow 的 Run-End Encoding（REE）](https://arrow.apache.org/docs/format/Columnar.html#run-end-encoded-layout) 改成存累积结束下标 `values = [A, B, C], run_ends = [4, 7, 9]`。这样既保住了按段聚合（`count[A] += 4`）的 `O(runs)` 优势，又能直接在 `run_ends` 上二分查找，以 `O(log(runs))` 完成点查定位。

### 2.2 字典编码（Dictionary / `LowCardinality`）：变长域向整数域的降维桥

面对无序但低基数的字符串或枚举列（国家、设备型号、HTTP 状态码），游程编码使不上劲，字典编码（Dictionary Encoding）就成了主力。它抽出所有唯一值建一张字典表，比如 `0 -> "click", 1 -> "view", 2 -> "buy"`，再把整列替换成紧凑整数数组 `[0, 1, 0, 2]`。Parquet 默认优先给列块（Column Chunk）构建字典页，唯一值撑破阈值再自动回退 `PLAIN`。ClickHouse 则把它提炼成显式类型 `LowCardinality(T)`，经验上唯一值低于万级时收益很可观。Velox 与 Trino 的 `DictionaryVector` / `DictionaryBlock` 更进一步，直接把它升格为内存里的通用切片容器。

字典编码的划算之处在于同时打通了存储与计算。除了磁盘和内存体积大幅缩小，字符串判等 `strcmp(s, "buy")` 变成了单指令整数比较 `code == 2`，分组与连接哈希也不用逐字节滚动计算，改成定长整数寻址即可。唯一的暗礁是字典作用域（Dictionary Locality）：如果文件 A 里 `0` 代表 `"US"`，文件 B 里 `0` 代表 `"CN"`，跨文件算子绝不能直接拿局部 `code` 判等。这个转换边界后面还会专门拆解。

### 2.3 差分、基准帧与位打包：Delta + FOR + SIMD Bit-Packing

遇到高基数的单调时间戳、自增主键或局部波动很小的整数指标时，唯一值动辄上百万，字典会直接失效。但细看这些数值，它们的高位比特其实几乎全是重复的。

拿一组毫秒时间戳 `[1700001001, 1700001002, 1700001004, 1700001005]` 走一遍压缩过程就很直观。第一步先做基准帧（Frame of Reference, FOR），扣掉块内最小值 `base = 1700001000`，四个 64 位大整数立刻变成很小的非负偏移 `[1, 2, 4, 5]`。要是遇到等间隔递增序列（像 `[1000, 1010, 1020, 1030]`，一阶差分全为 `10`，二阶差分全为 `0`），Delta / DoubleDelta 能压得更紧。如果块里偶发一两个离群极大值，PFOR（Patched FOR）会把异常值单独打补丁存放，防止一颗老鼠屎撑大整块的位宽。

偏移量变小之后，第二步的位打包（Bit-Packing）接着把多余的高位挤掉。既然偏移最大值不超过 `7`，每个数根本不用占满 64 位，只用 `3 bits` 紧挨着塞进内存就行。原本一个 64 字节 CPU 缓存行（Cache Line）只能装 8 个 `int64`，现在足足能塞进 170 个逻辑整数，有效内存带宽凭空放大了 20 倍以上。

更进一步，[BitWeaving](https://pages.cs.wisc.edu/~jignesh/publ/bitweaving.pdf)、ByteSlice 与近年很火的 [FastLanes](https://github.com/cwida/FastLanes) 还重新编排了位打包在寄存器里的布局。传统顺序打包在解包时免不了串行移位，它们改成交错排布（Transposed Layout），把相邻多个数分散到单条 SIMD 寄存器的不同通道中。这样单条 AVX-512 指令一口气就能并行解包，甚至直接做范围谓词比较，每列值耗时低于 0.5 个 CPU 周期。这也解释了 DuckDB 官方文档里那个反直觉的现象：开启轻量压缩的落盘表，全表扫描往往比完全未压缩的纯内存表跑得还快。省下来的 DRAM 带宽等待时间，远远盖过了寄存器里那几纳秒的 SIMD 解包指令。

### 2.4 高基数字符串破局：FSST 与前缀差分编码

如果遇到 URL、日志路径、JSON 片段或 UUID 这类基数高达几千万的字符串列，传统字典会完全失灵，而直接上 LZ4 块压缩又会丧失单行随机访问能力。

PVLDB 2020 提出的 [FSST（Fast Static Symbol Table）](https://vldb.org/pvldb/vol13/p2649-boncz.pdf) 给出了一个精巧的解法，目前已被 DuckDB 与 CedarDB 纳入核心存储。它在数据块上采样统计最高频的 `1 ~ 8` 字节短子串（例如 `"https://"`、`".com/api"`、`"status":`），构建一张最多 255 项的静态符号表，把命中的多字节子串换成 1 字节单码，并保留 `0xFF` 作为未命中原字符的转义前缀。整张符号表只有约 2 KiB、常驻 L1 缓存；解码时不用回溯滑动窗口，每次查表取出一个 8 字节整数写入目标缓冲再按实际长度推进指针即可。更关键的是，任意单条字符串都能独立解压，不依赖前后相邻行，刚好契合延迟物化按行号随机拉取的需求。

如果这列高基数字符串本身已按字典序排好（如排序主键上的文件路径），还有另一条更轻的路：Parquet 的 `DELTA_BYTE_ARRAY`（前缀压缩 Front Coding）只需复用相邻字符串的公共前缀长度，同样能大幅砍掉重复字节。

### 2.5 业务浮点与稀疏位集：Gorilla / Chimp / ALP 与 Roaring Bitmap

长期以来，IEEE-754 双精度浮点数（`double`）都是列式压缩的硬骨头。像 `19.99`、`20.05` 这样在十进制下极其规整的业务金额，转成二进制科学计数法后，尾数末尾全是无限循环的截断比特，直接套整数差分毫无规律。时序数据库早期普遍采用 Facebook Gorilla 或后来改进的 [Chimp](https://www.vldb.org/pvldb/vol15/p3058-liakos.pdf) / Patas，对相邻浮点数做按位异或（`XOR`），只编码非零的有效尾数区间。而 SIGMOD 2024 的 [ALP（Adaptive Lossless floating-Point Compression）](https://github.com/cwida/ALP) 戳破了窗户纸。既然真实业务里绝大多数浮点数原本就是十进制小数，只需在块内自适应探测最佳的 \(10^e\) 缩放因子，把它无损乘回精确整数即可。极少数无法精确还原的二进制浮点走异常补丁通道，其余数据就能直接接上前面的 FOR + FastLanes SIMD 位打包管线。

与业务数据列并肩作战的，还有贯通索引与执行层的 [Roaring Bitmap](https://roaringbitmap.org/)。无论是扫描过滤产出的存活行号集合（Selection Set）、倒排索引行号表还是稀疏空值掩码，都会面临同一个两难：纯位图在稀疏时浪费空间，纯整数数组在稠密时又慢又占内存。Roaring 把 32 位整数按高 16 位分桶（每桶覆盖 `65,536` 个值），桶内再按基数动态切换三种物理容器。少于 4,096 个元素用有序 `uint16 Array`，稠密区间用固定 8 KiB 的 `64-bit Bitmap`，连续大段命中则用 `Run` 游程容器。多条件 `AND / OR` 过滤直接退化为两个容器在 AVX2 寄存器里的位交并运算，算完再把存活行号精准喂给下游列读取器。

### 2.6 半结构化嵌套列：Dremel Definition / Repetition Levels

面对日志与湖仓里常见的 `STRUCT`、`ARRAY` 与 `MAP`，如果查询只取 `SELECT user.profile.city FROM logs`，按传统行存做法得把整段 JSON 连同旁边几百个兄弟字段一起解析。Parquet 与 Google BigQuery（Capacitor）沿用了 Dremel 的拆解思路，把嵌套树拍平成独立的叶子物理列。每列附带两条紧凑 RLE 编码的层级流：Definition Level 记录路径上第几层开始出现 `NULL`，Repetition Level 记录当前值是在哪一层重复数组上新开的元素。查询时引擎只需扫描 `city` 这一列叶子数据加上两个微型整数层级流，就能在不触碰兄弟 JSON 字段的前提下，向量化重建出完整的嵌套结构。

把这六类编码汇总成日常选型速查表，不同数据特征与查询模式的匹配关系便一目了然：

| 业务列典型场景 | 核心统计特征 | 首选物理编码组合 | 对应的执行期加速原语 |
| --- | --- | --- | --- |
| **分区键 / 默认填充列** | 段内全部值恒等（`NDV = 1`） | `Constant` | 谓词单次求值，整批短路放行或裁剪 |
| **聚簇排序后的维度列** | 大段连续相同值（高平均游程） | `RLE` / Arrow `REE` | `O(runs)` 分段过滤、`count/sum` 按游程长度加权累加 |
| **无序低基数字符串/枚举** | `NDV < 10^4 ~ 10^5`，全局或块内重复 | `Dictionary` / `LowCardinality` | 谓词改写为整数比对，按整数 Code 做 Hash / GroupBy / Join |
| **时间戳 / 自增 ID / 窄整数** | 单调递增或局部 `max - min` 窄 | `Delta / DoubleDelta` + `FOR` + `Bit-Pack` | 单缓存行高密装载，FastLanes / AVX2 并行解包与比较 |
| **URL / 日志 / 高基数短文本** | `NDV` 极高，但共享大量高频短子串 | `FSST`（无序）/ `Delta Byte Array`（有序） | 保持单行随机解压能力，配合 StringView 仅还原存活行 |
| **金融金额 / 监控时序浮点** | 十进制小数精度固定，或相邻读数平缓 | `ALP`（通用十进制浮点）/ `Chimp`（时序） | 无损转回窄位宽整数后走 SIMD 向量化流水线 |
| **多条件过滤行号集 / 稀疏位** | 局部稀疏与局部稠密交替混合 | `Roaring Bitmap` + Validity RLE | 容器级无分支位交并，直接驱动延迟物化按需跳读 |

---

## 三、编码感知执行（Encoding-Aware Execution）：把计算留在压缩域

看懂了单列怎么压，真正的重头戏在于执行引擎怎么算。回到开头那条 100 万行的过滤聚合查询，把传统“先全量解码再逐行计算”和现代向量化引擎的“编码域直算 + 延迟物化”并排对比，就能看清每一处性能红利从哪来。

![先解压后计算 vs 编码域直算：过滤与分组聚合管线对比](/images/diagrams/aug-exec-encoding-simd-pushdown.svg)

下半区的编码感知管线，靠四项环环相扣的技术把无谓的数据搬运压到了下限：

1. **编码域谓词改写（Predicate Rewriting on Codes）**：面对 `event_type = 'purchase'` 或 `country IN ('US', 'CN', 'JP')`，算子不急着解开 100 万行数据，而是先扫一遍只有几百到几千项的字典表，把字符串条件翻译成整数 `code == 3` 或 `code IN (2, 5, 7)`。若字典本身按字节序构建，连 `country BETWEEN 'A' AND 'M'` 也能直接换成整数区间 `code BETWEEN low AND high`。随后一条 SIMD 比较指令扫过紧凑位打包码流，几微秒就能吐出命中的行号位图。
2. **延迟物化（Late Materialization / `LazyVector`）**：既然 96% 的行都会死在 `event_type` 过滤上，扫描器读 `country` 和 `amount` 时压根不触碰磁盘页或解压逻辑，只向上游交出一个包裹着数据源句柄的 `LazyVector`。直到过滤算子把 4% 的存活行号敲定，`LazyVector` 才按行号跳过整段无用页，只拉取并还原那 4 万行有效载荷。
3. **跨算子字典与游程传播（Dictionary & RLE Propagation）**：拉出来的 `country` 可以继续保持 `DictionaryVector` 形态进入 `HashAggregate`。聚合算子看到输入是单字典包裹的整数码流，直接跳过字符串哈希，按整数 `code` 建桶累加。如果上游是 RLE/REE 编码的连续重复块（如 `'CN'` 连续重复 50,000 次），聚合器还能一步跨过五万行，直接执行 `sum[CN] += 50000 * val`。一直等到即将把最终那 200 行汇总结果发给客户端前，Sink 算子才查一次字典把整数编号翻回国家名称。
4. **`DecodedVector` 统一抽象避免代码爆炸**：如果引擎里有 8 种编码、15 种数据类型、100 个内置函数，两两手写特化会炸出上千套分支。Meta Velox 为此设计了 [`DecodedVector`](https://facebookincubator.github.io/velox/develop/vectors.html) 视图，对上层通用表达式暴露统一的 `baseVector + indices[] + nulls` 逻辑平坦接口。无论底层进来的是 `FlatVector`、`ConstantVector`（所有下标指向槽位 `0`），还是多层嵌套的 `DictionaryVector`（自动折叠索引映射链），都无需深拷贝一个字节就能复用同一套算子代码。引擎只需为最高频的等值过滤、哈希探测和简单聚合开辟特化通道，便能兼顾性能与维护成本。

---

## 四、编码生命周期与转换边界：什么时候必须果断解码？

既然保持编码态这么快，是不是所有向量都该一路捂着编码直到查询结束？绝非如此。在复杂的执行计划里，编码既是加速器，也是一份带作用域限制的契约；不少时候，编码本身还是算子在运行期动态造出来的“零拷贝中间表示”。

![编码向量跨算子生命周期：零拷贝传播、重映射与物化边界](/images/diagrams/aug-exec-encoding-transcode-boundary.svg)

沿着上图的状态流转往下看，这里有“零拷贝复用”与“果断解码止损”两面。

先看复用这一面。`DictionaryVector` 早已超越存储格式，成了内存里的零拷贝关系代数原语。当 `Filter` 从 4,096 行宽表里筛出 300 行时，它不用把几十列宽字符串搬到新缓冲区，只需给原向量套上一层 `indices = [2, 19, 45, ...]` 的 `DictionaryVector` 外壳。同样，当 `Hash Join` 一行左表匹配到 5 行右表时，输出端只需生成重复下标 `[0, 0, 0, 0, 0]` 指向原行。最经典的例子是 [Trino 对 `UNNEST` 数组展开算子的改造](https://trino.io/blog/2019/08/23/unnest-operator-performance-enhancements.html)。过去把包含十个元素的数组行展开成十行，得把同行伴随的所有标量列深拷贝十遍。改用 `DictionaryBlock` 只写重复索引指向原底表后，线上实测最高拿到了约 9 倍延迟提速与 13 倍 CPU 削减。

再看止损这一面。一旦撞上下列三条物理或语义边界，死守编码不仅可能算错结果，还会引发严重的间接寻址倒挂：

1. **跨文件局部字典冲突（Local vs Global Scope）**：Parquet 的字典默认局部于单个 Row Group 的 Column Chunk。文件 A 里 `"US" -> 0, "CN" -> 1`，文件 B 里可能刚好相反，是 `"CN" -> 0, "US" -> 1`。两个文件汇入同一个 `Hash Join` 或跨节点 `Shuffle Exchange` 时，直接比对 `0 == 0` 会把美国和中国连到一起。此时引擎有三条出路。第一条是像 StarRocks 全局低基数字典优化那样，在元数据或扫描期统一维护表级或分区级全局字典（Global Dictionary），让整条分布式流水线直接拿全局 `int32` 做 Shuffle 与 Join。第二条是在算子入口插一道轻量的字典归一化算子（`RemapDictionary`），把局部编号翻成统一编号。第三条则是如果拼接后发现唯一值扩到了百万级、重映射表比原数据还贵，就干脆展开（Flatten）回原始字符串。
2. **多层索引包裹与高选择率失速**：如果一个向量连续经过 Filter、Project、Join 套上了三四层 `DictionaryVector`，每次取值都要连跳多次 `indices[indices[i]]`，很容易引发缓存缺失。另一种常见情形是，原本 4,096 行的字典底座经过强过滤只剩 3 行存活，却还拖着一整块 10 MiB 的底层字符串池不释放，白白拉高算子内存水位（例如准备写盘 Spill 或塞进网络序列化缓冲前）。此时主动做一次紧凑物化（Compact / Flatten），只把存活的那几行拷出来释放大底座，反而是更划算的买卖。
3. **非保序算术、复杂字符串函数与兼容矩阵**：对 `substr(url, 5, 10)` 或正则匹配，先在几千项字典底座上算一遍再套回原 `indices` 依然很赚，但必须提防除零报错或 `rand()` 这类非确定性函数在未被选中的死字典项上提前触发。遇到跨多列复杂算术或外部黑盒 C++/Python UDF 时，老老实实解码回 `FlatVector` 才是正道。同样，在开放湖仓写入端启用新编码（如 Parquet `BYTE_STREAM_SPLIT` 或 `DELTA_LENGTH_BYTE_ARRAY`）前，还得核对下游全部消费引擎（Spark、Trino、Flink 以及旧版 DuckDB）的 Reader 兼容性矩阵。对生产数据湖而言，省下 15% 存储却让下游某个 ETL 读取器抛 `Unsupported encoding` 挂掉，首先是一起可用性故障。

---

## 五、主流存储格式与计算引擎的工程分野

把开放文件格式、内存交换标准与主流 MPP、云数仓、GPU 引擎放在同一张坐标系里横向审视，可以看到工业界围绕“谁来拍板选编码、编码能穿透几层算子”走出了清晰的路线差异：

| 系统 / 格式 | 核心编码武器库 | 选型策略（自动 vs 显式） | 执行层穿透深度与标志性取舍 |
| --- | --- | --- | --- |
| **Apache Parquet / ORC** | Dict、RLE/BitPack Hybrid、Delta 系列、Byte Stream Split / ORC RLEv2 | Writer 按类型与字典体积阈值自动降级 | 开放湖仓事实标准；局部字典作用域限于 RowGroup/Stripe，易被朴素 Reader 过早解码 |
| **Apache Arrow** | `DictionaryArray`、`RunEndEncoded`（REE）、Validity Bitmap | 上游转换或算子显式构造 | 跨语言零拷贝内存总线；设计重心是 CPU 随机直访而非极限磁盘压缩率 |
| **Meta Velox / Trino** | `Flat`、`Constant`、`Dictionary`、`Sequence/RLE`、`LazyVector` | 连接器与算子运行期动态包裹 | 将编码做成执行层一等公民；靠 `DecodedVector` 与 `DictionaryBlock` 贯穿过滤、投影与 `UNNEST` |
| **DuckDB** | Constant、RLE、FOR、BitPack、Dict、`FSST`、`ALP`、`Chimp`、`Patas` | Checkpoint 采样块统计全自动竞价选型 | 新型轻量编码学术转化标杆；证明了高带宽 SIMD 解码可令压缩落盘表跑赢未压缩内存表 |
| **ClickHouse** | `LowCardinality(T)`、`Delta`、`DoubleDelta`、`Gorilla`、`T64` + LZ4/ZSTD | 暴露给工程师按列 Schema 显式精调 | 极致扫描吞吐；专家可控性最强，但把分布误判（如高基数列误套 `LowCardinality`）的风险留给用户 |
| **StarRocks / Doris** | 列级 Dict、RLE、Bit-Shuffle、FOR + 页级 LZ4/ZSTD | 存储层自动选型 + CBO 优化器全局字典改写 | StarRocks CBO 可将低基数字符串列的 `JOIN / GROUP BY / 投影` 整条改写为全局字典整数 ID 执行 |
| **Snowflake / BigQuery / Redshift** | 微分区列式自动压缩、Capacitor Def/Rep 层级、Redshift `ENCODE AUTO` | 云端黑盒自动管理（Redshift 兼顾手动与采样建议） | 用户只管 Clustering / Sort Key；Redshift 特意抑制对 Sort Key 列的过重压缩以保护范围定位延迟 |
| **SingleStore / RAPIDS cuDF** | Seekable Dict/RLE/LZ4（SingleStore）；GPU 定长/字典/ByteStreamSplit | 面向点查或 GPU Warp 并行度定制 | SingleStore 改造块编码支持单点随机直达以满足 HTAP；GPU 极度排斥串行熵解码与变长指针追逐 |

仔细看这张对照表，有两处工程拉扯格外值得做系统设计时留意。

第一处是顺序扫描吞吐与点查定位延迟（Seekability）的拉扯。Amazon Redshift 的自动压缩器有一条很有经验的例外规则：绝不对排序键（Sort Key）列施加最激进的重度编码压缩。否则做窄区间范围扫描（Range-Restricted Scan）时，花在定位解压块头上的时间会把索引裁剪省下来的红利吃掉。出于同样的考量，HTAP 引擎 SingleStore 专门给列存里的 Dictionary、RLE 乃至 LZ4 补齐了块内跳转索引（Seekable Encoding），防止一次高并发主键点查被迫解压几万行陪跑数据。

第二处是更新、读时合并（Merge-on-Read）与 Compaction 对编码秩序的侵蚀和重建。前面提到的高压缩率，几乎都建立在“不可变段（Immutable Segment）且排好序”的前提之上。一旦线上业务开始高频乱序追加、写入删除向量（Deletion Vector）或局部更新，原本绵延几万行的 RLE 游程就会被打碎，微分区 `Min/Max` 边界互相重叠，块内 FOR 差值跨度也会迅速拉大。因此，现代列存引擎里的后台 Compaction 从来不只是为了合并小文件和清理死行，它同时是一次物理重整：重排聚簇顺序、清洗膨胀字典，并按最新统计分布重新锻造一遍列编码。

---

## 六、把 Encoding 纳为物理计划属性：优化器的下一块拼图

回看过去二十年查询优化器（如 Cascades 框架）的演进，我们已经习惯把数据分布（Distribution）和排序顺序（Ordering）建模成严格的物理属性（Physical Property）。借助 `Exchange` 和 `Sort` 强制器，优化器可以在全局计划树上算清复利（详见[《深入 Calcite VolcanoPlanner》]({{< relref "2026-09-02-dive-calcite-cost-and-traits.md" >}})与[《Hash 还是 Sort》]({{< relref "2026-09-10-dive-hash-sort-strategy.md" >}})）。顺着同一条思路再往前走一步，列编码完全应该成为继分布与顺序之后的第三类一等物理属性（`ColumnEncodingProperty`）。

一份能安全指导优化器做跨算子决策的编码属性签名，不能只挂一个笼统的 `"Dictionary"` 标签，至少得刻画清五个契约维度：

1. **身份与作用域（Identity & Scope）**：这份字典或基准帧绑定的是哪一个唯一字典 ID？它的有效范围是单页、单文件 Row Group，还是整张表可跨节点复用的全局字典？
2. **代数保持性（Algebraic Semantics）**：该编码只保等值（无序字典、FSST），还是同时保序（保序字典、同基准 FOR）？面对 `NULL`、浮点数 `+0.0 / -0.0` 与 `NaN`，是否严格满足 SQL 标准比较契约？
3. **算子能力集（Operator Capabilities）**：当前编码是否支持 `O(1)` 随机下标访问、按游程跳跃聚合，或在不解包的前提下直接算哈希？
4. **状态转换算子（Enforcers / Transitions）**：正如无序变有序要插 `Sort`，局部字典撞上跨文件 `Hash Join` 时也需要显式转换。优化器可以在计划树里直接比较插入 `RemapDictionary`（重映射为全局码）与插入 `DecodeToFlat`（提前物化成原值）两条路径的 CPU 和网络字节账单，挑最便宜的位置落刀。
5. **渐进落地路径**：真实引擎研发完全不必一口气把一百个算子重写一遍。更稳妥的节奏是先让 Scan 改掉“出口无条件转 FlatVector”的习惯，立住类似 `DecodedVector` 的零拷贝兜底视图与 `LazyVector` 延迟物化机制。接着优先打通收益最高、语义最清晰的低基数字典等值过滤 / Group By / Join 改写和 FOR Bit-Packing SIMD 扫描。最后以平坦路径作为语义黄金基准，把空值、字典越界与 Spill 边界全部覆盖住。

当存储页、内存向量、SIMD 寄存器、网络 Shuffle 与优化器属性在同一套编码契约下咬合成闭环，数据也就不用再反复脱壳穿壳，而是以最贴合硅片物理规律的紧凑形态在算子间流淌。

---

## 参考资料与延伸阅读

> 资料与范围说明：文中涉及的开源格式规范与引擎机制分别核对自 Apache Parquet Encoding / Versioning 规范、ORC v1 规范、Apache Arrow Columnar Format（含 Run-End Encoding）、Meta Velox Vector 文档、DuckDB Storage Internals、ClickHouse Compression / `LowCardinality` 文档、StarRocks CBO 低基数字典优化文档及 Apache Doris 列存文档（截至 2026 年 10 月复核状态）。第六节关于统一 `ColumnEncodingProperty` 物理属性代数的建模属于面向执行引擎架构的演进推演。

### 经典论文脉络

1. Claude E. Shannon, *A Mathematical Theory of Communication*, [Bell System Technical Journal 1948](https://doi.org/10.1002/j.1538-7305.1948.tb00917.x).
2. Mike Stonebraker et al., *C-Store: A Column-oriented DBMS*, [VLDB 2005](https://www.vldb.org/archives/website/2005/program/paper/thu/p553-stonebraker.pdf).
3. Peter Boncz, Marcin Zukowski, Niels Nes, *MonetDB/X100: Hyper-Pipelining Query Execution*, [CIDR 2005](https://www.cidrdb.org/cidr2005/papers/P19.pdf).
4. Daniel J. Abadi, Samuel Madden, Miguel Ferreira, *Integrating Compression and Execution in Column-Oriented Database Systems*, [SIGMOD 2006](https://www.cs.umd.edu/~abadi/papers/abadisigmod06.pdf).
5. Yinan Li, Jignesh M. Patel, *BitWeaving: Fast Scans for Main Memory Data Processing*, [SIGMOD 2013](https://pages.cs.wisc.edu/~jignesh/publ/bitweaving.pdf).
6. Samy Chambi, Daniel Lemire et al., *Better bitmap performance with Roaring bitmaps*, [Software: Practice and Experience 2016](https://roaringbitmap.org/).
7. Peter Boncz, Thomas Neumann, Viktor Leis, *FSST: Fast Random Access String Compression*, [PVLDB 2020](https://vldb.org/pvldb/vol13/p2649-boncz.pdf).
8. Panagiotis Liakos et al., *Chimp: Efficient Lossless Floating Point Compression for Time Series Databases*, [PVLDB 2022](https://www.vldb.org/pvldb/vol15/p3058-liakos.pdf).
9. Maximilian Kuschewski et al., *BtrBlocks: Efficient Columnar Compression for Data Lakes*, [SIGMOD 2023](https://www.cs.cit.tum.de/fileadmin/w00cfj/dis/papers/btrblocks.pdf).
10. Azim Afroozeh, Peter Boncz, *The FastLanes Compression Layout: Decoding > 100 Billion Integers per Second with Scalar Code*, [PVLDB 2023](https://github.com/cwida/FastLanes).
11. Azim Afroozeh, Leonardo X. Kuffo, Peter Boncz, *ALP: Adaptive Lossless floating-Point Compression*, [SIGMOD 2024](https://github.com/cwida/ALP).

### 工业系统文档与工程案例

- **格式与内存标准**：[Parquet Encodings](https://parquet.apache.org/docs/file-format/data-pages/encodings/) & [Format Versioning](https://parquet.apache.org/docs/file-format/versions/) · [ORC v1 Specification](https://orc.apache.org/specification/ORCv1/) · [Apache Arrow Columnar Format](https://arrow.apache.org/docs/format/Columnar.html) & [Querying Parquet with Millisecond Latency](https://arrow.apache.org/blog/2022/12/26/querying-parquet-with-millisecond-latency/)
- **计算引擎与存储实现**：[Meta Velox Vectors](https://facebookincubator.github.io/velox/develop/vectors.html) · [Trino UNNEST DictionaryBlock Optimization](https://trino.io/blog/2019/08/23/unnest-operator-performance-enhancements.html) · [DuckDB Compression Internals](https://duckdb.org/docs/stable/internals/storage.html) · [ClickHouse Database Compression](https://clickhouse.com/resources/engineering/database-compression) · [StarRocks Low-Cardinality Join Optimization](https://docs.starrocks.io/docs/sql-reference/System_variable/#cbo_enable_low_cardinality_optimize_for_join) · [Apache Doris Columnar Storage](https://doris.apache.org/docs/dev/key-features/columnar-storage/) · [SingleStore Seekable Columnstore](https://docs.singlestore.com/db/v9.0/create-a-database/columnstore/) · [RAPIDS cuDF Parquet Guide](https://docs.rapids.ai/api/cudf/stable/user_guide/api_docs/api/cudf.dataframe.to_parquet/)
