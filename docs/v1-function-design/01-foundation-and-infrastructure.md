# 01 · 启动装配、通用底座、基础设施与迁移函数设计

返回 [函数设计总纲](README.md) · 依据 [内部接口设计](../v1-interfaces/internal.md)、[数据库设计](../v1-interfaces/database.md)、[默认配置样例](../v1.config.example.yaml)、[环境变量样例](../v1.env.example)、[deploy/README.md](../../deploy/README.md)、[ADR 007](../v1-architecture/adr/007-langgraph-runtime.md)。

> 约定：本文件所有签名均属于**唯一归属定义**。`infrastructure/` 严禁导入业务领域模块；业务模块严禁直接构造 SQLAlchemy `Engine`、`Redis`、`Neo4j Driver`、`ChatOpenAI` 或 `httpx.Client`。

---

## 1. 根级模块（`src/knowledge_manager/`）

### 1.1 `__init__.py`

* **职责**：`pyproject.toml` 注册的 `knowledge-manager = "knowledge_manager:main"` 命令入口，委托 `main.py` 启动 Uvicorn。
* **函数**：
  * `main(argv: Sequence[str] | None = None) -> int`
    * **行为**：加载 `AppSettings`（调用 `config.load_settings()`），支持 `--host`、`--port`、`--reload` 覆盖（默认来自 `APP_HOST`/`APP_PORT`），调用 `uvicorn.run("knowledge_manager.main:create_app", factory=True, ...)`；配置缺失或非法时打印结构化错误至 stderr 并返回非零退出码。
    * **异常**：无未捕获配置异常（启动校验失败返回退出码 `2`）。

### 1.2 `config.py`

* **职责**：统一读取 `v1.config.example.yaml`（或 `KM_CONFIG_PATH` 指定的 YAML）与环境变量/`.env`，提供强类型只读配置对象并执行启动期不变量校验。
* **数据结构（Pydantic v2 `BaseSettings` / `BaseModel`，`frozen=True`）**：
  * `AppSection`：`version: str`, `timezone: str = "Asia/Shanghai"`, `active_user_window_days: int = 30`, `limits: AppLimits`, `retention: RetentionConfig`
  * `AuthSection`：`password: PasswordPolicy`, `access_token_ttl_seconds: int = 86400`, `refresh_token_ttl_seconds: int = 604800`, `rotate_refresh_token: bool = True`, `revoke_on_logout_or_disable: bool = True`, `allow_self_registration: bool = False`, `api_key_auth_enabled: bool = False`, `allowed_origins: tuple[str, ...]`
  * `UploadSection`：`max_file_mb: int = 50`, `max_files_per_batch: int = 50`, `max_pdf_pages: int = 200`, `image_types: tuple[str, ...] = ("jpg", "jpeg", "png")`, `parse_retry_count: int = 1`, `document_timeout_seconds: int = 7200`, `ocr_request_timeout_seconds: int = 120`, `chunk_size_chars: int = 512`, `chunk_overlap_chars: int = 80`, `ocr: ProviderModelRef`, `vl: ProviderModelRef`
  * `EmbeddingSection`：`provider: str`, `model: str`, `dimensions: int = 1024`, `device: str = "cuda:0"`, `fp16: bool = True`, `service_url: str`, `request_timeout_seconds: float = 30.0`, `batch_size: int = 32`
  * `RetrievalSection`：`vector_top_k: int = 30`, `keyword_top_k: int = 30`, `vector_threshold: float = 0.2`, `keyword_threshold: float = 0.3`, `rrf_k: int = 60`, `rrf_vector_weight: float = 0.7`, `rrf_keyword_weight: float = 0.3`, `rerank_top_k: int = 10`, `rerank_threshold: float = 0.3`, `rerank_max_candidates: int = 60`, `rerank_timeout_seconds: int = 30`, `rerank_on_failure: Literal["fallback_rrf_order"] = "fallback_rrf_order"`, `rerank: ProviderModelRef`
  * `ChatSection`、`AgentSection`、`FaqSection`、`KnowledgeGapSection`、`AutomationSection`、`StatisticsSection`：1:1 映射 `v1.config.example.yaml`。
  * `EnvSecrets`：`database_url: str`, `langgraph_database_url: str | None`, `redis_url: str`, `neo4j_uri: str`, `neo4j_username: str`, `neo4j_password: SecretStr`, `jwt_secret: SecretStr`, `file_storage_root: Path`, `backup_root: Path`, `qwen_api_base_url: str`, `qwen_api_key: SecretStr`, `deepseek_api_base_url: str`, `deepseek_api_key: SecretStr`, `rerank_base_url: str`, `rerank_api_key: SecretStr`, `ocr_api_base_url: str`, `ocr_api_key: SecretStr`, `vl_api_base_url: str`, `vl_api_key: SecretStr`, `local_qwen_enabled: bool = False`, `local_qwen_base_url: str = ""`, `local_qwen_model: str = ""`, `local_qwen_api_key: SecretStr`, `allowed_model_hosts: tuple[str, ...]`
  * `RuntimeConfig`：聚合以上全部 section + `env: EnvSecrets` + `app_env: Literal["local", "test", "staging", "prod"]` + `app_host: str` + `app_port: int` + `outbound_ocr_enabled: bool` + `outbound_vl_enabled: bool` + `outbound_graph_extract_enabled: bool`。
