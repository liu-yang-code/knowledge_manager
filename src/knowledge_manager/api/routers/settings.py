"""Model options, model configurations, and runtime threshold settings router."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.analytics import (
    get_runtime_settings,
    list_available_models,
    list_model_configurations,
    record_operation_audit,
    update_model_configuration,
    update_runtime_settings,
)
from knowledge_manager.api.deps import (
    get_container,
    get_db_session,
    get_request_id,
    require_permission_dep,
)
from knowledge_manager.api.responses import to_json_response
from knowledge_manager.api.schemas import (
    ModelConfigurationPageSchema,
    ModelConfigurationSchema,
    ModelConfigurationUpdateSchema,
    ModelOptionSchema,
    SettingsSchema,
    SettingsUpdateSchema,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Settings"])

_CHAT_USE = require_permission_dep("chat.use")
_SETTINGS_MANAGE = require_permission_dep("settings.manage")


def _to_model_config_schema(item: dict[str, Any]) -> ModelConfigurationSchema:
    return ModelConfigurationSchema(
        id=item["id"],
        name=item["name"],
        provider=item["provider"],
        model_name=item["model_name"],
        base_url=item["base_url"],
        enabled=bool(item["enabled"]),
        agent_enabled=bool(item["agent_enabled"]),
        is_default=bool(item["is_default"]),
        version=int(item["version"]),
    )


@router.get("/models", operation_id="listModels", response_model=list[ModelOptionSchema])
def list_models_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    items = list_available_models(session, settings=container.settings)
    session.commit()
    return to_json_response([ModelOptionSchema(**item) for item in items])


@router.get(
    "/settings/models",
    operation_id="listModelConfigurations",
    response_model=ModelConfigurationPageSchema,
)
def list_model_configurations_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _principal: Annotated[Principal, Depends(_SETTINGS_MANAGE)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    page = list_model_configurations(session, settings=container.settings, cursor=cursor, limit=limit)
    session.commit()
    return to_json_response(
        ModelConfigurationPageSchema(
            items=[_to_model_config_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.patch(
    "/settings/models/{model_id}",
    operation_id="updateModelConfiguration",
    response_model=ModelConfigurationSchema,
)
def update_model_configuration_endpoint(
    model_id: UUID,
    payload: ModelConfigurationUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_SETTINGS_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_model_configuration(
        session,
        settings=container.settings,
        model_id=model_id,
        expected_version=payload.expected_version,
        name=payload.name,
        model_name=payload.model_name,
        base_url=str(payload.base_url) if payload.base_url is not None else None,
        enabled=payload.enabled,
        agent_enabled=payload.agent_enabled,
        is_default=payload.is_default,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="settings.model_update",
        outcome="success",
        resource_type="model_config",
        resource_id=model_id,
        request_id=request_id,
    )
    session.commit()
    return to_json_response(_to_model_config_schema(updated))


@router.get("/settings", operation_id="getSettings", response_model=SettingsSchema)
def get_settings_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _principal: Annotated[Principal, Depends(_SETTINGS_MANAGE)],
) -> JSONResponse:
    data = get_runtime_settings(session, settings=container.settings)
    session.commit()
    return to_json_response(SettingsSchema(**data))


@router.patch("/settings", operation_id="updateSettings", response_model=SettingsSchema)
def update_settings_endpoint(
    payload: SettingsUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_SETTINGS_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> JSONResponse:
    updated = update_runtime_settings(
        session,
        expected_version=payload.expected_version,
        faq_cache_enabled=payload.faq_cache_enabled,
        faq_window_days=payload.faq_window_days,
        faq_min_frequency=payload.faq_min_frequency,
        faq_cluster_similarity=payload.faq_cluster_similarity,
        faq_match_similarity=payload.faq_match_similarity,
        gap_rerank_threshold=payload.gap_rerank_threshold,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="settings.update",
        outcome="success",
        resource_type="app_settings",
        request_id=request_id,
    )
    session.commit()
    return to_json_response(SettingsSchema(**updated))
