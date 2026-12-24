---
title: "SQL 与 Python 生态的十年博弈：从 Pandas + Spark 到 AI/LLM 时代的云数仓融合演进"
slug: "sql-and-python-ecosystem-convergence-in-ai-era"
date: 2026-11-22T09:20:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - 数据库
  - AI Infra
tags:
  - SQL
  - Python
  - Pandas
  - Apache Spark
  - MaxFrame
  - Snowflake
  - Databricks
  - BigQuery
  - Ray Data
  - Daft
  - LLM
description: "从 SQL 与 Python 生态的底层基因差异切入，回溯 Pandas + Spark 时代的结构性痛点，剖析 AI/LLM 崛起如何倒逼 SQL 引擎全面兼容 Python 生态，并结合公开资料横评 Snowflake、Databricks、BigQuery、MaxCompute MaxFrame 与开源 Ray Data/Daft 的架构原理与演进路线。"
draft: false
toc: true
---

把一段在笔记本上跑得顺手的 Pandas 脚本搬到 5 亿行的分布式数仓表上，常常会在两行再普通不过的代码上卡住。

第一行是 `df1["a"] = df2["b"]`。在单机内存里，这不过是两个定长数组按行下标 `0, 1, 2, ...` 一对一拷贝，耗时不到 1 毫秒。可放进分布式计算引擎之后，两张表的行散落在几十个无序分区里，本来就没有天然的“第几行”。为了还原 Pandas 隐含的行顺序，引擎只能先给全表编出全局序号，再触发一次全表 Outer Join Shuffle，耗时直接拉高上百倍。

第二行是写一个 Python UDF，从对象存储里读一份 5 MB 的合同 PDF 或高清图片，解码后再喂给模型。压缩文件在内存里展开成原始张量时，体积会膨胀到 100 MB 左右。这些数据先要在 JVM 与 Python 进程之间反复拷贝和序列化，很快就把 Executor 内存吃满触发 OOM，下游昂贵的 GPU 却只能一直在空等。

这两次撞墙，折射出数据基础设施长达十年的结构性分裂。一边是以 SQL 为核心的数仓与湖仓世界，握着 PB 级分布式存储、基于代价的查询优化器（CBO）与企业级权限治理。另一边是以 Python 为核心的科学计算与 AI 世界，长出了 Pandas、NumPy、PyTorch、Hugging Face 与 vLLM 整套工具链。过去十年，业界靠“SQL 管数仓，Pandas + Spark 管算法”的拼装方式勉强维持着平衡。到了大模型（LLM）与多模态数据普及的今天，现代 AI 生态几乎 100% 生长在 Python 之上，高价值的企业数据却依然沉淀在云数仓和对象存储里。怎么从内核层把这两套体系打通，已经不再是“写代码顺不顺手”的体验问题，而是决定计算引擎去留的核心命题。

---

## 一、第一性原理：SQL 与 Python 生态各自的基因红利与天花板

要看清两者为什么必须融合、又为什么迟迟融不到一起，得先拨开语法表象，看看它们在数据模型、执行范式和生态引力上的底层差异：

| 对比维度 | SQL 生态（关系代数引擎） | Python 生态（Pandas / 科学计算 / AI） |
| :--- | :--- | :--- |
| **底层数据模型** | **无序多重集（Unordered Multiset）**，强 Schema 约束，天然适合任意切片并行与重排 | **带行序索引的表格（Ordered Index）、高维张量（Tensor）与任意内存对象**，强依赖位置顺序 |
| **执行与优化范式** | **声明式（Declarative）**：只写“要什么”，由 **CBO 代价优化器** 决定谓词下推、Join 重排与向量化 C++ SIMD 执行 | **命令式（Imperative / Eager）**：逐行/逐语句即时执行，表达力极强，但缺乏全局查询优化，受单机内存与 GIL 制约 |
| **核心能力优势** | PB 级表扫描与 Shuffle、ACID 事务与时间旅行、行/列级安全治理（RBAC/RLS）、极低单查询 TCO | 迭代算法、矩阵运算、复杂文本/正则清洗、图像/视频解码、深度学习训练与 LLM 推理生态 |
| **物理天花板** | 难以表达复杂循环状态、非结构化二进制解析、第三方 C/AI 库调用与模型前向推理 | 单机 `to_pandas()` 极易 OOM，跨机并行、容错溢写与企业级权限血缘治理薄弱 |