* **函数**：
  * `load_yaml_defaults(config_path: Path) -> dict[str, Any]` — 读取 YAML 并做结构检查；文件缺失抛出 `ConfigurationError`。
  * `validate_runtime_invariants(cfg: RuntimeConfig) -> None` — 启动期校验：`embedding.dimensions == 1024`、`upload.chunk_overlap_chars < upload.chunk_size_chars`、`prod`/`staging` 下 `jwt_secret` 长度 ≥ 32 字节、模型端点域名白名单仅允许 HTTPS、时区 `ZoneInfo` 合法。
  * `@lru_cache(maxsize=1) def load_settings(config_path: Path | None = None) -> RuntimeConfig` — 单例加载入口（测试可调用 `load_settings.cache_clear()`）。
  * `get_allowed_model_hosts(cfg: RuntimeConfig) -> frozenset[str]` — 返回已登记外部模型主机集合（供 `settings` 校验端点用，避免重复解析）。

### 1.3 `errors.py`

* **职责**：定义全局唯一错误码枚举、领域异常基类与 HTTP/SSE 共享的错误结构。
* **常量与枚举**：
  * `RESTRICTED_NOTICE_MESSAGE: Final[str] = "部分参考资料因权限受限无法展示"`（严格对齐 `sse.v1.schema.json` `RestrictedMessage`）。
  * `class ErrorCode(StrEnum)`：`BAD_REQUEST`, `AUTH_REQUIRED`, `TOKEN_INVALID`, `FORBIDDEN`, `RESOURCE_NOT_FOUND`, `REVISION_MISMATCH`, `IDEMPOTENCY_MISMATCH`, `STREAM_IN_PROGRESS`, `APPROVAL_NOT_PENDING`, `RESOURCE_IN_USE`, `UPLOAD_LIMIT_EXCEEDED`, `VALIDATION_ERROR`, `MODEL_CAPABILITY_UNAVAILABLE`, `OUTBOUND_POLICY_BLOCKED`, `RATE_LIMITED`, `DEPENDENCY_NOT_READY`, `UPSTREAM_MODEL_ERROR`, `INTERNAL_ERROR`。
* **数据结构**：
  * `ErrorDetailItem(field: str | None, reason: str)`（`dataclass(frozen=True)`）
  * `DomainError(Exception)`：`code: ErrorCode`, `http_status: int`, `message: str`, `details: tuple[ErrorDetailItem, ...] = ()`, `extra: dict[str, Any] = field(default_factory=dict)`（如 `STREAM_IN_PROGRESS` 的 `qa_id`）。
* **快捷子类（禁止在其他模块重定义同名异常）**：
  * `ConfigurationError(DomainError)` (500)
  * `AuthenticationError(DomainError)` (401: `AUTH_REQUIRED`/`TOKEN_INVALID`)
  * `PermissionDeniedError(DomainError)` (403: `FORBIDDEN`)
  * `ResourceNotFoundError(DomainError)` (404: `RESOURCE_NOT_FOUND`)
  * `RevisionMismatchError(DomainError)` (409: `REVISION_MISMATCH`)
  * `IdempotencyMismatchError(DomainError)` (409: `IDEMPOTENCY_MISMATCH`)
  * `StreamInProgressError(DomainError)` (409: `STREAM_IN_PROGRESS`, 必带 `qa_id: UUID`)
  * `ConflictError(DomainError)` (409: `APPROVAL_NOT_PENDING` / `RESOURCE_IN_USE`)
  * `UploadLimitExceededError(DomainError)` (413: `UPLOAD_LIMIT_EXCEEDED`)
  * `BusinessValidationError(DomainError)` (422: `VALIDATION_ERROR` / `MODEL_CAPABILITY_UNAVAILABLE` / `OUTBOUND_POLICY_BLOCKED`)
  * `RateLimitedError(DomainError)` (429: `RATE_LIMITED`)
  * `DependencyNotReadyError(DomainError)` (503: `DEPENDENCY_NOT_READY`)
