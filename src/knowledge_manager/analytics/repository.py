"""PostgreSQL repository queries for analytics, audit logs, models, and settings."""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from knowledge_manager.analytics.models import (
    AnalyticsBucket,
    AppSettings,
    ModelConfig,
    OperationAuditLog,
    QaAuditLog,
)


def get_qa_audit_by_qa_id(session: Session, qa_id: UUID) -> QaAuditLog | None:
    return session.execute(select(QaAuditLog).where(QaAuditLog.qa_id == qa_id)).scalar_one_or_none()


def get_operation_audit_by_id(session: Session, audit_id: UUID) -> OperationAuditLog | None:
    return session.get(OperationAuditLog, audit_id)


def get_operation_audit_by_qa_id(session: Session, qa_id: UUID) -> OperationAuditLog | None:
    return session.execute(
        select(OperationAuditLog)
        .where(OperationAuditLog.qa_id == qa_id, OperationAuditLog.action == "qa.ask")
        .order_by(OperationAuditLog.occurred_at.desc())
    ).scalars().first()


def list_operation_audit_rows(
    session: Session,
    *,
    action: str | None,
    actor_id: UUID | None,
    start_utc: datetime | None,
    end_utc: datetime | None,
    cursor_occurred_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[OperationAuditLog]:
    stmt = select(OperationAuditLog)
    if action is not None:
        stmt = stmt.where(OperationAuditLog.action == action)
    if actor_id is not None:
        stmt = stmt.where(OperationAuditLog.actor_id == actor_id)
    if start_utc is not None:
        stmt = stmt.where(OperationAuditLog.occurred_at >= start_utc)
    if end_utc is not None:
        stmt = stmt.where(OperationAuditLog.occurred_at < end_utc)
    if cursor_occurred_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                OperationAuditLog.occurred_at < cursor_occurred_at,
                (
                    (OperationAuditLog.occurred_at == cursor_occurred_at)
                    & (OperationAuditLog.id < cursor_id)
                ),
            )
        )
    stmt = stmt.order_by(OperationAuditLog.occurred_at.desc(), OperationAuditLog.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_qa_audit_in_range(
    session: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
) -> list[QaAuditLog]:
    return list(
        session.execute(
            select(QaAuditLog)
            .where(QaAuditLog.occurred_at >= start_utc, QaAuditLog.occurred_at < end_utc)
            .order_by(QaAuditLog.occurred_at.asc())
        )
        .scalars()
        .all()
    )


def list_frequent_question_rows(
    session: Session,
    *,
    start_utc: datetime,
    end_utc: datetime | None = None,
    limit: int = 10,
) -> list[tuple[str, str, int]]:
    stmt = (
        select(
            QaAuditLog.normalized_question,
            func.max(QaAuditLog.representative_question).label("rep"),
            func.count(QaAuditLog.id).label("freq"),
        )
        .where(QaAuditLog.occurred_at >= start_utc)
    )
    if end_utc is not None:
        stmt = stmt.where(QaAuditLog.occurred_at < end_utc)
    stmt = (
        stmt.group_by(QaAuditLog.normalized_question)
        .order_by(func.count(QaAuditLog.id).desc(), QaAuditLog.normalized_question.asc())
        .limit(limit)
    )
    rows = session.execute(stmt).all()
    return [(str(r[0]), str(r[1]), int(r[2])) for r in rows]


def list_model_configs_rows(
    session: Session,
    *,
    enabled_only: bool = False,
    providers: tuple[str, ...] = ("qwen", "deepseek"),
    cursor_id: UUID | None = None,
    limit: int | None = None,
) -> list[ModelConfig]:
    stmt = select(ModelConfig).where(ModelConfig.provider.in_(providers))
    if enabled_only:
        stmt = stmt.where(ModelConfig.enabled.is_(True))
    if cursor_id is not None:
        stmt = stmt.where(ModelConfig.id > cursor_id)
    stmt = stmt.order_by(ModelConfig.is_default.desc(), ModelConfig.name.asc(), ModelConfig.id.asc())
    if limit is not None:
        stmt = stmt.limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_model_config_by_id(session: Session, model_id: UUID) -> ModelConfig | None:
    return session.get(ModelConfig, model_id)


def get_default_model_config(
    session: Session,
    *,
    providers: tuple[str, ...] = ("qwen", "deepseek"),
) -> ModelConfig | None:
    return session.execute(
        select(ModelConfig)
        .where(ModelConfig.provider.in_(providers), ModelConfig.enabled.is_(True))
        .order_by(ModelConfig.is_default.desc(), ModelConfig.updated_at.desc())
    ).scalars().first()


def clear_other_default_models(session: Session, *, exclude_id: UUID, now: datetime) -> None:
    session.execute(
        update(ModelConfig)
        .where(ModelConfig.id != exclude_id, ModelConfig.is_default.is_(True))
        .values(is_default=False, updated_at=now)
    )


def get_app_settings_row(session: Session) -> AppSettings | None:
    return session.get(AppSettings, 1)


def get_bucket_by_date(session: Session, bucket_date: date) -> AnalyticsBucket | None:
    return session.execute(
        select(AnalyticsBucket).where(AnalyticsBucket.bucket_date == bucket_date)
    ).scalar_one_or_none()


def purge_old_qa_audits(session: Session, *, cutoff: datetime, batch_size: int = 1000) -> int:
    subq = select(QaAuditLog.id).where(QaAuditLog.occurred_at < cutoff).limit(batch_size)
    result = session.execute(delete(QaAuditLog).where(QaAuditLog.id.in_(subq)))
    return int(result.rowcount or 0)


def purge_old_operation_audits(session: Session, *, cutoff: datetime, batch_size: int = 1000) -> int:
    subq = select(OperationAuditLog.id).where(OperationAuditLog.occurred_at < cutoff).limit(batch_size)
    result = session.execute(delete(OperationAuditLog).where(OperationAuditLog.id.in_(subq)))
    return int(result.rowcount or 0)