对比完这四行就能发现，谁也没办法单方面消灭谁。拿纯 SQL 硬写复杂的特征迭代、PDF 版面解析或视觉模型推理，不仅写起来非常别扭，关系代数本身也缺少表达张量和模型状态的原语。反过来，想把 5 亿行数仓表拉进单机 Python 跑 `pandas`，内存很快就会被撑爆。即便把数据导到外部自建的 Python 集群算完再写回，跨网搬运的带宽开销、双份存储成本，以及脱离数仓权限体系带来的合规风险，都会让生产架构越来越难维护。

---

## 二、第一代破局尝试的遗产与瓶颈：从 Pandas + Spark 说起

为了打通这两座孤岛，过去十年业界最主流的工程方案就是 Pandas 加上 Apache Spark。团队习惯先在本地用 Pandas 探索抽样数据，上生产后再改写成 PySpark。早期由 Databricks 发起、后来并入 Spark 核心的 Koalas（即 Pandas API on Spark），也是为了帮大家顺着这条路迁到分布式集群上。

Spark 确实完成了第一代历史使命。它用 Catalyst 优化器统一了 Spark SQL 与 DataFrame，又借助列式内存标准 Apache Arrow 推出向量化 Pandas UDF，明显压低了逐行调用的开销。近两年社区还推出基于 gRPC 的 Spark Connect 架构，把客户端 Notebook/IDE 与服务端 Driver 解耦开。Databricks 则在商业版里引入了 C++ 向量化引擎 Photon，大幅压低了关系算子的 CPU 耗时。

不过，把“Pandas + 传统 Spark”放到真实的企业数仓与 AI 生产环境里，四道结构性裂缝会越来越刺眼：

1. **JVM 与 Python 的跨进程“翻译税”**：Spark 内核运行在 JVM 里，逻辑一旦掉进 Python UDF，数据就得在 JVM 堆内存与 Python 进程之间反复序列化和反序列化。哪怕换上基于内存布局共享的 Arrow IPC，进程切换与拷贝开销依然存在；更麻烦的是，Python 函数对 Catalyst 优化器来说是黑盒，谓词推不下去，内存水位也很难预测。
2. **数据搬出数仓的“双栈税”**：对核心资产已经沉淀在云数仓（Snowflake、BigQuery、MaxCompute 等）里的企业来说，为了跑 Python 单独拉起一套 Spark 集群，意味着每天要把 TB 级数据抽出去算完再倒回来。与此同时，团队还得长期维护两套权限、两套网络 VPC 和两套运维体系。
3. **语义阻抗失配（Ordering Overhead）**：Pandas 习惯默认数据自带行号，像按位置切片 `iloc`、按行对齐和前向填充 `ffill` 都依赖这个前提，而分布式 Spark 的分区天然无序。Pandas API on Spark 为了模拟行序，往往不得不触发全局排序或附带隐藏序列列，稍不留神性能就会掉一个数量级。
4. **传统批处理假设在多模态与 GPU 时代失效**：传统 Spark 是为“每行大小差不多、纯 CPU 算力同构”的表格 ETL 设计的。一旦碰上图片或视频解码，一个 5 MB 的压缩文件解成原始 Tensor 会膨胀到 100 MB；如果再叠加“CPU 解码 + GPU 推理”的异构混排，就很容易把 Executor 内存打爆，或者让昂贵的 GPU 长时间空等。

---

## 三、AI/LLM 崛起如何改写规则：为什么 `SQL → Python` 兼容成了生死线？

在 2023 年之前，不少传统云数仓还能稳坐钓鱼台：企业 80% 的预算花在 BI 报表和 SQL ETL 上，Python 只是 20% 数据科学家的边缘需求。大模型与多模态 AI 普及之后，这笔账的重心很快反了过来。

首先是非结构化与多模态数据走到了台前。企业里最有增量价值的数据不再只是交易流水表，还有对象存储里越积越多的合同 PDF、客服录音、商品图片、监控视频与代码仓库。拆解这些文件离不开 Python 生态里成熟的解析与编解码库，例如 PyMuPDF、OpenCV、FFmpeg、Whisper 和 BPE Tokenizer。指望原生 SQL 的字符串函数去解视频帧或切分文档并不现实。

