# WeKnora 仿制平台 V1 详细设计

| 项目 | 内容 |
|---|---|
| 对应 PRD | [V1 PRD](v1-prd.md) |
| 版本 | v1.3 |
| 日期 | 2026-12-28 |
| 说明 | 本文是实现设计建议，不替代 PRD；`R-xx` 已随 PRD v1.2 全部关闭 |
| 配置样例 | [v1.config.example.yaml](v1.config.example.yaml) · [v1.env.example](v1.env.example) |

## 1. 总体架构

采用**模块化单体 + 独立 Worker 进程**。V1 为单企业、单机、私有化部署，不引入多租户和横跨多个企业实体的隔离。

```text
浏览器（Vue 3 控制台）
        │ REST + SSE
        ▼
FastAPI API 服务 ───────────────┐
        │                       │
        ├─ PostgreSQL           ├─ Redis
        │  ParadeDB：业务表、     │  队列、缓存、发布订阅、锁
        │  pgvector、BM25        │
        ├─ Neo4j（知识图谱）     ├─ 本地文件目录
        └─ LangChain ChatModel ─┴─ Qwen API / DeepSeek API
                                   （本地 Qwen 仅预留接口）
        ▲
        │
后台 Worker / Scheduler
  文档解析、OCR、切片、Embedding、索引同步、图谱抽取、
  FAQ 挖掘、知识缺口聚合、FAQ 缓存刷新、自动化、
  LangGraph Agent 运行与 checkpoint
```

### 1.1 运行单元

| 运行单元 | 职责 |
|---|---|
| `frontend` | Vue 3 + TypeScript + Vite 控制台；ECharts 看板；SSE 客户端 |
| `api` | FastAPI 路由、JWT/RBAC、数据权限判定、RAG/Search API、查询状态 |
| `worker` | Celery Worker，按队列区分文档、索引、FAQ、图谱、自动化、Agent 任务；CPU/IO 密集任务不阻塞 API 事件循环 |
| `scheduler` | Celery Beat 或独立调度进程；周期任务入队；不直接执行长任务 |
| `postgres` | ParadeDB PostgreSQL；唯一业务事实源，同时提供 pgvector 向量与 pg_search BM25 |
| `redis` | Celery broker/结果通知、FAQ 快速缓存、SSE 跨连接事件、缓存失效标记、短锁 |
| `neo4j` | 实体、关系及其来源证据 |

**V1 不部署 Qdrant、Elasticsearch、Langfuse、ClickHouse、MinIO、MCP。** 文件先使用本地挂载盘；后续需要时可替换对象存储适配器。Qwen/DeepSeek、DashScope Rerank/OCR/VL 是外部模型依赖；不可用时功能应给出可理解错误，不影响已入库文档。MCP 留待后续版本。

### 1.2 LangChain / LangGraph 替换边界

- **LangChain**：负责 Qwen/DeepSeek 的 ChatModel 适配、Prompt 模板、Tool 绑定、消息转换、回调与流式输出。统一使用其模型抽象，不再自建厂商 HTTP 协议层。
- **LangGraph**：负责 Agent 的 `StateGraph`、模型/工具循环、条件路由、人工审批中断与恢复。使用官方 Postgres checkpointer，`thread_id` 与业务 `agent_runs.id` 一致。
- **保留的自研薄层**：鉴权、四维数据权限、检索与 RRF/Rerank、工具风险分级、审批人校验、Token/迭代/工具超时控制、重复调用检测、业务审计。这些不是 LangChain/LangGraph 自动提供的能力。
- 不使用 LangChain Retriever 替代受鉴权的 SQL 检索链路；不把向量权限过滤交给框架的 in-memory retriever。

## 2. 核心数据模型

所有表使用 UTC 时间保存，展示按用户时区转换；主键使用内部 ID。下表是领域模型，字段以实现时迁移为准。