* **函数**：
  * `build_error_payload(code: ErrorCode, message: str, request_id: str, details: Sequence[ErrorDetailItem] = (), extra: Mapping[str, Any] | None = None) -> dict[str, Any]` — 构造严格匹配 OpenAPI `Error` schema 的 `{error: {code, message, details?, ...}, request_id}`。

### 1.4 `logging_utils.py`

* **职责**：结构化 JSON 日志、上下文变量绑定（`request_id`/`job_id`/`run_id`/`qa_id`）及敏感字段脱敏过滤器。
* **上下文变量**：`request_id_var`, `job_id_var`, `run_id_var`, `qa_id_var`（`ContextVar[str | None]`）。
* **函数**：
  * `configure_logging(level: str = "INFO", json_format: bool = True) -> None` — 初始化根 logger 与脱敏 formatter。
  * `bind_log_context(*, request_id: str | None = None, job_id: str | None = None, run_id: str | None = None, qa_id: str | None = None) -> Iterator[None]` — `@contextmanager`，退出时重置 token。
  * `redact_sensitive_fields(record_dict: Mapping[str, Any]) -> dict[str, Any]` — 屏蔽 `password`、`token`、`authorization`、`cookie`、`api_key`、`secret` 等键及原文载荷。

### 1.5 `pagination.py`

* **职责**：全项目唯一 keyset 游标编解码与分页结果容器；绑定查询过滤摘要防止游标跨筛选条件复用。
* **数据结构**：
  * `CursorPayload(sort_values: tuple[str, ...], filter_hash: str)`
  * `PageResult[T](items: list[T], next_cursor: str | None)`
* **函数**：
  * `compute_filter_hash(filters: Mapping[str, Any]) -> str` — 规范化 JSON（排序键、`None` 排除或统一编码）后取 SHA-256 前 16 位十六进制。
  * `encode_cursor(sort_values: Sequence[datetime | UUID | str | int], filter_hash: str) -> str` — 将值序列化为 JSON 后 base64url 无填充编码；长度校验 ≤ 1024。
  * `decode_cursor(cursor: str, expected_filter_hash: str, expected_arity: int) -> tuple[str, ...]` — 解码并校验元数及 `filter_hash`；失败或被篡改抛出 `BusinessValidationError("Invalid cursor")`。
  * `slice_page_rows[T](rows: Sequence[T], limit: int, key_fn: Callable[[T], Sequence[datetime | UUID | str | int]], filter_hash: str) -> PageResult[T]` — 接收 `limit + 1` 行查询结果，裁剪出 `items[:limit]` 并在存在第 `limit + 1` 行时生成 `next_cursor`。

### 1.6 `idempotency.py`

* **职责**：管理 `api_idempotency` 表（唯一写入所有者），为全部 15 个幂等接口提供请求指纹比对、占位、重放与 409 冲突保护。
* **ORM 模型**：`ApiIdempotency`（PK/Unique: `(actor_id, operation, target_key, request_key)`，列：`request_fingerprint: str`, `status: str` [`in_progress`/`completed`/`failed`], `http_status: int | None`, `result_reference: dict[str, Any] | None`, `expires_at: datetime`, `created_at: datetime`, `updated_at: datetime`）。
* **数据结构**：
  * `IdempotencyOutcome[R](replayed: bool, record: ApiIdempotency, result: R | None)`