其次，模型本身走进了数据清洗管线的内部（Model-in-the-Loop）。从千万级语料的 Embedding 向量化、语义去重和结构化 JSON 抽取，到 Agent RAG 知识库构建与 RLVR 后训练轨迹筛选，推理模型已经成了数据管线里的常规算子。而模型加载、Prompt 编排与推理引擎（PyTorch、vLLM、Transformers）全部原生扎根在 Python 生态里。

两股力量叠在一起，“计算下推到数据身边（Code to Data）”就成了硬需求。数据体量已经大到搬不动，合规要求也严到不准随意导出，但业务逻辑又绕不开 Python 和 AI 模型。于是所有云数仓和湖仓引擎都面对同一道必答题：怎么让开发者在留在数仓统一存储、安全治理和 SQL 优化体系里的同时，顺畅运行分布式 Python 与 GPU/AI 负载？

---

## 四、工业界与开源界的三条融合路线横评

沿着这道必答题，闭源云数仓与开源社区长出了三条思路很不一样的技术路线，各自在“SQL 性能”与“Python 自由度”之间做了取舍。

![SQL 与 Python 融合的三条架构路线与算子边界](/images/diagrams/ai-sql-python-convergence-boundaries.svg)

### 4.1 路线 A：纯“Python-to-SQL 编译器”路线（Snowpark pandas & BigQuery `bigframes`）

这条路线的思路很直接：只要能把 Python/Pandas 代码尽量翻译成原生 SQL，就能几乎零成本地继承云数仓全部的查询优化与安全治理能力。

Snowflake 收购了开源分布式 Pandas 框架 Modin 背后的 Ponder 公司，顺势推出 Snowpark pandas（`import snowflake.snowpark.modin.plugin`）。为了在无序的 SQL 上模拟有序的 Pandas，它在逻辑编译层给每张表挂了一列隐藏的行位置列（Row Position Column）与索引映射。用户写下的 `sort_values`、`iloc`、列切片和 `groupby` 会先被 Modin 收进延迟编译树，再翻译成带 `ROW_NUMBER()` 窗口函数或临时定位表的原生 Snowflake SQL。这些 SQL 直接交由 Virtual Warehouse 的 C++ 向量化引擎执行，数据全程不出库。只有遇到自定义 `apply` 或重度第三方 C/GPU 依赖时，才回退到沙箱化的 Python UDF/UDTF。更重的容器与 GPU 负载，则交由托管的 Snowpark Container Services（SPCS）承接。

Google 开源的 BigQuery DataFrames（`bigframes`）走了相似的编译路径。`bigframes.pandas` 会在客户端构建一棵带显式排序语义（Ordering Mode）的表达式树，允许用户按需选择 `strict` 严格保序，或者切换成 `partial` 放宽行序，以此换取更大的 SQL 优化空间。真正求值时，表达式树被下推为优化后的 BigQuery SQL，交给 Serverless Dremel 执行；`bigframes.ml` 则负责转译为 BQML。到了 2.0+ 版本，`bigframes` 还通过 Object Tables 和远程函数联动 Vertex AI（Gemini），把非结构化推理外包给托管模型服务。

沿着路线 A 走，常规过滤、表连接、分组聚合和轻量特征加工都能跑得很快，而且几乎零运维。但它的短板同样明显：一旦脚本频繁触发 `strict` 严格行序对齐、复杂循环状态或重度第三方 C 扩展，生成的 SQL 很容易膨胀出多层嵌套窗口排序。如果改走沙箱 UDF 兜底，又会撞上序列化、内存上限和外部依赖的限制。

### 4.2 路线 B：关系下推 + 原生分布式 Python / 双引擎路线（Databricks & MaxCompute MaxFrame）

为了不被纯 SQL 翻译器锁死表达力，另一阵营选择把 SQL 向量化引擎和分布式 Python 执行引擎放进同一套平台底座里协同调度。这条路线有两个代表样本：一边是 Databricks 围绕 Spark 演进出的 Pandas、Ray on Spark 与 Spark Connect 组合，另一边则是阿里云 MaxCompute MaxFrame。

