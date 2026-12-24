---
title: "PB 级大模型语料去重深潜：从 MinHash 星型建边、大星小星图计算到 SQL 混合语义去重"
slug: "large-scale-fuzzy-and-semantic-deduplication"
date: 2026-11-21T23:35:00+08:00
lastmod: 2026-12-24T15:40:00+08:00
categories:
  - AI Infra
  - 数据库
  - 分布式系统
tags:
  - MinHash
  - LSH
  - 数据去重
  - WCC
  - NeMo Curator
  - FineWeb
  - SemDeDup
  - Vector Search
  - SQL
  - LLM
description: "从第一性原理剖析 30TB 至 PB 级大模型语料模糊去重的核心瓶颈：证明完全图到星型树 O(k) 建边等价性，拆解分布式大星-小星 WCC 收敛与防倾斜调度，给出六阶段生产架构与 SLO 监控体系，结合 FineWeb、SlimPajama、Dolma、NeMo Curator 公开经验与现代 SQL+Vector/Text Search 混合去重演进，并从业务 ROI 视角反思数据去重的战略价值。"
draft: false
toc: true
math: true
---

如果要对 10 亿篇网页文档做“精确去重”，事情并不复杂。给每篇文档算一个 MD5 或 SHA-256 哈希，跑一次 `GROUP BY` 就能收工。可真实互联网语料里，大量重复并不长成一模一样的字节串：同一篇新闻被不同门户转载，只换了页眉、广告位和评论数；同一份开源代码在不同仓库里转了几手，也只是改了几行注释或版权年份。

为了把这类“换汤不换药”的近似重复（Near-Duplicate）揪出来，工业界最常用的是 **MinHash + LSH + WCC** 管线。思路可以拆成三步：第一步把长文章按滑动窗口切成一串重叠的词块（Shingles），用 \(K\) 个随机哈希函数把几万字的正文压成几百字节的 MinHash 指纹。第二步把指纹拆成 \(B\) 段做局部敏感哈希（LSH）分桶，只要两篇文档在任意一段落进同一个 `(band_id, bucket_hash)` 桶，就先拉进疑似重复名单。第三步把候选对连成无向图，找出图里的每一个弱连通分量（WCC，即顺着边能互相走到的一整个重复簇），每簇只留一篇质量最高的代表。

这套流程在百万文档的实验脚本里跑得很顺手，可一旦数据越过 30TB 乃至 PB 级，工程现场很快就会暴露出两处硬伤。第一处来自网页里无处不在的通用模板，比如“404 Not Found”、开源协议或网站免责声明。只要某个模板桶聚了 \(k = 10^5\) 篇文档，朴素的两两连边就会立刻炸出 \(\binom{10^5}{2} \approx 5 \times 10^9\) 条边，网络 Shuffle 和 Worker 内存当场被打满。第二处更隐蔽：就算修掉了单桶爆炸，10 亿篇文档叠加 20 个 Band 依然会留下数千亿条去重边。单机并查集（Union-Find）根本装不下整张图。放到分布式集群上，节点度数又服从幂律分布，少数度数高达数百万的“超级节点（Supernode）”会把 Reducer 或 Ray Actor 逐个拖进 OOM 和 GC 假死。

在动手拆这两处瓶颈之前，得先把去重领域几个经常混用的词摆回各自的位置，分清它们到底在比什么、怎么算、花多大代价。之后我们再按顺序往下拆，先看星型树如何消掉建边爆炸、大星-小星算法怎样在分布式集群上收敛，再串起六阶段生产管线与公开大厂踩坑经验。后半段则聊到现代 SQL 引擎如何把向量检索、全文检索和 LLM 接成闭环，以及这套基建背后的商业账。

---

## 零、概念坐标：精确去重、词面模糊去重（Jaccard）、语义去重与 Pairwise

聊去重方案时，四个概念最容易被搅成一团：去重目标（精确、词面还是语义）、相似度公式（Jaccard 还是 Cosine），以及底层的计算形态（先粗分桶，再两两精算）。

拿四句意思相近、字面差别却很大的文本对照一下，边界马上清楚：

- 文档 A：`苹果昨晚发布了搭载 M5 芯片的新款 MacBook Pro。`
- 文档 B：`苹果昨晚发布了搭载 M5 芯片的新款 MacBook Pro。（点击关注公众号）`
- 文档 C：`昨晚，苹果正式推出配备 M5 处理器的新一代 MacBook Pro 笔记本。`
- 文档 D：`Apple unveiled the new M5 MacBook Pro last night.`

先看**词面重合度（Jaccard 相似度）**。把两篇文档各自切成词块集合（Shingles）\(S_1, S_2\)，Jaccard 算的就是交集占并集的比例：

$$\text{Jaccard}(S_1, S_2) = \frac{|S_1 \cap S_2|}{|S_1 \cup S_2|}$$

用这把尺子去量，A 和 B 绝大部分词块重合（Jaccard ≈ `0.85`），MinHash 很容易判重。换到 A 和 C，动词和名词全做了同义替换，Jaccard 掉到约 `0.25`；A 和 D 干脆是跨语言翻译，Jaccard 直接为 `0`。纯看字面，后两组必然漏判。

要抓出 A 与 C、A 与 D 这类“换了说法但意思一样”的重复，就得进入**语义去重（SemDeDup）**。它不再数重合了多少字，而是用 Embedding 模型（如 BGE、Qwen-Embedding 或多模态 CLIP）把每段文本或图片压成高维向量。之后只需计算两个向量的夹角余弦相似度（Cosine Similarity）：

$$\cos(\mathbf{v}_1, \mathbf{v}_2) = \frac{\mathbf{v}_1 \cdot \mathbf{v}_2}{\|\mathbf{v}_1\| \|\mathbf{v}_2\|}$$

在这个空间里，A 和 C 的 Cosine 约 `0.96`，A 和 D 用多语言向量也能达到约 `0.92`。哪怕是同一张图被裁剪、调色，CLIP 向量的 Cosine 也接近 `1`，都能被语义去重抓出来。

再看常出现在论文和工程设计里的 **Pairwise（成对比对）**。只要系统需要把两个样本 \((d_i, d_j)\) 拉到一起算一个精确分数，不管算的是精确 Jaccard、精确 Cosine，还是让 LLM-as-a-Judge 裁决边界难例，这种两两精算的动作都叫 Pairwise。问题在于全库直接跑 Pairwise 是 \(O(N^2)\) 的组合爆炸，所以工业界所有去重系统走的是同一套两步范式：先用低成本手段粗分桶（Blocking）把疑似重复聚到小圈子里，再在桶内做 Pairwise 精算。

