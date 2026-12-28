# 02 · API 路由、Pydantic DTO 与 Workers 函数设计

返回 [函数设计总纲](README.md) · 依据 [OpenAPI 3.1](../../contracts/openapi.v1.yaml)、[SSE JSON Schema](../../contracts/sse.v1.schema.json)、[目录与 Web 接口设计](../v1-interfaces/README.md) 与 [后端内部接口](../v1-interfaces/internal.md)。

> 约定：`api/` 和 `workers/` 仅调用 `<domain>/service.py` 暴露的用例入口；所有 DTO 开启 `model_config = ConfigDict(extra="forbid")` 对齐 OpenAPI `additionalProperties: false`；15 个幂等接口统一经 `idempotency.py` 调度；静态路径必须在含路径参数通配路径前注册。

---

## 1. HTTP 公共层（`src/knowledge_manager/api/`）

### 1.1 `api/__init__.py`
* `build_api_router() -> APIRouter` — 挂载 `/health/live`、`/health/ready`（无 `/api/v1` 前缀）与 `/api/v1` 下全部 13 个业务路由模块，按静态路由优先顺序注册（如 `/documents/imports` 先于 `/documents/{document_id}`，`/faq-candidates/mine` 与 `/faq-candidates/jobs/{job_id}` 先于通配路由，`/audit/me/qa/{qa_id}` 先于 `/audit/{audit_id}`）。

### 1.2 `api/deps.py`
* `get_container(request: Request) -> AppContainer`
* `get_settings(container: AppContainer = Depends(get_container)) -> RuntimeConfig`
* `get_request_id(request: Request) -> str`
* `get_db_session(container: AppContainer = Depends(get_container)) -> Iterator[Session]` — 按请求提供受控短事务/只读 Session（显式提交或回滚后关闭）。
* `extract_bearer_token(authorization: str | None = Header(default=None, alias="Authorization")) -> str` — 解析 `Bearer <token>`，缺失或格式非法抛 `AuthenticationError(AUTH_REQUIRED)`。
* `get_current_principal(token: str = Depends(extract_bearer_token), session: Session = Depends(get_db_session), settings: RuntimeConfig = Depends(get_settings)) -> Principal` — 薄封装，唯一委托 `iam.authenticate_request(session, settings=settings, access_token=token)`。
* `require_permission(permission_key: str) -> Callable[..., Principal]` — FastAPI 依赖工厂，内部调用 `iam.require_permission(principal, permission_key)`，缺权抛 `PermissionDeniedError(FORBIDDEN)`。
* `require_valid_origin(origin: str = Header(..., alias="Origin"), settings: RuntimeConfig = Depends(get_settings)) -> str` — 校验 `login` / `refreshSession` / `logout` 的 `Origin` 头（必须匹配 `auth.allowed_origins`，否则抛 `PermissionDeniedError`）。
* `get_idempotency_key(key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")) -> str`
* `get_pagination_params(cursor: str | None = Query(default=None, min_length=1, max_length=1024), limit: int = Query(default=20, ge=1, le=100)) -> PaginationQuery`

### 1.3 `api/error_handlers.py`
* `register_exception_handlers(app: FastAPI) -> None`
  * `DomainError` → 按 `err.http_status` 与 `build_error_payload(...)` 返回 JSON `Error`。
  * `RequestValidationError` / `ValidationError` → HTTP `422` + `ErrorCode.VALIDATION_ERROR` + `details`。
  * `HTTPException` → 统一映射为标准 `Error` 结构（确保未授权/404 也遵守 `{error, request_id}`）。
  * `Exception` → 记录脱敏错误日志后返回 HTTP `500 INTERNAL_ERROR`（不泄露堆栈或密钥）。

### 1.4 `api/sse.py`
* **职责**：严格输出匹配 `contracts/sse.v1.schema.json` 的 SSE 帧；支持心跳注释 `: ping\n\n` 与多行 `data:` 规范格式。
* **函数**：
  * `format_sse_event(event_name: str, seq: int, payload: Mapping[str, Any]) -> str` — 生成 `id: <seq>\nevent: <event_name>\ndata: <json>\n\n`。
  * `format_sse_heartbeat() -> str` — 返回 `: keepalive\n\n`。
  * `to_streaming_response(events: Iterator[str] | AsyncIterator[str], *, request_id: str) -> StreamingResponse` — 设置 `Content-Type: text/event-stream; charset=utf-8`、`Cache-Control: no-store`、`X-Accel-Buffering: no` 与 `X-Request-ID`。

---

## 2. Pydantic v2 DTO（`src/knowledge_manager/api/schemas/`）

> 全部继承自 `StrictSchema(BaseModel)`（`model_config = ConfigDict(extra="forbid")`），与 `openapi.v1.yaml` 的 105 个 Schema 精确同名同约束：

