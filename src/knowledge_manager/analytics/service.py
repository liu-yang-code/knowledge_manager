"""Analytics, metadata-only audit, model configurations, runtime settings, and retention sweeps."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from knowledge_manager.analytics import repository as repo
from knowledge_manager.analytics.models import (
    AnalyticsBucket,
    AppSettings,
    ModelConfig,
    OperationAuditLog,
    QaAuditLog,
)
from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import BusinessValidationError, ErrorCode, ResourceNotFoundError, RevisionMismatchError
from knowledge_manager.iam import Principal
from knowledge_manager.idempotency import purge_expired_idempotency
from knowledge_manager.infrastructure.llm import ChatModelFactory, ModelSpec
from knowledge_manager.infrastructure.text_norm import normalize_question_text
from knowledge_manager.knowledge.models import Document
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_V1_PROVIDERS: tuple[str, ...] = ("qwen", "deepseek")
_LATENCY_BUCKET_UPPERS: tuple[int | None, ...] = (200, 500, 1000, 2000, 5000, None)


@dataclass(frozen=True, slots=True)
class ModelConfigInfo:
    id: UUID
    name: str
    provider: str
    model_name: str
    base_url: str
    enabled: bool
    agent_enabled: bool
    is_default: bool
    version: int

    def to_option_dict(self) -> dict[str, Any]:
        return {"id": str(self.id), "name": self.name, "provider": self.provider, "agent_enabled": self.agent_enabled, "is_default": self.is_default}

    def to_config_dict(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, UUID) else v) for k, v in {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "model_name": self.model_name,
            "base_url": self.base_url,
            "enabled": self.enabled,
            "agent_enabled": self.agent_enabled,
            "is_default": self.is_default,
            "version": self.version,
        }.items()}


@dataclass(frozen=True, slots=True)
class RuntimeThresholdSettings:
    faq_cache_enabled: bool
    faq_window_days: int
    faq_min_frequency: int
    faq_cluster_similarity: float
    faq_match_similarity: float
    gap_rerank_threshold: float
    version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "faq_cache_enabled": self.faq_cache_enabled,
            "faq_window_days": self.faq_window_days,
            "faq_min_frequency": self.faq_min_frequency,
            "faq_cluster_similarity": self.faq_cluster_similarity,
            "faq_match_similarity": self.faq_match_similarity,
            "gap_rerank_threshold": self.gap_rerank_threshold,
            "version": self.version,
        }


def _percentile_int(sorted_vals: list[int], pct: int) -> int | None:
    if not sorted_vals:
        return None
    idx = max(0, min(len(sorted_vals) - 1, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return int(sorted_vals[idx])


def _serialize_audit_metadata(row: OperationAuditLog) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "qa_id": str(row.qa_id) if row.qa_id is not None else None,
        "actor_id": str(row.actor_id),
        "action": row.action,
        "occurred_at": ensure_utc(row.occurred_at),
        "outcome": row.outcome,
    }
    if row.latency_ms is not None:
        payload["latency_ms"] = int(row.latency_ms)
    if row.input_tokens is not None or row.output_tokens is not None:
        payload["usage"] = {"input_tokens": row.input_tokens, "output_tokens": row.output_tokens}
    if row.authorized_count is not None:
        payload["authorized_count"] = int(row.authorized_count)
    return payload


def _serialize_model_config(row: ModelConfig) -> ModelConfigInfo:
    return ModelConfigInfo(
        id=row.id,
        name=row.name,
        provider=row.provider,
        model_name=row.model_name,
        base_url=row.base_url,
        enabled=row.enabled,
        agent_enabled=row.agent_enabled,
        is_default=row.is_default,
        version=row.version,
    )


def record_qa_outcome(
    session: Session,
    *,
    qa_id: UUID,
    user_id: UUID,
    department_id: UUID | None,
    conversation_id: UUID,
    question: str,
    answer_mode: str | None,
    model_provider: str | None,
    model_id: UUID | None,
    latency_ms: int | None,
    input_tokens: int | None,
    output_tokens: int | None,
    has_restricted: bool,
    ranking_mode: str | None,
    max_rerank_score: float | None,
    error_code: str | None = None,
    authorized_count: int | None = None,
    now: datetime | None = None,
) -> QaAuditLog:
    """Idempotently record QA telemetry into qa_audit_logs and metadata-only operation_audit_logs."""
    current = now or datetime.now(UTC)
    existing = repo.get_qa_audit_by_qa_id(session, qa_id)
    norm_q = normalize_question_text(question)[:512]
    rep_q = (question.strip() or norm_q)[:512]
    outcome = "failed" if error_code else "completed"
    if existing is None:
        qa_log = QaAuditLog(
            id=uuid4(),
            qa_id=qa_id,
            conversation_id=conversation_id,
            actor_id=user_id,
            department_id=department_id,
            normalized_question=norm_q,
            representative_question=rep_q,
            answer_mode=answer_mode,
            model_provider=model_provider,
            model_id=model_id,
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            has_restricted=bool(has_restricted),
            ranking_mode=ranking_mode,
            max_rerank_score=max_rerank_score,
            error_code=error_code[:64] if error_code else None,
            outcome=outcome,
            authorized_count=authorized_count,
            occurred_at=current,
        )
        session.add(qa_log)
    else:
        qa_log = existing
        qa_log.answer_mode = answer_mode
        qa_log.latency_ms = latency_ms
        qa_log.input_tokens = input_tokens
        qa_log.output_tokens = output_tokens
        qa_log.has_restricted = bool(has_restricted)
        qa_log.ranking_mode = ranking_mode
        qa_log.max_rerank_score = max_rerank_score
        qa_log.error_code = error_code[:64] if error_code else None
        qa_log.outcome = outcome
        qa_log.authorized_count = authorized_count

    op_existing = repo.get_operation_audit_by_qa_id(session, qa_id)
    if op_existing is None:
        session.add(
            OperationAuditLog(
                id=uuid4(),
                qa_id=qa_id,
                actor_id=user_id,
                action="qa.ask",
                outcome=outcome,
                resource_type="qa_run",
                resource_id=qa_id,
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                authorized_count=authorized_count,
                metadata_json={
                    "answer_mode": answer_mode,
                    "model_provider": model_provider,
                    "has_restricted": bool(has_restricted),
                },
                occurred_at=current,
                )
        )
    session.flush()
    return qa_log


def record_operation_audit(
    session: Session,
    *,
    actor_id: UUID,
    action: str,
    outcome: str,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
    qa_id: UUID | None = None,
    request_id: str | None = None,
    latency_ms: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    authorized_count: int | None = None,
    metadata_json: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> OperationAuditLog:
    """Record a metadata-only operation audit entry (never raw text, images, or secrets)."""
    current = now or datetime.now(UTC)
    meta = dict(metadata_json or {})
    if request_id:
        meta["request_id"] = str(request_id)[:128]
    row = OperationAuditLog(
        id=uuid4(),
        qa_id=qa_id,
        actor_id=actor_id,
        action=action[:64],
        outcome=outcome[:32],
        resource_type=resource_type[:64] if resource_type else None,
        resource_id=resource_id,
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        authorized_count=authorized_count,
        metadata_json=meta,
        occurred_at=current,
    )
    session.add(row)
    session.flush()
    return row


def _ensure_app_settings(session: Session, settings: RuntimeConfig) -> AppSettings:
    row = repo.get_app_settings_row(session)
    if row is not None:
        return row
    now = datetime.now(UTC)
    row = AppSettings(
        id=1,
        faq_cache_enabled=bool(settings.faq.cache_enabled),
        faq_window_days=int(settings.faq.window_days),
        faq_min_frequency=int(settings.faq.min_cluster_frequency),
        faq_cluster_similarity=float(settings.faq.cluster_similarity),
        faq_match_similarity=float(settings.faq.match_similarity),
        gap_rerank_threshold=float(settings.knowledge_gap.min_rerank_score),
        version=1,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def get_runtime_settings(session: Session, *, settings: RuntimeConfig) -> dict[str, Any]:
    row = _ensure_app_settings(session, settings)
    return RuntimeThresholdSettings(
        faq_cache_enabled=row.faq_cache_enabled,
        faq_window_days=row.faq_window_days,
        faq_min_frequency=row.faq_min_frequency,
        faq_cluster_similarity=row.faq_cluster_similarity,
        faq_match_similarity=row.faq_match_similarity,
        gap_rerank_threshold=row.gap_rerank_threshold,
        version=row.version,
    ).to_dict()


def update_runtime_settings(
    session: Session,
    *,
    expected_version: int,
    faq_cache_enabled: bool | None = None,
    faq_window_days: int | None = None,
    faq_min_frequency: int | None = None,
    faq_cluster_similarity: float | None = None,
    faq_match_similarity: float | None = None,
    gap_rerank_threshold: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    row = repo.get_app_settings_row(session)
    if row is None:
        raise ResourceNotFoundError("Runtime settings not initialized")
    if row.version != expected_version:
        raise RevisionMismatchError("Settings version mismatch")
    if faq_cache_enabled is not None:
        row.faq_cache_enabled = faq_cache_enabled
    if faq_window_days is not None:
        row.faq_window_days = faq_window_days
    if faq_min_frequency is not None:
        row.faq_min_frequency = faq_min_frequency
    if faq_cluster_similarity is not None:
        row.faq_cluster_similarity = faq_cluster_similarity
    if faq_match_similarity is not None:
        row.faq_match_similarity = faq_match_similarity
    if gap_rerank_threshold is not None:
        row.gap_rerank_threshold = gap_rerank_threshold
    row.version += 1
    row.updated_at = now or datetime.now(UTC)
    session.flush()
    return RuntimeThresholdSettings(
        faq_cache_enabled=row.faq_cache_enabled,
        faq_window_days=row.faq_window_days,
        faq_min_frequency=row.faq_min_frequency,
        faq_cluster_similarity=row.faq_cluster_similarity,
        faq_match_similarity=row.faq_match_similarity,
        gap_rerank_threshold=row.gap_rerank_threshold,
        version=row.version,
    ).to_dict()


def _ensure_default_model_configs(session: Session, settings: RuntimeConfig) -> None:
    existing = repo.list_model_configs_rows(session, providers=_V1_PROVIDERS)
    if existing:
        return
    now = datetime.now(UTC)
    session.add_all(
        [
            ModelConfig(
                id=uuid4(),
                name="Qwen Plus",
                provider="qwen",
                model_name=settings.chat.qwen_model,
                base_url=settings.env.qwen_api_base_url,
                enabled=True,
                agent_enabled=True,
                is_default=True,
                supports_tools=True,
                supports_streaming=True,
                max_context_tokens=settings.chat.max_output_tokens * 8,
                max_output_tokens=settings.chat.max_output_tokens,
                version=1,
                updated_at=now,
            ),
            ModelConfig(
                id=uuid4(),
                name="DeepSeek",
                provider="deepseek",
                model_name=settings.chat.deepseek_model,
                base_url=settings.env.deepseek_api_base_url,
                enabled=True,
                agent_enabled=True,
                is_default=False,
                supports_tools=True,
                supports_streaming=True,
                max_context_tokens=settings.chat.max_output_tokens * 8,
                max_output_tokens=settings.chat.max_output_tokens,
                version=1,
                updated_at=now,
            ),
        ]
    )
    session.flush()


def resolve_model_spec(
    session: Session,
    *,
    model_id: UUID | None = None,
    settings: RuntimeConfig,
    purpose: Literal["chat", "agent", "graph_extract"] = "chat",
) -> ModelSpec:
    _ensure_default_model_configs(session, settings)
    row: ModelConfig | None = None
    if model_id is not None:
        row = repo.get_model_config_by_id(session, model_id)
        if row is None or not row.enabled or row.provider not in _V1_PROVIDERS:
            raise BusinessValidationError(
                "Selected model is unavailable",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        if purpose == "agent" and not row.agent_enabled:
            raise BusinessValidationError(
                "Selected model does not allow agent execution",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
    else:
        row = repo.get_default_model_config(session, providers=_V1_PROVIDERS)
        if row is None:
            return ModelSpec(
                provider="qwen",
                model_name=settings.chat.qwen_model,
                base_url=settings.env.qwen_api_base_url,
                supports_tools=True,
                supports_streaming=True,
                max_context_tokens=32768,
                max_output_tokens=settings.chat.max_output_tokens,
            )
    return ModelSpec(
        provider=row.provider,  # type: ignore[arg-type]
        model_name=row.model_name,
        base_url=row.base_url,
        supports_tools=row.supports_tools,
        supports_streaming=row.supports_streaming,
        max_context_tokens=row.max_context_tokens,
        max_output_tokens=row.max_output_tokens,
    )


def list_available_models(session: Session, *, settings: RuntimeConfig) -> list[dict[str, Any]]:
    _ensure_default_model_configs(session, settings)
    rows = repo.list_model_configs_rows(session, enabled_only=True, providers=_V1_PROVIDERS)
    return [_serialize_model_config(r).to_option_dict() for r in rows]


def list_model_configurations(
    session: Session,
    *,
    settings: RuntimeConfig,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    _ensure_default_model_configs(session, settings)
    filter_hash = compute_filter_hash({"enabled_only": False})
    cursor_id: UUID | None = None
    if cursor:
        (raw_id,) = decode_cursor(cursor, filter_hash, 1)
        cursor_id = UUID(raw_id)
    rows = repo.list_model_configs_rows(session, providers=_V1_PROVIDERS, cursor_id=cursor_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda r: (r.id,), filter_hash)
    return PageResult(
        items=[_serialize_model_config(r).to_config_dict() for r in page.items],
        next_cursor=page.next_cursor,
    )


def update_model_configuration(
    session: Session,
    *,
    settings: RuntimeConfig,
    model_id: UUID,
    expected_version: int,
    name: str | None = None,
    model_name: str | None = None,
    base_url: str | None = None,
    enabled: bool | None = None,
    agent_enabled: bool | None = None,
    is_default: bool | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    row = repo.get_model_config_by_id(session, model_id)
    if row is None:
        raise ResourceNotFoundError("Model configuration not found")
    if row.version != expected_version:
        raise RevisionMismatchError("Model configuration version mismatch")
    if base_url is not None:
        ChatModelFactory(settings).validate_endpoint_url(base_url)
        row.base_url = base_url
    if name is not None:
        row.name = name
    if model_name is not None:
        row.model_name = model_name
    if enabled is not None:
        row.enabled = enabled
    if agent_enabled is not None:
        row.agent_enabled = agent_enabled
    if is_default is not None:
        if is_default:
            repo.clear_other_default_models(session, exclude_id=row.id, now=now or datetime.now(UTC))
        row.is_default = is_default
    row.version += 1
    row.updated_at = now or datetime.now(UTC)
    session.flush()
    return _serialize_model_config(row).to_config_dict()


def _parse_shanghai_day_bounds(from_date: date, to_date: date) -> tuple[datetime, datetime]:
    if to_date < from_date:
        raise BusinessValidationError("Date range 'to' must be on or after 'from'")
    start_local = datetime.combine(from_date, time.min, tzinfo=SHANGHAI_TZ)
    end_local = datetime.combine(to_date + timedelta(days=1), time.min, tzinfo=SHANGHAI_TZ)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def _count_active_knowledge_units(session: Session) -> int:
    return int(
        session.execute(
            select(func.count(Document.id)).where(Document.enabled.is_(True), Document.deleted_at.is_(None))
        ).scalar_one()
        or 0
    )


def _count_frequent_citations(session: Session, *, start_utc: datetime, end_utc: datetime, limit: int = 10) -> list[dict[str, Any]]:
    try:
        from knowledge_manager.chat.models import Message, MessageCitation, QaRun

        stmt = (
            select(MessageCitation.title, func.count(MessageCitation.id).label("c"))
            .join(Message, Message.id == MessageCitation.message_id)
            .join(QaRun, QaRun.id == Message.qa_id)
            .where(QaRun.created_at >= start_utc, QaRun.created_at < end_utc)
            .group_by(MessageCitation.title)
            .order_by(func.count(MessageCitation.id).label("c").desc(), MessageCitation.title.asc())
            .limit(limit)
        )
        rows = session.execute(stmt).all()
        return [{"label": str(r[0]), "count": int(r[1])} for r in rows]
    except Exception:
        return []


def get_dashboard_overview(
    session: Session,
    *,
    from_date: date,
    to_date: date,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    start_utc, end_utc = _parse_shanghai_day_bounds(from_date, to_date)
    rows = repo.list_qa_audit_in_range(session, start_utc=start_utc, end_utc=end_utc)
    query_count = len(rows)
    active_people = len({r.actor_id for r in rows})
    knowledge_units = _count_active_knowledge_units(session)
    faq_hits = sum(1 for r in rows if r.answer_mode == "faq")
    covered = sum(1 for r in rows if r.answer_mode in {"faq", "rag"})
    faq_hit_rate = (faq_hits / query_count) if query_count > 0 else None
    coverage = (covered / query_count) if query_count > 0 else None

    in_vals = [r.input_tokens for r in rows if r.input_tokens is not None]
    out_vals = [r.output_tokens for r in rows if r.output_tokens is not None]
    total_in: int | None = int(sum(in_vals)) if in_vals else None
    total_out: int | None = int(sum(out_vals)) if out_vals else None

    latencies = sorted(int(r.latency_ms) for r in rows if r.latency_ms is not None and r.latency_ms >= 0)
    avg_latency = (sum(latencies) / len(latencies)) if latencies else None
    latency_ms = {
        "avg": round(avg_latency, 2) if avg_latency is not None else None,
        "p50": _percentile_int(latencies, 50),
        "p90": _percentile_int(latencies, 90),
        "p95": _percentile_int(latencies, 95),
        "p99": _percentile_int(latencies, 99),
    }

    daily_tokens: dict[date, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        local_day = ensure_utc(r.occurred_at).astimezone(SHANGHAI_TZ).date()
        daily_tokens[local_day][0] += int(r.input_tokens or 0)
        daily_tokens[local_day][1] += int(r.output_tokens or 0)
    token_trend = [
        {"day": d.isoformat(), "input_tokens": daily_tokens[d][0], "output_tokens": daily_tokens[d][1]}
        for d in sorted(daily_tokens.keys())
    ]

    dist_counter: Counter[int | None] = Counter()
    for lat in latencies:
        placed = False
        for upper in _LATENCY_BUCKET_UPPERS:
            if upper is not None and lat <= upper:
                dist_counter[upper] = dist_counter[upper] + 1
                placed = True
                break
        if not placed:
            dist_counter[None] = dist_counter[None] + 1
    latency_distribution = [
        {"upper_ms": upper, "count": int(dist_counter.get(upper, 0))}
        for upper in _LATENCY_BUCKET_UPPERS
    ]

    freq_rows = repo.list_frequent_question_rows(session, start_utc=start_utc, end_utc=end_utc, limit=10)
    frequent_questions = [{"label": rep, "count": cnt} for _, rep, cnt in freq_rows]
    frequent_citations = _count_frequent_citations(session, start_utc=start_utc, end_utc=end_utc, limit=10)

    return {
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "timezone": "Asia/Shanghai",
        "generated_at": ensure_utc(current),
        "query_count": query_count,
        "active_people": active_people,
        "knowledge_units": knowledge_units,
        "faq_hit_rate": round(faq_hit_rate, 6) if faq_hit_rate is not None else None,
        "coverage": round(coverage, 6) if coverage is not None else None,
        "usage": {"input_tokens": total_in, "output_tokens": total_out},
        "latency_ms": latency_ms,
        "frequent_questions": frequent_questions,
        "frequent_citations": frequent_citations,
        "token_trend": token_trend,
        "latency_distribution": latency_distribution,
    }


def list_audit_metadata(
    session: Session,
    *,
    action: str | None = None,
    actor_id: UUID | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    if from_date is not None or to_date is not None:
        f_d = from_date or to_date
        t_d = to_date or from_date
        assert f_d is not None and t_d is not None
        start_utc, end_utc = _parse_shanghai_day_bounds(f_d, t_d)
    filter_hash = compute_filter_hash(
        {
            "action": action,
            "actor_id": actor_id,
            "from_date": from_date.isoformat() if from_date else None,
            "to_date": to_date.isoformat() if to_date else None,
        }
    )
    cursor_occurred: datetime | None = None
    cursor_id: UUID | None = None
    if cursor:
        raw_ts, raw_id = decode_cursor(cursor, filter_hash, 2)
        cursor_occurred = datetime.fromisoformat(raw_ts)
        cursor_id = UUID(raw_id)
    rows = repo.list_operation_audit_rows(
        session,
        action=action,
        actor_id=actor_id,
        start_utc=start_utc,
        end_utc=end_utc,
        cursor_occurred_at=cursor_occurred,
        cursor_id=cursor_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda r: (r.occurred_at, r.id), filter_hash)
    return PageResult(items=[_serialize_audit_metadata(r) for r in page.items], next_cursor=page.next_cursor)


def get_audit_metadata(session: Session, *, audit_id: UUID) -> dict[str, Any]:
    row = repo.get_operation_audit_by_id(session, audit_id)
    if row is None:
        raise ResourceNotFoundError("Audit log not found")
    return _serialize_audit_metadata(row)


def get_owner_qa_audit(session: Session, *, principal: Principal, qa_id: UUID) -> dict[str, Any]:
    qa_log = repo.get_qa_audit_by_qa_id(session, qa_id)
    if qa_log is None or qa_log.actor_id != principal.user_id:
        raise ResourceNotFoundError("QA audit record not found")
    row = repo.get_operation_audit_by_qa_id(session, qa_id)
    from knowledge_manager.chat.models import MessageCitation, QaRun
    from knowledge_manager.knowledge import CitationCandidate, verify_citations_access

    qa_run = session.get(QaRun, qa_log.qa_id)
    if qa_run is None:
        raise ResourceNotFoundError("QA audit record not found")
    citations_payload: list[dict[str, Any]] = []
    if qa_run.answer_message_id is not None:
        cits = list(
            session.execute(
                select(MessageCitation).where(MessageCitation.message_id == qa_run.answer_message_id).order_by(MessageCitation.ordinal.asc())
            ).scalars().all()
        )
        candidates = [
            CitationCandidate(
                document_id=c.document_id,
                chunk_id=c.chunk_id,
                generation=c.generation,
                excerpt=c.excerpt,
                location={"page": c.page, "section": c.section, "start_offset": c.start_offset, "end_offset": c.end_offset},
                asset_id=c.asset_id,
                score=c.score,
            )
            for c in cits
        ]
        authorized, _ = verify_citations_access(session, citations=candidates, principal=principal)
        kb_title_map = {c.document_id: (c.knowledge_base_id, c.title) for c in cits}
        for item in authorized:
            kb_id, doc_title = kb_title_map[item.document_id]
            loc: dict[str, Any] = {}
            for key in ("page", "section", "start_offset", "end_offset"):
                val = item.location.get(key)
                if val is not None:
                    loc[key] = int(val) if key != "section" else str(val)
            cit_dict: dict[str, Any] = {
                "document_id": str(item.document_id),
                "knowledge_base_id": str(kb_id),
                "chunk_id": str(item.chunk_id),
                "generation": int(item.generation),
                "title": (doc_title[:160] or "Document"),
                "excerpt": item.excerpt,
                "locator": loc,
            }
            if item.asset_id is not None:
                cit_dict["asset_id"] = str(item.asset_id)
            citations_payload.append(cit_dict)
    return {
        "id": str(row.id) if row is not None else str(qa_log.id),
        "qa_id": str(qa_log.qa_id),
        "conversation_id": str(qa_log.conversation_id),
        "question": qa_run.question,
        "occurred_at": ensure_utc(qa_log.occurred_at),
        "latency_ms": qa_log.latency_ms,
        "usage": {"input_tokens": qa_log.input_tokens, "output_tokens": qa_log.output_tokens},
        "citations": citations_payload,
    }


def get_deidentified_high_freq_questions(
    session: Session,
    *,
    window_days: int,
    limit: int = 200,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=max(1, int(window_days)))
    rows = repo.list_frequent_question_rows(session, start_utc=cutoff, limit=limit)
    return [
        {"normalized_question": norm, "representative_question": rep, "frequency": cnt}
        for norm, rep, cnt in rows
    ]


def aggregate_analytics_buckets(
    session: Session,
    *,
    target_date: date | None = None,
    now: datetime | None = None,
) -> int:
    current = now or datetime.now(UTC)
    day = target_date or current.astimezone(SHANGHAI_TZ).date()
    start_utc, end_utc = _parse_shanghai_day_bounds(day, day)
    rows = repo.list_qa_audit_in_range(session, start_utc=start_utc, end_utc=end_utc)
    latencies = sorted(int(r.latency_ms) for r in rows if r.latency_ms is not None and r.latency_ms >= 0)
    avg_latency = (sum(latencies) / len(latencies)) if latencies else None
    bucket = repo.get_bucket_by_date(session, day)
    if bucket is None:
        bucket = AnalyticsBucket(id=uuid4(), bucket_date=day, updated_at=current)
        session.add(bucket)
    bucket.query_count = len(rows)
    bucket.active_people = len({r.actor_id for r in rows})
    bucket.faq_hit_count = sum(1 for r in rows if r.answer_mode == "faq")
    bucket.covered_count = sum(1 for r in rows if r.answer_mode in {"faq", "rag"})
    bucket.input_tokens = sum(int(r.input_tokens or 0) for r in rows)
    bucket.output_tokens = sum(int(r.output_tokens or 0) for r in rows)
    bucket.avg_latency_ms = round(avg_latency, 2) if avg_latency is not None else None
    bucket.p50_latency_ms = _percentile_int(latencies, 50)
    bucket.p90_latency_ms = _percentile_int(latencies, 90)
    bucket.p95_latency_ms = _percentile_int(latencies, 95)
    bucket.p99_latency_ms = _percentile_int(latencies, 99)
    bucket.updated_at = current
    session.flush()
    return 1


def sweep_expired_records(
    session: Session,
    *,
    settings: RuntimeConfig,
    now: datetime | None = None,
) -> dict[str, int]:
    current = now or datetime.now(UTC)
    idem_deleted = purge_expired_idempotency(session, now=current)
    qa_cutoff = current - timedelta(days=int(settings.app.retention.qa_audit_days))
    op_cutoff = current - timedelta(days=int(settings.app.retention.operation_audit_days))
    qa_deleted = repo.purge_old_qa_audits(session, cutoff=qa_cutoff)
    op_deleted = repo.purge_old_operation_audits(session, cutoff=op_cutoff)
    session.flush()
    return {"idempotency_deleted": idem_deleted, "qa_audit_deleted": qa_deleted, "operation_audit_deleted": op_deleted}
