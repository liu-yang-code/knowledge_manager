"""PostgreSQL repository queries for import_batches and ingest_jobs."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from knowledge_manager.ingest.models import ImportBatch, IngestJob


def get_batch_by_id(session: Session, batch_id: UUID) -> ImportBatch | None:
    return session.get(ImportBatch, batch_id)


def list_jobs_for_batch(session: Session, batch_id: UUID) -> list[IngestJob]:
    return list(
        session.execute(
            select(IngestJob)
            .where(IngestJob.batch_id == batch_id)
            .order_by(IngestJob.created_at.asc(), IngestJob.id.asc())
        ).scalars().all()
    )


def get_job_by_id(session: Session, job_id: UUID) -> IngestJob | None:
    return session.get(IngestJob, job_id)


def find_stale_running_jobs(
    session: Session,
    *,
    now: datetime,
    limit: int = 100,
) -> list[IngestJob]:
    active_states = ("parsing", "chunking", "embedding", "indexing")
    return list(
        session.execute(
            select(IngestJob)
            .where(
                IngestJob.status.in_(active_states),
                IngestJob.lease_until.is_not(None),
                IngestJob.lease_until < now,
            )
            .order_by(IngestJob.lease_until.asc())
            .limit(limit)
        ).scalars().all()
    )
