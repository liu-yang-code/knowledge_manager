# knowledge_manager V1 详细函数设计总纲

依据 [PRD v1.3](../v1-prd.md)、[项目架构总纲](../v1-architecture/README.md)、[模块划分](../v1-modules/README.md)、[目录与 Web 接口设计](../v1-interfaces/README.md)、[数据库设计](../v1-interfaces/database.md)、[后端内部接口](../v1-interfaces/internal.md) 与 [OpenAPI 3.1](../../contracts/openapi.v1.yaml) 编写。本目录定义仓库内每一个源码文件的职责、公开/内部函数签名、精确参数类型、返回值、异常契约、事务边界与唯一归属，**仅做开发前函数级详细设计，不含实现代码**。

## 1. 文档索引

| 文档 | 覆盖目录范围 | 说明 |
| --- | --- | --- |
| [01-foundation-and-infrastructure.md](01-foundation-and-infrastructure.md) | `src/knowledge_manager/__init__.py`、`main.py`、`config.py`、`errors.py`、`logging_utils.py`、`pagination.py`、`idempotency.py`、`outbox.py`、`cli.py`、`infrastructure/*`、`migrations/*` | 启动装配、配置、统一错误、日志脱敏、游标分页、幂等与 Outbox、CLI 初始化、数据库/Redis/Neo4j/文件/模型/Saver 适配器、迁移 |
| [02-api-and-workers.md](02-api-and-workers.md) | `src/knowledge_manager/api/*`、`src/knowledge_manager/workers/*` | FastAPI 路由、Pydantic DTO、鉴权依赖、SSE 帧映射、Celery 任务与 Beat 补投扫描 |
| [03-core-domains-iam-to-graph.md](03-core-domains-iam-to-graph.md) | `iam/`、`knowledge/`、`ingest/`、`retrieval/`、`chat/`、`graph/` | 身份权限、知识维护、导入解析、混合检索与重排、流式问答、图谱证据 |
| [04-loop-and-runtime-faq-to-automation.md](04-loop-and-runtime-faq-to-automation.md) | `faq/`、`gaps/`、`analytics/`、`agent/`、`automation/`、`frontend/*` | FAQ 沉淀直答、缺口任务、审计指标、LangGraph Agent 与审批、自动化、前端结构 |
| [05-deduplication-and-traceability.md](05-deduplication-and-traceability.md) | 全局跨文件去重矩阵、OpenAPI 66 路径/97 操作映射表、45 张核心业务表（+ `automation_notifications` + `langgraph` schema）所有者映射 | 验证无重复定义函数、无遗漏接口、无越权写表 |

## 2. 全局设计原则（可维护性与可拓展性）

### 2.1 分层与依赖规则（禁止跨层逆向调用）

```text
api/ (HTTP/SSE DTO + FastAPI Depends) ──┐
                                         ├──▶ <domain>/service.py (用例编排 + 事务边界)
workers/ (Celery 任务外壳) ──────────────┘          │
                                                    ▼
                                         <domain>/repository.py (本域 ORM/SQL)
                                                    │
                                                    ▼
                                         infrastructure/ (DB/Redis/Neo4j/文件/外部模型/Saver)
```

1. **单向依赖**：`api/` 和 `workers/` 只调用领域模块 `service.py`（或约定只读查询接口），禁止直接操作 SQLAlchemy `Session` 或执行 SQL 写表；`infrastructure/` 不得导入任何业务领域模块（仅通过参数/Protocol 接收输入）。
2. **领域间调用边界**：跨模块只调用对方显式暴露在 `<domain>/__init__.py` 或 `<domain>/contracts.py` 中的公开函数/数据类，禁止跨模块直接导入对方的 `models.py` 或 `repository.py`。
3. **数据所有权铁律**：每张数据库表、Redis 键前缀、Neo4j 标签/关系、文件存储键前缀有且仅有一个所有者模块负责写入；只读跨表鉴权谓词由 `iam` 提供 SQL 表达式构造器，由 `retrieval`/`knowledge` 拼接执行。

### 2.2 避免重复定义函数的 7 条强制规范

