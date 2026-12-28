# 04 · 闭环、运行态域与周边结构设计（FAQ、Gaps、Analytics、Agent、Automation、Frontend/Tests）

返回 [函数设计总纲](README.md) · 依据 [模块划分 07-11](../v1-modules/README.md)、[数据库设计](../v1-interfaces/database.md)、[ADR 007](../v1-architecture/adr/007-langgraph-runtime.md) 与 [OpenAPI 3.1](../../contracts/openapi.v1.yaml)。

---

## 1. FAQ 自学习与直答域（`src/knowledge_manager/faq/`）

* **拥有表**：`faq_clusters`, `faq_candidates`, `faqs`, `faq_sources`；Redis 前缀 `km:faq:*`。
* **`faq/__init__.py` 公开导出**：`FaqMatchResult`, `resolve_faq`, `invalidate_faq_cache`, `mine_faq_candidates`, `get_faq_mining_job`, `list_faq_candidates`, `review_faq_candidate`, `list_faqs`, `get_faq`, `update_faq`。

### 1.1 `faq/cache.py`
* `build_faq_exact_key(normalized_question: str, publish_version: int) -> str`
* `get_cached_faq_entry(redis: RedisClient, *, normalized_question: str, expected_publish_version: int) -> CachedFaqPayload | None`
* `set_cached_faq_entry(redis: RedisClient, *, normalized_question: str, payload: CachedFaqPayload, ttl_seconds: int) -> None` — 必须传显式 `ttl_seconds > 0`。
* `invalidate_faq_cache(redis: RedisClient, *, normalized_question: str | None = None) -> int` — 审核发布、编辑、下线或来源文档改动时清理对应缓存。

### 1.2 `faq/service.py`
* `resolve_faq(session, redis, embedding, *, settings, principal, scope, raw_question: str) -> FaqMatchResult`
  1. 若 `app_settings.faq_cache_enabled` 为 `False` 直接未命中。
  2. 调用 `text_norm.normalize_question_text(raw_question)`。
  3. 先查精确规范问题（可走版本号校验的 Redis 缓存，再兜底查 PG），未中再用 BGE-M3 计算问句向量匹配已发布 FAQ 余弦阈值（`faq_match_similarity`）。
  4. **强制全来源实时复验**：一条 FAQ 仅当其**全部** `faq_sources` 关联文档均满足当前启用、`active_generation == source.generation`、在用户 `scope` 内且通过 `iam.filter_readable_document_ids` 时才允许直答；若任一来源失效或无权，禁止直答并按是否存在受限来源设置 `has_restricted`。
* `mine_faq_candidates(session, embedding, *, window_days, min_frequency, cluster_similarity) -> UUID` — 从 `analytics` 去标识化高频问答投影读取样本，按语义聚类合并生成/更新 `faq_clusters` 与 `faq_candidates`。
* `review_faq_candidate` — 支持 `publish` / `reject` + `expected_version` 乐观锁；发布时写 `faqs`、`faq_sources` 与 `publish_version`，并触发 `invalidate_faq_cache`。
* `update_faq` — 更新文案、来源文档或上下线状态并自增 `publish_version`、清理缓存。

---

## 2. 知识缺口与补充任务域（`src/knowledge_manager/gaps/`）

* **拥有表**：`knowledge_gaps`, `gap_occurrences`, `knowledge_tasks`。
* **`gaps/__init__.py` 公开导出**：`record_qa_gap_if_needed`, `list_knowledge_gaps`, `get_knowledge_gap`, `create_knowledge_task`, `list_knowledge_tasks`, `update_knowledge_task`。
* **核心规则（`gaps/service.py`）**：
  * `should_record_gap(*, answer_mode: str, max_rerank_score: float | None, threshold: float) -> bool` — **严格实现**：仅当（无授权且无受限命中，即 `answer_mode == "no_match"`）OR（存在授权命中但 `max_rerank_score is not None and max_rerank_score < threshold`）时记为缺口；**纯权限受限（`answer_mode == "restricted"`）与降级未计算重排分（`max_rerank_score is None`）不记入缺口**。
  * `record_qa_gap_if_needed` — 使用 `qa_id` 写入 `gap_occurrences(qa_id PK/Unique)` 去重，`normalize_question_text` 聚合至 `(normalized_question, department_id)` 维度的 `knowledge_gaps`，更新 `frequency`、`max_rerank_score`、`first_at`/`last_at`。
  * `create_knowledge_task` — 从缺口一键转为任务；同一缺口最多存在一个未关闭（`open`/`in_progress`）任务，重复创建冲突返 `409 RESOURCE_IN_USE`。

---

## 3. 运营统计、审计与系统设置域（`src/knowledge_manager/analytics/`）

