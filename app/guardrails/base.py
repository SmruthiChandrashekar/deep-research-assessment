"""Guardrail contract and pipeline.

A guardrail is a small, independent check bound to one stage. It returns one of
four actions:

- ``allow``: nothing to do
- ``flag``: continue, but record the finding
- ``redact``: continue with ``replacement`` instead of the original value
- ``block``: stop; the caller turns this into a 422 (input) or a failed run (output)

The pipeline runs a stage's guardrails in registration order, applies
redactions, and stops at the first block. Concrete guardrails arrive in
Phases 5–7; the catalogue is in docs/ARCHITECTURE.md §8.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class Stage(StrEnum):
    INPUT = "input"
    RUNTIME = "runtime"
    OUTPUT = "output"


class Action(StrEnum):
    ALLOW = "allow"
    FLAG = "flag"
    REDACT = "redact"
    BLOCK = "block"


_NO_REPLACEMENT = object()


@dataclass(frozen=True, slots=True)
class GuardrailResult:
    guardrail: str
    stage: Stage
    action: Action
    reason: str = ""
    replacement: Any = _NO_REPLACEMENT

    def __post_init__(self) -> None:
        if self.action is Action.REDACT and self.replacement is _NO_REPLACEMENT:
            raise ValueError("a redact result needs a replacement value")

    @property
    def has_replacement(self) -> bool:
        return self.replacement is not _NO_REPLACEMENT


@runtime_checkable
class Guardrail(Protocol):
    name: str
    stage: Stage

    async def check(self, value: Any) -> GuardrailResult: ...


@dataclass(slots=True)
class PipelineOutcome:
    value: Any
    results: list[GuardrailResult] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(r.action is Action.BLOCK for r in self.results)

    @property
    def blocking_result(self) -> GuardrailResult | None:
        return next((r for r in self.results if r.action is Action.BLOCK), None)

    @property
    def findings(self) -> list[GuardrailResult]:
        """Everything except plain allows: what gets recorded on spans and in the DB."""
        return [r for r in self.results if r.action is not Action.ALLOW]


class GuardrailBlocked(Exception):
    def __init__(self, result: GuardrailResult) -> None:
        super().__init__(f"{result.stage.value} guardrail {result.guardrail!r} blocked: {result.reason}")
        self.result = result


class GuardrailPipeline:
    def __init__(self, guardrails: Sequence[Guardrail] = ()) -> None:
        names = [g.name for g in guardrails]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate guardrail names: {names}")
        self._guardrails = list(guardrails)

    def for_stage(self, stage: Stage) -> list[Guardrail]:
        return [g for g in self._guardrails if g.stage is stage]

    async def run(self, stage: Stage, value: Any) -> PipelineOutcome:
        outcome = PipelineOutcome(value=value)
        for guardrail in self.for_stage(stage):
            result = await guardrail.check(outcome.value)
            if result.stage is not stage:
                raise ValueError(f"guardrail {guardrail.name!r} returned a result for stage {result.stage}")
            outcome.results.append(result)
            if result.action is Action.REDACT:
                outcome.value = result.replacement
            elif result.action is Action.BLOCK:
                break
        return outcome

    async def enforce(self, stage: Stage, value: Any) -> PipelineOutcome:
        """Like ``run`` but raises ``GuardrailBlocked`` on a block."""
        outcome = await self.run(stage, value)
        if (blocking := outcome.blocking_result) is not None:
            raise GuardrailBlocked(blocking)
        return outcome