| 维度 | 精确去重 | 词面模糊去重（MinHash） | 语义去重（SemDeDup） |
| :--- | :--- | :--- | :--- |
| **去重依据** | 字节完全一致 | 字面词块（Shingles）高度重合 | 文本含义或视觉语义高度一致 |
| **核心相似度指标** | MD5 / SHA-256 相等 | **Jaccard 相似度** | **向量 Cosine 相似度**（或 LLM 裁决） |
| **粗分桶方式（避开 `O(N²)`）** | `GROUP BY hash` | **MinHash + LSH Band 分桶** | **KMeans 语义聚类** 或 **ANN 向量检索** |
| **Pairwise 精算用在哪** | 不需要 | 桶内候选对做 **Pairwise 精确 Jaccard** 剔除 LSH 假阳性 | 簇内用 GPU 矩乘（`E · E^T`）做 **Pairwise 精确 Cosine** 精排 |
| **典型捕获目标** | 镜像拷贝、重复抓取 | 改页眉、插广告、改代码注释 | 同义改写、翻译搬运、图片裁剪调色 |

两套路线的成本结构恰好互补：MinHash 不需要跑神经网络推理，算力开销极低；语义去重精度高得多，但 GPU 推理和向量索引都很烧钱。所以现代大模型数据平台普遍用两级联动，先让词面 MinHash 粗筛干掉 80% 的模板抄袭，再把幸存语料交给语义 SemDeDup 清理改写和跨模态冗余。

---

## 一、从完全图到星型树：根除 \(O(k^2)\) 建边爆炸

坐标立清楚了，现在回到第一堵墙：MinHash 进了 LSH 桶之后，单桶建边怎么就炸了？

假设某个 LSH 桶里落进了 \(k = 10^5\) 篇文档 \(C = \{d_1, d_2, \dots, d_k\}\)。最直觉的写法是认为“既然都进了一个桶，那就两两相似”，于是给桶里每一对文档都连一条边，构成一张完全图（Clique, \(K_k\)）：

$$E_{\text{clique}}(C) = \{(d_i, d_j) \mid 1 \le i < j \le k\}, \quad |E_{\text{clique}}(C)| = \frac{k(k-1)}{2} = O(k^2)$$

但停下来想想连边的真正目的：我们并不是要把桶里的每一对文档都两两介绍认识，而只是想告诉后面的连通分量算法，这 \(k\) 篇文档属于同一个重复簇。

顺着这个目标，做法立刻轻了一大截。在桶里挑一个全局确定性的锚点，比如文档 ID 最小的 \(d_{\min} = \arg\min_{d \in C}(d)\)，让桶内其余文档只向 \(d_{\min}\) 连一条边。整张完全图就压缩成了一棵**星型生成树（Star Graph, \(S_k\)）**：

$$E_{\text{star}}(C) = \{(d_{\min}, d_i) \mid d_i \in C \setminus \{d_{\min}\}\}, \quad |E_{\text{star}}(C)| = k - 1 = O(k)$$

这么大刀阔斧地删边，会不会改变最终全局的连通分量划分？答案是严格等价。

把全局所有桶生成的朴素图记作 \(G_{\text{clique}} = (V, \bigcup_b E_{\text{clique}}(C_b))\)，星型优化图记作 \(G_{\text{star}} = (V, \bigcup_b E_{\text{star}}(C_b))\)。连通分量完全由顶点间“能不能互相走到”决定，因此只要证明对任意顶点 \(u, v \in V\) 都有：

$$u \overset{G_{\text{clique}}}{\longleftrightarrow}^* v \iff u \overset{G_{\text{star}}}{\longleftrightarrow}^* v$$

验证分两个方向都很直接。先看充分性（\(G_{\text{star}} \implies G_{\text{clique}}\)）：对任意桶 \(C\)，星型图里的每一条边原本就属于完全图，也就是 \(E_{\text{star}}(C) \subset E_{\text{clique}}(C)\)，所以 \(G_{\text{star}}\) 是 \(G_{\text{clique}}\) 的子图。子图里连通的一对节点，放回超图里当然依然连通。

再看必要性（\(G_{\text{clique}} \implies G_{\text{star}}\)）：任取 \(G_{\text{clique}}\) 里的一条直连边 \((u, v)\)，它一定来自某个同时包含 \(u\) 和 \(v\) 的桶 \(C_b\)。转到 \(G_{\text{star}}\) 在这个桶上的子图来看：如果 \(u\) 或 \(v\) 恰好是锚点 \(d_{\min}\)，边 \((u, v)\) 本就存在，1 跳连通；如果两者都不是 \(d_{\min}\)，星型图里也必然同时存在 \((d_{\min}, u)\) 和 \((d_{\min}, v)\)，连成一条长度为 2 的路径 \(u \leftrightarrow d_{\min} \leftrightarrow v\)。既然原图的每一条单跳边都能被星型图里至多 2 跳的路径替代，按传递性一路归纳下去，原图里任何连通的节点对在星型图里都严格保持连通。

拿前面那个 \(k = 10^5\) 的热点模板桶算一笔账：这一步把边数从 50 亿条压到了 99,999 条，削减幅度达到 99.998%，单桶造成的 Shuffle 爆炸就此化解。

---

## 二、分布式内存受限下的 WCC 收敛：大星-小星与防倾斜调度

压平单桶建边之后，全库仍然会剩下数千亿条无向边，远远装不进单机内存。要在 MapReduce、Spark 或 Ray Actor Pool 上算弱连通分量（WCC），问题就变成了如何用尽量少的网络通信轮次把整张图收敛下来。

如果直接用朴素的“向最小邻居传播（Hash-to-Min）”，也就是每轮让节点把已知的最小邻居 ID 告诉相邻节点，一旦碰上一条长度为 \(D\) 的长链，最小 ID 每次只能往前挪一格，整张图需要迭代 \(O(D)\) 轮才能收敛。跨节点 Shuffle 的开销根本扛不住。

### 2.1 交替大星-小星（Alternating Large-Star / Small-Star）规则

Rastogi 等人提出的**交替大星-小星算法**，用一对非对称的邻居收缩规则打破了这个线性收敛魔咒。它能把迭代轮数压到近似对数级，生产上通常跑 5–10 轮整张图就能收敛。

先把节点 \(u\) 当前的邻居集合（含自身）记为 \(N(u) = \{v \mid (u, v) \in E\} \cup \{u\}\)，然后按编号大小把邻居劈成两半：

- 高位邻居：\(N^+(u) = \{v \in N(u) \mid v > u\} \cup \{u\}\)
- 低位邻居：\(N^-(u) = \{v \in N(u) \mid v \le u\}\)

