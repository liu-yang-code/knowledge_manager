"""Agent run, HITL approval, and automation API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from knowledge_manager.api.schemas.common import ModelUsageSchema, ScopeSchema, StrictSchema

RunStateLiteral = Literal["queued", "running", "waiting_approval", "completed", "failed", "cancelled"]
ApprovalStateLiteral = Literal["pending", "approved", "rejected", "expired"]


class AgentInputSchema(StrictSchema):
    prompt: str = Field(min_length=1, max_length=16000)
    model_id: UUID | None = None
    scope: ScopeSchema
    conversation_id: UUID | None = None


class AgentRunSchema(StrictSchema):
    id: UUID
    status: RunStateLiteral
    version: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime
    model_id: UUID | None = None
    result: str | None = None
    usage: ModelUsageSchema | None = None
    error_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    needs_reconciliation: bool


class AgentRunPageSchema(StrictSchema):
    items: list[AgentRunSchema]
    next_cursor: str | None


class ApprovalSchema(StrictSchema):
    id: UUID
    run_id: UUID
    operation: str = Field(min_length=1, max_length=160)
    risk: Literal["write", "destructive"]
    target_summary: str
    expires_at: datetime
    status: ApprovalStateLiteral
    version: int = Field(ge=1)


class ApprovalDecisionSchema(StrictSchema):
    decision: Literal["approve", "reject"]
    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=300)


class ApprovalPageSchema(StrictSchema):
    items: list[ApprovalSchema]
    next_cursor: str | None


class AutomationTaskChatSchema(StrictSchema):
    type: Literal["chat"]
    question: str = Field(min_length=1, max_length=16000)
    scope: ScopeSchema
    model_id: UUID | None = None


class AutomationTaskAgentSchema(StrictSchema):
    type: Literal["agent"]
    prompt: str = Field(min_length=1, max_length=16000)
    scope: ScopeSchema
    model_id: UUID | None = None


AutomationTaskSchema = Annotated[AutomationTaskChatSchema | AutomationTaskAgentSchema, Field(discriminator="type")]


class AutomationScheduleOnceSchema(StrictSchema):
    type: Literal["once"]
    run_at: datetime


class AutomationScheduleCronSchema(StrictSchema):
    type: Literal["cron"]
    expression: str = Field(min_length=1, max_length=100)
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"


AutomationScheduleSchema = Annotated[AutomationScheduleOnceSchema | AutomationScheduleCronSchema, Field(discriminator="type")]


class AutomationInputSchema(StrictSchema):
    name: str = Field(min_length=1, max_length=160)
    schedule: AutomationScheduleSchema
    task: AutomationTaskSchema


class AutomationUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    schedule: AutomationScheduleSchema | None = None
    task: AutomationTaskSchema | None = None


class AutomationSchema(StrictSchema):
    id: UUID
    creator_id: UUID
    name: str = Field(min_length=1, max_length=160)
    schedule: AutomationScheduleSchema
    task: AutomationTaskSchema
    state: Literal["enabled", "paused", "completed"]
    next_run_at: datetime | None
    version: int = Field(ge=1)


class AutomationPageSchema(StrictSchema):
    items: list[AutomationSchema]
    next_cursor: str | None


class AutomationRunSchema(StrictSchema):
    id: UUID
    automation_id: UUID
    status: RunStateLiteral
    scheduled_at: datetime | None
    qa_id: UUID | None = None
    agent_run_id: UUID | None = None
    created_at: datetime
    result: str | None = None
    error_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    version: int = Field(ge=1)


class AutomationRunPageSchema(StrictSchema):
    items: list[AutomationRunSchema]
    next_cursor: str | None
