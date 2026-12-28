"""Single-owner API idempotency table, fingerprinting, claiming, and completion logic."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Generic, TypeVar
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, Uuid, delete, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from knowledge_manager.errors import IdempotencyMismatchError
from knowledge_manager.infrastructure.db import Base, JSONDict

R = TypeVar("R")


class ApiIdempotency(Base):
    """Persistent idempotency ledger for the 15 idempotent API operations."""

    __tablename__ = "api_idempotency"
    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "operation",
            "target_key",
            "request_key",
            name="uq_api_idempotency_scope",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    target_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="in_progress")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_reference: Mapped[dict[str, Any] | None] = mapped_column(JSONDict, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True, slots=True)
class IdempotencyOutcome(Generic[R]):
    replayed: bool
    record: ApiIdempotency
    result: R | None


def _normalize_for_fingerprint(value: object) -> object:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _normalize_for_fingerprint(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_fingerprint(v) for v in value]
    return value


def compute_request_fingerprint(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over normalized non-sensitive request arguments."""
    normalized = _normalize_for_fingerprint(payload)
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def claim_idempotency_key(
    session: Session,
    *,
    actor_id: UUID,
    operation: str,
    target_key: str,
    request_key: str,
    request_fingerprint: str,
    ttl_hours: int = 24,
    now: datetime | None = None,
) -> IdempotencyOutcome[dict[str, Any]]:
    """Claim or replay an idempotency scope atomically within the current DB session."""
    current = now or datetime.now(UTC)
    expires_at = current + timedelta(hours=ttl_hours)

    stmt = (
        select(ApiIdempotency)
        .where(
            ApiIdempotency.actor_id == actor_id,
            ApiIdempotency.operation == operation,
            ApiIdempotency.target_key == target_key,
            ApiIdempotency.request_key == request_key,
        )
        .with_for_update()
    )
    existing = session.execute(stmt).scalar_one_or_none()
    if existing is not None:
        exp = existing.expires_at if existing.expires_at.tzinfo is not None else existing.expires_at.replace(tzinfo=UTC)
        if exp < current:
            existing.request_fingerprint = request_fingerprint
            existing.status = "in_progress"
            existing.http_status = None
            existing.result_reference = None
            existing.expires_at = expires_at
            existing.updated_at = current
            session.flush()
            return IdempotencyOutcome(replayed=False, record=existing, result=None)
        if existing.request_fingerprint != request_fingerprint:
            raise IdempotencyMismatchError()
        if existing.status == "completed":
            return IdempotencyOutcome(replayed=True, record=existing, result=existing.result_reference)
        return IdempotencyOutcome(replayed=False, record=existing, result=existing.result_reference)

    record = ApiIdempotency(
        id=uuid4(),
        actor_id=actor_id,
        operation=operation,
        target_key=target_key,
        request_key=request_key,
        request_fingerprint=request_fingerprint,
        status="in_progress",
        http_status=None,
        result_reference=None,
        expires_at=expires_at,
        created_at=current,
        updated_at=current,
    )
    session.add(record)
    session.flush()
    return IdempotencyOutcome(replayed=False, record=record, result=None)


def complete_idempotency_key(
    session: Session,
    *,
    actor_id: UUID,
    operation: str,
    target_key: str,
    request_key: str,
    http_status: int,
    result_reference: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Mark an in-progress idempotency record completed with non-sensitive result references."""
    current = now or datetime.now(UTC)
    stmt = select(ApiIdempotency).where(
        ApiIdempotency.actor_id == actor_id,
        ApiIdempotency.operation == operation,
        ApiIdempotency.target_key == target_key,
        ApiIdempotency.request_key == request_key,
    )
    record = session.execute(stmt).scalar_one_or_none()
    if record is None:
        return
    record.status = "completed"
    record.http_status = http_status
    record.result_reference = dict(result_reference)
    record.updated_at = current
    session.flush()


def fail_idempotency_key(
    session: Session,
    *,
    actor_id: UUID,
    operation: str,
    target_key: str,
    request_key: str,
    error_code: str,
    now: datetime | None = None,
) -> None:
    """Mark an idempotency record failed so clients can diagnose or safely retry."""
    current = now or datetime.now(UTC)
    stmt = select(ApiIdempotency).where(
        ApiIdempotency.actor_id == actor_id,
        ApiIdempotency.operation == operation,
        ApiIdempotency.target_key == target_key,
        ApiIdempotency.request_key == request_key,
    )
    record = session.execute(stmt).scalar_one_or_none()
    if record is None:
        return
    record.status = "failed"
    record.result_reference = {"error_code": error_code}
    record.updated_at = current
    session.flush()


def purge_expired_idempotency(
    session: Session,
    *,
    now: datetime,
    batch_size: int = 1000,
) -> int:
    """Delete up to batch_size expired idempotency records."""
    subq = (
        select(ApiIdempotency.id)
        .where(ApiIdempotency.expires_at < now)
        .limit(batch_size)
    )
    result = session.execute(delete(ApiIdempotency).where(ApiIdempotency.id.in_(subq)))
    return int(result.rowcount or 0)
