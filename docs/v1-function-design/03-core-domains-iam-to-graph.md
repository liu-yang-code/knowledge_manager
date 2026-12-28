# 03 · 核心域函数设计（IAM、Knowledge、Ingest、Retrieval、Chat、Graph）

返回 [函数设计总纲](README.md) · 依据 [模块划分 01-06](../v1-modules/README.md)、[数据库设计](../v1-interfaces/database.md) 与 [后端内部接口](../v1-interfaces/internal.md)。

> 约定：跨模块仅允许导入各域 `__init__.py` 公开符号；禁止在其他模块重定义四维 ACL、游标编解码、RRF/重排降级或对话 Prompt 裁剪函数。

---

## 1. IAM 身份与权限域（`src/knowledge_manager/iam/`）

* **拥有表**：`departments`, `users`, `roles`, `permissions`, `user_roles`, `role_permissions`, `auth_sessions`, `document_permissions`, `document_acl_versions`。
* **`iam/__init__.py` 公开导出**：`Principal`, `DocumentAclSnapshot`, `authenticate_request`, `load_execution_principal`, `require_permission`, `check_permission`, `build_document_acl_filter`, `is_document_readable`, `replace_document_acl`, `get_document_acl`, `delete_document_acl_rows`。

### 1.1 `iam/security.py`
* `normalize_username(username: str) -> str`
* `validate_password_policy(password: str, policy: PasswordPolicy) -> None` — 校验长度（8..32）、字母、数字及特殊字符规则；失败抛 `BusinessValidationError`。
* `hash_password(password: str) -> str` — 使用 Argon2id (`argon2.PasswordHasher`) 生成哈希。
* `verify_password(password_hash: str, plain_password: str) -> bool`
* `issue_access_token(user_id: UUID, session_id: UUID, *, secret: str, ttl_seconds: int, now: datetime) -> str` — HS256 JWT（含 `sub`, `sid`, `iat`, `exp`, `jti`）。
* `decode_access_token(token: str, *, secret: str) -> TokenClaims` — 验签及过期检查；失效抛 `AuthenticationError(TOKEN_INVALID)`。
* `generate_refresh_token() -> tuple[str, str]` — 返回 `(raw_cookie_token, sha256_verifier_hex)`（数据库仅存 verifier）。
* `hash_refresh_token(raw_token: str) -> str`

### 1.2 `iam/acl.py`
* **职责**：**全项目唯一四维文档 ACL 表达式与可见性核验源**。
* **函数**：
  * `resolve_ancestor_department_ids(session: Session, department_id: UUID | None) -> tuple[UUID, ...]` — 使用 PostgreSQL 递归 CTE（带环防护 `depth < 64`）返回用户直属部门及其所有祖先（含自身），等价于“授予某部门即覆盖下级”。
  * `build_document_acl_filter(doc_alias: Any, principal: Principal) -> ColumnElement[bool]` — 构造唯一 SQL 谓词：`EXISTS (SELECT 1 FROM document_permissions dp WHERE dp.document_id = doc.id AND (dp.scope_type = 'global' OR dp.department_id = ANY(:ancestors) OR dp.role_id = ANY(:roles) OR dp.user_id = :user_id))`。
  * `is_document_readable(session: Session, document_id: UUID, principal: Principal) -> bool` — 单文档实时可读判别（启用、`active_generation IS NOT NULL`、`deleted_at IS NULL` 且满足四维 ACL）。
  * `filter_readable_document_ids(session: Session, document_ids: Sequence[UUID], principal: Principal) -> set[UUID]` — 批量实时复验（供 FAQ 全来源检查、图谱来源校验与历史引文回看复用）。

### 1.3 `iam/repository.py`
* 封装 `departments`、`users`、`roles`、`permissions`、`auth_sessions`、`document_permissions`、`document_acl_versions` CRUD、环检测（`assert_no_department_cycle`）、条件乐观锁更新（`UPDATE ... WHERE id=:id AND version=:expected_version`）与 `auth_sessions` 原子轮换。

### 1.4 `iam/service.py`
* **认证与执行主体**：
  * `login(session: Session, *, settings: RuntimeConfig, username: str, password: str) -> LoginResult`
  * `refresh_session(session: Session, *, settings: RuntimeConfig, raw_refresh_token: str) -> LoginResult`
  * `logout(session: Session, *, raw_refresh_token: str | None, principal: Principal | None) -> None`
  * `authenticate_request(session: Session, *, settings: RuntimeConfig, access_token: str) -> Principal` — 查会话未被撤销/停用且 `users.enabled=True`、聚合角色、功能权限与祖先部门链。
  * `load_execution_principal(session: Session, user_id: UUID) -> Principal` — Worker 恢复/自动化执行前重查最新生效角色与部门；若用户禁用或不存在抛 `PermissionDeniedError` / `AuthenticationError`。
  * `require_permission(principal: Principal, permission_key: str) -> Principal` / `check_permission(principal: Principal, permission_key: str) -> bool`
