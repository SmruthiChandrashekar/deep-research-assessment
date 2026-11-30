"""Comparisons group one run per architecture for the same query. Evaluation
storage is completed in Phase 9."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Comparison, ResearchQuery, ResearchRun
from app.domain.run_state import is_terminal


async def create(session: AsyncSession, query: ResearchQuery) -> Comparison:
    comparison = Comparison(query_id=query.id)
    session.add(comparison)
    await session.flush()
    return comparison


async def get(
    session: AsyncSession, comparison_id: uuid.UUID, *, for_update: bool = False
) -> Comparison | None:
    stmt = (
        select(Comparison)
        .where(Comparison.id == comparison_id)
        .options(selectinload(Comparison.runs), selectinload(Comparison.evaluations))
    )
    if for_update:
        stmt = stmt.with_for_update(of=Comparison)
    return (await session.execute(stmt)).scalar_one_or_none()


async def all_runs_terminal(session: AsyncSession, comparison_id: uuid.UUID) -> bool:
    stmt = select(ResearchRun.status).where(ResearchRun.comparison_id == comparison_id)
    statuses = list((await session.execute(stmt)).scalars())
    return bool(statuses) and all(is_terminal(s) for s in statuses)
