---
title: "当 SQL 引擎遇上大模型：从黑盒 UDF 到语义融合内核的架构推演"
slug: "sql-llm-fused-engine-architecture"
aliases:
  - "/2026/11/22/sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline/"
date: 2026-11-22T12:20:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - AI Infra
  - 数据库
tags:
  - SQL
  - LLM
  - 语义算子
  - 查询优化器
  - 多模态
  - Vector Search
  - KV Cache
  - Data Infra
description: "从千万级非结构化文档清洗与知识入库的真实瓶颈出发，沿着“类型与逻辑代数 → 语义代价优化与 PrefixLocality 物理属性 → 异构异步执行与推理协同 → 开放表格式增量闭环”的推演路径，拆解 SQL 引擎与 LLM 运行时深度融合的内核设计。"
draft: false
toc: true
math: true
---

假设手里有 1,000 万份企业合同 PDF、扫描票据和原始业务日志，散落在对象存储的不同目录里。业务方提了一个今天很常见的需求：把这些文件洗干净，去掉重复项和个人敏感隐私（PII，例如姓名、身份证号与账号），再抽出关键条款与风险等级，做成一份同时支持关键词与高维向量混合检索的知识库。以后每周新增几万份文件时，整套结果还要能低成本增量更新。

如果按过去顺手的工程习惯去搭这套系统，大多数团队都会先后走过两条弯路。而这两条弯路撞上的边界，恰好把下一代 SQL × LLM 融合引擎该长成什么样推演了出来。

---

## 一、两条朴素路线的尽头：为什么“胶水拼接”与“黑盒 UDF”都会撞墙？

第一种做法是按工序拼装独立工具。团队先写 Python 脚本从对象存储拉文件，交给文档解析库转成纯文本，落盘后再起 Spark 作业做词面去重。接着把向量抽出来丢进单独的脚本跑聚类和成对比对，再导入外部向量库，最后另起一批 Worker 调 vLLM 做结构化抽取。

管线在小样本上跑起来似乎挺顺，可一旦数据量拉到千万级，四个物理瓶颈会同时冒头：

1. **跨系统序列化与反复落盘**：每跨过一道工具边界，整批数据就要重新编码、过一遍网络，再落回对象存储。用不了几步，I/O 和序列化开销就会盖过有效计算。
2. **非结构化内存放大**：一份 20 MB 的扫描 PDF 在解码、渲染和切块之后，内存占用很容易涨到 300–400 MB。上游拉取只要比下游处理快一点，积压的中间结果很快就会把 Worker 打到 OOM。
3. **推理缓存被打散**：大模型处理长提示词时，第一遍阅读并生成键值缓存的阶段叫 Prefill；如果一批请求共用同一段开头，后续请求就能命中 Prefix KV-Cache 省掉重复计算。可上游往往按存储分片乱序吐数据，共享同一长模板或同一主题背景的文档被拆散到不同批次和不同 GPU 节点，缓存命中率跌到底部，大量算力白白烧在重复 Prefill 上。
4. **长作业容错成本失控**：为了省钱，离线推理常跑在随时可能被回收的抢占式 GPU（Spot 节点）上。节点一旦被抢占，传统脚本或按血缘重算的机制，会把之前几小时烧掉的 LLM Token 账单推倒重来。

为了省掉跨系统胶水，团队很快会转向第二种做法：把解析、去重、向量化和模型调用全包成 Python UDF，塞进现有的分布式 SQL 引擎里一锅端。

入口确实统一成了 SQL，但一到真实生产查询，优化器立刻成了“瞎子”。在传统关系数据库眼里，每个黑盒 UDF 都只是一段看不透的函数调用。它不知道 `file_path` 背后指着 10 KB 纯文本还是 2 GB 视频，也分不清一条正则只花 5 微秒、一次 70B 大模型抽取却要 300 毫秒且按 Token 计费。它更不知道相邻两个 UDF 其实在反复读同一篇 10K Token 的长文档。结果引擎既不敢把廉价过滤往前挪，也做不了批处理重排；GPU 一边空等 I/O，一边还要为大量本该早早拦掉的脏数据买单。

走到这里，真正的核心问题才浮出来。传统数据库面对千变万化的业务需求，从来不是靠堆专用工具或黑盒函数。它沉淀出极少数正交的内核原语（数据表示 → 代数算子 → 代价优化 → 物理执行 → 事务存储），让系统自己把声明式意图编成高效计划。沿着同一条内核思路反推，要让 SQL 引擎真正看懂并驾驭多模态与大模型负载，每一层究竟缺了哪块拼图？

