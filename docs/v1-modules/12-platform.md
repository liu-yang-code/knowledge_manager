# 平台工程 · 入口、基础设施与协作规范

范围横跨 V1 的后端骨架、前端联调、部署和 NFR。业务规则由各模块持有。

| 层 | 目录或进程 | 交付边界 |
| --- | --- | --- |
| HTTP / SSE | `src/knowledge_manager/api`、`main.py` | JWT/RBAC 入口依赖、请求 ID、错误映射、REST/SSE、健康检查与用例装配 |
| Worker / Beat | `src/knowledge_manager/workers` | Celery 队列、调度 tick、状态扫描、补投、重试、任务日志及优雅退出；消息只包含作业标识 |
| 适配器 | `src/knowledge_manager/infrastructure` | PostgreSQL、Redis、Neo4j、文件、BGE-M3、LangChain ChatModel 工厂、官方 Postgres saver、OCR/VL 及重排适配 |
| 契约与迁移 | `contracts/`、`migrations/` | OpenAPI、SSE 事件、业务 Alembic；独立部署步骤在同库限定 schema 运行官方 saver 初始化 |
| 控制台 | `frontend/` | Vue 3/TypeScript，按领域划分页面。生成客户端类型，统一认证、错误与流读取，按功能标识渲染入口 |
| 测试与运行 | `tests/`、`deploy/` | 业务单测、真实中间件集成、前端 E2E、配置、Compose、反代和恢复演练 |

**基础设施要求。** 验证 Python/uv 与 LangChain、LangGraph、官方 saver、psycopg、CUDA 组合。uv 项目统一在 `uv.lock` 锁定版本，若部署要求 `requirements.lock` 则从同一锁定结果导出。ParadeDB 用作唯一业务事实源，Redis 负责 broker、缓存和通知，Neo4j 负责投影。Agent checkpoint 复用现有 PostgreSQL，配置运行连接池、访问角色和留存，验收备份集包括 checkpoint schema 与审批记录。FastAPI 和 Worker 共用内网 Embedding 进程，限队列长度、批量并发和在线请求截止时间。开发环境使用 Linux 容器或 WSL2 跑 Worker。模型凭据来自环境，端点联调用合成数据。

**切片模板。** 入口接收请求 → 校验身份和业务条件 → 用例开启事务 → 写业务表／待投递记录 → 返回稳定资源 ID → Worker 或下一请求读取新状态。每个切片声明 API、索引或表的所有者，并给出成功、权限失败、重试和运行观测用例。

**验收。** 新环境启动、数据库从空库迁移、健康探测可区分存活与就绪。前后端契约一致。数据库、实际文件与图谱恢复点可验证；Redis 清空后由持久化状态重建。验证同一 Agent thread 跨 Worker 恢复、旧图版本兼容和过期 checkpoint 清理。NFR 性能表和性能样例见[实现切片](delivery.md)。切片 S01、S22、S23。

[返回模块索引](README.md) · [实现切片](delivery.md)