* **函数**：
  * `compute_request_fingerprint(payload: Mapping[str, Any]) -> str` — 对非敏感规范化参数（文件场景传入 `sha256` 摘要而非原文）做 canonical JSON SHA-256。
  * `claim_idempotency_key(session: Session, *, actor_id: UUID, operation: str, target_key: str, request_key: str, request_fingerprint: str, ttl_hours: int = 24) -> IdempotencyOutcome[dict[str, Any]]`
    * **事务/锁语义**：`INSERT ... ON CONFLICT DO NOTHING` 后若未插入则 `SELECT ... FOR UPDATE` 复核：`expires_at < now` 可覆盖重置；`request_fingerprint` 不一致抛出 `IdempotencyMismatchError`；`status == "completed"` 返回 `replayed=True` 与 `result_reference`；`status == "in_progress"` 返回 `replayed=False` 并附带已存在 `result_reference`（由 Chat 转换为 `StreamInProgressError(qa_id=...)` 或由普通接口返回原 `202` 句柄）。
  * `complete_idempotency_key(session: Session, *, actor_id: UUID, operation: str, target_key: str, request_key: str, http_status: int, result_reference: dict[str, Any]) -> None` — 将记录推进为 `completed` 并保存非敏感结果句柄/ID 引用（严禁存原文或令牌）。
  * `fail_idempotency_key(session: Session, *, actor_id: UUID, operation: str, target_key: str, request_key: str, error_code: str) -> None` — 在业务校验失败且无副作用时删除占位或标记 `failed`，允许安全重试或按策略重放。
  * `purge_expired_idempotency(session: Session, *, now: datetime, batch_size: int = 1000) -> int` — 留存清理用，删除已过期的幂等键。

### 1.7 `outbox.py`

* **职责**：管理 `outbox_messages` 表（唯一写入所有者），保障业务写入与 Celery 异步投递的同事务原子性及崩后租约补投。
* **ORM 模型**：`OutboxMessage`（表名 `outbox_messages`，唯一键 `(topic, operation_key)`，状态 `pending`/`dispatched`/`failed`）。
* **数据结构**：
  * `TaskEnvelope(version: int, message_id: UUID, topic: str, subject_id: UUID, request_id: str | None, enqueued_at: datetime, payload_ids: dict[str, str])`（绝不含原文、Cookie、JWT、审批参数）。
* **函数**：
  * `enqueue_outbox(session: Session, *, topic: str, subject_id: UUID, operation_key: str, request_id: str | None = None, payload_ids: Mapping[str, str] | None = None, available_at: datetime | None = None) -> UUID` — 同业务事务 `INSERT ... ON CONFLICT (topic, operation_key) DO NOTHING`，返回既有或新建 `outbox_messages.id`。
  * `claim_pending_outbox(session: Session, *, now: datetime, limit: int = 100, lease_seconds: int = 60) -> list[OutboxMessage]` — 使用 `FOR UPDATE SKIP LOCKED` 领取 `state='pending'` 且 `available_at <= now` 或 `lease_until < now` 的行，推进 `lease_until` 并返回。
  * `mark_outbox_dispatched(session: Session, message_id: UUID, *, dispatched_at: datetime) -> None` — 标记已投递至 Redis broker（注：不代表业务完成）。
  * `mark_outbox_retry(session: Session, message_id: UUID, *, error_summary: str, backoff_seconds: int, max_retries: int = 10, now: datetime) -> None` — 递增 `retry_count`，超过上限标记 `failed` 供人工告警与对账，否则延后 `available_at` 并清空租约。
  * `relay_pending_outbox(session_factory: sessionmaker[Session], publish_fn: Callable[[TaskEnvelope], None], *, limit: int = 100, now: datetime | None = None) -> int` — 供 Celery Beat 与发布后快路径调用：短事务领取 → 调用 broker 投递 → 逐条短事务回写 `dispatched`/退避。

### 1.8 `main.py`

* **职责**：FastAPI 应用工厂 `create_app()`、生命周期 `lifespan`、全局中间件与资源容器 `AppContainer`。
* **数据结构**：
  * `AppContainer(dataclass)`：持有 `settings: RuntimeConfig`, `engine`, `session_factory`, `redis: RedisClient`, `neo4j: Neo4jClient`, `storage: LocalFileStorage`, `embedding: EmbeddingClient`, `llm_factory: ChatModelFactory`, `rerank: RerankClient`, `vision: VisionClient`, `checkpointer_manager: CheckpointerManager`。