每一轮迭代交替走两步。第一步叫 **Large-Star（高位向全局最小坍缩）**：对每个节点 \(u\)，先算出全体邻居里的最小值 \(m(u) = \min(N(u))\)，然后把所有比 \(u\) 大的高位邻居 \(v \in N^+(u)\) 全部重新挂到 \(m(u)\) 下面，发射新边 \((v, m(u))\)。这样高位节点就不用再绕道中间人，直接连向目前已知最小的根，树高会被快速压扁。

光靠 Large-Star 还不够，低位节点之间仍可能排成长链。于是紧接着走第二步 **Small-Star（低位内部对齐，打断长链）**：对每个节点 \(u\)，只在低位邻居中取最小值 \(m_{\text{small}}(u) = \min(N^-(u))\)，把所有小于等于 \(u\) 的低位邻居 \(v \in N^-(u)\) 统一连向 \(m_{\text{small}}(u)\)，发射新边 \((v, m_{\text{small}}(u))\)。这一步专门把低位之间的链条折断，防止迭代次数退化成图的直径。

等到完整跑完一轮大星加小星、图里不再冒出任何新边时，所有节点都已经指向所属连通分量的全局最小 ID，算法随即收敛退出。

> 手算走一遍 4 节点链 `4 — 2 — 5 — 1`（目标根为 `1`）：
> - 第 1 轮 Large-Star：节点 `2` 邻居为 `{2, 4, 5}`，最小为 `2`，向高位发射 `(4, 2)`、`(5, 2)`；节点 `5` 邻居为 `{1, 2, 5}`，最小为 `1`，发射 `(5, 1)`。此时 `5` 同时连着 `2` 和 `1`。
> - 第 1 轮 Small-Star：节点 `5` 低位邻居 `{1, 2, 5}`，最小为 `1`，发射 `(2, 1)`、`(1, 1)`；节点 `4` 低位邻居 `{2, 4}`，最小为 `2`，发射 `(2, 2)`、`(4, 2)`。
> - 第 2 轮 Large-Star：节点 `2` 邻居已更新为 `{1, 2, 4}`，最小为 `1`，立刻将高位 `4` 直接连向 `1`（发射 `(4, 1)`）。全图 `{1, 2, 4, 5}` 全部收敛到 `1`。

### 2.2 幂律倾斜下的三层工程护栏

算法收敛轮数压下来了，真搬上生产集群还会撞上另一个现实问题：真实语料图的顶点度数呈极端幂律分布，极少数超级节点的度数能冲到数百万。如果按 `Hash(vertex_id) % P` 均匀分区，分到超级节点的那个 Worker 在拉取巨型邻居列表时很快就会 OOM。所以线上集群通常要叠加三层工程护栏：

| 防倾斜机制 | 核心做法 | 工程收益 |
|---|---|---|
| **Map-Side Combiner** | 在边进入网络 Shuffle 前，Mapper/Actor 本地内存先对相同 Key 求局部 \(\min(N_{\text{local}}(u))\) 并剪枝重复边 | 提前砍掉 60%–80% 的跨节点重复边传输 |
| **虚拟节点加盐（Virtual Vertex Salting）** | 当检测到节点度数 \(\deg(u) > \tau\)（如 50,000）时，将 \(u\) 逻辑拆为 \(u_0, \dots, u_{M-1}\) 分片并行求局部最小值，再做二阶段规约算出全局 \(m(u)\) 并广播回各分片 | 彻底消除超级节点打爆单机内存与 JVM Full GC |
| **加权装箱调度 + NVMe Spill** | 按分片总边数权重 \(W(P_i) = \sum_{u \in P_i} \deg(u)\) 降序做贪心装箱（Bin-Packing）分配给低水位 Worker；内存占用达 75% 强制异步溢写到本地 NVMe 盘 | 压平长尾 Straggler，以可控磁盘 I/O 换取确定性完成 |

这三层加在一起，才算把图计算的稳定性兜住：Combiner 提前瘦身网络，加盐拆开单点热点，加权装箱加本地 NVMe 溢写则保证长尾任务不会拖垮整批作业。

---

## 三、生产级完整架构：六阶段端到端流水线设计

星型建边和防倾斜 WCC 是最核心的引擎部件，但把它们嵌入 PB 级数据平台时，前后还得接好脏数据拦截、指纹计算、假阳性过滤和结果审计。完整的模糊去重流水线通常解耦为六个阶段，每一层各自守好吞吐目标与防错边界。

![PB 级模糊去重六阶段生产流水线与星型建边优化架构](/images/diagrams/ai-fuzzy-dedup-pipeline.svg)

### Stage 1：前置脏数据拦截与零拷贝 Shingling

生产环境里最隐蔽的一类 OOM，往往不是正经长文章惹的祸，而是超短文本、空白页或机器生成的重复日志行直接涌进了 MinHash。这些内容词块极少，极易在大桶里扎堆碰撞。

因此前置阶段必须先拦截字符数少于 100 或信息熵极低的文本，把它们转交给低成本的单机精确哈希去重。通过筛查的正文，交给 C++/Rust 扩展或 GPU Kernel 在连续内存 Buffer 上滑动提取 K-Shingle，避开在 Python 层分配海量短字符串切片。英文和代码通常切 Word 5-gram，中文常用 Char 13-gram。

### Stage 2：异构并行 MinHash 签名（Classic vs. DOPH）与 LSH 阈值调优

切完词块，下一步是给每篇文档生成 \(K = 128\) 维（512 字节）的 MinHash 签名，再拆成 \(B\) 个 Band、每个 Band 含 \(R\) 行（\(K = B \times R\)）。两篇 Jaccard 相似度为 \(s\) 的文档，至少在一个 Band 撞进同一桶的概率是 \(P = 1 - (1 - s^R)^B\)。这条概率曲线像一个陡峭的 S 形台阶，拐点近似在 \(s^* \approx (1/B)^{1/R}\)，过了拐点碰撞概率就会快速拉高：

- 偏重召回（强去重）：\(K=128, B=16, R=8 \implies s^* \approx 0.71\)
- 偏重精度（严防误杀）：\(K=128, B=8, R=16 \implies s^* \approx 0.88\)

具体算这 \(K\) 维签名时，工程上有 **Classic MinHash** 和 **DOPH（Densified One-Permutation Hashing，稠密化单置换哈希）** 两条路线。两者产出的签名格式完全一样，下游 LSH 不用改任何代码，但算力消耗和硬件脾气差得很远。

