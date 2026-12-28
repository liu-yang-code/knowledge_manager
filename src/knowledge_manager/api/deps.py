"""API dependencies: container access, session lifecycle, Principal auth, Origin validation."""

from __future__ import annotations

import re
from collections.abc import Callable, Generator
from typing import Annotated
from urllib.parse import urlparse
from uuid import UUID

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from knowledge_manager.errors import AuthenticationError, ErrorCode, PermissionDeniedError
from knowledge_manager.iam import Principal, authenticate_request, check_permission
from knowledge_manager.main import AppContainer

_IDEMPOTENCY_KEY_RE = re.compile(r"^[!-~]+$")

_BEARER_SCHEME = HTTPBearer(auto_error=False)


def get_container(request: Request) -> AppContainer:
    container = getattr(request.app.state, "container", None)
    if container is None:
        raise RuntimeError("AppContainer is not initialized on app.state.container")
    return container


def get_db_session(
    container: Annotated[AppContainer, Depends(get_container)],
) -> Generator[Session, None, None]:
    session = container.session_factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", ""))


def get_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return None


def validate_browser_origin(
    request: Request,
    container: Annotated[AppContainer, Depends(get_container)],
) -> str | None:
    """Validate Origin (or Referer fallback) against configured allowed_origins for cookie auth."""
    origin = request.headers.get("Origin")
    if not origin:
        referer = request.headers.get("Referer")
        if referer:
            parsed = urlparse(referer)
            if parsed.scheme and parsed.netloc:
                origin = f"{parsed.scheme}://{parsed.netloc}"
    if not origin or origin not in container.settings.auth.allowed_origins:
        raise PermissionDeniedError("Origin header missing or not allowed")
    return origin


def get_current_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_SCHEME)],
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> Principal:
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise AuthenticationError("Authentication required", code=ErrorCode.AUTH_REQUIRED)
    return authenticate_request(
        session,
        access_token=credentials.credentials,
        settings=container.settings,
    )


def require_permission_dep(permission_key: str) -> Callable[..., Principal]:
    """Return a FastAPI dependency requiring both authentication and a function permission."""

    def _dependency(
        principal: Annotated[Principal, Depends(get_current_principal)],
    ) -> Principal:
        if not check_permission(principal, permission_key):
            raise PermissionDeniedError(f"Missing required permission: {permission_key}")
        return principal

    return _dependency


def require_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if not idempotency_key or not idempotency_key.strip():
        from knowledge_manager.errors import BusinessValidationError, ErrorDetailItem

        raise BusinessValidationError(
            "Idempotency-Key header is required",
            code=ErrorCode.BAD_REQUEST,
            details=[ErrorDetailItem(field="Idempotency-Key", reason="Header is required and must be non-empty")],
        )
    key = idempotency_key.strip()
    if len(key) > 128 or not _IDEMPOTENCY_KEY_RE.match(key):
        from knowledge_manager.errors import BusinessValidationError, ErrorDetailItem

        raise BusinessValidationError(
            "Idempotency-Key must be 1..128 printable ASCII characters",
            code=ErrorCode.VALIDATION_ERROR,
            details=[ErrorDetailItem(field="Idempotency-Key", reason="pattern ^[!-~]+$, maxLength 128")],
        )
    return key


def parse_uuid_str(value: str | UUID) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))
