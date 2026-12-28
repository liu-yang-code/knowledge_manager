"""Document import batches, ingest jobs, retries, and replacements router."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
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
    ImportBatchSchema,
    ImportMetadataPayloadSchema,
    IngestJobSchema,
    ReplacementMetadataSchema,
)
from knowledge_manager.errors import BusinessValidationError, ErrorCode, ErrorDetailItem
from knowledge_manager.iam import Principal
from knowledge_manager.ingest import (
    UploadFileSpec,
    create_import_batch,
    get_import_batch,
    get_import_job,
    replace_document_upload,
    retry_import_job,
)
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Ingest"])

_KB_MANAGE = require_permission_dep("knowledge.manage")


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


def _to_import_batch_schema(item: dict[str, Any]) -> ImportBatchSchema:
    return ImportBatchSchema(
        id=item["id"],
        knowledge_base_id=item["knowledge_base_id"],
        created_at=item["created_at"],
        items=[_to_ingest_job_schema(j) for j in item["items"]],
    )


@router.post(
    "/documents/imports",
    operation_id="createImport",
    response_model=ImportBatchSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_import_endpoint(
    files: Annotated[list[UploadFile], File(...)],
    metadata: Annotated[str, Form(...)],
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    parsed = ImportMetadataPayloadSchema.model_validate_json(metadata)
    if not files or len(files) != len(parsed.items):
        raise BusinessValidationError(
            "files and metadata.items must have identical non-zero length",
            code=ErrorCode.VALIDATION_ERROR,
            details=[ErrorDetailItem(field="metadata.items", reason="must match files count")],
        )
    specs = [
        UploadFileSpec(
            filename=upload.filename or f"file-{idx}",
            stream=upload.file,
            relative_path=item_meta.relative_path,
            category_id=item_meta.category_id,
        )
        for idx, (upload, item_meta) in enumerate(zip(files, parsed.items))
    ]
    batch = create_import_batch(
        session,
        container.storage,
        settings=container.settings,
        actor_id=principal.user_id,
        knowledge_base_id=parsed.knowledge_base_id,
        files=specs,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.import_batch",
        outcome="success",
        resource_type="import_batch",
        resource_id=batch["id"],
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_import_batch_schema(batch), status_code=status.HTTP_202_ACCEPTED)


@router.get("/documents/imports/{batch_id}", operation_id="getImport", response_model=ImportBatchSchema)
def get_import_endpoint(
    batch_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_KB_MANAGE)],
) -> JSONResponse:
    batch = get_import_batch(session, batch_id=batch_id)
    return to_json_response(_to_import_batch_schema(batch))


@router.get("/documents/import-jobs/{job_id}", operation_id="getImportJob", response_model=IngestJobSchema)
def get_import_job_endpoint(
    job_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_KB_MANAGE)],
) -> JSONResponse:
    job = get_import_job(session, job_id=job_id)
    return to_json_response(_to_ingest_job_schema(job))


@router.post(
    "/documents/import-jobs/{job_id}/retry",
    operation_id="retryImport",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_import_endpoint(
    job_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    job = retry_import_job(
        session,
        actor_id=principal.user_id,
        job_id=job_id,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.import_retry",
        outcome="success",
        resource_type="ingest_job",
        resource_id=job_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job), status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/documents/{document_id}/replacements",
    operation_id="replaceDocument",
    response_model=IngestJobSchema,
    status_code=status.HTTP_202_ACCEPTED,
)
def replace_document_endpoint(
    document_id: UUID,
    file: Annotated[UploadFile, File(...)],
    metadata: Annotated[str, Form(...)],
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_KB_MANAGE)],
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    parsed = ReplacementMetadataSchema.model_validate_json(metadata)
    job = replace_document_upload(
        session,
        container.storage,
        settings=container.settings,
        actor_id=principal.user_id,
        document_id=document_id,
        expected_version=parsed.expected_version,
        filename=file.filename or "replacement",
        stream=file.file,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="document.replace",
        outcome="success",
        resource_type="document",
        resource_id=document_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_ingest_job_schema(job), status_code=status.HTTP_202_ACCEPTED)
