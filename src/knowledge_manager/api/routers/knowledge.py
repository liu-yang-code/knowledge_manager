"""Knowledge bases, categories, documents, ACLs, assets, and chunks router."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from knowledge_manager.analytics import record_operation_audit
from knowledge_manager.api.deps import (
    get_container,
    get_db_session,
    get_request_id,
    require_idempotency_key,
    require_permission_dep,
)
from knowledge_manager.api.responses import build_location_schema, to_json_response
from knowledge_manager.api.schemas import (
    CategoryInputSchema,
    CategoryPageSchema,
    CategorySchema,
    CategoryUpdateSchema,
    ChunkPageSchema,
    ChunkSchema,
    ChunkWriteSchema,
    DocumentAclSchema,
    DocumentPageSchema,
    DocumentSchema,
    DocumentUpdateSchema,
    IngestJobSchema,
    KnowledgeBaseInputSchema,
    KnowledgeBasePageSchema,
    KnowledgeBaseSchema,
    KnowledgeBaseUpdateSchema,
    ManualDocumentInputSchema,
    UpdateDocumentAclSchema,
)
from knowledge_manager.errors import ResourceNotFoundError
from knowledge_manager.iam import Principal, get_document_acl, replace_document_acl
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
)
from knowledge_manager.ingest import create_text_document_ingest
from knowledge_manager.knowledge import (
    create_category,
    create_chunk,
    create_knowledge_base,
    delete_category,
    delete_chunk,
    delete_document,
    delete_knowledge_base,
    download_document_asset,
    get_chunk,
    get_document,
    get_document_meta,
    get_knowledge_base,
    list_categories,
    list_chunks,
    list_documents,
    list_knowledge_bases,
    update_category,
    update_chunk,
    update_document,
    update_knowledge_base,
)
from knowledge_manager.main import AppContainer
from knowledge_manager.retrieval import delete_chunk_embedding, upsert_chunk_embedding

router = APIRouter(prefix="/api/v1", tags=["Knowledge"])

_KB_READ = require_permission_dep("knowledge.read")
_KB_MANAGE = require_permission_dep("knowledge.manage")
_ACL_MANAGE = require_permission_dep("knowledge.permissions.manage")


def _to_kb_schema(item: dict[str, Any]) -> KnowledgeBaseSchema:
    return KnowledgeBaseSchema(
        id=item["id"],
        name=item["name"],
        description=item["description"],
        version=item["version"],
    )


def _to_category_schema(item: dict[str, Any]) -> CategorySchema:
    return CategorySchema(
        id=item["id"],
        knowledge_base_id=item["knowledge_base_id"],
        name=item["name"],
        version=item["version"],
    )


def _to_document_schema(item: dict[str, Any]) -> DocumentSchema:
    return DocumentSchema(
        id=item["id"],
        knowledge_base_id=item["knowledge_base_id"],
        category_id=item["category_id"],
        title=item["title"],
        relative_path=item["relative_path"],
        enabled=item["enabled"],
        active_generation=item["active_generation"],
        latest_ingest_status=item["latest_ingest_status"],
        version=item["version"],
        updated_at=item["updated_at"],
    )


def _to_chunk_schema(item: dict[str, Any]) -> ChunkSchema:
    return ChunkSchema(
        id=item["id"],
        document_id=item["document_id"],
        generation=item["generation"],
        content=item["content"],
        locator=build_location_schema(item.get("location")),
        index=int(item["ordinal"]),
    )


def _to_ingest_job_schema(item: dict[str, Any]) -> IngestJobSchema:
    return IngestJobSchema(
        id=item["id"],
        document_id=item["document_id"],
        file_name=item["file_name"],
        status=item["status"],
        attempts=int(item["attempts"]),
        error_code=item.get("error_code"),
        error_message=item.get("error_message"),
    )


@router.get("/knowledge-bases", operation_id="listKnowledgeBases", response_model=KnowledgeBasePageSchema)
def list_knowledge_bases_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_READ)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    view: Literal["readable", "manage"] = "readable",
) -> JSONResponse:
    page = list_knowledge_bases(
        session,
        principal=principal,
        view="manage" if view == "manage" else "read",
        cursor=cursor,
        limit=limit,
    )
    return to_json_response(
        KnowledgeBasePageSchema(
            items=[_to_kb_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/knowledge-bases",
    operation_id="createKnowledgeBase",
    response_model=KnowledgeBaseSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_knowledge_base_endpoint(
    payload: KnowledgeBaseInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    created = create_knowledge_base(
        session,
        name=payload.name,
        description=payload.description or "",
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="knowledge_base.create",
        outcome="success",
        resource_type="knowledge_base",
        resource_id=created["id"],
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_kb_schema(created), status_code=status.HTTP_201_CREATED)


@router.get("/knowledge-bases/{knowledge_base_id}", operation_id="getKnowledgeBase", response_model=KnowledgeBaseSchema)
def get_knowledge_base_endpoint(
    knowledge_base_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_KB_READ)],
) -> JSONResponse:
    item = get_knowledge_base(session, knowledge_base_id)
    return to_json_response(_to_kb_schema(item))


@router.patch("/knowledge-bases/{knowledge_base_id}", operation_id="updateKnowledgeBase", response_model=KnowledgeBaseSchema)
def update_knowledge_base_endpoint(
    knowledge_base_id: UUID,
    payload: KnowledgeBaseUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_knowledge_base(
        session,
        kb_id=knowledge_base_id,
        expected_version=payload.expected_version,
        name=payload.name,
        description=payload.description,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="knowledge_base.update",
        outcome="success",
        resource_type="knowledge_base",
        resource_id=knowledge_base_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_kb_schema(updated))


@router.delete(
    "/knowledge-bases/{knowledge_base_id}",
    operation_id="deleteKnowledgeBase",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_knowledge_base_endpoint(
    knowledge_base_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
    expected_version: int = Query(ge=1),
) -> Response:
    delete_knowledge_base(session, kb_id=knowledge_base_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="knowledge_base.delete",
        outcome="success",
        resource_type="knowledge_base",
        resource_id=knowledge_base_id,
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/knowledge-bases/{knowledge_base_id}/categories",
    operation_id="listCategories",
    response_model=CategoryPageSchema,
)
def list_categories_endpoint(
    knowledge_base_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_KB_READ)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_categories(session, kb_id=knowledge_base_id, cursor=cursor, limit=limit)
    return to_json_response(
        CategoryPageSchema(
            items=[_to_category_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/knowledge-bases/{knowledge_base_id}/categories",
    operation_id="createCategory",
    response_model=CategorySchema,
    status_code=status.HTTP_201_CREATED,
)
def create_category_endpoint(
    knowledge_base_id: UUID,
    payload: CategoryInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    created = create_category(session, kb_id=knowledge_base_id, name=payload.name)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="category.create",
        outcome="success",
        resource_type="category",
        resource_id=created["id"],
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_category_schema(created), status_code=status.HTTP_201_CREATED)


@router.patch(
    "/knowledge-bases/{knowledge_base_id}/categories/{category_id}",
    operation_id="updateCategory",
    response_model=CategorySchema,
)
def update_category_endpoint(
    knowledge_base_id: UUID,
    category_id: UUID,
    payload: CategoryUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    get_knowledge_base(session, knowledge_base_id)
    updated = update_category(
        session,
        category_id=category_id,
        expected_version=payload.expected_version,
        name=payload.name,
    )
    if updated["knowledge_base_id"] != knowledge_base_id:
        raise ResourceNotFoundError("Category not found in knowledge base")
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="category.update",
        outcome="success",
        resource_type="category",
        resource_id=category_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_category_schema(updated))


@router.delete(
    "/knowledge-bases/{knowledge_base_id}/categories/{category_id}",
    operation_id="deleteCategory",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_category_endpoint(
    knowledge_base_id: UUID,
    category_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
    expected_version: int = Query(ge=1),
) -> Response:
    get_knowledge_base(session, knowledge_base_id)
    delete_category(session, category_id=category_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="category.delete",
        outcome="success",
        resource_type="category",
        resource_id=category_id,
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/documents", operation_id="listDocuments", response_model=DocumentPageSchema)
def list_documents_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_READ)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    knowledge_base_id: UUID | None = None,
    category_id: UUID | None = None,
    enabled: bool | None = None,
    view: Literal["readable", "manage"] = "readable",
) -> JSONResponse:
    page = list_documents(
        session,
        principal=principal,
        knowledge_base_id=knowledge_base_id,
        category_id=category_id,
        enabled=enabled,
        view="manage" if view == "manage" else "read",
        cursor=cursor,
        limit=limit,
    )
    return to_json_response(
        DocumentPageSchema(
            items=[_to_document_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/documents",
    operation_id="createTextDocument",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_text_document_endpoint(
    payload: ManualDocumentInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    job = create_text_document_ingest(
        session,
        container.storage,
        settings=container.settings,
        actor_id=principal.user_id,
        knowledge_base_id=payload.knowledge_base_id,
        category_id=payload.category_id,
        title=payload.title,
        content=payload.content,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.create_text",
        outcome="success",
        resource_type="document",
        resource_id=job["document_id"],
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job), status_code=status.HTTP_202_ACCEPTED)


@router.get("/documents/{document_id}", operation_id="getDocument", response_model=DocumentSchema)
def get_document_endpoint(
    document_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_READ)],
) -> JSONResponse:
    item = get_document(session, principal=principal, document_id=document_id)
    return to_json_response(_to_document_schema(item))


@router.patch("/documents/{document_id}", operation_id="updateDocument", response_model=DocumentSchema)
def update_document_endpoint(
    document_id: UUID,
    payload: DocumentUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_document(
        session,
        document_id=document_id,
        expected_version=payload.expected_version,
        title=payload.title,
        category_id=payload.category_id,
        update_category="category_id" in payload.model_fields_set,
        enabled=payload.enabled,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.update",
        outcome="success",
        resource_type="document",
        resource_id=document_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_document_schema(updated))


@router.delete(
    "/documents/{document_id}",
    operation_id="deleteDocument",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_document_endpoint(
    document_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
    expected_version: int = Query(ge=1),
) -> Response:
    delete_document(
        session,
        document_id=document_id,
        expected_version=expected_version,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.delete",
        outcome="success",
        resource_type="document",
        resource_id=document_id,
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/documents/{document_id}/permissions",
    operation_id="getDocumentAcl",
    response_model=DocumentAclSchema,
)
def get_document_acl_endpoint(
    document_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ACL_MANAGE)],
) -> JSONResponse:
    if get_document_meta(session, document_id) is None:
        raise ResourceNotFoundError("Document not found")
    snap = get_document_acl(session, document_id)
    return to_json_response(
        DocumentAclSchema(
            version=snap.version,
            global_access=snap.global_access,
            department_ids=list(snap.department_ids),
            role_ids=list(snap.role_ids),
            user_ids=list(snap.user_ids),
        )
    )


@router.put(
    "/documents/{document_id}/permissions",
    operation_id="putDocumentAcl",
    response_model=DocumentAclSchema,
)
def put_document_acl_endpoint(
    document_id: UUID,
    payload: UpdateDocumentAclSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ACL_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    if get_document_meta(session, document_id) is None:
        raise ResourceNotFoundError("Document not found")
    snap = replace_document_acl(
        session,
        document_id=document_id,
        expected_version=payload.expected_version,
        global_access=payload.global_access,
        department_ids=payload.department_ids,
        role_ids=payload.role_ids,
        user_ids=payload.user_ids,
        actor_id=principal.user_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.acl_update",
        outcome="success",
        resource_type="document",
        resource_id=document_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(
        DocumentAclSchema(
            version=snap.version,
            global_access=snap.global_access,
            department_ids=list(snap.department_ids),
            role_ids=list(snap.role_ids),
            user_ids=list(snap.user_ids),
        )
    )


@router.get(
    "/documents/{document_id}/assets/{asset_id}/content",
    operation_id="downloadDocumentAsset",
    responses={200: {"content": {"application/octet-stream": {}}}},
)
def download_document_asset_endpoint(
    document_id: UUID,
    asset_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_READ)],
) -> StreamingResponse:
    dl = download_document_asset(
        session,
        container.storage,
        principal=principal,
        document_id=document_id,
        asset_id=asset_id,
    )
    return StreamingResponse(
        dl.stream,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{dl.filename}"',
            "Content-Length": str(dl.size_bytes),
        },
    )


@router.get(
    "/documents/{document_id}/chunks",
    operation_id="listChunks",
    response_model=ChunkPageSchema,
)
def list_chunks_endpoint(
    document_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_READ)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_chunks(session, principal=principal, document_id=document_id, cursor=cursor, limit=limit)
    return to_json_response(
        ChunkPageSchema(
            items=[_to_chunk_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.post(
    "/documents/{document_id}/chunks",
    operation_id="createChunk",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_chunk_endpoint(
    document_id: UUID,
    payload: ChunkWriteSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    meta = get_document_meta(session, document_id)
    if meta is None:
        raise ResourceNotFoundError("Document not found")

    loc_dict = payload.locator.model_dump(exclude_none=True) if payload.locator else {}
    fingerprint = compute_request_fingerprint(
        {
            "document_id": str(document_id),
            "expected_generation": payload.expected_generation,
            "content": payload.content,
            "locator": loc_dict,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="createChunk",
        target_key=str(document_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
    )
    if claim.replayed and claim.result is not None:
        return to_json_response(_to_ingest_job_schema(claim.result), status_code=status.HTTP_202_ACCEPTED)

    chunk, _ = create_chunk(
        session,
        document_id=document_id,
        expected_generation=payload.expected_generation,
        content=payload.content,
        page=payload.locator.page if payload.locator else None,
        section=payload.locator.section if payload.locator else None,
        start_offset=payload.locator.start_offset if payload.locator else None,
        end_offset=payload.locator.end_offset if payload.locator else None,
    )
    upsert_chunk_embedding(
        session,
        container.embedding,
        chunk_id=chunk.id,
        document_id=document_id,
        generation=chunk.generation,
        content=chunk.content,
    )
    job_payload: dict[str, Any] = {
        "id": str(claim.record.id),
        "document_id": str(document_id),
        "file_name": (str(meta.get("title") or "Document")[:160] or "Document"),
        "status": "ready",
        "attempts": 1,
        "error_code": None,
        "error_message": None,
    }
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="createChunk",
        target_key=str(document_id),
        request_key=idempotency_key,
        http_status=status.HTTP_202_ACCEPTED,
        result_reference=job_payload,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="chunk.create",
        outcome="success",
        resource_type="chunk",
        resource_id=chunk.id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job_payload), status_code=status.HTTP_202_ACCEPTED)


@router.get(
    "/documents/{document_id}/chunks/{chunk_id}",
    operation_id="getChunk",
    response_model=ChunkSchema,
)
def get_chunk_endpoint(
    document_id: UUID,
    chunk_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_READ)],
) -> JSONResponse:
    item = get_chunk(session, principal=principal, document_id=document_id, chunk_id=chunk_id)
    return to_json_response(_to_chunk_schema(item))


@router.patch(
    "/documents/{document_id}/chunks/{chunk_id}",
    operation_id="updateChunk",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def update_chunk_endpoint(
    document_id: UUID,
    chunk_id: UUID,
    payload: ChunkWriteSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    meta = get_document_meta(session, document_id)
    if meta is None:
        raise ResourceNotFoundError("Document not found")

    update_loc = "locator" in payload.model_fields_set
    loc_dict = payload.locator.model_dump(exclude_none=True) if payload.locator else {}
    fingerprint = compute_request_fingerprint(
        {
            "document_id": str(document_id),
            "chunk_id": str(chunk_id),
            "expected_generation": payload.expected_generation,
            "content": payload.content,
            "locator": loc_dict if update_loc else None,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="updateChunk",
        target_key=f"{document_id}:{chunk_id}",
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
    )
    if claim.replayed and claim.result is not None:
        return to_json_response(_to_ingest_job_schema(claim.result), status_code=status.HTTP_202_ACCEPTED)

    chunk, _ = update_chunk(
        session,
        document_id=document_id,
        chunk_id=chunk_id,
        expected_generation=payload.expected_generation,
        content=payload.content,
        page=payload.locator.page if payload.locator else None,
        section=payload.locator.section if payload.locator else None,
        start_offset=payload.locator.start_offset if payload.locator else None,
        end_offset=payload.locator.end_offset if payload.locator else None,
        update_locator=update_loc,
    )
    upsert_chunk_embedding(
        session,
        container.embedding,
        chunk_id=chunk.id,
        document_id=document_id,
        generation=chunk.generation,
        content=chunk.content,
    )
    job_payload: dict[str, Any] = {
        "id": str(claim.record.id),
        "document_id": str(document_id),
        "file_name": (str(meta.get("title") or "Document")[:160] or "Document"),
        "status": "ready",
        "attempts": 1,
        "error_code": None,
        "error_message": None,
    }
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="updateChunk",
        target_key=f"{document_id}:{chunk_id}",
        request_key=idempotency_key,
        http_status=status.HTTP_202_ACCEPTED,
        result_reference=job_payload,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="chunk.update",
        outcome="success",
        resource_type="chunk",
        resource_id=chunk.id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job_payload), status_code=status.HTTP_202_ACCEPTED)


@router.delete(
    "/documents/{document_id}/chunks/{chunk_id}",
    operation_id="deleteChunk",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def delete_chunk_endpoint(
    document_id: UUID,
    chunk_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
    expected_generation: int = Query(ge=1),
) -> JSONResponse:
    meta = get_document_meta(session, document_id)
    if meta is None:
        raise ResourceNotFoundError("Document not found")

    fingerprint = compute_request_fingerprint(
        {
            "document_id": str(document_id),
            "chunk_id": str(chunk_id),
            "expected_generation": expected_generation,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="deleteChunk",
        target_key=f"{document_id}:{chunk_id}",
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
    )
    if claim.replayed and claim.result is not None:
        return to_json_response(_to_ingest_job_schema(claim.result), status_code=status.HTTP_202_ACCEPTED)

    delete_chunk_embedding(session, chunk_id)
    delete_chunk(
        session,
        document_id=document_id,
        chunk_id=chunk_id,
        expected_generation=expected_generation,
    )
    job_payload: dict[str, Any] = {
        "id": str(claim.record.id),
        "document_id": str(document_id),
        "file_name": (str(meta.get("title") or "Document")[:160] or "Document"),
        "status": "ready",
        "attempts": 1,
        "error_code": None,
        "error_message": None,
    }
    complete_idempotency_key(
        session,
        actor_id=principal.user_id,
        operation="deleteChunk",
        target_key=f"{document_id}:{chunk_id}",
        request_key=idempotency_key,
        http_status=status.HTTP_202_ACCEPTED,
        result_reference=job_payload,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="chunk.delete",
        outcome="success",
        resource_type="chunk",
        resource_id=chunk_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job_payload), status_code=status.HTTP_202_ACCEPTED)