---

## 二、第一块拼图：让引擎先“看见”大对象与语义计算

要让优化器睁开眼睛，第一步不是往 SQL 里堆语法糖，而是补齐数据表示与逻辑代数两处最基础的盲区：先让引擎理解非结构化大对象，再把看似五花八门的 AI 工序压成极少数可优化的关系算子。

### 2.1 用惰性 `BlobRef` 打破“内联炸列存、裸路径丢治理”的死结

面对几十 MB 的 PDF、音频或视频，数据库一直卡在两难里。要是把原始字节直接当成 `BINARY` 列内联塞进 Parquet 或数仓数据页，常规标量列的压缩比、缓存行局部性和扫描吞吐都会大幅滑坡。可要是表里只留一串裸 URI 字符串（例如 `'s3://bucket/a.pdf'`），SQL 又失去了版本快照和行级权限控制，优化器更无从得知这条路径背后藏着多大的文件。

破局点在于把大对象指针升格为类型系统的一等公民，也就是惰性大对象引用类型 `BlobRef`。工业界已有不少对应形态，包括 BigQuery `ObjectRef`、Snowflake `FILE`、Lance `Blob v2` 与 Apache Paimon `.blob`。主表列存页里不再硬塞几十 MB 的原始内容，只紧致存放一张几十字节的轻量“提货单”——`(uri, offset, length, etag, mime_type)` 和常规标量列，原始字节流则通过物理分流独立存放、保持惰性。

多出这一个类型，直接改写了底层扫描（`TableScan`）的行为：

1. **元数据谓词零代价下推**：像 `WHERE size_bytes BETWEEN 1024 AND 52428800 AND updated_at >= ...` 这样的条件，在列存扫描阶段靠文件块头的最小/最大值索引（ZoneMap）和分区裁剪就能拦掉绝大多数无效文件，连一次对象存储 GET 请求都不用发。
2. **字节加权分片与延迟物化**：只要后续算子没碰文件内容，原始字节流就永远不会被读进内存。一旦真正消费 `BlobRef`，调度器就按描述符里的 `length` 依据字节总量（而不是行数）切分 Split，避免单个 2 GB 视频把某个 Worker 拖成慢节点；底层的异步对象 I/O 池还会自动做 Range Coalescing（把小于 1 MiB 的相邻碎区间合并成一次 HTTP 范围读，省掉往返开销）与分片预取。

### 2.2 把纷繁的 AI 工序抽象为四类正交关系算子

解决了“数据怎么进表”，紧接着容易掉进第二个诱惑。AI 数据管线里既有 PDF 解析和敏感词脱敏，又有 MinHash 模糊去重、KMeans 向量聚类、成对语义比对、混合检索和 LLM 抽取。干脆给每种算法都在内核里造一套专用阶段行不行？

答案是否定的。业务算法年年翻新，今天加一项版权检测，明天换一种聚类变体，把算法名写死在引擎骨架里，内核很快就会僵化。跳出具体算法名，从数据形态和计算复杂度去归纳，这些看似迥异的操作其实都能收束到四类正交的关系代数扩展算子。每个算子都向优化器暴露同一份六元组契约：输入与输出的强类型 Arrow Schema、算力域、单行 Cost、预估 Selectivity，以及语义精度约束。

1. **异步语义变换与过滤：`AsyncMap` / `SemProject` / `SemFilter`**
   在逻辑计划眼里，PDF 版面解析、SIMD 正则加轻量 NER 两级脱敏、Embedding 编码，以及大模型分类和字段抽取（`AI_CLASSIFY`、`AI_EXTRACT`、`AI_FILTER`）都是同一件事。它们只是把输入列异步映射成受 Schema 约束的输出列。真正的区别只在后端绑定的物理内核——可能是 Rust 原生算子、独立解码进程池、本地 GPU 模型，或者远端 vLLM 服务。
