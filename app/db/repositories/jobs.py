"""Enqueueing jobs. Claiming, heartbeats, retries and the reaper arrive with the
worker in Phase 5 (docs/adr/001-postgres-job-queue.md)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job
from app.domain.enums import JobType


async def enqueue(
    session: AsyncSession,
    job_type: JobType,
    payload: dict[str, Any],
    *,
    traceparent: str | None = None,
    max_attempts: int = 3,
) -> Job:
    job = Job(type=job_type, payload=payload, traceparent=traceparent, max_attempts=max_attempts)
    session.add(job)
    await session.flush()
    return job
