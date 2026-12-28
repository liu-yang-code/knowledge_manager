"""RAG prompt construction, history truncation, and suggested-question parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from knowledge_manager.infrastructure.text_norm import estimate_tokens
from knowledge_manager.retrieval.service import EvidenceItem

_SUGGESTION_MARKER = "[SUGGESTED_QUESTIONS]"

_SYSTEM_PROMPT = (
    "你是企业知识库问答助手。请严格依据下方编号参考资料回答用户问题，禁止编造资料之外的事实。"
    "在陈述关键事实时使用对应资料编号（如 [1]）。"
    "若参考资料不足以完整回答，请如实说明缺失之处。"
    "\n回答末尾如需给出后续追问建议，请另起一行以 [SUGGESTED_QUESTIONS] 开头，列出 1 至 3 条简短追问，每条一行以 '- ' 开头。"
)


@dataclass(frozen=True, slots=True)
class HistoryMessage:
    role: str
    content: str


def select_recent_history(
    messages: Sequence[HistoryMessage],
    *,
    max_rounds: int = 5,
    max_tokens: int = 8000,
) -> list[BaseMessage]:
    """Select up to `max_rounds` latest conversation turns fitting within `max_tokens`."""
    if not messages or max_rounds <= 0 or max_tokens <= 0:
        return []
    max_msgs = max_rounds * 2
    recent = list(messages)[-max_msgs:]

    selected_rev: list[BaseMessage] = []
    used_tokens = 0
    for msg in reversed(recent):
        text = msg.content.strip()
        if not text:
            continue
        cost = estimate_tokens(text) + 8
        if used_tokens + cost > max_tokens and selected_rev:
            break
        used_tokens += cost
        if msg.role == "assistant":
            selected_rev.append(AIMessage(content=text))
        else:
            selected_rev.append(HumanMessage(content=text))
    selected_rev.reverse()
    return selected_rev


def build_rag_messages(
    *,
    question: str,
    image_context: str | None,
    history: Sequence[BaseMessage],
    evidence: Sequence[EvidenceItem],
) -> list[BaseMessage]:
    """Assemble grounded LangChain messages with numbered retrieved citations."""
    msgs: list[BaseMessage] = [SystemMessage(content=_SYSTEM_PROMPT)]
    msgs.extend(history)

    evidence_blocks: list[str] = []
    for idx, item in enumerate(evidence, start=1):
        loc_parts: list[str] = []
        if item.location.get("page"):
            loc_parts.append(f"p.{item.location['page']}")
        if item.location.get("section"):
            loc_parts.append(str(item.location["section"]))
        loc_str = f" ({', '.join(loc_parts)})" if loc_parts else ""
        evidence_blocks.append(f"[{idx}] {item.title}{loc_str}\n{item.content}")

    context_text = "\n\n---\n\n".join(evidence_blocks) if evidence_blocks else "(无可用参考资料)"
    user_parts = [f"参考资料：\n{context_text}"]
    if image_context and image_context.strip():
        user_parts.append(f"用户上传图片解析内容：\n{image_context.strip()}")
    user_parts.append(f"用户问题：\n{question.strip()}")
    msgs.append(HumanMessage(content="\n\n".join(user_parts)))
    return msgs


def parse_suggested_questions(raw_answer: str) -> list[str]:
    """Extract up to 3 suggested follow-up questions, each <= 160 chars."""
    if _SUGGESTION_MARKER not in raw_answer:
        return []
    _, _, tail = raw_answer.partition(_SUGGESTION_MARKER)
    results: list[str] = []
    for line in tail.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        cleaned = re.sub(r"^(?:[-*•]|\d+[.)、])\s*", "", cleaned).strip()
        if not cleaned:
            continue
        results.append(cleaned[:160])
        if len(results) >= 3:
            break
    return results


def strip_suggested_questions_block(raw_answer: str) -> str:
    """Return the main answer text without the trailing suggested-questions block."""
    if _SUGGESTION_MARKER not in raw_answer:
        return raw_answer.strip()
    head, _, _ = raw_answer.partition(_SUGGESTION_MARKER)
    return head.strip()