* **函数**：
  * `build_container(settings: RuntimeConfig) -> AppContainer` — 统一装配所有基础设施适配器（API 与 Worker 共用同一构造路径；Worker 可按需懒初始化 checkpointer/neo4j）。
  * `close_container(container: AppContainer) -> None` — 按序释放 Neo4j、Redis、checkpointer 连接池、HTTPX 客户端与 SQLAlchemy Engine。
  * `lifespan(app: FastAPI) -> AsyncIterator[None]` — 启动期调用 `build_container` 并挂载到 `app.state.container`，退出期 `close_container`。
  * `register_request_id_middleware(app: FastAPI) -> None` — 继承入站 `X-Request-ID` 或生成 UUIDv4，绑定 `bind_log_context`，回写响应头 `X-Request-ID`。
  * `register_cors_middleware(app: FastAPI, settings: RuntimeConfig) -> None` — 按 `auth.allowed_origins` 允许同源/配置源，启用 `allow_credentials=True`。
  * `create_app(settings: RuntimeConfig | None = None, *, container: AppContainer | None = None) -> FastAPI` — 装配中间件、异常处理器、`api.build_api_router()`；支持测试直接注入假 `container`。

---

## 2. 基础设施适配器（`src/knowledge_manager/infrastructure/`）

### 2.1 `infrastructure/__init__.py`
* 导出 `Base`、`DatabaseManager`、`RedisClient`、`Neo4jClient`、`ObjectStorageProtocol`、`LocalFileStorage`、`EmbeddingClient`、`ChatModelFactory`、`RerankClient`、`VisionClient`、`CheckpointerManager`、`normalize_question_text`、`estimate_tokens`、`sha256_text`、`sha256_bytes`。

### 2.2 `infrastructure/db.py`
* **职责**：SQLAlchemy 2.0 声明式基类 `Base`、连接池管理、短事务上下文与安全参数化原生 SQL 执行。
* **函数与类**：
  * `class Base(DeclarativeBase)` — 统一命名约定（`pk_`, `uq_`, `fk_`, `ix_`, `ck_`），确保 Alembic 迁移名稳定。
  * `create_db_engine(database_url: str, *, pool_size: int = 10, max_overflow: int = 10, pool_timeout: int = 30, statement_timeout_ms: int | None = 30000) -> Engine` — 使用 `psycopg` 3 驱动、`pool_pre_ping=True`，注入 UTC 时区与 `statement_timeout`。
  * `create_session_factory(engine: Engine) -> sessionmaker[Session]` — `expire_on_commit=False`, `autoflush=False`。
  * `session_scope(factory: sessionmaker[Session]) -> Iterator[Session]` — `@contextmanager`：成功 `commit()`，异常 `rollback()`，最终 `close()`。
  * `check_database_ready(engine: Engine) -> dict[str, Any]` — 执行 `SELECT 1` 并检查 `vector`、`pg_search` 扩展是否存在；失败抛出 `DependencyNotReadyError`。
  * `check_alembic_schema(engine: Engine, expected_revision: str | None = None) -> bool` — 读取 `alembic_version` 表验证迁移状态（供 `/health/ready`）。
  * `format_halfvec_literal(vector: Sequence[float], expected_dim: int = 1024) -> str` — 校验维度与无 NaN/Inf 后格式化为 pgvector `halfvec` 参数字符串 `"[v1,v2,...]"`。

### 2.3 `infrastructure/redis.py`
* **职责**：Redis 7 连接池、带版本/TTL 缓存读写、分布式短锁（防并发重复执行）与进度 Pub/Sub。
* **类与方法（`RedisClient`）**：
  * `__init__(self, redis_url: str, *, socket_timeout: float = 3.0) -> None`
  * `ping(self) -> bool` — 就绪探针用。
  * `get_json(self, key: str) -> dict[str, Any] | None` — 反序列化失败返回 `None` 并记录 warn。
  * `set_json(self, key: str, value: Mapping[str, Any], *, ttl_seconds: int) -> None` — 强制显式 `ttl_seconds > 0`（防止无 TTL 缓存键触发 Redis `volatile-lru` 策略失效）。
  * `delete_keys(self, *keys: str) -> int`
  * `scan_delete(self, prefix: str, *, count: int = 200) -> int` — 仅按前缀清理可重建缓存，禁止使用 `KEYS *`。
  * `acquire_lock(self, key: str, *, token: str, ttl_seconds: int) -> bool` — `SET key token NX EX ttl`。
  * `release_lock(self, key: str, *, token: str) -> bool` — Lua 脚本原子比对 `token` 后删除。
  * `publish_event(self, channel: str, payload: Mapping[str, Any]) -> None` — 尽最大努力通知（失败仅记日志，业务状态仍以 PostgreSQL 为准）。
  * `close(self) -> None`
