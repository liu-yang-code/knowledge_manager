"""Dashboard, audit, model configuration, and runtime threshold settings API schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import AnyUrl, Field

from knowledge_manager.api.schemas.common import CitationSchema, ModelUsageSchema, StrictSchema


class CountRankSchema(StrictSchema):
    label: str
    count: int = Field(ge=0)


class LatencySummarySchema(StrictSchema):
    avg: float | None = Field(ge=0.0)
    p50: int | None = Field(ge=0)
    p90: int | None = Field(ge=0)
    p95: int | None = Field(ge=0)
    p99: int | None = Field(ge=0)


class TokenTrendPointSchema(StrictSchema):
    day: date
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class LatencyBucketPointSchema(StrictSchema):
    upper_ms: int | None = Field(ge=0)
    count: int = Field(ge=0)


class DashboardSchema(StrictSchema):
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    generated_at: datetime
    query_count: int = Field(ge=0)
    active_people: int = Field(ge=0)
    knowledge_units: int = Field(ge=0)
    faq_hit_rate: float | None = Field(ge=0.0, le=1.0)
    coverage: float | None = Field(ge=0.0, le=1.0)
    usage: ModelUsageSchema
    latency_ms: LatencySummarySchema
    frequent_questions: list[CountRankSchema]
    frequent_citations: list[CountRankSchema]
    token_trend: list[TokenTrendPointSchema]
    latency_distribution: list[LatencyBucketPointSchema]


class AuditMetadataSchema(StrictSchema):
    id: UUID
    qa_id: UUID | None = None
    actor_id: UUID
    action: str
    occurred_at: datetime
    outcome: str
    latency_ms: int | None = Field(default=None, ge=0)
    usage: ModelUsageSchema | None = None
    authorized_count: int | None = Field(default=None, ge=0)


class AuditMetadataPageSchema(StrictSchema):
    items: list[AuditMetadataSchema]
    next_cursor: str | None


class OwnerQaAuditSchema(StrictSchema):
    id: UUID
    qa_id: UUID
    conversation_id: UUID
    question: str
    occurred_at: datetime
    latency_ms: int | None = Field(ge=0)
    usage: ModelUsageSchema
    citations: list[CitationSchema]


class ModelOptionSchema(StrictSchema):
    id: UUID
    name: str = Field(min_length=1, max_length=160)
    provider: Literal["qwen", "deepseek"]
    agent_enabled: bool
    is_default: bool


class ModelConfigurationSchema(StrictSchema):
    id: UUID
    name: str = Field(min_length=1, max_length=160)
    provider: Literal["qwen", "deepseek"]
    model_name: str = Field(min_length=1, max_length=160)
    base_url: AnyUrl
    enabled: bool
    agent_enabled: bool
    is_default: bool
    version: int = Field(ge=1)


class ModelConfigurationUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    model_name: str | None = Field(default=None, min_length=1, max_length=160)
    base_url: AnyUrl | None = None
    enabled: bool | None = None
    agent_enabled: bool | None = None
    is_default: bool | None = None


class ModelConfigurationPageSchema(StrictSchema):
    items: list[ModelConfigurationSchema]
    next_cursor: str | None


class SettingsSchema(StrictSchema):
    faq_cache_enabled: bool
    faq_window_days: int = Field(ge=1, le=90)
    faq_min_frequency: int = Field(ge=1)
    faq_cluster_similarity: float = Field(ge=0.0, le=1.0)
    faq_match_similarity: float = Field(ge=0.0, le=1.0)
    gap_rerank_threshold: float = Field(ge=0.0, le=1.0)
    version: int = Field(ge=1)


class SettingsUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    faq_cache_enabled: bool | None = None
    faq_window_days: int | None = Field(default=None, ge=1, le=90)
    faq_min_frequency: int | None = Field(default=None, ge=1)
    faq_cluster_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    faq_match_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    gap_rerank_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
