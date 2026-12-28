"""Authorized Neo4j graph evidence search router."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.api.deps import get_container, get_db_session, require_permission_dep
from knowledge_manager.api.responses import build_citation_kwargs, to_json_response
from knowledge_manager.api.schemas import (
    CitationSchema,
    GraphSearchResultSchema,
    GraphTripleItemSchema,
    SearchInputSchema,
)
from knowledge_manager.api.schemas.common import RESTRICTED_NOTICE_TEXT
from knowledge_manager.graph import query_graph_evidence
from knowledge_manager.iam import Principal
from knowledge_manager.knowledge import resolve_read_scope
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Graph"])

_KB_READ = require_permission_dep("knowledge.read")


@router.post("/graph/search", operation_id="searchGraph", response_model=GraphSearchResultSchema)
def search_graph_endpoint(
    payload: SearchInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_READ)],
) -> JSONResponse:
    selected_kbs = payload.scope.knowledge_base_ids if payload.scope.mode == "selection" else ()
    scope = resolve_read_scope(
        session,
        principal=principal,
        scope_mode=payload.scope.mode,
        selected_kb_ids=selected_kbs,
    )
    triples, has_restricted = query_graph_evidence(
        session,
        container.neo4j,
        principal=principal,
        scope=scope,
        query=payload.query,
        limit=payload.limit,
    )
    items = [
        GraphTripleItemSchema(
            subject=(t.subject[:160] or "entity"),
            predicate=(t.predicate[:160] or "related_to"),
            object=(t.object[:160] or "entity"),
            sources=[
                CitationSchema(
                    **build_citation_kwargs(
                        {
                            "document_id": t.source_document_id,
                            "knowledge_base_id": t.source_knowledge_base_id,
                            "chunk_id": t.source_chunk_id,
                            "generation": t.source_generation,
                            "title": t.source_title,
                            "excerpt": t.excerpt,
                            "locator": t.location,
                            "asset_id": t.source_asset_id,
                        }
                    )
                )
            ],
        )
        for t in triples
    ]
    kwargs: dict[str, Any] = {"items": items}
    if has_restricted:
        kwargs["restricted_notice"] = RESTRICTED_NOTICE_TEXT
    return to_json_response(GraphSearchResultSchema(**kwargs))