* **组织与权限 CRUD**：
  * `list_departments`, `create_department`, `get_department`, `update_department`, `delete_department`
  * `list_roles`, `create_role`, `get_role`, `update_role`, `delete_role`（校验不允许删除仍有用户绑定的角色 -> 409 `RESOURCE_IN_USE`）
  * `list_users`, `create_user`, `get_user`, `update_user`（若停用账号，同步撤销其 `auth_sessions`）、`delete_user`, `reset_user_password`
  * `list_function_permissions`
* **文档授权**：
  * `get_document_acl(session: Session, document_id: UUID) -> DocumentAclSnapshot`
  * `replace_document_acl(session: Session, *, document_id: UUID, expected_version: int, global_access: bool, department_ids: Sequence[UUID], role_ids: Sequence[UUID], user_ids: Sequence[UUID], actor_id: UUID) -> DocumentAclSnapshot` — 校验目标部门/角色/用户存在且同事务递增 `document_acl_versions.version`。

---

## 2. 知识库与文档域（`src/knowledge_manager/knowledge/`）

* **拥有表**：`knowledge_bases`, `categories`, `documents`, `document_generations`, `document_assets`, `chunks`。
* **`knowledge/__init__.py` 公开导出**：`DocumentScope`, `CitationRecord`, `resolve_read_scope`, `verify_citations_access`, `get_document_meta`, `stage_generation`, `publish_generation`, `mark_generation_failed`, `list_chunks_by_generation`。

### 2.1 `knowledge/scope.py`
* **职责**：将 API `Scope` 解析为真实可读范围，并执行文档/切片/资产访问与历史引文实时复验。
* **函数**：
  * `resolve_read_scope(session: Session, *, principal: Principal, scope_mode: Literal["all_readable", "selection"], selected_kb_ids: Sequence[UUID] = ()) -> DocumentScope` — 若 `selection` 中所有库均越权/不存在，返回 `empty=True`（绝不降级放宽为 `all_readable`）。
  * `verify_citations_access(session: Session, *, citations: Sequence[CitationCandidate], principal: Principal) -> tuple[list[CitationCandidate], bool]` — 核验当前文档启用、代次等于 `active_generation` 与实时 ACL；任意来源被撤权或过期返回 `(authorized_list, has_restricted=True)`。

### 2.2 `knowledge/repository.py` & `knowledge/service.py`
* `list_knowledge_bases(session, *, principal, view, cursor, limit)`
* `create_knowledge_base`, `get_knowledge_base`, `update_knowledge_base`, `delete_knowledge_base`（库下仍有未删文档返回 409 `RESOURCE_IN_USE`）
* `list_categories`, `create_category`, `update_category`, `delete_category`
* `list_documents`, `create_manual_text_document`（幂等 + 同事务写 `documents`/`document_generations`/`ingest_jobs`/`outbox_messages`）、`get_document`, `update_document`, `delete_document`（软删即刻清除可见性并入队后台清理）
* `download_document_asset(session, storage, *, principal, document_id, asset_id) -> AssetDownload` — 实时校验 `is_document_readable` 与 `generation == active_generation`，未授权一律抛 `ResourceNotFoundError`（防枚举）
* `list_chunks`, `create_chunk`, `get_chunk`, `update_chunk`, `delete_chunk` — 切片人工增改删基于 `expected_generation == active_generation`，同步写入增量向量/BM25 并更新引用安全。
* `stage_generation` / `publish_generation` — 验证 `documents.target_generation == generation`，原子切换 `active_generation` 指针并记录审计/清理旧代次事件。

---

## 3. 文档导入与解析域（`src/knowledge_manager/ingest/`）

* **拥有表**：`import_batches`, `ingest_jobs`。
* **`ingest/__init__.py` 公开导出**：`create_import_batch`, `replace_document_upload`, `get_import_batch`, `get_import_job`, `retry_import_job`, `process_ingest_job`, `recover_stale_ingest_jobs`。

### 3.1 `ingest/parsers.py`
* `detect_file_type(filename: str, head_bytes: bytes) -> Literal["txt", "md", "pdf", "docx", "doc", "jpg", "jpeg", "png"]` — 校验扩展名与魔数，非法类型抛 `BusinessValidationError`。
* `parse_document_bytes(file_type: str, data: bytes, *, max_pdf_pages: int = 200) -> ParsedDocument` — 分别处理 TXT/MD（UTF-8/GBK 容错）、PDF（`pypdf`，校验页数 `<= max_pdf_pages` 并提取页码 `page`）、DOCX/DOC（段落与嵌入图片提取）、纯图片文件。

