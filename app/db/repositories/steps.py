"""Research steps: the per-action trail of a run, stored as a tree."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ResearchStep


async def add(session: AsyncSession, step: ResearchStep) -> ResearchStep:
    session.add(step)
    await session.flush()
    return step


async def max_seq(session: AsyncSession, run_id: uuid.UUID) -> int:
    """Highest step number recorded for a run (0 if none). A retried run continues
    numbering after it, so steps from every attempt are kept."""
    value = await session.scalar(
        select(func.coalesce(func.max(ResearchStep.seq), 0)).where(ResearchStep.run_id == run_id)
    )
    return int(value or 0)


async def list_for_run(session: AsyncSession, run_id: uuid.UUID) -> list[ResearchStep]:
    stmt = select(ResearchStep).where(ResearchStep.run_id == run_id).order_by(ResearchStep.seq)
    return list((await session.execute(stmt)).scalars())


@dataclass
class StepNode:
    step: ResearchStep
    children: list[StepNode] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        s = self.step
        return {
            "id": str(s.id),
            "seq": s.seq,
            "attempt": s.attempt,
            "step_type": s.step_type.value,
            "name": s.name,
            "node": s.node,
            "status": s.status.value,
            "model": s.model,
            "latency_ms": s.latency_ms,
            "tokens_in": s.tokens_in,
            "tokens_out": s.tokens_out,
            "span_id": s.span_id,
            "input": s.input,
            "output": s.output,
            "error": s.error,
            "started_at": s.started_at.isoformat(),
            "children": [child.to_dict() for child in self.children],
        }


def build_tree(steps: list[ResearchStep]) -> list[StepNode]:
    """Nest steps under their parents, keeping ``seq`` order at every level.
    A step whose parent is missing becomes a root rather than being dropped."""
    nodes = {s.id: StepNode(s) for s in steps}
    roots: list[StepNode] = []
    for s in sorted(steps, key=lambda x: x.seq):
        parent = nodes.get(s.parent_step_id) if s.parent_step_id else None
        (parent.children if parent else roots).append(nodes[s.id])
    return roots
