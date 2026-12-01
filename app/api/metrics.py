"""``GET /metrics``: the API's Prometheus metrics, plus queue depth.

Queue depth is a fact about the database, not about this process, so it is read
at scrape time (one small ``GROUP BY``) instead of being tracked in memory. The
worker exposes its own metrics on ``WORKER_METRICS_PORT``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.core import metrics
from app.domain.enums import JobType

router = APIRouter(tags=["health"])

_QUEUED = text("SELECT type, count(*) AS n FROM jobs WHERE status = 'queued' GROUP BY type")


@router.get("/metrics", summary="Prometheus metrics", response_class=Response)
async def prometheus_metrics(session: Annotated[AsyncSession, Depends(get_session)]) -> Response:
    counts = {row.type: int(row.n) for row in (await session.execute(_QUEUED)).all()}
    for job_type in JobType:
        metrics.QUEUE_DEPTH.labels(job_type.value).set(counts.get(job_type.value, 0))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
