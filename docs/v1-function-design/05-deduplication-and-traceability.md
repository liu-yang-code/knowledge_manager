# 05 · 跨文件去重矩阵、OpenAPI 全量追踪与表归属审计

返回 [函数设计总纲](README.md) · 校验基准 [OpenAPI 3.1](../../contracts/openapi.v1.yaml)、[SSE Schema](../../contracts/sse.v1.schema.json)、[数据库设计](../v1-interfaces/database.md)。

---

## 1. 共有能力唯一归属去重检查矩阵

| 编号 | 共有能力 | 唯一实现模块 / 函数 | 消费方调用方式 | 禁止出现重复实现的位置 |
| --- | --- | --- | --- | --- |
| D-1 | 密码哈希/JWT/Refresh 轮换/Principal 解析 | `iam/security.py`, `iam/service.py` (`authenticate_request`, `load_execution_principal`, `require_permission`) | `api/deps.py`, `workers/`, `automation/` | `api/deps.py`, `chat/`, `agent/` |
| D-2 | 四维文档 ACL SQL 谓词与批量可读校验 | `iam/acl.py` (`build_document_acl_filter`, `is_document_readable`, `filter_readable_document_ids`) & `knowledge/scope.py` (`resolve_read_scope`, `verify_citations_access`) | `retrieval/`, `faq/`, `graph/`, `chat/`, `agent/` | 任何域 `repository.py` 内手写 `document_permissions` SQL |
| D-3 | Keyset 游标编解码与分页 | `pagination.py` (`compute_filter_hash`, `encode_cursor`, `decode_cursor`, `slice_page_rows`) | 全 20 个分页查询仓储 | 各 `routers/*.py` 与各域 `repository.py` |
| D-4 | `Idempotency-Key` 占位与 409 冲突控制 | `idempotency.py` (`compute_request_fingerprint`, `claim_idempotency_key`, `complete_idempotency_key`, `fail_idempotency_key`) | 全 15 个幂等用例 | 业务模块自建幂等逻辑 |
| D-5 | Outbox 入队、租约领取与 Celery 派发 | `outbox.py` (`enqueue_outbox`, `claim_pending_outbox`, `relay_pending_outbox`) | `knowledge/`, `ingest/`, `faq/`, `analytics/`, `agent/`, `automation/`, `workers/beat.py` | 业务代码直接 `celery.send_task` |
| D-6 | 问句文本归一化、SHA256 与 Token 估算 | `infrastructure/text_norm.py` (`normalize_question_text`, `sha256_text`, `estimate_tokens`, `truncate_to_chars`) | `faq/`, `gaps/`, `analytics/`, `chat/`, `agent/` | 各模块自写正则清洗 |
| D-7 | 外部模型/存储/中间件客户端构造 | `infrastructure/{db,redis,neo4j,storage,embedding,llm,rerank,vision,checkpointer}.py` | `main.py` 装配进 `AppContainer` 并注入 | 业务层直接 `ChatOpenAI()` / `httpx.Client()` / `Redis()` |

---

## 2. 数据库 46 张业务表 + `langgraph` Schema 写入所有者映射

| 领域模块 | 唯一写入所有者表清单（共 46 张 `public` 表 + 1 个外部 Schema） |
| --- | --- |
| `idempotency.py` (1) | `api_idempotency` |
| `outbox.py` (1) | `outbox_messages` |
| `iam/` (9) | `departments`, `users`, `roles`, `permissions`, `user_roles`, `role_permissions`, `auth_sessions`, `document_permissions`, `document_acl_versions` |
| `knowledge/` (6) | `knowledge_bases`, `categories`, `documents`, `document_generations`, `document_assets`, `chunks` |
| `ingest/` (2) | `import_batches`, `ingest_jobs` |
| `retrieval/` (1) | `embeddings` |
| `chat/` (4) | `conversations`, `qa_runs`, `messages`, `message_citations` |
| `graph/` (2) | `graph_entities`, `graph_evidence`（+ Neo4j `Entity`/`Evidence`） |
| `faq/` (4) | `faq_clusters`, `faq_candidates`, `faqs`, `faq_sources` |
| `gaps/` (4) | `knowledge_gaps`, `gap_occurrences`, `knowledge_tasks`, `knowledge_task_documents`（任务关联多文档关系表） |
| `analytics/` (5) | `qa_audit_logs`, `operation_audit_logs`, `analytics_buckets`, `model_configs`, `app_settings` |
| `agent/` (4) | `agent_runs`, `agent_audit_logs`, `approvals`, `tool_effects` |
| `automation/` (4) | `automations`, `automation_schedules`, `automation_runs`, `automation_notifications` |
| `infrastructure/checkpointer.py` | 独立 `langgraph` schema（由官方 `PostgresSaver.setup()` 与 `delete_thread()` 管理） |

