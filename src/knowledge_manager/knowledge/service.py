"""Knowledge domain use cases: KBs, categories, documents, generations, assets, and chunks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, BinaryIO
from uuid import UUID, uuid4

from sqlalchemy import delete as sa_delete, select
from sqlalchemy.orm import Session

from knowledge_manager.errors import (
    BusinessValidationError,
    ConflictError,
    ErrorCode,
    ResourceNotFoundError,
    RevisionMismatchError,
)
from knowledge_manager.iam import Principal, check_permission, is_document_readable
from knowledge_manager.infrastructure.storage import ObjectStorageProtocol
from knowledge_manager.infrastructure.text_norm import estimate_tokens
from knowledge_manager.knowledge import repository as repo
from knowledge_manager.knowledge.models import Category, Chunk, Document, DocumentAsset, DocumentGeneration, KnowledgeBase
from knowledge_manager.outbox import enqueue_outbox
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows


@dataclass(frozen=True, slots=True)
class AssetDownload:
    filename: str
    content_type: str
    size_bytes: int
    stream: BinaryIO


def _parse_created_id_cursor(cursor: str | None, filter_hash: str) -> tuple[datetime | None, UUID | None]:
    if not cursor:
        return None, None
    ts_raw, id_raw = decode_cursor(cursor, filter_hash, 2)
    try:
        return datetime.fromisoformat(ts_raw), UUID(id_raw)
    except ValueError as exc:
        raise BusinessValidationError("Invalid cursor values") from exc


def _serialize_kb(kb: KnowledgeBase) -> dict[str, Any]:
    return {
        "id": kb.id,
        "name": kb.name,
        "description": kb.description,
        "enabled": kb.enabled,
        "version": kb.version,
        "created_at": repo.ensure_utc(kb.created_at),
        "updated_at": repo.ensure_utc(kb.updated_at),
    }


def _serialize_category(cat: Category) -> dict[str, Any]:
    return {
        "id": cat.id,
        "knowledge_base_id": cat.knowledge_base_id,
        "name": cat.name,
        "parent_id": cat.parent_id,
        "version": cat.version,
        "created_at": repo.ensure_utc(cat.created_at),
        "updated_at": repo.ensure_utc(cat.updated_at),
    }


def _serialize_document(doc: Document, *, latest_ingest_status: str | None = None) -> dict[str, Any]:
    resolved_status = latest_ingest_status or ("ready" if doc.active_generation is not None else "queued")
    return {
        "id": doc.id,
        "knowledge_base_id": doc.knowledge_base_id,
        "category_id": doc.category_id,
        "title": (doc.title[:160] or "Document"),
        "relative_path": doc.relative_path,
        "source_type": doc.source_type,
        "file_type": doc.file_type,
        "enabled": doc.enabled,
        "active_generation": doc.active_generation,
        "target_generation": doc.target_generation,
        "latest_ingest_status": resolved_status,
        "version": doc.version,
        "created_at": repo.ensure_utc(doc.created_at),
        "updated_at": repo.ensure_utc(doc.updated_at),
    }


def _serialize_chunk(chunk: Chunk) -> dict[str, Any]:
    return {
        "id": chunk.id,
        "document_id": chunk.document_id,
        "generation": chunk.generation,
        "ordinal": chunk.ordinal,
        "content": chunk.content,
        "content_type": chunk.content_type,
        "asset_id": chunk.asset_id,
        "location": {
            "page": chunk.page,
            "section": chunk.section,
            "start_offset": chunk.start_offset,
            "end_offset": chunk.end_offset,
        },
        "created_at": repo.ensure_utc(chunk.created_at),
        "updated_at": repo.ensure_utc(chunk.updated_at),
    }


def list_knowledge_bases(
    session: Session,
    *,
    principal: Principal,
    view: str = "read",
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    manage_view = view == "manage" and check_permission(principal, "knowledge.manage")
    fhash = compute_filter_hash({"resource": "kbs", "view": "manage" if manage_view else "read", "uid": str(principal.user_id)})
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_kb_rows(session, principal=principal, manage_view=manage_view, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda kb: (kb.created_at, kb.id), fhash)
    return PageResult(items=[_serialize_kb(kb) for kb in page.items], next_cursor=page.next_cursor)


def create_knowledge_base(
    session: Session,
    *,
    name: str,
    description: str = "",
    enabled: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    kb = KnowledgeBase(id=uuid4(), name=name.strip(), description=description, enabled=enabled, version=1, created_at=current, updated_at=current, deleted_at=None)
    session.add(kb)
    session.flush()
    return _serialize_kb(kb)


def get_knowledge_base(session: Session, kb_id: UUID) -> dict[str, Any]:
    kb = repo.get_kb_by_id(session, kb_id)
    if kb is None:
        raise ResourceNotFoundError("Knowledge base not found")
    return _serialize_kb(kb)


def update_knowledge_base(
    session: Session,
    *,
    kb_id: UUID,
    expected_version: int,
    name: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    kb = repo.get_kb_by_id(session, kb_id)
    if kb is None:
        raise ResourceNotFoundError("Knowledge base not found")
    if kb.version != expected_version:
        raise RevisionMismatchError("Knowledge base version mismatch")
    if name is not None:
        kb.name = name.strip()
    if description is not None:
        kb.description = description
    if enabled is not None:
        kb.enabled = enabled
    kb.version += 1
    kb.updated_at = now or datetime.now(UTC)
    session.flush()
    return _serialize_kb(kb)


def delete_knowledge_base(
    session: Session,
    *,
    kb_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> None:
    kb = repo.get_kb_by_id(session, kb_id)
    if kb is None:
        raise ResourceNotFoundError("Knowledge base not found")
    if kb.version != expected_version:
        raise RevisionMismatchError("Knowledge base version mismatch")
    if repo.count_kb_documents(session, kb_id) > 0:
        raise ConflictError("Knowledge base still contains active documents", code=ErrorCode.RESOURCE_IN_USE)
    current = now or datetime.now(UTC)
    kb.enabled = False
    kb.deleted_at = current
    kb.version += 1
    kb.updated_at = current
    session.flush()


def list_categories(
    session: Session,
    *,
    kb_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    if repo.get_kb_by_id(session, kb_id) is None:
        raise ResourceNotFoundError("Knowledge base not found")
    fhash = compute_filter_hash({"resource": "categories", "kb_id": str(kb_id)})
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_categories_rows(session, kb_id=kb_id, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda c: (c.created_at, c.id), fhash)
    return PageResult(items=[_serialize_category(c) for c in page.items], next_cursor=page.next_cursor)


def create_category(
    session: Session,
    *,
    kb_id: UUID,
    name: str,
    parent_id: UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if repo.get_kb_by_id(session, kb_id) is None:
        raise ResourceNotFoundError("Knowledge base not found")
    if parent_id is not None:
        parent = repo.get_category_by_id(session, parent_id)
        if parent is None or parent.knowledge_base_id != kb_id:
            raise BusinessValidationError("Parent category not found in this knowledge base")
    current = now or datetime.now(UTC)
    cat = Category(id=uuid4(), knowledge_base_id=kb_id, name=name.strip(), parent_id=parent_id, version=1, created_at=current, updated_at=current, deleted_at=None)
    session.add(cat)
    session.flush()
    return _serialize_category(cat)


def update_category(
    session: Session,
    *,
    category_id: UUID,
    expected_version: int,
    name: str | None = None,
    parent_id: UUID | None = None,
    update_parent: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    cat = repo.get_category_by_id(session, category_id)
    if cat is None:
        raise ResourceNotFoundError("Category not found")
    if cat.version != expected_version:
        raise RevisionMismatchError("Category version mismatch")
    if update_parent:
        if parent_id == category_id:
            raise BusinessValidationError("Category cannot be its own parent")
        if parent_id is not None:
            parent = repo.get_category_by_id(session, parent_id)
            if parent is None or parent.knowledge_base_id != cat.knowledge_base_id:
                raise BusinessValidationError("Parent category must belong to the same knowledge base")
        cat.parent_id = parent_id
    if name is not None:
        cat.name = name.strip()
    cat.version += 1
    cat.updated_at = now or datetime.now(UTC)
    session.flush()
    return _serialize_category(cat)


def delete_category(
    session: Session,
    *,
    category_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> None:
    cat = repo.get_category_by_id(session, category_id)
    if cat is None:
        raise ResourceNotFoundError("Category not found")
    if cat.version != expected_version:
        raise RevisionMismatchError("Category version mismatch")
    if repo.count_category_children(session, category_id) > 0:
        raise ConflictError("Category still has child categories", code=ErrorCode.RESOURCE_IN_USE)
    if repo.count_category_documents(session, category_id) > 0:
        raise ConflictError("Category still has assigned documents", code=ErrorCode.RESOURCE_IN_USE)
    current = now or datetime.now(UTC)
    cat.deleted_at = current
    cat.version += 1
    cat.updated_at = current
    session.flush()


def list_documents(
    session: Session,
    *,
    principal: Principal,
    knowledge_base_id: UUID | None = None,
    category_id: UUID | None = None,
    enabled: bool | None = None,
    view: str = "read",
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    manage_view = view == "manage" and check_permission(principal, "knowledge.manage")
    fhash = compute_filter_hash({
        "resource": "documents",
        "kb_id": str(knowledge_base_id) if knowledge_base_id else "",
        "cat_id": str(category_id) if category_id else "",
        "enabled": enabled,
        "view": "manage" if manage_view else "read",
        "uid": str(principal.user_id),
    })
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_documents_rows(
        session,
        principal=principal,
        manage_view=manage_view,
        knowledge_base_id=knowledge_base_id,
        category_id=category_id,
        enabled=enabled,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda d: (d.created_at, d.id), fhash)
    status_map = repo.get_latest_ingest_statuses(session, [d.id for d in page.items])
    return PageResult(
        items=[_serialize_document(d, latest_ingest_status=status_map.get(d.id)) for d in page.items],
        next_cursor=page.next_cursor,
    )


def create_document_record(
    session: Session,
    *,
    knowledge_base_id: UUID,
    category_id: UUID | None,
    title: str,
    source_type: str,
    file_type: str,
    relative_path: str | None,
    storage_key: str | None,
    sha256_digest: str | None,
    size_bytes: int,
    actor_id: UUID,
    now: datetime | None = None,
) -> tuple[Document, DocumentGeneration]:
    kb = repo.get_kb_by_id(session, knowledge_base_id)
    if kb is None:
        raise ResourceNotFoundError("Knowledge base not found")
    if category_id is not None:
        cat = repo.get_category_by_id(session, category_id)
        if cat is None or cat.knowledge_base_id != knowledge_base_id:
            raise BusinessValidationError("Category does not belong to target knowledge base")
    current = now or datetime.now(UTC)
    doc = Document(
        id=uuid4(),
        knowledge_base_id=knowledge_base_id,
        category_id=category_id,
        title=title.strip()[:256],
        source_type=source_type,
        file_type=file_type,
        relative_path=relative_path,
        storage_key=storage_key,
        sha256_digest=sha256_digest,
        size_bytes=size_bytes,
        enabled=True,
        active_generation=None,
        target_generation=1,
        version=1,
        created_by=actor_id,
        created_at=current,
        updated_at=current,
        deleted_at=None,
    )
    session.add(doc)
    session.flush()
    gen = DocumentGeneration(
        id=uuid4(),
        document_id=doc.id,
        generation=1,
        status="staging",
        source_storage_key=storage_key,
        sha256_digest=sha256_digest,
        error_code=None,
        error_message=None,
        chunk_count=0,
        created_at=current,
        published_at=None,
    )
    session.add(gen)
    session.flush()
    return doc, gen


def get_document_meta(session: Session, document_id: UUID) -> dict[str, Any] | None:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        return None
    status_map = repo.get_latest_ingest_statuses(session, [doc.id])
    return _serialize_document(doc, latest_ingest_status=status_map.get(doc.id))


def get_document(session: Session, *, principal: Principal, document_id: UUID) -> dict[str, Any]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if not check_permission(principal, "knowledge.manage") and not is_document_readable(session, document_id, principal):
        raise ResourceNotFoundError("Document not found")
    status_map = repo.get_latest_ingest_statuses(session, [doc.id])
    return _serialize_document(doc, latest_ingest_status=status_map.get(doc.id))


def update_document(
    session: Session,
    *,
    document_id: UUID,
    expected_version: int,
    title: str | None = None,
    category_id: UUID | None = None,
    update_category: bool = False,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if doc.version != expected_version:
        raise RevisionMismatchError("Document version mismatch")
    if update_category:
        if category_id is not None:
            cat = repo.get_category_by_id(session, category_id)
            if cat is None or cat.knowledge_base_id != doc.knowledge_base_id:
                raise BusinessValidationError("Category does not belong to document knowledge base")
        doc.category_id = category_id
    if title is not None:
        doc.title = title.strip()[:256]
    if enabled is not None:
        doc.enabled = enabled
    doc.version += 1
    doc.updated_at = now or datetime.now(UTC)
    session.flush()
    status_map = repo.get_latest_ingest_statuses(session, [doc.id])
    return _serialize_document(doc, latest_ingest_status=status_map.get(doc.id))


def delete_document(
    session: Session,
    *,
    document_id: UUID,
    expected_version: int,
    request_id: str | None = None,
    now: datetime | None = None,
) -> None:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if doc.version != expected_version:
        raise RevisionMismatchError("Document version mismatch")
    current = now or datetime.now(UTC)
    prev_gen = doc.active_generation
    doc.enabled = False
    doc.deleted_at = current
    doc.version += 1
    doc.updated_at = current
    if prev_gen is not None:
        enqueue_outbox(
            session,
            topic="document.cleanup_generation",
            subject_id=doc.id,
            operation_key=f"cleanup:{doc.id}:{prev_gen}:delete",
            request_id=request_id,
            payload_ids={"document_id": str(doc.id), "generation": str(prev_gen)},
            now=current,
        )
    session.flush()


def download_document_asset(
    session: Session,
    storage: ObjectStorageProtocol,
    *,
    principal: Principal,
    document_id: UUID,
    asset_id: UUID,
) -> AssetDownload:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None or not is_document_readable(session, document_id, principal):
        raise ResourceNotFoundError("Document asset not found")
    asset = repo.get_asset_by_id(session, document_id, asset_id)
    if asset is None or asset.generation != doc.active_generation:
        raise ResourceNotFoundError("Document asset not found")
    try:
        stream = storage.open_stream(asset.storage_key)
    except FileNotFoundError as exc:
        raise ResourceNotFoundError("Document asset binary not found") from exc
    return AssetDownload(filename=asset.filename, content_type=asset.content_type, size_bytes=asset.size_bytes, stream=stream)


def stage_generation(
    session: Session,
    *,
    document_id: UUID,
    storage_key: str,
    sha256_digest: str,
    size_bytes: int,
    file_type: str,
    now: datetime | None = None,
) -> DocumentGeneration:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    current = now or datetime.now(UTC)
    new_gen_num = doc.target_generation + 1
    doc.target_generation = new_gen_num
    doc.storage_key = storage_key
    doc.sha256_digest = sha256_digest
    doc.size_bytes = size_bytes
    doc.file_type = file_type
    doc.version += 1
    doc.updated_at = current
    gen = DocumentGeneration(
        id=uuid4(),
        document_id=doc.id,
        generation=new_gen_num,
        status="staging",
        source_storage_key=storage_key,
        sha256_digest=sha256_digest,
        error_code=None,
        error_message=None,
        chunk_count=0,
        created_at=current,
        published_at=None,
    )
    session.add(gen)
    session.flush()
    return gen


def publish_generation(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
    chunk_count: int,
    request_id: str | None = None,
    now: datetime | None = None,
) -> bool:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None or doc.target_generation != generation:
        return False
    gen = repo.get_generation(session, document_id, generation)
    if gen is None:
        return False
    current = now or datetime.now(UTC)
    old_gen = doc.active_generation
    gen.status = "published"
    gen.chunk_count = chunk_count
    gen.published_at = current
    doc.active_generation = generation
    doc.updated_at = current
    doc.version += 1
    if old_gen is not None and old_gen != generation:
        enqueue_outbox(
            session,
            topic="document.cleanup_generation",
            subject_id=doc.id,
            operation_key=f"cleanup:{doc.id}:{old_gen}:replaced_by_{generation}",
            request_id=request_id,
            payload_ids={"document_id": str(doc.id), "generation": str(old_gen)},
            now=current,
        )
    session.flush()
    return True


def mark_generation_failed(session: Session, *, document_id: UUID, generation: int, error_code: str, error_message: str) -> None:
    gen = repo.get_generation(session, document_id, generation)
    if gen is None:
        return
    gen.status = "failed"
    gen.error_code = error_code[:64]
    gen.error_message = error_message[:500]
    session.flush()


def get_generation_record(session: Session, *, document_id: UUID, generation: int) -> DocumentGeneration | None:
    return repo.get_generation(session, document_id, generation)


def create_generation_asset(
    session: Session,
    *,
    asset_id: UUID,
    document_id: UUID,
    generation: int,
    filename: str,
    content_type: str,
    storage_key: str,
    size_bytes: int,
    sha256_digest: str,
    page: int | None = None,
    now: datetime | None = None,
) -> DocumentAsset:
    asset = DocumentAsset(
        id=asset_id,
        document_id=document_id,
        generation=generation,
        filename=filename[:256],
        content_type=content_type[:128],
        storage_key=storage_key,
        size_bytes=size_bytes,
        sha256_digest=sha256_digest,
        page=page,
        created_at=now or datetime.now(UTC),
    )
    session.add(asset)
    session.flush()
    return asset


def replace_generation_chunks(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
    chunk_rows: list[dict[str, Any]],
    now: datetime | None = None,
) -> list[Chunk]:
    current = now or datetime.now(UTC)
    session.execute(
        sa_delete(Chunk).where(Chunk.document_id == document_id, Chunk.generation == generation)
    )
    created: list[Chunk] = []
    for idx, item in enumerate(chunk_rows):
        content = str(item["content"])
        ch = Chunk(
            id=item.get("id") or uuid4(),
            document_id=document_id,
            generation=generation,
            ordinal=idx,
            content=content,
            content_type=str(item.get("content_type", "text")),
            asset_id=item.get("asset_id"),
            page=item.get("page"),
            section=item.get("section"),
            start_offset=item.get("start_offset"),
            end_offset=item.get("end_offset"),
            token_count=int(item.get("token_count", estimate_tokens(content))),
            is_manual=False,
            created_at=current,
            updated_at=current,
        )
        session.add(ch)
        created.append(ch)
    session.flush()
    return created


def cleanup_generation_records(
    session: Session,
    *,
    document_id: UUID,
    generation: int,
) -> list[str]:
    """Delete chunks/assets for an obsolete generation and return orphaned storage keys."""
    keys: list[str] = []
    gen = repo.get_generation(session, document_id, generation)
    if gen is not None and gen.source_storage_key:
        keys.append(gen.source_storage_key)
    asset_keys = session.execute(
        select(DocumentAsset.storage_key).where(
            DocumentAsset.document_id == document_id,
            DocumentAsset.generation == generation,
        )
    ).scalars().all()
    keys.extend(str(k) for k in asset_keys if k)
    session.execute(sa_delete(Chunk).where(Chunk.document_id == document_id, Chunk.generation == generation))
    session.execute(sa_delete(DocumentAsset).where(DocumentAsset.document_id == document_id, DocumentAsset.generation == generation))
    session.flush()
    return keys


def list_chunks_by_generation(session: Session, *, document_id: UUID, generation: int, offset: int = 0, limit: int = 20) -> list[Chunk]:
    return list(
        session.execute(
            select(Chunk).where(Chunk.document_id == document_id, Chunk.generation == generation).order_by(Chunk.ordinal.asc(), Chunk.id.asc()).offset(offset).limit(limit)
        ).scalars().all()
    )


def list_chunks(session: Session, *, principal: Principal, document_id: UUID, cursor: str | None = None, limit: int = 20) -> PageResult[dict[str, Any]]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if not check_permission(principal, "knowledge.manage") and not is_document_readable(session, document_id, principal):
        raise ResourceNotFoundError("Document not found")
    if doc.active_generation is None:
        return PageResult(items=[], next_cursor=None)
    fhash = compute_filter_hash({"resource": "chunks", "doc_id": str(document_id), "gen": doc.active_generation})
    c_ord: int | None = None
    c_id: UUID | None = None
    if cursor:
        ord_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ord, c_id = int(ord_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_chunks_rows(session, document_id=document_id, generation=doc.active_generation, cursor_ordinal=c_ord, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda ch: (ch.ordinal, ch.id), fhash)
    return PageResult(items=[_serialize_chunk(ch) for ch in page.items], next_cursor=page.next_cursor)


def create_chunk(
    session: Session,
    *,
    document_id: UUID,
    expected_generation: int,
    content: str,
    page: int | None = None,
    section: str | None = None,
    start_offset: int | None = None,
    end_offset: int | None = None,
    now: datetime | None = None,
) -> tuple[Chunk, dict[str, Any]]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if doc.active_generation != expected_generation:
        raise RevisionMismatchError("Document active generation mismatch")
    current = now or datetime.now(UTC)
    chunk = Chunk(
        id=uuid4(),
        document_id=document_id,
        generation=expected_generation,
        ordinal=repo.next_chunk_ordinal(session, document_id, expected_generation),
        content=content,
        content_type="text",
        asset_id=None,
        page=page,
        section=section,
        start_offset=start_offset,
        end_offset=end_offset,
        token_count=estimate_tokens(content),
        is_manual=True,
        created_at=current,
        updated_at=current,
    )
    session.add(chunk)
    session.flush()
    return chunk, _serialize_chunk(chunk)


def get_chunk(session: Session, *, principal: Principal, document_id: UUID, chunk_id: UUID) -> dict[str, Any]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if not check_permission(principal, "knowledge.manage") and not is_document_readable(session, document_id, principal):
        raise ResourceNotFoundError("Chunk not found")
    chunk = repo.get_chunk_by_id(session, document_id, chunk_id)
    if chunk is None or chunk.generation != doc.active_generation:
        raise ResourceNotFoundError("Chunk not found")
    return _serialize_chunk(chunk)


def update_chunk(
    session: Session,
    *,
    document_id: UUID,
    chunk_id: UUID,
    expected_generation: int,
    content: str,
    page: int | None = None,
    section: str | None = None,
    start_offset: int | None = None,
    end_offset: int | None = None,
    update_locator: bool = False,
    now: datetime | None = None,
) -> tuple[Chunk, dict[str, Any]]:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if doc.active_generation != expected_generation:
        raise RevisionMismatchError("Document active generation mismatch")
    chunk = repo.get_chunk_by_id(session, document_id, chunk_id)
    if chunk is None or chunk.generation != expected_generation:
        raise ResourceNotFoundError("Chunk not found")
    chunk.content = content
    if update_locator:
        chunk.page = page
        chunk.section = section
        chunk.start_offset = start_offset
        chunk.end_offset = end_offset
    chunk.token_count = estimate_tokens(content)
    chunk.is_manual = True
    chunk.updated_at = now or datetime.now(UTC)
    session.flush()
    return chunk, _serialize_chunk(chunk)


def delete_chunk(session: Session, *, document_id: UUID, chunk_id: UUID, expected_generation: int) -> None:
    doc = repo.get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")
    if doc.active_generation != expected_generation:
        raise RevisionMismatchError("Document active generation mismatch")
    chunk = repo.get_chunk_by_id(session, document_id, chunk_id)
    if chunk is None or chunk.generation != expected_generation:
        raise ResourceNotFoundError("Chunk not found")
    session.delete(chunk)
    session.flush()
