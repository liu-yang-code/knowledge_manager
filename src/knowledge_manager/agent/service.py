"""Agent run lifecycle, approval workflow, durable execution/resume, and reconciliation."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from langgraph.types import Command
from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.agent import repository as repo
from knowledge_manager.agent.graph import AgentRuntimeContext, build_agent_state_graph
from knowledge_manager.agent.models import AgentRun, Approval
from knowledge_manager.agent.tools import ToolRegistry
from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import (ConflictError, ErrorCode, ResourceNotFoundError, RevisionMismatchError)
from knowledge_manager.iam import Principal, load_execution_principal, require_permission
from knowledge_manager.idempotency import (claim_idempotency_key, complete_idempotency_key, compute_request_fingerprint)
from knowledge_manager.knowledge import resolve_read_scope
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.outbox import enqueue_outbox
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows

logger = logging.getLogger(__name__)


def _serialize_agent_run(row: AgentRun) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "status": row.status,
        "version": row.version,
        "created_at": ensure_utc(row.created_at),
        "updated_at": ensure_utc(row.updated_at),
        "result": row.result,
        "error_code": row.error_code,
        "needs_reconciliation": bool(row.needs_reconciliation),
    }
    if row.model_id is not None:
        payload["model_id"] = str(row.model_id)
    if row.input_tokens is not None or row.output_tokens is not None or row.status == "completed":
        payload["usage"] = {"input_tokens": row.input_tokens, "output_tokens": row.output_tokens}
    return payload


def _serialize_approval(row: Approval) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "run_id": str(row.agent_run_id),
        "operation": row.operation,
        "risk": row.risk,
        "target_summary": row.target_summary,
        "expires_at": ensure_utc(row.expires_at),
        "status": row.status,
        "version": row.version,
    }


def _notify_automation_best_effort(
    session: Session,
    *,
    agent_run_id: UUID,
    status: str,
    result: str | None,
    error_code: str | None,
    now: datetime,
) -> None:
    try:
        from knowledge_manager.automation.service import sync_automation_run_from_target

        sync_automation_run_from_target(
            session,
            agent_run_id=agent_run_id,
            status=status,
            result=result,
            error_code=error_code,
            now=now,
        )
    except Exception:
        logger.debug("automation.sync skipped", exc_info=True)


def _resolve_agent_model_id_and_spec(
    session: Session,
    *,
    settings: RuntimeConfig,
    model_id: UUID | None,
) -> tuple[UUID | None, Any]:
    from knowledge_manager.analytics.models import ModelConfig
    from knowledge_manager.analytics.service import resolve_model_spec

    spec = resolve_model_spec(session, model_id=model_id, settings=settings, purpose="agent")
    resolved_id = model_id
    if resolved_id is None:
        row = session.query(ModelConfig).filter(ModelConfig.enabled.is_(True), ModelConfig.agent_enabled.is_(True), ModelConfig.is_default.is_(True)).first()
        if row is not None:
            resolved_id = row.id
    return resolved_id, spec


def create_agent_run(
    session: Session,
    *,
    settings: RuntimeConfig,
    principal: Principal,
    prompt: str,
    scope_mode: Literal["all_readable", "selection"] = "all_readable",
    selected_kb_ids: Sequence[UUID] = (),
    model_id: UUID | None = None,
    conversation_id: UUID | None = None,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a queued AgentRun and enqueue agent.execute atomically with idempotency."""
    current = now or datetime.now(UTC)
    unique_kb_ids = [str(k) for k in dict.fromkeys(selected_kb_ids)]
    fp = compute_request_fingerprint(
        {
            "prompt": prompt.strip(),
            "scope_mode": scope_mode,
            "selected_kb_ids": sorted(unique_kb_ids),
            "model_id": str(model_id) if model_id else None,
            "conversation_id": str(conversation_id) if conversation_id else None,
        }
    )
    outcome = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="createAgentRun",
        target_key="",
        request_key=idempotency_key,
        request_fingerprint=fp,
        now=current,
    )
    if outcome.replayed and outcome.result is not None:
        existing_id = outcome.result.get("run_id")
        if existing_id:
            existing = repo.get_agent_run_by_id(session, UUID(str(existing_id)))
            if existing is not None:
                return _serialize_agent_run(existing), True

    resolved_model_id, _ = _resolve_agent_model_id_and_spec(session, settings=settings, model_id=model_id)
    run = AgentRun(
        id=uuid4(),
        creator_id=principal.user_id,
        conversation_id=conversation_id,
        prompt=prompt.strip(),
        scope_mode=scope_mode,
        scope_kb_ids={"kb_ids": unique_kb_ids},
        model_id=resolved_model_id,
        status="queued",
        result=None,
        input_tokens=None,
        output_tokens=None,
        error_code=None,
        needs_reconciliation=False,
        version=1,
        created_at=current,
        updated_at=current,
        finished_at=None,
    )
    session.add(run)
    session.flush()
    enqueue_outbox(
        session,
        topic="agent.execute",
        subject_id=run.id,
        operation_key=f"agent-run:{run.id}",
        request_id=request_id,
        payload_ids={"run_id": str(run.id)},
        now=current,
    )
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="createAgentRun",
        target_key="",
        request_key=idempotency_key,
        http_status=202,
        result_reference={"run_id": str(run.id)},
        now=current,
    )
    return _serialize_agent_run(run), False


