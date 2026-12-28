"""PostgreSQL repository queries for knowledge gaps and knowledge tasks."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from knowledge_manager.gaps.models import (
    GapOccurrence,
    KnowledgeGap,
    KnowledgeTask,
    KnowledgeTaskDocument,
)


def get_occurrence_by_qa(session: Session, qa_id: UUID) -> GapOccurrence | None:
    return session.execute(
        select(GapOccurrence).where(GapOccurrence.qa_id == qa_id)
    ).scalar_one_or_none()


def find_gap(
    session: Session,
    *,
    normalized_question: str,
    department_id: UUID | None,
) -> KnowledgeGap | None:
    stmt = select(KnowledgeGap).where(KnowledgeGap.normalized_question == normalized_question)
    if department_id is None:
        stmt = stmt.where(KnowledgeGap.department_id.is_(None))
    else:
        stmt = stmt.where(KnowledgeGap.department_id == department_id)
    return session.execute(stmt).scalar_one_or_none()


def list_gaps_rows(
    session: Session,
    *,
    cursor_last_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[KnowledgeGap]:
    stmt = select(KnowledgeGap)
    if cursor_last_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                KnowledgeGap.last_at < cursor_last_at,
                (KnowledgeGap.last_at == cursor_last_at) & (KnowledgeGap.id < cursor_id),
            )
        )
    stmt = stmt.order_by(KnowledgeGap.last_at.desc(), KnowledgeGap.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_gap_by_id(session: Session, gap_id: UUID) -> KnowledgeGap | None:
    return session.get(KnowledgeGap, gap_id)


def get_active_task_for_gap(session: Session, gap_id: UUID) -> KnowledgeTask | None:
    return session.execute(
        select(KnowledgeTask).where(
            KnowledgeTask.gap_id == gap_id,
            KnowledgeTask.status.in_(("open", "in_progress")),
        )
    ).scalars().first()


def get_task_by_id(session: Session, task_id: UUID) -> KnowledgeTask | None:
    return session.get(KnowledgeTask, task_id)


def list_tasks_rows(
    session: Session,
    *,
    status: str | None,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[KnowledgeTask]:
    stmt = select(KnowledgeTask)
    if status is not None:
        stmt = stmt.where(KnowledgeTask.status == status)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                KnowledgeTask.created_at > cursor_created_at,
                (KnowledgeTask.created_at == cursor_created_at) & (KnowledgeTask.id > cursor_id),
            )
        )
    stmt = stmt.order_by(KnowledgeTask.created_at.asc(), KnowledgeTask.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_task_document_ids(session: Session, task_ids: list[UUID]) -> dict[UUID, list[UUID]]:
    if not task_ids:
        return {}
    rows = session.execute(
        select(KnowledgeTaskDocument).where(KnowledgeTaskDocument.task_id.in_(task_ids))
    ).scalars().all()
    out: dict[UUID, list[UUID]] = {tid: [] for tid in task_ids}
    for row in rows:
        out.setdefault(row.task_id, []).append(row.document_id)
    return out


def replace_task_documents(
    session: Session,
    *,
    task_id: UUID,
    document_ids: list[UUID],
    now: datetime,
) -> None:
    session.execute(delete(KnowledgeTaskDocument).where(KnowledgeTaskDocument.task_id == task_id))
    for doc_id in dict.fromkeys(document_ids):
        session.add(
            KnowledgeTaskDocument(
                id=uuid4(),
                task_id=task_id,
                document_id=doc_id,
                created_at=now,
            )
        )
    session.flush()