2. **语义分区：`SemanticPartition`**
   传统分布式 SQL 靠 `HashPartition(key)` 把精确相等的键路由到同一节点。到了近似语义的世界，MinHash 的局部敏感哈希分带（LSH Band）和 KMeans 质心干的是同一件事。它们给每行打上语义分区键 `bucket_id` 或 `cluster_id`，把原本全局 \(O(N^2)\) 的语义比较锁死在局部簇内。更实用的是，KMeans 产出的质心与簇归属还能一鱼三吃。下游同时复用它做簇内去重 Blocking、多样性分层采样（如 FineWeb-2 / D4 策略），以及直接充当 IVF 向量索引的底层倒排桶。
3. **近似相似度连接：`SimilarityJoin`**
   离线大规模成对语义比对（SemDeDup 去重、实体消歧、RLHF 偏好对构造）和在线高维向量检索（ANN Top-K）看似分属两个世界，在关系代数里却是同一个算子。前者是表和自己的自连接，后者是 Query 表与 Base 表的索引连接。在代数层统一之后，优化器就能像挑 `Hash Join` 还是 `Index Nested-Loop Join` 那样按场景拍板：
   - 面对离线大表自连接，先借 `SemanticPartition` 分簇隔离（并用 Balanced KMeans 或单簇上限 `m_max` 拦住超级热点簇），再在簇内把 \(m\) 条 L2 归一化向量拼成矩阵 \(E \in \mathbb{R}^{m \times d}\)，用单次 GPU FP16/BF16 矩阵乘法 \(E \cdot E^T\) 替代双层循环，只把落在模糊灰区的候选对送给 LLM 当裁判；
   - 面对带结构化过滤（例如 `tenant_id`、时间窗口）的在线召回，则按过滤选择率在 Pre-filtering（过滤极严时先走倒排或 B-Tree 再精确算距离）与 Iterative Filtering（过滤较松时边遍历 HNSW/DiskANN/IVF-PQ 索引图边验位图掩码）之间动态切换，再通过倒数排名融合（RRF）把向量结果和 `BM25` 关键词排名合流进同一执行计划。
4. **语义归约与迭代不动点：`SemAgg` / `IterativeFixpoint`**
   MinHash 分桶之后，如果文档 A 像 B、B 像 C，就需要把跨桶重复文档归成同一个弱连通分量（WCC）。为了防止单个大桶内两两连边引出 \(O(k^2)\) 条边，通常取桶内最小 `doc_id` 构造 \(O(k)\) 条星型边，再跑交替大星-小星迭代；这在关系代数里正是标准的迭代不动点算子。至于超长上下文的跨行语义汇总（例如 Snowflake `AI_AGG`），则对应带窗口预算和 Tree-Reduce 分治归约的 `SemAgg`。

有了 `BlobRef` 和这四类算子，开篇那个需要七八套脚本硬拼的企业合同知识库构建任务，就能收束成一条声明式、且对优化器完全透明的 SQL：

```sql
WITH raw_docs AS (
  SELECT
    doc_id, tenant_id, file_ref,
    -- 统一建模为 AsyncMap：布局解析 + SIMD 正则与轻量 NER 分级脱敏
    PII_REDACT(AI_PARSE_DOCUMENT(file_ref, mode => 'LAYOUT')) AS clean_text
  FROM lakehouse.raw_pdfs_table
  WHERE size_bytes BETWEEN 1024 AND 52428800
    AND updated_at >= CURRENT_DATE - INTERVAL '30' DAY
),
dedup_and_clustered AS (
  -- 词面近似去重（SemanticPartition(LSH) + IterativeFixpoint WCC）
  -- 与语义聚类（AI_EMBED + SemanticPartition(KMeans)）统一为关系算子
  SELECT
    doc_id, tenant_id, clean_text, emb,
    SEMANTIC_PARTITION(emb, method => 'KMEANS', model => 'corpus_50k') AS cluster_id
  FROM (
    SELECT doc_id, tenant_id, clean_text, AI_EMBED(clean_text, model => 'bge-m3') AS emb
    FROM MINHASH_DEDUP(TABLE raw_docs, text_col => 'clean_text', threshold => 0.8)
  )
),
curated AS (
  -- SimilarityJoin：簇内 GPU GEMM 精确余弦去重，规避全局 O(N^2)
  SELECT doc_id, tenant_id, clean_text, emb, cluster_id
  FROM SIMILARITY_DEDUP(
    TABLE dedup_and_clustered,
    partition_by => 'cluster_id', vector_col => 'emb', cosine_threshold => 0.95
  )
)
INSERT INTO lakehouse.curated_knowledge_base
SELECT
  doc_id, tenant_id, clean_text, emb,
  -- 同一文档上的过滤与抽取可评估融合方案，质量与代价见第 3 节
  AI_EXTRACT(
    clean_text,
    schema => 'STRUCT<summary STRING, risk_level STRING, entities ARRAY<STRING>>',
    -- 示例：在人工标注验证集上对字段抽取 F1 的期望下限（过滤级联另按参考模型校准）
    quality_target => 0.95
  ) AS structured_meta
FROM curated
WHERE AI_FILTER(clean_text, 'contains actionable compliance or contract obligations');
```

