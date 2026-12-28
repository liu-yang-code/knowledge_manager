"""Hybrid search & Neo4j graph search API schemas."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field

from knowledge_manager.api.schemas.common import CitationSchema, RESTRICTED_NOTICE_TEXT, ScopeSchema, StrictSchema


class SearchInputSchema(StrictSchema):
    query: str = Field(min_length=1, max_length=16000)
    scope: ScopeSchema
    limit: int = Field(default=10, ge=1, le=10)


class SearchResultSchema(StrictSchema):
    items: list[CitationSchema]
    restricted_notice: Literal["部分参考资料因权限受限无法展示"] | None = None
    ranking: Literal["rerank", "rrf"]


class GraphTripleItemSchema(StrictSchema):
    subject: str = Field(min_length=1, max_length=160)
    predicate: str = Field(min_length=1, max_length=160)
    object: str = Field(min_length=1, max_length=160)
    sources: list[CitationSchema] = Field(min_length=1)


class GraphSearchResultSchema(StrictSchema):
    items: list[GraphTripleItemSchema]
    restricted_notice: Literal["部分参考资料因权限受限无法展示"] | None = None


assert RESTRICTED_NOTICE_TEXT == "部分参考资料因权限受限无法展示"
