"""PostgreSQL repository queries for automations, schedules, runs, and notifications."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from knowledge_manager.automation.models import (Automation, AutomationRun, AutomationSchedule)


def get_automation_by_id(session: Session, automation_id: UUID) -> Automation | None:
    return session.execute(
        select(Automation).where(Automation.id == automation_id, Automation.deleted_at.is_(None))
    ).scalar_one_or_none()


def get_schedule_by_automation_id(session: Session, automation_id: UUID) -> AutomationSchedule | None:
    return session.execute(
        select(AutomationSchedule).where(AutomationSchedule.automation_id == automation_id)
    ).scalar_one_or_none()


def list_schedules_map(session: Session, automation_ids: list[UUID]) -> dict[UUID, AutomationSchedule]:
    if not automation_ids:
        return {}
    rows = session.execute(
        select(AutomationSchedule).where(AutomationSchedule.automation_id.in_(automation_ids))
    ).scalars().all()
    return {row.automation_id: row for row in rows}


def list_automations_rows(
    session: Session,
    *,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Automation]:
    stmt = select(Automation).where(Automation.deleted_at.is_(None))
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Automation.created_at < cursor_created_at,
                (Automation.created_at == cursor_created_at) & (Automation.id < cursor_id),
            )
        )
    stmt = stmt.order_by(Automation.created_at.desc(), Automation.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_automation_runs_rows(
    session: Session,
    *,
    automation_id: UUID,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[AutomationRun]:
    stmt = select(AutomationRun).where(AutomationRun.automation_id == automation_id)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                AutomationRun.created_at < cursor_created_at,
                (AutomationRun.created_at == cursor_created_at) & (AutomationRun.id < cursor_id),
            )
        )
    stmt = stmt.order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_automation_run_by_id(session: Session, *, automation_id: UUID, run_id: UUID) -> AutomationRun | None:
    return session.execute(
        select(AutomationRun).where(
            AutomationRun.id == run_id,
            AutomationRun.automation_id == automation_id,
        )
    ).scalar_one_or_none()


def get_automation_run_by_agent_run_id(session: Session, agent_run_id: UUID) -> AutomationRun | None:
    return session.execute(
        select(AutomationRun).where(AutomationRun.agent_run_id == agent_run_id)
    ).scalar_one_or_none()


def has_active_automation_run(session: Session, automation_id: UUID) -> bool:
    row = session.execute(
        select(AutomationRun.id)
        .where(
            AutomationRun.automation_id == automation_id,
            AutomationRun.status.in_(("queued", "running", "waiting_approval")),
        )
        .limit(1)
    ).first()
    return row is not None


def list_due_schedules(session: Session, *, now: datetime, limit: int = 100) -> list[AutomationSchedule]:
    stmt = (
        select(AutomationSchedule)
        .join(Automation, Automation.id == AutomationSchedule.automation_id)
        .where(
            Automation.state == "enabled",
            Automation.deleted_at.is_(None),
            AutomationSchedule.next_run_at.is_not(None),
            AutomationSchedule.next_run_at <= now,
        )
        .order_by(AutomationSchedule.next_run_at.asc())
        .limit(limit)
    )
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    return list(session.execute(stmt).scalars().all())
