"""Postgres job queue: claim, heartbeat, complete, retry, reap
(docs/adr/001-postgres-job-queue.md).

``FOR UPDATE SKIP LOCKED`` lets any number of workers claim from one table without
ever taking the same job: a row locked by one worker is skipped, not waited on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import JobStatus, JobType

_CLAIM = text(
    """
    UPDATE jobs
       SET status = 'running', locked_by = :worker, locked_at = now(), heartbeat_at = now(),
           attempts = attempts + 1, updated_at = now()
     WHERE id = (
           SELECT id FROM jobs
            WHERE status = 'queued' AND run_after <= now()
            ORDER BY run_after, created_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1)
 RETURNING id, type, payload, traceparent, attempts, max_attempts,
           EXTRACT(EPOCH FROM (now() - run_after))::float AS waited_seconds
    """
)

_HEARTBEAT = text(
    "UPDATE jobs SET heartbeat_at = now() WHERE id = :id AND locked_by = :worker AND status = 'running'"
)

_COMPLETE = text(
    """
    UPDATE jobs SET status = 'done', locked_by = NULL, updated_at = now(), last_error = NULL
     WHERE id = :id AND locked_by = :worker
    """
)

_RETRY_OR_FAIL = text(
    """
    UPDATE jobs
       SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
           run_after = now() + make_interval(secs => :base_delay * power(2, attempts - 1)),
           locked_by = NULL, last_error = :error, updated_at = now()
     WHERE id = :id AND locked_by = :worker
 RETURNING status
    """
)

_REAP = text(
    """
    UPDATE jobs
       SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
           locked_by = NULL, last_error = 'worker heartbeat lost', updated_at = now()
     WHERE id IN (
           SELECT id FROM jobs
            WHERE status = 'running' AND heartbeat_at < now() - make_interval(secs => :stale_after)
            FOR UPDATE SKIP LOCKED)
 RETURNING id, type, payload, status
    """
)


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    type: JobType
    payload: dict[str, Any]
    traceparent: str | None
    attempts: int
    max_attempts: int
    waited_seconds: float = 0.0  # since the job became ready to run


@dataclass(frozen=True)
class ReapedJob:
    id: int
    type: JobType
    payload: dict[str, Any]
    status: JobStatus  # queued again, or failed after the last attempt


def _payload(value: Any) -> dict[str, Any]:
    data = json.loads(value) if isinstance(value, str) else value
    return dict(data)


async def claim(session: AsyncSession, worker_id: str) -> ClaimedJob | None:
    row = (await session.execute(_CLAIM, {"worker": worker_id})).one_or_none()
    if row is None:
        return None
    return ClaimedJob(
        id=row.id,
        type=JobType(row.type),
        payload=_payload(row.payload),
        traceparent=row.traceparent,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        waited_seconds=max(float(row.waited_seconds or 0.0), 0.0),
    )


async def heartbeat(session: AsyncSession, job_id: int, worker_id: str) -> bool:
    result = await session.execute(_HEARTBEAT, {"id": job_id, "worker": worker_id})
    return bool(getattr(result, "rowcount", 0))


async def complete(session: AsyncSession, job_id: int, worker_id: str) -> None:
    await session.execute(_COMPLETE, {"id": job_id, "worker": worker_id})


async def retry_or_fail(
    session: AsyncSession, job_id: int, worker_id: str, error: str, *, base_delay_seconds: float = 10.0
) -> JobStatus | None:
    """Requeue with exponential backoff (10 s, 20 s, 40 s, …) or fail after the last
    attempt. Returns the new status, or None if this worker no longer holds the job."""
    row = (
        await session.execute(
            _RETRY_OR_FAIL,
            {"id": job_id, "worker": worker_id, "error": error[:2_000], "base_delay": base_delay_seconds},
        )
    ).one_or_none()
    return JobStatus(row.status) if row else None


async def reap_stale(session: AsyncSession, stale_after_seconds: float) -> list[ReapedJob]:
    rows = (await session.execute(_REAP, {"stale_after": stale_after_seconds})).all()
    return [ReapedJob(r.id, JobType(r.type), _payload(r.payload), JobStatus(r.status)) for r in rows]
