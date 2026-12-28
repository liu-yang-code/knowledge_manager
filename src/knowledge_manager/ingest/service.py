"""Document ingest batch creation, replacement, worker execution, and stale lease recovery."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import (
    BusinessValidationError,
    ErrorCode,
    ResourceNotFoundError,
    RevisionMismatchError,
    UploadLimitExceededError,
)
from knowledge_manager.graph import delete_graph_evidence, extract_triples_from_chunks, stage_graph_evidence
from knowledge_manager.graph.extractor import ChunkInput
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
    fail_idempotency_key,
)
from knowledge_manager.infrastructure.storage import ObjectStorageProtocol, sanitize_relative_path
from knowledge_manager.infrastructure.text_norm import sha256_bytes
from knowledge_manager.ingest import repository as repo
from knowledge_manager.ingest.chunker import ChunkDraft, enrich_images_with_vision, split_text_chunks
from knowledge_manager.ingest.models import ImportBatch, IngestJob
from knowledge_manager.ingest.parsers import detect_file_type, parse_document_bytes
from knowledge_manager.knowledge import (
    cleanup_generation_records,
    create_document_record,
    create_generation_asset,
    get_document_meta,
    get_generation_record,
    mark_generation_failed,
    publish_generation,
    replace_generation_chunks,
    stage_generation,
)
from knowledge_manager.knowledge.repository import ensure_utc, get_document_by_id, get_kb_by_id
from knowledge_manager.outbox import enqueue_outbox
from knowledge_manager.retrieval import delete_generation_index, stage_generation_index

logger = logging.getLogger(__name__)

_NON_RETRYABLE_CODES: frozenset[str] = frozenset(
    {
        ErrorCode.VALIDATION_ERROR.value,
        ErrorCode.UPLOAD_LIMIT_EXCEEDED.value,
        ErrorCode.OUTBOUND_POLICY_BLOCKED.value,
        ErrorCode.RESOURCE_NOT_FOUND.value,
    }
)


@dataclass(slots=True)
class UploadFileSpec:
    filename: str
    stream: BinaryIO
    relative_path: str | None = None
    category_id: UUID | None = None


def _serialize_job(job: IngestJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "document_id": job.document_id,
        "file_name": (job.file_name or "file")[:160],
        "status": job.status,
        "attempts": job.attempts,
        "error_code": job.error_code,
        "error_message": job.error_message,
    }


def _serialize_batch(batch: ImportBatch, jobs: Sequence[IngestJob]) -> dict[str, Any]:
    return {
        "id": batch.id,
        "knowledge_base_id": batch.knowledge_base_id,
        "created_at": ensure_utc(batch.created_at),
        "items": [_serialize_job(j) for j in jobs],
    }


def _read_head_and_store(
    storage: ObjectStorageProtocol,
    *,
    storage_key: str,
    filename: str,
    stream: BinaryIO,
    max_bytes: int,
) -> tuple[str, str, int]:
    """Stream upload to storage within size cap and validate magic header."""
    try:
        stream.seek(0)
    except Exception:
        pass
    head = stream.read(4096)
    file_type = detect_file_type(filename, head)
    try:
        stream.seek(0)
    except Exception:
        import io

        rest = stream.read()
        stream = io.BytesIO(head + rest)
    try:
        stored = storage.put_stream(storage_key, stream, max_bytes=max_bytes)
    except ValueError as exc:
        raise UploadLimitExceededError(
            f"Uploaded file exceeds maximum allowed {max_bytes} bytes"
        ) from exc
    return file_type, stored.sha256_digest, stored.size_bytes


def create_import_batch(
    session: Session,
    storage: ObjectStorageProtocol,
    *,
    settings: RuntimeConfig,
    actor_id: UUID,
    knowledge_base_id: UUID,
    files: Sequence[UploadFileSpec],
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a batch import transactionally with local storage writes and outbox enqueue."""
    if not files:
        raise BusinessValidationError("At least one file is required", code=ErrorCode.VALIDATION_ERROR)
    if len(files) > settings.upload.max_files_per_batch:
        raise UploadLimitExceededError(
            f"Batch exceeds maximum allowed {settings.upload.max_files_per_batch} files"
        )
    if get_kb_by_id(session, knowledge_base_id) is None:
        raise ResourceNotFoundError("Knowledge base not found")

    fingerprint = compute_request_fingerprint(
        {
            "knowledge_base_id": str(knowledge_base_id),
            "files": [
                {
                    "filename": f.filename,
                    "relative_path": f.relative_path,
                    "category_id": str(f.category_id) if f.category_id else None,
                }
                for f in files
            ],
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="createImport",
        target_key=str(knowledge_base_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result:
        batch_id = UUID(str(claim.result["batch_id"]))
        return get_import_batch(session, batch_id=batch_id)

    current = now or datetime.now(UTC)
    max_bytes = settings.upload.max_file_mb * 1024 * 1024
    batch = ImportBatch(
        id=uuid4(),
        knowledge_base_id=knowledge_base_id,
        created_by=actor_id,
        total_files=len(files),
        created_at=current,
    )
    session.add(batch)
    session.flush()

    written_keys: list[str] = []
    created_jobs: list[IngestJob] = []
    try:
        for spec in files:
            safe_rel = sanitize_relative_path(spec.relative_path) if spec.relative_path else None
            doc_id_hint = uuid4()
            raw_name = Path(spec.filename or "upload.txt").name[:256] or "upload.txt"
            storage_key = f"uploads/{knowledge_base_id}/{doc_id_hint}/gen1/{raw_name}"
            file_type, digest, size_bytes = _read_head_and_store(
                storage,
                storage_key=storage_key,
                filename=raw_name,
                stream=spec.stream,
                max_bytes=max_bytes,
            )
            written_keys.append(storage_key)

            doc, gen = create_document_record(
                session,
                knowledge_base_id=knowledge_base_id,
                category_id=spec.category_id,
                title=Path(raw_name).stem or raw_name,
                source_type="upload",
                file_type=file_type,
                relative_path=safe_rel,
                storage_key=storage_key,
                sha256_digest=digest,
                size_bytes=size_bytes,
                actor_id=actor_id,
                now=current,
            )
            job = IngestJob(
                id=uuid4(),
                batch_id=batch.id,
                document_id=doc.id,
                generation=gen.generation,
                file_name=raw_name,
                status="queued",
                attempts=0,
                lease_until=None,
                error_code=None,
                error_message=None,
                created_at=current,
                updated_at=current,
                finished_at=None,
            )
            session.add(job)
            session.flush()
            enqueue_outbox(
                session,
                topic="document.ingest",
                subject_id=job.id,
                operation_key=f"ingest:{job.id}:g{gen.generation}",
                request_id=request_id,
                payload_ids={"job_id": str(job.id), "document_id": str(doc.id)},
                now=current,
            )
            created_jobs.append(job)

        complete_idempotency_key(
            session,
            actor_id=actor_id,
            operation="createImport",
            target_key=str(knowledge_base_id),
            request_key=idempotency_key,
            http_status=202,
            result_reference={"batch_id": str(batch.id)},
            now=current,
        )
        return _serialize_batch(batch, created_jobs)
    except Exception:
        for key in written_keys:
            try:
                storage.delete(key)
            except Exception:
                pass
        raise


def create_text_document_ingest(
    session: Session,
    storage: ObjectStorageProtocol,
    *,
    settings: RuntimeConfig,
    actor_id: UUID,
    knowledge_base_id: UUID,
    category_id: UUID | None,
    title: str,
    content: str,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a manual text document and enqueue an ingest job for chunking/indexing."""
    fingerprint = compute_request_fingerprint(
        {
            "knowledge_base_id": str(knowledge_base_id),
            "category_id": str(category_id) if category_id else None,
            "title": title,
            "content": content,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="createTextDocument",
        target_key=str(knowledge_base_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result is not None:
        return get_import_job(session, job_id=UUID(str(claim.result["job_id"])))

    current = now or datetime.now(UTC)
    payload_bytes = content.encode("utf-8")
    max_bytes = settings.upload.max_file_mb * 1024 * 1024
    if len(payload_bytes) > max_bytes:
        raise UploadLimitExceededError("Document content exceeds maximum upload size")

    storage_key = f"manual/{knowledge_base_id}/{uuid4()}/content.txt"
    stored = storage.put_bytes(storage_key, payload_bytes)
    try:
        doc, gen = create_document_record(
            session,
            knowledge_base_id=knowledge_base_id,
            category_id=category_id,
            title=title,
            source_type="manual",
            file_type="txt",
            relative_path=None,
            storage_key=stored.storage_key,
            sha256_digest=stored.sha256_digest,
            size_bytes=stored.size_bytes,
            actor_id=actor_id,
            now=current,
        )
        job = IngestJob(
            id=uuid4(),
            batch_id=None,
            document_id=doc.id,
            generation=gen.generation,
            file_name=f"{doc.title[:120]}.txt",
            status="queued",
            attempts=0,
            lease_until=None,
            error_code=None,
            error_message=None,
            created_at=current,
            updated_at=current,
            finished_at=None,
        )
        session.add(job)
        session.flush()
        enqueue_outbox(
            session,
            topic="document.ingest",
            subject_id=job.id,
            operation_key=f"ingest:{job.id}:g{gen.generation}",
            request_id=request_id,
            payload_ids={"job_id": str(job.id), "document_id": str(doc.id)},
            now=current,
        )
        result = _serialize_job(job)
        complete_idempotency_key(
            session,
            actor_id=actor_id,
            operation="createTextDocument",
            target_key=str(knowledge_base_id),
            request_key=idempotency_key,
            http_status=202,
            result_reference={"job_id": str(job.id)},
            now=current,
        )
        return result
    except Exception:
        storage.delete(storage_key)
        raise


def replace_document_upload(
    session: Session,
    storage: ObjectStorageProtocol,
    *,
    settings: RuntimeConfig,
    actor_id: UUID,
    document_id: UUID,
    expected_version: int,
    filename: str,
    stream: BinaryIO,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Upload a replacement binary for an existing document using a staged generation."""
    doc = get_document_by_id(session, document_id)
    if doc is None:
        raise ResourceNotFoundError("Document not found")

    fingerprint = compute_request_fingerprint(
        {
            "document_id": str(document_id),
            "expected_version": expected_version,
            "filename": filename,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="replaceDocument",
        target_key=str(document_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result is not None:
        return get_import_job(session, job_id=UUID(str(claim.result["job_id"])))

    if doc.version != expected_version:
        raise RevisionMismatchError("Document version mismatch")

    current = now or datetime.now(UTC)
    max_bytes = settings.upload.max_file_mb * 1024 * 1024
    raw_name = Path(filename or "upload.txt").name[:256] or "upload.txt"
    next_gen = doc.target_generation + 1
    storage_key = f"uploads/{doc.knowledge_base_id}/{doc.id}/gen{next_gen}/{raw_name}"
    file_type, digest, size_bytes = _read_head_and_store(
        storage,
        storage_key=storage_key,
        filename=raw_name,
        stream=stream,
        max_bytes=max_bytes,
    )
    try:
        gen = stage_generation(
            session,
            document_id=doc.id,
            storage_key=storage_key,
            sha256_digest=digest,
            size_bytes=size_bytes,
            file_type=file_type,
            now=current,
        )
        job = IngestJob(
            id=uuid4(),
            batch_id=None,
            document_id=doc.id,
            generation=gen.generation,
            file_name=raw_name,
            status="queued",
            attempts=0,
            lease_until=None,
            error_code=None,
            error_message=None,
            created_at=current,
            updated_at=current,
            finished_at=None,
        )
        session.add(job)
        session.flush()
        enqueue_outbox(
            session,
            topic="document.ingest",
            subject_id=job.id,
            operation_key=f"ingest:{job.id}:g{gen.generation}",
            request_id=request_id,
            payload_ids={"job_id": str(job.id), "document_id": str(doc.id)},
            now=current,
        )
        result = _serialize_job(job)
        complete_idempotency_key(
            session,
            actor_id=actor_id,
            operation="replaceDocument",
            target_key=str(document_id),
            request_key=idempotency_key,
            http_status=202,
            result_reference={"job_id": str(job.id)},
            now=current,
        )
        return result
    except Exception:
        storage.delete(storage_key)
        raise


def get_import_batch(session: Session, *, batch_id: UUID) -> dict[str, Any]:
    batch = repo.get_batch_by_id(session, batch_id)
    if batch is None:
        raise ResourceNotFoundError("Import batch not found")
    jobs = repo.list_jobs_for_batch(session, batch_id)
    return _serialize_batch(batch, jobs)


def get_import_job(session: Session, *, job_id: UUID) -> dict[str, Any]:
    job = repo.get_job_by_id(session, job_id)
    if job is None:
        raise ResourceNotFoundError("Ingest job not found")
    return _serialize_job(job)


def retry_import_job(
    session: Session,
    *,
    actor_id: UUID,
    job_id: UUID,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    job = repo.get_job_by_id(session, job_id)
    if job is None:
        raise ResourceNotFoundError("Ingest job not found")

    fingerprint = compute_request_fingerprint({"job_id": str(job_id)})
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="retryImport",
        target_key=str(job_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result is not None:
        return get_import_job(session, job_id=UUID(str(claim.result["job_id"])))

    if job.status != "failed":
        fail_idempotency_key(
            session,
            actor_id=actor_id,
            operation="retryImport",
            target_key=str(job_id),
            request_key=idempotency_key,
            error_code=ErrorCode.RESOURCE_IN_USE.value,
            now=now,
        )
        raise BusinessValidationError(
            "Only failed ingest jobs can be retried",
            code=ErrorCode.RESOURCE_IN_USE,
        )

    current = now or datetime.now(UTC)
    job.status = "queued"
    job.error_code = None
    job.error_message = None
    job.lease_until = None
    job.finished_at = None
    job.updated_at = current
    enqueue_outbox(
        session,
        topic="document.ingest",
        subject_id=job.id,
        operation_key=f"ingest:{job.id}:retry:{job.attempts + 1}",
        request_id=request_id,
        payload_ids={"job_id": str(job.id), "document_id": str(job.document_id)},
        now=current,
    )
    result = _serialize_job(job)
    complete_idempotency_key(
        session,
        actor_id=actor_id,
        operation="retryImport",
        target_key=str(job_id),
        request_key=idempotency_key,
        http_status=202,
        result_reference={"job_id": str(job.id)},
        now=current,
    )
    return result


def _resolve_graph_model_spec(session: Session, settings: RuntimeConfig) -> Any:
    """Resolve active LLM spec lazily without hard circular dependency on analytics."""
    try:
        from knowledge_manager.analytics.service import resolve_model_spec

        return resolve_model_spec(session, model_id=None, settings=settings, purpose="graph_extract")
    except Exception:
        from knowledge_manager.infrastructure.llm import ModelSpec

        return ModelSpec(
            provider="qwen",
            model_name="qwen3.5-plus",
            base_url=settings.env.qwen_api_base_url,
            supports_tools=True,
            supports_streaming=True,
            max_context_tokens=32768,
            max_output_tokens=2048,
        )


def process_ingest_job(
    session_factory: sessionmaker[Session],
    container: Any,
    *,
    job_id: UUID,
    lease_seconds: int = 300,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Execute one ingest job end-to-end across parsing, chunking, indexing, graph, and publish."""
    get_now = now_fn or (lambda: datetime.now(UTC))

    # Step 1: Claim lease and load source payload info
    with session_factory() as session:
        job = repo.get_job_by_id(session, job_id)
        if job is None or job.status == "ready":
            return
        doc_meta = get_document_meta(session, job.document_id)
        gen = get_generation_record(session, document_id=job.document_id, generation=job.generation)
        if doc_meta is None or gen is None or not gen.source_storage_key:
            current = get_now()
            job.status = "failed"
            job.error_code = ErrorCode.RESOURCE_NOT_FOUND.value
            job.error_message = "Document source file missing"
            job.finished_at = current
            job.updated_at = current
            session.commit()
            return
        current = get_now()
        job.status = "parsing"
        job.attempts += 1
        job.lease_until = current + timedelta(seconds=lease_seconds)
        job.updated_at = current
        document_id = job.document_id
        generation = job.generation
        file_name = job.file_name
        file_type = str(doc_meta["file_type"])
        source_key = gen.source_storage_key
        session.commit()

    try:
        # Step 2: Read raw file & parse outside long DB transaction
        with container.storage.open_stream(source_key) as stream:
            raw_bytes = stream.read()
        parsed = parse_document_bytes(
            file_type,  # type: ignore[arg-type]
            raw_bytes,
            filename=file_name,
            max_pdf_pages=container.settings.upload.max_pdf_pages,
        )

        # Step 3: Save extracted image assets & run OCR/VL if enabled
        with session_factory() as session:
            job = repo.get_job_by_id(session, job_id)
            if job is not None:
                job.status = "chunking"
                job.lease_until = get_now() + timedelta(seconds=lease_seconds)
                job.updated_at = get_now()
            asset_pairs: list[tuple[Any, UUID]] = []
            for idx, img in enumerate(parsed.images):
                asset_id = uuid4()
                asset_key = f"assets/{document_id}/gen{generation}/{idx}_{img.filename}"
                stored = container.storage.put_bytes(asset_key, img.data)
                create_generation_asset(
                    session,
                    asset_id=asset_id,
                    document_id=document_id,
                    generation=generation,
                    filename=img.filename,
                    content_type=img.content_type,
                    storage_key=stored.storage_key,
                    size_bytes=stored.size_bytes,
                    sha256_digest=sha256_bytes(img.data),
                    page=img.page,
                    now=get_now(),
                )
                asset_pairs.append((img, asset_id))
            session.commit()

        text_drafts = split_text_chunks(
            parsed.sections,
            chunk_size=container.settings.upload.chunk_size_chars,
            overlap=container.settings.upload.chunk_overlap_chars,
        )
        image_drafts = enrich_images_with_vision(
            asset_pairs,
            container.vision,
            timeout_seconds=container.settings.upload.ocr_request_timeout_seconds,
        )
        all_drafts: list[ChunkDraft] = [*text_drafts, *image_drafts]
        if not all_drafts:
            raise BusinessValidationError(
                "No extractable text or visual content found in document",
                code=ErrorCode.VALIDATION_ERROR,
            )

        # Step 4: Persist chunks + embeddings + optional graph evidence, then publish atomically
        with session_factory() as session:
            job = repo.get_job_by_id(session, job_id)
            if job is not None:
                job.status = "embedding"
                job.lease_until = get_now() + timedelta(seconds=lease_seconds)
                job.updated_at = get_now()
            chunk_payloads = [
                {
                    "content": d.content,
                    "content_type": d.content_type,
                    "asset_id": d.asset_id,
                    "page": d.page,
                    "section": d.section,
                    "start_offset": d.start_offset,
                    "end_offset": d.end_offset,
                    "token_count": d.token_count,
                }
                for d in all_drafts
            ]
            chunks = replace_generation_chunks(
                session,
                document_id=document_id,
                generation=generation,
                chunk_rows=chunk_payloads,
                now=get_now(),
            )
            stage_generation_index(
                session,
                container.embedding,
                document_id=document_id,
                generation=generation,
                chunks=chunks,
            )
            if job is not None:
                job.status = "indexing"
                job.updated_at = get_now()

            if container.settings.outbound_graph_extract_enabled:
                spec = _resolve_graph_model_spec(session, container.settings)
                chunk_inputs = [
                    ChunkInput(
                        document_id=document_id,
                        chunk_id=ch.id,
                        generation=generation,
                        content=ch.content,
                    )
                    for ch in chunks
                ]
                triples = extract_triples_from_chunks(
                    container.llm_factory,
                    container.settings,
                    spec,
                    chunk_inputs,
                )
                if triples:
                    stage_graph_evidence(session, container.neo4j, triples=triples)

            published = publish_generation(
                session,
                document_id=document_id,
                generation=generation,
                chunk_count=len(chunks),
                now=get_now(),
            )
            if job is not None:
                current = get_now()
                job.status = "ready" if published else "failed"
                job.lease_until = None
                job.finished_at = current
                job.updated_at = current
                if not published:
                    job.error_code = ErrorCode.REVISION_MISMATCH.value
                    job.error_message = "Generation superseded before publish"
            session.commit()
    except Exception as exc:
        err_code = getattr(getattr(exc, "code", None), "value", None) or ErrorCode.INTERNAL_ERROR.value
        err_msg = str(exc)[:400] or type(exc).__name__
        logger.warning(
            "Ingest job failed",
            extra={"extra_data": {"job_id": str(job_id), "error_code": err_code, "error_type": type(exc).__name__}},
        )
        with session_factory() as session:
            current = get_now()
            job = repo.get_job_by_id(session, job_id)
            if job is not None:
                job.status = "failed"
                job.lease_until = None
                job.error_code = str(err_code)[:64]
                job.error_message = err_msg
                job.finished_at = current
                job.updated_at = current
            mark_generation_failed(
                session,
                document_id=document_id,
                generation=generation,
                error_code=str(err_code),
                error_message=err_msg,
            )
            session.commit()
        if err_code in _NON_RETRYABLE_CODES:
            return
        return


def cleanup_obsolete_generation(
    session: Session,
    storage: ObjectStorageProtocol,
    neo4j_client: Any,
    *,
    document_id: UUID,
    generation: int,
) -> None:
    """Clean up embeddings, graph evidence, chunks/assets, and local files for an obsolete generation."""
    delete_generation_index(session, document_id=document_id, generation=generation)
    delete_graph_evidence(session, neo4j_client, document_id=document_id, generation=generation)
    keys = cleanup_generation_records(session, document_id=document_id, generation=generation)
    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            pass


def recover_stale_ingest_jobs(
    session: Session,
    *,
    max_attempts: int = 3,
    request_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """Re-enqueue running ingest jobs whose lease expired, or fail jobs past max_attempts."""
    current = now or datetime.now(UTC)
    stale = repo.find_stale_running_jobs(session, now=current, limit=100)
    recovered = 0
    for job in stale:
        if job.attempts >= max_attempts:
            job.status = "failed"
            job.lease_until = None
            job.error_code = ErrorCode.INTERNAL_ERROR.value
            job.error_message = "Worker lease expired after maximum attempts"
            job.finished_at = current
            job.updated_at = current
            mark_generation_failed(
                session,
                document_id=job.document_id,
                generation=job.generation,
                error_code=ErrorCode.INTERNAL_ERROR.value,
                error_message="Worker lease expired after maximum attempts",
            )
        else:
            job.status = "queued"
            job.lease_until = None
            job.updated_at = current
            enqueue_outbox(
                session,
                topic="document.ingest",
                subject_id=job.id,
                operation_key=f"ingest:{job.id}:recover:{job.attempts}",
                request_id=request_id,
                payload_ids={"job_id": str(job.id), "document_id": str(job.document_id)},
                now=current,
            )
        recovered += 1
    session.flush()
    return recovered