#### 1. Spark + Pandas 实现原理：`InternalFrame`、分布式索引与 Arrow 向量化桥

在 `pyspark.pandas`（原 Koalas）里，用户的 Pandas DataFrame 并不直接对应一张裸 Spark DataFrame。它靠三层机制弥合“有序可变 Pandas”与“无序不可变 Spark”之间的落差。

第一层是元数据桥与隐藏序列表。每个 `pyspark.pandas.DataFrame` 内部都包着一个不可变的 `InternalFrame` 对象。它在底层 Spark DataFrame（`_sdf`）之上维护多级列标签与物理列名的映射，以及显式索引列（如 `__index_level_0__`）。同时它还挂着一列隐藏的系统顺序键 `__natural_order__`，用来在分布式分区间维持确定的行序。

围绕这列顺序键怎么生成，Spark 提供了三种默认索引策略，选错很容易直接把作业拖垮：

- `sequence`：通过无分区的全局窗口函数生成严格连续递增的行号，会把全表数据强制拉进 1 个分区，大表直接 OOM；
- `distributed-sequence`（常用折中）：采用两阶段扫描，先统计每个分区的行数并做前缀和算出全局起始偏移，再在各分区并行累加。它能保证全局连续递增，但要多付一次 Job/Shuffle 的代价；
- `distributed`（底层调用 `monotonically_increasing_id`）：高 33 位存分区号、低 31 位存行号，零 Shuffle、速度最快，只是 ID 之间会留下空洞，不再连续。

第二层需要注意的，正是开篇提到的跨表赋值陷阱。在单机 Pandas 里，`df1["a"] = df2["b"]` 只是内存数组按行下标对齐。可放到分布式 Spark 中，两张表的分区完全不同。开启 `compute.ops_on_diff_frames` 之后，底层必须拿内部序列索引做一次隐式 Outer Join Shuffle。很多 Pandas 脚本迁上 Spark 后性能大幅下滑，根源就在这里。

第三层则负责加速 Python 代码执行，也就是基于 Apache Arrow 的向量化桥接（Pandas UDF / `mapInPandas`）。早期 PySpark UDF 是把 JVM 对象逐行 Pickle 序列化，再走本地 Socket 塞给 Python Worker，序列化本身常常吃掉 70% 以上的耗时。现代实现改为在 JVM 侧按批次（如 `maxRecordsPerBatch=10000`）打成 Apache Arrow 列式 RecordBatch，流式传给 `python3` Worker。到达 Python 端后，几乎零拷贝就能还原成原生 `pd.Series` 或 `pd.DataFrame`，吃满 NumPy/SIMD 算力后再按 Arrow 批次流回 JVM。

#### 2. Ray on Spark 原理：在 BSP 批处理引擎上“寄生”有状态 Actor 集群

即便补上了 Photon 和 Arrow Pandas UDF，纯 Spark 面对深度学习训练、超参搜索和大模型批量推理时，还是会撞上批处理架构本身的天花板。Spark 属于典型的整体同步并行（BSP，Bulk Synchronous Parallel）引擎：任务无状态，每个阶段结束都要在屏障处对齐。它既不支持 Executor 之间的点对点低延迟通信，也没法跨多个小批次把几十 GB 的 GPU 模型权重常驻在进程里。

Databricks 与 Ray 社区联合推出的 `ray.util.spark`（`setup_ray_cluster`）采用了一种很巧的“集群寄生”思路，让用户在现有 Spark 集群里免部署、免迁数据直接拉起 Ray：