| 领域 | 主要实体 | 关键字段/约束 |
|---|---|---|
| 组织权限 | `departments`、`users`、`roles`、`permissions`、`user_roles`、`role_permissions` | 部门 `parent_id` 构成树；用户只有一个 `dept_id`；角色与菜单/按钮/API 权限多对多 |
| 知识管理 | `knowledge_bases`、`categories`、`documents`、`chunks`、`document_assets` | 文档是知识单元；`documents.status`、`enabled`、`active_index_generation`、`folder_path`；切片含 `content`、`chunk_index`、`source_locator` |
| 数据权限 | `document_permissions` | `document_id, scope_type(global/department/role/user), scope_id`；`global` 的 `scope_id` 为空 |
| 检索索引 | `embeddings` | `chunk_id/asset_id`、`source_type`、`embedding halfvec`、`dimension`、`embedding_model`；BM25 索引建在可检索文本列上 |
| 导入任务 | `import_batches`、`ingest_jobs` | 文件路径、状态、尝试次数、错误原因、开始/结束时间；单项失败不改变整批成功项 |
| 会话与问答 | `conversations`、`messages`、`message_citations` | 会话归属用户；消息记录角色、内容、模型、Token；引用关联切片 ID |
| 审计 | `qa_audit_logs`、`operation_audit_logs` | 单次问答审计字段；功能/数据权限操作审计；保留 90 天 |
| FAQ | `faq_clusters`、`faq_candidates`、`faqs`、`faq_sources` | 候选状态、频次、标准答案、置信度；FAQ 与来源文档多对多 |
| 知识缺口 | `knowledge_gaps`、`gap_occurrences`、`knowledge_tasks` | 问题文本、部门、频次、最高分、建议分类、状态、关联任务 |
| 图谱映射 | `graph_entities`、`graph_evidence` + Neo4j 节点/关系 | 实体/关系 ID 与来源文档、切片、抽取版本的映射；业务真值仍可由文档重建 |
| Agent 运行时（LangGraph） | `agent_runs`、`agent_audit_logs`、`approvals`，以及 LangGraph 官方 checkpointer 表 | `agent_runs.thread_id` 对应 LangGraph thread；`agent_runs` 是状态投影；step/tool 事件由回调写入审计；checkpoint 表由 `langgraph-checkpoint-postgres` 管理 |
| 自动化 | `automations`、`automation_runs`、`automation_schedules` | 拥有者、一次性/周期、下次执行、暂停状态、运行结果 |

### 2.1 文档更新与索引代次

V1 不做可回滚版本，但文档重新上传仍需要一个内部 staging 代次：

1. 同一 `document.id` 写入新的 `index_generation`；
2. 新切片、Embedding、图谱证据处于非 active 状态；
3. 全部成功后在事务内切换 `active_index_generation`，旧的 active 数据被清理；
4. 新代次失败时保留旧 active 索引，文档显示失败状态并可重试。

这样既满足“原地更新、无历史版本”，又不会在重解析中丢失当前可检索内容。BM25 与向量数据都从同一 `chunks/embeddings` 生成，不再维护独立的双索引同步链路。

## 3. 鉴权设计

### 3.1 用户上下文

每个受保护请求解析 JWT 后得到：

```text
user_id, direct_department_id, role_ids, is_system_admin, is_knowledge_admin,
department_descendants（按需从部门树计算）, permission_version
```

`system_admin`、`knowledge_admin` 可直接读全部知识文档，但仍必须有相应功能权限；普通用户没有数据旁路。

### 3.2 四维数据权限

文档可读条件：

```text
document.enabled = true
AND (
  document 存在 global 授权
  OR document 存在 department 授权，且授权部门属于用户直属部门及其所有下级
  OR document 存在 role 授权，且角色与用户角色集合相交
  OR document 存在 user 授权，且授权用户为当前用户
)
```

授权对象为文档，切片不单独存权限。权限变更通过 `permission_version` 递增使查询缓存失效；**不得让权限变更后超过下一次请求仍使用旧权限**。未确认前，V1 可不缓存完整 allowed 集合，直接在 SQL 中判定，以正确性优先。

### 3.3 检索鉴权与受限提示

将权限谓词下推到候选查询，确保无权正文不被加载到模型 Prompt。同时执行一次受限候选存在性检查，仅返回布尔值，用于决定是否显示统一提示：

```text
存在满足本轮检索条件、但用户不可读的候选 → restricted_exists = true
restricted_exists = false 且没有可读候选 → 正常“未找到”
```

响应只允许出现以下通用提示：**“部分参考资料因权限受限无法展示”**。不得返回受限文档标题、数量、授权部门/角色、正文或引用。检索审计只记录内部单元 ID 供有权限的审计人员使用，不向普通用户展示。

