"""LangGraph state schema and token-aware message trimming utilities."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage, BaseMessage, SystemMessage
from langgraph.graph.message import add_messages

from knowledge_manager.infrastructure.text_norm import estimate_tokens


class AgentState(TypedDict, total=False):
    """Durable serializable state persisted by LangGraph PostgresSaver."""

    run_id: str
    actor_id: str
    model_id: str
    scope: dict[str, Any]
    messages: Annotated[list[AnyMessage], add_messages]
    iterations: int
    input_tokens: int
    output_tokens: int
    pending_tool_call: dict[str, Any] | None
    pending_approval_id: str | None
    last_approval_decision: dict[str, Any] | None
    repeat_call_tracker: dict[str, int]
    final_result: str | None
    error_code: str | None
    needs_reconciliation: bool


def _message_text(msg: BaseMessage) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    return str(content)


def trim_agent_messages(
    messages: Sequence[BaseMessage],
    *,
    max_context_tokens: int = 200000,
    keep_recent_tokens: int = 20000,
) -> list[BaseMessage]:
    """Preserve system prompts and keep newest messages when total tokens exceed budget."""
    if not messages:
        return []
    total_tokens = sum(estimate_tokens(_message_text(m)) for m in messages)
    if total_tokens <= max_context_tokens:
        return list(messages)

    system_msgs = [m for m in messages if isinstance(m, SystemMessage)]
    other_msgs = [m for m in messages if not isinstance(m, SystemMessage)]
    kept: list[BaseMessage] = []
    used = 0
    for msg in reversed(other_msgs):
        cost = estimate_tokens(_message_text(msg))
        if kept and used + cost > keep_recent_tokens:
            break
        kept.append(msg)
        used += cost
    kept.reverse()
    return system_msgs + kept