---

## 三、第二块拼图：合同清洗管线里，哪些步骤可以换序？ {#三第二块拼图成本相差五个数量级优化器如何自动排兵布阵}

算子进到逻辑计划之后，优化器面对的第一个现实问题是：哪些步骤可以调换先后顺序？

同一份合同先查文件大小，再查更新时间，调换这两步仍会留下相同的文件。脱敏和去重就不同了。假设两份合同只有签字人的姓名不同，脱敏会把两个姓名都换成同一个占位符。按全文精确去重，先脱敏会把两份合同合成一份，先去重则会留下两份。只要业务要求在脱敏文本上判重，这个先后关系就已经写进了查询语义，优化器只能在其余合法的顺序里比较成本。

### 3.1 算一次过滤顺序的账 {#31-从三维帕累托代价里长出漏斗顺序}

假设有 100 份合同，大小检查 A 每份花 1 个成本单位，99 份通过。日期检查 B 每份花 5 个单位，10 份通过。两项检查只读同一份元数据，结果确定，逐份执行，成本固定。用这组数字手算一下两种顺序：

| 执行顺序 | 第一遍检查 | 第二遍检查 | 总成本 |
| --- | ---: | ---: | ---: |
| A → B | 100 × 1 | 99 × 5 | 595 |
| B → A | 100 × 5 | 10 × 1 | 510 |

B 每查一份贵五倍，却能让 90 份合同跳过 A。把账摊回每份输入，两个顺序分别花 5.95 和 5.10 个单位。记每次检查的成本为 \(C_i\)，在这批输入上的通过率为 \(S_i\)，A 排在前面更省或持平的条件是：

\[
C_A + S_A C_B \le C_B + S_B C_A
\quad\Longleftrightarrow\quad
C_A(1-S_B) \le C_B(1-S_A).
\]

两者都能淘汰一部分输入时，可以按单位淘汰成本 \(C_i/(1-S_i)\) 从小到大排序。套进上面的算例，A 的排序值是 \(1/(1-0.99)=100\)，B 的排序值是 \(5/(1-0.10)\approx 5.56\)，B 远小于 A，所以 B 排在前面更省。反过来，如果一项检查放行全部输入，排在前面就省不掉任何后续工作。