> 注：以上合计 `1+1+9+6+2+1+4+2+4+4+5+4+4 = 47` 张（因将 `knowledge_tasks` 关联多文档的 `knowledge_task_documents` 独立建为规范化多对多表，与 `database.md` “若关联多个文档用关系表” 一致；45 张核心设计表 + `automation_notifications` + `knowledge_task_documents`）。

---

## 3. OpenAPI 66 路径 / 97 操作完整路由追踪

* **Health (`health.py`)**: `getLiveness`, `getReadiness` (2)
* **Auth (`auth.py`)**: `login`, `refreshSession`, `logout`, `getCurrentUser` (4)
* **Organization (`organization.py`)**: `listDepartments`, `createDepartment`, `getDepartment`, `updateDepartment`, `deleteDepartment`, `listRoles`, `createRole`, `getRole`, `updateRole`, `deleteRole`, `listManagedUsers`, `createManagedUser`, `getManagedUser`, `updateManagedUser`, `deleteManagedUser`, `resetUserPassword`, `listFunctionPermissions` (17)
* **Knowledge (`knowledge.py`)**: `listKnowledgeBases`, `createKnowledgeBase`, `getKnowledgeBase`, `updateKnowledgeBase`, `deleteKnowledgeBase`, `listCategories`, `createCategory`, `updateCategory`, `deleteCategory`, `listDocuments`, `createTextDocument`, `getDocument`, `updateDocument`, `deleteDocument`, `getDocumentAcl`, `putDocumentAcl`, `downloadDocumentAsset`, `listChunks`, `createChunk`, `getChunk`, `updateChunk`, `deleteChunk` (22)
* **Ingest (`ingest.py`)**: `createImport`, `getImport`, `getImportJob`, `retryImport`, `replaceDocument` (5)
* **Retrieval (`retrieval.py`)**: `search` (1)
* **Chat (`chat.py`)**: `listConversations`, `createConversation`, `getConversation`, `updateConversation`, `deleteConversation`, `listConversationMessages`, `streamAnswer`, `streamImageAnswer`, `getQuestionStatus` (9)
* **FAQ (`faq.py`)**: `listFaqCandidates`, `mineFaq`, `getFaqMiningJob`, `reviewFaq`, `listFaqs`, `getFaq`, `updateFaq` (7)
* **Gaps (`gaps.py`)**: `listKnowledgeGaps`, `getKnowledgeGap`, `createKnowledgeTask`, `listKnowledgeTasks`, `updateKnowledgeTask` (5)
* **Analytics (`analytics.py`)**: `getDashboard`, `listAuditMetadata`, `getAuditMetadata`, `getOwnerQaAudit` (4)
* **Graph (`graph.py`)**: `searchGraph` (1)
* **Settings (`settings.py`)**: `listModels`, `listModelConfigurations`, `updateModelConfiguration`, `getSettings`, `updateSettings` (5)
* **Agent (`agent.py`)**: `listAgentRuns`, `createAgentRun`, `getAgentRun`, `listApprovals`, `decideApproval` (5)
* **Automation (`automation.py`)**: `listAutomations`, `createAutomation`, `getAutomation`, `updateAutomation`, `deleteAutomation`, `pauseAutomation`, `resumeAutomation`, `runAutomationNow`, `listAutomationRuns`, `getAutomationRun` (10)
* **总计**：`2 + 4 + 17 + 22 + 5 + 1 + 9 + 7 + 5 + 4 + 1 + 5 + 5 + 10 = 97` 个操作，覆盖 `66` 条唯一路径与 `15` 个 `Idempotency-Key` 操作。

---

## 4. V1 可拓展性 Protocol 清单

| 扩展点 | Protocol / 注册表位置 | V1 实现 | 演进方式 |
| --- | --- | --- | --- |
| 文件对象存储 | `infrastructure/storage.py::ObjectStorageProtocol` | `LocalFileStorage` | 新增 `S3ObjectStorage` 注入 `AppContainer` |
| 模型供应适配 | `infrastructure/llm.py::ChatModelFactory` | `qwen`, `deepseek`（预留 `local_qwen`） | 打开配置开关并补充 `ModelSpec` 映射 |
| 检索引擎适配 | `retrieval/service.py::EvidenceRetrieverProtocol` | `ParadeDbHybridRetriever` | 支持按配置切换向量/全文后端 |
| Agent 工具与风控 | `agent/tools.py::ToolRegistry` | 3 只读 + 1 测试写工具 | 新增工具注册及其 `ToolRiskMetadata` 即可自动受 `policy_guard` 约束 |
