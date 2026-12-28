"""SQLAlchemy repository for Knowledge domain tables."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from knowledge_manager.iam import Principal, build_document_acl_filter
from knowledge_manager.knowledge.models import Category, Chunk, Document, DocumentAsset, DocumentGeneration, KnowledgeBase


def ensure_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def list_kb_rows(
    session: Session,
    *,
    principal: Principal,
    manage_view: bool,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[KnowledgeBase]:
    stmt = select(KnowledgeBase).where(KnowledgeBase.deleted_at.is_(None))
    if not manage_view:
        stmt = stmt.where(
            KnowledgeBase.enabled.is_(True),
            select(Document.id)
            .where(
                Document.knowledge_base_id == KnowledgeBase.id,
                Document.enabled.is_(True),
                Document.active_generation.is_not(None),
                Document.deleted_at.is_(None),
                build_document_acl_filter(Document.id, principal),
            )
            .exists(),
        )
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                KnowledgeBase.created_at > cursor_created_at,
                (KnowledgeBase.created_at == cursor_created_at) & (KnowledgeBase.id > cursor_id),
            )
        )
    stmt = stmt.order_by(KnowledgeBase.created_at.asc(), KnowledgeBase.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_kb_by_id(session: Session, kb_id: UUID) -> KnowledgeBase | None:
    return session.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id, KnowledgeBase.deleted_at.is_(None))).scalar_one_or_none()


def count_kb_documents(session: Session, kb_id: UUID) -> int:
    return int(session.execute(select(func.count()).select_from(Document).where(Document.knowledge_base_id == kb_id, Document.deleted_at.is_(None))).scalar_one())


def list_categories_rows(
    session: Session,
    *,
    kb_id: UUID,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Category]:
    stmt = select(Category).where(Category.knowledge_base_id == kb_id, Category.deleted_at.is_(None))
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Category.created_at > cursor_created_at,
                (Category.created_at == cursor_created_at) & (Category.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Category.created_at.asc(), Category.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_category_by_id(session: Session, category_id: UUID) -> Category | None:
    return session.execute(select(Category).where(Category.id == category_id, Category.deleted_at.is_(None))).scalar_one_or_none()


def count_category_children(session: Session, category_id: UUID) -> int:
    return int(session.execute(select(func.count()).select_from(Category).where(Category.parent_id == category_id, Category.deleted_at.is_(None))).scalar_one())


def count_category_documents(session: Session, category_id: UUID) -> int:
    return int(session.execute(select(func.count()).select_from(Document).where(Document.category_id == category_id, Document.deleted_at.is_(None))).scalar_one())


def list_documents_rows(
    session: Session,
    *,
    principal: Principal,
    manage_view: bool,
    knowledge_base_id: UUID | None,
    category_id: UUID | None,
    enabled: bool | None = None,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Document]:
    stmt = select(Document).where(Document.deleted_at.is_(None))
    if knowledge_base_id is not None:
        stmt = stmt.where(Document.knowledge_base_id == knowledge_base_id)
    if category_id is not None:
        stmt = stmt.where(Document.category_id == category_id)
    if enabled is not None:
        stmt = stmt.where(Document.enabled.is_(enabled))
    if not manage_view:
        stmt = stmt.where(
            Document.enabled.is_(True),
            Document.active_generation.is_not(None),
            build_document_acl_filter(Document.id, principal),
        )
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Document.created_at > cursor_created_at,
                (Document.created_at == cursor_created_at) & (Document.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Document.created_at.asc(), Document.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_document_by_id(session: Session, document_id: UUID) -> Document | None:
    return session.execute(select(Document).where(Document.id == document_id, Document.deleted_at.is_(None))).scalar_one_or_none()


def get_generation(session: Session, document_id: UUID, generation: int) -> DocumentGeneration | None:
    return session.execute(
        select(DocumentGeneration).where(DocumentGeneration.document_id == document_id, DocumentGeneration.generation == generation)
    ).scalar_one_or_none()


def get_asset_by_id(session: Session, document_id: UUID, asset_id: UUID) -> DocumentAsset | None:
    return session.execute(
        select(DocumentAsset).where(DocumentAsset.document_id == document_id, DocumentAsset.id == asset_id)
    ).scalar_one_or_none()


def list_chunks_rows(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
    cursor_ordinal: int | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Chunk]:
    stmt = select(Chunk).where(Chunk.document_id == document_id, Chunk.generation == generation)
    if cursor_ordinal is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Chunk.ordinal > cursor_ordinal,
                (Chunk.ordinal == cursor_ordinal) & (Chunk.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Chunk.ordinal.asc(), Chunk.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_chunk_by_id(session: Session, document_id: UUID, chunk_id: UUID) -> Chunk | None:
    return session.execute(select(Chunk).where(Chunk.document_id == document_id, Chunk.id == chunk_id)).scalar_one_or_none()


def next_chunk_ordinal(session: Session, document_id: UUID, generation: int) -> int:
    current_max = session.execute(
        select(func.max(Chunk.ordinal)).where(Chunk.document_id == document_id, Chunk.generation == generation)
    ).scalar_one()
    return int(current_max or 0) + 1


def get_latest_ingest_statuses(session: Session, document_ids: list[UUID]) -> dict[UUID, str]:
    """Return the latest IngestJob.status for each requested document_id."""
    if not document_ids:
        return {}
    from knowledge_manager.ingest.models import IngestJob

    rows = session.execute(
        select(IngestJob.document_id, IngestJob.status, IngestJob.created_at, IngestJob.id)
        .where(IngestJob.document_id.in_(document_ids))
        .order_by(IngestJob.created_at.desc(), IngestJob.id.desc())
    ).all()
    result: dict[UUID, str] = {}
    for doc_id, status_val, _created_at, _job_id in rows:
        if doc_id not in result:
            result[doc_id] = str(status_val)
    return result