* **注意**：所有 Redis 缓存读写失败均降级而非阻断在线问答；权威状态始终查 PostgreSQL。

### 2.4 `infrastructure/neo4j.py`
* **职责**：Neo4j 5.x Bolt 官方驱动封装与参数化 Cypher 执行器（无业务逻辑，不含 ACL 规则）。
* **类与方法（`Neo4jClient`）**：
  * `__init__(self, uri: str, username: str, password: str, *, max_connection_pool_size: int = 16, connection_timeout: float = 5.0) -> None`
  * `verify_connectivity(self) -> bool` — 就绪探针用。
  * `execute_read(self, cypher: str, params: Mapping[str, Any]) -> list[dict[str, Any]]` — 使用 `session.execute_read` 执行参数化查询，返回 dict 列表。
  * `execute_write(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]` — 使用 `session.execute_write` 执行幂等 `MERGE` / 按键 `DELETE`。
  * `ensure_constraints(self) -> None` — 创建 `(:Entity {entity_key})`、`(:Evidence {evidence_key})` 唯一约束（幂等，部署/迁移期调用）。
  * `close(self) -> None`

### 2.5 `infrastructure/storage.py`
* **职责**：受控文件存储抽象（V1 扩展点 `ObjectStorageProtocol`）与本地文件系统实现 `LocalFileStorage`。
* **Protocol（`ObjectStorageProtocol`）**：
  * `put_stream(self, storage_key: str, stream: BinaryIO, *, max_bytes: int) -> StoredObjectMeta`
  * `put_bytes(self, storage_key: str, data: bytes, *, max_bytes: int) -> StoredObjectMeta`
  * `open_stream(self, storage_key: str) -> BinaryIO`
  * `exists(self, storage_key: str) -> bool`
  * `delete(self, storage_key: str) -> bool`
* **数据结构**：`StoredObjectMeta(storage_key: str, size_bytes: int, sha256_digest: str)`
* **安全函数**：
  * `sanitize_relative_path(raw_path: str) -> str` — 拦截 `..`、绝对路径、盘符、空字节与非法控制字符，统一转为 `/` 分隔的受控相对路径。
  * `resolve_safe_path(root: Path, storage_key: str) -> Path` — `resolve()` 后校验 `is_relative_to(root.resolve())`，防目录穿越。
* **`LocalFileStorage`**：写入先落临时 `.tmp` 文件并同步计算 SHA-256 与字节数，超 `max_bytes` 立即删除并抛 `UploadLimitExceededError`，完成后 `os.replace` 原子落盘；`delete` 文件不存在返回 `False`（幂等）。

### 2.6 `infrastructure/embedding.py`
* **职责**：共享本地 BGE-M3 HTTP 客户端（1024 维归一化浮点向量）；API 与 Worker 共用此客户端，不在业务进程内重复加载显存权重。
* **数据结构**：`EmbeddingBatchResult(vectors: list[list[float]], model_version: str, dimensions: int)`
* **类与方法（`EmbeddingClient`）**：
  * `__init__(self, service_url: str, *, model_version: str = "BAAI/bge-m3", expected_dim: int = 1024, timeout_seconds: float = 30.0, max_batch_size: int = 32) -> None`
  * `embed_texts(self, texts: Sequence[str], *, priority: Literal["online", "batch"] = "online", deadline: float | None = None) -> EmbeddingBatchResult` — 按 `max_batch_size` 切片请求 `/embed`，校验返回向量条数、维度=1024 与无 NaN/Inf，附带 `model_version`；超时或服务不可达抛出 `DependencyNotReadyError`。
  * `embed_query(self, text: str, *, deadline: float | None = None) -> tuple[list[float], str]` — `embed_texts([text], priority="online")` 的单条便捷包装。
  * `health(self) -> bool`
  * `close(self) -> None`

### 2.7 `infrastructure/llm.py`
* **职责**：Chat 与 Agent 共用的 **LangChain `BaseChatModel` 唯一工厂**（V1 扩展点 `ChatModelFactory`），统一装配 `qwen` / `deepseek` 兼容端点，预留 `local_qwen` 占位。
* **数据结构**：
  * `ModelSpec(provider: Literal["qwen", "deepseek", "local_qwen"], model_name: str, base_url: str, supports_tools: bool, supports_streaming: bool, max_context_tokens: int, max_output_tokens: int)`
