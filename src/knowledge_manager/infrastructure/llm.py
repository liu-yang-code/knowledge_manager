"""Single LangChain BaseChatModel factory shared by chat, agent, and graph extraction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from knowledge_manager.config import RuntimeConfig, get_allowed_model_hosts
from knowledge_manager.errors import BusinessValidationError, ErrorCode


@dataclass(frozen=True, slots=True)
class ModelSpec:
    provider: Literal["qwen", "deepseek", "local_qwen"]
    model_name: str
    base_url: str
    supports_tools: bool
    supports_streaming: bool
    max_context_tokens: int
    max_output_tokens: int


class ChatModelFactory:
    """Constructs LangChain chat models with HTTPS host allowlist and capability checks."""

    def __init__(self, settings: RuntimeConfig) -> None:
        self._settings = settings

    def resolve_api_key(self, provider: str) -> str:
        if provider == "qwen":
            return self._settings.env.qwen_api_key.get_secret_value()
        if provider == "deepseek":
            return self._settings.env.deepseek_api_key.get_secret_value()
        if provider == "local_qwen":
            return self._settings.env.local_qwen_api_key.get_secret_value()
        raise BusinessValidationError(
            f"Unsupported model provider: {provider}",
            code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
        )

    def validate_endpoint_url(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise BusinessValidationError(
                "Model endpoint URL must use HTTPS",
                code=ErrorCode.VALIDATION_ERROR,
            )
        allowed = get_allowed_model_hosts(self._settings)
        if parsed.hostname.lower() not in allowed:
            raise BusinessValidationError(
                f"Model endpoint host is not in allowlist: {parsed.hostname}",
                code=ErrorCode.OUTBOUND_POLICY_BLOCKED,
            )
        return url

    def load_chat_model(
        self,
        spec: ModelSpec,
        *,
        temperature: float = 0.7,
        max_output_tokens: int | None = None,
        connect_timeout_seconds: float = 10.0,
        request_timeout_seconds: float = 300.0,
        streaming: bool = True,
        purpose: Literal["chat", "agent", "graph_extract"] = "chat",
    ) -> BaseChatModel:
        if spec.provider == "local_qwen" and not self._settings.env.local_qwen_enabled:
            raise BusinessValidationError(
                "local_qwen provider is disabled in V1",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        if purpose == "agent" and not spec.supports_tools:
            raise BusinessValidationError(
                "Selected model does not support tool calling required by agent",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        if streaming and not spec.supports_streaming:
            raise BusinessValidationError(
                "Selected model does not support streaming",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        if spec.provider != "local_qwen":
            self.validate_endpoint_url(spec.base_url)

        api_key = self.resolve_api_key(spec.provider)
        if not api_key:
            raise BusinessValidationError(
                f"API key is not configured for provider: {spec.provider}",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        effective_max_tokens = (
            min(max_output_tokens, spec.max_output_tokens)
            if max_output_tokens is not None
            else spec.max_output_tokens
        )
        return ChatOpenAI(
            model=spec.model_name,
            base_url=spec.base_url,
            api_key=SecretStr(api_key),
            temperature=temperature,
            max_tokens=effective_max_tokens,
            timeout=request_timeout_seconds,
            max_retries=0,
            streaming=streaming,
        )

    @staticmethod
    def extract_usage(message: BaseMessage | None) -> tuple[int | None, int | None]:
        """Extract (input_tokens, output_tokens) without fabricating zeros when unavailable."""
        if message is None:
            return None, None
        usage_meta = getattr(message, "usage_metadata", None)
        if isinstance(usage_meta, dict):
            in_tok = usage_meta.get("input_tokens")
            out_tok = usage_meta.get("output_tokens")
            if in_tok is not None or out_tok is not None:
                return (
                    int(in_tok) if in_tok is not None else None,
                    int(out_tok) if out_tok is not None else None,
                )
        resp_meta: dict[str, Any] = getattr(message, "response_metadata", None) or {}
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage")
        if isinstance(token_usage, dict):
            in_tok = token_usage.get("prompt_tokens", token_usage.get("input_tokens"))
            out_tok = token_usage.get("completion_tokens", token_usage.get("output_tokens"))
            return (
                int(in_tok) if in_tok is not None else None,
                int(out_tok) if out_tok is not None else None,
            )
        return None, None