### 3.2 `ingest/chunker.py`
* `split_text_chunks(sections: Sequence[ParsedSection], *, chunk_size: int = 512, overlap: int = 80) -> list[ChunkDraft]` — 按段落/字符滑动分块并生成 `Location(page, section, start_offset, end_offset)`。
* `enrich_images_with_vision(images: Sequence[ExtractedImage], vision: VisionClient, *, timeout_seconds: int) -> list[ChunkDraft]` — 受 `VisionClient.assert_outbound_allowed(purpose="ingest_ocr"/"ingest_vl")` 保护，将 OCR 文本 + VL 描述合并为标准文本切片并保留 `asset_id`。

### 3.3 `ingest/repository.py` & `ingest/service.py`
* `create_import_batch` / `replace_document_upload` — 使用流式上传校验字节上限（`50MB`）、数量上限（`50`）、`sanitize_relative_path`、幂等表 `claim/complete`，文件落 `LocalFileStorage` 与数据库同事务写 `import_batches`、`documents`、`document_generations`、`document_assets`、`ingest_jobs` 与 `outbox_messages(topic="document.ingest")`；异常时回收孤立临时文件。
* `process_ingest_job(session_factory, container, *, job_id: UUID) -> None` — Worker 领取租约，依次执行解析 → 分块（含图片 OCR/VL）→ BGE-M3 批量向量化 → 写 `chunks`/`embeddings` → 条件抽取图谱（`graph.stage_graph_evidence`）→ `knowledge.publish_generation`。失败区分可重试/不可重试错误码，记录公开错误摘要。

---

## 4. 混合检索与重排域（`src/knowledge_manager/retrieval/`）

* **拥有索引访问**：`embeddings`（写入/删除归本域，与 `chunks` 关联只读检索）。
* **`retrieval/__init__.py` 公开导出**：`EvidenceItem`, `RetrievalOutput`, `stage_generation_index`, `delete_generation_index`, `search_evidence`, `search_faq_vectors`。

### 4.1 `retrieval/repository.py`
* `insert_embeddings(session: Session, items: Sequence[tuple[UUID, str, list[float]]]) -> None`
* `delete_embeddings_by_generation(session: Session, *, document_id: UUID, generation: int) -> int`
* `query_vector_candidates(session: Session, *, query_vector: list[float], model_version: str, principal: Principal, scope: DocumentScope, top_k: int = 30, threshold: float = 0.2) -> list[RawHit]` — 参数化 `halfvec_cosine_ops` 相似度查询，SQL 层内联 `iam.build_document_acl_filter` 与 `active_generation = chunks.generation`。
* `query_bm25_candidates(session: Session, *, query_text: str, principal: Principal, scope: DocumentScope, top_k: int = 30, threshold: float = 0.3) -> list[RawHit]` — **严格使用 ParadeDB 0.28.4 语法**：`c.content ||| :q` + `paradedb.score(c.id)` + 同组 ACL 与代次过滤。
* `probe_restricted_exists(session: Session, *, query_vector: list[float], model_version: str, query_text: str, principal: Principal, scope: DocumentScope, vector_threshold: float, keyword_threshold: float) -> bool` — 仅返回布尔值：检验是否存在命中阈值但未对当前主体授权的启用文档（绝不泄漏任何文档 ID、标题或计数）。

### 4.2 `retrieval/fusion.py`
* `fuse_rrf_and_graph(vector_hits: Sequence[RawHit], bm25_hits: Sequence[RawHit], graph_hits: Sequence[RawHit], *, rrf_k: int = 60, vector_weight: float = 0.7, keyword_weight: float = 0.3, max_candidates: int = 60) -> list[FusedCandidate]` — RRF 融合 + 按 `chunk_id` 去重 + 图谱实体关联切片合流。
* `rerank_or_fallback(rerank_client: RerankClient, *, query: str, candidates: Sequence[FusedCandidate], top_k: int = 10, timeout_seconds: int = 30) -> tuple[list[RankedEvidence], Literal["rerank", "rrf"], float | None]` — 失败或超时时自动降级返回 RRF 前 `top_k` 并置 `ranking="rrf"`、`max_rerank_score=None`。

### 4.3 `retrieval/service.py`
* `stage_generation_index` / `delete_generation_index` / `search_evidence` — 整合嵌入、受限探针、向量+BM25、可选图谱合流与重排降级；若检索范围 `empty=True` 直接返回空结果（如存在受限范围则 `has_restricted` 按探测结果置位）。

