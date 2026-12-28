"""Knowledge base, category, document, ACL, and chunk API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from knowledge_manager.api.schemas.common import LocationSchema, StrictSchema

IngestStateLiteral = Literal["queued", "parsing", "chunking", "embedding", "indexing", "ready", "failed"]


class KnowledgeBaseSchema(StrictSchema):
    id: UUID
    name: str = Field(min_length=1, max_length=160)
    description: str
    version: int = Field(ge=1)


class KnowledgeBaseInputSchema(StrictSchema):
    name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=2000)


class KnowledgeBaseUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=2000)


class KnowledgeBasePageSchema(StrictSchema):
    items: list[KnowledgeBaseSchema]
    next_cursor: str | None


class CategorySchema(StrictSchema):
    id: UUID
    knowledge_base_id: UUID
    name: str = Field(min_length=1, max_length=160)
    version: int = Field(ge=1)


class CategoryInputSchema(StrictSchema):
    name: str = Field(min_length=1, max_length=160)


class CategoryUpdateSchema(StrictSchema):
    name: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)


class CategoryPageSchema(StrictSchema):
    items: list[CategorySchema]
    next_cursor: str | None


class DocumentSchema(StrictSchema):
    id: UUID
    knowledge_base_id: UUID
    category_id: UUID | None
    title: str = Field(min_length=1, max_length=160)
    relative_path: str | None
    enabled: bool
    active_generation: int | None = Field(default=None, ge=1)
    latest_ingest_status: IngestStateLiteral
    version: int = Field(ge=1)
    updated_at: datetime


class DocumentPageSchema(StrictSchema):
    items: list[DocumentSchema]
    next_cursor: str | None


class DocumentUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    category_id: UUID | None = None
    enabled: bool | None = None


class ManualDocumentInputSchema(StrictSchema):
    knowledge_base_id: UUID
    category_id: UUID | None = None
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=16000)


class DocumentAclSchema(StrictSchema):
    version: int = Field(ge=1)
    global_access: bool = Field(alias="global")
    department_ids: list[UUID]
    role_ids: list[UUID]
    user_ids: list[UUID]


class UpdateDocumentAclSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    global_access: bool = Field(alias="global")
    department_ids: list[UUID]
    role_ids: list[UUID]
    user_ids: list[UUID]

    @model_validator(mode="after")
    def _unique_targets(self) -> UpdateDocumentAclSchema:
        for field_name in ("department_ids", "role_ids", "user_ids"):
            vals = getattr(self, field_name)
            if len(set(vals)) != len(vals):
                raise ValueError(f"{field_name} must be unique")
        return self


class ChunkSchema(StrictSchema):
    id: UUID
    document_id: UUID
    generation: int = Field(ge=1)
    content: str
    locator: LocationSchema
    index: int = Field(ge=0)


class ChunkWriteSchema(StrictSchema):
    expected_generation: int = Field(ge=1)
    content: str = Field(min_length=1, max_length=16000)
    locator: LocationSchema | None = None


class ChunkPageSchema(StrictSchema):
    items: list[ChunkSchema]
    next_cursor: str | None
