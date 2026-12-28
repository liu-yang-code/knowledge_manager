# knowledge_manager V1 开发模块划分

依据 [PRD v1.3](../v1-prd.md)、[详细设计](../v1-detailed-design.md)和[V1 架构总纲](../v1-architecture/README.md)。本目录将需求分给开发模块，具体字段与路由在各切片的版本化 OpenAPI 中落定。

## 1. 业务模块

代码位于 `src/knowledge_manager/<模块名>/`。一个模块对自己的业务规则和写入负责。前端按业务页面组织，复用对应 API。

| 模块 | 负责的业务 | 所属数据或投影 | PRD |
| --- | --- | --- | --- |
| [iam · 登录、组织与授权](01-iam.md) | 登录退出、组织和角色、功能授权、文档四维规则 | 用户、部门、角色、权限、登录会话、文档授权关系 | P0-01、P0-04 |
| [knowledge · 知识维护](02-knowledge.md) | 知识库、分类、文档、切片、原件、生命周期与索引代次 | 知识库、分类、文档、资产、切片、代次 | P0-02、P0-04 |
| [ingest · 导入与图片处理](03-ingest.md) | 上传、导入状态、解析、OCR/VL、分块、暂存与发布协调 | 导入批次、文件级作业、处理阶段、文件哈希 | P0-03、P0-07 |
| [retrieval · 鉴权检索](04-retrieval.md) | 向量、BM25、可选图谱候选、融合、重排及来源 | 向量和全文索引投影 | P0-04、P0-05、P0-07、P0-08 |
| [chat · 问答与会话](05-chat.md) | SSE、历史、模型切换、引用、建议问题与问答终态 | 会话、消息、引用、问答请求标识 | P0-06，串接 P0-05/07/09/10/11 |
| [graph · 实体关系与证据](06-graph.md) | 实体/关系抽取、投影、实体证据查找和治理 | PostgreSQL 证据映射、Neo4j 投影 | P0-08 |
| [faq · FAQ 沉淀与直答](07-faq.md) | 聚类、候选、审核发布、缓存直答 | FAQ 聚类、候选、发布版本和来源 | P0-09 |
| [gaps · 知识缺口与补充任务](08-gaps.md) | 缺口判定和聚合、补充任务与状态 | 缺口、发生记录、知识补充任务 | P0-10 |
| [analytics · 审计与运营](09-analytics.md) | 结构化审计、个人／管理员视图、指标与留存 | 审计记录、运营聚合、去标识化投影 | P0-11 |
| [agent · Agent 执行和审批](10-agent.md) | LangGraph StateGraph、LangChain Tool、策略、预算和审批 | 官方 checkpoint、业务运行投影、审批、幂等凭据和审计 | P0-13 |
| [automation · 自动化计划](11-automation.md) | 一次性／周期计划、触发、运行记录与通知 | 计划、调度运行、通知 | P0-12 |
| [平台工程](12-platform.md) | API / Worker 装配、ChatModel 工厂、官方 saver 迁移、前端与部署 | 待投递记录、共享基础设施与版本化契约 | 横切 NFR-01～10 |

## 2. 依赖方向

实线从调用方指向能力提供方。虚线标记问答终态或派生数据的流向。图展示业务主链，完整投递与读写规则见[模块协作契约](integration.md)。

```mermaid
flowchart LR
  ingest --> knowledge
  ingest --> retrieval
  ingest --> graph
  retrieval --> iam
  retrieval --> knowledge
  retrieval --> graph
  knowledge --> iam
  graph --> knowledge
  chat --> knowledge
  chat --> retrieval
  chat --> faq
  faq --> knowledge
  agent --> retrieval
  agent --> knowledge
  agent --> graph
  automation --> agent
  automation --> chat
  chat --> model[LangChain ChatModel 工厂]
  agent --> model
  agent --> ckpt[官方 PostgreSQL saver]
  chat -. 提交问答终态 .-> analytics
  analytics -. 提供去标识化输入 .-> faq
  analytics -. 提供评估记录 .-> gaps
```

- `iam` 维护并评估文档授权关系。知识维护页面可发起权限编辑，由 `knowledge` 核验文档状态后调用 `iam` 写授权。面向查询的 `DocumentScope` 统一组合业务可见状态和授权规则。
- `knowledge` 掌握当前代次。导入调用各投影所有者构建暂存数据，最后由知识模块发布。检索仅合成候选，图谱提供证据标识，两边通过知识和权限接口核验来源。
- 问答同步调用检索和 FAQ。问答终态由审计域记录，FAQ 挖掘与知识缺口消费相应投影。FAQ 直答路径不读取挖掘输入，避免同步调用回路。
- 自动化按任务类型分流到 Chat 或 Agent。Agent 的执行位置由 LangGraph checkpoint 掌握，业务服务审批并维护 API 状态投影。自动化用执行 ID 和状态版本更新自己的运行记录。

## 3. 开工入口

1. 从[实现切片与验收用例](delivery.md)的 S01、S02、S03a/b、S04、S05 起步。第一条可演示链为登录 → TXT 导入 → Worker 建索引 → 按权限检索 → 撤权后下一次查询不可见。
2. 先提交切片的 OpenAPI 和公开用例契约，再接前后端与 Worker。HTTP 和 SSE 以[正式接口契约](../v1-interfaces/README.md)为准；启动夹具见[模块协作契约](integration.md)。
3. 模块文档中的路由后缀、用例名和切片编号用于实现协作。安全边界、P0 验收和参数以 PRD 及架构基线为准。完整开发范围按[验收映射](delivery.md#3-prd-验收映射)核对。
