# ADR 001 · Python 运行单元与共享 Embedding

**决策。** API、Worker、Beat 共用同一后端仓库，独立运行，模块按用例拆分。API 和 Worker 通过同主机内部 Embedding 端点使用一个常驻 BGE-M3 实例，模型进程只接收待向量化文本并做有界排队。Linux 容器承载 Celery；先验证现有 Python ≥3.14 配置和目标 CUDA 环境的依赖组合。

**备选。** 使用 WeKnora 的 Go 主服务加 Python gRPC DocReader 会引入跨语言契约与部署。让 API 和 Worker 各加载一份 GPU 模型会增加显存消耗与争用。将在线向量查询和批量导入交给同一长任务队列会增加等待。

**代价。** Embedding 进程和内部调用需维护并观察。共享 GPU 故障同时影响导入和语义召回。后端负责同仓客户端和契约，运维负责模型进程验活和 GPU 指标。以同时导入和 10 路问答的负载验证单机设计。