查询时的知识库范围先校验权限；可选知识库列表由“至少含 1 篇启用且当前用户可读文档”推导，列表外的知识库 ID 不进入检索。若本轮只命中受限内容，不写入知识缺口池。

### 3.4 FAQ 权限

FAQ 关联 `faq_sources` 多条文档。只有当前用户对**全部关联来源文档**都有读取权时，FAQ 才可被命中；否则按未命中处理。权限检查必须在 FAQ 缓存命中前执行，不能先把标准答案返回后再判断来源可见性。

## 4. 检索与问答链路

### 4.1 向量与 BM25

- PostgreSQL 启用 `vector`、`pg_search`、`pg_trgm` 扩展。
- Embedding 固定使用本地 `BAAI/bge-m3`（1024 维）；路径、设备和 FP16 分别取 `BGE_M3_PATH`、`BGE_DEVICE=cuda:0`、`BGE_FP16=True`。
- `embeddings.embedding` 使用 `halfvec`；每种向量维度建立对应的 HNSW 余弦索引。
- BM25 使用 `USING bm25` 索引，正文使用适合中文的分词配置（当前设计参考 `chinese_lindera`）；具体分词器在实现前验证。
- 查询 Embedding 与入库 Embedding 必须使用同一模型/维度；模型切换时建立新维度或新模型代次并重建索引。
- 两路各自取候选，应用层执行 RRF（排名融合），再按 `chunk_id` 去重；不得直接比较向量分数和 BM25 原始分数。
- 初始配置参考 WeKnora：`chunk_size=512` 字符、`chunk_overlap=80`；向量/关键词各取 Top 30；`vector_threshold=0.2`、`keyword_threshold=0.3`；RRF `k=60`、权重 0.7/0.3；Rerank 取 Top 10、阈值 0.3，最多重排 60 条融合候选；其余参数均可配置。
- Rerank 调用 DashScope TextReRank 的 `qwen3.7-text-rerank`，地址由 `RERANK_BASE_URL` 提供；Rerank 失败时回退到 RRF 顺序并记录日志，不阻断问答。

### 4.2 数据流

```text
用户问题
  → [可选] 读取当前会话历史
  → 查询向量 + BM25 候选
  → 数据权限过滤/受限候选布尔检查
  → RRF 融合、去重、可选 Rerank
  → 仅把通过鉴权的分块拼入 Prompt
  → Qwen/DeepSeek 流式生成
  → SSE 返回增量 + 引用 + 受限提示
  → 保存消息、引用、问答审计、Token 与耗时
```

### 4.3 问答与模型适配

- 模型适配器统一接口：`chat_stream()`、`is_available()`、`get_model_info()`；供应商实现为 Qwen API、DeepSeek API。
- 本地 Qwen 仅实现一个可配置的接口占位（用户选择 C），未配置时不进入可选列表，也不得伪装为已可用模型。
- 系统管理员配置默认模型、API 地址/密钥和模型名；用户可在会话中选择 Qwen 或 DeepSeek，实际模型逐消息记录。
- 外部 API 请求仅包含用户问题、系统提示、必要会话历史和已鉴权片段；不发送权限受限内容。按确认不做额外 PII 脱敏。
- 同模型失败最多重试 1 次，退避 2 秒；仍失败返回可理解的错误，保留用户输入与会话上下文，不自动切换到另一家模型。初始超时：连接 10 秒、流式无输出 120 秒、单次总超时 300 秒；可配置。
- SSE 事件至少定义：`start`、`delta`、`citation`、`restricted`、`error`、`done`；前端按事件增量渲染，断线后可重试或重新获取已保存消息。

### 4.4 引用卡片

每个引用至少返回 `document_id`、`title`、`chunk_id`、`source_locator`（页码/章节/字符位置等可用信息）、片段正文。前端可就地打开原文定位；引用只来自通过鉴权的切片。

## 5. 文档导入、OCR 与图谱

### 5.1 导入状态机

```text
queued → parsing → chunking → embedding → indexing → ready
                     ↘ 任一步失败 → failed（自动重试 1 次后可手动重试）
```

