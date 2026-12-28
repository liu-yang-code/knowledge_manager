"""HTTP response serialization helpers enforcing OpenAPI v1 nullability rules."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi.responses import JSONResponse
from pydantic import BaseModel

from knowledge_manager.api.schemas.common import LocationSchema


def to_json_response(payload: BaseModel | Sequence[BaseModel], *, status_code: int = 200) -> JSONResponse:
    """Serialize Pydantic model(s) with aliases and omit unset optional fields while keeping explicit nulls."""
    if isinstance(payload, BaseModel):
        content: Any = payload.model_dump(mode="json", by_alias=True, exclude_unset=True)
    else:
        content = [item.model_dump(mode="json", by_alias=True, exclude_unset=True) for item in payload]
    return JSONResponse(status_code=status_code, content=content)


def build_location_schema(raw: dict[str, Any] | None) -> LocationSchema:
    """Build LocationSchema containing only populated optional coordinates."""
    kwargs: dict[str, Any] = {}
    if raw:
        if raw.get("page") is not None:
            kwargs["page"] = int(raw["page"])
        if raw.get("section") is not None:
            kwargs["section"] = str(raw["section"])
        if raw.get("start_offset") is not None:
            kwargs["start_offset"] = int(raw["start_offset"])
        if raw.get("end_offset") is not None:
            kwargs["end_offset"] = int(raw["end_offset"])
    return LocationSchema(**kwargs)


def build_citation_kwargs(raw: dict[str, Any]) -> dict[str, Any]:
    """Build kwargs dict for CitationSchema omitting asset_id when None."""
    loc = raw.get("locator")
    if loc is None:
        loc = raw.get("location")
    kwargs: dict[str, Any] = {
        "document_id": raw["document_id"],
        "knowledge_base_id": raw["knowledge_base_id"],
        "chunk_id": raw["chunk_id"],
        "generation": int(raw["generation"]),
        "title": (str(raw.get("title") or "Document")[:160] or "Document"),
        "excerpt": str(raw.get("excerpt") or ""),
        "locator": build_location_schema(loc),
    }
    if raw.get("asset_id") is not None:
        kwargs["asset_id"] = raw["asset_id"]
    return kwargs
