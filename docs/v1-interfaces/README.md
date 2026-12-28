# knowledge_manager V1 目录与接口设计

适用需求为 [PRD v1.3](../v1-prd.md)，组件边界见[分层架构总览](../v1-architecture/README.md)。本文件固定仓库目录、浏览器边界与实现入口。

| 交付 | 用途 |
| --- | --- |
| [OpenAPI 3.1](../../contracts/openapi.v1.yaml) | Web／API 的路径、字段、鉴权、错误码、分页、幂等 |
| [SSE 事件 JSON Schema](../../contracts/sse.v1.schema.json) | 问答流中每条事件的 JSON 载荷 |
| [数据库设计](database.md) | 表归属、字段、索引、事务、迁移和恢复 |
| [后端内部接口](internal.md) | API／Worker 如何调用业务模块、投递事件和访问基础设施 |

## 1. 仓库目录

```text
knowledge_manager/
├─ src/knowledge_manager/         Python 后端包
│  ├─ __init__.py                 uv 项目命令入口
│  ├─ main.py                     FastAPI 应用装配与生命周期
│  ├─ api/                        HTTP 路由、Pydantic DTO、鉴权依赖和 SSE 映射
│  ├─ iam/                        用户、部门、角色、会话、功能和文档权限
│  ├─ knowledge/                  知识库、分类、文档、切片和索引代次
│  ├─ ingest/                     文件导入、解析、OCR 和发布编排
│  ├─ retrieval/                  ACL 查询、向量/BM25、融合、重排
│  ├─ chat/                       会话、问答用例、引用和终态
│  ├─ graph/                      图谱证据、抽取和投影
│  ├─ faq/                        候选、发布、直答和缓存规则
│  ├─ gaps/                       知识缺口和补充任务
│  ├─ analytics/                  审计、指标与留存
│  ├─ agent/                      StateGraph、工具策略、审批、状态投影
│  ├─ automation/                 计划、运行与通知
│  ├─ infrastructure/             DB、Redis、Neo4j、文件、模型和 saver 适配
│  └─ workers/                    Celery 任务注册、Beat 扫描与补投
├─ frontend/                      Vue 3 / TypeScript / Vite
│  ├─ src/router/                  页面路由和登录守卫
│  ├─ src/api/                     HTTP 客户端、SSE 读取和生成类型
│  ├─ src/pages/                   按业务域组织的路由页面
│  ├─ src/components/              多页面复用的 UI
│  └─ src/stores/                  登录态、会话和跨页状态
├─ contracts/                     openapi.v1.yaml、sse.v1.schema.json
├─ migrations/                    Alembic 配置入口和业务 versions/
├─ tests/                         unit/、integration/、e2e/、perf/
├─ deploy/                        现有 Compose、数据库初始化及运行检查
├─ docs/                          需求、总纲、模块定义和本设计
├─ pyproject.toml                 uv/Python 项目配置
└─ uv.lock                        实现首批依赖时生成
```

上树是实施目录。当前仓库已有 `deploy/`、`docs/` 和 uv 项目配置，其他实现目录随对应切片创建。PyProject 的 `knowledge-manager = "knowledge_manager:main"` 由包入口委托给 FastAPI 启动入口。FastAPI 和 Celery 都用同一业务包；HTTP DTO 位于 `api/`，领域模块接收用例数据，SQLAlchemy 映射与查询由数据所有者或基础设施适配器承接。图谱证据模块为 `graph/`，LangGraph 工作流归 `agent/`。

## 2. Web 页面与 HTTP 交互

| Web 路径 | 主要能力与接口组 |
| --- | --- |
| `/login` | 登录与错误反馈，`/auth/login`、`/auth/me` |
| `/knowledge`、`/knowledge/:id` | 知识库、分类、台账、上传、作业状态、切片、文档授权，`/knowledge-bases`、`/documents` |
| `/chat`、`/chat/:sessionId` | 我的会话、可读库、模型列表、文字/图片问答、流式输出，`/conversations`、`/models`、`/chat` |
| `/faq`、`/faq/published`、`/gaps` | FAQ 挖掘与审核、缺口和任务，`/faq-candidates`、`/faqs`、`/knowledge-gaps`、`/knowledge-tasks` |
| `/dashboard`、`/dashboard/audit` | 运营指标和管理审计，`/dashboards/overview`、`/audit` |
| `/organization` | 部门、角色、用户和功能权限，`/departments`、`/roles`、`/users`、`/permissions` |
| `/settings`、`/settings/automations` | 阈值与模型配置、计划及运行，`/settings`、`/automations` |
| `/settings/agent-runs` | 运行状态和待审核事项，`/agent-runs` |

HTTP API 以 `/api/v1` 开头，探针为 `/health/live`、`/health/ready`。生产由 NGINX 托管 SPA，`/api` 保持原路径代理到 FastAPI；`/api/v1/chat/stream` 和 `/api/v1/chat/image-stream` 禁用响应缓冲，代理空闲超时高于后端流空闲上限。Vite 开发环境用本地反代提供同源访问，测试浏览器使用符合 Cookie 策略的 HTTPS。未匹配的前端页面可回退到 `index.html`，API 错误保持 JSON；FastAPI 注册静态路径（如 `/documents/imports`）先于通配 ID 路径。

