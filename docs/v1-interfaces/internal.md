# 后端模块、异步与基础设施接口

[接口设计总览](README.md) · [既有模块协作说明](../v1-modules/integration.md) · [数据库设计](database.md)

## 1. 调用方向

`api/ → 应用用例 → 本域规则和公开读写接口`；`workers/ → 同一应用用例`。部署组装数据库连接、模型工厂、临时文件库和 Redis broker。用例边界接收使用场景需要的 ID 和权限上下文，返回业务对象与类型化错误；路由在外层转换为 OpenAPI DTO。领域对象内部的发布状态和 ORM 关系不能从 HTTP 直接改写。

| 内部接口 | 调用关系 | 最小输入／输出 | 一致性 |
| --- | --- | --- | --- |
| `authenticate_request`／`load_execution_principal` | API／Worker → IAM | token 或主体 ID → 当前主体、有效角色、功能权限 | Worker 重读有效身份。审批人和执行者分别检查 |
| `resolve_document_scope` | Retrieval、Chat、FAQ、Graph、文件入口 → Knowledge/IAM | 主体 + 明确库范围 → 可读条件或授权证据 | 可读须满足启用、active 代次及 ACL。越权选择不扩大访问 |
| `stage_generation`、`publish_generation` | Ingest → Knowledge | document ID、目标代次、阶段结果 → 发布/陈旧/未就绪 | 比较最新目标代次；成功前旧代次仍供查询 |
| `stage_index`／`search_evidence` | 导入、Chat、Agent → Retrieval | 切片、代次、查询、主体和截止时间 → 授权候选、重排分、受限布尔 | SQL 权限约束下推；降级时重排分为空 |
| `query_graph_evidence` | Retrieval、Graph API、Agent → Graph | 实体与范围 → 经证据映射核验的关系和引用 | Neo4j 候选 ID 留在内部；关系结果需要至少一个可访问证据 |
| `resolve_faq` | Chat → FAQ | 规范化问题、范围、主体 → 直答或未命中、受限布尔 | 同时校验发布版本、所有来源、代次和当前授权 |
| `load_chat_model` | Chat、Agent → 模型工厂 | 供应商配置、用途、能力及超时 → LangChain ChatModel | 同一模型重试，Agent 配置完成多轮工具往返验收后启用 |
| `start_answer`、`record_qa_outcome` | API／自动化 → Chat → Analytics | 稳定问答 ID、上下文 → 事件流或已落库终态 | 审计投影和下游事件按问答 ID 去重 |
| `start_agent`、`decide_approval`、`resume_agent` | API／自动化／Worker → Agent | run ID、审批 ID、决定版本 → 状态投影 | 以 checkpoint 恢复图，按运行串行；副作用以逻辑工具调用标识去重 |

## 2. Celery 任务和业务事件

| 逻辑任务 | 任务输入 | 完成条件与重复处理 |
| --- | --- | --- |
| `document.ingest` | `job_id` | Worker 领取目标代次。阶段重试复用同一作业；发布按预期代次。 |
| `document.cleanup_generation` | `document_id`、`generation` | 旧内容已失效，物理清理按文档和代次重复执行。 |
| `faq.mine` | `job_id` | 读去标识化投影，候选逻辑簇键唯一。 |
| `analytics.aggregate` | `job_id` | 同一分桶和维度可覆盖重算，看板等待读模型。 |
| `automation.scan_due` | 扫描时间 | Beat 只触发扫描，预定任务靠计划 ID 和预定时刻唯一。 |
| `automation.execute` | `automation_run_id` | 重查创建者；按类型复用 Chat／Agent，绑定同一个执行 ID。 |
| `agent.execute` / `agent.resume` | `agent_run_id`／加 `approval_id` | 恢复同一 LangGraph thread。决定有效、身份可用并复验工具权限后才执行。 |
| `retention.sweep` | `job_id` | 由表所有者按到期范围清理；避开活跃作业和未消费中断。 |

消息信封由版本、消息 ID、业务 ID、相关请求 ID 和入队时间组成。消息不含文档原文、Cookie、访问令牌或审批参数；审批参数仅在受限业务记录中读取。路由使用稳定任务名，版本加在任务契约，业务参数从 PostgreSQL 加载。待投递记录与业务写入同事务落库，发送者按租约补投，消费者用业务唯一键与状态条件更新处理至少一次投递。Redis 投递成功不代表业务完成。

问答终态事件以 `qa_id` 为基础键，向 Analytics 提供状态、可读来源、预算/耗时及受限布尔；原文由受限投影按用途读取。Agent 终态或等待审批事件以 `agent_run_id + status_version` 去重，Automation 更新自己的投影。前端只查询受权限限制的业务 API。

## 3. 基础设施调用面

| 边界 | 后端调用约定 |
| --- | --- |
| PostgreSQL／ParadeDB | API／Worker 独立受限池。数据库事务由应用用例掌握，检索原生 SQL 参数化，数据库地址按环境设置。 |
| Redis | Celery broker、受版本控制的 FAQ/短期缓存、进度通知；TTL 必须明确。用数据库校验权威状态。 |
| Neo4j | 使用专用 Bolt 驱动和参数化 Cypher。写证据按文档代次去重；读取后以 PostgreSQL 核验来源。 |
| 文件 | `put/open/delete(storage_key)` 使用受控根目录；元数据保存相对路径。浏览器只能调用授权下载 HTTP API。 |
| 本地 BGE-M3 | API 和 Worker 来自同一模型客户端。文本批量输入 → 同序 1024 维向量，附模型版本；容量限制和在线优先级在模型进程控制。服务限开发机或内网，不暴露到 Web。 |
| Qwen／DeepSeek | 共用 LangChain ChatModel 工厂。输入为授权上下文和规定字段；文本流、工具绑定、使用量和错误在用例映射。 |
| DashScope 重排／OCR／VL | 独立用途适配器与超时。仅发送授权候选或符合外发边界的文件内容，日志只留请求元数据。 |
| LangGraph 官方 saver | 官方初始化命令创建独立 schema，使用专用连接池。以 `thread_id=str(agent_run_id)` 读取或恢复当前图；终态清理走 saver API。 |

部署开发连接法和 Compose 已由项目 [部署说明](../../deploy/README.md) 固定。前端没有数据库或队列凭据。实际中间件端口、模型凭据、GPU 服务 URL 由后端环境配置提供。

