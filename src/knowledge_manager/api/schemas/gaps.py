"""Knowledge gap and remediation task API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from knowledge_manager.api.schemas.common import StrictSchema


class KnowledgeGapSchema(StrictSchema):
    id: UUID
    question: str
    department_id: UUID | None
    frequency: int = Field(ge=0)
    max_rerank_score: float | None = Field(ge=0.0, le=1.0)
    category_suggestion: str | None
    first_at: datetime
    last_at: datetime


class KnowledgeGapPageSchema(StrictSchema):
    items: list[KnowledgeGapSchema]
    next_cursor: str | None


class KnowledgeTaskSchema(StrictSchema):
    id: UUID
    gap_id: UUID
    status: Literal["open", "in_progress", "completed", "cancelled"]
    document_ids: list[UUID]
    version: int = Field(ge=1)


class KnowledgeTaskUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    status: Literal["open", "in_progress", "completed", "cancelled"]
    document_ids: list[UUID] | None = None

    @model_validator(mode="after")
    def _unique_docs(self) -> KnowledgeTaskUpdateSchema:
        if self.document_ids is not None and len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("document_ids must be unique")
        return self


class KnowledgeTaskPageSchema(StrictSchema):
    items: list[KnowledgeTaskSchema]
    next_cursor: str | None