| 共有能力 | 唯一归属文件 | 禁止重复实现的位置 |
| --- | --- | --- |
| 密码哈希、JWT 签发/验签、`Principal` 解析、功能权限检查 | `iam/security.py`、`iam/service.py` | `api/deps.py` 仅作薄封装调用 `iam.authenticate_request` 与 `iam.require_permission` |
| 文档四维 ACL SQL 谓词与单个/批量授权核验 | `iam/acl.py`、`knowledge/scope.py` | 禁止在 `retrieval`、`chat`、`faq`、`graph`、`agent`、`analytics` 内手写 ACL 条件 |
| 游标编解码（keyset `(created_at, id)` / `(id,)`） | `pagination.py` | 所有 `list_*` 路由与仓储统一复用 `encode_cursor` / `decode_cursor` |
| `Idempotency-Key` 指纹计算、占位、复用与 409 冲突检测 | `idempotency.py` | 所有 15 个幂等接口统一调用 `execute_idempotent` |
| `outbox_messages` 入队写库、租约领取、状态推进与补投 | `outbox.py` | 禁止各业务模块直接 `INSERT INTO outbox_messages` 或直接调用 `celery.send_task` |
| 文本归一化（FAQ 精确匹配、高频问题聚合、缺口聚类） | `infrastructure/text_norm.py` | `faq/`、`gaps/`、`analytics/` 共用 `normalize_question_text` |
| `BaseChatModel` 装配、BGE-M3 客户端、Rerank、OCR/VL、文件存储 | `infrastructure/*` | 禁止在 `chat/`、`agent/`、`ingest/`、`retrieval/`、`faq/` 直接构造 `ChatOpenAI` 或 `httpx.Client` |

### 2.3 参数与类型约定

- **标识符**：所有业务主键在 Python 层统一使用 `uuid.UUID`，API 边界自动序列化为 UUID 字符串，LangGraph `thread_id` 统一传 `str(agent_run_id)`。
- **时间**：Python 内部全部使用 `datetime`（带 `timezone.utc`）；业务统计与 cron 计算显式调用 `ZoneInfo("Asia/Shanghai")` 后转回 UTC 入库。
- **并发与版本**：更新类用例强制传入 `expected_version: int`（切片操作传入 `expected_generation: int`），并在 `UPDATE ... WHERE id = :id AND version = :expected_version` 受影响行数为 0 时区分 `404 ResourceNotFoundError` 与 `409 RevisionMismatchError`。
- **可拓展性扩展点（V1 保留抽象 Protocol，不改变 V1 行为）**：
  - `infrastructure/storage.py`：`ObjectStorageProtocol`（V1 实现为 `LocalFileStorage`，后续可切 S3/MinIO）。
  - `infrastructure/llm.py`：`ChatModelFactory`（V1 支持 `qwen`、`deepseek`，预留 `local_qwen` 占位与回调注入点）。
  - `retrieval/pipeline.py`：`EvidenceRetrieverProtocol`（V1 实现为 `ParadeDbHybridRetriever`）。
  - `agent/tools.py`：`ToolRegistry`（V1 注册 3 个只读工具 + 1 个测试写工具，后续接沙箱/MCP）。

## 3. 完整后端源码目录树（定稿）

