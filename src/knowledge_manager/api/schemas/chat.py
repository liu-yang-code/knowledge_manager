"""Chat, conversation, message, and QA status API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from knowledge_manager.api.schemas.common import CitationSchema, ModelUsageSchema, ScopeSchema, StrictSchema


class ConversationSchema(StrictSchema):
    id: UUID
    title: str = Field(min_length=1, max_length=160)
    created_at: datetime
    updated_at: datetime
    version: int = Field(ge=1)


class ConversationCreateSchema(StrictSchema):
    title: str = Field(min_length=1, max_length=160)


class ConversationUpdateSchema(StrictSchema):
    title: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)


class ConversationPageSchema(StrictSchema):
    items: list[ConversationSchema]
    next_cursor: str | None


class MessageSchema(StrictSchema):
    id: UUID
    role: Literal["user", "assistant"]
    content: str
    model_id: UUID | None
    created_at: datetime
    citations: list[CitationSchema]


class MessagePageSchema(StrictSchema):
    items: list[MessageSchema]
    next_cursor: str | None


class AskInputSchema(StrictSchema):
    conversation_id: UUID
    question: str = Field(min_length=1, max_length=16000)
    scope: ScopeSchema
    model_id: UUID | None = None


class ImageAskMetadataSchema(StrictSchema):
    conversation_id: UUID
    question: str | None = Field(default=None, min_length=1, max_length=16000)
    scope: ScopeSchema
    model_id: UUID | None = None


class QuestionStatusSchema(StrictSchema):
    id: UUID
    conversation_id: UUID
    status: Literal["queued", "running", "completed", "failed"]
    answer_mode: Literal["faq", "rag", "no_match", "restricted"] | None = None
    answer: MessageSchema | None
    usage: ModelUsageSchema | None = None
    restricted_notice: Literal["部分参考资料因权限受限无法展示"] | None = None
    error_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
