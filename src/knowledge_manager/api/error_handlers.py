"""Central HTTP exception handlers mapping domain/validation errors to OpenAPI Error."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from knowledge_manager.errors import DomainError, ErrorCode, ErrorDetailItem, build_error_payload

logger = logging.getLogger(__name__)


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", ""))


def _pydantic_errors_to_details(errors: list[Any]) -> list[ErrorDetailItem]:
    items: list[ErrorDetailItem] = []
    for err in errors:
        loc = err.get("loc") or ()
        field_parts = [str(part) for part in loc if part not in ("body", "query", "path", "header")]
        field_name = ".".join(field_parts) if field_parts else None
        reason = str(err.get("msg") or "Validation failed")
        items.append(ErrorDetailItem(field=field_name, reason=reason))
    return items


def register_exception_handlers(app: FastAPI) -> None:
    """Register canonical FastAPI exception handlers returning Error JSON."""

    @app.exception_handler(DomainError)
    async def _handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        payload = build_error_payload(
            exc.code,
            exc.message,
            _request_id(request),
            details=exc.details,
            extra=exc.extra,
        )
        return JSONResponse(status_code=exc.http_status, content=payload)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = _pydantic_errors_to_details(list(exc.errors()))
        payload = build_error_payload(
            ErrorCode.VALIDATION_ERROR,
            "Request validation failed",
            _request_id(request),
            details=details,
        )
        return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content=payload)

    @app.exception_handler(ValidationError)
    async def _handle_pydantic_validation(request: Request, exc: ValidationError) -> JSONResponse:
        details = _pydantic_errors_to_details(list(exc.errors()))
        payload = build_error_payload(
            ErrorCode.VALIDATION_ERROR,
            "Payload validation failed",
            _request_id(request),
            details=details,
        )
        return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content=payload)

    @app.exception_handler(HTTPException)
    async def _handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        code = ErrorCode.BAD_REQUEST
        if exc.status_code == 401:
            code = ErrorCode.AUTH_REQUIRED
        elif exc.status_code == 403:
            code = ErrorCode.FORBIDDEN
        elif exc.status_code == 404:
            code = ErrorCode.RESOURCE_NOT_FOUND
        elif exc.status_code == 409:
            code = ErrorCode.RESOURCE_IN_USE
        elif exc.status_code == 413:
            code = ErrorCode.UPLOAD_LIMIT_EXCEEDED
        elif exc.status_code == 422:
            code = ErrorCode.VALIDATION_ERROR
        elif exc.status_code == 429:
            code = ErrorCode.RATE_LIMITED
        elif exc.status_code == 503:
            code = ErrorCode.DEPENDENCY_NOT_READY
        payload = build_error_payload(
            code,
            str(exc.detail or "HTTP error"),
            _request_id(request),
        )
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, type(exc).__name__)
        payload = build_error_payload(
            ErrorCode.INTERNAL_ERROR,
            "Internal server error",
            _request_id(request),
        )
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content=payload)
