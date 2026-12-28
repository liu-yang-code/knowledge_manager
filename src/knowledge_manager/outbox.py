"""Single-owner transactional outbox table, envelope contract, claiming, and relay loop."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, Uuid, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from knowledge_manager.infrastructure.db import Base, JSONDict, session_scope


class OutboxMessage(Base):
    """Transactional outbox guaranteeing atomic DB writes and broker dispatch."""

    __tablename__ = "outbox_messages"
    __table_args__ = (
        UniqueConstraint("topic", "operation_key", name="uq_outbox_messages_topic_operation_key"),
        Index("ix_outbox_messages_state_available", "state", "available_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    subject_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload_ids: Mapped[dict[str, str]] = mapped_column(JSONDict, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True, slots=True)
class TaskEnvelope:
    """Minimal ID-only async envelope dispatched to Celery brokers."""

    version: int
    message_id: UUID
    topic: str
    subject_id: UUID
    request_id: str | None
    enqueued_at: datetime
    payload_ids: dict[str, str]


def enqueue_outbox(
    session: Session,
    *,
    topic: str,
    subject_id: UUID,
    operation_key: str,
    request_id: str | None = None,
    payload_ids: Mapping[str, str] | None = None,
    available_at: datetime | None = None,
    now: datetime | None = None,
) -> UUID:
    """Insert an outbox message idempotently inside the caller's DB transaction."""
    current = now or datetime.now(UTC)
    target_time = available_at or current
    safe_payload = {str(k): str(v) for k, v in (payload_ids or {}).items()}
    new_id = uuid4()

    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = (
            pg_insert(OutboxMessage)
            .values(
                id=new_id,
                topic=topic,
                operation_key=operation_key,
                subject_id=subject_id,
                request_id=request_id,
                payload_ids=safe_payload,
                state="pending",
                retry_count=0,
                last_error=None,
                available_at=target_time,
                lease_until=None,
                dispatched_at=None,
                created_at=current,
                updated_at=current,
            )
            .on_conflict_do_nothing(index_elements=["topic", "operation_key"])
            .returning(OutboxMessage.id)
        )
        inserted_id = session.execute(stmt).scalar_one_or_none()
        if inserted_id is not None:
            return inserted_id
        existing_id = session.execute(
            select(OutboxMessage.id).where(
                OutboxMessage.topic == topic,
                OutboxMessage.operation_key == operation_key,
            )
        ).scalar_one()
        return existing_id

    existing = session.execute(
        select(OutboxMessage.id).where(
            OutboxMessage.topic == topic,
            OutboxMessage.operation_key == operation_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    msg = OutboxMessage(
        id=new_id,
        topic=topic,
        operation_key=operation_key,
        subject_id=subject_id,
        request_id=request_id,
        payload_ids=safe_payload,
        state="pending",
        retry_count=0,
        last_error=None,
        available_at=target_time,
        lease_until=None,
        dispatched_at=None,
        created_at=current,
        updated_at=current,
    )
    session.add(msg)
    session.flush()
    return msg.id


def claim_pending_outbox(
    session: Session,
    *,
    now: datetime,
    limit: int = 100,
    lease_seconds: int = 60,
) -> list[OutboxMessage]:
    """Claim due or expired-lease pending outbox rows using SKIP LOCKED on PostgreSQL."""
    stmt = (
        select(OutboxMessage)
        .where(
            OutboxMessage.state == "pending",
            or_(
                OutboxMessage.available_at <= now,
                (OutboxMessage.lease_until.is_not(None)) & (OutboxMessage.lease_until < now),
            ),
        )
        .order_by(OutboxMessage.available_at.asc(), OutboxMessage.created_at.asc())
        .limit(limit)
    )
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    rows = list(session.execute(stmt).scalars().all())
    lease_until = now + timedelta(seconds=lease_seconds)
    for row in rows:
        row.lease_until = lease_until
        row.updated_at = now
    session.flush()
    return rows


def mark_outbox_dispatched(
    session: Session,
    message_id: UUID,
    *,
    dispatched_at: datetime,
) -> None:
    """Mark an outbox message as dispatched to the message broker."""
    row = session.get(OutboxMessage, message_id)
    if row is None:
        return
    row.state = "dispatched"
    row.dispatched_at = dispatched_at
    row.lease_until = None
    row.updated_at = dispatched_at
    session.flush()


def mark_outbox_retry(
    session: Session,
    message_id: UUID,
    *,
    error_summary: str,
    backoff_seconds: int,
    max_retries: int = 10,
    now: datetime,
) -> None:
    """Record a dispatch failure and either schedule retry or mark failed permanently."""
    row = session.get(OutboxMessage, message_id)
    if row is None:
        return
    row.retry_count += 1
    row.last_error = error_summary[:500]
    row.lease_until = None
    row.updated_at = now
    if row.retry_count >= max_retries:
        row.state = "failed"
    else:
        row.available_at = now + timedelta(seconds=backoff_seconds)
    session.flush()


def relay_pending_outbox(
    session_factory: sessionmaker[Session],
    publish_fn: Callable[[TaskEnvelope], None],
    *,
    limit: int = 100,
    now: datetime | None = None,
) -> int:
    """Claim due outbox messages in a short transaction and publish each to the broker."""
    current = now or datetime.now(UTC)
    claimed_envelopes: list[TaskEnvelope] = []
    with session_scope(session_factory) as session:
        rows = claim_pending_outbox(session, now=current, limit=limit)
        for row in rows:
            claimed_envelopes.append(
                TaskEnvelope(
                    version=1,
                    message_id=row.id,
                    topic=row.topic,
                    subject_id=row.subject_id,
                    request_id=row.request_id,
                    enqueued_at=row.created_at,
                    payload_ids=dict(row.payload_ids or {}),
                )
            )

    dispatched_count = 0
    for env in claimed_envelopes:
        try:
            publish_fn(env)
        except Exception as exc:
            with session_scope(session_factory) as session:
                mark_outbox_retry(
                    session,
                    env.message_id,
                    error_summary=f"{type(exc).__name__}: {exc}",
                    backoff_seconds=15,
                    now=datetime.now(UTC),
                )
        else:
            with session_scope(session_factory) as session:
                mark_outbox_dispatched(session, env.message_id, dispatched_at=datetime.now(UTC))
            dispatched_count += 1
    return dispatched_count
