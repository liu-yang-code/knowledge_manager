# PostgreSQL 数据库接口设计

[目录及 Web 接口](README.md) · [内部与异步契约](internal.md) · [OpenAPI](../../contracts/openapi.v1.yaml)

## 1. 存储边界

| 存储 | 负责 | 恢复方式 |
| --- | --- | --- |
| ParadeDB PostgreSQL | 业务表、ACL、会话、作业、审批和审计；pgvector、pg_search；官方 LangGraph 检查点 | 业务表与 checkpoint 同批备份。数据库承担状态恢复和补投 |
| Redis | Celery 消息队列、FAQ 缓存、短期进度通知 | 作业和待投递记录重建队列，发布版本重建缓存 |
| Neo4j | 实体、关系以及来源证据投影 | 从 PostgreSQL 证据映射或同批快照恢复 |
| 文件卷 | 原文件和图片 | 与文档代次及元数据备份对应；按存储键校验 |

沿用开发 Compose 的 ParadeDB PostgreSQL。业务表采用既有默认 `public` schema，LangGraph saver 使用 `langgraph` 独立 schema 和受限连接。迁移角色负责 DDL、扩展检查和 saver 初始化；Web/Worker 使用运行时权限。配置与连接凭据参见[部署说明](../../deploy/README.md)，浏览器不直接访问中间件。

## 2. 公共类型和约束

- 公共主键使用 UUID，时间使用 `timestamptz`，UTC 存储。计数、版本和编号是有边界的整数；索引代次在同一文档内递增。接口中的 `version` 是乐观锁版本，和索引 `generation` 独立。
- 状态值用受约束文本。列表常用索引为 `(作用域, created_at DESC, id DESC)`。需要稳定排序的知识或配置清单可用明确的 `id` 末级排序。
- 正常业务表在同一事务维护外键完整性，不因删除源数据级联删除需要留存的审计/会话。历史引用中的 ID 可以保留为不可解析的定位标识，访问时重新核验 ACL 和当前代次。
- JSONB 用于位置（页、章节、字符偏移）、可变结构快照及受控载荷。权限、作业状态、主体、金额/计数类指标等需要约束和索引的字段独立存列。

## 3. 表、字段和关键索引

### 3.1 IAM 与文档授权

| 表 | 主字段 | 约束和索引 |
| --- | --- | --- |
| `departments` | id, parent_id, name, version | parent 可空，引用自身；parent 索引。应用事务防止并发调整形成环 |
| `users` | id, username, display_name, department_id, password_hash, enabled, version | 正规化用户名唯一；直属部门必填、索引。密码仅存 Argon2id 哈希 |
| `roles, permissions` | id, key, name/label, version | role.key、permission.key 唯一；permission.kind 为 menu/button/api |
| `user_roles, role_permissions` | user_id/role_id, role_id/permission_id | 两端外键，组合主键；反查索引 |
| `auth_sessions` | id, user_id, refresh_verifier, rotation_version, expires_at, revoked_at | 当前 verifier 不存原令牌。按 user_id 查当前会话；刷新用条件更新 |
| `document_permissions` | id, document_id, scope_type, department_id, role_id, user_id | global 时目标为空，其余 scope 各自仅允许对应目标列非空，外键有效。文档与各目标的逻辑唯一性含 global（PostgreSQL 唯一约束或分支唯一索引）；按文档和各目标查询 |
| `document_acl_versions` | document_id, version, updated_at | document_id 为 PK；整组替换和版本递增同事务 |

用户直属部门的祖先（含自身）匹配文档授予的部门，等价于授予覆盖其下级。四个作用域取 OR。普通用户刚创建的文档没有授予时默认拒绝。

### 3.2 知识、索引和导入

| 表 | 主字段 | 约束和索引 |
| --- | --- | --- |
| `knowledge_bases` | id, name, description, version, created_at | 库名称唯一；删除前检查是否仍有文档或范围引用 |
| `categories` | id, knowledge_base_id, name, version | 同库名称唯一；提供 `(id,knowledge_base_id)` 唯一键供文档验证目录归属 |
| `documents` | id, knowledge_base_id, category_id, title, relative_path, enabled, version, active_generation, target_generation, deleted_at, updated_at | 按库、分类和状态过滤。category 可空；类别外键同时核验所属知识库 |
| `document_generations` | document_id, generation, stage, source_asset_id, created_at | 组合主键 `(document_id,generation)`；文档的 active 指针只在发布事务更新。初始没有 active 代次 |
| `document_assets` | id, document_id, generation, storage_key, content_type, size, digest, locator | 引用所属代次；物理文件存文件卷。唯一存储键，按文档与代次查授权原件 |
| `chunks` | id, document_id, generation, chunk_index, content, source_locator, asset_id | 按代次定位与去重；同一文档代次的 chunk_index 唯一。pg_search BM25 查正文、配置中文分词；按查询计划确认组合过滤 |
| `embeddings` | chunk_id, model_version, embedding halfvec(1024) | 主键为切片和模型版本。HNSW 余弦检索；检索回关联切片与当前文档代次并复验 ACL。评估高选择性 ACL 下的 Top-K 召回 |
| `import_batches, ingest_jobs` | 批次 id、主体、知识库；作业 id、批次/文档/目标代次、状态、尝试数、可公开错误、租约 | 批次按主体和创建时间索引；同文档目标代次一条逻辑发布作业；重试沿用该作业。定时扫描未结束及租约过期任务 |

