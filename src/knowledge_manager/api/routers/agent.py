"""Agent runs and human-in-the-loop (HITL) approvals router."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.agent import (
    create_agent_run,
    decide_approval,
    get_agent_run,
    list_agent_runs,
    list_approvals,
)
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
    AgentInputSchema,
    AgentRunPageSchema,
    AgentRunSchema,
    ApprovalDecisionSchema,
    ApprovalPageSchema,
    ApprovalSchema,
    ModelUsageSchema,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Agent"])

_AGENT_RUN = require_permission_dep("agent.run")
_AGENT_APPROVE = require_permission_dep("agent.approve")


def _to_agent_run_schema(item: dict[str, Any]) -> AgentRunSchema:
    kwargs: dict[str, Any] = {
        "id": item["id"],
        "status": item["status"],
        "version": int(item["version"]),
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
        "result": item.get("result"),
        "error_code": item.get("error_code"),
        "needs_reconciliation": bool(item["needs_reconciliation"]),
    }
    if item.get("model_id") is not None:
        kwargs["model_id"] = item["model_id"]
    if item.get("usage") is not None:
        kwargs["usage"] = ModelUsageSchema(
            input_tokens=item["usage"].get("input_tokens"),
            output_tokens=item["usage"].get("output_tokens"),
        )
    return AgentRunSchema(**kwargs)


def _to_approval_schema(item: dict[str, Any]) -> ApprovalSchema:
    return ApprovalSchema(
        id=item["id"],
        run_id=item["run_id"],
        operation=item["operation"],
        risk=item["risk"],
        target_summary=item["target_summary"],
        expires_at=item["expires_at"],
        status=item["status"],
        version=int(item["version"]),
    )


@router.get("/agent-runs", operation_id="listAgentRuns", response_model=AgentRunPageSchema)
def list_agent_runs_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AGENT_RUN)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    status_filter: Annotated[
        Literal["queued", "running", "waiting_approval", "completed", "failed", "cancelled"] | None,
        Query(alias="status"),
    ] = None,
) -> JSONResponse:
    page = list_agent_runs(session, principal=principal, status=status_filter, cursor=cursor, limit=limit)
    return to_json_response(
        AgentRunPageSchema(
            items=[_to_agent_run_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/agent-runs",
    operation_id="createAgentRun",
    response_model=AgentRunSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_agent_run_endpoint(
    payload: AgentInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_AGENT_RUN)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    selected_kbs = payload.scope.knowledge_base_ids if payload.scope.mode == "selection" else ()
    run, replayed = create_agent_run(
        session,
        settings=container.settings,
        principal=principal,
        prompt=payload.prompt,
        scope_mode=payload.scope.mode,
        selected_kb_ids=selected_kbs,
        model_id=payload.model_id,
        conversation_id=payload.conversation_id,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    if not replayed:
        record_operation_audit(
            session,
            actor_id=principal.user_id,
            action="agent_run.create",
            outcome="success",
            resource_type="agent_run",
            resource_id=UUID(str(run["id"])),
            request_id=request_id,
        )
    session.commit()
    return to_json_response(_to_agent_run_schema(run), status_code=status.HTTP_202_ACCEPTED)


@router.get("/agent-runs/{run_id}", operation_id="getAgentRun", response_model=AgentRunSchema)
def get_agent_run_endpoint(
    run_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AGENT_RUN)],
) -> JSONResponse:
    run = get_agent_run(session, principal=principal, run_id=run_id)
    return to_json_response(_to_agent_run_schema(run))


@router.get(
    "/agent-runs/{run_id}/approvals",
    operation_id="listApprovals",
    response_model=ApprovalPageSchema,
)
def list_approvals_endpoint(
    run_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AGENT_RUN)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_approvals(session, principal=principal, run_id=run_id, cursor=cursor, limit=limit)
    return to_json_response(
        ApprovalPageSchema(
            items=[_to_approval_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/agent-runs/{run_id}/approvals/{approval_id}/decision",
    operation_id="decideApproval",
    response_model=ApprovalSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def decide_approval_endpoint(
    run_id: UUID,
    approval_id: UUID,
    payload: ApprovalDecisionSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_AGENT_APPROVE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    approval, replayed = decide_approval(
        session,
        principal=principal,
        run_id=run_id,
        approval_id=approval_id,
        decision=payload.decision,
        expected_version=payload.expected_version,
        reason=payload.reason,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    if not replayed:
        record_operation_audit(
            session,
            actor_id=principal.user_id,
            action=f"approval.{payload.decision}",
            outcome="success",
            resource_type="approval",
            resource_id=approval_id,
            request_id=request_id,
        )
    session.commit()
    return to_json_response(_to_approval_schema(approval), status_code=status.HTTP_202_ACCEPTED)
