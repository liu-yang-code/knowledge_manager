"""Global error codes, domain exception hierarchy, and error payload builder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

RESTRICTED_NOTICE_MESSAGE: Final[str] = "部分参考资料因权限受限无法展示"


class ErrorCode(StrEnum):
    """Canonical API and SSE error codes aligned with OpenAPI v1."""

    BAD_REQUEST = "BAD_REQUEST"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    TOKEN_INVALID = "TOKEN_INVALID"
    FORBIDDEN = "FORBIDDEN"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    REVISION_MISMATCH = "REVISION_MISMATCH"
    IDEMPOTENCY_MISMATCH = "IDEMPOTENCY_MISMATCH"
    STREAM_IN_PROGRESS = "STREAM_IN_PROGRESS"
    APPROVAL_NOT_PENDING = "APPROVAL_NOT_PENDING"
    RESOURCE_IN_USE = "RESOURCE_IN_USE"
    UPLOAD_LIMIT_EXCEEDED = "UPLOAD_LIMIT_EXCEEDED"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    MODEL_CAPABILITY_UNAVAILABLE = "MODEL_CAPABILITY_UNAVAILABLE"
    OUTBOUND_POLICY_BLOCKED = "OUTBOUND_POLICY_BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    DEPENDENCY_NOT_READY = "DEPENDENCY_NOT_READY"
    UPSTREAM_MODEL_ERROR = "UPSTREAM_MODEL_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True, slots=True)
class ErrorDetailItem:
    """Single structured field error detail."""

    field: str | None
    reason: str


class DomainError(Exception):
    """Base domain exception mapped to structured HTTP/SSE error responses."""

    def __init__(
        self,
        code: ErrorCode,
        http_status: int,
        message: str,
        *,
        details: Sequence[ErrorDetailItem] = (),
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message
        self.details: tuple[ErrorDetailItem, ...] = tuple(details)
        self.extra: dict[str, Any] = dict(extra) if extra is not None else {}


class ConfigurationError(DomainError):
    def __init__(self, message: str, *, details: Sequence[ErrorDetailItem] = ()) -> None:
        super().__init__(ErrorCode.INTERNAL_ERROR, 500, message, details=details)


class AuthenticationError(DomainError):
    def __init__(
        self,
        message: str = "Authentication required",
        *,
        code: ErrorCode = ErrorCode.AUTH_REQUIRED,
    ) -> None:
        super().__init__(code, 401, message)


class PermissionDeniedError(DomainError):
    def __init__(self, message: str = "Permission denied") -> None:
        super().__init__(ErrorCode.FORBIDDEN, 403, message)


class ResourceNotFoundError(DomainError):
    def __init__(self, message: str = "Resource not found") -> None:
        super().__init__(ErrorCode.RESOURCE_NOT_FOUND, 404, message)


class RevisionMismatchError(DomainError):
    def __init__(self, message: str = "Revision mismatch") -> None:
        super().__init__(ErrorCode.REVISION_MISMATCH, 409, message)


class IdempotencyMismatchError(DomainError):
    def __init__(self, message: str = "Idempotency key reused with different request payload") -> None:
        super().__init__(ErrorCode.IDEMPOTENCY_MISMATCH, 409, message)


class StreamInProgressError(DomainError):
    def __init__(self, qa_id: UUID, message: str = "Stream already in progress for this idempotency key") -> None:
        super().__init__(
            ErrorCode.STREAM_IN_PROGRESS,
            409,
            message,
            extra={"qa_id": str(qa_id)},
        )
        self.qa_id = qa_id


class ConflictError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.RESOURCE_IN_USE,
    ) -> None:
        super().__init__(code, 409, message)


class UploadLimitExceededError(DomainError):
    def __init__(self, message: str = "Upload limit exceeded") -> None:
        super().__init__(ErrorCode.UPLOAD_LIMIT_EXCEEDED, 413, message)


class BusinessValidationError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.VALIDATION_ERROR,
        details: Sequence[ErrorDetailItem] = (),
    ) -> None:
        super().__init__(code, 422, message, details=details)


class RateLimitedError(DomainError):
    def __init__(self, message: str = "Rate limit exceeded") -> None:
        super().__init__(ErrorCode.RATE_LIMITED, 429, message)


class DependencyNotReadyError(DomainError):
    def __init__(self, message: str = "Required dependency is not ready") -> None:
        super().__init__(ErrorCode.DEPENDENCY_NOT_READY, 503, message)


class UpstreamModelError(DomainError):
    def __init__(self, message: str = "Upstream model request failed") -> None:
        super().__init__(ErrorCode.UPSTREAM_MODEL_ERROR, 502, message)


class UpstreamRerankError(Exception):
    """Internal rerank adapter error caught by retrieval fusion to trigger RRF fallback."""


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    code: ErrorCode
    message: str
    request_id: str
    details: tuple[ErrorDetailItem, ...] = field(default_factory=tuple)


def build_error_payload(
    code: ErrorCode,
    message: str,
    request_id: str,
    details: Sequence[ErrorDetailItem] = (),
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an error JSON dict matching the OpenAPI Error schema."""
    error_obj: dict[str, Any] = {
        "code": str(code),
        "message": message,
    }
    if details:
        error_obj["details"] = [
            {"field": item.field, "reason": item.reason} if item.field is not None else {"reason": item.reason}
            for item in details
        ]
    if extra:
        error_obj.update(extra)
    return {
        "error": error_obj,
        "request_id": request_id,
    }
