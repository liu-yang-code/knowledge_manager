"""Scheduled and manual automation rules and execution runs router."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.analytics import record_operation_audit
from knowledge_manager.api.deps import (
    get_container,
    get_db_session,
    get_request_id,
    require_idempotency_key,
    require_permission_dep,
)
from knowledge_manager.api.responses import to_json_response
from knowledge_manager.api.schemas import (
    AutomationInputSchema,
    AutomationPageSchema,
    AutomationRunPageSchema,
    AutomationRunSchema,
    AutomationSchema,
    AutomationUpdateSchema,
    VersionChangeSchema,
)
from knowledge_manager.automation import (
    create_automation,
    delete_automation,
    get_automation,
    get_automation_run,
    list_automation_runs,
    list_automations,
    pause_automation,
    resume_automation,
    run_automation_now,
    update_automation,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Automation"])

_AUTO_MANAGE = require_permission_dep("automation.manage")


def _to_automation_schema(item: dict[str, Any]) -> AutomationSchema:
    return AutomationSchema(
        id=item["id"],
        creator_id=item["creator_id"],
        name=item["name"],
        schedule=item["schedule"],
        task=item["task"],
        state=item["state"],
        next_run_at=item["next_run_at"],
        version=int(item["version"]),
    )


def _to_automation_run_schema(item: dict[str, Any]) -> AutomationRunSchema:
    kwargs: dict[str, Any] = {
        "id": item["id"],
        "automation_id": item["automation_id"],
        "status": item["status"],
        "scheduled_at": item["scheduled_at"],
        "created_at": item["created_at"],
        "version": int(item["version"]),
    }
    if item.get("qa_id") is not None:
        kwargs["qa_id"] = item["qa_id"]
    if item.get("agent_run_id") is not None:
        kwargs["agent_run_id"] = item["agent_run_id"]
    if item.get("result") is not None:
        kwargs["result"] = item["result"]
    if item.get("error_code") is not None:
        kwargs["error_code"] = item["error_code"]
    return AutomationRunSchema(**kwargs)


@router.get("/automations", operation_id="listAutomations", response_model=AutomationPageSchema)
def list_automations_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_automations(session, cursor=cursor, limit=limit)
    return to_json_response(
        AutomationPageSchema(
            items=[_to_automation_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/automations",
    operation_id="createAutomation",
    response_model=AutomationSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_automation_endpoint(
    payload: AutomationInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    created = create_automation(
        session,
        settings=container.settings,
        principal=principal,
        name=payload.name,
        schedule=payload.schedule.model_dump(mode="json", exclude_none=True),
        task=payload.task.model_dump(mode="json", exclude_none=True),
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="automation.create",
        outcome="success",
        resource_type="automation",
        resource_id=UUID(str(created["id"])),
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_automation_schema(created), status_code=status.HTTP_201_CREATED)


@router.get("/automations/{automation_id}", operation_id="getAutomation", response_model=AutomationSchema)
def get_automation_endpoint(
    automation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
) -> JSONResponse:
    item = get_automation(session, automation_id)
    return to_json_response(_to_automation_schema(item))


@router.patch("/automations/{automation_id}", operation_id="updateAutomation", response_model=AutomationSchema)
def update_automation_endpoint(
    automation_id: UUID,
    payload: AutomationUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_automation(
        session,
        settings=container.settings,
        automation_id=automation_id,
        expected_version=payload.expected_version,
        name=payload.name,
        schedule=payload.schedule.model_dump(mode="json", exclude_none=True) if payload.schedule is not None else None,
        task=payload.task.model_dump(mode="json", exclude_none=True) if payload.task is not None else None,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="automation.update",
        outcome="success",
        resource_type="automation",
        resource_id=automation_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_automation_schema(updated))


@router.delete(
    "/automations/{automation_id}",
    operation_id="deleteAutomation",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_automation_endpoint(
    automation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
    expected_version: int = Query(ge=1),
) -> Response:
    delete_automation(session, automation_id=automation_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="automation.delete",
        outcome="success",
        resource_type="automation",
        resource_id=automation_id,
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/automations/{automation_id}/pause", operation_id="pauseAutomation", response_model=AutomationSchema)
def pause_automation_endpoint(
    automation_id: UUID,
    payload: VersionChangeSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = pause_automation(
        session,
        automation_id=automation_id,
        expected_version=payload.expected_version,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="automation.pause",
        outcome="success",
        resource_type="automation",
        resource_id=automation_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_automation_schema(updated))


@router.post("/automations/{automation_id}/resume", operation_id="resumeAutomation", response_model=AutomationSchema)
def resume_automation_endpoint(
    automation_id: UUID,
    payload: VersionChangeSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = resume_automation(
        session,
        settings=container.settings,
        automation_id=automation_id,
        expected_version=payload.expected_version,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="automation.resume",
        outcome="success",
        resource_type="automation",
        resource_id=automation_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_automation_schema(updated))


@router.post(
    "/automations/{automation_id}/runs",
    operation_id="runAutomationNow",
    response_model=AutomationRunSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def run_automation_now_endpoint(
    automation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    run, replayed = run_automation_now(
        session,
        principal=principal,
        automation_id=automation_id,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    if not replayed:
        record_operation_audit(
            session,
            actor_id=principal.user_id,
            action="automation.run_now",
            outcome="success",
            resource_type="automation_run",
            resource_id=UUID(str(run["id"])),
            request_id=request_id,
        )
    session.commit()
    return to_json_response(_to_automation_run_schema(run), status_code=status.HTTP_202_ACCEPTED)


@router.get(
    "/automations/{automation_id}/runs",
    operation_id="listAutomationRuns",
    response_model=AutomationRunPageSchema,
)
def list_automation_runs_endpoint(
    automation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_automation_runs(session, automation_id=automation_id, cursor=cursor, limit=limit)
    return to_json_response(
        AutomationRunPageSchema(
            items=[_to_automation_run_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.get(
    "/automations/{automation_id}/runs/{run_id}",
    operation_id="getAutomationRun",
    response_model=AutomationRunSchema,
)
def get_automation_run_endpoint(
    automation_id: UUID,
    run_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUTO_MANAGE)],
) -> JSONResponse:
    item = get_automation_run(session, automation_id=automation_id, run_id=run_id)
    return to_json_response(_to_automation_run_schema(item))
