"""Authentication router with Origin enforcement and HttpOnly refresh cookie."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from knowledge_manager.analytics import record_operation_audit
from knowledge_manager.api.deps import (
    get_container,
    get_current_principal,
    get_db_session,
    get_request_id,
    validate_browser_origin,
)
from knowledge_manager.api.schemas import AccessSessionSchema, ActorSchema, LoginInputSchema
from knowledge_manager.iam import Principal, login, logout, refresh_session
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])

_REFRESH_COOKIE_NAME = "km_refresh"
_REFRESH_COOKIE_PATH = "/api/v1/auth"


def _set_no_store_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _actor_from_principal(principal: Principal) -> ActorSchema:
    return ActorSchema(
        id=principal.user_id,
        username=principal.username,
        display_name=principal.display_name,
        department_id=principal.department_id,
        permission_keys=sorted(principal.permission_keys),
    )


def _set_refresh_cookie(
    response: Response,
    *,
    token: str,
    max_age: int,
    secure: bool,
) -> None:
    response.set_cookie(
        key=_REFRESH_COOKIE_NAME,
        value=token,
        max_age=max_age,
        path=_REFRESH_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def _clear_refresh_cookie(response: Response, *, secure: bool) -> None:
    response.delete_cookie(
        key=_REFRESH_COOKIE_NAME,
        path=_REFRESH_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=secure,
    )


@router.post("/login", operation_id="login", response_model=AccessSessionSchema)
def login_endpoint(
    payload: LoginInputSchema,
    response: Response,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _origin: Annotated[str | None, Depends(validate_browser_origin)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> AccessSessionSchema:
    result = login(
        session,
        settings=container.settings,
        username=payload.username,
        password=payload.password,
    )
    record_operation_audit(
        session,
        actor_id=result.principal.user_id,
        action="auth.login",
        resource_type="auth_session",
        resource_id=result.principal.session_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    _set_no_store_headers(response)
    _set_refresh_cookie(
        response,
        token=result.refresh_token,
        max_age=container.settings.auth.refresh_token_ttl_seconds,
        secure=container.settings.app_env not in ("local", "test"),
    )
    return AccessSessionSchema(
        access_token=result.access_token,
        token_type="Bearer",
        expires_in=result.expires_in,
        user=_actor_from_principal(result.principal),
    )


@router.post("/refresh", operation_id="refreshSession", response_model=AccessSessionSchema)
def refresh_session_endpoint(
    request: Request,
    response: Response,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _origin: Annotated[str | None, Depends(validate_browser_origin)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> AccessSessionSchema:
    raw_refresh = request.cookies.get(_REFRESH_COOKIE_NAME) or ""
    result = refresh_session(
        session,
        settings=container.settings,
        raw_refresh_token=raw_refresh,
    )
    record_operation_audit(
        session,
        actor_id=result.principal.user_id,
        action="auth.refresh",
        resource_type="auth_session",
        resource_id=result.principal.session_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    _set_no_store_headers(response)
    _set_refresh_cookie(
        response,
        token=result.refresh_token,
        max_age=container.settings.auth.refresh_token_ttl_seconds,
        secure=container.settings.app_env not in ("local", "test"),
    )
    return AccessSessionSchema(
        access_token=result.access_token,
        token_type="Bearer",
        expires_in=result.expires_in,
        user=_actor_from_principal(result.principal),
    )


@router.post("/logout", operation_id="logout", status_code=status.HTTP_204_NO_CONTENT)
def logout_endpoint(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(get_current_principal)],
    _origin: Annotated[str | None, Depends(validate_browser_origin)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Response:
    raw_refresh = request.cookies.get(_REFRESH_COOKIE_NAME)
    logout(session, raw_refresh_token=raw_refresh, principal=principal)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="auth.logout",
        resource_type="auth_session",
        resource_id=principal.session_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    _set_no_store_headers(resp)
    _clear_refresh_cookie(resp, secure=container.settings.app_env not in ("local", "test"))
    return resp


@router.get("/me", operation_id="getCurrentUser", response_model=ActorSchema)
def get_current_user_endpoint(
    response: Response,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> ActorSchema:
    _set_no_store_headers(response)
    return _actor_from_principal(principal)
