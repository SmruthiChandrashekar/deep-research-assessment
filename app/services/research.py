"""Submitting runs and reading their status, result and trace."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repositories as repo
from app.db.models import (
    GuardrailEvent,
    Report,
    ResearchPlan,
    ResearchQuery,
    ResearchRun,
    ResearchStep,
    Source,
)
from app.domain.enums import JobType, StepStatus, StepType
from app.domain.run_state import RunStatus, is_terminal
from app.guardrails.base import GuardrailResult


@dataclass
class Submitted:
    run: ResearchRun
    created: bool  # False when an Idempotency-Key matched an earlier submission


async def submit(
    session: AsyncSession,
    *,
    query_text: str,
    architecture: str,
    budget: dict[str, Any],
    findings: Sequence[GuardrailResult] = (),
    idempotency_key: str | None = None,
    request_id: str | None = None,
    traceparent: str | None = None,
    trace_id: str | None = None,
    max_attempts: int = 3,
) -> Submitted:
    """Store query, run and job in the caller's transaction, so a run never exists
    without its job. Input-guardrail findings are stored against the new run."""
    if idempotency_key and (existing := await repo.runs.get_by_idempotency_key(session, idempotency_key)):
        return Submitted(existing, created=False)
    query = await repo.runs.create_query(session, query_text)
    run = await repo.runs.create_run(
        session,
        query=query,
        architecture=architecture,
        budget=budget,
        idempotency_key=idempotency_key,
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
    return Submitted(run, created=True)


@dataclass
class Progress:
    steps_completed: int
    searches: int
    llm_calls: int


async def progress(session: AsyncSession, run_id: uuid.UUID) -> Progress:
    finished = ResearchStep.status != StepStatus.RUNNING
    is_search = or_(ResearchStep.step_type == StepType.SEARCH, ResearchStep.name == "tool.web_search")
    row = (
        await session.execute(
            select(
                func.count().filter(finished),
                func.count().filter(and_(finished, is_search)),
                func.count().filter(and_(finished, ResearchStep.step_type == StepType.LLM_CALL)),
            ).where(ResearchStep.run_id == run_id)
        )
    ).one()
    return Progress(steps_completed=row[0], searches=row[1], llm_calls=row[2])


@dataclass
class RunResult:
    run: ResearchRun
    query: str
    report: Report | None
    sources: list[Source]


async def result(session: AsyncSession, run_id: uuid.UUID) -> RunResult:
    run = await repo.runs.get_or_raise(session, run_id)
    text = await session.scalar(select(ResearchQuery.text).where(ResearchQuery.id == run.query_id))
    report = await repo.reports.get_for_run(session, run_id) if run.status is RunStatus.DONE else None
    sources = await repo.sources.list_for_run(session, run_id) if report else []
    return RunResult(run, text or "", report, sources)


@dataclass
class RunTrace:
    run: ResearchRun
    plans: list[ResearchPlan]
    steps: list[dict[str, Any]]
    guardrail_events: list[GuardrailEvent]


async def trace(session: AsyncSession, run_id: uuid.UUID) -> RunTrace:
    run = await repo.runs.get_or_raise(session, run_id)
    plans = await repo.plans.list_for_run(session, run_id)
    steps = await repo.steps.list_for_run(session, run_id)
    events = await repo.guardrail_events.list_for_run(session, run_id)
    return RunTrace(run, plans, [node.to_dict() for node in repo.steps.build_tree(steps)], events)


class RunAlreadyFinished(Exception):
    def __init__(self, status: RunStatus) -> None:
        super().__init__(f"run already finished with status {status.value}")
        self.status = status


async def cancel(session: AsyncSession, run_id: uuid.UUID) -> ResearchRun:
    """Cancel a run that has not finished. A queued run never starts; a running one
    is stopped by the orchestrator's cancellation watcher within a few seconds."""
    run = await repo.runs.get_or_raise(session, run_id, for_update=True)
    if is_terminal(run.status):
        raise RunAlreadyFinished(run.status)
    return await repo.runs.transition(
        session, run_id, RunStatus.CANCELLED, error={"code": "cancelled", "message": "cancelled by request"}
    )