def list_agent_runs(
    session: Session,
    *,
    principal: Principal,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    is_admin = "agent.approve" in principal.permission_keys or "audit.read" in principal.permission_keys
    creator_filter = None if is_admin else principal.user_id
    fhash = compute_filter_hash({"creator_id": str(creator_filter) if creator_filter else None, "status": status})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        raw_ts, raw_id = decode_cursor(cursor, fhash, 2)
        c_ts = datetime.fromisoformat(raw_ts)
        c_id = UUID(raw_id)
    rows = repo.list_agent_run_rows(
        session,
        creator_id=creator_filter,
        status=status,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    return PageResult(items=[_serialize_agent_run(r) for r in page.items], next_cursor=page.next_cursor)


def get_agent_run(session: Session, *, principal: Principal, run_id: UUID) -> dict[str, Any]:
    row = repo.get_agent_run_by_id(session, run_id)
    if row is None:
        raise ResourceNotFoundError("Agent run not found")
    is_admin = "agent.approve" in principal.permission_keys or "audit.read" in principal.permission_keys
    if row.creator_id != principal.user_id and not is_admin:
        raise ResourceNotFoundError("Agent run not found")
    return _serialize_agent_run(row)


def list_approvals(
    session: Session,
    *,
    principal: Principal,
    run_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    run = repo.get_agent_run_by_id(session, run_id)
    if run is None:
        raise ResourceNotFoundError("Agent run not found")
    is_admin = "agent.approve" in principal.permission_keys or "audit.read" in principal.permission_keys
    if run.creator_id != principal.user_id and not is_admin:
        raise ResourceNotFoundError("Agent run not found")
    fhash = compute_filter_hash({"run_id": str(run_id)})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        raw_ts, raw_id = decode_cursor(cursor, fhash, 2)
        c_ts = datetime.fromisoformat(raw_ts)
        c_id = UUID(raw_id)
    rows = repo.list_approval_rows(
        session,
        agent_run_id=run_id,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    return PageResult(items=[_serialize_approval(r) for r in page.items], next_cursor=page.next_cursor)


def decide_approval(
    session: Session,
    *,
    principal: Principal,
    run_id: UUID,
    approval_id: UUID,
    decision: Literal["approve", "reject"],
    expected_version: int,
    reason: str | None = None,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """Record an approve/reject decision atomically and enqueue agent.resume."""
    require_permission(principal, "agent.approve")
    current = now or datetime.now(UTC)
    target_key = f"{run_id}:{approval_id}"
    fp = compute_request_fingerprint(
        {
            "run_id": str(run_id),
            "approval_id": str(approval_id),
            "decision": decision,
            "expected_version": expected_version,
            "reason": reason or "",
        }
    )
    outcome = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="decideApproval",
        target_key=target_key,
        request_key=idempotency_key,
        request_fingerprint=fp,
        now=current,
    )
    if outcome.replayed and outcome.result is not None:
        existing = repo.get_approval_by_id(session, approval_id)
        if existing is not None and existing.agent_run_id == run_id:
            return _serialize_approval(existing), True

    approval = repo.get_approval_by_id(session, approval_id)
    if approval is None or approval.agent_run_id != run_id:
        raise ResourceNotFoundError("Approval record not found")
    if approval.version != expected_version:
        raise RevisionMismatchError("Approval version mismatch")
    if approval.status != "pending":
        raise ConflictError("Approval is no longer pending", code=ErrorCode.APPROVAL_NOT_PENDING)
    if ensure_utc(approval.expires_at) <= current:
        approval.status = "expired"
        approval.version += 1
        approval.updated_at = current
        session.flush()
        raise ConflictError("Approval has expired", code=ErrorCode.APPROVAL_NOT_PENDING)

    approval.status = "approved" if decision == "approve" else "rejected"
    approval.decided_by = principal.user_id
    approval.decision_reason = reason[:300] if reason else None
    approval.decided_at = current
    approval.version += 1
    approval.updated_at = current

    run = repo.get_agent_run_by_id(session, run_id)
    if run is not None and run.status == "waiting_approval":
        run.status = "queued"
        run.version += 1
        run.updated_at = current
        _notify_automation_best_effort(
            session,
            agent_run_id=run.id,
            status="queued",
            result=None,
            error_code=None,
            now=current,
        )

    enqueue_outbox(
        session,
        topic="agent.resume",
        subject_id=run_id,
        operation_key=f"agent-resume:{approval_id}:{decision}",
        request_id=request_id,
        payload_ids={"run_id": str(run_id), "approval_id": str(approval_id)},
        now=current,
    )
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="decideApproval",
        target_key=target_key,
        request_key=idempotency_key,
        http_status=200,
        result_reference={"approval_id": str(approval.id), "status": approval.status},
        now=current,
    )
    session.flush()
    return _serialize_approval(approval), False


def _run_graph_with_lock(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    run_id: UUID,
    resume_payload: dict[str, Any] | None = None,
    checkpointer: Any | None = None,
    registry: ToolRegistry | None = None,
) -> dict[str, Any]:
    lock_key = f"agent:run:{run_id}"
    lock_token = str(uuid4())
    redis_client = getattr(container, "redis", None)
    acquired = False
    if redis_client is not None:
        acquired = redis_client.acquire_lock(lock_key, token=lock_token, ttl_seconds=120)
        if not acquired:
            with session_factory() as session:
                existing = repo.get_agent_run_by_id(session, run_id)
                if existing is not None:
                    return _serialize_agent_run(existing)
            raise ResourceNotFoundError("Agent run not found")
    try:
        with session_factory() as session:
            run = repo.get_agent_run_by_id(session, run_id)
            if run is None:
                raise ResourceNotFoundError("Agent run not found")
            if run.status in {"completed", "failed", "cancelled"}:
                return _serialize_agent_run(run)
            try:
                principal = load_execution_principal(session, run.creator_id)
            except Exception:
                now = datetime.now(UTC)
                run.status = "failed"
                run.error_code = ErrorCode.FORBIDDEN.value
                run.version += 1
                run.updated_at = now
                run.finished_at = now
                _notify_automation_best_effort(
                    session,
                    agent_run_id=run.id,
                    status="failed",
                    result=None,
                    error_code=ErrorCode.FORBIDDEN.value,
                    now=now,
                )
                session.commit()
                return _serialize_agent_run(run)
            selected_kbs = [UUID(str(k)) for k in (run.scope_kb_ids or {}).get("kb_ids", [])]
            scope = resolve_read_scope(
                session,
                principal=principal,
                scope_mode=run.scope_mode,  # type: ignore[arg-type]
                selected_kb_ids=selected_kbs,
            )
            _, model_spec = _resolve_agent_model_id_and_spec(
                session, settings=container.settings, model_id=run.model_id
            )
            run.status = "running"
            run.version += 1
            run.updated_at = datetime.now(UTC)
            prompt_text = run.prompt
            session.commit()

        runtime_deps = AgentRuntimeContext(
            session_factory=session_factory,
            principal=principal,
            scope=scope,
            model_spec=model_spec,
            registry=registry or ToolRegistry(),
            run_id=run_id,
            initial_prompt=prompt_text,
            max_iterations=container.settings.agent.max_iterations,
            run_token_budget=container.settings.agent.run_token_budget,
            max_context_tokens=container.settings.agent.max_context_tokens,
            keep_recent_tokens=container.settings.agent.keep_recent_tokens,
            max_output_tokens=container.settings.agent.max_output_tokens_per_turn,
            tool_output_max_chars=container.settings.agent.tool_output_max_chars,
            repeat_hint_rounds=container.settings.agent.repeat_same_call_hint_rounds,
            repeat_stop_rounds=container.settings.agent.repeat_same_call_stop_rounds,
            approval_ttl_hours=container.settings.agent.approval_ttl_hours,
        )
        config = {"configurable": {"thread_id": str(run_id)}}
        saver_ctx = nullcontext(checkpointer) if checkpointer is not None else container.checkpointer_manager.get_saver()

        with saver_ctx as saver:
            graph = build_agent_state_graph(container=container, checkpointer=saver, runtime_deps=runtime_deps)
            if resume_payload is not None:
                graph_result = graph.invoke(Command(resume=resume_payload), config=config)
            else:
                graph_result = graph.invoke({"run_id": str(run_id), "actor_id": str(principal.user_id)}, config=config)

        now = datetime.now(UTC)
        with session_factory() as session:
            run = repo.get_agent_run_by_id(session, run_id)
            assert run is not None
            run.input_tokens = int(graph_result.get("input_tokens", 0))
            run.output_tokens = int(graph_result.get("output_tokens", 0))
            run.needs_reconciliation = bool(graph_result.get("needs_reconciliation", False))
            run.updated_at = now
            run.version += 1
            if "__interrupt__" in graph_result and graph_result["__interrupt__"]:
                run.status = "waiting_approval"
                _notify_automation_best_effort(
                    session,
                    agent_run_id=run.id,
                    status="waiting_approval",
                    result=None,
                    error_code=None,
                    now=now,
                )
            elif graph_result.get("error_code"):
                run.status = "failed"
                run.error_code = str(graph_result["error_code"])[:64]
                run.result = graph_result.get("final_result")
                run.finished_at = now
                _notify_automation_best_effort(
                    session,
                    agent_run_id=run.id,
                    status="failed",
                    result=run.result,
                    error_code=run.error_code,
                    now=now,
                )
            else:
                run.status = "completed"
                run.result = str(graph_result.get("final_result") or "")
                run.error_code = None
                run.finished_at = now
                _notify_automation_best_effort(
                    session,
                    agent_run_id=run.id,
                    status="completed",
                    result=run.result,
                    error_code=None,
                    now=now,
                )
            session.commit()
            return _serialize_agent_run(run)
    except Exception as exc:
        logger.warning("Agent run failed", extra={"extra_data": {"run_id": str(run_id), "error_type": type(exc).__name__}})
        now = datetime.now(UTC)
        with session_factory() as session:
            run = repo.get_agent_run_by_id(session, run_id)
            if run is not None and run.status not in {"completed", "failed", "cancelled"}:
                run.status = "failed"
                run.error_code = getattr(getattr(exc, "code", None), "value", None) or ErrorCode.INTERNAL_ERROR.value
                run.version += 1
                run.updated_at = now
                run.finished_at = now
                _notify_automation_best_effort(
                    session,
                    agent_run_id=run.id,
                    status="failed",
                    result=None,
                    error_code=run.error_code,
                    now=now,
                )
                session.commit()
                return _serialize_agent_run(run)
        raise
    finally:
        if acquired and redis_client is not None:
            redis_client.release_lock(lock_key, token=lock_token)


def execute_agent_run(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    run_id: UUID,
    checkpointer: Any | None = None,
    registry: ToolRegistry | None = None,
) -> dict[str, Any]:
    return _run_graph_with_lock(session_factory, container, run_id=run_id, checkpointer=checkpointer, registry=registry)


def resume_agent_run(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    run_id: UUID,
    approval_id: UUID | None = None,
    checkpointer: Any | None = None,
    registry: ToolRegistry | None = None,
) -> dict[str, Any]:
    resume_payload: dict[str, Any] = {"decision": "reject", "reason": "approval missing"}
    if approval_id is not None:
        with session_factory() as session:
            approval = repo.get_approval_by_id(session, approval_id)
            if approval is not None and approval.agent_run_id == run_id:
                resume_payload = {
                    "decision": "approve" if approval.status == "approved" else "reject",
                    "reason": approval.decision_reason,
                }
    return _run_graph_with_lock(
        session_factory,
        container,
        run_id=run_id,
        resume_payload=resume_payload,
        checkpointer=checkpointer,
        registry=registry,
    )


def reconcile_agent_runs(session: Session, *, now: datetime | None = None) -> int:
    """Expire overdue pending approvals and fail their stalled waiting_approval runs."""
    current = now or datetime.now(UTC)
    expired = repo.list_expired_pending_approvals(session, now=current, limit=100)
    count = 0
    for app in expired:
        app.status = "expired"
        app.version += 1
        app.updated_at = current
        run = repo.get_agent_run_by_id(session, app.agent_run_id)
        if run is not None and run.status == "waiting_approval":
            run.status = "failed"
            run.error_code = ErrorCode.APPROVAL_NOT_PENDING.value
            run.version += 1
            run.updated_at = current
            run.finished_at = current
            _notify_automation_best_effort(
                session,
                agent_run_id=run.id,
                status="failed",
                result=None,
                error_code=run.error_code,
                now=current,
            )
        count += 1
    session.flush()
    return count