1. `common.py`：`VersionChange`, `ErrorDetail`, `ErrorBody`, `ErrorResponse(Error)`, `RestrictedMessage = Literal["部分参考资料因权限受限无法展示"]`, `Location`, `ScopeAllReadable`, `ScopeSelection`, `Scope`（`Annotated[..., Field(discriminator="mode")]`）, `AcceptedJob`, `JobState`, `HealthStatus`, `ModelUsage`, `Citation`, `CountRank`。
2. `iam.py`：`Actor`, `AccessSession`, `LoginInput`, `Department`, `DepartmentInput`, `DepartmentUpdate`, `DepartmentPage`, `Role`, `RoleInput`, `RoleUpdate`, `RolePage`, `ManagedUser`, `CreateUser`, `UpdateUser`, `ResetPassword`, `ManagedUserPage`, `FunctionPermission`, `FunctionPermissionPage`。
3. `knowledge.py`：`KnowledgeBase`, `KnowledgeBaseInput`, `KnowledgeBaseUpdate`, `KnowledgeBasePage`, `Category`, `CategoryInput`, `CategoryUpdate`, `CategoryPage`, `Document`, `DocumentUpdate`, `DocumentPage`, `ManualDocumentInput`, `DocumentAcl`, `UpdateDocumentAcl`, `Chunk`, `ChunkWrite`, `ChunkPage`。
4. `ingest.py`：`IngestState`, `IngestJob`, `ImportBatch`, `ImportItemMetadata`, `ImportMetadata`, `ReplacementMetadata`。
5. `retrieval.py`：`SearchInput`, `SearchResult`。
6. `chat.py`：`Conversation`, `ConversationCreate`, `ConversationUpdate`, `ConversationPage`, `Message`, `MessagePage`, `AskInput`, `ImageAskMetadata`, `QuestionStatus`。
7. `faq.py`：`FaqCandidate`, `FaqCandidatePage`, `FaqReview`, `FaqEntry`, `FaqEntryPage`, `FaqUpdate`。
8. `gaps.py`：`KnowledgeGap`, `KnowledgeGapPage`, `KnowledgeTask`, `KnowledgeTaskUpdate`, `KnowledgeTaskPage`。
9. `analytics.py`：`LatencySummary`, `TokenTrendPoint`, `LatencyBucket`, `Dashboard`, `AuditMetadata`, `AuditMetadataPage`, `OwnerQaAudit`。
10. `graph.py`：`GraphTriple`, `GraphSearchResult`。
11. `settings.py`：`ModelOption`, `ModelConfiguration`, `ModelConfigurationUpdate`, `ModelConfigurationPage`, `Settings`, `SettingsUpdate`。
12. `agent.py`：`RunState`, `ApprovalState`, `AgentRun`, `AgentRunPage`, `AgentInput`, `Approval`, `ApprovalPage`, `ApprovalDecision`。
13. `automation.py`：`AutomationScheduleOnce`, `AutomationScheduleCron`, `AutomationSchedule`, `AutomationTaskChat`, `AutomationTaskAgent`, `AutomationTask`, `Automation`, `AutomationInput`, `AutomationUpdate`, `AutomationPage`, `AutomationRun`, `AutomationRunPage`。

---

## 3. FastAPI 路由（`src/knowledge_manager/api/routers/` — 14 模块共 66 路径 / 97 操作）