1. **Head Node 寄宿在 Spark Driver，Worker 映射为长期 Spark Task**：调用 `setup_ray_cluster(num_worker_nodes=...)` 时，Ray Head 节点（包含 GCS 全局元数据服务与 Raylet 调度器）直接起在 Spark Driver 进程旁。随后框架向 Spark 调度器提交长期运行的 Spark Job，每个 Task 占住指定的 CPU/GPU 槽位（`spark.task.resource.gpu.amount`），在对应 Executor 宿主机上拉起 Ray Worker 守护进程（`raylet`）并注册回 Head Node。
2. **刻意避开 Barrier Execution Mode**：早期 Horovod 这类框架习惯用 Spark Barrier Mode，强制所有节点同时就位、一起进退。但 `ray.util.spark` 默认转向了标准 Spark Task，背后的考量非常务实：Barrier Mode 下只要 1 个 Executor 挂掉，Spark 就会连坐取消全部协同任务，整套 Ray 集群跟着团灭；在多租户共享集群上，还经常因为一时凑不齐全部空槽而死锁。换成标准 Task 后，Ray Worker 可以随着空闲资源增量上线、单点故障局部重试，也支持按 `min_worker_nodes` 与 `max_worker_nodes` 动态扩缩容。
3. **Spark 与 Ray 之间的数据衔接**：Spark 用 SQL/Photon 做完海量数据过滤、Join 和列裁剪后，结果不经过 Driver 单点，而是经共享云存储（Parquet/Delta）或 Apache Arrow 内存分区并行写入 Ray Data 的分布式对象存储（Plasma），再交给下游有状态的 PyTorch DDP 或 vLLM GPU Actor 集群消费。

#### 3. 为何以及如何演化迁移到 Spark Connect（从 Py4J 到 gRPC + Protobuf）

Pandas UDF 和 Ray on Spark 补的是算子与 AI 扩展。到了 Spark 3.4+ 和 4.0，社区引入 Spark Connect，目标则是治好经典 PySpark 留了十年的紧耦合毛病。

过去写经典 PySpark，必须在客户端本地拉起一个完整的 JVM Driver，Python 进程再靠 Py4J 经本地 Socket 细粒度反射操控 Java 对象。放到云原生时代，这套架构暴露出三个越来越难忍的问题。首先是客户端太重、版本咬得太死：哪怕只是在本地 VS Code 或轻量微服务里写两行查询，也得配齐全套 JDK 和严格匹配版本的 Spark 二进制包。其次是稳定性风险：用户 Python 进程和 Spark Driver 挤在同一台宿主机上。谁误调一次 `toPandas()`，或者第三方 C 扩展崩溃、依赖冲突，就可能顺手把共享 Driver 打死，连累全组作业。最后是安全边界兜不住：经典 PySpark 允许通过 `sc._jvm` 反射访问任意 JVM 内部类，也能走底层 `RDD` 接口绕过表级治理。这让 Databricks 在共享集群上很难落稳 Unity Catalog 的行/列级安全隔离（Shared Access Mode）。

Spark Connect 的做法干脆得多：把客户端的 JVM 和 Py4J 整个拿掉。纯 Python 瘦客户端体积只有数 MB，不再自带 JVM。它把 DataFrame、SQL 和 Pandas-on-Spark 操作编成语言无关的 Unresolved Logical Plan，再用 Protocol Buffers（Protobuf）序列化。计划经 gRPC 发给远端受控的 Spark Connect Server。服务端统一走完 Unity Catalog 权限校验、Catalyst 优化与 Photon 执行，再把结果打包成 Apache Arrow RecordBatch 流式传回客户端。

迁到 Spark Connect 时，代码上得主动“做减法”：拿掉面向物理分区的底层 `RDD` API（比如 `sc.parallelize`、`df.rdd`）以及 `sc._jvm` 反射后门。业务代码统一收敛到声明式 DataFrame、SQL、Pandas API on Spark 与 Typed Arrow UDF 界面上。正是这次架构瘦身，让 Databricks 跑通了 Serverless Spark、两端独立热升级，以及 Python / Go / Rust 多语言无 JVM 接入。在云原生体验上，它也由此追平了 Snowflake Snowpark 和 MaxCompute MaxFrame。

#### 4. 阿里云 MaxCompute MaxFrame（公开文档视角下的双引擎设计）

另一条值得对照看的样本，是阿里云 MaxCompute MaxFrame（开源客户端 `alibabacloud-odps-maxframe-client`）。它从早期 PyODPS 与开源分布式框架 Mars 演进而来，定位是原生 Serverless Python 引擎。从公开文档看，它的设计紧扣三个要点：

