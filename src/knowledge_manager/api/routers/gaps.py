"""Knowledge gaps and remediation tasks router."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.analytics import record_operation_audit
from knowledge_manager.api.deps import (
    get_db_session,
    get_request_id,
    require_idempotency_key,
    require_permission_dep,
)
from knowledge_manager.api.responses import to_json_response
from knowledge_manager.api.schemas import (
    KnowledgeGapPageSchema,
    KnowledgeGapSchema,
    KnowledgeTaskPageSchema,
    KnowledgeTaskSchema,
    KnowledgeTaskUpdateSchema,
)
from knowledge_manager.gaps import (
    create_knowledge_task,
    get_knowledge_gap,
    list_knowledge_gaps,
    list_knowledge_tasks,
    update_knowledge_task,
)
from knowledge_manager.iam import Principal

router = APIRouter(prefix="/api/v1", tags=["Gaps"])

_GAPS_MANAGE = require_permission_dep("gaps.manage")


def _to_gap_schema(item: dict[str, Any]) -> KnowledgeGapSchema:
    return KnowledgeGapSchema(
        id=item["id"],
        question=item["question"],
        department_id=item["department_id"],
        frequency=int(item["frequency"]),
        max_rerank_score=item["max_rerank_score"],
        category_suggestion=item["category_suggestion"],
        first_at=item["first_at"],
        last_at=item["last_at"],
    )


def _to_task_schema(item: dict[str, Any]) -> KnowledgeTaskSchema:
    return KnowledgeTaskSchema(
        id=item["id"],
        gap_id=item["gap_id"],
        status=item["status"],
        document_ids=list(item["document_ids"]),
        version=int(item["version"]),
    )


@router.get("/knowledge-gaps", operation_id="listKnowledgeGaps", response_model=KnowledgeGapPageSchema)
def list_knowledge_gaps_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_GAPS_MANAGE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_knowledge_gaps(session, cursor=cursor, limit=limit)
    return to_json_response(
        KnowledgeGapPageSchema(
            items=[_to_gap_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.get("/knowledge-gaps/{gap_id}", operation_id="getKnowledgeGap", response_model=KnowledgeGapSchema)
def get_knowledge_gap_endpoint(
    gap_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_GAPS_MANAGE)],
) -> JSONResponse:
    item = get_knowledge_gap(session, gap_id=gap_id)
    return to_json_response(_to_gap_schema(item))


@router.post(
    "/knowledge-gaps/{gap_id}/tasks",
    operation_id="createKnowledgeTask",
    response_model=KnowledgeTaskSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_knowledge_task_endpoint(
    gap_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_GAPS_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    created = create_knowledge_task(
        session,
        actor_id=principal.user_id,
        gap_id=gap_id,
        idempotency_key=idempotency_key,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="knowledge_task.create",
        outcome="success",
        resource_type="knowledge_task",
        resource_id=UUID(str(created["id"])),
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_task_schema(created), status_code=status.HTTP_201_CREATED)


@router.get("/knowledge-tasks", operation_id="listKnowledgeTasks", response_model=KnowledgeTaskPageSchema)
def list_knowledge_tasks_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_GAPS_MANAGE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    status_filter: Annotated[
        Literal["open", "in_progress", "completed", "cancelled"] | None,
        Query(alias="status"),
    ] = None,
) -> JSONResponse:
    page = list_knowledge_tasks(session, status=status_filter, cursor=cursor, limit=limit)
    return to_json_response(
        KnowledgeTaskPageSchema(
            items=[_to_task_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.patch("/knowledge-tasks/{task_id}", operation_id="updateKnowledgeTask", response_model=KnowledgeTaskSchema)
def update_knowledge_task_endpoint(
    task_id: UUID,
    payload: KnowledgeTaskUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_GAPS_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_knowledge_task(
        session,
        task_id=task_id,
        expected_version=payload.expected_version,
        status=payload.status,
        document_ids=payload.document_ids,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="knowledge_task.update",
        outcome="success",
        resource_type="knowledge_task",
        resource_id=task_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_task_schema(updated))
