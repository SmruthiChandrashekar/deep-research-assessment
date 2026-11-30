import asyncio
from dataclasses import dataclass

import pytest

from app.guardrails.base import (
    Action,
    GuardrailBlocked,
    GuardrailPipeline,
    GuardrailResult,
    Stage,
)


@dataclass
class StubGuardrail:
    name: str
    stage: Stage
    action: Action
    replacement: str | None = None

    async def check(self, value):
        if self.action is Action.REDACT:
            return GuardrailResult(
                self.name, self.stage, self.action, "redacted", replacement=self.replacement
            )
        return GuardrailResult(self.name, self.stage, self.action, f"saw {value!r}")


def run(coro):
    return asyncio.run(coro)


def test_redaction_feeds_the_next_guardrail():
    seen = []

    @dataclass
    class Recorder:
        name: str = "recorder"
        stage: Stage = Stage.OUTPUT

        async def check(self, value):
            seen.append(value)
            return GuardrailResult(self.name, self.stage, Action.ALLOW)

    pipeline = GuardrailPipeline([StubGuardrail("mask", Stage.OUTPUT, Action.REDACT, "***"), Recorder()])
    outcome = run(pipeline.run(Stage.OUTPUT, "secret"))
    assert outcome.value == "***"
    assert seen == ["***"]


def test_block_stops_the_stage():
    pipeline = GuardrailPipeline(
        [
            StubGuardrail("flagger", Stage.INPUT, Action.FLAG),
            StubGuardrail("blocker", Stage.INPUT, Action.BLOCK),
            StubGuardrail("never_runs", Stage.INPUT, Action.ALLOW),
        ]
    )
    outcome = run(pipeline.run(Stage.INPUT, "query"))
    assert outcome.blocked
    assert [r.guardrail for r in outcome.results] == ["flagger", "blocker"]
    assert [r.guardrail for r in outcome.findings] == ["flagger", "blocker"]


def test_enforce_raises_on_block():
    pipeline = GuardrailPipeline([StubGuardrail("blocker", Stage.INPUT, Action.BLOCK)])
    with pytest.raises(GuardrailBlocked) as err:
        run(pipeline.enforce(Stage.INPUT, "query"))
    assert err.value.result.guardrail == "blocker"


def test_only_the_requested_stage_runs():
    pipeline = GuardrailPipeline(
        [StubGuardrail("in", Stage.INPUT, Action.BLOCK), StubGuardrail("out", Stage.OUTPUT, Action.ALLOW)]
    )
    outcome = run(pipeline.run(Stage.OUTPUT, "report"))
    assert not outcome.blocked
    assert [r.guardrail for r in outcome.results] == ["out"]


def test_redact_without_replacement_is_rejected():
    with pytest.raises(ValueError, match="replacement"):
        GuardrailResult("bad", Stage.OUTPUT, Action.REDACT)


def test_duplicate_names_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        GuardrailPipeline([StubGuardrail("x", Stage.INPUT, Action.ALLOW)] * 2)
