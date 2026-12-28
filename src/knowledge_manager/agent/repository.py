"""PostgreSQL repository queries for Agent runs, audit logs, approvals, and tool effects."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from knowledge_manager.agent.models import AgentAuditLog, AgentRun, Approval, ToolEffect


def get_agent_run_by_id(session: Session, run_id: UUID) -> AgentRun | None:
    return session.get(AgentRun, run_id)


def list_agent_run_rows(
    session: Session,
    *,
    creator_id: UUID | None,
    status: str | None,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[AgentRun]:
    stmt = select(AgentRun)
    if creator_id is not None:
        stmt = stmt.where(AgentRun.creator_id == creator_id)
    if status is not None:
        stmt = stmt.where(AgentRun.status == status)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                AgentRun.created_at < cursor_created_at,
                (AgentRun.created_at == cursor_created_at) & (AgentRun.id < cursor_id),
            )
        )
    stmt = stmt.order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def list_approval_rows(
    session: Session,
    *,
    agent_run_id: UUID,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Approval]:
    stmt = select(Approval).where(Approval.agent_run_id == agent_run_id)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Approval.created_at < cursor_created_at,
                (Approval.created_at == cursor_created_at) & (Approval.id < cursor_id),
            )
        )
    stmt = stmt.order_by(Approval.created_at.desc(), Approval.id.desc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_approval_by_id(session: Session, approval_id: UUID) -> Approval | None:
    return session.get(Approval, approval_id)


def get_approval_by_key(session: Session, *, agent_run_id: UUID, tool_call_key: str) -> Approval | None:
    return session.execute(
        select(Approval).where(
            Approval.agent_run_id == agent_run_id,
            Approval.tool_call_key == tool_call_key,
        )
    ).scalar_one_or_none()


def list_expired_pending_approvals(session: Session, *, now: datetime, limit: int = 100) -> list[Approval]:
    return list(
        session.execute(
            select(Approval)
            .where(Approval.status == "pending", Approval.expires_at <= now)
            .limit(limit)
        )
        .scalars()
        .all()
    )


def get_tool_effect(session: Session, *, agent_run_id: UUID, tool_call_key: str) -> ToolEffect | None:
    return session.execute(
        select(ToolEffect).where(
            ToolEffect.agent_run_id == agent_run_id,
            ToolEffect.tool_call_key == tool_call_key,
        )
    ).scalar_one_or_none()


def list_run_audit_logs(session: Session, agent_run_id: UUID) -> list[AgentAuditLog]:
    return list(
        session.execute(
            select(AgentAuditLog)
            .where(AgentAuditLog.agent_run_id == agent_run_id)
            .order_by(AgentAuditLog.created_at.asc())
        )
        .scalars()
        .all()
    )
