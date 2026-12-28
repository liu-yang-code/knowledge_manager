"""Common API Pydantic schemas aligned with OpenAPI v1."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

RESTRICTED_NOTICE_TEXT = "部分参考资料因权限受限无法展示"


class StrictSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ScopeAllReadable(StrictSchema):
    mode: Literal["all_readable"]


class ScopeSelection(StrictSchema):
    mode: Literal["selection"]
    knowledge_base_ids: list[UUID] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def _unique_kb_ids(self) -> ScopeSelection:
        if len(set(self.knowledge_base_ids)) != len(self.knowledge_base_ids):
            raise ValueError("knowledge_base_ids must contain unique UUIDs")
        return self


ScopeSchema = Annotated[ScopeAllReadable | ScopeSelection, Field(discriminator="mode")]


class LocationSchema(StrictSchema):
    page: int | None = Field(default=None, ge=1)
    section: str | None = None
    start_offset: int | None = Field(default=None, ge=0)
    end_offset: int | None = Field(default=None, ge=0)


class CitationSchema(StrictSchema):
    document_id: UUID
    knowledge_base_id: UUID
    chunk_id: UUID
    generation: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=160)
    excerpt: str
    locator: LocationSchema
    asset_id: UUID | None = None


class ModelUsageSchema(StrictSchema):
    input_tokens: int | None = Field(ge=0)
    output_tokens: int | None = Field(ge=0)


class VersionChangeSchema(StrictSchema):
    expected_version: int = Field(ge=1)


class AcceptedJobSchema(StrictSchema):
    job_id: UUID
    status: Literal["queued", "running"]


class JobStateSchema(StrictSchema):
    id: UUID
    status: Literal["queued", "running", "completed", "failed"]
    error_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")


class HealthStatusSchema(StrictSchema):
    status: Literal["ok", "not_ready"]


class ErrorDetailSchema(StrictSchema):
    field: str | None = None
    reason: str


class ErrorBodySchema(StrictSchema):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    message: str
    details: list[ErrorDetailSchema] | None = None
    qa_id: UUID | None = None


class ErrorSchema(StrictSchema):
    error: ErrorBodySchema
    request_id: str


def clean_location_dict(raw: dict[str, object] | None) -> dict[str, object]:
    """Strip None fields from locator dict so OpenAPI Location extra-forbid never fails."""
    if not raw:
        return {}
    out: dict[str, object] = {}
    if raw.get("page") is not None:
        out["page"] = int(raw["page"])  # type: ignore[arg-type]
    if raw.get("section") is not None:
        out["section"] = str(raw["section"])
    if raw.get("start_offset") is not None:
        out["start_offset"] = int(raw["start_offset"])  # type: ignore[arg-type]
    if raw.get("end_offset") is not None:
        out["end_offset"] = int(raw["end_offset"])  # type: ignore[arg-type]
    return out


def clean_citation_dict(raw: dict[str, object]) -> dict[str, object]:
    """Normalize a serialized citation dict into OpenAPI Citation shape without None asset_id."""
    loc = clean_location_dict(raw.get("locator") or raw.get("location"))  # type: ignore[arg-type]
    item: dict[str, object] = {
        "document_id": raw["document_id"],
        "knowledge_base_id": raw["knowledge_base_id"],
        "chunk_id": raw["chunk_id"],
        "generation": int(raw["generation"]),  # type: ignore[arg-type]
        "title": str(raw["title"])[:160] or "Document",
        "excerpt": str(raw.get("excerpt") or ""),
        "locator": loc,
    }
    if raw.get("asset_id") is not None:
        item["asset_id"] = raw["asset_id"]
    return item


def iso_ts(value: datetime | str) -> str | datetime:
    return value
