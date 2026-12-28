"""SQLAlchemy repository for vector, ParadeDB 0.28.4 BM25, and restricted-exists probe."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import bindparam, cast, delete, func, literal, not_, select
from sqlalchemy.orm import Session

from knowledge_manager.iam import Principal, build_document_acl_filter
from knowledge_manager.infrastructure.db import HalfVecType, format_halfvec_literal
from knowledge_manager.knowledge.models import Chunk, Document, KnowledgeBase
from knowledge_manager.knowledge.scope import DocumentScope
from knowledge_manager.retrieval.models import Embedding

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[a-zA-Z0-9]+")


@dataclass(frozen=True, slots=True)
class RawHit:
    chunk_id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    generation: int
    title: str
    content: str
    asset_id: UUID | None
    page: int | None
    section: str | None
    start_offset: int | None
    end_offset: int | None
    score: float
    channel: str


def _is_postgresql(session: Session) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def _lexical_overlap_score(query_text: str, content: str) -> float:
    q_tokens = set(_TOKEN_RE.findall(query_text.lower()))
    if not q_tokens or not content:
        return 0.0
    c_lower = content.lower()
    hits = sum(1 for tok in q_tokens if tok in c_lower)
    return hits / len(q_tokens)


def insert_embeddings(
    session: Session,
    items: Sequence[tuple[UUID, UUID, int, str, list[float]]],
    *,
    now: datetime | None = None,
) -> int:
    """Insert or replace embeddings for (chunk_id, document_id, generation, model_version, vector)."""
    if not items:
        return 0
    current = now or datetime.now(UTC)
    chunk_ids = [item[0] for item in items]
    session.execute(delete(Embedding).where(Embedding.chunk_id.in_(chunk_ids)))
    for chunk_id, doc_id, generation, model_version, vector in items:
        session.add(
            Embedding(
                id=uuid4(),
                chunk_id=chunk_id,
                document_id=doc_id,
                generation=generation,
                model_version=model_version,
                embedding=vector,
                created_at=current,
            )
        )
    session.flush()
    return len(items)


def delete_embedding_by_chunk(session: Session, chunk_id: UUID) -> int:
    result = session.execute(delete(Embedding).where(Embedding.chunk_id == chunk_id))
    session.flush()
    return int(result.rowcount or 0)


def delete_embeddings_by_generation(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
) -> int:
    result = session.execute(
        delete(Embedding).where(
            Embedding.document_id == document_id,
            Embedding.generation == generation,
        )
    )
    session.flush()
    return int(result.rowcount or 0)


def query_vector_candidates(
    session: Session,
    *,
    query_vector: list[float],
    model_version: str,
    principal: Principal,
    scope: DocumentScope,
    top_k: int = 30,
    threshold: float = 0.2,
) -> list[RawHit]:
    """Query pgvector halfvec cosine similarity with inline 4D ACL and active_generation."""
    if scope.empty or not scope.knowledge_base_ids:
        return []

    if _is_postgresql(session):
        qvec_literal = format_halfvec_literal(query_vector, expected_dim=1024)
        qvec_expr = cast(bindparam("qvec", value=qvec_literal), HalfVecType(1024))
        dist_expr = Embedding.embedding.op("<=>")(qvec_expr)
        score_expr = (literal(1.0) - dist_expr).label("score")
        stmt = (
            select(
                Chunk.id,
                Chunk.document_id,
                Document.knowledge_base_id,
                Chunk.generation,
                Document.title,
                Chunk.content,
                Chunk.asset_id,
                Chunk.page,
                Chunk.section,
                Chunk.start_offset,
                Chunk.end_offset,
                score_expr,
            )
            .join(Chunk, Chunk.id == Embedding.chunk_id)
            .join(Document, Document.id == Chunk.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(
                Embedding.model_version == model_version,
                Document.enabled.is_(True),
                Document.deleted_at.is_(None),
                Document.active_generation.is_not(None),
                Chunk.generation == Document.active_generation,
                KnowledgeBase.enabled.is_(True),
                KnowledgeBase.deleted_at.is_(None),
                Document.knowledge_base_id.in_(scope.knowledge_base_ids),
                build_document_acl_filter(Document.id, principal),
                (literal(1.0) - dist_expr) >= threshold,
            )
            .order_by(dist_expr.asc(), Chunk.id.asc())
            .limit(top_k)
        )
        rows = session.execute(stmt).all()
        return [
            RawHit(
                chunk_id=row.id,
                document_id=row.document_id,
                knowledge_base_id=row.knowledge_base_id,
                generation=int(row.generation),
                title=row.title,
                content=row.content,
                asset_id=row.asset_id,
                page=row.page,
                section=row.section,
                start_offset=row.start_offset,
                end_offset=row.end_offset,
                score=float(row.score),
                channel="vector",
            )
            for row in rows
        ]

    # SQLite fallback for offline unit tests (exact same SQL ACL filter)
    stmt = (
        select(
            Chunk.id,
            Chunk.document_id,
            Document.knowledge_base_id,
            Chunk.generation,
            Document.title,
            Chunk.content,
            Chunk.asset_id,
            Chunk.page,
            Chunk.section,
            Chunk.start_offset,
            Chunk.end_offset,
            Embedding.embedding,
        )
        .join(Chunk, Chunk.id == Embedding.chunk_id)
        .join(Document, Document.id == Chunk.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .where(
            Embedding.model_version == model_version,
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            Document.active_generation.is_not(None),
            Chunk.generation == Document.active_generation,
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
            Document.knowledge_base_id.in_(scope.knowledge_base_ids),
            build_document_acl_filter(Document.id, principal),
        )
    )
    hits: list[RawHit] = []
    for row in session.execute(stmt).all():
        sim = _cosine_similarity(query_vector, row.embedding)
        if sim >= threshold:
            hits.append(
                RawHit(
                    chunk_id=row.id,
                    document_id=row.document_id,
                    knowledge_base_id=row.knowledge_base_id,
                    generation=int(row.generation),
                    title=row.title,
                    content=row.content,
                    asset_id=row.asset_id,
                    page=row.page,
                    section=row.section,
                    start_offset=row.start_offset,
                    end_offset=row.end_offset,
                    score=sim,
                    channel="vector",
                )
            )
    hits.sort(key=lambda h: (-h.score, str(h.chunk_id)))
    return hits[:top_k]


def query_bm25_candidates(
    session: Session,
    *,
    query_text: str,
    principal: Principal,
    scope: DocumentScope,
    top_k: int = 30,
    threshold: float = 0.3,
) -> list[RawHit]:
    """Query ParadeDB 0.28.4 BM25 (`content ||| :q` + `paradedb.score(id)`) with 4D ACL."""
    cleaned = query_text.strip()
    if scope.empty or not scope.knowledge_base_ids or not cleaned:
        return []

    if _is_postgresql(session):
        match_expr = Chunk.content.op("|||")(bindparam("q", value=cleaned))
        score_expr = func.paradedb.score(Chunk.id).label("score")
        stmt = (
            select(
                Chunk.id,
                Chunk.document_id,
                Document.knowledge_base_id,
                Chunk.generation,
                Document.title,
                Chunk.content,
                Chunk.asset_id,
                Chunk.page,
                Chunk.section,
                Chunk.start_offset,
                Chunk.end_offset,
                score_expr,
            )
            .join(Document, Document.id == Chunk.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(
                Document.enabled.is_(True),
                Document.deleted_at.is_(None),
                Document.active_generation.is_not(None),
                Chunk.generation == Document.active_generation,
                KnowledgeBase.enabled.is_(True),
                KnowledgeBase.deleted_at.is_(None),
                Document.knowledge_base_id.in_(scope.knowledge_base_ids),
                build_document_acl_filter(Document.id, principal),
                match_expr,
                func.paradedb.score(Chunk.id) >= threshold,
            )
            .order_by(score_expr.desc(), Chunk.id.asc())
            .limit(top_k)
        )
        rows = session.execute(stmt).all()
        return [
            RawHit(
                chunk_id=row.id,
                document_id=row.document_id,
                knowledge_base_id=row.knowledge_base_id,
                generation=int(row.generation),
                title=row.title,
                content=row.content,
                asset_id=row.asset_id,
                page=row.page,
                section=row.section,
                start_offset=row.start_offset,
                end_offset=row.end_offset,
                score=float(row.score),
                channel="bm25",
            )
            for row in rows
        ]

    # SQLite fallback for offline unit tests (exact same SQL ACL filter)
    stmt = (
        select(
            Chunk.id,
            Chunk.document_id,
            Document.knowledge_base_id,
            Chunk.generation,
            Document.title,
            Chunk.content,
            Chunk.asset_id,
            Chunk.page,
            Chunk.section,
            Chunk.start_offset,
            Chunk.end_offset,
        )
        .join(Document, Document.id == Chunk.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .where(
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            Document.active_generation.is_not(None),
            Chunk.generation == Document.active_generation,
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
            Document.knowledge_base_id.in_(scope.knowledge_base_ids),
            build_document_acl_filter(Document.id, principal),
        )
    )
    hits: list[RawHit] = []
    for row in session.execute(stmt).all():
        score = _lexical_overlap_score(cleaned, row.content)
        if score >= threshold:
            hits.append(
                RawHit(
                    chunk_id=row.id,
                    document_id=row.document_id,
                    knowledge_base_id=row.knowledge_base_id,
                    generation=int(row.generation),
                    title=row.title,
                    content=row.content,
                    asset_id=row.asset_id,
                    page=row.page,
                    section=row.section,
                    start_offset=row.start_offset,
                    end_offset=row.end_offset,
                    score=score,
                    channel="bm25",
                )
            )
    hits.sort(key=lambda h: (-h.score, str(h.chunk_id)))
    return hits[:top_k]


def probe_restricted_exists(
    session: Session,
    *,
    query_vector: list[float] | None,
    model_version: str,
    query_text: str,
    principal: Principal,
    probe_kb_ids: Sequence[UUID] | None,
    vector_threshold: float,
    keyword_threshold: float,
) -> bool:
    """Boolean-only probe checking if unauthorized active docs match thresholds (zero leakage)."""
    if probe_kb_ids is not None and not probe_kb_ids:
        return False

    cleaned = query_text.strip()
    kb_filter: list[Any] = [
        Document.enabled.is_(True),
        Document.deleted_at.is_(None),
        Document.active_generation.is_not(None),
        Chunk.generation == Document.active_generation,
        KnowledgeBase.enabled.is_(True),
        KnowledgeBase.deleted_at.is_(None),
        not_(build_document_acl_filter(Document.id, principal)),
    ]
    if probe_kb_ids is not None:
        kb_filter.append(Document.knowledge_base_id.in_(tuple(probe_kb_ids)))

    if _is_postgresql(session):
        if query_vector is not None:
            qvec_literal = format_halfvec_literal(query_vector, expected_dim=1024)
            qvec_expr = cast(bindparam("qvec_probe", value=qvec_literal), HalfVecType(1024))
            dist_expr = Embedding.embedding.op("<=>")(qvec_expr)
            vec_stmt = (
                select(literal(1))
                .select_from(Embedding)
                .join(Chunk, Chunk.id == Embedding.chunk_id)
                .join(Document, Document.id == Chunk.document_id)
                .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
                .where(
                    Embedding.model_version == model_version,
                    *kb_filter,
                    (literal(1.0) - dist_expr) >= vector_threshold,
                )
                .limit(1)
            )
            if session.execute(vec_stmt).first() is not None:
                return True

        if cleaned:
            match_expr = Chunk.content.op("|||")(bindparam("q_probe", value=cleaned))
            bm25_stmt = (
                select(literal(1))
                .select_from(Chunk)
                .join(Document, Document.id == Chunk.document_id)
                .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
                .where(
                    *kb_filter,
                    match_expr,
                    func.paradedb.score(Chunk.id) >= keyword_threshold,
                )
                .limit(1)
            )
            if session.execute(bm25_stmt).first() is not None:
                return True
        return False

    # SQLite offline test fallback
    if query_vector is not None:
        vec_rows = session.execute(
            select(Embedding.embedding)
            .join(Chunk, Chunk.id == Embedding.chunk_id)
            .join(Document, Document.id == Chunk.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(Embedding.model_version == model_version, *kb_filter)
        ).scalars().all()
        if any(_cosine_similarity(query_vector, vec) >= vector_threshold for vec in vec_rows):
            return True
    if cleaned:
        txt_rows = session.execute(
            select(Chunk.content)
            .join(Document, Document.id == Chunk.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(*kb_filter)
        ).scalars().all()
        if any(_lexical_overlap_score(cleaned, txt) >= keyword_threshold for txt in txt_rows):
            return True
    return False