1. **客户端薄层与延迟计算图（Lazy DAG）**：本地写的依然是高度兼容 Pandas 的代码（例如 `import maxframe.dataframe as md`、`md.read_odps_table(...)`），但这些语句只拼接逻辑 DAG，直到调用 `.execute()` 才发给 MaxCompute 服务端编译和弹性调度，数据全程留在数仓或授权 OSS 里。
2. **`MCSQL` 关系下推与 `DPE` 分布式 Python 双引擎路由**：借助类似 `options.dag.settings = {"engine_order": ["DPE", "MCSQL"]}` 的机制，同一张 DAG 既能把过滤、投影、聚合下推给原生 MCSQL，吃满列存裁剪与数仓优化；也能把科学计算、自定义镜像、文件挂载和 GPU 推理交给 DPE（Distributed Python Engine）执行，不必在“纯 SQL 翻译器”和“外部自建集群”之间二选一。
3. **面向分布式与倾斜的批处理原语（`apply_chunk` 与弹性内存）**：为了避开低效的逐行 `df.apply`，MaxFrame 主推 `df.mf.apply_chunk(func, batch_rows=10000)`，按标准 Pandas DataFrame 批次喂给 Worker。针对资源配置与长尾倾斜，可以通过 `@with_running_options(engine="dpe", cpu=2, memory=16, memory_limit="32")` 精细指定算子规格，并在遇倾斜 OOM 时自动触发弹性内存扩容重试，再结合数仓统一的 CU（CPU）/ GU（GPU）配额，在单条作业里把 CPU 清洗和 GPU 推理串起来。

### 4.3 路线 C：开源独立引擎的代际更替（Dask / Modin / Mars → Ray Data & Daft）

把视线从云数仓移向开源社区，也能看到一条从“分布式 Pandas”走向“AI-Native 多模态引擎”的清晰转向。

第一代开源方案（Dask、Modin、Mars / Xorbits、Ibis）的目标，主要是把单机 Pandas/NumPy 扩到多核或多机集群。其中 Ibis 专注跨引擎 SQL 下推，定位很像开源版的 Snowpark 或 `bigframes`。但面对非结构化二进制解码和异构 GPU 推理流水线时，这批框架普遍缺少原生多模态类型系统，也缺少背压（Backpressure，即下游算不过来时实时通知上游放慢拉取和解码的流量控制机制）。

新一代 AI-Native 引擎（Ray Data 与 Daft）正是冲着开放湖仓（S3 / OSS + Parquet / Lance）上的大模型预训练清洗与多模态批推理来的。Ray Data 靠常驻 Actor 池，把 CPU 解码和 GPU 推理重叠成高吞吐流水线。Daft 则把关系代数优化器下沉到 Rust 原生内核，把图片、视频、URL 和张量做成 Arrow 的一等类型。在执行层，Daft 用 Swordfish 本地流式背压引擎配合 Flotilla 分布式调度器，按内存水位压住上游的拉取和解码速率。这就直接堵死了开篇提到的“5 MB 压缩文件解码膨胀到 100 MB 触发 OOM”顽疾。关于 Ray、Ray Data 与 Daft 的底层源码对比，可以继续看[《从 Ray 到 Daft：AI 多模态数据引擎的架构演进与技术横评》]({{< relref "2026-11-20-ray-to-daft-multimodal-engine-evolution.md" >}})。

### 4.4 业界主流融合方案全景对比

| 维度 | Databricks (Spark Connect + Photon) | Snowflake Snowpark pandas | BigQuery DataFrames (`bigframes`) | MaxCompute MaxFrame | 开源 Ray Data / Daft |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **核心融合路线** | 分布式通用引擎 + 瘦客户端 + Photon | **纯 SQL 编译下推**（Modin → SQL）+ UDF/SPCS | **纯 SQL 编译下推**（转译 Dremel SQL） | **双引擎协同**（`MCSQL` 下推 + `DPE` 分布式 Python） | 独立开源 AI-Native 分布式执行引擎 |
| **SQL vs Python 边界处理** | Catalyst 管 SQL，Arrow Pandas UDF / Ray 管 Python | 尽量全翻 SQL；重 Python 切 SPCS 容器 | 尽量全翻 SQL；重 AI 联邦调 Vertex AI | 同一 DAG 内按算子自动/显式路由 `MCSQL` 与 `DPE` | 关系查询+原生 Python/Rust 多模态算子一体化流水 |
| **资源与部署形态** | 托管 Spark / Serverless SQL + GPU 集群 | Virtual Warehouse（CPU）+ SPCS（GPU） | 全托管 Serverless（CPU）+ Vertex AI（GPU/TPU） | 数仓原生 Serverless，统一纳管 **CU / GU** 配额 | 依托 K8s / Ray 集群自运维或托管运行 |
| **数据治理与搬运税** | 开放湖仓（Delta / Unity Catalog） | 数据零出库，继承强权限治理 | 数据零出库，继承 IAM 与血缘 | 数据不出 MaxCompute / OSS，原生继承治理 | 直接流式直读对象存储（Parquet / Lance / Iceberg） |
| **最适合的场景** | 开放湖仓上的重度混合 ETL 与 ML 全栈 | Snowflake 存量数据零运维扩展 Pandas | GCP 生态表分析、BQML 与 Gemini 富化 | MaxCompute 存量数仓上的 Python ETL 与离线 LLM/多模态推理 | 跨云湖仓超大规模多模态解码、预训练清洗与极限 GPU 批推理 |