导入限制沿用 PRD：单文件≤50 MB，单批≤50 个文件，单 PDF≤200 页；批量中每个文件独立记录状态，互不阻塞。文件夹导入需要保存相对目录路径并保留层级。

处理顺序建议：

1. 文件校验、哈希、保存原文件与元数据；
2. PDF/Word/TXT/Markdown 提取文本；扫描 PDF 与 JPG/PNG 走 OCR 和图片处理；
3. 清洗、分块和元数据生成；
4. 使用约定 Embedding 模型批量向量化；
5. 写入 `embeddings` 的向量列与 BM25 文本索引；
6. 触发实体关系抽取（知识图谱是 V1 P0，见 PRD P0-08）；
7. 切换到新 active generation，记录审计。

**OCR 与图片召回**：图片/扫描页保存原文件引用、OCR 文本、VL 描述和所属文档权限。已确认使用阿里云百炼 **Qwen3.5-OCR** 和 **qwen3-vl-plus**。BGE-M3 是文本 Embedding，V1 采用“OCR + VL 描述 → 文本分块 → BGE-M3 向量”的图片内容召回，支持文本检索图片描述；像素级以图搜图不纳入 V1。所有图片结果继承来源文档权限。

### 5.2 图谱

- Neo4j 节点：实体、关系；与 `document_id`、`chunk_id`、抽取批次建立证据链。
- 图谱抽取结果必须具备来源，可重建；删除或停用文档时移除其图谱证据，不能继续返回旧关系。
- 查询实体时先校验用户对来源文档的权限，再返回关系与来源切片；与普通检索结果合并时同样保留来源卡片。
- V1 已确认仅做实体/关系抽取与实体检索，不做社区摘要、全局主题报告；实体/关系 schema 与提示词在实现阶段确定。

## 6. FAQ 与知识缺口

### 6.1 挖掘与状态

FAQ 挖掘和知识缺口聚合由可配置的周期任务或管理员手动触发。流程：

```text
问答日志 → 问题向量/文本聚类 → 阈值判定 → FAQ 候选 → 人工审核
→ 发布 → FAQ 库 + 缓存；驳回 → 不发布
```

候选至少有 `pending / published / rejected` 状态。初始默认：时间窗口 30 天、同簇频次≥5、问题向量余弦相似度≥0.85；FAQ 缓存 TTL 24 小时；缺口阈值取融合重排后的最高 Rerank 分<0.3。全部在设置中可配，测试后调优。

### 6.2 FAQ 缓存

- 发布/编辑 FAQ 后刷新或失效缓存；使用内容版本或权限版本避免 stale cache。
- 缓存命中前先做四维权限及全部来源文档权限校验。
- 命中直接返回标准答案，不调用 LLM；返回体保留 FAQ ID、来源和版本、命中标记。
- FAQ 缓存先做规范化问题（去首尾空白、全半角归一、忽略大小写和尾部标点）的精确匹配，再做 BGE-M3 语义匹配：Top 3 且余弦≥0.90 命中；缓存命中延迟按 NFR-04 验证。

### 6.3 知识缺口

只统计鉴权后的结果：无可用切片或相关度低于配置阈值时创建缺口事件。仅有受限候选时不算缺口。缺口按问题相似度/文本聚类聚合频次，并保存部门、最高分、首次/最近时间；管理员可转建知识补充任务。

## 7. Agent Harness（LangChain + LangGraph）与自动化

### 7.1 运行时与工具

V1 **不再自研 ReAct 主循环、消息/工具协议与运行 checkpoint 状态机**，改为组合使用：

- `langchain`：ChatModel、Prompt、Tool 绑定、消息转换与流式回调；
- `langchain-openai`：通过各自兼容的 base URL 调用 Qwen API、DeepSeek API；
- `langgraph`：`StateGraph` 负责 Agent 节点、工具节点、条件路由和循环；
- `langgraph-checkpoint-postgres`：Agent 状态持久化、服务重启恢复、人工审批中断恢复。

实施时将框架版本写入 `requirements.lock` 并锁定，LangGraph 升级必须跑审批/恢复集成测试。**框架抽象只替代编排，不替代数据权限和业务风控**：自研薄层仍包含四维鉴权、工具风险判定、Schema 校验、审批人校验、预算/超时、重复调用检测与审计。

Graph 结构建议：