### 3.3 问答、FAQ、图谱、知识缺口

| 表 | 主字段 | 约束和索引 |
| --- | --- | --- |
| `conversations, qa_runs, messages` | 会话 id、owner_id、标题、版本；问答 id、会话、操作者、状态、模型、用量；消息 id、会话、qa_id、role、内容、时间 | 会话按 owner 和更新时刻索引；每轮一条用户消息与最多一条有效最终助手消息。重试的临时增量不当作第二条回答 |
| `message_citations` | message_id、document_id、generation、chunk_id、定位快照 | 唯一消息与来源。历史来源失效时仍可查问答状态，但过期/无权引文正文与文件不返回 |
| `faq_clusters, faq_candidates` | 聚类键、归一问题、频次、置信度、候选状态、审核版本 | 聚类产生的候选按窗口和逻辑簇去重。FAQ 审核持久化决定 |
| `faqs, faq_sources` | FAQ id、问题、答案、发布版本；来源文档、代次与发布版本 | 按状态和规范问题索引；可使用同模型的 FAQ 查询向量。全部关联来源可读才直答 |
| `knowledge_gaps, gap_occurrences, knowledge_tasks` | 缺口簇、部门、窗口、最高有效分；qa_id、gap_id；任务 id、gap_id、状态、关联文档、版本 | occurrence 的 qa_id 唯一；同缺口最多一个活跃任务。若关联多个文档用关系表 |
| `graph_entities, graph_evidence` | 实体 ID、名称和类型；关系逻辑键、文档、代次、切片、抽取版本 | 证据唯一键包含关系、来源与抽取版本。Neo4j 投影按证据键去重 |
| `qa_audit_logs, operation_audit_logs, analytics_buckets` | 审计 id、业务标识、执行者、时间、结果/耗时/用量；聚合时段及维度 | qa_id 去重；按时间/主体查询。管理员 DTO 仅元数据，原文按本人视图从受控记录读取 |
| `model_configs, app_settings` | 模型 id、供应商、配置名、端点、启用/默认标记与版本；阈值与 FAQ 开关及版本 | 对话模型来自 Qwen/DeepSeek；有效默认模型同一时刻最多一个。密钥由环境注入 |

### 3.4 Agent、自动化及可靠投递

| 表 | 主字段 | 约束和索引 |
| --- | --- | --- |
| `agent_runs, agent_audit_logs` | 运行 id、owner、状态投影、图版本、模型、结果与版本；节点事件、用量、时间与错误 | 运行 id 等于官方 saver thread_id 的字符串。审计事件稳定键去重；图位置由 saver 持有 |
| `approvals` | id, run_id, tool_call_key, args_reference, status, version, approver_id, expires_at, decided_at | 按运行及逻辑工具调用唯一；同运行只允许一个活跃审批。决定经版本比较和单次状态变更 |
| `tool_effects` | agent_run_id, tool_call_key, effect_state, result_reference | 组合唯一。仅记录写副作用凭据与结果，不作为图节点调度表 |
| `automations, automation_schedules, automation_runs` | 计划所有者、类型、策略和版本；表达式与下次执行时刻；状态、调度时刻、目标执行 ID、状态版本 | 计划到期扫描按启用状态和下次执行时刻；周期发起有唯一 `(automation_id,scheduled_at)`，手动执行单独以请求幂等键去重 |
| `outbox_messages` | id, topic, subject_id, operation_key, state, retry_count, available_at, lease_until | `(topic,operation_key)` 唯一；尚待投递按可用时间与状态扫描 |
| `api_idempotency` | actor_id, operation, target_key, request_key, request_fingerprint, result_reference, expires_at | 组合唯一，同一键的有效参数指纹必须一致。保存资源或问答标识，敏感请求正文不放入去重表 |

## 4. 迁移、事务、清理

1. **扩展与基础表。** 按当前镜像检查 `vector`、`pg_search`，建立 IAM、知识目录、ACL、导入作业、幂等与 outbox；随后加入索引、问答与运营。正式迁移以 Alembic 版本为准，冷启动和已有开发数据库都走同一版本链。
2. **代次事务。** 上传原件先暂存并校验；文档、目标代次、作业与 outbox 同事务落库。暂存文件若未形成引用需回收。后台各投影按代次写，待必需检查通过后比较当前目标代次再发布。停用/删除同步更新可见性，后台清理物理记录。
3. **审批和一致性。** 业务迁移后单独运行官方 Postgres saver 的 `setup()`。审批决定与恢复消息同业务事务写入，恢复时校验当前 thread 和工具调用。能在业务库完成的写操作，将去重凭据与业务写入放同事务。外部结果不确定时记录待核对。
4. **运行与留存。** 会话、审计、审批和终态 thread 按 90 天基线清理。检查点使用官方 thread 删除方法。定期做业务库与文件备份，包含审批和 checkpoint schema。RPO≤24 小时、RTO≤4 小时需实测；恢复后先对账业务运行、审批、消息和索引代次。
5. **SQL 验收。** 以目标 ParadeDB 版本实际验证 bm25 中文分词、向量维度和 HNSW 查询计划。对部门树、向量 ACL、高频 FAQ 匹配、作业扫描和审计分页使用实际约束做集成测试，记录 `EXPLAIN` 和冷热并发数据。