先说 Classic MinHash（经典 `K`-Hash）。它很老实：文档里有 \(d\) 个词块，就对每个词块独立跑一遍 \(K\) 个通用哈希函数 \(h_i(x) = (a_i x + b_i) \bmod p\)，再在每一维上取最小值。时间复杂度是 `O(K · d)`。好处是数学性质最干净，哪怕是词块很少的短文档（\(d \ll K\)）也不会出现空槽；缺点也很明显，CPU 计算量被直接放大了 `K` 倍。

DOPH 想省掉这 `K` 倍开销。它的第一步叫单置换哈希（OPH）：每个词块只做 1 次哈希，用哈希高位决定它落进 \(0 \dots K-1\) 中的哪一个桶，再用低位去更新那个桶的最小值，扫一遍只要 `O(d)`。可难题紧跟着就来了——如果文章偏短，不少桶压根没分到词块，成了空桶。这里千万不能随手填 `0` 之类的常量，否则海量毫不相干的短文章会因为空桶全等于 `0` 而在 LSH 里大面积误撞。Shrivastava（ICML 2014 / ICML 2017）给出的解法是无偏稠密化，其中最实用的是 **Optimal Densification**。它对每个空桶用 2-通用哈希独立随机探测其他非空桶借值，再把探测轮次编码进去防止伪碰撞。这样一来，算法保住了 `O(d + K)` 的单遍扫描速度，碰撞概率和估计方差却能和 Classic MinHash 齐平。

| 对比维度 | Classic MinHash | DOPH（Optimal Densification） |
| :--- | :--- | :--- |
| **时间复杂度** | `O(K · d)` | **`O(d + K)`**（CPU 单核常提速 10×–50×） |
| **极短文档（\(d \ll K\)）** | 天然无空桶、零分支、方差最优 | 空桶率 > 90% 时随机探测循环上升，强依赖 Stage 1 长度拦截 |
| **硬件亲和性** | **极佳适配 GPU**（寄存器内并行算 `K` 次线性同余，无散射写冲突）与 AVX SIMD | **极佳适配纯 CPU 集群**（Rust/C++/Spark CPU 节点单遍扫描吞吐极高）；GPU 上随机桶散射写与空桶探测易引发 Warp 分化 |

对照这张表，算力选型的边界就非常明朗了。如果跑在纯 CPU 集群上处理长文本或网页，并且 Stage 1 已经拦掉了超短文本，优先选 Optimal DOPH。如果上了 GPU 加速去重（例如 NVIDIA NeMo Curator / RAPIDS cuDF），或者专门洗标题、Query、商品短句这类极短文本，则优先选 Classic MinHash。借助 GPU 并行规约，吞吐往往能相对传统 CPU 集群拉高一个数量级。

### Stage 3：热点大桶熔断与 \(O(k)\) 星型建边

签名进了 LSH 桶，在真正连出星型边之前，还得加一道热点大桶熔断器。只要某个桶的文档数超过阈值（比如 `max_bucket_size = 20,000`），它多半是全网通用的页脚、Cookie 提示或开源协议，不该放进主图污染正常文档的连通分量。稳妥的做法是记下监控指标，把它旁路给专用的模板黑名单剥离模块。

```python
def emit_star_edges(bucket_key, doc_ids, max_bucket_threshold=20000):
    k = len(doc_ids)
    if k > max_bucket_threshold:
        # 超级热点桶旁路：避免全网通用模板触发主图污染
        emit_metric("heavy_bucket_diverted", bucket_key, count=k)
        return

    anchor = min(doc_ids)
    for d in doc_ids:
        if d != anchor:
            yield (anchor, d) if anchor < d else (d, anchor)
```

### Stage 4：假阳性消除（防连通分量“雪崩合并”）

建完星型边，还不能直接往 WCC 里送。LSH 毕竟是概率分桶，撞进同一个桶的两篇文档并不保证真实 Jaccard 真的达标。如果放任含噪声的假阳性边进图，图的传递性会惹出大麻烦：A 略像 B、B 略像 C……一路传下去，最后可能把几百万篇毫不相干的文章滚成一个巨型 Cluster。

所以建边之后要立刻插一道低成本过滤器。候选对 \((u, v)\) 的 128 维 MinHash 签名本来就在手里，直接数一下两份签名有多少维相等，算出估计相似度 \(\hat{J}(u, v) = \frac{1}{128}\sum_{i=1}^{128} \mathbb{I}[M_i(u) == M_i(v)]\)。低于目标阈值 \(s\) 的边当场扔掉；对高价值语料，还可以再加一步精确 Token 集合复验。

### Stage 5：分布式 WCC 引擎选型与容错

过滤完噪声边，就轮到分布式图计算引擎出场。生产里常见三条落地路线：

- **Ray + Arrow/Plasma Actor Pool**：现代大模型数据栈的首选。靠共享内存做零拷贝交换，还能显式盯住内存水位并切到 NVMe Spill，和上游 GPU 版 NeMo Curator 衔接最顺。
- **云原生分布式数仓图引擎**：借力现成的高吞吐 Shuffle Service 和列存溢写能力，在 30TB+ 规模下运维省心、稳定性好。
- **Spark GraphX**：生态最全，但在大星-小星长尾迭代期间，对堆外内存和 Kryo 序列化的调优要求偏高。

### Stage 6：多维生存策略（Survival Policy）与血缘审计

WCC 收敛后，每个连通分量 \(\mathcal{C}_i\) 对应一组重复文档。这里切忌图省事直接留 `min(doc_id)`，那相当于随机抽签，很容易把干净的正文删了、留下带满屏广告的转载页。更好的做法是用综合打分函数挑出唯一的幸存者（Survivor）：

$$\text{Score}(d) = w_1 \cdot \text{Quality}(d) + w_2 \cdot \text{InfoLength}(d) + w_3 \cdot \text{Freshness}(d) - w_4 \cdot \text{Toxicity}(d)$$

具体来说，靠质量分类器（FastText/DeBERTa）刷掉抓取乱码，优先留下篇幅完整、时间更新的版本，同时压低含广告和 SEO 堆砌的页面。除了落盘干净的主语料表，还必须额外留一份血缘映射表 `(cluster_id, duplicate_doc_id, survivor_doc_id, jaccard_score)`。后面遇到误杀回溯、版权审计或模型遗忘（Machine Unlearning）请求时，这张表就是唯一的核查凭证。

### 线上可观测性与四项黄金 SLO

周期性批处理去重作业上线后，不能只看任务成没成功，监控大盘要盯紧四项指标：

