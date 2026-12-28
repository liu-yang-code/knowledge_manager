"""Celery Beat periodic tasks and schedule configuration."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from celery import Celery, shared_task
from celery.schedules import crontab

from knowledge_manager.agent.service import reconcile_agent_runs
from knowledge_manager.analytics.service import aggregate_analytics_buckets, sweep_expired_records
from knowledge_manager.automation.service import scan_due_automations
from knowledge_manager.faq.service import mine_faq_candidates
from knowledge_manager.ingest.service import recover_stale_ingest_jobs
from knowledge_manager.infrastructure.db import session_scope
from knowledge_manager.logging_utils import bind_log_context
from knowledge_manager.outbox import enqueue_outbox, relay_pending_outbox
from knowledge_manager.workers import dispatch_task_envelope, get_worker_container


@shared_task(name="knowledge_manager.workers.beat.beat_relay_outbox")
def beat_relay_outbox() -> int:
    """Scan and relay due or lease-expired outbox messages every 5 seconds."""
    container = get_worker_container()
    from knowledge_manager.workers import celery_app

    return relay_pending_outbox(
        container.session_factory,
        lambda env: dispatch_task_envelope(celery_app, env),
    )


@shared_task(name="knowledge_manager.workers.beat.beat_recover_stale_ingest_jobs")
def beat_recover_stale_ingest_jobs() -> int:
    """Re-enqueue expired-lease ingest jobs or mark failed past max attempts."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        return recover_stale_ingest_jobs(
            session,
            max_attempts=int(container.settings.upload.parse_retry_count) + 2,
        )


@shared_task(name="knowledge_manager.workers.beat.beat_scan_due_automations")
def beat_scan_due_automations() -> int:
    """Advance due enabled automations and enqueue automation_runs via outbox."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        return scan_due_automations(session, settings=container.settings)


@shared_task(name="knowledge_manager.workers.beat.beat_reconcile_agent_runs")
def beat_reconcile_agent_runs() -> int:
    """Expire overdue pending approvals and fail stalled waiting_approval agent runs."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        return reconcile_agent_runs(session)


@shared_task(name="knowledge_manager.workers.beat.beat_aggregate_analytics")
def beat_aggregate_analytics() -> int:
    """Refresh daily analytics buckets in PostgreSQL."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        return aggregate_analytics_buckets(session)


@shared_task(name="knowledge_manager.workers.beat.beat_run_faq_mining")
def beat_run_faq_mining() -> str:
    """Run periodic de-identified FAQ candidate mining."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        job_id = mine_faq_candidates(
            session,
            embedding_client=container.embedding,
            settings=container.settings,
        )
        return str(job_id)


@shared_task(name="knowledge_manager.workers.beat.beat_sweep_retention")
def beat_sweep_retention() -> dict[str, int]:
    """Run daily retention purge over expired idempotency and audit records."""
    container = get_worker_container()
    with session_scope(container.session_factory) as session:
        return sweep_expired_records(session, settings=container.settings)


@shared_task(name="knowledge_manager.workers.beat.beat_schedule_periodic_jobs")
def beat_schedule_periodic_jobs() -> int:
    """Enqueue periodic maintenance tasks through the transactional outbox."""
    container = get_worker_container()
    now = datetime.now(UTC)
    bucket_key = now.strftime("%Y%m%d%H")
    with bind_log_context(job_bucket=bucket_key):
        with session_scope(container.session_factory) as session:
            for topic in ("analytics.aggregate", "faq.mine", "retention.sweep"):
                job_id = uuid4()
                enqueue_outbox(
                    session,
                    topic=topic,
                    subject_id=job_id,
                    operation_key=f"periodic:{topic}:{bucket_key}",
                    payload_ids={"job_id": str(job_id)},
                    now=now,
                )
    return 3


def configure_beat_schedule(celery_app: Celery) -> None:
    """Register Celery Beat periodic schedules on the Celery app."""
    celery_app.conf.beat_schedule = {
        "relay-outbox-every-5s": {
            "task": "knowledge_manager.workers.beat.beat_relay_outbox",
            "schedule": 5.0,
        },
        "recover-stale-ingest-every-60s": {
            "task": "knowledge_manager.workers.beat.beat_recover_stale_ingest_jobs",
            "schedule": 60.0,
        },
        "scan-due-automations-every-60s": {
            "task": "knowledge_manager.workers.beat.beat_scan_due_automations",
            "schedule": 60.0,
        },
        "reconcile-agent-runs-every-5m": {
            "task": "knowledge_manager.workers.beat.beat_reconcile_agent_runs",
            "schedule": 300.0,
        },
        "aggregate-analytics-every-15m": {
            "task": "knowledge_manager.workers.beat.beat_aggregate_analytics",
            "schedule": 900.0,
        },
        "faq-mining-daily-0230-utc": {
            "task": "knowledge_manager.workers.beat.beat_run_faq_mining",
            "schedule": crontab(hour=2, minute=30),
        },
        "retention-sweep-daily-0300-utc": {
            "task": "knowledge_manager.workers.beat.beat_sweep_retention",
            "schedule": crontab(hour=3, minute=0),
        },
    }


__all__ = [
    "beat_aggregate_analytics",
    "beat_reconcile_agent_runs",
    "beat_recover_stale_ingest_jobs",
    "beat_relay_outbox",
    "beat_run_faq_mining",
    "beat_scan_due_automations",
    "beat_schedule_periodic_jobs",
    "beat_sweep_retention",
    "configure_beat_schedule",
]
