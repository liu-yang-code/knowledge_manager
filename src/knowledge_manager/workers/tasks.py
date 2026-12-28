"""ID-only Celery task handlers delegating directly to domain service entrypoints."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from celery import shared_task

from knowledge_manager.agent.service import execute_agent_run, resume_agent_run
from knowledge_manager.analytics.service import aggregate_analytics_buckets, sweep_expired_records
from knowledge_manager.automation.service import execute_automation_run
from knowledge_manager.faq.service import mine_faq_candidates
from knowledge_manager.ingest.service import cleanup_obsolete_generation, process_ingest_job
from knowledge_manager.infrastructure.db import session_scope
from knowledge_manager.logging_utils import bind_log_context
from knowledge_manager.workers import get_worker_container


def _current_request_id(task: Any) -> str | None:
    req = getattr(task, "request", None)
    if req is None:
        return None
    headers = getattr(req, "headers", None) or {}
    val = headers.get("request_id")
    return str(val) if val else None


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.document_ingest_task",
)
def document_ingest_task(self: Any, job_id: str) -> None:
    """Process one ingest job by ID (parse, chunk, embed, index, graph, publish)."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, job_id=job_id):
        process_ingest_job(container.session_factory, container, job_id=UUID(job_id))


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.document_cleanup_generation_task",
)
def document_cleanup_generation_task(self: Any, document_id: str, generation: int) -> None:
    """Clean up obsolete generation embeddings, graph triples, chunks, and files."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, document_id=document_id, generation=generation):
        with session_scope(container.session_factory) as session:
            cleanup_obsolete_generation(
                session,
                container.storage,
                container.neo4j,
                document_id=UUID(document_id),
                generation=int(generation),
            )


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.faq_mine_task",
)
def faq_mine_task(self: Any, job_id: str) -> None:
    """Run FAQ clustering & candidate mining for a queued FaqMiningJob ID."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    parsed_job_id = UUID(job_id) if job_id else None
    with bind_log_context(request_id=req_id, job_id=job_id):
        with session_scope(container.session_factory) as session:
            mine_faq_candidates(
                session,
                embedding_client=container.embedding,
                settings=container.settings,
                job_id=parsed_job_id,
            )


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.analytics_aggregate_task",
)
def analytics_aggregate_task(self: Any, job_id: str) -> None:
    """Refresh pre-aggregated daily analytics buckets (Asia/Shanghai timezone)."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, job_id=job_id):
        with session_scope(container.session_factory) as session:
            aggregate_analytics_buckets(session)


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.agent_execute_task",
)
def agent_execute_task(self: Any, agent_run_id: str) -> None:
    """Execute a queued AgentRun through the durable LangGraph state machine."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, agent_run_id=agent_run_id):
        execute_agent_run(container.session_factory, container, run_id=UUID(agent_run_id))


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.agent_resume_task",
)
def agent_resume_task(self: Any, agent_run_id: str, approval_id: str) -> None:
    """Resume a waiting AgentRun after human approval or rejection decision."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    parsed_approval = UUID(approval_id) if approval_id else None
    with bind_log_context(request_id=req_id, agent_run_id=agent_run_id, approval_id=approval_id):
        resume_agent_run(
            container.session_factory,
            container,
            run_id=UUID(agent_run_id),
            approval_id=parsed_approval,
        )


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.automation_execute_task",
)
def automation_execute_task(self: Any, automation_run_id: str) -> None:
    """Execute a scheduled or manual AutomationRun by ID."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, automation_run_id=automation_run_id):
        execute_automation_run(
            container.session_factory,
            container,
            automation_run_id=UUID(automation_run_id),
        )


@shared_task(
    bind=True,
    name="knowledge_manager.workers.tasks.retention_sweep_task",
)
def retention_sweep_task(self: Any, job_id: str) -> None:
    """Purge expired idempotency ledgers and old audit records per retention policy."""
    container = get_worker_container()
    req_id = _current_request_id(self)
    with bind_log_context(request_id=req_id, job_id=job_id):
        with session_scope(container.session_factory) as session:
            sweep_expired_records(session, settings=container.settings)


__all__ = [
    "agent_execute_task",
    "agent_resume_task",
    "analytics_aggregate_task",
    "automation_execute_task",
    "document_cleanup_generation_task",
    "document_ingest_task",
    "faq_mine_task",
    "retention_sweep_task",
]