```text
START → prepare → model → policy_guard ──只读工具──→ tools → model
                            │
                            └─需审批/中断─→ approval（LangGraph interrupt）
                                              │批准
                                              └────→ tools → model
model 自然结束 → finalize → END
```

`thread_id` 使用 `agent_runs.id`；图的 state 至少包含 `messages`、用户/会话引用、迭代计数、Token 用量、待处理工具调用；不保存明文 API Key。`agent_runs` 是面向 API/UI 的状态投影（`queued / running / waiting_approval / completed / failed / cancelled`），真正可恢复的执行状态由 LangGraph checkpointer 保存；`agent_audit_logs` 从 LangChain 回调与节点边界写入，不另建一套步骤状态机。Checkpoint 会包含对话片段和工具结果，沿用 90 天会话数据策略，随 run 过期删除。

V1 的工具集合以只读知识能力为主：`search_knowledge`、`read_document`、图谱实体检索。每个工具使用 LangChain Tool 包装 Pydantic 参数模型，实际调用经过鉴权的业务服务；数据权限由服务内部判定，不能依赖提示词。技能脚本、Shell、沙箱、浏览器和 MCP 工具不在 V1；内置写/破坏性工具的审批路径可用测试工具验收。

初始默认：最大迭代 10（硬上限 100）、上下文 200,000 Token、保留最近 20,000 Token、单次运行 Token 预算 200,000、单轮输出上限 4,096 Token、单工具超时 60 秒、工具输出上限 24,000 字符；连续 3 轮重复调用先提示，6 轮后停止调用工具。LangGraph 自身的递归限制作为硬保护，不与业务迭代计数的语义混用。

### 7.2 审批

- 工具元数据标注 `read / probe / write / destructive` 风险类别；写/破坏性工具进入 `policy_guard` 后先落 `approvals` 业务记录，再通过 LangGraph `interrupt()` 挂起图。
- 审批 API 校验当前登录用户、角色、任务归属与过期时间；通过后用 `Command(resume=...)` 恢复同一 `thread_id`。挂起前不得执行工具；批准后只执行一次并记录结果。
- 拒绝后把结果返回给 Agent 使其改路或结束；结果不确定的外部写操作不得自动重放。
- 审批单与 LangGraph checkpoint 都在 PostgreSQL 持久化，服务重启后可查询和继续；审批等待不消耗执行预算。
- 审批中断后 Worker 立即释放，不阻塞进程；批准/拒绝通过新任务恢复同一个 LangGraph `thread_id`。
- **LangGraph 的 interrupt 不是权限系统**：谁可以批准、能否重复批准、参数是否被篡改，仍由业务审批层校验并审计。

### 7.3 自动化

自动化以创建者身份运行，使用当前仍有效的资源权限；保存一次性或周期计划及每次 `automation_runs`。调度器只负责到期入队，任务执行以创建者上下文启动一个 LangGraph thread，审批中断/恢复与人工 Agent 使用同一套图与 checkpointer。初始默认（参考 WeKnora）：最小周期 5 分钟；时区 Asia/Shanghai；错过执行跳过；重叠执行跳过；单次超时 30 分钟（上限 4 小时）；审批等待 24 小时；每空间≤100 个任务、每进程≤4 个并发、保留最近 200 条运行；连续失败 3 次自动暂停；站内通知；V1 默认仅系统管理员可创建。

MCP 已确认后置到后续版本，V1 不注册 MCP 工具、不创建 MCP 表/页面/API。

## 8. 接口与前端实现边界

### 8.1 API 分组（概要）

| 前缀 | 功能 |
|---|---|
| `/api/v1/auth`、`/api/v1/users`、`/api/v1/departments`、`/api/v1/roles` | 登录、组织、角色和功能权限 |
| `/api/v1/knowledge-bases`、`/api/v1/documents`、`/api/v1/chunks` | 知识库、文档、切片、导入状态、数据权限 |
| `/api/v1/search`、`/api/v1/chat`、`/api/v1/conversations` | 检索、SSE 问答、模型选择、历史会话 |
| `/api/v1/faqs`、`/api/v1/faq-candidates`、`/api/v1/knowledge-gaps` | FAQ 审核发布、缓存状态、缺口和补充任务 |
| `/api/v1/dashboards`、`/api/v1/audit` | 指标和单次问答审计 |
| `/api/v1/graph`、`/api/v1/automations` | 图谱、自动化 |
| `/api/v1/models`、`/api/v1/settings` | 模型配置、阈值和系统参数 |

