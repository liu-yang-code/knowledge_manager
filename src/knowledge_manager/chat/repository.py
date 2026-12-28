"""PostgreSQL repository queries for conversations, qa_runs, messages, and citations."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from knowledge_manager.chat.models import Conversation, Message, MessageCitation, QaRun


def get_conversation_for_owner(
    session: Session,
    *,
    conversation_id: UUID,
    owner_id: UUID,
) -> Conversation | None:
    return session.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.owner_id == owner_id,
            Conversation.deleted_at.is_(None),
        )
    ).scalar_one_or_none()


def list_conversations_for_owner(
    session: Session,
    *,
    owner_id: UUID,
    cursor_updated_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Conversation]:
    stmt = select(Conversation).where(
        Conversation.owner_id == owner_id,
        Conversation.deleted_at.is_(None),
    )
    if cursor_updated_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Conversation.updated_at < cursor_updated_at,
                (Conversation.updated_at == cursor_updated_at) & (Conversation.id < cursor_id),
            )
        )
    stmt = stmt.order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_messages_for_conversation(
    session: Session,
    *,
    conversation_id: UUID,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Message]:
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Message.created_at > cursor_created_at,
                (Message.created_at == cursor_created_at) & (Message.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Message.created_at.asc(), Message.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_recent_messages(session: Session, *, conversation_id: UUID, limit: int = 20) -> list[Message]:
    rows = list(
        session.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit)
        ).scalars().all()
    )
    rows.reverse()
    return rows


def list_citations_for_messages(session: Session, message_ids: list[UUID]) -> list[MessageCitation]:
    if not message_ids:
        return []
    return list(
        session.execute(
            select(MessageCitation)
            .where(MessageCitation.message_id.in_(message_ids))
            .order_by(MessageCitation.ordinal.asc(), MessageCitation.id.asc())
        ).scalars().all()
    )


def get_qa_run_for_owner(session: Session, *, qa_id: UUID, owner_id: UUID) -> QaRun | None:
    return session.execute(
        select(QaRun).where(QaRun.id == qa_id, QaRun.owner_id == owner_id)
    ).scalar_one_or_none()


def find_qa_run_by_idempotency(
    session: Session,
    *,
    owner_id: UUID,
    conversation_id: UUID,
    idempotency_key: str,
) -> QaRun | None:
    return session.execute(
        select(QaRun)
        .where(
            QaRun.owner_id == owner_id,
            QaRun.conversation_id == conversation_id,
            QaRun.idempotency_key == idempotency_key,
        )
        .order_by(QaRun.created_at.desc())
    ).scalars().first()
