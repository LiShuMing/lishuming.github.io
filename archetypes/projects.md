---
title: "{{ replace .File.ContentBaseName "-" " " | title }}"
weight: 60
date: {{ now.Format "2006-01-02" }}
lastmod: {{ now.Format "2006-01-02" }}
description: "项目简介（用于 SEO meta description）。"
topic: "研究方向"
question: "项目要解决什么具体问题？"
positioning: "一句话概括项目类型和定位。"
feature: "简述最能区分该项目的能力或做法。"
tagline: "一句话说明这个产品解决什么核心问题。"
category: "分类（如：数据库内核 / AI Agent / 本地工具）"
repo: "https://github.com/LiShuMing/{{ .File.ContentBaseName }}"
license: "Apache-2.0"
stack:
  - Rust
highlights:
  - "核心能力 1"
  - "核心能力 2"
  - "当前验证或实现亮点"
related_posts: []
#  - title: "关联博客文章标题"
#    path: "posts/2026-xx-xx-slug.md"
#    note: "可选的一句导读"
releases:
  - version: "v0.1.0"
    date: "{{ now.Format "2006-01-02" }}"
    commit: ""
    summary: "首个里程碑简介"
    changes:
      - "新增能力说明"
---

## 产品定位

说明这个项目从什么工程痛点出发、面向什么场景、为什么值得单独做一个个人产品。

## 核心功能与架构

拆解主要模块与数据/控制流，让读者快速建立系统心智模型。

## 当前实现程度与边界

| 维度 | 当前状态 | 说明 |
| --- | --- | --- |
| 核心主路径 | 已实现 | ... |
| 演进方向 | 进行中 | ... |
| 当前边界 | 非目标 / 暂未支持 | ... |
{.project-status}