* **拥有表**：`qa_audit_logs`, `operation_audit_logs`, `analytics_buckets`, `model_configs`, `app_settings`。
* **`analytics/__init__.py` 公开导出**：`ModelConfigInfo`, `RuntimeThresholdSettings`, `record_qa_outcome`, `record_operation_audit`, `get_dashboard_overview`, `list_audit_metadata`, `get_audit_metadata`, `get_owner_qa_audit`, `list_available_models`, `list_model_configurations`, `update_model_configuration`, `get_runtime_settings`, `update_runtime_settings`, `resolve_model_spec`, `get_deidentified_high_freq_questions`, `aggregate_analytics_buckets`, `sweep_expired_records`。
* **关键设计（`analytics/service.py`）**：
  * `record_qa_outcome` — 以 `qa_id` 幂等落库 `qa_audit_logs` + `operation_audit_logs`（`action="qa.ask"`），**管理员审计 DTO（`AuditMetadata`）严格只返回元数据，不含问题正文和回答正文**。
  * `get_owner_qa_audit` — 强制校验 `qa_audit_logs.actor_id == principal.user_id`，再从本人会话记录读取问题与通过当前 ACL 核验后的引文，非本人一律 `404 ResourceNotFoundError`。
  * `get_dashboard_overview` — 使用 `ZoneInfo("Asia/Shanghai")` 解析 `[from, to]` 日界线后转 UTC 查询，聚合 `query_count`、`active_people`、`knowledge_units`、`faq_hit_rate`、`coverage`、`latency_ms(avg,p50,p90,p95,p99)`、`token_trend`、`latency_distribution`。
  * `update_model_configuration` — 校验 `provider in ("qwen", "deepseek")`、`base_url` 必须 HTTPS 且域名在 `get_allowed_model_hosts(settings)` 白名单；置 `is_default=True` 时同事务清空其他默认模型；绝不接受或返回 API Key。

---

## 4. LangGraph Agent 与审批域（`src/knowledge_manager/agent/`）

* **拥有表**：`agent_runs`, `agent_audit_logs`, `approvals`, `tool_effects`；图内态由官方 `langgraph.checkpoint.postgres.PostgresSaver` 存于 `langgraph` schema。
* **`agent/__init__.py` 公开导出**：`create_agent_run`, `get_agent_run`, `list_agent_runs`, `list_approvals`, `decide_approval`, `execute_agent_run`, `resume_agent_run`, `reconcile_agent_runs`。

### 4.1 `agent/state.py`
* `class AgentState(TypedDict)`: `run_id: str`, `actor_id: str`, `model_id: str`, `scope: dict[str, Any]`, `messages: Annotated[list[AnyMessage], add_messages]`, `iterations: int`, `input_tokens: int`, `output_tokens: int`, `pending_tool_call: dict[str, Any] | None`, `pending_approval_id: str | None`, `last_approval_decision: dict[str, Any] | None`, `repeat_call_tracker: dict[str, int]`, `final_result: str | None`, `error_code: str | None`。
* `trim_agent_messages(messages: Sequence[BaseMessage], *, max_context_tokens: int = 200000, keep_recent_tokens: int = 20000) -> list[BaseMessage]`

### 4.2 `agent/tools.py`
* `ToolRiskMetadata(name: str, risk: Literal["read", "write", "destructive"], requires_approval: bool)`
* `ToolRegistry` — V1 显式注册 4 个工具（所有输出经 `truncate_to_chars(..., 24000)`，超时 `60s`）：
  1. `search_knowledge(query: str) -> str`（`read`）：调用 `retrieval.search_evidence`
  2. `read_document(document_id: str, offset: int = 0) -> str`（`read`）：经 `knowledge` + `iam.is_document_readable` 读取当前生效切片文本
  3. `search_graph(query: str) -> str`（`read`）：调用 `graph.query_graph_evidence`
  4. `test_write(action_note: str, target: str) -> str`（`write`）：用于高风险审批演示与副作用 `tool_effects` 幂等落库。

