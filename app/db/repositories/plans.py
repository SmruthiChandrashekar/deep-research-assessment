"""Versioned plans. Re-planning adds a version; nothing is overwritten."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ResearchPlan, ResearchRun


async def add_version(session: AsyncSession, run_id: uuid.UUID, content: dict[str, Any], reason: str) -> int:
    """Insert the next plan version for ``run_id`` and return its number.

    The run row is locked first, so concurrent re-plans of one run get
    consecutive versions instead of colliding on the unique constraint.
    """
    await session.execute(select(ResearchRun.id).where(ResearchRun.id == run_id).with_for_update())
    current = await session.scalar(
        select(func.coalesce(func.max(ResearchPlan.version), 0)).where(ResearchPlan.run_id == run_id)
    )
    version = int(current or 0) + 1
    session.add(ResearchPlan(run_id=run_id, version=version, content=content, reason=reason))
    await session.flush()
    return version


async def list_for_run(session: AsyncSession, run_id: uuid.UUID) -> list[ResearchPlan]:
    stmt = select(ResearchPlan).where(ResearchPlan.run_id == run_id).order_by(ResearchPlan.version)
    return list((await session.execute(stmt)).scalars())
