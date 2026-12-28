# ADR 005 · LangChain ChatModel 与供应商能力

**决策。** Chat 和 Agent 从同一工厂取得 LangChain `BaseChatModel`。首版按详细设计使用 `langchain-openai` 的 `ChatOpenAI` 配置 Qwen 和 DeepSeek 的兼容端点。RAG 调用文本流，Agent 调用 `bind_tools`，供应商事件转换为应用 SSE 或业务审计。DashScope 重排、OCR/VL 保持各自用途的适配。重排失败回退 RRF，对话用同一模型重试一次。

**兼容约束。** 通用 `ChatOpenAI` 面向标准 OpenAI 协议。逐个实测已配置模型的文本流、工具流参数、完整参数 Schema、`tool_call_id`、ToolMessage 往返与 Token 用量。Agent 首选通过测试的标准兼容配置。DeepSeek 思考模式的工具往返可能需要回传 `reasoning_content`，只在适配器能完整保持协议且通过多轮工具评测时开放相应配置。若目标模型必须用供应商专用适配器，在集中工厂替换该供应商的实现并锁版本，不在运行时自动换模型或并行维护两套接入。

**备选。** 自建厂商 HTTP 协议会重复 LangChain 的消息、工具和流式接口。用对话适配器统一 OCR、Rerank 和 VL 会混淆输入字段、超时及外发许可。

**代价。** 需要维护模型能力矩阵，并在模型、端点或适配器升级后重新验证。大模型用量字段缺失时记录未知，Agent 预算按保守估算限制。保留项目侧的端点配置、重试策略、授权证据装配与审计。

资料：[ChatOpenAI 官方文档](https://docs.langchain.com/oss/python/integrations/chat/openai) · [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode)
