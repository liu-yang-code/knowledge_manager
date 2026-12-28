"""Liveness and deep dependency readiness router."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status

from knowledge_manager.api.deps import get_container
from knowledge_manager.api.schemas import HealthStatusSchema
from knowledge_manager.infrastructure.db import check_database_ready
from knowledge_manager.main import AppContainer

router = APIRouter(tags=["Health"])


def _safe_ready(check_fn: Callable[[], Any]) -> bool:
    try:
        res = check_fn()
        if isinstance(res, dict):
            return bool(res.get("ok", True))
        return bool(res)
    except Exception:
        return False


@router.get("/health/live", operation_id="getLiveness", response_model=HealthStatusSchema)
def get_liveness() -> HealthStatusSchema:
    return HealthStatusSchema(status="ok")


@router.get(
    "/health/ready",
    operation_id="getReadiness",
    response_model=HealthStatusSchema,
    responses={503: {"model": HealthStatusSchema}},
)
def get_readiness(
    response: Response,
    container: Annotated[AppContainer, Depends(get_container)],
) -> HealthStatusSchema:
    checks = (
        _safe_ready(lambda: check_database_ready(container.engine)),
        _safe_ready(container.redis.ping),
        _safe_ready(container.neo4j.verify_connectivity),
        _safe_ready(container.embedding.health),
        _safe_ready(container.checkpointer_manager.check_ready),
    )
    if all(checks):
        return HealthStatusSchema(status="ok")
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthStatusSchema(status="not_ready")