### 4.3 `agent/graph.py`
* `build_agent_state_graph(*, container: AppContainer, checkpointer: Any, runtime_deps: AgentRuntimeContext) -> CompiledStateGraph`
* **显式节点与边（ADR 007）**：
  1. `prepare` — 检验执行主体可用、载入系统提示与初始输入、记录节点审计。
  2. `model` — 检查预算（`iterations < max_iterations`、`tokens < run_token_budget`）、检测重复调用告警/止损（3 次提醒 / 6 次终止）、绑定工具调用 `ChatModelFactory.load_chat_model(..., purpose="agent")`。
  3. `policy_guard` — 校验工具在白名单、参数符合 Schema、风险等级（`write`/`destructive` 转 `request_approval`，`read` 直达 `tools`）。
  4. `request_approval` — 按稳定 `tool_call_key` 幂等插入 `approvals`（若已存在对应 `approved`/`rejected` 跳过或直接沿用）。
  5. `await_approval` — **独立中断节点（仅可重放读取 + `langgraph.types.interrupt(...)`）**，返回批准/拒绝载荷给 `route_after_approval`。
  6. `tools` — 仅在无需审批或已批准后执行；写工具检查 `tool_effects(agent_run_id, tool_call_key)` 去重凭据，业务 DB 写入与凭据同事务提交，外部结果不明置 `needs_reconciliation=True`。
  7. `finalize` — 收敛最终 `result` 或 `error_code` 并记录完成态。

### 4.4 `agent/service.py`
* `create_agent_run` — 校验用户、Scope 与 `model_config.agent_enabled=True`，落 `agent_runs(status="queued")` + `outbox_messages(topic="agent.execute")`。
* `decide_approval` — 验证审批人有 `agent.approve`、审批为 `pending` 且未超 `expires_at`、`version == expected_version`，同事务更新 `approvals` 并插入 `outbox_messages(topic="agent.resume")`。
* `execute_agent_run` / `resume_agent_run` — 使用 Redis 短锁按 `run_id` 串行化（`agent:run:<id>`），重查执行者权限后以 `thread_id=str(run_id)` 编译图执行或 `Command(resume=...)` 恢复，检查图返回值存在 `__interrupt__` 时将 `agent_runs.status` 推进为 `waiting_approval`（不占执行预算/Worker 槽位），终态推进后回推关联的 `automation_runs`。

---

## 5. 自动化定时与运行域（`src/knowledge_manager/automation/`）

* **拥有表**：`automations`, `automation_schedules`, `automation_runs`, `automation_notifications`。
* **`automation/__init__.py` 公开导出**：`create_automation`, `get_automation`, `list_automations`, `update_automation`, `delete_automation`, `pause_automation`, `resume_automation`, `run_automation_now`, `list_automation_runs`, `get_automation_run`, `scan_due_automations`, `execute_automation_run`, `sync_automation_run_from_target`。
* **核心规则（`automation/service.py`）**：
  * `compute_next_run_at(schedule: Mapping[str, Any], *, now_utc: datetime, min_interval_minutes: int = 5) -> datetime | None` — 校验间隔 ≥ 5 分钟，使用 `croniter` + `ZoneInfo("Asia/Shanghai")` 计算下次执行并转回 UTC。
  * `scan_due_automations` — 扫描 `enabled` 且 `next_run_at <= now` 的计划：若存在未结束 run（含 `waiting_approval`）且 `overlap_policy == "skip"` 则跳过并更新下次计划时刻；否则以 `(automation_id, scheduled_at)` 唯一键插入 `automation_runs` 与 `outbox_messages(topic="automation.execute")`。
  * `execute_automation_run` — 重新调用 `iam.load_execution_principal(creator_id)`（若创建者禁用则失败计数并写通知）；`chat` 任务调用 `chat.run_sync_qa`，`agent` 任务调用 `agent.create_agent_run`（绑定单个 `agent_run_id`/`thread_id`）。
  * `sync_automation_run_from_target` — 接收来自 Chat/Agent 终态/等待审批的状态变更（带条件版本号保护），更新 `automation_runs.status`/`result`/`error_code`、生成 `automation_notifications`，连续失败达到 3 次时自动将计划置 `paused`。

---

## 6. 前端、测试与运维目录契约（后续切片落盘结构）

* **`frontend/`**：严格遵循 `docs/v1-interfaces/README.md` 划分 `router/`、`api/`、`pages/`、`components/`、`stores/`；浏览器仅走 `/api/v1/*` HTTP/SSE，不直连 Postgres/Redis/Neo4j/BGE-M3。
* **`tests/unit/`**：全量无外部中间件依赖单元测试（验证 OpenAPI 66 路径/97 操作契约、SSE 6 种帧 Schema、密码与 JWT/Refresh 轮换、四维 ACL 谓词、游标防篡改、幂等 409、RRF/降级、FAQ 全来源复验、Gap 规则、Agent StateGraph 节点/审批中断接线）。
* **`tests/integration/`**：面向虚拟机 ParadeDB (`0.28.4`) + Redis + Neo4j 验证迁移、中文 `pdb.jieba` BM25、pgvector HNSW、LangGraph Checkpoint 恢复与全链路隔离。
* **`deploy/`**：保持现有虚拟机 Docker Compose；后续可扩展 API/Worker 容器服务编排与备份恢复脚本。
