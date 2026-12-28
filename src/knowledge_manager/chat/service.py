"""Conversation CRUD, RAG/FAQ streaming QA, citation re-verification, and sync QA."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.chat import repository as repo
from knowledge_manager.chat.models import Conversation, Message, MessageCitation, QaRun
from knowledge_manager.chat.prompt import (
    HistoryMessage,
    build_rag_messages,
    parse_suggested_questions,
    select_recent_history,
    strip_suggested_questions_block,
)
from knowledge_manager.errors import (
    RESTRICTED_NOTICE_MESSAGE,
    BusinessValidationError,
    ErrorCode,
    ResourceNotFoundError,
    RevisionMismatchError,
    StreamInProgressError,
    UploadLimitExceededError,
)
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
    fail_idempotency_key,
)
from knowledge_manager.iam import Principal
from knowledge_manager.infrastructure.llm import ChatModelFactory, ModelSpec
from knowledge_manager.knowledge import CitationCandidate, verify_citations_access
from knowledge_manager.knowledge.models import Document
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows
from knowledge_manager.retrieval import search_evidence

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ConversationDetail:
    id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "title": self.title,
            "created_at": ensure_utc(self.created_at),
            "updated_at": ensure_utc(self.updated_at),
            "version": self.version,
        }


@dataclass(frozen=True, slots=True)
class QaStatusDetail:
    id: UUID
    conversation_id: UUID
    status: str
    answer_mode: str | None
    answer: dict[str, Any] | None
    usage: dict[str, int | None] | None
    restricted_notice: str | None
    error_code: str | None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": str(self.id),
            "conversation_id": str(self.conversation_id),
            "status": self.status,
            "answer": self.answer,
        }
        if self.answer_mode is not None:
            payload["answer_mode"] = self.answer_mode
        if self.usage is not None:
            payload["usage"] = self.usage
        if self.restricted_notice is not None:
            payload["restricted_notice"] = self.restricted_notice
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        return payload


@dataclass(frozen=True, slots=True)
class PreparedChatTurn:
    qa_id: UUID
    conversation_id: UUID
    owner_id: UUID
    principal: Principal
    question: str
    scope_mode: Literal["all_readable", "selection"]
    selected_kb_ids: tuple[UUID, ...]
    model_id: UUID | None
    model_spec: ModelSpec
    idempotency_key: str
    image_context: str | None
    vision_usage: tuple[int | None, int | None]
    replay: bool = False
    is_image_turn: bool = False


def _compact_locator(
    *,
    page: int | None = None,
    section: str | None = None,
    start_offset: int | None = None,
    end_offset: int | None = None,
) -> dict[str, Any]:
    loc: dict[str, Any] = {}
    if page is not None and page >= 1:
        loc["page"] = int(page)
    if section is not None:
        loc["section"] = str(section)
    if start_offset is not None and start_offset >= 0:
        loc["start_offset"] = int(start_offset)
    if end_offset is not None and end_offset >= 0:
        loc["end_offset"] = int(end_offset)
    return loc


def _serialize_citation_payload(
    *,
    document_id: UUID,
    knowledge_base_id: UUID,
    chunk_id: UUID,
    generation: int,
    title: str,
    excerpt: str,
    locator: dict[str, Any],
    asset_id: UUID | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "document_id": str(document_id),
        "knowledge_base_id": str(knowledge_base_id),
        "chunk_id": str(chunk_id),
        "generation": int(generation),
        "title": (title or "Document")[:160],
        "excerpt": excerpt,
        "locator": _compact_locator(
            page=locator.get("page"),
            section=locator.get("section"),
            start_offset=locator.get("start_offset"),
            end_offset=locator.get("end_offset"),
        ),
    }
    if asset_id is not None:
        item["asset_id"] = str(asset_id)
    return item


def _filter_persisted_citations(
    session: Session,
    *,
    rows: Sequence[MessageCitation],
    principal: Principal,
) -> list[dict[str, Any]]:
    if not rows:
        return []
    candidates = [
        CitationCandidate(
            document_id=r.document_id,
            chunk_id=r.chunk_id,
            generation=r.generation,
            excerpt=r.excerpt,
            location={
                "page": r.page,
                "section": r.section,
                "start_offset": r.start_offset,
                "end_offset": r.end_offset,
            },
            asset_id=r.asset_id,
            score=r.score,
        )
        for r in rows
    ]
    verified, _ = verify_citations_access(session, citations=candidates, principal=principal)
    if not verified:
        return []
    allowed_keys = {(c.document_id, c.chunk_id, c.generation) for c in verified}
    out: list[dict[str, Any]] = []
    for r in rows:
        if (r.document_id, r.chunk_id, r.generation) in allowed_keys:
            out.append(
                _serialize_citation_payload(
                    document_id=r.document_id,
                    knowledge_base_id=r.knowledge_base_id,
                    chunk_id=r.chunk_id,
                    generation=r.generation,
                    title=r.title,
                    excerpt=r.excerpt,
                    locator={
                        "page": r.page,
                        "section": r.section,
                        "start_offset": r.start_offset,
                        "end_offset": r.end_offset,
                    },
                    asset_id=r.asset_id,
                )
            )
    return out


def _serialize_message(
    session: Session,
    *,
    msg: Message,
    citations: Sequence[MessageCitation],
    principal: Principal,
) -> dict[str, Any]:
    return {
        "id": str(msg.id),
        "role": msg.role,
        "content": msg.content,
        "model_id": str(msg.model_id) if msg.model_id is not None else None,
        "created_at": ensure_utc(msg.created_at),
        "citations": _filter_persisted_citations(session, rows=citations, principal=principal),
    }


def _to_conv_detail(conv: Conversation) -> ConversationDetail:
    return ConversationDetail(
        id=conv.id,
        title=conv.title,
        created_at=ensure_utc(conv.created_at),
        updated_at=ensure_utc(conv.updated_at),
        version=conv.version,
    )


def create_conversation(
    session: Session,
    *,
    principal: Principal,
    title: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    conv = Conversation(
        id=uuid4(),
        owner_id=principal.user_id,
        title=title.strip()[:160] or "New Conversation",
        version=1,
        created_at=current,
        updated_at=current,
        deleted_at=None,
    )
    session.add(conv)
    session.flush()
    return _to_conv_detail(conv).to_dict()


def list_conversations(
    session: Session,
    *,
    principal: Principal,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "conversations", "owner": str(principal.user_id)})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_conversations_for_owner(
        session,
        owner_id=principal.user_id,
        cursor_updated_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda c: (c.updated_at, c.id), fhash)
    return PageResult(
        items=[_to_conv_detail(c).to_dict() for c in page.items],
        next_cursor=page.next_cursor,
    )


def get_conversation(session: Session, *, principal: Principal, conversation_id: UUID) -> dict[str, Any]:
    conv = repo.get_conversation_for_owner(
        session, conversation_id=conversation_id, owner_id=principal.user_id
    )
    if conv is None:
        raise ResourceNotFoundError("Conversation not found")
    return _to_conv_detail(conv).to_dict()


def update_conversation(
    session: Session,
    *,
    principal: Principal,
    conversation_id: UUID,
    expected_version: int,
    title: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    conv = repo.get_conversation_for_owner(
        session, conversation_id=conversation_id, owner_id=principal.user_id
    )
    if conv is None:
        raise ResourceNotFoundError("Conversation not found")
    if conv.version != expected_version:
        raise RevisionMismatchError("Conversation version mismatch")
    conv.title = title.strip()[:160]
    conv.version += 1
    conv.updated_at = now or datetime.now(UTC)
    session.flush()
    return _to_conv_detail(conv).to_dict()


def delete_conversation(
    session: Session,
    *,
    principal: Principal,
    conversation_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> None:
    conv = repo.get_conversation_for_owner(
        session, conversation_id=conversation_id, owner_id=principal.user_id
    )
    if conv is None:
        raise ResourceNotFoundError("Conversation not found")
    if conv.version != expected_version:
        raise RevisionMismatchError("Conversation version mismatch")
    current = now or datetime.now(UTC)
    conv.deleted_at = current
    conv.version += 1
    conv.updated_at = current
    session.flush()


def list_messages(
    session: Session,
    *,
    principal: Principal,
    conversation_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    conv = repo.get_conversation_for_owner(
        session, conversation_id=conversation_id, owner_id=principal.user_id
    )
    if conv is None:
        raise ResourceNotFoundError("Conversation not found")
    fhash = compute_filter_hash({"resource": "messages", "conv": str(conversation_id)})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_messages_for_conversation(
        session,
        conversation_id=conversation_id,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda m: (m.created_at, m.id), fhash)
    cit_rows = repo.list_citations_for_messages(session, [m.id for m in page.items])
    cit_by_msg: dict[UUID, list[MessageCitation]] = {}
    for c in cit_rows:
        cit_by_msg.setdefault(c.message_id, []).append(c)
    items = [
        _serialize_message(session, msg=m, citations=cit_by_msg.get(m.id, []), principal=principal)
        for m in page.items
    ]
    return PageResult(items=items, next_cursor=page.next_cursor)


def _resolve_chat_model(session: Session, *, model_id: UUID | None, settings: Any) -> ModelSpec:
    try:
        from knowledge_manager.analytics.service import resolve_model_spec

        return resolve_model_spec(session, model_id=model_id, settings=settings, purpose="chat")
    except ImportError:
        return ModelSpec(
            provider="qwen",
            model_name="qwen3.5-plus",
            base_url=settings.env.qwen_api_base_url,
            supports_tools=True,
            supports_streaming=True,
            max_context_tokens=32768,
            max_output_tokens=2048,
        )


def _validate_image_payload(image_bytes: bytes, max_bytes: int) -> str:
    if not image_bytes:
        raise BusinessValidationError("Uploaded image cannot be empty", code=ErrorCode.VALIDATION_ERROR)
    if len(image_bytes) > max_bytes:
        raise UploadLimitExceededError(f"Image exceeds maximum allowed {max_bytes} bytes")
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise BusinessValidationError("Only PNG and JPEG images are supported", code=ErrorCode.VALIDATION_ERROR)


def prepare_chat_turn(
    session: Session,
    container: Any,
    *,
    principal: Principal,
    conversation_id: UUID,
    question: str,
    scope_mode: Literal["all_readable", "selection"],
    selected_kb_ids: Sequence[UUID] = (),
    model_id: UUID | None = None,
    idempotency_key: str,
    image_bytes: bytes | None = None,
    now: datetime | None = None,
) -> PreparedChatTurn:
    """Validate ownership, idempotency, model capability, and optional vision extraction pre-SSE."""
    conv = repo.get_conversation_for_owner(
        session, conversation_id=conversation_id, owner_id=principal.user_id
    )
    if conv is None:
        raise ResourceNotFoundError("Conversation not found")

    if scope_mode == "selection" and not selected_kb_ids:
        raise BusinessValidationError("knowledge_base_ids required when scope.mode=selection")

    op_name = "streamImageAnswer" if image_bytes is not None else "streamAnswer"
    kb_tuple = tuple(dict.fromkeys(selected_kb_ids))
    fingerprint = compute_request_fingerprint(
        {
            "conversation_id": str(conversation_id),
            "question": question,
            "scope_mode": scope_mode,
            "kb_ids": [str(k) for k in kb_tuple],
            "model_id": str(model_id) if model_id else None,
            "has_image": image_bytes is not None,
        }
    )

    spec = _resolve_chat_model(session, model_id=model_id, settings=container.settings)
    container.llm_factory.validate_endpoint_url(spec.base_url)

    claim = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation=op_name,
        target_key=str(conversation_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed:
        existing_run = repo.find_qa_run_by_idempotency(
            session,
            owner_id=principal.user_id,
            conversation_id=conversation_id,
            idempotency_key=idempotency_key,
        )
        qa_ref = UUID(str((claim.result or {}).get("qa_id") or (existing_run.id if existing_run else uuid4())))
        return PreparedChatTurn(
            qa_id=qa_ref,
            conversation_id=conversation_id,
            owner_id=principal.user_id,
            principal=principal,
            question=question,
            scope_mode=scope_mode,
            selected_kb_ids=kb_tuple,
            model_id=model_id,
            model_spec=spec,
            idempotency_key=idempotency_key,
            image_context=None,
            vision_usage=(None, None),
            replay=True,
            is_image_turn=image_bytes is not None,
        )
    if claim.record.status == "in_progress":
        existing_run = repo.find_qa_run_by_idempotency(
            session,
            owner_id=principal.user_id,
            conversation_id=conversation_id,
            idempotency_key=idempotency_key,
        )
        if existing_run is not None:
            raise StreamInProgressError(qa_id=existing_run.id)

    image_context: str | None = None
    vision_usage: tuple[int | None, int | None] = (None, None)
    if image_bytes is not None:
        max_bytes = container.settings.upload.max_file_mb * 1024 * 1024
        ctype = _validate_image_payload(image_bytes, max_bytes)
        vis_res = container.vision.analyze_image(
            image_bytes,
            ctype,
            purpose_prefix="chat_image",
            timeout_seconds=float(container.settings.upload.ocr_request_timeout_seconds),
        )
        parts = []
        if vis_res.ocr_text.strip():
            parts.append(f"[OCR]\n{vis_res.ocr_text.strip()}")
        if vis_res.visual_description.strip():
            parts.append(f"[Visual]\n{vis_res.visual_description.strip()}")
        image_context = "\n\n".join(parts).strip() or None
        vision_usage = vis_res.usage_tokens

    effective_question = question.strip() or (image_context or "请描述并回答这张图片中的相关问题")
    current = now or datetime.now(UTC)
    qa_run = QaRun(
        id=uuid4(),
        conversation_id=conversation_id,
        owner_id=principal.user_id,
        question=effective_question,
        scope_mode=scope_mode,
        scope_kb_ids={"kb_ids": [str(k) for k in kb_tuple]},
        model_id=model_id,
        idempotency_key=idempotency_key,
        status="running",
        answer_mode=None,
        answer_message_id=None,
        has_restricted=False,
        ranking_mode=None,
        max_rerank_score=None,
        input_tokens=vision_usage[0],
        output_tokens=vision_usage[1],
        suggested_questions={"items": []},
        error_code=None,
        created_at=current,
        updated_at=current,
        finished_at=None,
    )
    session.add(qa_run)
    user_msg = Message(
        id=uuid4(),
        conversation_id=conversation_id,
        qa_id=qa_run.id,
        role="user",
        content=effective_question,
        model_id=None,
        created_at=current,
    )
    session.add(user_msg)
    conv.updated_at = current
    session.flush()

    return PreparedChatTurn(
        qa_id=qa_run.id,
        conversation_id=conversation_id,
        owner_id=principal.user_id,
        principal=principal,
        question=effective_question,
        scope_mode=scope_mode,
        selected_kb_ids=kb_tuple,
        model_id=model_id,
        model_spec=spec,
        idempotency_key=idempotency_key,
        image_context=image_context,
        vision_usage=vision_usage,
        replay=False,
        is_image_turn=image_bytes is not None,
    )


def _merge_usage(
    u1: tuple[int | None, int | None],
    u2: tuple[int | None, int | None],
) -> dict[str, int | None]:
    in1, out1 = u1
    in2, out2 = u2
    in_tot = (in1 or 0) + (in2 or 0) if (in1 is not None or in2 is not None) else None
    out_tot = (out1 or 0) + (out2 or 0) if (out1 is not None or out2 is not None) else None
    return {"input_tokens": in_tot, "output_tokens": out_tot}


def _record_loops_best_effort(
    session: Session,
    *,
    qa_run: QaRun,
    principal: Principal,
    settings: Any,
    latency_ms: int,
    answer_mode: str,
    model_provider: str | None,
    ranking_mode: str | None,
    max_rerank_score: float | None,
    has_restricted: bool,
    input_tokens: int | None,
    output_tokens: int | None,
    error_code: str | None = None,
) -> None:
    try:
        from knowledge_manager.analytics.service import record_qa_outcome

        record_qa_outcome(
            session,
            qa_id=qa_run.id,
            user_id=principal.user_id,
            department_id=principal.department_id,
            conversation_id=qa_run.conversation_id,
            question=qa_run.question,
            answer_mode=answer_mode,
            model_provider=model_provider,
            model_id=qa_run.model_id,
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            has_restricted=has_restricted,
            ranking_mode=ranking_mode,
            max_rerank_score=max_rerank_score,
            error_code=error_code,
        )
    except Exception:
        logger.debug("analytics.record_qa_outcome skipped", exc_info=True)

    if answer_mode in {"no_match", "rag"}:
        try:
            from knowledge_manager.gaps.service import record_qa_gap_if_needed

            record_qa_gap_if_needed(
                session,
                settings=settings,
                qa_id=qa_run.id,
                question=qa_run.question,
                answer_mode=answer_mode,
                has_restricted=has_restricted,
                max_rerank_score=max_rerank_score,
            )
        except Exception:
            logger.debug("gaps.record_qa_gap_if_needed skipped", exc_info=True)


def _persist_assistant_answer(
    session: Session,
    *,
    qa_run: QaRun,
    content: str,
    answer_mode: str,
    citations: Sequence[dict[str, Any]],
    has_restricted: bool,
    ranking_mode: str | None,
    max_rerank_score: float | None,
    usage: dict[str, int | None],
    suggested_questions: list[str],
    now: datetime,
) -> UUID:
    msg = Message(
        id=uuid4(),
        conversation_id=qa_run.conversation_id,
        qa_id=qa_run.id,
        role="assistant",
        content=content,
        model_id=qa_run.model_id,
        created_at=now,
    )
    session.add(msg)
    session.flush()
    for idx, cit in enumerate(citations):
        loc = cit.get("locator") or {}
        session.add(
            MessageCitation(
                id=uuid4(),
                message_id=msg.id,
                ordinal=idx,
                document_id=UUID(str(cit["document_id"])),
                knowledge_base_id=UUID(str(cit["knowledge_base_id"])),
                chunk_id=UUID(str(cit["chunk_id"])),
                generation=int(cit["generation"]),
                title=str(cit["title"])[:160],
                excerpt=str(cit["excerpt"]),
                asset_id=UUID(str(cit["asset_id"])) if cit.get("asset_id") else None,
                page=loc.get("page"),
                section=loc.get("section"),
                start_offset=loc.get("start_offset"),
                end_offset=loc.get("end_offset"),
                score=None,
                created_at=now,
            )
        )
    qa_run.status = "completed"
    qa_run.answer_mode = answer_mode
    qa_run.answer_message_id = msg.id
    qa_run.has_restricted = has_restricted
    qa_run.ranking_mode = ranking_mode
    qa_run.max_rerank_score = max_rerank_score
    qa_run.input_tokens = usage.get("input_tokens")
    qa_run.output_tokens = usage.get("output_tokens")
    qa_run.suggested_questions = {"items": suggested_questions}
    qa_run.updated_at = now
    qa_run.finished_at = now
    session.flush()
    return msg.id


def _replay_sse_events(
    session_factory: sessionmaker[Session],
    turn: PreparedChatTurn,
) -> Iterator[dict[str, Any]]:
    seq = 1
    attempt = 1
    yield {
        "event": "start",
        "qa_id": str(turn.qa_id),
        "seq": seq,
        "attempt": attempt,
        "conversation_id": str(turn.conversation_id),
        "reset": False,
    }
    seq += 1

    with session_factory() as session:
        qa_run = repo.get_qa_run_for_owner(session, qa_id=turn.qa_id, owner_id=turn.owner_id)
        if qa_run is None:
            yield {
                "event": "error",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "code": ErrorCode.RESOURCE_NOT_FOUND.value,
                "message": "QA run not found",
                "retryable": False,
            }
            return

        if qa_run.status == "failed":
            yield {
                "event": "error",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "code": qa_run.error_code or ErrorCode.INTERNAL_ERROR.value,
                "message": "QA run failed",
                "retryable": False,
            }
            return

        if qa_run.answer_message_id is not None:
            msg = session.get(Message, qa_run.answer_message_id)
            if msg is not None and msg.content:
                yield {
                    "event": "delta",
                    "qa_id": str(turn.qa_id),
                    "seq": seq,
                    "attempt": attempt,
                    "text": msg.content,
                }
                seq += 1
            cits = _filter_persisted_citations(
                session,
                rows=repo.list_citations_for_messages(session, [qa_run.answer_message_id]),
                principal=turn.principal,
            )
            for cit in cits:
                yield {
                    "event": "citation",
                    "qa_id": str(turn.qa_id),
                    "seq": seq,
                    "attempt": attempt,
                    "source": cit,
                }
                seq += 1

        if qa_run.has_restricted:
            yield {
                "event": "restricted",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "message": RESTRICTED_NOTICE_MESSAGE,
            }
            seq += 1

        done_payload: dict[str, Any] = {
            "event": "done",
            "qa_id": str(turn.qa_id),
            "seq": seq,
            "attempt": attempt,
            "answer_mode": qa_run.answer_mode or "no_match",
            "suggested_questions": list((qa_run.suggested_questions or {}).get("items") or []),
            "usage": {
                "input_tokens": qa_run.input_tokens,
                "output_tokens": qa_run.output_tokens,
            },
        }
        if qa_run.answer_mode in {"faq", "rag"} and qa_run.answer_message_id is not None:
            done_payload["message_id"] = str(qa_run.answer_message_id)
        yield done_payload


def _try_resolve_faq(
    session: Session,
    container: Any,
    turn: PreparedChatTurn,
) -> dict[str, Any] | None:
    try:
        from knowledge_manager.faq.service import resolve_faq

        return resolve_faq(
            session,
            embedding_client=container.embedding,
            redis_client=container.redis,
            settings=container.settings,
            principal=turn.principal,
            question=turn.question,
            scope_mode=turn.scope_mode,
            selected_kb_ids=turn.selected_kb_ids,
        )
    except ImportError:
        return None


def stream_chat_events(
    session_factory: sessionmaker[Session],
    container: Any,
    turn: PreparedChatTurn,
) -> Iterator[dict[str, Any]]:
    """Yield schema-compliant SSE payloads across FAQ fast-path, RAG streaming, and terminal fallback."""
    if turn.replay:
        yield from _replay_sse_events(session_factory, turn)
        return

    started_ns = time.monotonic_ns()
    seq = 1
    attempt = 1
    op_name = "streamImageAnswer" if turn.is_image_turn else "streamAnswer"

    yield {
        "event": "start",
        "qa_id": str(turn.qa_id),
        "seq": seq,
        "attempt": attempt,
        "conversation_id": str(turn.conversation_id),
        "reset": False,
    }
    seq += 1

    # Step 1: FAQ cache/vector match with live source verification
    faq_hit = None
    with session_factory() as session:
        faq_hit = _try_resolve_faq(session, container, turn)
        if faq_hit is not None:
            now = datetime.now(UTC)
            qa_run = session.get(QaRun, turn.qa_id)
            sources = list(faq_hit.get("sources") or [])
            usage = _merge_usage(turn.vision_usage, (None, None))
            msg_id = _persist_assistant_answer(
                session,
                qa_run=qa_run,  # type: ignore[arg-type]
                content=str(faq_hit["answer"]),
                answer_mode="faq",
                citations=sources,
                has_restricted=False,
                ranking_mode=None,
                max_rerank_score=None,
                usage=usage,
                suggested_questions=[],
                now=now,
            )
            complete_idempotency_key(
                session,
                actor_id=turn.owner_id,
                operation=op_name,
                target_key=str(turn.conversation_id),
                request_key=turn.idempotency_key,
                http_status=200,
                result_reference={"qa_id": str(turn.qa_id)},
                now=now,
            )
            latency_ms = int((time.monotonic_ns() - started_ns) / 1_000_000)
            _record_loops_best_effort(
                session,
                qa_run=qa_run,  # type: ignore[arg-type]
                principal=turn.principal,
                settings=container.settings,
                latency_ms=latency_ms,
                answer_mode="faq",
                model_provider="faq_cache",
                ranking_mode=None,
                max_rerank_score=None,
                has_restricted=False,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
            )
            session.commit()

            answer_text = str(faq_hit["answer"])
            if answer_text:
                yield {
                    "event": "delta",
                    "qa_id": str(turn.qa_id),
                    "seq": seq,
                    "attempt": attempt,
                    "text": answer_text,
                }
                seq += 1
            for src in sources:
                yield {
                    "event": "citation",
                    "qa_id": str(turn.qa_id),
                    "seq": seq,
                    "attempt": attempt,
                    "source": src,
                }
                seq += 1
            yield {
                "event": "done",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "answer_mode": "faq",
                "message_id": str(msg_id),
                "suggested_questions": [],
                "usage": usage,
            }
            return

    # Step 2: Hybrid retrieval + history selection
    with session_factory() as session:
        retrieval_out = search_evidence(
            session,
            container.embedding,
            container.rerank,
            settings=container.settings,
            principal=turn.principal,
            query=turn.question,
            scope_mode=turn.scope_mode,
            selected_kb_ids=turn.selected_kb_ids,
            top_k=container.settings.retrieval.rerank_top_k,
            neo4j_client=container.neo4j,
        )
        history_rows = repo.list_recent_messages(
            session,
            conversation_id=turn.conversation_id,
            limit=container.settings.chat.history_max_rounds * 2 + 1,
        )
        history_msgs = [
            HistoryMessage(role=m.role, content=m.content)
            for m in history_rows
            if m.qa_id != turn.qa_id
        ]

    # Step 3: No readable hits -> restricted or no_match terminal branch
    if not retrieval_out.items:
        mode: Literal["restricted", "no_match"] = (
            "restricted" if retrieval_out.has_restricted else "no_match"
        )
        usage = _merge_usage(turn.vision_usage, (None, None))
        with session_factory() as session:
            now = datetime.now(UTC)
            qa_run = session.get(QaRun, turn.qa_id)
            if qa_run is not None:
                qa_run.status = "completed"
                qa_run.answer_mode = mode
                qa_run.has_restricted = retrieval_out.has_restricted
                qa_run.ranking_mode = retrieval_out.ranking_mode
                qa_run.max_rerank_score = retrieval_out.max_rerank_score
                qa_run.input_tokens = usage["input_tokens"]
                qa_run.output_tokens = usage["output_tokens"]
                qa_run.updated_at = now
                qa_run.finished_at = now
            complete_idempotency_key(
                session,
                actor_id=turn.owner_id,
                operation=op_name,
                target_key=str(turn.conversation_id),
                request_key=turn.idempotency_key,
                http_status=200,
                result_reference={"qa_id": str(turn.qa_id)},
                now=now,
            )
            if qa_run is not None:
                latency_ms = int((time.monotonic_ns() - started_ns) / 1_000_000)
                _record_loops_best_effort(
                    session,
                    qa_run=qa_run,
                    principal=turn.principal,
                    settings=container.settings,
                    latency_ms=latency_ms,
                    answer_mode=mode,
                    model_provider=None,
                    ranking_mode=retrieval_out.ranking_mode,
                    max_rerank_score=retrieval_out.max_rerank_score,
                    has_restricted=retrieval_out.has_restricted,
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                )
            session.commit()

        if mode == "restricted":
            yield {
                "event": "restricted",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "message": RESTRICTED_NOTICE_MESSAGE,
            }
            seq += 1

        yield {
            "event": "done",
            "qa_id": str(turn.qa_id),
            "seq": seq,
            "attempt": attempt,
            "answer_mode": mode,
            "suggested_questions": [],
            "usage": usage,
        }
        return

    # Step 4: RAG streaming with 1 automatic same-model retry
    selected_history = select_recent_history(
        history_msgs,
        max_rounds=container.settings.chat.history_max_rounds,
        max_tokens=container.settings.chat.history_max_tokens,
    )
    lc_messages = build_rag_messages(
        question=turn.question,
        image_context=turn.image_context,
        history=selected_history,
        evidence=retrieval_out.items,
    )

    max_attempts = 1 + max(int(container.settings.chat.same_model_retry_count), 0)
    raw_chunks: list[str] = []
    last_message_obj = None
    last_err: Exception | None = None
    succeeded = False

    while attempt <= max_attempts:
        raw_chunks = []
        last_message_obj = None
        if attempt > 1:
            yield {
                "event": "start",
                "qa_id": str(turn.qa_id),
                "seq": seq,
                "attempt": attempt,
                "conversation_id": str(turn.conversation_id),
                "reset": True,
            }
            seq += 1
        try:
            chat_model = container.llm_factory.load_chat_model(
                turn.model_spec,
                request_timeout_seconds=float(container.settings.chat.stream_timeout_seconds),
                streaming=True,
                purpose="chat",
            )
            for chunk in chat_model.stream(lc_messages):
                last_message_obj = chunk
                piece = getattr(chunk, "content", "")
                if isinstance(piece, list):
                    piece = "".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in piece)
                if piece:
                    raw_chunks.append(str(piece))
                    yield {
                        "event": "delta",
                        "qa_id": str(turn.qa_id),
                        "seq": seq,
                        "attempt": attempt,
                        "text": str(piece),
                    }
                    seq += 1
            succeeded = True
            break
        except Exception as exc:
            last_err = exc
            if attempt < max_attempts:
                attempt += 1
                continue
            break

    if not succeeded:
        err_code = getattr(getattr(last_err, "code", None), "value", None) or ErrorCode.UPSTREAM_MODEL_ERROR.value
        with session_factory() as session:
            now = datetime.now(UTC)
            qa_run = session.get(QaRun, turn.qa_id)
            if qa_run is not None:
                qa_run.status = "failed"
                qa_run.error_code = str(err_code)[:64]
                qa_run.updated_at = now
                qa_run.finished_at = now
            fail_idempotency_key(
                session,
                actor_id=turn.owner_id,
                operation=op_name,
                target_key=str(turn.conversation_id),
                request_key=turn.idempotency_key,
                error_code=str(err_code),
                now=now,
            )
            if qa_run is not None:
                latency_ms = int((time.monotonic_ns() - started_ns) / 1_000_000)
                _record_loops_best_effort(
                    session,
                    qa_run=qa_run,
                    principal=turn.principal,
                    settings=container.settings,
                    latency_ms=latency_ms,
                    answer_mode="rag",
                    model_provider=turn.model_spec.provider,
                    ranking_mode=retrieval_out.ranking_mode,
                    max_rerank_score=retrieval_out.max_rerank_score,
                    has_restricted=retrieval_out.has_restricted,
                    input_tokens=turn.vision_usage[0],
                    output_tokens=turn.vision_usage[1],
                    error_code=str(err_code),
                )
            session.commit()
        yield {
            "event": "error",
            "qa_id": str(turn.qa_id),
            "seq": seq,
            "attempt": attempt,
            "code": str(err_code),
            "message": f"Model generation failed: {type(last_err).__name__}" if last_err else "Generation failed",
            "retryable": False,
        }
        return

    full_raw = "".join(raw_chunks)
    suggested = parse_suggested_questions(full_raw)
    clean_answer = strip_suggested_questions_block(full_raw) or full_raw.strip()
    model_usage = ChatModelFactory.extract_usage(last_message_obj)
    usage = _merge_usage(turn.vision_usage, model_usage)
    citations = [
        _serialize_citation_payload(
            document_id=item.document_id,
            knowledge_base_id=item.knowledge_base_id,
            chunk_id=item.chunk_id,
            generation=item.generation,
            title=item.title,
            excerpt=item.excerpt,
            locator=item.location,
            asset_id=item.asset_id,
        )
        for item in retrieval_out.items
    ]

    with session_factory() as session:
        now = datetime.now(UTC)
        qa_run = session.get(QaRun, turn.qa_id)
        msg_id = _persist_assistant_answer(
            session,
            qa_run=qa_run,  # type: ignore[arg-type]
            content=clean_answer,
            answer_mode="rag",
            citations=citations,
            has_restricted=retrieval_out.has_restricted,
            ranking_mode=retrieval_out.ranking_mode,
            max_rerank_score=retrieval_out.max_rerank_score,
            usage=usage,
            suggested_questions=suggested,
            now=now,
        )
        complete_idempotency_key(
            session,
            actor_id=turn.owner_id,
            operation=op_name,
            target_key=str(turn.conversation_id),
            request_key=turn.idempotency_key,
            http_status=200,
            result_reference={"qa_id": str(turn.qa_id)},
            now=now,
        )
        latency_ms = int((time.monotonic_ns() - started_ns) / 1_000_000)
        _record_loops_best_effort(
            session,
            qa_run=qa_run,  # type: ignore[arg-type]
            principal=turn.principal,
            settings=container.settings,
            latency_ms=latency_ms,
            answer_mode="rag",
            model_provider=turn.model_spec.provider,
            ranking_mode=retrieval_out.ranking_mode,
            max_rerank_score=retrieval_out.max_rerank_score,
            has_restricted=retrieval_out.has_restricted,
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
        )
        session.commit()

    for cit in citations:
        yield {
            "event": "citation",
            "qa_id": str(turn.qa_id),
            "seq": seq,
            "attempt": attempt,
            "source": cit,
        }
        seq += 1

    if retrieval_out.has_restricted:
        yield {
            "event": "restricted",
            "qa_id": str(turn.qa_id),
            "seq": seq,
            "attempt": attempt,
            "message": RESTRICTED_NOTICE_MESSAGE,
        }
        seq += 1

    yield {
        "event": "done",
        "qa_id": str(turn.qa_id),
        "seq": seq,
        "attempt": attempt,
        "answer_mode": "rag",
        "message_id": str(msg_id),
        "suggested_questions": suggested,
        "usage": usage,
    }


def get_qa_status(session: Session, *, principal: Principal, qa_id: UUID) -> dict[str, Any]:
    qa_run = repo.get_qa_run_for_owner(session, qa_id=qa_id, owner_id=principal.user_id)
    if qa_run is None:
        raise ResourceNotFoundError("Question run not found")
    answer_dict: dict[str, Any] | None = None
    if qa_run.answer_message_id is not None:
        msg = session.get(Message, qa_run.answer_message_id)
        if msg is not None:
            cits = repo.list_citations_for_messages(session, [msg.id])
            answer_dict = _serialize_message(session, msg=msg, citations=cits, principal=principal)
    usage_dict = (
        {"input_tokens": qa_run.input_tokens, "output_tokens": qa_run.output_tokens}
        if (qa_run.input_tokens is not None or qa_run.output_tokens is not None or qa_run.status == "completed")
        else None
    )
    detail = QaStatusDetail(
        id=qa_run.id,
        conversation_id=qa_run.conversation_id,
        status=qa_run.status,
        answer_mode=qa_run.answer_mode,
        answer=answer_dict,
        usage=usage_dict,
        restricted_notice=RESTRICTED_NOTICE_MESSAGE if qa_run.has_restricted else None,
        error_code=qa_run.error_code,
    )
    return detail.to_dict()


def run_sync_qa(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    principal: Principal,
    question: str,
    scope_mode: Literal["all_readable", "selection"] = "all_readable",
    selected_kb_ids: Sequence[UUID] = (),
    model_id: UUID | None = None,
    conversation_id: UUID | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Execute the full QA pipeline synchronously (used by Automation scheduled runs)."""
    with session_factory() as session:
        conv_id = conversation_id
        if conv_id is None:
            created = create_conversation(
                session,
                principal=principal,
                title=question.strip()[:160] or "Automation QA",
            )
            conv_id = UUID(str(created["id"]))
        turn = prepare_chat_turn(
            session,
            container,
            principal=principal,
            conversation_id=conv_id,
            question=question,
            scope_mode=scope_mode,
            selected_kb_ids=selected_kb_ids,
            model_id=model_id,
            idempotency_key=idempotency_key or f"sync-{uuid4()}",
        )
        session.commit()

    for _ in stream_chat_events(session_factory, container, turn):
        pass

    with session_factory() as session:
        return get_qa_status(session, principal=principal, qa_id=turn.qa_id)
