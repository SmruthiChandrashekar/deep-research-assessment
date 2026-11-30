"""Comparisons: one run per architecture for the same query, then an evaluation."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repositories as repo
from app.db.models import Comparison, ResearchQuery, ResearchRun
from app.domain.enums import ComparisonStatus, JobType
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
) -> ComparisonCreated:
    query = await repo.runs.create_query(session, query_text)
    comparison = await repo.comparisons.create(session, query)
    runs: dict[str, ResearchRun] = {}
    for name in architectures:
        run = await repo.runs.create_run(
            session,
            query=query,
            architecture=name,
            budget=budget,
            comparison_id=comparison.id,
            trace_id=trace_id,
        )
        await repo.guardrail_events.record(session, findings, run_id=run.id, request_id=request_id)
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


async def start_evaluation_if_ready(
    session: AsyncSession, comparison_id: uuid.UUID, *, traceparent: str | None = None
) -> bool:
    """Called whenever a run in the comparison ends. Locks the comparison row, so
    when the last two runs finish at the same moment only one enqueues the
    evaluation. Returns True if this call enqueued it."""
    comparison = await repo.comparisons.get(session, comparison_id, for_update=True)
    if comparison is None or comparison.status is not ComparisonStatus.PENDING:
        return False
    if not await repo.comparisons.all_runs_terminal(session, comparison_id):
        return False
    comparison.status = ComparisonStatus.EVALUATING
    await repo.jobs.enqueue(
        session, JobType.EVALUATE_COMPARISON, {"comparison_id": str(comparison_id)}, traceparent=traceparent
    )
    await session.flush()
    return True


async def evaluate_placeholder(session: AsyncSession, comparison_id: uuid.UUID) -> None:
    """Stand-in for the Phase 9 evaluator: closes the comparison without scores."""
    comparison = await repo.comparisons.get(session, comparison_id, for_update=True)
    if comparison is None or comparison.status is not ComparisonStatus.EVALUATING:
        return
    statuses = ", ".join(f"{r.architecture}={r.status.value}" for r in comparison.runs)
    comparison.status = ComparisonStatus.DONE
    comparison.summary = f"Placeholder: all runs finished ({statuses}). Scoring arrives in Phase 9."
    comparison.finished_at = datetime.now(UTC)
    await session.flush()