* **函数与类（`ChatModelFactory`）**：
  * `__init__(self, settings: RuntimeConfig) -> None`
  * `resolve_api_key(self, provider: str) -> str` — 仅从 `EnvSecrets` 读取环境变量密钥，禁止从数据库或入参读取。
  * `validate_endpoint_url(self, url: str) -> str` — 强制 HTTPS 与 `allowed_model_hosts` 白名单检查（SSRF 防护）。
  * `load_chat_model(self, spec: ModelSpec, *, temperature: float = 0.7, max_output_tokens: int | None = None, connect_timeout_seconds: float = 10.0, request_timeout_seconds: float = 300.0, streaming: bool = True, purpose: Literal["chat", "agent", "graph_extract"] = "chat") -> BaseChatModel`
    * **规则**：`local_qwen` 在 `local_qwen_enabled=False` 时抛出 `BusinessValidationError(MODEL_CAPABILITY_UNAVAILABLE)`；`purpose == "agent"` 且 `not spec.supports_tools` 时同样抛 `MODEL_CAPABILITY_UNAVAILABLE`；使用 `langchain_openai.ChatOpenAI(..., timeout=..., max_retries=0)`（重试策略由业务用例显式控制，确保 `attempt` 与 SSE 重置可控）。
  * `extract_usage(message: BaseMessage | None) -> tuple[int | None, int | None]` — 统一从 `usage_metadata` / `response_metadata` 提取 `(input_tokens, output_tokens)`，缺失返回 `(None, None)`（不伪造 0）。

### 2.8 `infrastructure/rerank.py`
* **职责**：DashScope `qwen3.7-text-rerank` 客户端，严格执行在线预算超时封装。
* **数据结构**：
  * `RerankCandidateInput(candidate_id: str, text: str)`
  * `RerankScoredItem(candidate_id: str, score: float, rank: int)`
* **类与方法（`RerankClient`）**：
  * `__init__(self, base_url: str, api_key: str, model: str, *, default_timeout_seconds: float = 30.0) -> None`
  * `rerank(self, query: str, candidates: Sequence[RerankCandidateInput], *, top_n: int = 10, timeout_seconds: float | None = None) -> list[RerankScoredItem]` — 直接 POST 至完整 `RERANK_BASE_URL`（不追加路径），限制 `candidates <= 60`；任何超时或 HTTP 错误抛出 `UpstreamRerankError` 由 `retrieval/fusion.py` 捕获并降级 RRF 顺序。
  * `close(self) -> None`

### 2.9 `infrastructure/vision.py`
* **职责**：阿里云百炼 OCR（`qwen3.5-ocr`）与视觉描述（`qwen3-vl-plus`）客户端，内置出站合规用途闸门。
* **数据结构**：`VisionExtractionResult(ocr_text: str, visual_description: str, provider: str, model: str, usage_tokens: tuple[int | None, int | None])`
* **类与方法（`VisionClient`）**：
  * `__init__(self, settings: RuntimeConfig) -> None`
  * `assert_outbound_allowed(self, *, purpose: Literal["ingest_ocr", "ingest_vl", "chat_image"]) -> None` — 核验对应外发配置开关；`ingest_ocr`/`ingest_vl` 未开启时抛 `BusinessValidationError(OUTBOUND_POLICY_BLOCKED)`（用户主动 `chat_image` 提问单独校验开关）。
  * `extract_ocr_text(self, image_bytes: bytes, content_type: str, *, purpose: Literal["ingest_ocr", "chat_image"], timeout_seconds: float | None = None) -> tuple[str, tuple[int | None, int | None]]`
  * `describe_image(self, image_bytes: bytes, content_type: str, *, purpose: Literal["ingest_vl", "chat_image"], timeout_seconds: float | None = None) -> tuple[str, tuple[int | None, int | None]]`
  * `analyze_image(self, image_bytes: bytes, content_type: str, *, purpose_prefix: Literal["ingest", "chat_image"], timeout_seconds: float | None = None) -> VisionExtractionResult` — 依次调用 OCR + VL 并合并结果；日志仅记录字节数、用途、模型、耗时与结果码，绝不记录图像内容或 OCR 正文。
  * `close(self) -> None`

