"""RunRecorder: one call records a step row and opens a matching span.

Graph nodes wrap their work in ``async with recorder.step(...)``; the LangChain
callback handler (Phase 6) uses the same recorder for model and tool calls.

- **Parent tracking.** The current step lives in a ``ContextVar``. LangGraph runs
  parallel branches as separate asyncio tasks, each with a copy of the context, so
  steps inside a branch nest under that branch's step without passing ids around.
- **Two writes per step.** The row is inserted as ``running`` when the step
  starts and completed when it ends. Children finish before their parent, so the
  parent row must already exist for the ``parent_step_id`` foreign key; it also
  lets ``/trace`` show work in progress.
- **Own session per write.** Each write is a short transaction of its own;
  sessions are never shared between concurrent tasks.
- **Retry-safe numbering.** ``RunRecorder.open`` continues ``seq`` after the
  highest number already stored, so a retried run keeps its earlier attempts.
- **Recording never kills research.** If saving a step fails, the error is logged
  and the run continues; the span still carries the step.
- **Bounded rows.** Long strings in input and output are truncated.
"""

from __future__ import annotations

import itertools
import logging
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ResearchStep
from app.db.repositories import plans as plans_repo
from app.db.repositories import steps as steps_repo
from app.domain.enums import StepStatus, StepType

log = logging.getLogger(__name__)
tracer = trace.get_tracer("deep_research.agents")

MAX_TEXT_CHARS = 20_000

_current_step: ContextVar[uuid.UUID | None] = ContextVar("current_step", default=None)


def current_step_id() -> uuid.UUID | None:
    return _current_step.get()


def truncate(value: Any, limit: int = MAX_TEXT_CHARS) -> Any:
    """Copy of ``value`` with every string longer than ``limit`` shortened."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"… [truncated {len(value) - limit} chars]"
    if isinstance(value, Mapping):
        return {str(k): truncate(v, limit) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [truncate(v, limit) for v in value]
    return value


@dataclass
class StepHandle:
    """Yielded to the caller; fill in ``output`` and usage before the block ends."""

    id: uuid.UUID
    output: dict[str, Any] | None = None
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    attributes: dict[str, Any] = field(default_factory=dict)


class RunRecorder:
    def __init__(
        self,
        run_id: uuid.UUID,
        sessions: async_sessionmaker[AsyncSession],
        *,
        attempt: int = 0,
        start_seq: int = 0,
    ) -> None:
        self.run_id = run_id
        self.attempt = attempt
        self._sessions = sessions
        self._seq = itertools.count(start_seq + 1)

    @classmethod
    async def open(
        cls, run_id: uuid.UUID, sessions: async_sessionmaker[AsyncSession], *, attempt: int = 0
    ) -> RunRecorder:
        async with sessions() as session:
            start = await steps_repo.max_seq(session, run_id)
        return cls(run_id, sessions, attempt=attempt, start_seq=start)

    @asynccontextmanager
    async def step(
        self,
        step_type: StepType,
        name: str,
        input: dict[str, Any] | None = None,
        *,
        node: str | None = None,
        model: str | None = None,
    ) -> AsyncIterator[StepHandle]:
        handle = StepHandle(id=uuid.uuid4(), model=model)
        parent = _current_step.get()
        seq = next(self._seq)  # taken at start, so seq order is start order
        token = _current_step.set(handle.id)
        started_at = datetime.now(UTC)
        t0 = time.perf_counter()
        status, error = StepStatus.OK, None

        with tracer.start_as_current_span(name) as span:
            span.set_attribute("research.run_id", str(self.run_id))
            span.set_attribute("research.step_type", step_type.value)
            span.set_attribute("research.step_seq", seq)
            if node:
                span.set_attribute("langgraph.node", node)
            span_context = span.get_span_context()
            span_id = format(span_context.span_id, "016x") if span_context.is_valid else None
            await self._write(
                ResearchStep(
                    id=handle.id,
                    run_id=self.run_id,
                    parent_step_id=parent,
                    attempt=self.attempt,
                    seq=seq,
                    step_type=step_type,
                    name=name,
                    node=node,
                    status=StepStatus.RUNNING,
                    input=truncate(input or {}),
                    model=model,
                    span_id=span_id,
                    started_at=started_at,
                ),
                insert=True,
            )
            try:
                yield handle
            except BaseException as exc:
                status, error = StepStatus.ERROR, f"{type(exc).__name__}: {exc}"
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, error))
                raise
            finally:
                _current_step.reset(token)
                for key, value in handle.attributes.items():
                    span.set_attribute(key, value)
                row = ResearchStep(
                    id=handle.id,
                    run_id=self.run_id,
                    parent_step_id=parent,
                    attempt=self.attempt,
                    seq=seq,
                    step_type=step_type,
                    name=name,
                    node=node,
                    status=status,
                    input=truncate(input or {}),
                    output=truncate(handle.output) if handle.output is not None else None,
                    error=truncate(error) if error else None,
                    model=handle.model,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    tokens_in=handle.tokens_in,
                    tokens_out=handle.tokens_out,
                    span_id=span_id,
                    started_at=started_at,
                    finished_at=datetime.now(UTC),
                )
                await self._write(row, insert=False)

    async def _write(self, row: ResearchStep, *, insert: bool) -> None:
        """Insert the starting row, or complete it (insert-or-update by id, so a
        step whose first write failed is still recorded at the end)."""
        try:
            async with self._sessions() as session, session.begin():
                if insert:
                    await steps_repo.add(session, row)
                else:
                    await session.merge(row)
        except Exception:
            log.exception(
                "failed to record step",
                extra={
                    "run_id": str(self.run_id),
                    "step": row.name,
                    "seq": row.seq,
                    "phase": "start" if insert else "end",
                },
            )

    async def save_plan(self, content: dict[str, Any], reason: str) -> int:
        """Store the next plan version (plan v1, v2, …) and return its number."""
        async with self._sessions() as session, session.begin():
            return await plans_repo.add_version(session, self.run_id, content, reason)
