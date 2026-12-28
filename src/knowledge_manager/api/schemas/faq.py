"""FAQ candidate and FAQ knowledge entry API schemas."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from knowledge_manager.api.schemas.common import CitationSchema, StrictSchema


class FaqCandidateSchema(StrictSchema):
    id: UUID
    question: str
    suggested_answer: str
    frequency: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=1.0)
    status: Literal["pending", "published", "rejected"]
    sources: list[CitationSchema]
    version: int = Field(ge=1)


class FaqReviewSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    decision: Literal["publish", "reject"]
    question: str | None = Field(default=None, min_length=1, max_length=16000)
    answer: str | None = Field(default=None, min_length=1, max_length=16000)
    source_document_ids: list[UUID] | None = None
    reason: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def _unique_docs(self) -> FaqReviewSchema:
        if self.source_document_ids is not None and len(set(self.source_document_ids)) != len(self.source_document_ids):
            raise ValueError("source_document_ids must be unique")
        return self


class FaqEntrySchema(StrictSchema):
    id: UUID
    question: str
    answer: str
    source_document_ids: list[UUID]
    status: Literal["published", "offline"]
    version: int = Field(ge=1)


class FaqUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    question: str | None = Field(default=None, min_length=1, max_length=16000)
    answer: str | None = Field(default=None, min_length=1, max_length=16000)
    source_document_ids: list[UUID] | None = None
    status: Literal["published", "offline"] | None = None

    @model_validator(mode="after")
    def _unique_docs(self) -> FaqUpdateSchema:
        if self.source_document_ids is not None and len(set(self.source_document_ids)) != len(self.source_document_ids):
            raise ValueError("source_document_ids must be unique")
        return self


class FaqCandidatePageSchema(StrictSchema):
    items: list[FaqCandidateSchema]
    next_cursor: str | None


class FaqEntryPageSchema(StrictSchema):
    items: list[FaqEntrySchema]
    next_cursor: str | None
