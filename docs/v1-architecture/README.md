# knowledge_manager V1 项目架构总纲

| 项目 | 内容 |
| --- | --- |
| 日期 | 2026-12-28 |
| 状态 | PRD v1.3 架构修订，实施验证见 §9 |
| 需求来源 | [PRD v1.3](../v1-prd.md)、[详细设计](../v1-detailed-design.md)、[默认配置](../v1.config.example.yaml)、[环境变量样例](../v1.env.example) |
| 配套图 | [架构与流程源文件](v1-architecture.drawio) · [分层架构总览](#分层架构总览) · [导入](ingest.drawio.png) · [问答](qa.drawio.png) · [FAQ 与知识缺口](knowledge-loop.drawio.png) · [自动化与 Agent](agent.drawio.png) |
| 实施契约 | [目录、Web 与数据库接口设计](../v1-interfaces/README.md) · [OpenAPI](../../contracts/openapi.v1.yaml) · [SSE 事件](../../contracts/sse.v1.schema.json) |

## 分层架构总览

![分层架构总览](architecture.drawio.png)

| 层 | 放什么 | 负责什么 |
| --- | --- | --- |
| **访问端** | Vue 3 Web 控制台 | 为用户提供知识维护、问答、组织配置和运营页面 |
| **接入层** | NGINX、FastAPI 路由与请求依赖（`api/`） | 托管前端、反向代理、REST / SSE、JWT 认证、请求校验和统一错误 |
| **应用层** | 登录和组织管理、知识维护与导入、RAG 问答、FAQ 和知识缺口、运营、自动化及 Agent 审批用例 | 按一个用户动作组织权限检查、服务调用、事务和结果 |
| **服务层** | 身份与文档 ACL、文档与索引管理、混合检索和重排、图谱、FAQ 匹配、模型调用、Agent 工具与审批规则 | 提供 API 和 Worker 都能调用的业务能力。Chat 与 Agent 共用 LangChain ChatModel |
| **异步任务层** | Celery Beat、Redis 队列、Celery Worker（`workers/`） | 定时触发、提交/消费任务、失败重试。执行解析、OCR、索引与图谱构建、FAQ 挖掘、统计汇总，以及 LangGraph Agent 执行与审批恢复 |
| **基础设施层** | ParadeDB PostgreSQL、Redis、Neo4j、本地文件卷、BGE-M3、外部模型 API | 支持业务数据、向量和 BM25 检索、LangGraph 检查点、缓存、图谱投影、原件存储、向量化与推理 |

**在线看一条请求。** 浏览器发出问答 → NGINX / FastAPI → 问答用例 → 按权限检索与重排 → LangChain 调用 Qwen 或 DeepSeek → SSE 返回。

**后台看一项作业。** 上传或计划触发 → 记录作业并经 Redis 投递 → Celery Worker 调用业务服务 → 将导入结果、Agent 检查点或运行状态写回 PostgreSQL，由前端查询进度。

这是逻辑分层。FastAPI 与 Celery Worker 是同一 Python 项目的两个入口，应用用例和服务在代码中复用。Redis 作为基础设施提供队列，Celery 在异步任务层使用它。部署与进程关系见 §2，具体目录见 §3。

## 1. 目标、范围与外部参考

单企业、单机、私有化部署。交付从文档维护、四维授权、混合检索和 AI 问答，到 FAQ 审核、知识缺口处理和运营审计的闭环。图片内容召回、实体关系图谱、自动化和最小 Agent Harness 均为 P0。延后能力沿用 PRD §1.2 与 §6。

| 约束 | V1 基线 |
| --- | --- |
| 用户与数据 | 近 30 天活跃用户 ≤200、知识单元 ≤20,000、原始文件 ≤100 GB、峰值在途问答 ≤10 |
| 导入 | 50 MB/文件、50 文件/批、200 页/PDF；无拥塞的约定环境中 10 MB 文本 PDF 上传至可检索 ≤60 秒 |
| 响应 | 检索加鉴权 P95 ≤1 秒（10 并发）；FAQ 命中 P95 ≤500 ms、LLM 调用 0；服务商正常时回答首个正文输出 P95 ≤5 秒 |
| 可用性 | 单节点月目标 99.5%（Asia/Shanghai，排除公告维护窗口）；每日备份，RPO ≤24 小时、RTO ≤4 小时 |
| 统计与保留 | 看板时效 ≤5 分钟，默认近 30 天；会话、问答审计和权限拦截 90 天 |
| 实施环境待实测 | 硬件型号、GPU 显存、可用磁盘、语料平均切片数、外部模型预算和可用配额；在途数量有明确上限，持续吞吐 QPS 由实测报告给出。团队人力由项目负责人确定 |

WeKnora 参考固定在上游提交 `a6494cc4ce4ca8f6d84ecc285e3b5d736dc99f65`。沿用异步导入、混合检索、可配置模型适配、SSE 和带原文证据的图谱思路。用 FastAPI 和同仓 Celery Worker 对应上游 Go 主服务、Asynq 和独立 DocReader 的职责。标准问答采用显式 RAG 步骤，按阶段调用授权检索、重排和 LangChain ChatModel。工具型 Agent 则以 LangGraph StateGraph 编排。参考 [官方总览][wk-overview]、[文档处理][wk-ingest]、[RAG 流水线][wk-rag]、[异步任务][wk-async]。

## 2. 运行架构与技术选型

| 层或组件 | V1 选型 | 责任与选择依据 |
| --- | --- | --- |
| 控制台 | Vue 3、TypeScript、Vite、Vue Router、Pinia、ECharts | 沿用详细设计；后台 UI 库提议 Element Plus，页面原型验证后锁版本。Markdown 禁原生 HTML，并净化渲染结果 |
| HTTP | FastAPI、Pydantic v2、pydantic-settings、Uvicorn、HTTPX | REST + SSE，统一请求模型、超时、依赖注入和供应商适配；静态站点与 API 同源，反代关闭 SSE 缓冲 |
| 后端依赖与迁移 | uv、SQLAlchemy 2、psycopg 3、Alembic | 项目已有 uv 配置和四份需求设计文档，当前没有可复用的运行时实现；ORM 管业务表，检索 SQL 集中参数化；仓库的 Python ≥3.14 是兼容性验证起点 |
| 业务、向量与关键词 | ParadeDB PostgreSQL、pgvector、pg_search | PostgreSQL 持久化业务真值和 ACL，按源切片代次提供向量和 BM25。候选向量用 1024 维 `halfvec`、HNSW 余弦；中文分词先在固定镜像验证，核对 stopword、标点和中英文混排召回 |
| 异步与缓存 | Redis、Celery Worker、Celery Beat | Redis 承担 broker、短期缓存和进度通知；Beat 周期 tick 读取数据库计划，由任务执行器处理业务。数据库保存任务结果、审批、幂等身份和待投递记录 |
| 图谱 | Neo4j + 官方 Python Driver | 存实体、关系和来源 ID，可由 PostgreSQL 证据映射重建；可见性由 PostgreSQL 当前文档及代次裁决 |
| 文件与解析 | 本地挂载卷、pypdf、python-docx、标准库文本处理；扫描页渲染候选 pypdfium2 | 由 Worker 限制大小、页数、路径和解析资源。选定一个 PDF 文本解析器与一个扫描页渲染器各司其职；Word 旧版 `.doc` 的输入处理需按 PRD 的 Word 范围验证并明确 |
| 本地 Embedding | BAAI/bge-m3、PyTorch、FlagEmbedding；1024 维、CUDA、FP16 | 同主机运行单个内部 Embedding 进程，由 API/Worker 共享。在线查询优先，导入限批和并发，设置队列上限。部署验收需测显存及 GPU 争用 |
| 对话模型 | LangChain `BaseChatModel`、`langchain-openai` | Chat 与 Agent 共享模型工厂，通过 Qwen/DeepSeek 的兼容端点加载配置。RAG 调用文本流；Agent 仅使用完成工具往返测试的模型配置。本地 Qwen 保留接口 |
| Agent 运行与恢复 | `langgraph.StateGraph`、官方 `langgraph-checkpoint-postgres` | Worker 运行图。模型/工具循环、条件边、`interrupt()` 和 `Command(resume=...)` 由 LangGraph 执行。沿用已部署的 ParadeDB PostgreSQL 实例，检查点使用同库独立 schema |
| 外部重排与视觉 | DashScope TextReRank、百炼 OCR/VL | 用途与模型单独配置。检索、OCR/VL、Embedding 均沿用各自通道的授权与外发约束 |
| 登录与授权 | Argon2id、成熟 JWT 库、PostgreSQL 会话与权限 | 每次请求用 token 会话标识核验状态、用户或角色权限及撤销。Refresh 旋转处理并发。密码和密钥从运行配置注入 |
| 运行环境 | 单机 Docker Compose、Linux 容器；Windows 开发建议 WSL2/容器；前端静态反代 NGINX | API、Worker、Beat 使用同后端版本，Embedding 使用同仓 GPU 镜像目标。仅 Web 入口暴露，基础设施和内部 GPU 端点限内部访问 |

选型中新增的库、镜像标签和兼容版本在首个骨架变更完成持续集成验证并锁定。锁定文件包含传递依赖，镜像固定标签加 digest。业务事实数据保持一份。V1 中间件由 PostgreSQL/ParadeDB、Redis、Neo4j 三项承担。虚拟机已有三项开发中间件，开发连接方式见 [部署说明](../../deploy/README.md)。LangGraph 随 Worker 运行，checkpointer 由部署迁移命令在现有 PostgreSQL 执行初始化。数据卷和备份卷各自声明。

## 3. 模块边界与仓库骨架

```text
src/knowledge_manager/
  main.py                    FastAPI 装配与生命周期
  api/                       路由、HTTP/SSE schema、错误映射和 Depends
  iam/                       身份、组织、RBAC、文档可见性服务
  knowledge/                 知识库、文档、资产、切片、索引代次
  ingest/                    文件导入、解析、OCR/VL、富化和代次发布
  retrieval/                 向量、BM25、图谱证据、融合和重排
  chat/                      会话、问答编排、引用、事件与历史再鉴权
  faq/                       候选、发布、缓存、全部来源验证
  gaps/                      缺口、聚合、知识补充任务
  graph/                     实体关系抽取、证据映射、图谱入库
  automation/                计划、到期触发、运行记录、通知
  agent/                     StateGraph、LangChain Tool、策略、审批与状态投影
  analytics/                 审计、指标汇总和数据留存
  infrastructure/            SQLAlchemy、Redis、Neo4j、文件、ChatModel 工厂与 checkpointer
  workers/                   Celery 注册、任务入口、Beat 与投递恢复
frontend/                    Vue 页面、SSE 客户端与生成的 API 类型
migrations/                  Alembic 迁移
contracts/                   版本化 OpenAPI 和 SSE 事件 schema
tests/                       unit、integration、e2e、perf 及脱敏数据
deploy/                      Compose、反代、健康检查与备份脚本
```

`api` 和 `workers` 调用用例；用例依赖领域与必要接口；基础设施实现接口，由入口装配。模块之间通过公开用例/查询接口调用。数据表由所属模块迁移管理，跨表鉴权和检索的 SQL 由 `retrieval` 与 `iam` 协同维护。先用构造参数、FastAPI Depends 与进程入口装配。已有两个真实调用方或供应商的契约优先固化，例如 LangChain `BaseChatModel` 的集中装配、`EmbeddingClient`、文档可见性查询接口。首个示例切片见 §8，可统一复用配置加载、请求 ID、迁移和测试夹具。

## 4. 数据、异步任务与索引一致性

1. **接收与投递**。验证上传限制和相对路径，流式写入挂载盘、计算哈希、落库。导入任务和待投递记录同 PostgreSQL 事务提交，Worker 收到 ID 后查库，消息体只含标识。投递与执行可能重复；唯一键、状态条件更新、租约和补投扫描保证任务可恢复。清理未被引用的临时文件。
2. **发布代次**。新原文件、切片、向量、BM25 和图谱证据按 `document_id + generation` 暂存。Neo4j 写可幂等重试，收到成功确认后，PostgreSQL 在事务内按期望代次切换 active 指针。读路径始终限定 `enabled + active generation`。老任务不得覆盖更新的代次；失败只改变导入作业状态，旧代次仍可读。创建时默认拒绝；新文档无 active 代次前不可检索。
3. **删除与停用**。请求成功时由 PostgreSQL 立即使内容、引用和图谱证据不可见；Worker 清理索引、证据和无引用文件。保留可重启的清理任务。FAQ 绑定发布所用来源代次，文档更新、撤权、停用、删除时阻断旧直答。
4. **自动化与审批**。按计划时刻去重。知识问答任务调用 Chat 用例，Agent 任务以创建者身份在 Worker 启动或恢复同一张图。审批、待恢复事件和写入凭据由业务事务记录，图执行进度从 checkpointer 读取。具体恢复协议见 §4.1。
5. **备份**。每日 02:00（Asia/Shanghai）备份，保留 7 份。PostgreSQL 同一备份集包含业务表、审批和 checkpoint schema，并与原文件版本形成一致的恢复点。图谱备份或从对应证据重建，缓存和队列由数据库重建。恢复后先对账审批、检查点及未确认写操作，再开放执行队列。

### 4.1 Agent 执行、审批与恢复

| 责任 | 设计 |
| --- | --- |
| LangChain | 通过 ChatModel 和 Prompt 装配模型，通过 `bind_tools` 与具备 Pydantic 参数的 Tool 表达工具。使用消息、用量及流式事件；对外响应只发送应用契约允许的字段 |
| LangGraph | `prepare → model → policy_guard → tools → model`，写类工具先经过申请与 `interrupt()`，自然结束或达到边界后进入 `finalize`。V1 单运行最多一个待审批调用，按稳定顺序处理同轮工具调用 |
| 执行状态 | 官方 checkpointer 按 `thread_id=str(agent_runs.id)` 保存图位置、消息、工具调用、预算及证据引用。恢复从持久化检查点开始，业务 `agent_runs` 提供 API / UI 状态投影，`agent_audit_logs` 记录事实 |
| 审批与写操作 | 策略节点验证 Schema、工具白名单、风险和授权后保存申请。Worker 确认挂起 checkpoint 才开放审批并释放。审核人和执行主体分别校验，审核事务提交决定与待恢复记录；Worker 串行以 `Command(resume=...)` 恢复同一 thread。副作用按逻辑调用身份去重 |
| 受保护状态 | PostgreSQL 保存审批、审计和检查点，角色及 schema 隔离；真实密钥从运行期配置读取。恢复与展示时重新核验来源。终态线程按 90 天留存规则用 saver 的 thread 删除接口清理 |

实现细节、节点重放和故障矩阵见 [Agent 模块](../v1-modules/10-agent.md)以及 [ADR 007](adr/007-langgraph-runtime.md)。

## 5. 检索、权限与外发边界

**四维授权。** 后端先验 JWT、功能授权及会话归属。文档 `enabled` 且 active 时，知识/系统管理员具有文档读取权限；普通用户按 global、department、role、user 任一命中放行。部门授权正确方向为 **文档授权部门属于用户直属部门及其祖先**，也等价于“用户直属部门属于文档授权部门及其下级”。详细设计 §3.2 的反向表述以 PRD §1.3、§2 为准。普通用户可选知识库由当前可读文档反推。越权指定知识库在检索前剔除，受限探测限定在本轮合法检索范围。

**检索与重排。** 权限与可见代次限定 PostgreSQL 各路候选；Neo4j 返回证据标识，回 PostgreSQL 校验之后才读取正文和关系。向量和 BM25 各 Top 30，按 RRF 排名融合并以切片 ID 去重（初始 `k=60`，权重 0.7/0.3）。图谱的独有证据按图谱顺序加入重排候选，保留图谱来源标记与可配置候选配额，总量不超过 60。重排返回 Top 10。受限存在性检查只输出布尔；限制内部探测的候选数及执行预算，以固定数据集验证提示准确性。验证 HNSW 在高选择性 ACL 情况下的 Top-K 覆盖率，必要时用有界扩搜，或对小授权集合精确计算余弦。BM25 阈值沿用初始配置，经过中文评测后解释分值口径。

**FAQ 与缺口。** 先取规范化精确或语义候选。语义初始 Top 3、余弦 ≥0.90；每次以 PostgreSQL 核验所有来源、active 代次、发布版本和本轮知识库范围，再读取/返回缓存答案。默认 TTL 24 小时。聚类默认窗口 30 天、频次 ≥5、余弦 ≥0.85。仅有受限来源时发统一提示，不计缺口；无可读证据且无受限命中，或有可读证据但有效最高重排分 <0.3，则计缺口。若重排失败且存在授权候选，记相关度未知，按 RRF 顺序提供证据，不把 RRF 分数当重排阈值。FAQ 受限布尔与检索受限布尔合并，保留统一提示和纯受限抑制缺口的规则。

**模型与会话。** Chat 通过 LangChain ChatModel 生成正文并转换为既有 SSE 事件。进外部重排和 Prompt 前，证据对象已包含本轮授权结果、来源和代次。历史回答的来源重新鉴权，撤权内容及无法验证来源的旧证据不带入。每次打开历史引用或原件重新鉴权。同一模型失败重试 1 次，退避沿用配置。若前一次已经推送部分正文，下一次用新的 `attempt` 发出 `start` 并清空前次临时渲染，最终仅保存一次回答。外部重排受本轮首字截止时间约束，配置的 30 秒是调用上限，在线有效窗口取剩余预算内的较小值；超时降级并记录。首字指第一个正文 `delta`。

**外发规则。** 外部对话模型仅接收当前问题、系统提示、符合约束的最近会话和鉴权片段。Rerank 只接收刻意筛过的查询与可读候选文字。云 OCR/VL 需要发送原图或扫描页，文档入库实体抽取若走云模型也会发送来源片段。PRD 同时指定云模型和外发内容清单，总纲将这些路径列入单独的外发验收项，由部署侧明确画像、字段、授权主体与审计，先用合成样例完成端点验证。实际文档或扫描页只有在相应用途获准、操作者与文档授权核验通过后才允许发送。问答入图发送用户主动提交的图片仅限该轮用途。无相应用途授权时，导入作业需记录明确的 OCR/VL 或抽取阻断状态。日志记录请求 ID、供应商、用途、耗时与结果码。FAQ 聚类输入去标识化；看板高频问题按规范化聚合，审阅展示样例确保无法从聚合结果反查单条完整会话。
 
## 6. 接口、前后端与工程规范

| 项目 | 开发规范 |
| --- | --- |
| OpenAPI | `contracts/openapi.v1.yaml` 是接口事实源。每个切片先提交变更再实现；CI 检查服务导出的 schema、生成 TS 类型和向后兼容。REST 路径沿用详细设计 §8，Agent 运行与审批走独立业务 API；恢复由审核事件驱动。接口字段见 [OpenAPI](../../contracts/openapi.v1.yaml)，与 [数据库设计](../v1-interfaces/database.md) 对照实现 |
| 生命周期 | 创建同步成功 201；异步导入提交 202 和运行 ID；查询返回最新作业状态。列表统一 `cursor`、`limit`、稳定排序和 `next_cursor`，默认及上限写入 schema。上传成功仅代表接收 |
| 错误 | REST `{error:{code,message,details},request_id}`；固定 401 未认证、403 功能拒绝、404 对象不存在/不可见、409 冲突、413 上传超限、422 Schema 校验、429 限流、503 依赖暂不可用。受限提示固定文案 |
| 幂等 | 导入、重试、FAQ 发布、自动化立即执行、审批等提交写操作声明 `Idempotency-Key`。唯一键含调用者与操作；相同 body 返回同一资源，不同 body 返回 409；审计保留业务状态与结果 |
| SSE | POST + Fetch 流以支持 JSON 与认证头。预检失败走 REST 错误，开始后用 `start / delta / citation / restricted / error / done`；`done` 可携带建议问题和消息 ID。载荷定义请求 ID、序号、尝试编号；终态仅一次。断线通过消息 ID 查询落库结果，仍运行时按已定义幂等重连/查询契约处理 |
| 数据与迁移 | UTC 入库，API 时间用 ISO 8601，报表调度显式 Asia/Shanghai。业务结构变更走 Alembic；checkpointer 表由官方 saver 的版本化 `setup()` 管理，通过单次部署步骤执行；上线用扩展、回填、切换流程，破坏性契约升级版本，记录过渡期和下线日期 |
| 配置与日志 | YAML 作业务默认值，环境变量覆盖运行配置，真实密钥由本机环境注入。启动验证配置和模型维度。结构化日志统一 `request_id/job_id/run_id`、阶段、错误码和耗时。敏感字段与正文隔离；用户会话与管理员审计用不同 DTO |
| 健康与发布 | `/health/live` 看进程，`/health/ready` 看关键数据库与服务；外部模型状态单列。采集入库耗时、队列积压、检索/重排/首字耗时、FAQ 命中、ACL 拒绝率、故障及回退。显式处理慢请求和关闭信号 |
| CI | uv lock、Ruff lint/format、pytest 三层测试、前端 lint/typecheck/build、Alembic 空库迁移、OpenAPI diff。真实 ParadeDB/Redis/Neo4j 做集成，外部模型用 stub 跑 CI，真实模型经脱敏联调验收 |

## 7. 架构决策记录

| 决策 | 说明 |
| --- | --- |
| [ADR 001](adr/001-runtime.md) | Python 模块化单体、独立异步入口与共享 Embedding |
| [ADR 002](adr/002-stores.md) | 数据真值、异步消息和图谱投影 |
| [ADR 003](adr/003-authorization.md) | 文档权限、候选探测与会话来源复验 |
| [ADR 004](adr/004-generation.md) | 文档索引代次与更新恢复 |
| [ADR 005](adr/005-models.md) | LangChain ChatModel、供应商能力验证、重排降级和外发 |
| [ADR 006](adr/006-automation.md) | PostgreSQL 调度状态与 Chat / Agent 分流 |
| [ADR 007](adr/007-langgraph-runtime.md) | StateGraph 执行、审批中断、检查点与副作用恢复 |

## 8. 可独立合并的实现切片

下表给出每张首轮任务的输入、交付和验收。每张按 ≤2 人日的粒度拆分，由实施团队在开工前按实际代码与人力复估。

| 切片 | 输入或依赖 | 输出与可观测验收 |
| --- | --- | --- |
| T01 本地运行骨架 | 选型及 NFR 基线 | Compose、迁移、配置、日志和健康端点；空库起来、ready 可观测、配置错误明确 |
| T02 登录和权限贯穿 | T01、组织样例 | 建号种子数据、登录和受保护端点；无效 token 401、撤销功能 403 |
| T02a 组织权限维护 | T02、角色样例 | 部门树、用户与角色 API；部门跨层继承、停用和改角色立即生效 |
| T02b 组织配置界面 | T02a、权限标识契约 | 组织页面最小端到端；无功能权限时界面禁用且 API 403 |
| T03 文本导入样例 | T01–02、TXT 样例 | 上传 → Job → Worker → 本地解析 → ready；202、状态可查、强制中断后可恢复 |
| T04 授权检索切片 | T02–03、公私文档各一篇 | BGE-M3、BM25、RRF 与来源定位；授权命中，撤权下一次请求无结果。T01–04 形成首个端到端切片 |
| T05 文档台账 | T03、知识库与分类样例 | 台账、知识库和分类的 API 与最小页面；稳定分页、筛选、定位 |
| T05a 批量文件与目录 | T03、目录样例 | 批次入口及进度；每文件独立、目录层级保留 |
| T05b 四维授权编辑 | T02a、T04、组织样例 | 文档权限抽屉与端点；四维任一命中放行，子树方向正确，撤权立即生效 |
| T06 多格式及代次更新 | T03–04、PDF/DOCX/MD | 解析定位、切片重建、失败保留旧代次；两次并行更新只有最新预期代次发布 |
| T07 流式问答 | T04、ChatModel stub | LangChain 流式消息转 SSE，带引用、会话归属及建议；重试只保留一次回答 |
| T07a 会话控制台 | T07、SSE 契约 | 历史、模型切换与建议问题；读他人会话被拒绝，引用跳转重新鉴权 |
| T08 图片召回 | T06–07、扫描件和图片 | OCR/VL、文本或图片查询命中同一授权证据；非授权用户无法读取原图 |
| T09 图谱证据检索 | T04、实体文档样例 | Neo4j 实体和有来源关系，结果与混合候选合并；停用、撤权和删除后即不可见 |
| T10 FAQ 推荐 | T07、去标识化问答样例 | 聚类、候选状态、审核；同簇未达阈值无候选，达到有候选及来源 |
| T11 FAQ 直答 | T10、双来源样例 | 精确/语义匹配、缓存版本、全来源检查；撤权后即失效，命中 LLM 调用数为 0 |
| T12 缺口与补充任务 | T07、无命中和受限样例 | 聚合和转建任务；无命中计入，纯受限和未知重排分不误计 |
| T13 看板与审计 | T07、T11–12、已知计数 | 审计 DTO 和指标接口，默认范围 30 天；不返回他人原文，已知样例 5 分钟内反映 |
| T13a 运营看板界面 | T13、指标样例 | ECharts 趋势和范围筛选；核对近 30 天默认与时区边界 |
| T14a Checkpointer 骨架 | T01、现有开发 ParadeDB | 隔离 schema、固定版本、同 thread 跨进程恢复，checkpoint 清理可集成验证 |
| T14b 只读 Agent | T04、T14a、ChatModel stub | StateGraph 模型/工具往返及 Tool 参数、权限、预算、超时和审计 |
| T15a 审批恢复 | T14b | 中断落盘、审批 API 与同线程恢复；Worker 摘出等待，拒绝、过期或撤权无副作用 |
| T15b 写入去重与回放 | T15a、测试写工具 | 重复审批、重复投递、写后崩溃和投影刷新测试；结果不确定时停止自动重放 |
| T16 自动化 | T07、T15a/b、到期样例 | 计划级去重，按类型调用 Chat 或 Agent；Agent 待审批和终态投影回写 |

## 9. 开工验证与发布门槛

- **依赖验证**。在目标平台用仓库 Python ≥3.14 验证 FastAPI、Celery/Redis、LangChain/LangGraph、官方 Postgres checkpointer、psycopg、CUDA PyTorch 与 FlagEmbedding；锁定可工作组合。若只能下调 Python，单独记录版本与原因。固定 ParadeDB 镜像，实际创建 `pg_search`、`vector` 和中文索引，检查目标语料和带 ACL 的查询计划。
- **模型验证**。用合成输入验证 Qwen、DeepSeek、TextReRank、OCR/VL 的实际模型名、地域、参数、可用配额和调用耗时。对开启 Agent 的模型额外验证流式工具参数、原样工具调用 ID、工具返回后第二次模型调用、用量与失败重试。BGE-M3 在 `cuda:0` / FP16 自检维度为 1024，单测、并发评测和导入混合负载都记录 GPU 峰值与超时。
- **功能和安全**。PRD P0-01～13 全部打勾，差旅/薪酬样例覆盖直接搜索、Rerank 请求、Prompt、旧历史、引用、FAQ 缓存、图片、图谱和 Agent 路径。复核管理员与本人审计 DTO 的字段差异，以及云 OCR/VL 和入库抽取的外发清单。
- **性能和恢复**。固定数据集、硬件、模型和索引配置。至少 10 轮 10 MB 导入、10 在途查询下 ≥100 次、FAQ ≥100 次，分别记录检索加鉴权、首字、终态耗时、重排降级率和错误率。记录有效 QPS、GPU 和存储峰值。完成 Redis 清空重投、同一 Agent thread 跨进程恢复、审批撤权、写后崩溃的重复消费、checkpoint 过期清理及数据库与文件联合恢复演练，核对 90 天留存和 RPO/RTO。
- 实现阶段补齐的口径包括 Word 旧格式、部分回答重试的 SSE 接口细节、受限探测与图谱候选配额、冷启动与高负载下 FAQ P95、业务模型预算。它们属于工程验证项。性能与服务商实测结果以验收记录为准。

[wk-overview]: https://github.com/Tencent/WeKnora/blob/a6494cc4ce4ca8f6d84ecc285e3b5d736dc99f65/website-docs/02-architecture/01-overview.md
[wk-ingest]: https://github.com/Tencent/WeKnora/blob/a6494cc4ce4ca8f6d84ecc285e3b5d736dc99f65/website-docs/02-architecture/03-document-pipeline.md
[wk-rag]: https://github.com/Tencent/WeKnora/blob/a6494cc4ce4ca8f6d84ecc285e3b5d736dc99f65/website-docs/02-architecture/04-rag-pipeline.md
[wk-async]: https://github.com/Tencent/WeKnora/blob/a6494cc4ce4ca8f6d84ecc285e3b5d736dc99f65/website-docs/02-architecture/05-async-tasks.md
