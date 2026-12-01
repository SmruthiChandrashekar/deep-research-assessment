"""Comparisons: one run per architecture for the same query, then an evaluation.

Runs are **sequential** by default (``COMPARISON_SEQUENTIAL=true``): only the first
run is queued, and each run that ends starts the next. Free tiers limit tokens per
minute per model, so three architectures running at once slow each other down
and their latencies stop being comparable; one at a time, each gets the same
conditions. With ``false`` all runs are queued at once (for paid tiers).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repositories as repo
from app.db.models import Comparison, Job, ResearchQuery, ResearchRun
from app.domain.enums import ComparisonStatus, JobType
from app.domain.run_state import RunStatus, is_terminal
from app.guardrails.base import GuardrailResult


@dataclass
class ComparisonCreated:
    comparison: Comparison
    runs: dict[str, ResearchRun]


async def create(
    session: AsyncSession,
    *,
    query_text: str,
    architectures: Sequence[str],
    budget: dict[str, Any],
    findings: Sequence[GuardrailResult] = (),
    request_id: str | None = None,
    traceparent: str | None = None,
    trace_id: str | None = None,
    max_attempts: int = 3,
    sequential: bool = True,
) -> ComparisonCreated:
    query = await repo.runs.create_query(session, query_text)
    comparison = await repo.comparisons.create(session, query)
    runs: dict[str, ResearchRun] = {}
    for i, name in enumerate(architectures):
        run = await repo.runs.create_run(
            session,
            query=query,
            architecture=name,
            budget=budget,
            comparison_id=comparison.id,
            trace_id=trace_id,
        )
        await repo.guardrail_events.record(session, findings, run_id=run.id, request_id=request_id)
        if i == 0 or not sequential:
            await repo.jobs.enqueue(
                session,
                JobType.RUN_RESEARCH,
                {"run_id": str(run.id)},
                traceparent=traceparent,
                max_attempts=max_attempts,
            )
        runs[name] = run
    return ComparisonCreated(comparison, runs)


@dataclass
class ComparisonView:
    comparison: Comparison
    query: str


async def get(session: AsyncSession, comparison_id: uuid.UUID) -> ComparisonView | None:
    comparison = await repo.comparisons.get(session, comparison_id)
    if comparison is None:
        return None
    text = await session.scalar(select(ResearchQuery.text).where(ResearchQuery.id == comparison.query_id))
    return ComparisonView(comparison, text or "")


async def advance(
    session: AsyncSession,
    comparison_id: uuid.UUID,
    *,
    traceparent: str | None = None,
    max_attempts: int = 3,
) -> str | None:
    """Move a comparison forward. Called whenever one of its runs ends (finished,
    failed, cancelled or given up by the reaper). Locks the comparison row, so two
    runs ending at once cannot both act.

    - A run is still active (it has a job and has not ended): nothing to do.
    - A run is waiting without a job (sequential mode): queue it, return ``"run"``.
    - Every run has ended: queue the evaluation, return ``"evaluation"``.
    """
    comparison = await repo.comparisons.get(session, comparison_id, for_update=True)
    if comparison is None or comparison.status is not ComparisonStatus.PENDING:
        return None
    runs = sorted(comparison.runs, key=lambda r: (r.created_at, str(r.id)))
    if all(is_terminal(r.status) for r in runs):
        comparison.status = ComparisonStatus.EVALUATING
        await repo.jobs.enqueue(
            session,
            JobType.EVALUATE_COMPARISON,
            {"comparison_id": str(comparison_id)},
            traceparent=traceparent,
        )
        await session.flush()
        return "evaluation"
    with_job = set(
        (
            await session.execute(
                select(Job.payload["run_id"].astext).where(
                    Job.type == JobType.RUN_RESEARCH,
                    Job.payload["run_id"].astext.in_([str(r.id) for r in runs]),
                )
            )
        ).scalars()
    )
    if any(str(r.id) in with_job and not is_terminal(r.status) for r in runs):
        return None
    waiting = next((r for r in runs if r.status is RunStatus.QUEUED and str(r.id) not in with_job), None)
    if waiting is None:
        return None
    await repo.jobs.enqueue(
        session,
        JobType.RUN_RESEARCH,
        {"run_id": str(waiting.id)},
        traceparent=traceparent,
        max_attempts=max_attempts,
    )
    await session.flush()
    return "run"
