"""PostgreSQL repository queries for FAQ jobs, clusters, candidates, entries, and sources."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from knowledge_manager.faq.models import FaqCandidate, FaqCluster, FaqEntry, FaqMiningJob, FaqSource


def get_mining_job(session: Session, job_id: UUID) -> FaqMiningJob | None:
    return session.get(FaqMiningJob, job_id)


def list_candidates_rows(
    session: Session,
    *,
    status: str | None,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[FaqCandidate]:
    stmt = select(FaqCandidate)
    if status is not None:
        stmt = stmt.where(FaqCandidate.status == status)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                FaqCandidate.created_at > cursor_created_at,
                (FaqCandidate.created_at == cursor_created_at) & (FaqCandidate.id > cursor_id),
            )
        )
    stmt = stmt.order_by(FaqCandidate.created_at.asc(), FaqCandidate.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_candidate_by_id(session: Session, candidate_id: UUID) -> FaqCandidate | None:
    return session.get(FaqCandidate, candidate_id)


def get_published_faq_by_norm(session: Session, normalized_question: str) -> FaqEntry | None:
    return session.execute(
        select(FaqEntry).where(
            FaqEntry.normalized_question == normalized_question,
            FaqEntry.status == "published",
        )
    ).scalar_one_or_none()


def get_faq_by_norm(session: Session, normalized_question: str) -> FaqEntry | None:
    return session.execute(
        select(FaqEntry).where(FaqEntry.normalized_question == normalized_question)
    ).scalar_one_or_none()


def list_published_faqs(session: Session) -> list[FaqEntry]:
    return list(
        session.execute(
            select(FaqEntry).where(FaqEntry.status == "published").order_by(FaqEntry.updated_at.desc())
        ).scalars().all()
    )


def list_faq_rows(
    session: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[FaqEntry]:
    stmt = select(FaqEntry)
    if status is not None:
        stmt = stmt.where(FaqEntry.status == status)
    if q is not None and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(or_(FaqEntry.question.ilike(pattern), FaqEntry.answer.ilike(pattern)))
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                FaqEntry.created_at > cursor_created_at,
                (FaqEntry.created_at == cursor_created_at) & (FaqEntry.id > cursor_id),
            )
        )
    stmt = stmt.order_by(FaqEntry.created_at.asc(), FaqEntry.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_faq_by_id(session: Session, faq_id: UUID) -> FaqEntry | None:
    return session.get(FaqEntry, faq_id)


def list_sources_for_faq(session: Session, faq_id: UUID) -> list[FaqSource]:
    return list(
        session.execute(
            select(FaqSource).where(FaqSource.faq_id == faq_id).order_by(FaqSource.created_at.asc())
        ).scalars().all()
    )


def list_sources_for_faqs(session: Session, faq_ids: list[UUID]) -> list[FaqSource]:
    if not faq_ids:
        return []
    return list(
        session.execute(
            select(FaqSource).where(FaqSource.faq_id.in_(faq_ids))
        ).scalars().all()
    )


def replace_faq_sources(
    session: Session,
    *,
    faq_id: UUID,
    sources: list[tuple[UUID, int, UUID | None]],
    now: datetime,
) -> None:
    session.execute(delete(FaqSource).where(FaqSource.faq_id == faq_id))
    for doc_id, generation, chunk_id in sources:
        session.add(
            FaqSource(
                faq_id=faq_id,
                document_id=doc_id,
                generation=generation,
                chunk_id=chunk_id,
                created_at=now,
            )
        )
    session.flush()


def find_existing_cluster_by_norm(session: Session, normalized_question: str) -> FaqCluster | None:
    return session.execute(
        select(FaqCluster).where(FaqCluster.normalized_question == normalized_question)
    ).scalars().first()