---

## 5. 会话与流式问答域（`src/knowledge_manager/chat/`）

* **拥有表**：`conversations`, `qa_runs`, `messages`, `message_citations`。
* **`chat/__init__.py` 公开导出**：`ConversationDetail`, `QaStatusDetail`, `create_conversation`, `list_conversations`, `get_conversation`, `update_conversation`, `delete_conversation`, `list_messages`, `prepare_chat_turn`, `stream_chat_events`, `run_sync_qa`, `get_qa_status`。

### 5.1 `chat/prompt.py`
* `select_recent_history(messages: Sequence[HistoryMessage], *, max_rounds: int = 5, max_tokens: int = 8000) -> list[BaseMessage]` — 严格截取最近 `max_rounds` 轮并控制在 `max_tokens` 以内。
* `build_rag_messages(*, question: str, image_context: str | None, history: Sequence[BaseMessage], evidence: Sequence[EvidenceItem]) -> list[BaseMessage]` — 构造系统提示词、带编号引文上下文与用户问题。
* `parse_suggested_questions(raw_answer: str) -> list[str]` — 提取推荐追问（最多 3 条，单条 ≤ 160 字符）。

### 5.2 `chat/service.py`
* 会话 CRUD（按 `owner_id == principal.user_id` 强制隔离；`list_messages` 实时调用 `knowledge.verify_citations_access` 裁剪已过期/被撤权引文）。
* `prepare_chat_turn` — 幂等校验（若同一幂等键仍在运行中抛 `StreamInProgressError(qa_id=...)`，若已完成则标记可重放终态帧）、校验会话所有权与模型配置（`qwen`/`deepseek`）、若有图片则校验 `50MB` 与类型并调用 `VisionClient.analyze_image(..., purpose_prefix="chat_image")`（在开启 SSE 响应前完成鉴权与校验）。
* `stream_chat_events` — 输出 SSE：`start(attempt=1, reset=False)` → 先查 `faq.resolve_faq`（命中直答输出文本与核验后引用 → `done(answer_mode="faq", message_id=...)`）→ 未命中则 `retrieval.search_evidence` → 仅当无可读且 `has_restricted=True` 时走 `done(answer_mode="restricted")`；无命中且无受限时走 `done(answer_mode="no_match")`；否则调 `ChatModelFactory.load_chat_model` 流式生成（若首包前/中断且允许同模型重试，自增 `attempt` 发 `start(reset=True)`），先落库 `messages`/`message_citations`/`qa_runs` 并通过 `analytics.record_qa_outcome` + `gaps.record_qa_gap_if_needed` 记录审计与缺口，再发 `done(message_id=...)`。
* `run_sync_qa` — 供 Automation 复用同套问答逻辑，返回落库后的 `QaStatusDetail`。

---

## 6. 知识图谱证据域（`src/knowledge_manager/graph/`）

* **拥有表**：`graph_entities`, `graph_evidence` 及 Neo4j `(:Entity)` / `(:Evidence)` 投影。
* **`graph/__init__.py` 公开导出**：`GraphTripleResult`, `stage_graph_evidence`, `delete_graph_evidence`, `query_graph_evidence`。

### 6.1 `graph/extractor.py`
* `extract_triples_from_chunks(llm_factory: ChatModelFactory, settings: RuntimeConfig, model_spec: ModelSpec, chunks: Sequence[ChunkInput], *, extraction_version: str = "v1") -> list[ExtractedTriple]` — 检查 `outbound_graph_extract_enabled`；若未开启则返回空列表降级，不阻断文档入库；输出经 Pydantic 严格校验并按稳定键 `(subject, predicate, object, chunk_id, extraction_version)` 去重。

### 6.2 `graph/repository.py` & `graph/service.py`
* `stage_graph_evidence` — 先写入 PostgreSQL `graph_entities` / `graph_evidence`，再幂等 `MERGE` 到 Neo4j；若 Neo4j 暂不可用记录告警并保持 PostgreSQL 为权威事实源。
* `delete_graph_evidence` — 按 `(document_id, generation)` 清理 PostgreSQL 证据与 Neo4j 边。
* `query_graph_evidence(session, neo4j, *, principal, scope, query, limit=10) -> tuple[list[GraphTripleResult], bool]` — 从 Neo4j/PG 按实体召回关系候选，**强制经 PostgreSQL 关联 `documents`/`chunks`/`iam.build_document_acl_filter` 复验**，仅返回至少拥有一条可读有效代次来源的关系；若存在被过滤受限来源则附带 `restricted=True`。**严禁依赖 `retrieval/`**。