接口应统一输出错误结构、请求 ID、权限错误码；所有查询端点执行功能权限和数据权限校验。详细 JSON schema 在 API 实现时随 OpenAPI 输出，不放进 PRD。

### 8.2 前端信息架构

- `/login`：登录
- `/knowledge`、`/knowledge/:id`：知识库、文档台账、导入抽屉、切片编辑、四维权限弹窗
- `/chat`、`/chat/:sessionId`：SSE 对话、历史侧栏、模型切换、引用卡片、权限受限提示、建议问题
- `/faq`、`/faq/published`、`/gaps`：候选审核、已发布 FAQ、知识缺口及转建
- `/dashboard`：ECharts 指标与趋势
- `/organization`、`/settings`：部门树、用户、角色权限树、模型、阈值、自动化配置

按钮与路由都使用权限标识；后端是最终鉴权点。普通用户不能打开管理页面或读取他人会话。前端 E2E 测试可使用 Playwright；**这不等于启用 Agent 浏览器自动化功能**。

## 9. 非功能验证与安全

### 9.1 验证方式

- 导入性能：准备一份 10 MB 文本型 PDF，在验收环境重复上传 10 次，记录上传至 `ready` 的时间。
- 检索/并发：使用 k6/Locust 等以 10 个在途问答并发执行≥100 次，统计检索+权限过滤 P95；同时记录 LLM 首字 P95。
- FAQ 缓存：对同一已发布 FAQ 发起≥100 次请求，断言 P95≤500 ms 且 LLM 调用计数为 0。
- 看板：写入已知数量的问答/命中/引用日志，触发聚合后≤5 分钟核对数值。
- 备份恢复：执行每日备份，按演练流程恢复到空环境并验证 RPO/RTO。
- 安全负向用例：覆盖未登录、停用用户、无功能权限、四维数据权限每种不命中、越权知识库、FAQ 多来源、越权引用等场景；断言无权内容在 Prompt、引用和回答中均不出现。
- Agent 审批恢复：运行触发写工具审批后重启 API/Worker，再批准并恢复同一 `thread_id`；断言重启前无副作用、恢复后只执行一次、审计完整。
- 可用性按自然月（Asia/Shanghai）统计；已公告的计划维护窗口不计入。

### 9.2 安全基线

- 密码只保存哈希；JWT 过期/停用用户失效；仅管理员可管理用户与权限。
- 数据权限判定每次从有效身份与权限版本计算，不信任前端传入的身份、部门、角色或知识库范围。
- 外部 LLM 内容仅限已授权上下文；不得将未授权文本写入日志上的对外调用字段。
- 会话原文仅本人可见；管理员看板使用聚合数据；FAQ 挖掘使用去标识化日志（仅保留必要聚类文本）。
- 审计与业务日志至少保留 90 天（配置可调）；不得在日志中明文保存 API Key、密码等凭证。

## 10. 后续扩展接口

V1 需保留以下扩展点，避免后续重写核心：

- LangChain ChatModel 适配器：增加本地 Qwen 推理、更多模型和 Langfuse 观测（通过 callback 接入）。
- `Retriever` 接口：当前由 PostgreSQL 的向量/BM25 实现，后续可接其他检索引擎。
- LangChain Tool + LangGraph 子图：后续加入技能、沙箱、浏览器和多 Agent 工具。
- LangGraph 子图与 checkpointer：后续加入多 Agent 协作、DuckDB Worker、Wiki 生成任务。
- `ContentDeriver` 任务链：后续挂接 Wiki 自动生成、更多富化和音视频转写。
- 对象存储适配器：后续从本地文件切换到 S3/MinIO。

## 11. 默认值、已关闭问题与待确认项

初始默认值、原 Q-01～Q-14 的关闭结论及 R-01～R-05 的处理结果见 [PRD 第 7 节](v1-prd.md#7-初始默认值已关闭问题与待确认项)。截至 2026-12-28 无未决需求；密钥仅存放在本机 `.env`，不进入版本控制或设计文档。
