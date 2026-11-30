"""Output-stage guardrails, run by the orchestrator on every report before it is
saved. Citation validation (removing ``[n]`` markers that point to sources the
run never retrieved) joins this stage in Phase 7."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.domain.report import ResearchReport
from app.guardrails.base import Action, GuardrailPipeline, GuardrailResult, Stage


class ReportSchema:
    name = "report_schema"
    stage = Stage.OUTPUT

    async def check(self, value: Any) -> GuardrailResult:
        try:
            report = ResearchReport.model_validate(value)
        except ValidationError as err:
            return GuardrailResult(
                self.name, self.stage, Action.BLOCK, f"invalid report: {err.error_count()} errors"
            )
        empty = [s.heading for s in report.sections if not s.content.strip()]
        if empty:
            return GuardrailResult(self.name, self.stage, Action.BLOCK, f"empty sections: {', '.join(empty)}")
        return GuardrailResult(self.name, self.stage, Action.ALLOW)


def output_guardrails() -> GuardrailPipeline:
    return GuardrailPipeline([ReportSchema()])
