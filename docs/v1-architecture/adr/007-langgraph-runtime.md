# ADR 007 · StateGraph、审批中断与 PostgreSQL 检查点

**决策。** 使用 LangGraph `StateGraph` 表达模型/工具循环、条件边和终态。选择显式图以保留现有业务的权限、审批、预算及审计节点。LangChain 提供 ChatModel、消息和工具接口。Celery Worker 负责开始或恢复一次执行片段。每个 Agent 运行使用唯一 `thread_id=str(agent_runs.id)`，编译图后接官方 PostgreSQL saver。

## 持久化与职责

| 数据 | 所有者与责任 |
| --- | --- |
| 图位置、消息状态、预算计数和待执行工具调用 | 官方 saver 表，沿用当前 ParadeDB 实例，同库独立 `langgraph` schema。检查点是图恢复事实源 |
| 运行标识、所有者、图版本和展示状态 | 应用 `agent_runs`。执行状态为可对账投影，API / UI 从这里读 |
| 审批、决定及通知 | `approvals` 与待投递表，保存运行、逻辑调用、参数快照、审核人、期限及决定 |
| 副作用去重凭据 | 业务交易、幂等记录或外部服务的幂等键，含逻辑工具调用 ID。保存必要的执行结果／未知状态而非另设节点状态机 |
| 审计 | `agent_audit_logs`，从节点和回调采集，使用稳定事件键去重。状态展示、工具摘要和原文权限分别约束 |

部署命令用迁移角色创建 schema，以限定的 `search_path` 和官方 saver `setup()` 初始化。运行连接池限定 schema 权限，按锁定版本要求启用 psycopg 连接选项。业务表依旧由 Alembic 管理。就绪探针仅检验状态读取与迁移完整性。当前开发 Compose 中已有 PostgreSQL 服务，实施时核对角色、权限和容量。

## 恢复协议

1. 策略节点检查工具 Schema、执行者、资源 ACL、风险与预算，按稳定调用键写入审批申请。单运行仅一个活跃中断。图提交 `interrupt()` 检查点后，Worker 对账并将审批开放为可决策，随后释放槽位。
2. 审批请求验证审核人的角色、运行关联、申请有效期及参数版本。审批决定与恢复消息同业务事务提交。恢复任务只携带 ID，重新读取检查点、决定、执行者及授权，以 `Command(resume=...)` 恢复对应中断。单线程串行推进，旧决定与旧中断不能匹配新调用。
3. `interrupt()` 恢复时所在节点可能从入口重跑。中断节点只做可重放的读取和中断；执行工具放在后续单独节点。批准状态绑定同一个逻辑调用，重试沿用它。业务数据库写入与去重结果同事务提交，外部调用按明确的幂等能力续行，结果未知且无法确认时进入人工核对。
4. 图和业务提交各自独立。以检查点、审批决定、业务写入凭据及待投递记录恢复状态。恢复检查器修复漏通知和待审批投影。每条运行记录固定图版本，升级前验证旧 checkpoint 恢复或让旧版在途运行完成。备份与清理包含检查点和业务记录，终态按留存到期后删除完整 thread。

## 备选与代价

- 自研 ReAct 主循环、消息/工具协议和恢复状态机会重复维护已经由框架提供的能力。通用预构建 Agent 会让业务节点、审批快照和持久化发布顺序更难验证。V1 明确使用 StateGraph；流程图只声明项目业务节点。
- 内存 saver 无法承受 Worker 重启，Redis 或额外数据库会引入第二处恢复依赖。现有 PostgreSQL 足以承接 V1，实际容量随 checkpoint 体积、保留期与并发实测。
- 新增依赖、连接池、持久化空间和图版本兼容治理。框架升级必须运行重复恢复、重试、副作用去重、过期清理及备份复原测试。后端负责图、策略和迁移命令，运维负责部署及备份演练。V1 不存在需要迁移或下线的旧 ReAct 运行数据。

资料：[LangGraph 中断](https://docs.langchain.com/oss/python/langgraph/interrupts) · [可恢复执行](https://docs.langchain.com/oss/python/langgraph/durable-execution) · [Postgres saver 官方源码](https://github.com/langchain-ai/langgraph/blob/main/libs/checkpoint-postgres/langgraph/checkpoint/postgres/__init__.py)