```text
src/knowledge_manager/
├─ __init__.py                        包入口：main()
├─ main.py                            FastAPI 应用装配、生命周期与中间件注册
├─ config.py                          YAML + .env 强类型配置加载与启动校验
├─ errors.py                          统一领域异常基类、错误码枚举与 Error 响应结构
├─ logging_utils.py                   结构化 JSON 日志、上下文绑定与敏感字段脱敏
├─ pagination.py                      Keyset 游标加解密与分页结果封装
├─ idempotency.py                     API 幂等表读写、参数指纹与 409 冲突保护
├─ outbox.py                          事务性 Outbox 写入、租约领取与状态推进
├─ cli.py                             运维冷启动初始化命令（LangGraph saver / 首个管理员）
├─ infrastructure/
│  ├─ __init__.py
│  ├─ db.py                           SQLAlchemy 引擎、Session 工厂、事务上下文、原生 SQL 辅助
│  ├─ redis.py                        Redis 连接池、带版本/TTL 缓存读写、分布式短锁与进度 Pub/Sub
│  ├─ neo4j.py                        Neo4j Bolt 驱动封装与参数化 Cypher 执行器
│  ├─ storage.py                      ObjectStorageProtocol 与本地受控文件存储实现
│  ├─ embedding.py                    共享 BGE-M3 HTTP/IPC 客户端（1024 维、批量与并发限流）
│  ├─ llm.py                          LangChain BaseChatModel 统一工厂与模型能力校验
│  ├─ rerank.py                       DashScope TextReRank 客户端与超时降级封装
│  ├─ vision.py                       阿里云百炼 OCR / VL 客户端与出站合规校验
│  ├─ checkpointer.py                 官方 langgraph-checkpoint-postgres 连接池与生命周期管理
│  └─ text_norm.py                    问句文本归一化、SHA256 摘要与 Token 预算估算
├─ api/
│  ├─ __init__.py                     聚合全部 v1 路由与健康检查路由
│  ├─ deps.py                         FastAPI Depends：RequestID、DB Session、Principal、权限守卫、Origin 校验
│  ├─ error_handlers.py               全局异常处理器（DomainError / RequestValidationError -> Error DTO）
│  ├─ sse.py                          SSE 帧编码器、心跳注释与流式适配器
│  ├─ schemas/                        按域拆分的 Pydantic v2 DTO（严格对齐 openapi.v1.yaml）
│  │  ├─ common.py
│  │  ├─ iam.py
│  │  ├─ knowledge.py
│  │  ├─ ingest.py
│  │  ├─ retrieval.py
│  │  ├─ chat.py
│  │  ├─ faq.py
│  │  ├─ gaps.py
│  │  ├─ analytics.py
│  │  ├─ graph.py
│  │  ├─ settings.py
│  │  ├─ agent.py
│  │  └─ automation.py
│  └─ routers/                        按 OpenAPI Tags 拆分的 13 个路由模块 + Health
│     ├─ health.py
│     ├─ auth.py
│     ├─ organization.py
│     ├─ knowledge.py
│     ├─ ingest.py
│     ├─ retrieval.py
│     ├─ chat.py
│     ├─ faq.py
│     ├─ gaps.py
│     ├─ analytics.py
│     ├─ graph.py
│     ├─ settings.py
│     ├─ agent.py
│     └─ automation.py
├─ iam/
│  ├─ __init__.py                     对外暴露 Principal, authenticate_request, load_execution_principal, check_permission, build_document_acl_filter, replace_document_acl 等
│  ├─ models.py                       departments, users, roles, permissions, user_roles, role_permissions, auth_sessions, document_permissions, document_acl_versions
│  ├─ security.py                     Argon2id 密码校验/哈希、JWT 编解码、Refresh Verifier 轮换
│  ├─ acl.py                          四维文档 ACL 谓词构建、部门子树查询与批量可见性计算
│  ├─ repository.py                   IAM ORM 仓储
│  └─ service.py                      登录/刷新/退出、组织树/角色/用户 CRUD 与安全边界
├─ knowledge/
│  ├─ __init__.py                     对外暴露 DocumentScope, resolve_read_scope, verify_citations_access, stage_generation, publish_generation 等
│  ├─ models.py                       knowledge_bases, categories, documents, document_generations, document_assets, chunks
│  ├─ scope.py                        DocumentScope 解析、库级可选推导与引用/资产实时复验
│  ├─ repository.py                   Knowledge ORM 仓储
│  └─ service.py                      知识库/分类/文档/切片用例、代次发布与停用删除清理编排
├─ ingest/
│  ├─ __init__.py
│  ├─ models.py                       import_batches, ingest_jobs
│  ├─ parsers.py                      TXT/MD/PDF/DOCX/DOC 文本解析与页/段定位提取
│  ├─ chunker.py                      512 字符 / 80 重叠文本分块与图片 OCR/VL 富化
│  ├─ repository.py                   批次与作业仓储、租约扫描与条件状态更新
│  └─ service.py                      接收上传校验、重试调度、Worker 导入流水线编排
├─ retrieval/
│  ├─ __init__.py                     对外暴露 SearchEvidence, stage_generation_index, delete_generation_index, search_evidence
│  ├─ models.py                       embeddings (halfvec 1024 + pg_search BM25 索引访问)
│  ├─ repository.py                   参数化 pgvector HNSW、pg_search BM25 与受限存在性探测 SQL
│  ├─ fusion.py                       RRF 排名融合、去重、图谱候选合流与 Rerank 预算调度
│  └─ service.py                      stage_generation_index, delete_generation_index, search_evidence
├─ chat/
│  ├─ __init__.py                     对外暴露 start_answer_sync, stream_answer, get_question_status 等
│  ├─ models.py                       conversations, qa_runs, messages, message_citations
│  ├─ repository.py                   会话、问答运行与消息引用仓储
│  ├─ prompt.py                       历史轮次截断（5 轮 / 8000 Token）、历史引文复验与 Prompt 装配
│  └─ service.py                      会话 CRUD、图片提问预处理、FAQ/RAG 编排、同模型重试与 SSE 事件产出
├─ graph/
│  ├─ __init__.py                     对外暴露 stage_graph_evidence, delete_graph_evidence, query_graph_evidence
│  ├─ models.py                       graph_entities, graph_evidence
│  ├─ extractor.py                    结构化实体/关系抽取（受控出站）与版本化 Schema 校验
│  ├─ repository.py                   PostgreSQL 证据映射与 Neo4j 投影读写
│  └─ service.py                      代次图谱暂存、按文档代次清理、鉴权实体关系检索
├─ faq/
│  ├─ __init__.py                     对外暴露 resolve_faq, mine_faq_candidates 等
│  ├─ models.py                       faq_clusters, faq_candidates, faqs, faq_sources
│  ├─ cache.py                        Redis FAQ 缓存键构造、版本校验与精准失效
│  ├─ repository.py                   FAQ 聚类、候选、发布条目与来源仓储
│  └─ service.py                      resolve_faq（全来源实时复验）、FAQ 挖掘聚类、审核发布与编辑下线
├─ gaps/
│  ├─ __init__.py                     对外暴露 record_qa_gap_if_needed
│  ├─ models.py                       knowledge_gaps, gap_occurrences, knowledge_tasks
│  ├─ repository.py                   缺口聚合与补充任务仓储
│  └─ service.py                      缺口识别规则判定、qa_id 去重聚合、一键转任务与状态更新
├─ analytics/
│  ├─ __init__.py                     对外暴露 record_qa_outcome, record_operation_audit, aggregate_metrics, get_sanitized_qa_projection 等
│  ├─ models.py                       qa_audit_logs, operation_audit_logs, analytics_buckets, model_configs, app_settings
│  ├─ repository.py                   审计写入、看板聚合查询、配置与模型元数据仓储
│  └─ service.py                      问答终态记录、操作审计、本人/管理员视图投影、90 天留存清理与系统设置
├─ agent/
│  ├─ __init__.py                     对外暴露 create_agent_run, decide_approval, execute_agent_run, resume_agent_run 等
│  ├─ models.py                       agent_runs, agent_audit_logs, approvals, tool_effects
│  ├─ state.py                        AgentState TypedDict、预算配置与上下文截断逻辑
│  ├─ tools.py                        LangChain Tool 定义（search_knowledge, read_document, search_graph, test_write）与风险元数据
│  ├─ graph.py                        LangGraph StateGraph 构造与节点函数（prepare, model, policy_guard, request_approval, await_approval, tools, finalize）
│  ├─ repository.py                   运行投影、审批、副作用凭据与节点审计仓储
│  └─ service.py                      运行提交、审批决定持久化、Worker 执行/恢复与对账
├─ automation/
│  ├─ __init__.py                     对外暴露 scan_due_automations, execute_automation_run, handle_target_run_status 等
│  ├─ models.py                       automations, automation_schedules, automation_runs, automation_notifications
│  ├─ repository.py                   计划与运行记录仓储
│  └─ service.py                      CRUD/暂停/恢复/立即执行、cron 计算、到期防重触发、Chat/Agent 分流与状态回写
└─ workers/
   ├─ __init__.py                     Celery App 实例化、队列路由与信号处理
   ├─ tasks.py                        Celery 任务函数注册（只接受 ID，调用领域 service）
   └─ beat.py                         Celery Beat 周期扫描（Outbox 补投、过期租约恢复、自动化扫描、汇聚/挖掘/留存）
```