1. **LSH 桶倾斜度（Top 0.01% Bucket Size）**：用来第一时间发现新冒出来的全网模板污染。
2. **去重压缩比（Raw Docs / Deduplicated Docs）**：如果某天压缩比突然跳变，比如从 `1.25x` 跳到 `3.0x`，必须立刻熔断下游发布，防止参数配错导致语料大面积误删。
3. **WCC 收敛曲线（Delta Edges per Round）**：正常情况下新增边数应该指数衰减；超过 12 轮还没归零就自动中止，转人工排查超级节点。
4. **分片耗时标准差（Task Latency StdDev）**：反映加权装箱调度到底稳不稳，顺便用来动态校准虚拟加盐阈值 \(\tau\)。

---

## 四、学术界与工业界实战调研：公开案例与反直觉教训

工程流水线搭起来了，但“去重到底该去多狠”并不是一道纯工程题。过去几年，学术界摸清了重复数据伤模型的底层机理，而几个公开大模型项目在万亿 Token 语料上交过的学费，也修正了不少早期的直觉假设。

### 4.1 两篇奠基性学术论文

最先给出实证的是 **Google Research（Lee et al., ACL 2022）** 的 *Deduplicating Training Data Makes Language Models Better*。他们在 C4 和 Wiki-40B 上做了系统消融：没去重的模型在无提示生成时，有超过 1% 的输出是在逐字背诵训练集（Verbatim Memorization）。跑完去重后，模型用更少的训练步数就达到了同等甚至更低的困惑度（Perplexity），逐字复现率降到原来的十分之一，顺带还清掉了训练集与评测集的重叠污染。

同年 **OpenAI（Hernandez et al., 2022）** 的论文 *Scaling Laws and Interpretability of Learning from Repeated Data* 更进一步，量化了重复数据对 Scaling Laws 的非线性破坏。只要把训练集里 0.1% 的样本重复 100 次，哪怕其余 99.9% 的 Token 全是唯一的，一个 800M 参数模型的实际表现也会退化到 400M 模型的水平。这相当于白白折损了一半容量。他们顺着内部注意力回路继续往下查，发现高频重复会直接伤到负责上下文模式推理的归纳头（Induction Heads）。

### 4.2 工业界四大标杆实战对比

论文说明了“不能不去重”，但真正把清洗推到万亿 Token 规模时，各家实验室踩出的坑比预期复杂得多：

| 标杆项目 / 机构 | 语料规模 | 公开暴露的核心难点 | 工程解法与反直觉经验 |
|---|---|---|---|
| **FineWeb / FineWeb-2**<br>（Hugging Face） | 96 个 Common Crawl 快照<br>（15T–20T Tokens） | **全局去重反而让模型变差**。最初跨 96 个快照从新到旧做全局 MinHash，砍掉老快照 90% 数据（仅剩 4T），代理模型评测却不升反降。 | 排查发现老快照（2013–2015）幸存的 10% 多是广告与关键词堆砌，优质历史文本反因模板重合被误杀。团队果断转向**单快照内独立去重（Per-Dump）**保留 20T 语料，效果反超 RefinedWeb。到 **FineWeb-2** 时进一步演化为“按语种全局去重 + **Rehydration（簇规模回补重采样）**”——元数据记录 `minhash_cluster_size`，训练时对高价值大簇受控上采样，找回被一刀切抹掉的自然频率先验。 |
| **SlimPajama**<br>（Cerebras） | RedPajama 1.21T \(\to\) 627B Tokens | **万亿 Token 级 LSH 内存墙**。常规 Python 库（如 `datasketch`）在全局跨域去重时直接 OOM；即便自研多线程管线，生成全局候选对的峰值内存仍高达 **1.4 TB RAM**。 | 将签名计算与 LSH 索引解耦落盘：先并行算出 13-gram MinHash 签名持久化，再按调优后的 Band/Range 分片加载匹配，验证了超大规模去重离不开磁盘溢写与分布式图引擎。 |
| **Dolma / OLMo**<br>（AI2） | 3T Tokens | **Python 吞吐与索引膨胀瓶颈**。十亿级文档下传统全量倒排索引与 Python 处理耗时过长、内存成本过高。 | 采用 **Rust 高并发工具链** 压榨单机多核 I/O；生态中进一步演进出 **LSHBloom** 等轻量方案，用布隆过滤器替代臃肿的 LSH 倒排表，大幅压缩内存与磁盘占用。 |
| **NeMo Curator**<br>（NVIDIA） | 数十 TB 至 PB 级多模态/文本 | **CPU 集群算力墙**。传统 Spark/Dask CPU 集群跑模糊去重吞吐约 ~300 GB/h，清洗一次 PB 级抓取动辄数周，严重拖慢算法迭代。 | 依托 **RAPIDS cuDF + Dask-GPU** 将切词、MinHash 与 LSH 分桶全面 GPU 化，相对 CPU 提速 **10x–16x**（8×H100 节点模糊去重吞吐约 **~4 TB/h**，精确去重约 **~18 TB/h**），把数周清洗压缩至小时级。 |

尤其是 FineWeb 系列给出的教训，值得每个做数据管线的人记在案头：去重不是“删得越干净就越好”的单调题。到底按单快照去重还是跨快照全局去重、阈值卡在 0.71 还是 0.88、大簇要不要回补采样，都别拍脑袋定，最靠谱的裁判永远是拿小尺寸代理模型（Proxy Model）在下游基准上跑实测对比。

---

## 五、架构演进：当 SQL 引擎融合 Vector Search 与 Text Search

除了面向 PB 级预训练语料的离线 MinHash 管线，近两年数据基础设施还有另一条线走得很快。现代 SQL 引擎开始把 Vector Search（向量检索）和 Text Search（全文/词法检索）直接吸进内核，把清洗和模糊/语义去重收拢成声明式 SQL 流水线。关于数仓语义算子与 LLM 数据管线的系统横评，可以看另一篇 [AI Functions、LLM 数据管线与云数仓引擎内核横评]({{< relref "2026-11-20-ai-functions-and-llm-data-pipelines.md" >}})。

以前做一套带语义去重的数据链路，团队通常得伺候三套系统：Spark 做清洗，再同步进 Elasticsearch 管全文检索，再同步进专用向量库管语义检索。数据存三份不说，哪边同步延迟了，一致性排查就让人头大。如今业界已经长出了四个 SQL / AI-Native 阵营，都在试图把这三件事合进同一套底座：

