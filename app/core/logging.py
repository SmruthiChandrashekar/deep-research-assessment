"""Structured JSON logging correlated with requests, runs and traces.

Every line carries ``request_id`` and ``run_id`` from context variables and, when
a span is active, ``trace_id`` and ``span_id`` from OpenTelemetry. Prompt and page
text must never be logged (docs/ARCHITECTURE.md §9.3), and credential-shaped
strings are masked in messages, fields and tracebacks.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from app.core.context import request_id_var, run_id_var
from app.guardrails.secrets import redact, redact_text

# Attributes every LogRecord has; anything else passed via ``extra=`` is emitted as a field.
_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage())[0],
        }
        if (request_id := request_id_var.get()) is not None:
            payload["request_id"] = request_id
        if (run_id := run_id_var.get()) is not None:
            payload["run_id"] = run_id
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            payload["trace_id"] = format(span_context.trace_id, "032x")
            payload["span_id"] = format(span_context.span_id, "016x")
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = redact(value)[0]
        if record.exc_info:
            # Provider SDK errors can echo request headers.
            payload["exception"] = redact_text(self.formatException(record.exc_info))[0]
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO", *, json_output: bool = True, stream: str = "stdout") -> None:
    handler = logging.StreamHandler(sys.stderr if stream == "stderr" else sys.stdout)
    handler.setFormatter(
        JsonFormatter()
        if json_output
        else logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Uvicorn's access log duplicates what the gateway layer will log per request.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
