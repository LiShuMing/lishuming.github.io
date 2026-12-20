---
title: 关于我
toc: false
tags:
  - 关于我
description: "关于 LiShuMing 与 Vipassana：十余年系统工程、数据库内核、AI Infra 与具身智能实验，以及行旅、阅读与器物随笔。"
---

你好，我是 [LiShuMing](https://github.com/LiShuMing)。

相比追逐短期概念，我更喜欢沿着论文、源码和可复现实验，弄清楚一个系统为什么这样设计、模块边界划在哪里，以及性能、复杂度与正确性之间做了怎样的取舍。

这座小站建于 **2013 年 11 月**。彼时我还在玉泉路与研究所里自学 Linux、Emacs、编译原理和《APUE》，顺带在图书馆翻《艺术的故事》《电影的故事》与原研哉的《设计中的设计》，把读书、观影、生活和毕业前的片段零零散散记了下来。随后的十年，精力几乎全部投入在工业界的数据库内核、查询优化器与大规模数据处理系统里，博客近乎停更。直到 2025–2026 年，重新把「动手做最小闭环实验」和「系统化写作」绑回一起，主线也自然从**数据库与分布式系统**延伸向 **AI Infra / 大模型系统**、**Coding Agent Runtime**，以及**具身智能系统（Embodied AI Systems）**。

技术之外，我依然写行旅、绘画、民艺器物与随笔——从十几年前读贡布里希、黑泽明，到近年逛西班牙美术馆与杭州西溪的古道具市集，看一只粗陶碗和看一段执行器代码其实共享同一种好奇：**剔除浮饰，看清事物原本的结构与来处**。早期（2013–2015）的旧文也原样保留，方便对照十余年来自己的变化。

## 当下关注（Now · 2026 冬）

- **AI Infra 与 Agent Runtime**：单机与集群推理的物理边界（KV Cache、GPU/Metal Kernel、RLVR 后训练），以及生产级 Coding Agent 的前缀缓存、上下文压缩、并发安全与多智能体编排。
- **具身智能系统（Embodied AI）**：两代 VLA 架构（OpenVLA 离散自回归 → LeRobot Diffusion / Flow Matching Action Chunking）、双系统频率解耦，以及高频率力控仿真与多模态轨迹数据底座。
- **数据库与跨语言工程底座**：增量物化视图内核、纯安全 Rust 列式执行器，以及跨 Python / Go / Rust / TypeScript 的零业务耦合工程微内核。

## 我在造什么与技术图解

除了写文章，我把长期验证的实验与系统沉淀在 **[项目与实验](/projects/)** 与 **[技术图解总览](/atlas/)**（全站 190+ 幅架构/定量图与交互视图）：

- **[Xlab](/projects/xlab/)**：多语言系统、数据库、AI Infra（`llm-system` / `llm-bench`）与具身智能（`vla-lab`）的机制实验总库与孵化场。
- **[Optd](/projects/optd/)**：Rust Columbia Cascades 查询优化器与严格类型化增量 SQL 物化视图引擎（`optd-incremental-sql`）。
- **[Vela](/projects/vela/)**：Apache Calcite / Substrait 前端 + 纯安全 Rust Arrow 列存 MVCC 分析引擎（含 Spill、Runtime Filter 与 Agent 原生端点）。
- **[Orion](/projects/orion/)**：自托管多 Agent 深度研究工作台（SQLite 状态机、SHA-256 不可变证据收据、独立 Peer Review 与 A2A v1.0）。
- **[Lentica](/projects/lentica/)**：本地优先的多模态个人照片与文档检索工作台（CLIP/BGE + RRF + 本机 Qwen-VL）。
- **[Norma](/projects/norma/)**：面向个人多语言工程的统一开发标准（9 语言基线）与跨 Python / Go / Rust / TypeScript 零业务耦合基础微内核。

## 建议阅读路径 {#建议阅读路径}

{{< reading-routes >}}

系统查阅论文与书单，可参考[数据库阅读清单]({{< ref "posts/2025-08-09-database-reading-list.md" >}})与[数据库 67 篇经典论文精读总纲]({{< ref "posts/2026-10-22-database-papers-source-reading.md" >}})。想顺着执行器底层细节继续深挖，还可以看[动态过滤怎样穿过外连接]({{< ref "posts/2026-08-24-dynamic-filter-outer-join.md" >}})与[现代硬件如何重塑数据库编程范式]({{< ref "posts/2026-11-19-hardware-evolution-and-database-programming-paradigms.md" >}})。

## 关于本站

站名 **Vipassana** 取自巴利语「清晰地看见」；全站作者署名统一为 **LiShuMing**，使用 Hugo 构建并托管于 GitHub Pages。所有技术文章尽量保留硬件环境、开源代码锚点、可复现脚本与适用边界，方便后续检验与讨论。

如果这里的某篇文章或实验对你有帮助，或者你发现了错误与不同看法，欢迎交流。

## 联系方式与过往足迹

**当前活跃**
- [GitHub：LiShuMing](https://github.com/LiShuMing)
- [X：@Ming_Paradise](https://x.com/Ming_Paradise)
- [邮箱：lism2013@hotmail.com](mailto:lism2013@hotmail.com)
- [RSS 订阅](/index.xml)

**早期社区与书影足迹**
- [豆瓣（Douban · 书影记录）](https://www.douban.com/people/iDonCorleone/)
- [知乎（Zhihu）](https://www.zhihu.com/people/11-89-66-30-50-71)
- [博客园（Cnblogs）](https://www.cnblogs.com/sansan)
- [简书（Jianshu）](https://www.jianshu.com/u/689be58a4c70)
- [微博（Weibo）](https://weibo.com/u/2695101071)
