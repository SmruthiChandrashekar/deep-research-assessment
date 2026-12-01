"""Output-stage guardrails, run by the orchestrator on every report before it is
saved: ``report_schema`` (block an invalid report) and ``secret_redaction`` (mask
credential-shaped strings). Citation validation (``citation_validity``) runs right
after, in the orchestrator, because it needs the run's sources."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.domain.report import ResearchReport
from app.guardrails.base import Action, GuardrailPipeline, GuardrailResult, Stage
from app.guardrails.secrets import redact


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


class SecretRedaction:
    """Credential-shaped strings copied from a web page or tool output into the
    report are replaced with ``[REDACTED]``."""

    name = "secret_redaction"
    stage = Stage.OUTPUT

    async def check(self, value: Any) -> GuardrailResult:
        data = value.model_dump() if isinstance(value, ResearchReport) else value
        cleaned, count = redact(data)
        if not count:
            return GuardrailResult(self.name, self.stage, Action.ALLOW)
        return GuardrailResult(
            self.name,
            self.stage,
            Action.REDACT,
            f"masked {count} credential-shaped string(s)",
            replacement=ResearchReport.model_validate(cleaned),
        )


def output_guardrails() -> GuardrailPipeline:
    return GuardrailPipeline([ReportSchema(), SecretRedaction()])
