import asyncio
import json
import logging

from app.core.logging import JsonFormatter
from app.domain.report import ReportSection, ResearchReport
from app.guardrails.base import Action
from app.guardrails.output import SecretRedaction, output_guardrails
from app.guardrails.secrets import REDACTED, redact, redact_text

GROQ = "gsk_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4"
GOOGLE = "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
TAVILY = "tvly-" + "dev-1a2b3c4d5e6f7g8h9i0j"


def test_known_key_formats_are_masked():
    text = f"key {GROQ} and {GOOGLE}, tavily {TAVILY}, header Bearer abcdefghijklmnopqrstuvwxyz123"
    masked, count = redact_text(text)
    assert count == 4
    for secret in (GROQ, GOOGLE, TAVILY, "abcdefghijklmnopqrstuvwxyz123"):
        assert secret not in masked
    assert masked.count(REDACTED) == 4


def test_ordinary_text_is_untouched():
    text = "Heat pumps keep 60% capacity at -15 C [1]; see sk-learn docs and task-123."
    assert redact_text(text) == (text, 0)


def test_nested_values_are_walked():
    value, count = redact({"a": [GROQ, {"b": ("x", TAVILY)}], "n": 3})
    assert count == 2
    assert value == {"a": [REDACTED, {"b": ("x", REDACTED)}], "n": 3}


def report(text: str) -> ResearchReport:
    return ResearchReport(
        title="t",
        executive_summary="Summary.",
        sections=[ReportSection(heading="A", content=text), ReportSection(heading="B", content="Fine.")],
    )


def test_output_guardrail_redacts_a_key_copied_into_a_report():
    result = asyncio.run(SecretRedaction().check(report(f"The page leaked {GROQ} [1].")))
    assert result.action is Action.REDACT
    assert result.replacement.sections[0].content == f"The page leaked {REDACTED} [1]."
    clean = asyncio.run(SecretRedaction().check(report("Nothing secret [1].")))
    assert clean.action is Action.ALLOW


def test_output_pipeline_includes_secret_redaction():
    from app.guardrails.base import Stage

    outcome = asyncio.run(output_guardrails().run(Stage.OUTPUT, report(f"Key: {GOOGLE}")))
    assert GOOGLE not in outcome.value.model_dump_json()
    assert any(f.guardrail == "secret_redaction" for f in outcome.findings)


def test_log_lines_never_carry_keys():
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, f"provider said {GROQ}", None, None)
    record.header = f"Authorization: Bearer {GROQ}"
    payload = json.loads(JsonFormatter().format(record))
    assert GROQ not in json.dumps(payload)
    assert REDACTED in payload["message"]