### 认证、授权和版本

- 登录返回Access JWT，期限按 YAML 样例的 V1 默认值；前端保留于内存，受保护 API 用 `Authorization: Bearer ...`。Refresh 仅以名为 `km_refresh` 的 HttpOnly、Secure、SameSite=Lax Cookie 交付，作用域 `/api/v1/auth`。登录、刷新和退出校验同源 Origin。刷新由前端串行，刷新令牌原子轮换，停用或退出撤销会话，下一次 API 请求实时生效。
- API 功能权限检查和资源权限检查独立执行。前端按 `GET /auth/me` 的权限键渲染入口。没有功能权限用 403，对象未找到或当前用户不可见用 404。知识库/文档的管理视图额外要求 `knowledge.manage`，默认 `readable` 视图按当前可读文档和资源授权。Admin 的文档读取能力依然受启用状态与有效代次限制，管理详情以管理授权显示临时状态。
- 除系统固定权限码，界面不推导服务端授权。文档授权默认拒绝，四维 OR。部门授予覆盖子树。历史、FAQ 来源、图谱证据和文件访问复验当前 ACL。
- 公共标识用 UUID 字符串，日期时间传 ISO 8601，数据库保存 UTC。列表响应为 `{items,next_cursor}`，游标与过滤条件绑定，使用稳定排序（通常 `created_at,id`；配置表可以用 `id`）。每页默认 20、最大 100。所有返回包含或继承 `X-Request-ID`，错误统一 `{error:{code,message,details?},request_id}`。
- 异步写入用 `202` 与实体/作业 ID。在 OpenAPI 标有 `Idempotency-Key` 的操作中，同主体、同路由/目标、同键和相同有效请求复用原结果；同键异参用 409。更新用 `expected_version`，切片修改用 `expected_generation`；并发陈旧请求返回 409。修改接口必须提交要变更的字段，带 nullable 的字段可以显式清空。
- 资源 ID、状态枚举与错误码兼容迭代。前端从 OpenAPI 生成客户端类型；流协议用独立 JSON Schema 生成与校验。功能开发先改契约并评审，再合并实现和联调。

- 模型配置 API 只暴露非密钥元数据。保存端点时限定 HTTPS 与已登记供应商主机，模型 Key 只从后端环境注入。

### 上传、问答与状态恢复

- 上传使用 multipart。前端为 `files` 追加多个文件项，`metadata` 使用 Content-Type 为 `application/json` 的 Blob，并与文件顺序逐项对齐。每次最多 50 个文件、50 MB/文件、PDF 200 页。相对路径只作受控展示和分类输入。客户端不得手工设置缺少 boundary 的 Content-Type。
- `POST /api/v1/chat/stream` 接收 JSON。图片问答用 `POST /api/v1/chat/image-stream`，文件与 JSON 元数据分开。浏览器用带 bearer 的 Fetch 读 SSE，按事件帧读取数据，处理 UTF-8 跨块、多行 `data:` 和注释心跳。授权失败在开始推流前返回 HTTP 错误。
- 使用 `start → delta/citation/restricted → done` 或 `error`。成功、FAQ 直答、无匹配及纯受限分别以 `done.answer_mode` 区分；终态只一种。首次 `start.reset=false`。同模型重试推送新 `start`、递增 `attempt`、置 `reset=true`，界面清空本次临时文本与引用。每次问答的 `seq` 持续递增。每个结果先落库再发终态。
- 断线后用 `GET /chat/runs/{qa_id}` 查询保存结果。同幂等键在运行中返回 `409 STREAM_IN_PROGRESS`，带 `error.qa_id`。完成后同请求可返回简短终态流，UI 用运行查询取完整结果；客户端如确需重新生成，重新发起新请求键。轮询导入、FAQ 挖掘、Agent 和自动化状态以数据库为准。
- 返回引用的文件地址由前端根据 `document_id`、`asset_id` 组装授权下载请求。用户浏览器只连接 Web 入口，数据库、队列、图谱、Embedding 和模型服务均由后端访问。

### 错误码口径

| HTTP | 稳定业务码举例 |
| --- | --- |
| 401 / 403 / 404 | `AUTH_REQUIRED`、`TOKEN_INVALID`、`FORBIDDEN`、`RESOURCE_NOT_FOUND` |
| 409 | `REVISION_MISMATCH`、`IDEMPOTENCY_MISMATCH`、`STREAM_IN_PROGRESS`、`APPROVAL_NOT_PENDING`、`RESOURCE_IN_USE` |
| 413 / 422 | `UPLOAD_LIMIT_EXCEEDED`、`VALIDATION_ERROR`、`MODEL_CAPABILITY_UNAVAILABLE` |
| 429 / 503 | `RATE_LIMITED`、`DEPENDENCY_NOT_READY` |


## 3. 首次联调验收

登录 → 创建知识库 → multipart 上传 TXT → 查询批次直到 ready → 设置一条文档授权 → POST /search。用两个普通账号分别验证授权与拒绝，撤回权限后下一次查询不可见。随后在同一可读库用问答、引用和原件下载验收完整链路。
