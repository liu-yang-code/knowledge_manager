"""Automation scheduling, manual/cron execution, and failure auto-pause service."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.automation import repository as repo
from knowledge_manager.automation.models import (
    Automation,
    AutomationNotification,
    AutomationRun,
    AutomationSchedule,
)
from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import BusinessValidationError, ErrorCode, ResourceNotFoundError, RevisionMismatchError
from knowledge_manager.iam import Principal, load_execution_principal
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
)
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.outbox import enqueue_outbox
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def compute_next_run_at(
    schedule: Mapping[str, Any],
    *,
    now_utc: datetime,
    min_interval_minutes: int = 5,
    require_future_once: bool = False,
) -> datetime | None:
    """Compute next UTC run timestamp for once or Asia/Shanghai cron schedules."""
    sched_type = str(schedule.get("type") or "")
    current_utc = ensure_utc(now_utc)
    if sched_type == "once":
        raw_run_at = schedule.get("run_at")
        if isinstance(raw_run_at, datetime):
            dt = ensure_utc(raw_run_at)
        elif isinstance(raw_run_at, str) and raw_run_at.strip():
            try:
                dt = ensure_utc(datetime.fromisoformat(raw_run_at.replace("Z", "+00:00")))
            except ValueError as exc:
                raise BusinessValidationError("Invalid run_at timestamp") from exc
        else:
            raise BusinessValidationError("run_at is required for once schedule")
        if require_future_once and dt <= current_utc:
            raise BusinessValidationError("run_at must be in the future")
        return dt

    if sched_type == "cron":
        expr = str(schedule.get("expression") or "").strip()
        tz_name = str(schedule.get("timezone") or "")
        if tz_name != "Asia/Shanghai":
            raise BusinessValidationError("Cron timezone must be Asia/Shanghai")
        if not expr:
            raise BusinessValidationError("Cron expression is required")
        try:
            from croniter import croniter

            now_local = current_utc.astimezone(SHANGHAI_TZ)
            it = croniter(expr, now_local)
            first: datetime = it.get_next(datetime)
            second: datetime = it.get_next(datetime)
        except Exception as exc:
            raise BusinessValidationError(f"Invalid cron expression: {expr}") from exc
        interval_sec = (second - first).total_seconds()
        if interval_sec < min_interval_minutes * 60:
            raise BusinessValidationError(
                f"Cron schedule interval must be at least {min_interval_minutes} minutes"
            )
        return first.astimezone(UTC)

    raise BusinessValidationError(f"Unsupported schedule type: {sched_type}")


def _normalize_task_payload(task: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    task_type = str(task.get("type") or "")
    if task_type not in {"chat", "agent"}:
        raise BusinessValidationError("Automation task type must be 'chat' or 'agent'")
    payload = dict(task)
    if "model_id" in payload and payload["model_id"] is None:
        payload.pop("model_id", None)
    elif "model_id" in payload:
        payload["model_id"] = str(payload["model_id"])
    if "scope" in payload and isinstance(payload["scope"], Mapping):
        scope_d = dict(payload["scope"])
        if "knowledge_base_ids" in scope_d and scope_d["knowledge_base_ids"] is not None:
            scope_d["knowledge_base_ids"] = [str(k) for k in scope_d["knowledge_base_ids"]]
        payload["scope"] = scope_d
    return task_type, payload


def _normalize_schedule_payload(schedule: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    sched_type = str(schedule.get("type") or "")
    payload = dict(schedule)
    if sched_type == "once" and isinstance(payload.get("run_at"), datetime):
        payload["run_at"] = ensure_utc(payload["run_at"]).isoformat().replace("+00:00", "Z")
    return sched_type, payload


def _serialize_automation(auto: Automation, sched: AutomationSchedule | None) -> dict[str, Any]:
    next_run = ensure_utc(sched.next_run_at) if (sched is not None and sched.next_run_at is not None) else None
    return {
        "id": str(auto.id),
        "creator_id": str(auto.creator_id),
        "name": auto.name,
        "schedule": dict(auto.schedule_payload),
        "task": dict(auto.task_payload),
        "state": auto.state,
        "next_run_at": next_run,
        "version": auto.version,
    }


def _serialize_automation_run(run: AutomationRun) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(run.id),
        "automation_id": str(run.automation_id),
        "status": run.status,
        "scheduled_at": ensure_utc(run.scheduled_at) if run.scheduled_at is not None else None,
        "created_at": ensure_utc(run.created_at),
        "version": run.version,
    }
    if run.result is not None:
        payload["result"] = run.result
    if run.error_code is not None:
        payload["error_code"] = run.error_code
    if run.qa_id is not None:
        payload["qa_id"] = str(run.qa_id)
    if run.agent_run_id is not None:
        payload["agent_run_id"] = str(run.agent_run_id)
    return payload


def _add_notification(
    session: Session,
    *,
    automation: Automation,
    run_id: UUID | None,
    event_type: str,
    message: str,
    now: datetime,
) -> None:
    session.add(
        AutomationNotification(
            id=uuid4(),
            automation_id=automation.id,
            automation_run_id=run_id,
            recipient_id=automation.creator_id,
            channel="in_app",
            event_type=event_type[:64],
            message=message[:1000],
            created_at=now,
        )
    )


def create_automation(
    session: Session,
    *,
    settings: RuntimeConfig,
    principal: Principal,
    name: str,
    schedule: Mapping[str, Any],
    task: Mapping[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    sched_type, sched_payload = _normalize_schedule_payload(schedule)
    next_run = compute_next_run_at(
        sched_payload,
        now_utc=current,
        min_interval_minutes=settings.automation.min_interval_minutes,
        require_future_once=True,
    )
    task_type, task_payload = _normalize_task_payload(task)
    auto = Automation(
        id=uuid4(),
        creator_id=principal.user_id,
        name=name.strip(),
        schedule_type=sched_type,
        schedule_payload=sched_payload,
        task_type=task_type,
        task_payload=task_payload,
        state="enabled",
        consecutive_failures=0,
        version=1,
        created_at=current,
        updated_at=current,
        deleted_at=None,
    )
    session.add(auto)
    session.flush()
    sched = AutomationSchedule(
        id=uuid4(),
        automation_id=auto.id,
        next_run_at=next_run,
        last_scheduled_at=None,
        updated_at=current,
    )
    session.add(sched)
    session.flush()
    return _serialize_automation(auto, sched)


def get_automation(session: Session, automation_id: UUID) -> dict[str, Any]:
    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    sched = repo.get_schedule_by_automation_id(session, automation_id)
    return _serialize_automation(auto, sched)


def list_automations(
    session: Session,
    *,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "automations"})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        raw_ts, raw_id = decode_cursor(cursor, fhash, 2)
        c_ts = datetime.fromisoformat(raw_ts)
        c_id = UUID(raw_id)
    rows = repo.list_automations_rows(session, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    scheds = repo.list_schedules_map(session, [r.id for r in page.items])
    return PageResult(
        items=[_serialize_automation(r, scheds.get(r.id)) for r in page.items],
        next_cursor=page.next_cursor,
    )


def update_automation(
    session: Session,
    *,
    settings: RuntimeConfig,
    automation_id: UUID,
    expected_version: int,
    name: str | None = None,
    schedule: Mapping[str, Any] | None = None,
    task: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    if auto.version != expected_version:
        raise RevisionMismatchError("Automation version mismatch")
    sched = repo.get_schedule_by_automation_id(session, automation_id)
    if name is not None:
        auto.name = name.strip()
    if schedule is not None:
        sched_type, sched_payload = _normalize_schedule_payload(schedule)
        next_run = compute_next_run_at(
            sched_payload,
            now_utc=current,
            min_interval_minutes=settings.automation.min_interval_minutes,
        )
        auto.schedule_type = sched_type
        auto.schedule_payload = sched_payload
        if sched is None:
            sched = AutomationSchedule(id=uuid4(), automation_id=auto.id, next_run_at=next_run, last_scheduled_at=None, updated_at=current)
            session.add(sched)
        else:
            sched.next_run_at = next_run if auto.state == "enabled" else None
            sched.updated_at = current
    if task is not None:
        task_type, task_payload = _normalize_task_payload(task)
        auto.task_type = task_type
        auto.task_payload = task_payload
    auto.version += 1
    auto.updated_at = current
    session.flush()
    return _serialize_automation(auto, sched)


def delete_automation(
    session: Session,
    *,
    automation_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    if auto.version != expected_version:
        raise RevisionMismatchError("Automation version mismatch")
    auto.deleted_at = current
    auto.state = "paused"
    auto.version += 1
    auto.updated_at = current
    sched = repo.get_schedule_by_automation_id(session, automation_id)
    if sched is not None:
        sched.next_run_at = None
        sched.updated_at = current
    session.flush()


def pause_automation(
    session: Session,
    *,
    automation_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    if auto.version != expected_version:
        raise RevisionMismatchError("Automation version mismatch")
    sched = repo.get_schedule_by_automation_id(session, automation_id)
    auto.state = "paused"
    auto.version += 1
    auto.updated_at = current
    if sched is not None:
        sched.next_run_at = None
        sched.updated_at = current
    session.flush()
    return _serialize_automation(auto, sched)


def resume_automation(
    session: Session,
    *,
    settings: RuntimeConfig,
    automation_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    if auto.version != expected_version:
        raise RevisionMismatchError("Automation version mismatch")
    next_run = compute_next_run_at(
        auto.schedule_payload,
        now_utc=current,
        min_interval_minutes=settings.automation.min_interval_minutes,
    )
    auto.state = "enabled"
    auto.consecutive_failures = 0
    auto.version += 1
    auto.updated_at = current
    sched = repo.get_schedule_by_automation_id(session, automation_id)
    if sched is None:
        sched = AutomationSchedule(id=uuid4(), automation_id=auto.id, next_run_at=next_run, last_scheduled_at=None, updated_at=current)
        session.add(sched)
    else:
        sched.next_run_at = next_run
        sched.updated_at = current
    session.flush()
    return _serialize_automation(auto, sched)


def run_automation_now(
    session: Session,
    *,
    principal: Principal,
    automation_id: UUID,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    current = now or datetime.now(UTC)
    target_key = str(automation_id)
    fp = compute_request_fingerprint({"automation_id": target_key})
    outcome = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="runAutomationNow",
        target_key=target_key,
        request_key=idempotency_key,
        request_fingerprint=fp,
        now=current,
    )
    if outcome.replayed and outcome.result is not None:
        rid = outcome.result.get("run_id")
        if rid:
            existing = repo.get_automation_run_by_id(session, automation_id=automation_id, run_id=UUID(str(rid)))
            if existing is not None:
                return _serialize_automation_run(existing), True

    auto = repo.get_automation_by_id(session, automation_id)
    if auto is None:
        raise ResourceNotFoundError("Automation not found")
    run = AutomationRun(
        id=uuid4(),
        automation_id=auto.id,
        status="queued",
        scheduled_at=None,
        qa_id=None,
        agent_run_id=None,
        result=None,
        error_code=None,
        version=1,
        created_at=current,
        updated_at=current,
        finished_at=None,
    )
    session.add(run)
    session.flush()
    enqueue_outbox(
        session,
        topic="automation.execute",
        subject_id=run.id,
        operation_key=f"automation-run:{run.id}",
        request_id=request_id,
        payload_ids={"automation_run_id": str(run.id)},
        now=current,
    )
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="runAutomationNow",
        target_key=target_key,
        request_key=idempotency_key,
        http_status=202,
        result_reference={"run_id": str(run.id)},
        now=current,
    )
    return _serialize_automation_run(run), False


def list_automation_runs(
    session: Session,
    *,
    automation_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    if repo.get_automation_by_id(session, automation_id) is None:
        raise ResourceNotFoundError("Automation not found")
    fhash = compute_filter_hash({"automation_id": str(automation_id)})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        raw_ts, raw_id = decode_cursor(cursor, fhash, 2)
        c_ts = datetime.fromisoformat(raw_ts)
        c_id = UUID(raw_id)
    rows = repo.list_automation_runs_rows(
        session,
        automation_id=automation_id,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    return PageResult(items=[_serialize_automation_run(r) for r in page.items], next_cursor=page.next_cursor)


def get_automation_run(session: Session, *, automation_id: UUID, run_id: UUID) -> dict[str, Any]:
    row = repo.get_automation_run_by_id(session, automation_id=automation_id, run_id=run_id)
    if row is None:
        raise ResourceNotFoundError("Automation run not found")
    return _serialize_automation_run(row)


def scan_due_automations(
    session: Session,
    *,
    settings: RuntimeConfig,
    now: datetime | None = None,
) -> int:
    current = now or datetime.now(UTC)
    due_schedules = repo.list_due_schedules(session, now=current, limit=100)
    enqueued = 0
    for sched in due_schedules:
        auto = repo.get_automation_by_id(session, sched.automation_id)
        if auto is None or auto.state != "enabled":
            sched.next_run_at = None
            sched.updated_at = current
            continue
        scheduled_at = ensure_utc(sched.next_run_at) if sched.next_run_at else current
        next_after = (
            None
            if auto.schedule_type == "once"
            else compute_next_run_at(
                auto.schedule_payload,
                now_utc=current + timedelta(seconds=1),
                min_interval_minutes=settings.automation.min_interval_minutes,
            )
        )
        sched.last_scheduled_at = scheduled_at
        sched.next_run_at = next_after
        sched.updated_at = current
        if auto.schedule_type == "once":
            auto.state = "completed"
            auto.version += 1
            auto.updated_at = current

        if settings.automation.overlap_policy == "skip" and repo.has_active_automation_run(session, auto.id):
            _add_notification(
                session,
                automation=auto,
                run_id=None,
                event_type="skipped_overlap",
                message="上次运行尚未结束，已按跳过重叠策略忽略本次调度。",
                now=current,
            )
            continue

        run = AutomationRun(
            id=uuid4(),
            automation_id=auto.id,
            status="queued",
            scheduled_at=scheduled_at,
            qa_id=None,
            agent_run_id=None,
            result=None,
            error_code=None,
            version=1,
            created_at=current,
            updated_at=current,
            finished_at=None,
        )
        session.add(run)
        session.flush()
        enqueue_outbox(
            session,
            topic="automation.execute",
            subject_id=run.id,
            operation_key=f"automation-sched:{auto.id}:{scheduled_at.isoformat()}",
            payload_ids={"automation_run_id": str(run.id)},
            now=current,
        )
        enqueued += 1
    session.flush()
    return enqueued


def sync_automation_run_from_target(
    session: Session,
    *,
    automation_run_id: UUID | None = None,
    agent_run_id: UUID | None = None,
    status: str,
    result: str | None = None,
    error_code: str | None = None,
    qa_id: UUID | None = None,
    failures_before_autopause: int = 3,
    now: datetime | None = None,
) -> AutomationRun | None:
    current = now or datetime.now(UTC)
    run: AutomationRun | None = None
    if automation_run_id is not None:
        run = session.get(AutomationRun, automation_run_id)
    elif agent_run_id is not None:
        run = repo.get_automation_run_by_agent_run_id(session, agent_run_id)
    if run is None:
        return None
    if run.status in {"completed", "failed", "cancelled"}:
        return run

    run.status = status
    if qa_id is not None:
        run.qa_id = qa_id
    if agent_run_id is not None:
        run.agent_run_id = agent_run_id
    if result is not None:
        run.result = result
    if error_code is not None:
        run.error_code = error_code[:64]
    run.version += 1
    run.updated_at = current

    auto = repo.get_automation_by_id(session, run.automation_id)
    if status == "completed":
        run.finished_at = current
        if auto is not None:
            auto.consecutive_failures = 0
            auto.updated_at = current
            _add_notification(
                session,
                automation=auto,
                run_id=run.id,
                event_type="run_completed",
                message=f"自动化任务“{auto.name}”执行完成。",
                now=current,
            )
    elif status in {"failed", "cancelled"}:
        run.finished_at = current
        if auto is not None:
            auto.consecutive_failures += 1
            auto.updated_at = current
            _add_notification(
                session,
                automation=auto,
                run_id=run.id,
                event_type="run_failed",
                message=f"自动化任务“{auto.name}”执行失败（{error_code or status}）。",
                now=current,
            )
            if auto.consecutive_failures >= failures_before_autopause and auto.state == "enabled":
                auto.state = "paused"
                auto.version += 1
                sched = repo.get_schedule_by_automation_id(session, auto.id)
                if sched is not None:
                    sched.next_run_at = None
                    sched.updated_at = current
                _add_notification(
                    session,
                    automation=auto,
                    run_id=run.id,
                    event_type="auto_paused",
                    message=f"连续失败达到 {failures_before_autopause} 次，自动化任务已自动暂停。",
                    now=current,
                )
    elif status == "waiting_approval" and auto is not None:
        _add_notification(
            session,
            automation=auto,
            run_id=run.id,
            event_type="waiting_approval",
            message=f"自动化任务“{auto.name}”正在等待人工审批。",
            now=current,
        )
    session.flush()
    return run


def execute_automation_run(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    automation_run_id: UUID,
) -> dict[str, Any]:
    with session_factory() as session:
        run = session.get(AutomationRun, automation_run_id)
        if run is None:
            raise ResourceNotFoundError("Automation run not found")
        if run.status in {"completed", "failed", "cancelled"}:
            return _serialize_automation_run(run)
        auto = repo.get_automation_by_id(session, run.automation_id)
        if auto is None:
            run.status = "failed"
            run.error_code = ErrorCode.RESOURCE_NOT_FOUND.value
            run.finished_at = datetime.now(UTC)
            run.updated_at = run.finished_at
            run.version += 1
            session.commit()
            return _serialize_automation_run(run)
        try:
            principal = load_execution_principal(session, auto.creator_id)
        except Exception:
            sync_automation_run_from_target(
                session,
                automation_run_id=run.id,
                status="failed",
                error_code=ErrorCode.FORBIDDEN.value,
                failures_before_autopause=container.settings.automation.failures_before_autopause,
            )
            session.commit()
            return _serialize_automation_run(run)
        run.status = "running"
        run.version += 1
        run.updated_at = datetime.now(UTC)
        task_type = auto.task_type
        task_payload = dict(auto.task_payload)
        session.commit()

    scope_raw = task_payload.get("scope") or {"mode": "all_readable"}
    scope_mode = str(scope_raw.get("mode") or "all_readable")
    selected_kbs = [UUID(str(k)) for k in (scope_raw.get("knowledge_base_ids") or [])]
    model_id = UUID(str(task_payload["model_id"])) if task_payload.get("model_id") else None

    if task_type == "chat":
        from knowledge_manager.chat.service import run_sync_qa

        try:
            qa_out = run_sync_qa(
                session_factory,
                container,
                principal=principal,
                question=str(task_payload.get("question") or ""),
                scope_mode=scope_mode,  # type: ignore[arg-type]
                selected_kb_ids=selected_kbs,
                model_id=model_id,
                idempotency_key=f"auto-{automation_run_id}",
            )
            status = "completed" if qa_out.get("status") == "completed" else "failed"
            answer_obj = qa_out.get("answer") or {}
            result_text = str(answer_obj.get("content") or "") if isinstance(answer_obj, dict) else ""
            err_code = qa_out.get("error_code")
            with session_factory() as session:
                updated = sync_automation_run_from_target(
                    session,
                    automation_run_id=automation_run_id,
                    qa_id=UUID(str(qa_out["id"])),
                    status=status,
                    result=result_text,
                    error_code=str(err_code) if err_code else None,
                    failures_before_autopause=container.settings.automation.failures_before_autopause,
                )
                session.commit()
                return _serialize_automation_run(updated)  # type: ignore[arg-type]
        except Exception as exc:
            err_code = getattr(getattr(exc, "code", None), "value", None) or ErrorCode.INTERNAL_ERROR.value
            with session_factory() as session:
                updated = sync_automation_run_from_target(
                    session,
                    automation_run_id=automation_run_id,
                    status="failed",
                    error_code=str(err_code),
                    failures_before_autopause=container.settings.automation.failures_before_autopause,
                )
                session.commit()
                return _serialize_automation_run(updated)  # type: ignore[arg-type]

    from knowledge_manager.agent.service import create_agent_run

    with session_factory() as session:
        agent_out, _ = create_agent_run(
            session,
            settings=container.settings,
            principal=principal,
            prompt=str(task_payload.get("prompt") or ""),
            scope_mode=scope_mode,  # type: ignore[arg-type]
            selected_kb_ids=selected_kbs,
            model_id=model_id,
            idempotency_key=f"auto-{automation_run_id}",
        )
        run = session.get(AutomationRun, automation_run_id)
        if run is not None:
            run.agent_run_id = UUID(str(agent_out["id"]))
            run.version += 1
            run.updated_at = datetime.now(UTC)
            session.commit()
            return _serialize_automation_run(run)
        raise ResourceNotFoundError("Automation run not found")
