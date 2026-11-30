"""Test doubles shared by unit tests."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from app.agents.recorder import OpenStep, StepHandle


@dataclass
class RecordedStep:
    step_type: str
    name: str
    input: dict[str, Any]
    model: str | None
    parent: uuid.UUID | None
    handle: StepHandle
    error: str | None = None
    ended: bool = False


@dataclass
class MemoryRecorder:
    """In-memory stand-in for RunRecorder: same step/begin/end/save_plan API."""

    steps: list[RecordedStep] = field(default_factory=list)
    plans: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    _current: list[uuid.UUID] = field(default_factory=list)

    async def begin(self, step_type, name, input=None, *, node=None, model=None) -> OpenStep:
        handle = StepHandle(id=uuid.uuid4(), model=model)
        parent = self._current[-1] if self._current else None
        self.steps.append(RecordedStep(step_type.value, name, input or {}, model, parent, handle))
        return OpenStep(
            handle=handle,
            parent=parent,
            seq=len(self.steps),
            step_type=step_type,
            name=name,
            node=node,
            input=input or {},
            started_at=datetime.now(UTC),
            t0=0.0,
            span=trace.INVALID_SPAN,
        )

    async def end(self, open_step: OpenStep, *, error: BaseException | None = None) -> None:
        for step in self.steps:
            if step.handle.id == open_step.handle.id:
                step.ended = True
                step.error = f"{type(error).__name__}: {error}" if error else None

    @asynccontextmanager
    async def step(self, step_type, name, input=None, *, node=None, model=None):
        open_step = await self.begin(step_type, name, input, node=node, model=model)
        self._current.append(open_step.handle.id)
        try:
            yield open_step.handle
        except BaseException as exc:
            self._current.pop()
            await self.end(open_step, error=exc)
            raise
        self._current.pop()
        await self.end(open_step)

    async def save_plan(self, content, reason) -> int:
        self.plans.append((content, reason))
        return len(self.plans)

    def named(self, name: str) -> list[RecordedStep]:
        return [s for s in self.steps if s.name == name]
