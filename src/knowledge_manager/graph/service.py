"""Graph evidence domain use cases (strictly zero dependency on retrieval/)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from knowledge_manager.graph import repository as repo
from knowledge_manager.graph.extractor import ExtractedTriple
from knowledge_manager.iam import Principal
from knowledge_manager.infrastructure.neo4j import Neo4jClient
from knowledge_manager.knowledge.scope import DocumentScope


@dataclass(frozen=True, slots=True)
class GraphTripleResult:
    subject: str
    subject_type: str
    predicate: str
    object: str
    object_type: str
    source_document_id: UUID
    source_knowledge_base_id: UUID
    source_title: str
    source_chunk_id: UUID
    source_generation: int
    excerpt: str
    location: dict[str, Any]
    source_asset_id: UUID | None = None


def stage_graph_evidence(
    session: Session,
    neo4j_client: Neo4jClient | None,
    *,
    triples: Sequence[ExtractedTriple],
) -> int:
    """Persist triples in PG then project idempotently into Neo4j."""
    saved = repo.persist_pg_evidence(session, triples)
    if saved and neo4j_client is not None:
        repo.sync_neo4j_evidence(neo4j_client, saved)
    return len(saved)


def delete_graph_evidence(
    session: Session,
    neo4j_client: Neo4jClient | None,
    *,
    document_id: UUID,
    generation: int,
) -> int:
    """Remove PG graph evidence and best-effort delete Neo4j projection for a generation."""
    removed = repo.delete_pg_evidence_by_generation(session, document_id=document_id, generation=generation)
    repo.delete_neo4j_evidence_keys(neo4j_client, document_id=document_id, generation=generation)
    return len(removed)


def query_graph_evidence(
    session: Session,
    neo4j_client: Neo4jClient | None,
    *,
    principal: Principal,
    scope: DocumentScope,
    query: str,
    limit: int = 10,
) -> tuple[list[GraphTripleResult], bool]:
    """Query candidate triples and strictly re-verify every source against PG 4D ACL."""
    candidate_keys = repo.fetch_neo4j_candidate_keys(neo4j_client, query=query, limit=limit * 3)
    rows, has_restricted = repo.load_verified_evidence(
        session,
        principal=principal,
        scope=scope,
        query=query,
        candidate_keys=candidate_keys,
        limit=limit,
    )
    results = [
        GraphTripleResult(
            subject=str(r["s_name"]),
            subject_type=str(r["s_type"]),
            predicate=str(r["predicate"]),
            object=str(r["o_name"]),
            object_type=str(r["o_type"]),
            source_document_id=UUID(str(r["document_id"])),
            source_knowledge_base_id=UUID(str(r["knowledge_base_id"])),
            source_title=str(r["doc_title"]),
            source_chunk_id=UUID(str(r["chunk_id"])),
            source_generation=int(r["generation"]),  # type: ignore[arg-type]
            source_asset_id=UUID(str(r["asset_id"])) if r.get("asset_id") is not None else None,
            excerpt=str(r["excerpt"]),
            location={
                "page": r["page"],
                "section": r["section"],
                "start_offset": r["start_offset"],
                "end_offset": r["end_offset"],
            },
        )
        for r in rows
    ]
    return results, has_restricted