---

## 五、AI/LLM 场景下的三大演进趋势：从“兼容语法”走向“重构算子”

站在 2026 年回头看，SQL 引擎兼容 Python 早就过了“比谁多实现了 50 个 Pandas API”的初级阶段。在 LLM 与多模态负载的推动下，上面这几套平台正在往三个共同方向收束。

### 5.1 离线批量 LLM 推理收口为声明式 AI Functions（Data-in, Results-out）

企业落地大模型，除了在线对话，还有一个体量很大的刚需是离线批量推理：比如给数千万条工单做归因分类、从百万份合同里抽 JSON 条款，或者给全库知识文档生成 Embedding。

过去做这件事，流程非常繁琐：先把数仓表导出，再自己拉起 vLLM 集群写 Python 并发脚本，接着手动处理限流、重试和断点续跑，最后再把结果写回数仓。现在各家引擎都在把这套重复的脏活累活收进 DataFrame/SQL 原生原语里。Snowflake 推出了 Cortex AI Functions，Databricks 推出了 `ai_query`，BigQuery 也在 `bigframes 2.0+` 里集成了 Gemini 与 Vertex AI。MaxFrame 则提供 AI Functions（例如 `ManagedTextLLM` 配 `llm.generate`），绑上 GU 配额就能自动分片并发调用托管模型（如 Qwen、DeepSeek）：

```python
import maxframe.dataframe as md
from maxframe.config import options
from maxframe.learn.contrib.llm.models.managed import ManagedTextLLM

# 声明式绑定 GPU 配额（GU Quota），免去独立运维推理集群
options.session.gu_quota_name = "your_gu_quota_name"

df = md.read_odps_table("raw_contracts")
llm = ManagedTextLLM(name="Qwen3-4B")
messages = [
    {"role": "system", "content": "你是一个法务合同分析助手，请提取核心条款。"},
    {"role": "user", "content": "分析以下合同内容：{content}"},
]

# 引擎内部自动分片并发推理，结果与状态直接落回目标数仓表
result_df = llm.generate(df, prompt_template=messages)
result_df.to_odps_table("raw_contracts_analyzed")
result_df.execute()
```

这种“Data-in, Results-out”的写法，相当于把分布式批处理调度、GPU 推理容错和表级写回一致性，一起打包成了一行标准函数调用。

### 5.2 Object Table 纳管非结构化资产，打通多模态流式管线

对象存储（S3 / GCS / OSS）里躺着上亿张图片、视频、音频和 PDF，它们原本游离在关系表之外。为了把这些二进制资产接进 SQL 与 Python 的统一视图，Object Table（对象表）已经成了 BigQuery、Snowflake 与 MaxCompute 的标配。

它的做法分两步走。第一步，把非结构化对象的路径、大小、ETag 和修改时间版本化映射成一张结构化元数据表，让 SQL 优化器完成元数据过滤并按文件大小均衡分片。第二步，把筛好的文件范围交给分布式 Python 引擎（MaxFrame DPE / Snowpark SPCS / Daft），挂载自定义容器镜像流式解码并送进视觉或多模态模型。

### 5.3 面向 AI 负载重构底层调度：异构解耦与弹性防 OOM

传统关系引擎可以默认每 1 万行数据的内存占用大致稳定，可一到多模态与 LLM 批处理场景，单条超长文档或高清视频抽帧随时可能把内存占用放大到原来的 20 倍。因此新一代融合引擎普遍在执行层补齐了两套机制：

