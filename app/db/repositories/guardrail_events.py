"""Guardrail findings (flag, redact, block). Plain allows are not stored."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import metrics
from app.db.models import GuardrailEvent
from app.guardrails.base import Action, GuardrailResult


async def record(
    session: AsyncSession,
    results: Iterable[GuardrailResult],
    *,
    run_id: uuid.UUID | None = None,
    request_id: str | None = None,
) -> int:
    events = [
        GuardrailEvent(
            run_id=run_id,
            request_id=request_id,
            stage=r.stage,
            guardrail=r.guardrail,
            action=r.action,
            reason=r.reason,
        )
        for r in results
        if r.action is not Action.ALLOW
    ]
    session.add_all(events)
    await session.flush()
    for event in events:
        metrics.GUARDRAIL_ACTIONS.labels(event.guardrail, str(event.stage), str(event.action)).inc()
    return len(events)


async def list_for_run(session: AsyncSession, run_id: uuid.UUID) -> list[GuardrailEvent]:
    stmt = select(GuardrailEvent).where(GuardrailEvent.run_id == run_id).order_by(GuardrailEvent.id)
    return list((await session.execute(stmt)).scalars())
