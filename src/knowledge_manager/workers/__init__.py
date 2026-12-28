"""Celery application factory, worker container management, and Outbox topic dispatch."""

from __future__ import annotations

import threading
from typing import Any

from celery import Celery
from celery.signals import worker_process_shutdown

from knowledge_manager.config import RuntimeConfig, load_settings
from knowledge_manager.main import AppContainer, build_container, close_container
from knowledge_manager.outbox import TaskEnvelope

_TOPIC_TASK_MAP: dict[str, str] = {
    "document.ingest": "knowledge_manager.workers.tasks.document_ingest_task",
    "document.cleanup_generation": "knowledge_manager.workers.tasks.document_cleanup_generation_task",
    "faq.mine": "knowledge_manager.workers.tasks.faq_mine_task",
    "analytics.aggregate": "knowledge_manager.workers.tasks.analytics_aggregate_task",
    "agent.execute": "knowledge_manager.workers.tasks.agent_execute_task",
    "agent.resume": "knowledge_manager.workers.tasks.agent_resume_task",
    "automation.execute": "knowledge_manager.workers.tasks.automation_execute_task",
    "retention.sweep": "knowledge_manager.workers.tasks.retention_sweep_task",
}

_TOPIC_QUEUE_MAP: dict[str, str] = {
    "document.ingest": "ingest",
    "document.cleanup_generation": "ingest",
    "faq.mine": "faq",
    "analytics.aggregate": "analytics",
    "agent.execute": "agent",
    "agent.resume": "agent",
    "automation.execute": "automation",
    "retention.sweep": "maintenance",
}

_CONTAINER_LOCK = threading.Lock()
_WORKER_CONTAINER: AppContainer | None = None


def get_worker_container(settings: RuntimeConfig | None = None) -> AppContainer:
    """Return the process-scoped AppContainer for Celery workers (lazily initialized)."""
    global _WORKER_CONTAINER
    with _CONTAINER_LOCK:
        if _WORKER_CONTAINER is None:
            resolved = settings or load_settings()
            _WORKER_CONTAINER = build_container(resolved)
        return _WORKER_CONTAINER


def set_worker_container(container: AppContainer | None) -> None:
    """Override the worker container cleanly (primarily for unit/integration tests)."""
    global _WORKER_CONTAINER
    with _CONTAINER_LOCK:
        _WORKER_CONTAINER = container


def reset_worker_container() -> None:
    """Close and clear the cached worker container."""
    global _WORKER_CONTAINER
    with _CONTAINER_LOCK:
        if _WORKER_CONTAINER is not None:
            close_container(_WORKER_CONTAINER)
            _WORKER_CONTAINER = None


@worker_process_shutdown.connect
def _on_worker_shutdown(**_kwargs: Any) -> None:
    reset_worker_container()


def _extract_task_args(envelope: TaskEnvelope) -> list[Any]:
    payload = envelope.payload_ids
    topic = envelope.topic
    if topic == "document.ingest":
        return [str(payload.get("job_id") or envelope.subject_id)]
    if topic == "document.cleanup_generation":
        doc_id = str(payload.get("document_id") or envelope.subject_id)
        generation = int(payload.get("generation") or 0)
        return [doc_id, generation]
    if topic == "faq.mine":
        return [str(payload.get("job_id") or envelope.subject_id)]
    if topic == "analytics.aggregate":
        return [str(payload.get("job_id") or envelope.subject_id)]
    if topic == "agent.execute":
        return [str(payload.get("run_id") or envelope.subject_id)]
    if topic == "agent.resume":
        run_id = str(payload.get("run_id") or envelope.subject_id)
        approval_id = str(payload.get("approval_id") or "")
        return [run_id, approval_id]
    if topic == "automation.execute":
        return [str(payload.get("automation_run_id") or envelope.subject_id)]
    if topic == "retention.sweep":
        return [str(payload.get("job_id") or envelope.subject_id)]
    raise ValueError(f"Unsupported outbox topic: {topic}")


def dispatch_task_envelope(celery_app: Celery, envelope: TaskEnvelope) -> None:
    """Publish a minimal ID-only TaskEnvelope to the matching Celery queue."""
    task_name = _TOPIC_TASK_MAP.get(envelope.topic)
    if task_name is None:
        raise ValueError(f"Unsupported outbox topic: {envelope.topic}")
    queue = _TOPIC_QUEUE_MAP.get(envelope.topic, "default")
    args = _extract_task_args(envelope)
    headers = {"request_id": envelope.request_id} if envelope.request_id else None
    celery_app.send_task(task_name, args=args, queue=queue, headers=headers)


def create_celery_app(settings: RuntimeConfig | None = None) -> Celery:
    """Build and configure the Celery application for workers and beat."""
    resolved = settings or load_settings()
    redis_url = resolved.env.redis_url

    app = Celery("knowledge_manager", broker=redis_url, backend=redis_url)
    app.conf.update(
        timezone="UTC",
        enable_utc=True,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_default_queue="default",
        task_routes={
            "knowledge_manager.workers.tasks.document_ingest_task": {"queue": "ingest"},
            "knowledge_manager.workers.tasks.document_cleanup_generation_task": {"queue": "ingest"},
            "knowledge_manager.workers.tasks.faq_mine_task": {"queue": "faq"},
            "knowledge_manager.workers.tasks.analytics_aggregate_task": {"queue": "analytics"},
            "knowledge_manager.workers.tasks.agent_execute_task": {"queue": "agent"},
            "knowledge_manager.workers.tasks.agent_resume_task": {"queue": "agent"},
            "knowledge_manager.workers.tasks.automation_execute_task": {"queue": "automation"},
            "knowledge_manager.workers.tasks.retention_sweep_task": {"queue": "maintenance"},
        },
        include=[
            "knowledge_manager.workers.tasks",
            "knowledge_manager.workers.beat",
        ],
    )

    from knowledge_manager.workers.beat import configure_beat_schedule

    configure_beat_schedule(app)
    return app


celery_app = create_celery_app()


__all__ = [
    "celery_app",
    "create_celery_app",
    "dispatch_task_envelope",
    "get_worker_container",
    "reset_worker_container",
    "set_worker_container",
]
