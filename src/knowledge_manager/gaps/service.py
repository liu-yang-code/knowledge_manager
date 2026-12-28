"""Knowledge gap detection, deduplication, and remediation task lifecycle."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import (
    BusinessValidationError,
    ConflictError,
    ErrorCode,
    ResourceNotFoundError,
    RevisionMismatchError,
)
from knowledge_manager.gaps import repository as repo
from knowledge_manager.gaps.models import GapOccurrence, KnowledgeGap, KnowledgeTask
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
)
from knowledge_manager.infrastructure.text_norm import normalize_question_text
from knowledge_manager.knowledge.models import Document
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows


def should_record_gap(
    *,
    answer_mode: str,
    max_rerank_score: float | None,
    threshold: float,
) -> bool:
    """Strictly record gaps ONLY on no_match or low-rerank RAG; never on restricted or rrf-fallback."""
    if answer_mode == "restricted" or answer_mode == "faq":
        return False
    if answer_mode == "no_match":
        return True
    if max_rerank_score is None:
        return False
    return float(max_rerank_score) < float(threshold)


def _get_gap_threshold(session: Session, settings: RuntimeConfig) -> float:
    try:
        from knowledge_manager.analytics.service import get_runtime_settings

        return float(get_runtime_settings(session, settings=settings)["gap_rerank_threshold"])
    except Exception:
        return float(settings.knowledge_gap.min_rerank_score)


def _serialize_gap(gap: KnowledgeGap) -> dict[str, Any]:
    return {
        "id": str(gap.id),
        "question": gap.question,
        "department_id": str(gap.department_id) if gap.department_id is not None else None,
        "frequency": gap.frequency,
        "max_rerank_score": gap.max_rerank_score,
        "category_suggestion": gap.category_suggestion,
        "first_at": ensure_utc(gap.first_at),
        "last_at": ensure_utc(gap.last_at),
    }


def _serialize_task(task: KnowledgeTask, doc_ids: Sequence[UUID]) -> dict[str, Any]:
    return {
        "id": str(task.id),
        "gap_id": str(task.gap_id),
        "status": task.status,
        "document_ids": [str(d) for d in doc_ids],
        "version": task.version,
    }


def record_qa_gap_if_needed(
    session: Session,
    *,
    settings: RuntimeConfig,
    qa_id: UUID,
    question: str,
    answer_mode: str,
    has_restricted: bool,
    max_rerank_score: float | None,
    department_id: UUID | None = None,
    now: datetime | None = None,
) -> bool:
    """Record/aggregate a knowledge gap idempotently by qa_id when threshold rules match."""
    if has_restricted and answer_mode == "restricted":
        return False
    threshold = _get_gap_threshold(session, settings)
    if not should_record_gap(
        answer_mode=answer_mode,
        max_rerank_score=max_rerank_score,
        threshold=threshold,
    ):
        return False
    if repo.get_occurrence_by_qa(session, qa_id) is not None:
        return False

    norm = normalize_question_text(question)
    if not norm:
        return False

    current = now or datetime.now(UTC)
    gap = repo.find_gap(session, normalized_question=norm, department_id=department_id)
    if gap is None:
        gap = KnowledgeGap(
            id=uuid4(),
            normalized_question=norm,
            question=question.strip(),
            department_id=department_id,
            frequency=1,
            max_rerank_score=max_rerank_score,
            category_suggestion=None,
            first_at=current,
            last_at=current,
        )
        session.add(gap)
        session.flush()
    else:
        gap.frequency += 1
        if max_rerank_score is not None:
            if gap.max_rerank_score is None or max_rerank_score > gap.max_rerank_score:
                gap.max_rerank_score = max_rerank_score
        gap.last_at = current

    session.add(
        GapOccurrence(
            id=uuid4(),
            gap_id=gap.id,
            qa_id=qa_id,
            max_rerank_score=max_rerank_score,
            occurred_at=current,
        )
    )
    session.flush()
    return True


def list_knowledge_gaps(
    session: Session,
    *,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "knowledge_gaps"})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_gaps_rows(session, cursor_last_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda g: (g.last_at, g.id), fhash)
    return PageResult(items=[_serialize_gap(g) for g in page.items], next_cursor=page.next_cursor)


def get_knowledge_gap(session: Session, *, gap_id: UUID) -> dict[str, Any]:
    gap = repo.get_gap_by_id(session, gap_id)
    if gap is None:
        raise ResourceNotFoundError("Knowledge gap not found")
    return _serialize_gap(gap)


def create_knowledge_task(
    session: Session,
    *,
    actor_id: UUID,
    gap_id: UUID,
    idempotency_key: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    gap = repo.get_gap_by_id(session, gap_id)
    if gap is None:
        raise ResourceNotFoundError("Knowledge gap not found")

    fingerprint = compute_request_fingerprint({"gap_id": str(gap_id)})
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="createKnowledgeTask",
        target_key=str(gap_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result is not None:
        task_id = UUID(str(claim.result["task_id"]))
        task = repo.get_task_by_id(session, task_id)
        if task is None:
            raise ResourceNotFoundError("Knowledge task not found")
        doc_map = repo.list_task_document_ids(session, [task.id])
        return _serialize_task(task, doc_map.get(task.id, []))

    if repo.get_active_task_for_gap(session, gap_id) is not None:
        raise ConflictError(
            "An open or in-progress knowledge task already exists for this gap",
            code=ErrorCode.RESOURCE_IN_USE,
        )

    current = now or datetime.now(UTC)
    task = KnowledgeTask(
        id=uuid4(),
        gap_id=gap_id,
        status="open",
        created_by=actor_id,
        version=1,
        created_at=current,
        updated_at=current,
    )
    session.add(task)
    session.flush()
    complete_idempotency_key(
        session,
        actor_id=actor_id,
        operation="createKnowledgeTask",
        target_key=str(gap_id),
        request_key=idempotency_key,
        http_status=201,
        result_reference={"task_id": str(task.id)},
        now=current,
    )
    return _serialize_task(task, [])


def list_knowledge_tasks(
    session: Session,
    *,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "knowledge_tasks", "status": status or "all"})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_tasks_rows(
        session, status=status, cursor_created_at=c_ts, cursor_id=c_id, limit=limit
    )
    page = slice_page_rows(rows, limit, lambda t: (t.created_at, t.id), fhash)
    doc_map = repo.list_task_document_ids(session, [t.id for t in page.items])
    return PageResult(
        items=[_serialize_task(t, doc_map.get(t.id, [])) for t in page.items],
        next_cursor=page.next_cursor,
    )


def update_knowledge_task(
    session: Session,
    *,
    task_id: UUID,
    expected_version: int,
    status: Literal["open", "in_progress", "completed", "cancelled"],
    document_ids: Sequence[UUID] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    task = repo.get_task_by_id(session, task_id)
    if task is None:
        raise ResourceNotFoundError("Knowledge task not found")
    if task.version != expected_version:
        raise RevisionMismatchError("Knowledge task version mismatch")

    current = now or datetime.now(UTC)
    if document_ids is not None:
        unique_docs = list(dict.fromkeys(document_ids))
        if unique_docs:
            found = set(
                session.execute(
                    select(Document.id).where(
                        Document.id.in_(unique_docs),
                        Document.deleted_at.is_(None),
                    )
                ).scalars().all()
            )
            missing = [str(d) for d in unique_docs if d not in found]
            if missing:
                raise BusinessValidationError(
                    f"Referenced documents not found: {', '.join(missing)}",
                    code=ErrorCode.VALIDATION_ERROR,
                )
        repo.replace_task_documents(session, task_id=task.id, document_ids=unique_docs, now=current)

    task.status = status
    task.version += 1
    task.updated_at = current
    session.flush()
    doc_map = repo.list_task_document_ids(session, [task.id])
    return _serialize_task(task, doc_map.get(task.id, []))
