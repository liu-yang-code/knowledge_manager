"""Document import & replacement API schemas."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import Field

from knowledge_manager.api.schemas.common import StrictSchema
from knowledge_manager.api.schemas.knowledge import IngestStateLiteral


class ImportItemMetadataSchema(StrictSchema):
    relative_path: str | None = Field(default=None, max_length=512)
    category_id: UUID | None = None


class ImportMetadataPayloadSchema(StrictSchema):
    knowledge_base_id: UUID
    items: list[ImportItemMetadataSchema] = Field(min_length=1, max_length=50)


class IngestJobSchema(StrictSchema):
    id: UUID
    document_id: UUID
    file_name: str = Field(min_length=1, max_length=160)
    status: IngestStateLiteral
    attempts: int = Field(ge=0)
    error_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    error_message: str | None = None


class ImportBatchSchema(StrictSchema):
    id: UUID
    knowledge_base_id: UUID
    created_at: datetime
    items: list[IngestJobSchema] = Field(max_length=50)


class ReplacementMetadataSchema(StrictSchema):
    expected_version: int = Field(ge=1)
