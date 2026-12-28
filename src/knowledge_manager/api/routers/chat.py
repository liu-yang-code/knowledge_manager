"""Conversations, messages, SSE chat/image-stream, and QA status router."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from knowledge_manager.api.deps import (
    get_container,
    get_db_session,
    get_request_id,
    require_idempotency_key,
    require_permission_dep,
)
from knowledge_manager.api.responses import build_citation_kwargs, to_json_response
from knowledge_manager.api.schemas import (
    AskInputSchema,
    CitationSchema,
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSchema,
    ConversationUpdateSchema,
    ImageAskMetadataSchema,
    MessagePageSchema,
    MessageSchema,
    ModelUsageSchema,
    QuestionStatusSchema,
)
from knowledge_manager.api.sse import encode_sse_stream
from knowledge_manager.chat import (
    create_conversation,
    delete_conversation,
    get_conversation,
    get_qa_status,
    list_conversations,
    list_messages,
    prepare_chat_turn,
    stream_chat_events,
    update_conversation,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Chat"])

_CHAT_USE = require_permission_dep("chat.use")


def _to_conversation_schema(item: dict[str, Any]) -> ConversationSchema:
    return ConversationSchema(
        id=item["id"],
        title=item["title"],
        created_at=item["created_at"],
        updated_at=item["updated_at"],
        version=int(item["version"]),
    )


def _to_message_schema(item: dict[str, Any]) -> MessageSchema:
    return MessageSchema(
        id=item["id"],
        role=item["role"],
        content=item["content"],
        model_id=item["model_id"],
        created_at=item["created_at"],
        citations=[CitationSchema(**build_citation_kwargs(c)) for c in item["citations"]],
    )


def _to_question_status_schema(item: dict[str, Any]) -> QuestionStatusSchema:
    kwargs: dict[str, Any] = {
        "id": item["id"],
        "conversation_id": item["conversation_id"],
        "status": item["status"],
        "answer": _to_message_schema(item["answer"]) if item.get("answer") is not None else None,
    }
    if item.get("answer_mode") is not None:
        kwargs["answer_mode"] = item["answer_mode"]
    if item.get("usage") is not None:
        kwargs["usage"] = ModelUsageSchema(
            input_tokens=item["usage"].get("input_tokens"),
            output_tokens=item["usage"].get("output_tokens"),
        )
    if item.get("restricted_notice") is not None:
        kwargs["restricted_notice"] = item["restricted_notice"]
    if item.get("error_code") is not None:
        kwargs["error_code"] = item["error_code"]
    return QuestionStatusSchema(**kwargs)


@router.get("/conversations", operation_id="listConversations", response_model=ConversationPageSchema)
def list_conversations_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_conversations(session, principal=principal, cursor=cursor, limit=limit)
    return to_json_response(
        ConversationPageSchema(
            items=[_to_conversation_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/conversations",
    operation_id="createConversation",
    response_model=ConversationSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_conversation_endpoint(
    payload: ConversationCreateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    created = create_conversation(session, principal=principal, title=payload.title)
    session.commit()
    return to_json_response(_to_conversation_schema(created), status_code=status.HTTP_201_CREATED)


@router.get("/conversations/{conversation_id}", operation_id="getConversation", response_model=ConversationSchema)
def get_conversation_endpoint(
    conversation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    conv = get_conversation(session, principal=principal, conversation_id=conversation_id)
    return to_json_response(_to_conversation_schema(conv))


@router.patch("/conversations/{conversation_id}", operation_id="updateConversation", response_model=ConversationSchema)
def update_conversation_endpoint(
    conversation_id: UUID,
    payload: ConversationUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    updated = update_conversation(
        session,
        principal=principal,
        conversation_id=conversation_id,
        expected_version=payload.expected_version,
        title=payload.title,
    )
    session.commit()
    return to_json_response(_to_conversation_schema(updated))


@router.delete(
    "/conversations/{conversation_id}",
    operation_id="deleteConversation",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_conversation_endpoint(
    conversation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
    expected_version: int = Query(ge=1),
) -> Response:
    delete_conversation(
        session,
        principal=principal,
        conversation_id=conversation_id,
        expected_version=expected_version,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/conversations/{conversation_id}/messages",
    operation_id="listConversationMessages",
    response_model=MessagePageSchema,
)
def list_conversation_messages_endpoint(
    conversation_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_messages(
        session,
        principal=principal,
        conversation_id=conversation_id,
        cursor=cursor,
        limit=limit,
    )
    return to_json_response(
        MessagePageSchema(
            items=[_to_message_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/chat/stream",
    operation_id="streamAnswer",
    responses={200: {"content": {"text/event-stream": {}}}},
)
def stream_answer_endpoint(
    payload: AskInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    selected_kbs = payload.scope.knowledge_base_ids if payload.scope.mode == "selection" else ()
    turn = prepare_chat_turn(
        session,
        container,
        principal=principal,
        conversation_id=payload.conversation_id,
        question=payload.question,
        scope_mode=payload.scope.mode,
        selected_kb_ids=selected_kbs,
        model_id=payload.model_id,
        idempotency_key=idempotency_key,
    )
    session.commit()
    return StreamingResponse(
        encode_sse_stream(stream_chat_events(container.session_factory, container, turn)),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
        },
    )


@router.post(
    "/chat/image-stream",
    operation_id="streamImageAnswer",
    responses={200: {"content": {"text/event-stream": {}}}},
)
def stream_image_answer_endpoint(
    image: Annotated[UploadFile, File(...)],
    metadata: Annotated[str, Form(...)],
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    parsed = ImageAskMetadataSchema.model_validate_json(metadata)
    raw_image = image.file.read()
    selected_kbs = parsed.scope.knowledge_base_ids if parsed.scope.mode == "selection" else ()
    turn = prepare_chat_turn(
        session,
        container,
        principal=principal,
        conversation_id=parsed.conversation_id,
        question=parsed.question or "",
        scope_mode=parsed.scope.mode,
        selected_kb_ids=selected_kbs,
        model_id=parsed.model_id,
        idempotency_key=idempotency_key,
        image_bytes=raw_image,
    )
    session.commit()
    return StreamingResponse(
        encode_sse_stream(stream_chat_events(container.session_factory, container, turn)),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
        },
    )


@router.get("/chat/runs/{qa_id}", operation_id="getQuestionStatus", response_model=QuestionStatusSchema)
def get_question_status_endpoint(
    qa_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    status_payload = get_qa_status(session, principal=principal, qa_id=qa_id)
    return to_json_response(_to_question_status_schema(status_payload))
