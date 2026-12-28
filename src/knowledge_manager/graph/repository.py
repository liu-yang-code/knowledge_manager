"""PostgreSQL and Neo4j repository for graph entities and evidence (no retrieval imports)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, aliased

from knowledge_manager.graph.extractor import ExtractedTriple
from knowledge_manager.graph.models import GraphEntity, GraphEvidence
from knowledge_manager.iam import Principal, build_document_acl_filter
from knowledge_manager.infrastructure.neo4j import Neo4jClient
from knowledge_manager.infrastructure.text_norm import sha256_text
from knowledge_manager.knowledge.models import Chunk, Document, KnowledgeBase
from knowledge_manager.knowledge.scope import DocumentScope

logger = logging.getLogger(__name__)


def make_entity_key(name: str, entity_type: str) -> str:
    return f"{entity_type.strip().lower()}:{name.strip().lower()}"


def make_evidence_key(triple: ExtractedTriple) -> str:
    raw = (
        f"{triple.subject.lower()}|{triple.predicate.lower()}|{triple.object.lower()}|"
        f"{triple.chunk_id}|{triple.extraction_version}"
    )
    return sha256_text(raw)[:48]


def _get_or_create_entity(
    session: Session,
    *,
    name: str,
    entity_type: str,
    now: datetime,
) -> GraphEntity:
    key = make_entity_key(name, entity_type)
    entity = session.execute(select(GraphEntity).where(GraphEntity.entity_key == key)).scalar_one_or_none()
    if entity is not None:
        return entity
    entity = GraphEntity(
        id=uuid4(),
        entity_key=key,
        name=name[:256],
        entity_type=entity_type[:64],
        created_at=now,
        updated_at=now,
    )
    session.add(entity)
    session.flush()
    return entity


def persist_pg_evidence(
    session: Session,
    triples: Sequence[ExtractedTriple],
    *,
    now: datetime | None = None,
) -> list[tuple[GraphEvidence, GraphEntity, GraphEntity]]:
    """Persist triples into authoritative PostgreSQL graph tables."""
    if not triples:
        return []
    current = now or datetime.now(UTC)
    saved: list[tuple[GraphEvidence, GraphEntity, GraphEntity]] = []
    for triple in triples:
        ev_key = make_evidence_key(triple)
        existing = session.execute(
            select(GraphEvidence).where(GraphEvidence.evidence_key == ev_key)
        ).scalar_one_or_none()
        subj = _get_or_create_entity(session, name=triple.subject, entity_type=triple.subject_type, now=current)
        obj = _get_or_create_entity(session, name=triple.object, entity_type=triple.object_type, now=current)
        if existing is not None:
            saved.append((existing, subj, obj))
            continue
        row = GraphEvidence(
            id=uuid4(),
            evidence_key=ev_key,
            subject_entity_id=subj.id,
            predicate=triple.predicate[:128],
            object_entity_id=obj.id,
            document_id=triple.document_id,
            generation=triple.generation,
            chunk_id=triple.chunk_id,
            extraction_version=triple.extraction_version[:32],
            excerpt=triple.excerpt,
            confidence=triple.confidence,
            created_at=current,
        )
        session.add(row)
        session.flush()
        saved.append((row, subj, obj))
    return saved


def sync_neo4j_evidence(
    neo4j_client: Neo4jClient | None,
    saved: Sequence[tuple[GraphEvidence, GraphEntity, GraphEntity]],
) -> None:
    """Idempotently project persisted PostgreSQL evidence into Neo4j."""
    if neo4j_client is None or not saved:
        return
    cypher = (
        "MERGE (s:Entity {entity_key: $s_key}) "
        "ON CREATE SET s.name = $s_name, s.entity_type = $s_type "
        "MERGE (o:Entity {entity_key: $o_key}) "
        "ON CREATE SET o.name = $o_name, o.entity_type = $o_type "
        "MERGE (v:Evidence {evidence_key: $ev_key}) "
        "ON CREATE SET v.document_id = $doc_id, v.generation = $gen, v.chunk_id = $chunk_id, v.predicate = $pred "
        "MERGE (s)-[:RELATES {evidence_key: $ev_key, predicate: $pred}]->(o)"
    )
    for row, subj, obj in saved:
        try:
            neo4j_client.execute_write(
                cypher,
                {
                    "s_key": subj.entity_key,
                    "s_name": subj.name,
                    "s_type": subj.entity_type,
                    "o_key": obj.entity_key,
                    "o_name": obj.name,
                    "o_type": obj.entity_type,
                    "ev_key": row.evidence_key,
                    "pred": row.predicate,
                    "doc_id": str(row.document_id),
                    "gen": int(row.generation),
                    "chunk_id": str(row.chunk_id),
                },
            )
        except Exception as exc:
            logger.warning(
                "Neo4j evidence projection degraded; PostgreSQL remains authoritative",
                extra={"extra_data": {"evidence_key": row.evidence_key, "error_type": type(exc).__name__}},
            )


def delete_pg_evidence_by_generation(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
) -> list[str]:
    keys = list(
        session.execute(
            select(GraphEvidence.evidence_key).where(
                GraphEvidence.document_id == document_id,
                GraphEvidence.generation == generation,
            )
        )
        .scalars()
        .all()
    )
    session.execute(
        delete(GraphEvidence).where(
            GraphEvidence.document_id == document_id,
            GraphEvidence.generation == generation,
        )
    )
    session.flush()
    return keys


def delete_neo4j_evidence_keys(
    neo4j_client: Neo4jClient | None,
    *,
    document_id: UUID,
    generation: int,
) -> None:
    if neo4j_client is None:
        return
    try:
        neo4j_client.execute_write(
            "MATCH (:Entity)-[r:RELATES]->(:Entity) WHERE EXISTS { MATCH (v:Evidence {evidence_key: r.evidence_key, document_id: $doc_id, generation: $gen}) } DELETE r",
            {"doc_id": str(document_id), "gen": int(generation)},
        )
        neo4j_client.execute_write(
            "MATCH (v:Evidence {document_id: $doc_id, generation: $gen}) DELETE v",
            {"doc_id": str(document_id), "gen": int(generation)},
        )
    except Exception as exc:
        logger.warning(
            "Neo4j evidence cleanup degraded",
            extra={"extra_data": {"document_id": str(document_id), "generation": generation, "error_type": type(exc).__name__}},
        )


def fetch_neo4j_candidate_keys(
    neo4j_client: Neo4jClient | None,
    *,
    query: str,
    limit: int,
) -> list[str]:
    if neo4j_client is None or not query.strip():
        return []
    try:
        rows = neo4j_client.execute_read(
            "MATCH (s:Entity)-[r:RELATES]->(o:Entity) "
            "WHERE toLower(s.name) CONTAINS toLower($q) OR toLower(o.name) CONTAINS toLower($q) "
            "OR toLower(r.predicate) CONTAINS toLower($q) "
            "RETURN r.evidence_key AS evidence_key LIMIT $limit",
            {"q": query.strip(), "limit": int(limit)},
        )
        return [str(r["evidence_key"]) for r in rows if r.get("evidence_key")]
    except Exception as exc:
        logger.warning(
            "Neo4j query degraded; falling back to PostgreSQL graph tables",
            extra={"extra_data": {"error_type": type(exc).__name__}},
        )
        return []


def load_verified_evidence(
    session: Session,
    *,
    principal: Principal,
    scope: DocumentScope,
    query: str,
    candidate_keys: Sequence[str],
    limit: int,
) -> tuple[list[dict[str, object]], bool]:
    """Load graph evidence strictly re-verified against PG active_generation and 4D ACL."""
    subj = aliased(GraphEntity)
    obj = aliased(GraphEntity)
    cleaned = query.strip()
    pattern = f"%{cleaned}%"

    base_filter = (
        or_(
            GraphEvidence.evidence_key.in_(list(candidate_keys)),
            subj.name.ilike(pattern),
            obj.name.ilike(pattern),
            GraphEvidence.predicate.ilike(pattern),
        )
        if candidate_keys
        else or_(
            subj.name.ilike(pattern),
            obj.name.ilike(pattern),
            GraphEvidence.predicate.ilike(pattern),
        )
    )
    if not cleaned and not candidate_keys:
        return [], False

    # Check whether any candidate matches exist outside authorized scope (boolean only).
    all_rows = session.execute(
        select(GraphEvidence.id)
        .join(subj, subj.id == GraphEvidence.subject_entity_id)
        .join(obj, obj.id == GraphEvidence.object_entity_id)
        .join(Document, Document.id == GraphEvidence.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .where(
            base_filter,
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            Document.active_generation.is_not(None),
            GraphEvidence.generation == Document.active_generation,
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
        )
        .limit(1)
    ).first()

    if scope.empty or not scope.knowledge_base_ids:
        return [], all_rows is not None

    auth_stmt = (
        select(
            GraphEvidence.id,
            GraphEvidence.predicate,
            GraphEvidence.excerpt,
            GraphEvidence.document_id,
            Document.knowledge_base_id,
            Document.title.label("doc_title"),
            GraphEvidence.generation,
            GraphEvidence.chunk_id,
            Chunk.asset_id,
            subj.name.label("s_name"),
            subj.entity_type.label("s_type"),
            obj.name.label("o_name"),
            obj.entity_type.label("o_type"),
            Chunk.page,
            Chunk.section,
            Chunk.start_offset,
            Chunk.end_offset,
        )
        .join(subj, subj.id == GraphEvidence.subject_entity_id)
        .join(obj, obj.id == GraphEvidence.object_entity_id)
        .join(Document, Document.id == GraphEvidence.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .join(Chunk, Chunk.id == GraphEvidence.chunk_id)
        .where(
            base_filter,
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            Document.active_generation.is_not(None),
            GraphEvidence.generation == Document.active_generation,
            Chunk.generation == Document.active_generation,
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
            Document.knowledge_base_id.in_(scope.knowledge_base_ids),
            build_document_acl_filter(Document.id, principal),
        )
        .order_by(GraphEvidence.created_at.desc(), GraphEvidence.id.asc())
        .limit(limit)
    )
    rows = session.execute(auth_stmt).all()
    restricted_probe = session.execute(
        select(GraphEvidence.id)
        .join(subj, subj.id == GraphEvidence.subject_entity_id)
        .join(obj, obj.id == GraphEvidence.object_entity_id)
        .join(Document, Document.id == GraphEvidence.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .where(
            base_filter,
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            Document.active_generation.is_not(None),
            GraphEvidence.generation == Document.active_generation,
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
            Document.knowledge_base_id.in_(scope.knowledge_base_ids),
            ~build_document_acl_filter(Document.id, principal),
        )
        .limit(1)
    ).first()
    has_restricted = restricted_probe is not None or (all_rows is not None and not rows)
    results: list[dict[str, object]] = []
    for row in rows:
        results.append(
            {
                "id": row.id,
                "predicate": row.predicate,
                "excerpt": row.excerpt,
                "document_id": row.document_id,
                "knowledge_base_id": row.knowledge_base_id,
                "doc_title": row.doc_title,
                "generation": int(row.generation),
                "chunk_id": row.chunk_id,
                "asset_id": row.asset_id,
                "s_name": row.s_name,
                "s_type": row.s_type,
                "o_name": row.o_name,
                "o_type": row.o_type,
                "page": row.page,
                "section": row.section,
                "start_offset": row.start_offset,
                "end_offset": row.end_offset,
            }
        )
    return results, has_restricted