| 引擎阵营 | 代表产品 | 核心能力与去重/管线实现机制 | 典型主战场 |
|---|---|---|---|
| **云原生数仓 / Lakehouse** | **BigQuery**<br>**Snowflake Cortex**<br>**Databricks** | 原生提供 `ML.GENERATE_EMBEDDING`、`VECTOR` 类型与 ANN 检索表函数（BigQuery 基于 ScaNN 的 `VECTOR_SEARCH`、Snowflake Cortex Search 混合检索、Databricks Delta + `ai_query` + GraphFrames WCC）。 | 云上湖仓内的批量语义自连接去重、实体消歧与企业 AI-ETL。 |
| **实时分析型 OLAP 引擎** | **Hologres**<br>**StarRocks**<br>**Apache Doris**<br>**ClickHouse** | 将结构化谓词裁剪、倒排全文索引（BM25/N-gram）与向量索引（Proxima / HNSW / IVF-PQ）统一收口到 C++ 向量化内核；配合 Primary Key Upsert 或 ClickHouse `ReplacingMergeTree` 承接实时写入精确去重与混合召回。 | 实时资讯/商品同款去重、高并发企业 RAG 知识库与在线风控防重。 |
| **PG 生态与嵌入式引擎** | **PostgreSQL**（`pgvector` + `ParadeDB` + `pg_trgm`）<br>**DuckDB**（`vss` + `fts`） | PG 借助 Rust/Tantivy 驱动的 BM25（ParadeDB）、HNSW（pgvector）与 Trigram 模糊匹配，在 ACID 事务内零外部同步实现**在线 SemDeDup 拦截**与 **RRF（倒数排名融合）**；DuckDB 在单机进程内直读 S3 Parquet 完成向量+全文清洗。 | 千万级业务库一体化去重、本地或中小规模（GB–TB 级）RAG 语料管线。 |
| **AI-Native 多模态引擎** | **Daft + LanceDB**<br>**Pixeltable**<br>**LOTUS** | **Daft**（Rust 向量化 SQL/DataFrame）流式解码图像/视频/PDF 并调度 GPU 推理，落盘至支持多模态 Blob + ANN + FTS 的 **LanceDB**；**Pixeltable** 以“表即管线”自动维护计算列与索引；**LOTUS** 在关系代数中引入 `sem_dedup`、`sem_join` 等语义算子。 | 图像/视频/PDF 多模态清洗与声明式语义数据流水线。 |

就算收口进了 SQL 引擎，基本约束也没变：直接对大表拿 `VECTOR_COSINE_DISTANCE` 做自连接，照样会撞上 \(O(N^2)\) 计算墙。所以线上做法还是前面那套漏斗思想，先用 ANN 向量索引（如 BigQuery `VECTOR_SEARCH`）把比对空间压小，再接下游聚类：

```sql
-- BigQuery 风格：用 ScaNN 向量索引替代 O(N²) 暴力自连接，召回高置信语义重复对
SELECT
  query.doc_id AS src_id,
  base.doc_id  AS dup_candidate_id,
  distance
FROM VECTOR_SEARCH(
  TABLE `prod.corpus_embeddings`, 'embedding',
  TABLE `prod.corpus_embeddings`, 'embedding',
  top_k => 10,
  distance_type => 'COSINE'
)
WHERE query.doc_id < base.doc_id
  AND distance < 0.05; -- 下游接 Recursive CTE 或分布式 WCC 聚类
```

![SQL 引擎融合全文检索与向量检索的四层混合去重漏斗](/images/diagrams/ai-sql-hybrid-dedup-funnel.svg)

不过顺着成本账算下去，**SQL + Vector Search 并不会取代 MinHash + LSH**，两者在生产里其实是上下游搭档。

原因很现实：你没法拿 Vector Search 去硬扛百亿篇原始网页爬虫。先不说把百亿网页全过一遍 Embedding 推理要烧掉多少 GPU 卡时，单是把十亿条 1536 维向量装进 HNSW 图索引，内存开销动辄就是数 TB 到数十 TB。相比之下，MinHash 不用跑神经网络，每篇文档只占 512 字节指纹。

所以两级联动才是最划算的分工。第一层交给 MinHash + LSH + 分布式 WCC（比如 NeMo Curator 或 Ray），用很低的成本先削掉 80% 以上的词面和模板冗余。第二层再落进 SQL/Lakehouse 或 Daft + LanceDB，结合全文与向量检索跑高精度 SemDeDup。这一层专门抓同义改写、翻译搬运、跨模态同款，以及在线 RAG 入库时的实时防重。

### 5.1 全链路视角：在 SQL 引擎中，Vector/Text Search 如何与 LLM 串成闭环？

如果把视野从去重放宽到企业 RAG、Agent 长期记忆和 AI-ETL 这些完整生产链路，格局会更清晰。SQL 引擎里的 Text Search（词法/BM25）、Vector Search（稠密语义/ANN）和 LLM（Embedding、Reranker 与生成模型）并不是三个孤立外挂。它们沿着“摄入索引 → 混合召回 → 精排生成 → 反馈写回”咬合在一起，构成一条完整流水线。

先看**摄入与双路索引**。原始工单、日志、合同或网页写进表（或 Object Table）之后，SQL 引擎在计算列或增量管道里调用 Embedding 模型（如 `ML.GENERATE_EMBEDDING` / `AI_EMBED`）算出向量。与此同时，同一张表上会同步维护三套结构：结构化列（租户、权限 ACL、时间戳、金额）、倒排全文索引（BM25 / Tantivy）和向量索引（HNSW / ScaNN / IVF-PQ）。词法索引死咬精确专有名词、错误码（比如 `ERR_504`）和商品 SKU，向量索引负责抓住同义改写和跨语言表达，两边正好补彼此的短板。

查询进来之后，进入**多路混合召回**。轻量级 LLM 或查询路由先把自然语言拆成结构化过滤条件、关键词和查询向量。在单条 SQL 的执行计划里，优化器把 `tenant_id`、权限和时间窗口直接下推到索引层，并行跑 Filtered Vector Search 和 Filtered Text Search。两路各自吐出 Top-K 候选后，BM25 分数和余弦距离的量纲不一样，没法直接相加。工程上通常改用 **RRF（Reciprocal Rank Fusion，倒数排名融合）**，按两路各自排名的倒数打分相加，稳妥地合出一个高召回集合。

双路召回跑在毫秒级，但双塔 Embedding 有个老毛病：查询和文档各自独立编码，缺少字句间的细粒度交互。所以接下来要把融合后的 Top-50 候选交给更精细但更慢的 **Cross-Encoder 重排模型（`AI_RERANK`）** 或生成式 LLM（`AI_GENERATE` / `sem_join`）。在 RAG 或 Agent 问答里，精排出的 Top-5 片段会和实时 SQL 算出的业务事实（如最新库存、客单价）拼在一起，生成带行级引用（Citation）的回答。而在语义去重、实体消歧或 AI-ETL 里，那些向量距离落在灰色区间（如 `0.05–0.15`）的边界样本对，也可以交给 LLM 做最终裁决或抽成结构化 JSON。