| 路由模块 | OpenAPI Tag | 操作（operationId） | 权限 / 头 / 关键参数 |
| --- | --- | --- | --- |
| `health.py` | `Health` | `getLiveness`, `getReadiness` | 无需鉴权；`ready` 校验 PostgreSQL/pgvector/pg_search/Alembic、Redis、Neo4j、Checkpointer |
| `auth.py` | `Auth` | `login`, `refreshSession`, `logout`, `getCurrentUser` | 前 3 个强检 `Origin` 并置 `Cache-Control: no-store`；写/清 HttpOnly `km_refresh` Cookie |
| `organization.py` | `Organization` | `listDepartments`, `createDepartment`, `getDepartment`, `updateDepartment`, `deleteDepartment`, `listRoles`, `createRole`, `getRole`, `updateRole`, `deleteRole`, `listManagedUsers`, `createManagedUser`, `getManagedUser`, `updateManagedUser`, `deleteManagedUser`, `resetUserPassword`, `listFunctionPermissions` | 全员需 `organization.manage`；`DELETE` 必填 `?expected_version=...` |
| `knowledge.py` | `Knowledge` | `listKnowledgeBases`..`deleteChunk`（共 22 op） | 读接口 `knowledge.read`，写接口 `knowledge.manage`，ACL 接口 `knowledge.permissions.manage`；`createTextDocument` & `createChunk`/`updateChunk`/`deleteChunk` 必填 `Idempotency-Key`；`deleteChunk` 必填 `?expected_generation` |
| `ingest.py` | `Ingest` | `createImport`, `getImport`, `getImportJob`, `retryImport`, `replaceDocument` | 全员需 `knowledge.manage`；`createImport`/`retryImport`/`replaceDocument` 必填 `Idempotency-Key`；multipart 解析 JSON metadata |
| `retrieval.py` | `Retrieval` | `search` | `knowledge.read`；调用 `retrieval.service.search_evidence` |
| `chat.py` | `Chat` | `listConversations`..`getQuestionStatus`（共 9 op） | 全员需 `chat.use`；`streamAnswer` & `streamImageAnswer` 必填 `Idempotency-Key` 并返回 SSE；异常在开流前转 JSON HTTP 错误 |
| `faq.py` | `FAQ` | `listFaqCandidates`, `mineFaq`, `getFaqMiningJob`, `reviewFaq`, `listFaqs`, `getFaq`, `updateFaq` | 全员需 `faq.review`；`mineFaq` & `reviewFaq` 必填 `Idempotency-Key` |
| `gaps.py` | `Gaps` | `listKnowledgeGaps`, `getKnowledgeGap`, `createKnowledgeTask`, `listKnowledgeTasks`, `updateKnowledgeTask` | 全员需 `gaps.manage`；`createKnowledgeTask` 必填 `Idempotency-Key` |
| `analytics.py` | `Analytics` | `getDashboard`, `listAuditMetadata`, `getAuditMetadata`, `getOwnerQaAudit` | 看板 `analytics.read`、管理审计 `audit.read`、本人问答明细 `chat.use` |
| `graph.py` | `Graph` | `searchGraph` | `knowledge.read`；调用 `graph.service.query_graph_evidence` |
| `settings.py` | `Settings` | `listModels`, `listModelConfigurations`, `updateModelConfiguration`, `getSettings`, `updateSettings` | `listModels` 需 `chat.use`，其余 4 个需 `settings.manage` |
| `agent.py` | `Agent` | `listAgentRuns`, `createAgentRun`, `getAgentRun`, `listApprovals`, `decideApproval` | 前 3 个需 `agent.run`（`createAgentRun` 必填 `Idempotency-Key`）；后 2 个需 `agent.approve`（`decideApproval` 必填 `Idempotency-Key`） |
| `automation.py` | `Automation` | `listAutomations`..`getAutomationRun`（共 10 op） | 全员需 `automation.manage`；`runAutomationNow` 必填 `Idempotency-Key` |

---

## 4. Celery 异步任务与 Beat 定时（`src/knowledge_manager/workers/`）

### 4.1 `workers/__init__.py`
* `create_celery_app(settings: RuntimeConfig | None = None) -> Celery` — 配置 Redis Broker/Backend、`acks_late=True`、`task_reject_on_worker_lost=True`、任务序列化 JSON 与稳定路由队列（`ingest`, `agent`, `automation`, `default`）。
* `get_worker_container() -> AppContainer` — Worker 进程内单例持有共享基础设施容器（含 BGE-M3 客户端、SQLAlchemy 连接池、LangGraph `CheckpointerManager`）。
* `dispatch_task_envelope(celery_app: Celery, envelope: TaskEnvelope) -> None` — Outbox 中继回调：将 `topic` 映射至稳定 Celery 任务名，参数**仅传 ID 与版本元字段**。

### 4.2 `workers/tasks.py`
> 所有任务均只接收 ID（无文档原文、Cookie、Token 或审批参数），内部绑定 `bind_log_context`，打开短事务并调用对应领域 `service.py`：
* `document_ingest_task(job_id: str) -> None`（topic=`document.ingest`）
* `document_cleanup_generation_task(document_id: str, generation: int) -> None`（topic=`document.cleanup_generation`）
* `faq_mine_task(job_id: str) -> None`（topic=`faq.mine`）
* `analytics_aggregate_task(job_id: str) -> None`（topic=`analytics.aggregate`）
* `agent_execute_task(agent_run_id: str) -> None`（topic=`agent.execute`）
* `agent_resume_task(agent_run_id: str, approval_id: str) -> None`（topic=`agent.resume`）
* `automation_execute_task(automation_run_id: str) -> None`（topic=`automation.execute`）
* `retention_sweep_task(job_id: str) -> None`（topic=`retention.sweep`）

### 4.3 `workers/beat.py`
* `beat_relay_outbox() -> int`（每 5 秒）— 扫描并补投到期/超时租约的 `outbox_messages`。
* `beat_recover_stale_ingest_jobs() -> int`（每 60 秒）— 回收超过 `lease_until` 的卡死导入作业。
* `beat_scan_due_automations() -> int`（每 60 秒）— 推进到期自动化任务并防止重叠。
* `beat_schedule_periodic_jobs() -> None` — 注册每日/周期后台维护（`analytics.aggregate`、`faq.mine`、`retention.sweep`）。
