# Retrieval · 鉴权与混合检索

范围为 P0-04、P0-05、P0-07/08 的召回侧。提供搜索 API，以及 Chat 和 Agent 的统一授权检索用例。

| 子功能 | 开发要求 |
| --- | --- |
| 查询归一 | 文本归一、显式库范围。图像问题使用 Chat 提供的 OCR/VL 文本。向量查询和入库均使用 BGE-M3 1024 维文本向量 |
| 检索与投影 | pgvector 和 pg_search 各取初始 Top 30。按启用状态、代次和 ACL 在查询中限制候选。图谱只交候选标识，按 PostgreSQL 当前状态核验后合并 |
| 融合与重排 | RRF 初始 k=60、向量/关键词权重 0.7/0.3，按来源切片去重，加上图谱独有候选后最多重排 60 条，返回 Top 10。重排失败使用 RRF 顺序 |
| 受限与来源 | 独立探测只返回布尔。授权结果带文档、切片、正文和定位。受限标题、数量、正文、授权条件不得进入用户响应、重排或 Prompt |

**数据归属。** Retrieval 管向量与全文索引投影。索引记录引用 `document_id + generation + chunk_id`，索引重建和删除按代次幂等。查询所需的文档、资产和授权真值分别来自 Knowledge 和 IAM。

**入口与依赖。** `POST /api/v1/search`；`search_evidence` 返回 [SearchEvidence](integration.md)，`stage_generation_index` 供 Ingest 调用。依赖 Knowledge、IAM、图谱候选接口、BGE-M3 与 DashScope TextReRank。先用真实 PostgreSQL 校验 ACL、中文分词、向量索引和 RRF。

**验收。** 双路候选可独立命中，融合无重复；模型请求抓取中无受限正文；指定越权库不会扩大检索范围；重排超时仍可回答并产生可观测降级；10 并发检索加权限过滤 P95≤1 秒。切片 S05、S09、S11a/b、S12。

[返回模块索引](README.md) · [实现切片](delivery.md)