### 2.10 `infrastructure/checkpointer.py`
* **职责**：封装官方 `langgraph-checkpoint-postgres` 连接池、隔离 `langgraph` schema 的 `setup()` 初始化入口及终态 thread 删除接口（ADR 007）。
* **类与方法（`CheckpointerManager`）**：
  * `__init__(self, database_url: str, *, schema_name: str = "langgraph", min_size: int = 1, max_size: int = 8) -> None`
  * `build_psycopg_conninfo(database_url: str) -> str` — 将 SQLAlchemy `postgresql+psycopg://` 转换为 `psycopg` 原生 conninfo 并附带 `options=-csearch_path=<schema_name>`。
  * `setup(self) -> None` — 确保 schema 存在并执行官方 `PostgresSaver.setup()`（**仅由迁移/部署命令显式调用，不在 Web 请求路径自动 DDL**）。
  * `get_saver(self) -> Iterator[Any]` — `@contextmanager` 提供绑定连接池与 `autocommit=True, row_factory=dict_row` 的官方 `PostgresSaver` 实例。
  * `check_ready(self) -> bool` — 只读验证 `checkpoints` 表可查（`/health/ready`）。
  * `delete_thread(self, thread_id: str) -> None` — 调官方 `saver.delete_thread(thread_id)`（留存 90 天清理调用）。
  * `close(self) -> None`

### 2.11 `infrastructure/text_norm.py`
* **职责**：全局唯一的文本归一化、哈希摘要与轻量 Token 估算工具（供 `faq`、`gaps`、`analytics`、`chat`、`retrieval` 共用）。
* **函数**：
  * `normalize_question_text(text: str) -> str` — Unicode NFKC 归一化、首尾空白与连续空白折叠、小写化、去除尾部无语义标点（`?？!！。.`）。
  * `sha256_text(text: str) -> str` — UTF-8 编码后 SHA-256 十六进制。
  * `sha256_bytes(data: bytes) -> str`
  * `estimate_tokens(text: str) -> int` — 轻量估算（中文按约 1 字符 ≈ 1.5 token、ASCII 按约 4 字符 ≈ 1 token），用于多轮历史与工具输出预裁剪；精确用量仍以供应商 `usage_metadata` 为准。
  * `truncate_to_chars(text: str, max_chars: int, *, suffix: str = "
...[已截断]") -> str` — 工具输出与摘录受控截断（默认 24,000 字符上限）。

---

## 3. 数据库迁移与检查点初始化（`migrations/`）

* **`migrations/env.py`**：导入 `infrastructure.db.Base` 及全部域 `models.py`（确保 Alembic `target_metadata` 完整覆盖 45 张核心表 + `automation_notifications`），排除 `langgraph` schema，从 `DATABASE_URL` 读取连接。
* **`migrations/versions/0001_v1_initial_schema.py`**：
  * 幂等检查 `vector`、`pg_search` 扩展已就绪。
  * 创建全部 46 张业务表（含 `automation_notifications`）、外键、复合唯一约束（如 `categories (id, knowledge_base_id)`、`document_permissions` 四维逻辑唯一分支索引、`api_idempotency`、`outbox_messages`）。
  * 按 ParadeDB `0.28.4` 实测语法创建 `chunks` 中文 BM25 索引：`USING paradedb (id, (content::pdb.jieba))`；创建 `embeddings` pgvector HNSW 索引：`USING hnsw (embedding halfvec_cosine_ops)`。
* **`migrations/versions/0002_seed_v1_rbac_and_defaults.py`**：幂等写入系统权限码（13 个 API 权限键 + 对应 menu/button 键）、默认角色（`system_admin`、`knowledge_admin`、`employee`）、默认 `app_settings`（映射 `v1.config.example.yaml`）与 Qwen/DeepSeek 默认 `model_configs` 元数据（不含密钥）。
* **`src/knowledge_manager/cli.py`（运维初始化辅助入口，非业务模块）**：
  * `setup_checkpointer() -> int` — 显式初始化 `langgraph` schema 并调用 `CheckpointerManager.setup()`。
  * `seed_admin_user(username: str, password: str, department_name: str = "总部") -> int` — 本地冷启动创建首个系统管理员（仅 CLI 调用，密码 Argon2id 哈希）。