最后一步是**事务闭环写回**。LLM 产出的去重幸存标记、结构化标签、Agent 记忆摘要或人工反馈，直接写回同一张 ACID 表并增量刷新全文和向量索引，不再存在多套系统之间异步同步的空窗期。

下面这条贴近 Snowflake Cortex / BigQuery / Hologres 风格的声明式 SQL，把这四步接力放进了一次查询里：

```sql
WITH
-- 1. 词法召回：精准锁定错误码与专有术语（先过结构化租户与时间裁剪）
fts_top AS (
  SELECT doc_id, content,
         ROW_NUMBER() OVER (ORDER BY BM25_SCORE(content, 'ERR_504 checkout timeout') DESC) AS r_fts
  FROM prod.support_tickets
  WHERE tenant_id = 'acme' AND created_at >= CURRENT_DATE - INTERVAL '7' DAY
  LIMIT 50
),
-- 2. 向量召回：捕获“支付页卡死”“下单超时”等语义近义表达
vec_top AS (
  SELECT doc_id, content,
         ROW_NUMBER() OVER (ORDER BY COSINE_DISTANCE(embedding, AI_EMBED('checkout timeout issue')) ASC) AS r_vec
  FROM prod.support_tickets
  WHERE tenant_id = 'acme' AND created_at >= CURRENT_DATE - INTERVAL '7' DAY
  LIMIT 50
),
-- 3. RRF 倒数排名融合：把两路候选收敛为 Top-20
fused AS (
  SELECT COALESCE(f.doc_id, v.doc_id) AS doc_id,
         COALESCE(f.content, v.content) AS content,
         COALESCE(1.0 / (60 + f.r_fts), 0) + COALESCE(1.0 / (60 + v.r_vec), 0) AS rrf_score
  FROM fts_top f FULL OUTER JOIN vec_top v ON f.doc_id = v.doc_id
  ORDER BY rrf_score DESC
  LIMIT 20
)
-- 4. LLM 精排 + 归因总结：只对最精炼的候选调用昂贵的模型推理
SELECT AI_GENERATE(
  '基于以下工单归纳支付超时根因并输出引用 doc_id：' || STRING_AGG(doc_id || ': ' || content, '\n')
) AS root_cause_summary
FROM (
  SELECT doc_id, content
  FROM fused
  ORDER BY AI_RERANK('checkout timeout root cause', content) DESC
  LIMIT 5
);
```

### 5.2 为什么把“检索 + LLM”收口进 SQL 引擎？四大核心场景价值

很多人会问：以前用“Python 胶水代码 + 数仓 + Elasticsearch + 独立向量库”也能把这套流程串起来，干嘛非要折腾着收进 SQL 引擎？真把四套系统放到生产环境跑上半年，痛点就会一个接一个冒出来，而收口之后省下的恰恰是四笔硬账。

第一笔是**企业级权限和实时一致性**。企业落地 RAG 和内部 Agent 时，最让人提心吊胆的往往不是模型答得不够好，而是权限泄漏。某份薪酬或法务文档在主库里已经删掉或收紧了可见范围，外部向量库还没来得及同步，普通员工就能顺着问答把机密问出来。放进 SQL 引擎之后，行级权限控制（RLS）、RBAC 和 ACID 事务天然同时管着结构化字段、全文索引和向量索引，文档一删就立刻不可见，直接堵住了“幽灵数据”的口子。

第二笔是**打通结构化事实和非结构化语义的复合查询**。真实业务需求很少只是找“最相似的十段话”，更常见的是混合条件：比如找出最近 7 天内、年消费额超过 5 万美元的 VIP 客户，工单意思接近支付超时且包含 `ERR_504`，再按大区汇总根因。把这些条件放进同一个基于代价的优化器（CBO），引擎才能统一盘算先走关系裁剪还是先走索引，不用在应用层拉出几十万条无关向量再硬拼。

第三笔账直接写在**推理账单**上。对着千万行非结构化表全量调大模型，Token 费用和延迟都扛不住，把一堆噪声塞进 Prompt 还会把关键证据稀释掉（Lost in the Middle）。SQL 引擎用“结构化裁剪 → BM25 + ANN 混合召回 → RRF”挡在前面做漏斗，几毫秒内就能把 1,000 万行压成 5–20 条高信噪比证据再交给 LLM。这么一压，推理成本往往能砍掉 100×–10,000×（2–4 个数量级），模型幻觉也跟着往下掉。

最后一笔是**运维与存储总成本（TCO）**。把横跨数仓、ES、向量库和异步 CDC 同步链路的四套基础设施合回单一引擎、单一存储后，不仅少存 2–3 份拷贝，也省掉双写一致性的排查噩梦。数据工程师继续用熟悉的 SQL、视图和 Git CI/CD，就能一起迭代报表、语义去重、RAG 知识库和多模态 AI-ETL，原型到上线的周期短了不少。

### 5.3 从“检索”到“全生命周期”：数据管线与 SQL 引擎的六大深度结合面与边界

再往外看一层，如果放眼整个 AI 数据工程全生命周期（摄入、清洗、语料治理、模型编排到在线 Agent 进化），数据管线和 SQL 引擎的融合早已不止于混合检索，而是在六个方向同时推进：

