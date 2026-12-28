"""ORM models owned exclusively by the Analytics and Settings domain (5 tables)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Boolean, Date, DateTime, Float, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from knowledge_manager.infrastructure.db import Base, JSONDict


class QaAuditLog(Base):
    __tablename__ = "qa_audit_logs"
    __table_args__ = (
        Index("ix_qa_audit_logs_occurred_at", "occurred_at"),
        Index("ix_qa_audit_logs_actor_occurred", "actor_id", "occurred_at"),
        Index("ix_qa_audit_logs_norm_q", "normalized_question"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    qa_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, unique=True)
    conversation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    department_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    normalized_question: Mapped[str] = mapped_column(String(512), nullable=False)
    representative_question: Mapped[str] = mapped_column(String(512), nullable=False)
    answer_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    has_restricted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ranking_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    max_rerank_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False, default="completed")
    authorized_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OperationAuditLog(Base):
    __tablename__ = "operation_audit_logs"
    __table_args__ = (
        Index("ix_operation_audit_logs_occurred", "occurred_at", "id"),
        Index("ix_operation_audit_logs_action_occurred", "action", "occurred_at"),
        Index("ix_operation_audit_logs_actor_occurred", "actor_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    qa_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    actor_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    authorized_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONDict, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AnalyticsBucket(Base):
    __tablename__ = "analytics_buckets"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    bucket_date: Mapped[date] = mapped_column(Date, nullable=False, unique=True)
    query_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_people: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    faq_hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    covered_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    p50_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    p90_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    p95_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    p99_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ModelConfig(Base):
    __tablename__ = "model_configs"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_name: Mapped[str] = mapped_column(String(160), nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    agent_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    supports_tools: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    supports_streaming: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    max_context_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=32768)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=4096)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AppSettings(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    faq_cache_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    faq_window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    faq_min_frequency: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    faq_cluster_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.85)
    faq_match_similarity: Mapped[float] = mapped_column(Float, nullable=False, default=0.90)
    gap_rerank_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.30)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