只比较相邻两个过滤器时，知道它们在共同输入上的通过率就够了。推广到 3 个及以上过滤器做全局排序，要求各过滤器单行成本固定且统计独立（使每个前缀通过率保持稳定），此时按 \(C_i/(1-S_i)\) 升序才能保证最优。谓词一旦相关，局部贪心交换未必得到全局最优解。比如前面再加一道租户过滤，所选租户可能全是近期合同，就得在该租户数据上重估日期检查的通过率。这一结果出自 [Hellerstein 与 Stonebraker（SIGMOD 1993）](https://doi.org/10.1145/170035.170078) 与 [Predicate Migration 讲义 PDF](https://15721.courses.cs.cmu.edu/spring2019/papers/23-optimizer2/hellerstein-sigmod1993.pdf)。

到了模型调用这一步，变数又多了一层：文档长短、批大小和前缀缓存都会改变单行成本，换模型还可能漏掉条款。Palimpzest 的房源查询提供了一个直观例子——地址和价格可以从文字里直接读到，先检查这两项，只把通过的房源送去调视觉模型看房间采光。作者在样本上收集计划统计量，同时用运行时间、费用和标注结果上的 F1 比较候选方案。迁移到合同管线，也可以拿同一批已标注合同估计通过率、记下推理账单，再核对每种方案漏掉了哪些条款（[Palimpzest，CIDR 2025，图 3](https://www.vldb.org/cidrdb/papers/2025/p12-liu.pdf)）。

### 3.2 换一种模型执行计划，怎样检查质量？ {#32-三条高杠杆逻辑改写经典-sql-优化的语义镜像}

顺着成本账继续往下算，就会遇到逻辑改写怎么保质量的问题。开篇的 SQL 先用 `AI_FILTER` 判断合同里有没有可执行的义务，再用 `AI_EXTRACT` 从通过的合同里抽字段。一种候选改写是让模型在同一次调用里同时返回判断和字段：通过的合同少读了一遍正文，可被拒绝的合同也可能多吐出一段没用的答案，而且判断和抽取放进同一个提示词之后，输出分布本身也会变。要比较这两种计划，就得在同一批合同上同时记下输入与输出 token 数、义务条款召回率和字段准确率。

另一种做法是保留过滤步骤，先请廉价代理模型给合同打分。LOTUS 的过滤级联用参考模型的判断来校准接受和拒绝阈值，只把落在两个阈值之间的灰区样本交给参考模型。代理到底省了多少次调用，取决于这批合同的分数分布。需要留意的是，阈值卡住的是相对于参考模型的精确率和召回率；想知道合同里的真实义务漏了多少，仍然得拿人工标注来核对（[LOTUS，语义过滤与级联](https://arxiv.org/abs/2407.11418)）。

如果错误集中在长合同尾部——比如模型读完正文却漏掉附录里的赔偿义务——还可以尝试把文档拆块、逐段抽取，再合并同一条款的结果。DocETL 正是把文档分块和任务分解做成候选改写，在样本上比较输出质量。对合同场景来说，一份正文在前一页、例外条件在后一页的样本，恰好能测出分块有没有切断决定条款含义的上下文（[DocETL，改写规则与计划评估](https://arxiv.org/abs/2410.12189)）。

### 3.3 让共享前缀的请求在同一个推理节点相遇 {#33-把-prefixlocality-变成-cascades-的第三个一等物理属性}

即使每份合同只调一次模型，同一个推理节点仍可能反复计算相同的提示词前缀。假设一批请求都以同一段抽取指令开头，后面拼上不同版本的合同模板与各自正文。把使用同一模板的请求排在一起先发出去，后面的请求就能在缓存被逐出前复用更长的前缀。已有研究在 Spark 与 vLLM 上量化了行顺序、行内字段顺序和 KV 缓存复用之间的关系（[Optimizing LLM Queries in Relational Workloads](https://arxiv.org/abs/2403.05821)）。

沿着这个思路，可以在物理计划中新增一个 `PrefixLocality` 属性。执行器根据最终提示词的共同 token 前缀给请求分组，必要时重排，再把同组请求路由到持有对应缓存的节点。不过两份合同哪怕属于同一主题，也可能从第一个正文 token 起就分岔了。优化器真正要估的是实际可复用的前缀长度，并拿省下来的预填充时间去和排序、跨节点传输、排队开销比一比划算不划算。

---

## 四、第三块拼图：计划画干净了，怎么喂饱 GPU 又不爆内存？

优化器挑出了一个满足质量目标的候选计划，但真把这套计划放到几百张 GPU 和 PB 级非结构化文件上跑起来，物理执行层很快会暴露出新的矛盾。异步对象存储下载、CPU 密集型文档解码、稠密 GPU 矩阵乘法，以及有状态的 LLM 连续批推理，是四种资源画像截然不同的负载。把它们硬塞在同一个线程模型里，轻则 GPU 饥饿空转，重则内存一路涨爆。

![SQL × LLM 融合内核：语义优化、四池隔离与 KV 前缀协同架构](/images/diagrams/ai-sql-llm-fusion-four-pools.svg)

### 4.1 单一 Arrow 零拷贝数据面 + 四类隔离执行池

现代融合执行内核（例如 Daft Swordfish 以及 Ray Data 的演进方向）给出的思路很清晰：数据面高度统一，算力面彼此隔离。

在数据面上，所有算子之间只传递统一的 Apache Arrow `RecordBatch` 加上惰性 `BlobRef` 句柄，跨进程走 POSIX 共享内存 Arrow IPC 零拷贝，不再反复序列化。到了物理调度层，则把不同算子路由到四个互不干扰的执行池里：

| 物理执行池 | 承载的典型物理算子 | 核心并发与内存机制 |
| --- | --- | --- |
| **Async Object-IO Pool** | 惰性 `BlobRef` 拉取、Range Coalescing、Checkpoint 落盘 | 事件循环驱动高并发异步 HTTP，支持断线 Range 自动续传 |
| **Native CPU SIMD Pool** | 列存扫描、SIMD 正则脱敏、MinHash 签名、`PrefixReorder`、RRF | 彻底绕开 Python GIL，用 Rust/C++ 向量化批处理吃满内存带宽 |
| **GPU Dense Compute Pool** | 本地 Embedding、Balanced KMeans、簇内 FP16 GEMM (`E·E^T`) | 批组装满载显存算力，与有状态 KV-Cache 推理池物理隔离防显存碎片 |
| **LLM Continuous-Batching Pool** | `AI_FILTER` / `AI_EXTRACT` / `AI_AGG` / 灰区裁判 | 常驻 vLLM / SGLang 连续批处理，输出端强制挂载 **Guided Decoding（JSON Schema / CFG 状态机）**，确保非结构化文本 100% 合法落回强类型 Arrow `STRUCT`/`ARRAY` 列 |

第四个池子里的 Guided Decoding（受限解码）很关键。模型每生成一个 Token，状态机都会实时挡掉不合 JSON Schema 的候选字符，让输出 100% 合法落回强类型的 Arrow `STRUCT` 或 `ARRAY` 列。这就省掉了下游脆弱的正则兜底。

### 4.2 打破无状态 HTTP 黑洞：查询调度器与推理路由器的双向协同

四类池子分开了，但眼下绝大多数“SQL 调大模型”的实现，在查询引擎和 vLLM/SGLang 之间还隔着一层无状态的 HTTP 客户端——SQL 引擎盲目按批发请求，推理集群盲目轮询调度。要让前面优化器辛辛苦苦算出来的 `PrefixLocality` 真正变现，执行层必须在两个方向打通协同协议：

- **下行靠前缀感知粘性路由**：`AsyncLLMOperator` 不再轮询乱发微批，而是把优化器算出的前缀哈希随请求透传给推理路由层（如 SGLang Router、Mooncake 或 LMCache）。这样一来，共享同一长文档上下文的 SQL 行就能精准落到已经热缓存该 KV Block 的 GPU 节点上。
- **上行靠拥塞反馈与按字节计费的有界背压**：`AsyncLLMOperator` 采用非阻塞微批挂起，持续监听推理池的首 Token 延迟（TTFT）、KV-Cache 水位和排队深度，用类似 TCP 的加性增、乘性减（AIMD）算法动态调节在途并发度。与此同时，相邻算子之间的有界通道一律按字节配额（而非行数）计费——一旦上游 PDF 解码出现 10×–20× 内存膨胀，或者下游推理变慢，背压就逐跳反压，直到暂停对象存储拉取，把多模态 OOM 从源头堵住。

### 4.3 代价感知容错：让昂贵 GPU 作业免疫 Spot 抢占

执行流水跑顺之后，还得解决抢占式节点半路掉线的问题。传统分布式 SQL 引擎习惯用血缘重算（Lineage Recomputation）兜底：某个 Worker 挂了，顺着 DAG 血缘重跑上游分区就行。这套机制在 CPU 批处理里几乎不要钱，可一旦上游算子是跑了好几个小时的百万行 LLM 推理，节点被回收一次，几百美元的 Token 账单就打了水漂。

因此，融合执行器的容错本身也得是代价感知的。对单行 Cost 低于阈值的 CPU 算子，继续沿用轻量血缘重算。对超过代价阈值的 LLM/GPU 算子，引擎在物理层自动挂上 Row-Key 级幂等 Checkpoint Barrier（类似 Daft `daft-checkpoint`），把算完的主键结果异步落到对象存储。等便宜的 Spot GPU 节点被回收重启，底层拿输入流和已落盘主键自动做一次 `Anti-Join`，直接跳过算过的行，上层 SQL 对此完全无感。

---

## 五、第四块拼图：跑完之后怎么用？把离线清洗与在线检索缝回同一张表

如果故事只讲到“单次离线清洗跑通”，生产环境很快还会冒出最后两道顽疾。第一，每周新增几万份合同时，难道要把千万级存量全量重跑一遍？第二，把结果导进外部向量库之后，要是业务主表删掉一份涉密合同、或者收回了某个租户的行级权限，外部向量库只要同步慢半拍，RAG 检索就会立刻吐出越权的“幽灵数据”。

要把这两道裂痕补上，存储层需要完成最后一步收口：

- **一表多索引与事务一致性**：基于 Iceberg v3、Paimon Blob 或 Lance 这类多模态开放表格式，把结构化标量列、大对象 `BlobRef`、全文倒排（BM25）、高维向量索引（IVF/HNSW/DiskANN，直接复用前面 `SemanticPartition` 产出的聚类质心），以及血缘审计列（`raw_uri, pii_audit, cluster_id, survivor_id, model_ver`）全部收进同一套表快照事务与行级权限（RLS）边界。权限撤回和数据删除在混合检索里就能原子生效。
- **管线即增量物化视图（Dynamic Table / IVM）**：整条 SQL × LLM 管线不再是每周全量重跑的离线脚本，而是声明在原始多模态表上的持续增量视图。上游对象桶新增或删改文件时，只有 CDC 增量行穿过同一棵优化后的物理执行树，增量完成解析、脱敏、去重入簇、模型抽取和向量索引更新。

上面一共拼出了四块组件：类型与惰性扫描、正交代数与语义 CBO、异构执行与推理协同，以及统一表格式与增量闭环。拿它们对照 2025–2026 年工业界最主流的五类落地栈，各家补齐了哪几块、又在哪些地方留了取舍，一眼就能看明白：

| 落地栈 / 代表系统 | 类型与惰性扫描 | 正交代数与语义 CBO | 异构执行与推理协同 | 统一索引与增量闭环 | 最佳定位 |
| --- | --- | --- | --- | --- | --- |
| **Google BigQuery** | `Object Table` + 一等 `ObjectRef` | `ML.CREATE_MODEL(KMEANS)` + `VECTOR_SEARCH` / `AI.SEARCH` + `AI.IF` / `AI.GENERATE`（最接近全 Serverless SQL） | Dremel + Vertex AI 联邦推理；重型图/自定义解码回退 `bigframes` / Dataflow | 内置 ScaNN 向量索引 + 混合检索 | 强 Serverless SQL 一体化分析与轻中度多模态管线 |
| **Snowflake Cortex AISQL** | Stage + 原生 `FILE` 类型 | 语义代数最接近学术界 LOTUS（`AI_PARSE_DOCUMENT`、`AI_FILTER`、`AI_JOIN`、`AI_AGG`） | 托管 Cortex 推理；超重型聚类/定制模型退入 **SPCS** 托管 GPU 容器 | **Cortex Search**（BM25+向量）+ Dynamic Table 自动增量同步 | 强安全治理的企业知识库 ETL 与 BI × AI 融合 |
| **Databricks Mosaic AI** | Unity Catalog Volumes + Delta `VARIANT` / Binary | `ai_parse_document` / `ai_mask` / `ai_query` + Spark MLlib / GraphFrames | **Spark + Photon + Ray on Spark**，天然扛住 PB 级图 WCC 与 GPU 集群聚类 | Mosaic AI Vector Search + Lakeflow Delta Sync 增量维护 | 开放湖仓 + 超大规模自定义分布式算法与批处理 |
| **开放湖仓 AI-Native 栈**（Lance/Iceberg + Daft on Ray + vLLM/SGLang） | Lance Blob v2 / Iceberg + 零拷贝 Arrow | DataFrame / SQL 原语 + 原生多模态算子，正快速引入前缀重排与级联优化 | **四池解耦最彻底**：Rust 原生 SIMD + 有界流式背压 + 独立 vLLM 池 + Key 级 Checkpoint | Lance 一体化标量/Blob/IVF-PQ/BM25，离线批吞吐性价比最高 | 基模预训练/后训练 PB 级语料清洗与重度多模态加工 |
| **实时混合检索服务栈**（Hologres / StarRocks / Doris / PG） | 行列混存或列存 + 标量/向量共存 | 专精高并发 `IndexANNJoin`（Pre/Iterative-filter）+ BM25 RRF + 在线轻量拦截 | 低延迟 MPP/协程引擎 + 外联推理网关 | Dynamic Table 实时增量索引 + 完整 RLS 权限 | 千并发亚秒级 RAG 在线召回与 Agent 长期记忆服务层 |

---

## 六、回到架构原点：落地边界与未来演进

顺着开篇那个问题一路推演下来，SQL × LLM 融合引擎并不神秘。真正落到工程团队里，有五条边界值得守住：

1. **只沉淀正交原语，不把业务工序写死进内核**：业务需求一直在变，内核只守住 `BlobRef` 扫描、四类正交代数算子、多目标语义 CBO、四池异步执行器和统一开放表格式这几个稳定扩展点。
2. **用字节背压与簇容量上限锁住两条 OOM 红线**：多模态链路最容易爆内存的永远是两处——文档/视频解码的 20× 内存膨胀，以及 `SimilarityJoin` 的局部 \(O(m^2)\) 展开。前者靠全链路按字节计费的有界背压兜住，后者靠 `SemanticPartition` 均衡切分加 GPU 分块 GEMM 化解。
3. **靠代理级联、前缀重排与 Key 级 Checkpoint 管住 GPU 账单**：三项叠在一起，视具体负载的代理过滤比和 KV-Cache 前缀命中率而定，往往能大幅压低千万级文档的 LLM 批处理推理成本，也让团队敢放心上廉价 Spot GPU。
4. **语义阈值靠评测集闭环，不靠拍脑袋**：不管是去重相似度阈值、聚类簇数还是代理级联的灰区边界，都该绑定固定的 Golden Eval Set 或下游指标自动校准，并把血缘审计列随主表一起落盘。
5. **逻辑声明统一，物理执行允许专精分工**：PB 级离线多模态语料清洗与毫秒级高并发在线 RAG 在物理架构上短期内仍会各走专精路线，但它们正借由 Apache Arrow 内存格式与 Iceberg / Paimon / Lance 开放表格式在逻辑层走向合流。

往后看两到三年，SQL 引擎与大模型融合的主线已经相当清楚。第一，开发者会从今天还需手动填模型名和级联阈值，逐步过渡到只需声明“精度目标 + 预算上限”的多目标帕累托语义 CBO。第二，查询优化器的 `PrefixLocality` 物理属性与分布式 KV-Cache 路由层（Mooncake / LMCache / SGLang Router）之间，会出现更紧密的跨层协同协议。第三，在线自蒸馏闭环也有望走向实用。当某个 LLM 算子的输入输出模式高度稳定时，系统自动把它编译成确定性规则或轻量小模型，只在数据分布漂移时唤起旗舰大模型兜底。到那时，大模型才算真正长成了关系引擎里的一等基础原语。

---

> 延伸阅读与参考基线
> - 站内关联阅读：本篇聚焦 SQL × LLM 融合内核的代数抽象、语义优化与四池执行机制；若想对比各大云数仓 AI Functions 的产品生态与离线批推理选型，可看[《AI Functions 与大模型离线数据管线演进》]({{< relref "2026-11-20-ai-functions-and-llm-data-pipelines.md" >}})；若想追溯 SQL 与 Python 生态（Snowpark、Spark Connect、MaxFrame、Daft）的十年融合脉络，可看[《SQL 与 Python 生态的十年博弈》]({{< relref "2026-11-22-sql-and-python-ecosystem-convergence-in-ai-era.md" >}})。
> - 语义优化与谓词排序论文：第 3 节正文内链对应 Hellerstein & Stonebraker（SIGMOD 1993）、Palimpzest（CIDR 2025）、LOTUS（arXiv:2407.11418）、DocETL（arXiv:2410.12189）及 Optimizing LLM Queries in Relational Workloads（arXiv:2403.05821）。
> - 工业界云数仓与 AI-Native 栈公开文档（2025–2026）：Google Cloud BigQuery（`Object Table`/`ObjectRef`、BQML、`VECTOR_SEARCH`/`AI.SEARCH`、`AI.IF`/`AI.GENERATE`）；Snowflake Cortex AISQL（`FILE`、`AI_PARSE_DOCUMENT`、`AI_FILTER`/`AI_JOIN`/`AI_AGG`、Cortex Search、SPCS）；Databricks Mosaic AI（Unity Catalog Volumes、`ai_parse_document`/`ai_mask`/`ai_query`、Photon、Ray on Spark、Mosaic AI Vector Search）；Daft + Lance / Iceberg v3 / Paimon Blob 与 vLLM / SGLang / Mooncake 公开架构文档。
> - 多模态去重与向量聚类实证：Meta AI *SemDeDup* & *D4* · Hugging Face *FineWeb / FineWeb-2* 技术报告 · NVIDIA NeMo Curator & RAPIDS cuML / FAISS GPU 官方文档。
