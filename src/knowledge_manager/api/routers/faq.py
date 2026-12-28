"""FAQ candidates, mining jobs, and published FAQ router."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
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
from knowledge_manager.api.responses import build_citation_kwargs, to_json_response
from knowledge_manager.api.schemas import (
    AcceptedJobSchema,
    CitationSchema,
    FaqCandidatePageSchema,
    FaqCandidateSchema,
    FaqEntryPageSchema,
    FaqEntrySchema,
    FaqReviewSchema,
    FaqUpdateSchema,
    JobStateSchema,
)
from knowledge_manager.faq import (
    get_faq,
    get_faq_mining_job,
    list_faq_candidates,
    list_faqs,
    review_faq_candidate,
    trigger_faq_mining,
    update_faq,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["FAQ"])

_FAQ_REVIEW = require_permission_dep("faq.review")


def _to_candidate_schema(item: dict[str, Any]) -> FaqCandidateSchema:
    return FaqCandidateSchema(
        id=item["id"],
        question=item["question"],
        suggested_answer=item["suggested_answer"],
        frequency=int(item["frequency"]),
        confidence=float(item["confidence"]),
        status=item["status"],
        sources=[CitationSchema(**build_citation_kwargs(c)) for c in item["sources"]],
        version=int(item["version"]),
    )


def _to_faq_entry_schema(item: dict[str, Any]) -> FaqEntrySchema:
    return FaqEntrySchema(
        id=item["id"],
        question=item["question"],
        answer=item["answer"],
        source_document_ids=list(item["source_document_ids"]),
        status=item["status"],
        version=int(item["version"]),
    )


@router.get("/faq-candidates", operation_id="listFaqCandidates", response_model=FaqCandidatePageSchema)
def list_faq_candidates_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    status_filter: Annotated[Literal["pending", "published", "rejected"] | None, Query(alias="status")] = None,
) -> JSONResponse:
    page = list_faq_candidates(session, status=status_filter, cursor=cursor, limit=limit)
    return to_json_response(
        FaqCandidatePageSchema(
            items=[_to_candidate_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/faq-candidates/mine",
    operation_id="mineFaq",
    response_model=AcceptedJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def mine_faq_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    result = trigger_faq_mining(
        session,
        actor_id=principal.user_id,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="faq.mine_trigger",
        outcome="success",
        resource_type="faq_mining_job",
        resource_id=result["job_id"],
        request_id=request_id,
    )
    session.commit()
    return to_json_response(
        AcceptedJobSchema(job_id=result["job_id"], status=result["status"]),
        status_code=status.HTTP_202_ACCEPTED,
    )


@router.get(
    "/faq-candidates/jobs/{job_id}",
    operation_id="getFaqMiningJob",
    response_model=JobStateSchema,
)
def get_faq_mining_job_endpoint(
    job_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
) -> JSONResponse:
    state = get_faq_mining_job(session, job_id=job_id)
    return to_json_response(
        JobStateSchema(
            id=state["id"],
            status=state["status"],
            error_code=state["error_code"],
        )
    )


@router.post(
    "/faq-candidates/{candidate_id}/review",
    operation_id="reviewFaq",
    response_model=FaqCandidateSchema,
)
def review_faq_endpoint(
    candidate_id: UUID,
    payload: FaqReviewSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    reviewed = review_faq_candidate(
        session,
        embedding_client=container.embedding,
        redis_client=container.redis,
        actor_id=principal.user_id,
        candidate_id=candidate_id,
        expected_version=payload.expected_version,
        decision=payload.decision,
        question=payload.question,
        answer=payload.answer,
        source_document_ids=payload.source_document_ids,
        reason=payload.reason,
        idempotency_key=idempotency_key,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action=f"faq.candidate_{payload.decision}",
        outcome="success",
        resource_type="faq_candidate",
        resource_id=candidate_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_candidate_schema(reviewed))


@router.get("/faqs", operation_id="listFaqs", response_model=FaqEntryPageSchema)
def list_faqs_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    q: str | None = Query(default=None, max_length=200),
    status_filter: Annotated[Literal["published", "offline"] | None, Query(alias="status")] = None,
) -> JSONResponse:
    page = list_faqs(session, q=q, status=status_filter, cursor=cursor, limit=limit)
    return to_json_response(
        FaqEntryPageSchema(
            items=[_to_faq_entry_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.get("/faqs/{faq_id}", operation_id="getFaq", response_model=FaqEntrySchema)
def get_faq_endpoint(
    faq_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
) -> JSONResponse:
    entry = get_faq(session, faq_id=faq_id)
    return to_json_response(_to_faq_entry_schema(entry))


@router.patch("/faqs/{faq_id}", operation_id="updateFaq", response_model=FaqEntrySchema)
def update_faq_endpoint(
    faq_id: UUID,
    payload: FaqUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_FAQ_REVIEW)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_faq(
        session,
        embedding_client=container.embedding,
        redis_client=container.redis,
        faq_id=faq_id,
        expected_version=payload.expected_version,
        question=payload.question,
        answer=payload.answer,
        source_document_ids=payload.source_document_ids,
        status=payload.status,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="faq.update",
        outcome="success",
        resource_type="faq",
        resource_id=faq_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_faq_entry_schema(updated))