- **CPU / GPU 异构解耦流水**：廉价的 CPU 池专管拉取文件、解压、分词和图片解码，昂贵的 GPU 池专心吃满张量前向计算，不让 GPU 空着等 I/O；
- **弹性内存与流式背压**：例如 MaxFrame 允许通过 `@with_running_options(memory_limit=...)` 在倾斜分片 OOM 时自动弹性扩容重试，而 Daft 靠流式背压动态限流上游解码速率，从不同切面压住多模态批处理的稳定性风险。

---

## 六、总结：SQL 与 Python 融合时代的四条架构选型原则

回头看这十年，从 Pandas + Spark 到今天的 Snowpark、Spark Connect、BigFrames、MaxFrame，再到 Ray Data 与 Daft，可以落成四条比较稳妥的架构判断：

1. **别再把 SQL 和 Python 当成非此即彼的对立阵营**：SQL 的长处是声明式优化、低成本关系裁剪和统一安全治理；Python 的长处是开放的算法表达力与 AI/LLM 生态入口。往后能打的计算引擎，大概率都是“SQL 向量化内核 + 原生分布式 Python 执行层”的共生体。
2. **存量云数仓业务，优先让计算向数据靠拢**：只要核心数据已经沉淀在 MaxCompute、Snowflake 或 BigQuery 里，就优先采用原生融合框架（MaxFrame、Snowpark pandas、`bigframes`）。它们省下来的跨网搬运税、双份存储和权限合规成本，往往远大于某项单机微基准上的小幅差距。
3. **开放湖仓上的重度多模态清洗，拥抱 Ray Data / Daft**：如果核心负载是跨云对象存储上的 PB 级原始视频/图像解码、大模型预训练去重，或者高度定制的 PyTorch/vLLM 流水线，开源 Ray Data 与 Daft + Lance 在流式背压和 GPU 细粒度控制上依然保有不可替代的灵活性。
4. **任何平台上都管用的编码顺序**：关系过滤、列裁剪和大表 Join 永远交给底层 SQL 或向量化引擎先做完；自定义 Python 逻辑一律收口为块级向量化批处理（`apply_chunk` 或 Arrow Batch UDF，避开逐行循环）；最后只把高信噪比、已经筛瘦的数据喂给昂贵的 GPU 和 LLM。

---

> 延伸阅读与参考基线
> - 站内关联阅读：本篇聚焦 SQL 与 Python 生态的融合路线横评；若想深入离线 AI Functions 选型与多模态管线工程落地，可看[《AI Functions 与大模型离线数据管线演进》]({{< relref "2026-11-20-ai-functions-and-llm-data-pipelines.md" >}})；若想深入融合内核层的语义代价优化与四池异步执行架构，可看[《SQL 与大模型融合内核设计》]({{< relref "2026-11-22-sql-llm-operator-fusion-and-seven-stage-ai-data-pipeline.md" >}})。
> - Spark 与 Databricks 公开资料：Apache Spark 官方文档（Pandas API on Spark、Spark Connect、Arrow Pandas UDF）与 Databricks *Photon*、*Ray on Spark* 及 `ai_query` 技术文档。
> - Snowflake 与 BigQuery 公开资料：Snowflake 官方文档（Snowpark Python、Snowpark pandas / Modin、Snowpark Container Services、Cortex AI）；Google Cloud 官方文档（BigQuery DataFrames `bigframes`、Object Tables 与 Vertex AI 集成）。
> - 阿里云 MaxCompute MaxFrame 公开资料：阿里云官方帮助中心 *MaxCompute MaxFrame 分布式 AI 计算框架* 文档（`MCSQL`/`DPE` 引擎路由、`apply_chunk`、`with_running_options` 与弹性内存、MaxFrame AI Functions `llm.generate` 及 Object Table 文档）；开源客户端仓库 [aliyun/alibabacloud-odps-maxframe-client](https://github.com/aliyun/alibabacloud-odps-maxframe-client)。
> - 开源分布式 Python 与多模态引擎：Mars / Xorbits、Modin、Ibis、Ray Data 与 Daft（Swordfish / Flotilla）官方技术文档。