1. **增量声明式管线（IVM 取代调度胶水）**：以前为了保持特征表和 Embedding 索引新鲜，得同时维护 Airflow、Spark 批处理和 Flink 流计算；上游只改几百行，下游一重算全量 Embedding 账单就爆。以 Snowflake Dynamic Tables、Hologres Dynamic Table、Databricks Lakeflow、RisingWave 为代表的增量视图维护（IVM），允许你只声明目标表 SQL 和刷新延迟（比如 `TARGET_LAG = '1 minute'`）。引擎自己盯住 CDC 增量，只对变更行触发 `AI_EMBED` 或清洗。
2. **多模态非结构化管线的表化统一**：借助 Object Table（BigQuery / MaxCompute / Snowflake）和多模态执行引擎（Daft + Lance / Pixeltable），对象存储里上亿张图片、视频和 PDF 被映射成带版本的元数据表（`uri`、`size`、`etag`）。优化器先做元数据裁剪，再按字节大小均衡分片（免得一个超大视频把单个 Worker 拉 OOM），最后流式惰性解码直接把 Tensor 送进 GPU 批推理，数据不用全量落盘。
3. **语义关系代数与 CBO 代价编排**：像 LOTUS、Palimpzest 和各云数仓的 `AI Functions`，正在把 `sem_filter`、`sem_join`、`sem_agg` 塞进代价优化器。这样做能放出三招：把廉价的正则/结构化过滤排到昂贵 LLM 之前的谓词重排；90% 简单样本走本地小模型、仅 10% 难例升旗舰大模型的级联路由；以及发往 vLLM/SGLang 前按共享文档前缀或 System Prompt 排序的批处理重排，直接拉高 Prefix KV-Cache 命中率。
4. **训练数据治理、配比回补与时间旅行审计**：结合开放湖仓（Iceberg / Delta / Paimon / Lance）的时间旅行和 SQL 窗口函数，用标准 SQL 就能写清多垂类配比、质量分分位数截断（`NTILE`），以及 FineWeb-2 式的 Rehydration 加权回补采样。评测集防污染（Decontamination）和可追溯的版权删数审计也能在同一套 SQL 里完成。
5. **特征工程与离线-在线一致性**：离线训练最怕不小心把未来发生的信息混进样本里（时间穿越）。现代 SQL 引擎原生的时序点查连接（`ASOF JOIN` / Point-in-Time Join）会严格按事件时间戳向回对齐最近的历史状态，再配合批流一体执行，同一份 SQL 就能管住离线训练和在线特征服务，消除两套代码的口径漂移。
6. **Agent 运行时轨迹与 RL 后训练闭环**：把 Agent 的多轮工具调用轨迹、延迟、可验证奖励（Reward）和长期记忆（Episodic Memory）直接落成 SQL 表。离线时用 SQL 筛出高失败率链路和高质量轨迹喂给 GRPO / RLVR 后训练，在线时再给 Agent 提供带租户和会话隔离的混合记忆检索。

| 管线环节 | 与 SQL 引擎结合的核心机制 | 核心工程收益 |
| :--- | :--- | :--- |
| **增量 ETL / 索引保鲜** | Dynamic Tables / 增量视图维护（IVM） | 仅重算变更行，消灭全量重算的 GPU/LLM 浪费 |
| **多模态预处理** | Object Table + 惰性流式解码（Daft / Lance） | 元数据下推、按文件大小防倾斜、零本地落盘 |
| **LLM 批量调用** | 语义算子 + CBO 谓词重排 + 模型级联 + 前缀排序 | 压低 10×–100× Token 成本，拉高 Prefix KV-Cache 命中 |
| **语料配比与审计** | Lakehouse Time-Travel + 窗口采样 + 血缘表 | 可复现训练快照、防评测污染、满足版权合规 |
| **特征工程** | `ASOF JOIN` + 批流一体 SQL | 消除时间穿越与离线/在线特征口径漂移 |
| **Agent 记忆与进化** | Trace 表化 + 混合检索 + RLVR 轨迹筛选 | 打通“线上运行 → 故障分析 → 后训练进化”闭环 |

话说到这儿，边界也得画清楚。拥抱 SQL 融合，并不代表要把所有计算都硬塞进数据库。超大规模的多轮迭代图算法（比如百亿边 WCC）、带任意代码沙箱的多步 Agent 控制流，以及分布式 GPU 模型训练（FSDP / Megatron），依然应该留在 Ray 或专用的图引擎与训练框架里。它们和 SQL 引擎之间，靠 Apache Arrow 零拷贝内存和开放表格式（Parquet / Lance / Iceberg）高速衔接、各管一摊，才是最稳妥的边界。

---

## 六、业务视角反思：为什么去重是 AI 时代 ROI 最高的“隐形基建”？

聊完哈希算法、分布式图计算和 SQL 优化器，最后跳出来从资源账和业务风险的角度看一眼：重兵投入 PB 级去重平台，真不是工程师的洁癖，它实打实牵着大模型商业成败的四根弦。

第一根弦是**算力经济学**。万卡 GPU 集群按小时烧钱，预训练的目标说到底是用有限 FLOPs 换尽量高的有效知识密度。原始网页语料里常有 30%–40% 的精确重复，模板类近似重复比例更高。对照前面 OpenAI 的实验——0.1% 的样本重复 100 次就足以让有效模型能力腰斩——前端花小钱跑一遍扎实的清洗去重，往往能帮下游万卡集群换出几倍的有效算力。

第二根弦是**版权合规与隐私防线**。商业模型碰上媒体版权诉讼，最致命的证据往往是模型逐字吐出了付费原文；在 B 端和海外业务里，包含个人隐私（PII）的镜像页一旦被模型背下来，麻烦会更大。模糊去重把逐字记忆概率压低一个数量级，再配上前面说的全链路血缘映射表（Lineage Audit），企业在面对监管审计或 GDPR“被遗忘权”删除请求时，手里才有能查、能删、能举证的抓手。

第三根弦是**评测榜单防污染**。团队靠 MMLU、GSM8K、HumanEval 这些基准做上线拍板，可互联网语料里混着大量被博客和代码仓二次搬运的变体题库。如果不做针对评测集的跨库模糊去重（Decontamination），内部评估很容易掉进“背题分数好看、线上体验拉垮”的坑里。

最后一根弦关乎行业转向：**从拼 Token 数量走向治理信息密度**。公开人类语料已经逼近存量天花板，接下来的竞争不再是谁塞进去更多万亿 Token，而是单位 Token 里装了多高的信息密度、各领域配比合不合理。不管是 FineWeb-2 的 Rehydration，还是多维 Survival Policy，都在把去重从一个粗暴的“删除过滤器”，改造成构建全库冗余图谱、动态调节代码、数学、多语言和多模态知识密度的数据调度层。

---

## 参考与基线说明

- 算法与学术文献：Rastogi et al., *Connected Components in MapReduce and Beyond* (2013)；Shrivastava & Li, *Densifying One Permutation Hashing via Rotation for Fast Near Neighbor Search* (ICML 2014) 与 Shrivastava, *Optimal Densification for Fast and Accurate Minwise Hashing* (ICML 2017)；Lee et al., *Deduplicating Training Data Makes Language Models Better* (ACL 2022)；Hernandez et al., *Scaling Laws and Interpretability of Learning from Repeated Data* (OpenAI, 2022)。
- 工业界公开项目与文档：Hugging Face FineWeb / FineWeb-2 技术报告、Cerebras SlimPajama 公开工程博客、AI2 Dolma 工具链与 LSHBloom 论文、NVIDIA NeMo Curator 官方文档（cuDF / Dask-GPU 模糊去重工作流），以及 Google BigQuery、Snowflake Cortex、PostgreSQL（pgvector / ParadeDB）、DuckDB、Hologres、StarRocks、Daft 与 LanceDB 的公开文档。
