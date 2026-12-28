"""Hybrid authorized search router."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.api.deps import get_container, get_db_session, require_permission_dep
from knowledge_manager.api.responses import build_citation_kwargs, to_json_response
from knowledge_manager.api.schemas import CitationSchema, SearchInputSchema, SearchResultSchema
from knowledge_manager.api.schemas.common import RESTRICTED_NOTICE_TEXT
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer
from knowledge_manager.retrieval import search_evidence

router = APIRouter(prefix="/api/v1", tags=["Retrieval"])

_KB_READ = require_permission_dep("knowledge.read")


@router.post("/search", operation_id="search", response_model=SearchResultSchema)
def search_endpoint(
    payload: SearchInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_READ)],
) -> JSONResponse:
    selected_kbs = payload.scope.knowledge_base_ids if payload.scope.mode == "selection" else ()
    out = search_evidence(
        session,
        container.embedding,
        container.rerank,
        settings=container.settings,
        principal=principal,
        query=payload.query,
        scope_mode=payload.scope.mode,
        selected_kb_ids=selected_kbs,
        top_k=payload.limit,
        neo4j_client=container.neo4j,
    )
    citations = [
        CitationSchema(
            **build_citation_kwargs(
                {
                    "document_id": item.document_id,
                    "knowledge_base_id": item.knowledge_base_id,
                    "chunk_id": item.chunk_id,
                    "generation": item.generation,
                    "title": item.title,
                    "excerpt": item.excerpt,
                    "locator": item.location,
                    "asset_id": item.asset_id,
                }
            )
        )
        for item in out.items
    ]
    kwargs: dict[str, Any] = {
        "items": citations,
        "ranking": out.ranking_mode,
    }
    if out.has_restricted:
        kwargs["restricted_notice"] = RESTRICTED_NOTICE_TEXT
    return to_json_response(SearchResultSchema(**kwargs))
