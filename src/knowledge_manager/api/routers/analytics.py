"""Dashboard analytics and metadata-only audit router."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from knowledge_manager.analytics import (
    get_audit_metadata,
    get_dashboard_overview,
    get_owner_qa_audit,
    list_audit_metadata,
)
from knowledge_manager.api.deps import get_container, get_db_session, require_permission_dep
from knowledge_manager.api.responses import build_citation_kwargs, to_json_response
from knowledge_manager.api.schemas import (
    AuditMetadataPageSchema,
    AuditMetadataSchema,
    CitationSchema,
    CountRankSchema,
    DashboardSchema,
    ModelUsageSchema,
    OwnerQaAuditSchema,
)
from knowledge_manager.api.schemas.analytics import (
    LatencyBucketPointSchema,
    LatencySummarySchema,
    TokenTrendPointSchema,
)
from knowledge_manager.iam import Principal
from knowledge_manager.main import AppContainer

router = APIRouter(prefix="/api/v1", tags=["Analytics"])

_ANALYTICS_READ = require_permission_dep("analytics.read")
_AUDIT_READ = require_permission_dep("audit.read")
_CHAT_USE = require_permission_dep("chat.use")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _to_audit_schema(item: dict[str, Any]) -> AuditMetadataSchema:
    kwargs: dict[str, Any] = {
        "id": item["id"],
        "qa_id": item.get("qa_id"),
        "actor_id": item["actor_id"],
        "action": item["action"],
        "occurred_at": item["occurred_at"],
        "outcome": item["outcome"],
    }
    if item.get("latency_ms") is not None:
        kwargs["latency_ms"] = int(item["latency_ms"])
    if item.get("usage") is not None:
        kwargs["usage"] = ModelUsageSchema(
            input_tokens=item["usage"].get("input_tokens"),
            output_tokens=item["usage"].get("output_tokens"),
        )
    if item.get("authorized_count") is not None:
        kwargs["authorized_count"] = int(item["authorized_count"])
    return AuditMetadataSchema(**kwargs)


@router.get("/dashboards/overview", operation_id="getDashboard", response_model=DashboardSchema)
def get_dashboard_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    _principal: Annotated[Principal, Depends(_ANALYTICS_READ)],
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
) -> JSONResponse:
    today_local = datetime.now(UTC).astimezone(_SHANGHAI_TZ).date()
    default_days = max(1, int(container.settings.app.retention.dashboard_default_days))
    resolved_to = to_date or today_local
    resolved_from = from_date or (resolved_to - timedelta(days=default_days - 1))
    data = get_dashboard_overview(session, from_date=resolved_from, to_date=resolved_to)
    schema = DashboardSchema(
        from_date=data["from"],
        to_date=data["to"],
        timezone=data["timezone"],
        generated_at=data["generated_at"],
        query_count=data["query_count"],
        active_people=data["active_people"],
        knowledge_units=data["knowledge_units"],
        faq_hit_rate=data["faq_hit_rate"],
        coverage=data["coverage"],
        usage=ModelUsageSchema(
            input_tokens=data["usage"]["input_tokens"],
            output_tokens=data["usage"]["output_tokens"],
        ),
        latency_ms=LatencySummarySchema(
            avg=data["latency_ms"]["avg"],
            p50=data["latency_ms"]["p50"],
            p90=data["latency_ms"]["p90"],
            p95=data["latency_ms"]["p95"],
            p99=data["latency_ms"]["p99"],
        ),
        frequent_questions=[CountRankSchema(**x) for x in data["frequent_questions"]],
        frequent_citations=[CountRankSchema(**x) for x in data["frequent_citations"]],
        token_trend=[TokenTrendPointSchema(**x) for x in data["token_trend"]],
        latency_distribution=[LatencyBucketPointSchema(**x) for x in data["latency_distribution"]],
    )
    return to_json_response(schema)


@router.get("/audit", operation_id="listAuditMetadata", response_model=AuditMetadataPageSchema)
def list_audit_metadata_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUDIT_READ)],
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    action: str | None = None,
) -> JSONResponse:
    page = list_audit_metadata(
        session,
        action=action,
        from_date=from_date,
        to_date=to_date,
        cursor=cursor,
        limit=limit,
    )
    return to_json_response(
        AuditMetadataPageSchema(
            items=[_to_audit_schema(x) for x in page.items],
            next_cursor=page.next_cursor,
        )
    )


@router.get("/audit/me/qa/{qa_id}", operation_id="getOwnerQaAudit", response_model=OwnerQaAuditSchema)
def get_owner_qa_audit_endpoint(
    qa_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_CHAT_USE)],
) -> JSONResponse:
    data = get_owner_qa_audit(session, principal=principal, qa_id=qa_id)
    schema = OwnerQaAuditSchema(
        id=data["id"],
        qa_id=data["qa_id"],
        conversation_id=data["conversation_id"],
        question=data["question"],
        occurred_at=data["occurred_at"],
        latency_ms=data["latency_ms"],
        usage=ModelUsageSchema(
            input_tokens=data["usage"]["input_tokens"],
            output_tokens=data["usage"]["output_tokens"],
        ),
        citations=[CitationSchema(**build_citation_kwargs(c)) for c in data["citations"]],
    )
    return to_json_response(schema)


@router.get("/audit/{audit_id}", operation_id="getAuditMetadata", response_model=AuditMetadataSchema)
def get_audit_metadata_endpoint(
    audit_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_AUDIT_READ)],
) -> JSONResponse:
    item = get_audit_metadata(session, audit_id=audit_id)
    return to_json_response(_to_audit_schema(item))
