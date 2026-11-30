"""Queries and runs, including the only code path that changes a run's status."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ResearchQuery, ResearchRun
from app.domain.run_state import RunPhase, RunStatus, ensure_transition, is_terminal


class RunNotFound(LookupError):
    def __init__(self, run_id: uuid.UUID) -> None:
        super().__init__(f"research run {run_id} not found")
        self.run_id = run_id


async def create_query(session: AsyncSession, text: str) -> ResearchQuery:
    query = ResearchQuery(text=text)
    session.add(query)
    await session.flush()
    return query


async def create_run(
    session: AsyncSession,
    *,
    query: ResearchQuery,
    architecture: str,
    budget: dict[str, Any],
    idempotency_key: str | None = None,
    comparison_id: uuid.UUID | None = None,
    trace_id: str | None = None,
) -> ResearchRun:
    run = ResearchRun(
        query_id=query.id,
        architecture=architecture,
        budget=budget,
        idempotency_key=idempotency_key,
        comparison_id=comparison_id,
        trace_id=trace_id,
    )
    session.add(run)
    await session.flush()
    return run


async def get(session: AsyncSession, run_id: uuid.UUID) -> ResearchRun | None:
    return await session.get(ResearchRun, run_id)


async def get_or_raise(session: AsyncSession, run_id: uuid.UUID, *, for_update: bool = False) -> ResearchRun:
    stmt = select(ResearchRun).where(ResearchRun.id == run_id)
    if for_update:
        stmt = stmt.with_for_update()
    run = (await session.execute(stmt)).scalar_one_or_none()
    if run is None:
        raise RunNotFound(run_id)
    return run


async def get_by_idempotency_key(session: AsyncSession, key: str) -> ResearchRun | None:
    stmt = select(ResearchRun).where(ResearchRun.idempotency_key == key)
    return (await session.execute(stmt)).scalar_one_or_none()


async def transition(
    session: AsyncSession,
    run_id: uuid.UUID,
    target: RunStatus,
    *,
    phase: RunPhase | None = None,
    error: dict[str, Any] | None = None,
) -> ResearchRun:
    """Move a run to ``target``, enforcing the state machine under a row lock.

    Sets ``started_at`` on the first move to planning, ``finished_at`` on a
    terminal status, increments ``attempt`` when a run is requeued, and clears the
    phase whenever the run is not running. Raises ``InvalidTransition`` for an
    illegal move and ``RunNotFound`` for an unknown run.
    """
    run = await get_or_raise(session, run_id, for_update=True)
    run.status = ensure_transition(run.status, target)
    now = datetime.now(UTC)
    if target is RunStatus.PLANNING and run.started_at is None:
        run.started_at = now
    if target is RunStatus.QUEUED:
        run.attempt += 1
    run.phase = phase if target is RunStatus.RUNNING else None
    if is_terminal(target):
        run.finished_at = now
    if error is not None:
        run.error = error
    await session.flush()
    return run


async def set_phase(session: AsyncSession, run_id: uuid.UUID, phase: RunPhase) -> None:
    run = await get_or_raise(session, run_id, for_update=True)
    if run.status is not RunStatus.RUNNING:
        raise ValueError(f"phase can only be set while running (status is {run.status.value})")
    run.phase = phase
    await session.flush()


async def update_usage(session: AsyncSession, run_id: uuid.UUID, usage: dict[str, Any]) -> None:
    run = await get_or_raise(session, run_id, for_update=True)
    run.usage = usage
    await session.flush()


async def list_runs(
    session: AsyncSession,
    *,
    status: RunStatus | None = None,
    architecture: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ResearchRun]:
    stmt = select(ResearchRun).order_by(ResearchRun.created_at.desc()).limit(limit).offset(offset)
    if status is not None:
        stmt = stmt.where(ResearchRun.status == status)
    if architecture is not None:
        stmt = stmt.where(ResearchRun.architecture == architecture)
    return list((await session.execute(stmt)).scalars())
