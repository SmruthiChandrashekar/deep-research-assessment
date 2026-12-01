"""OpenTelemetry setup: one tracer provider per process, exported over OTLP.

The API (``deep-research-api``) and the worker (``deep-research-worker``) each call
``setup_telemetry`` once. Spans go to an OTLP/HTTP endpoint (Jaeger in compose;
Arize Phoenix or Langfuse accept the same protocol, so switching is a config
change). Outgoing httpx calls (model providers, search, page fetches) get client
spans automatically; FastAPI server spans are added by ``instrument_api``.

What spans may contain is decided here too: with ``TRACE_CAPTURE_CONTENT=false``
(the default) prompts, answers and free text stay out of spans; counts, ids,
models, decisions and timings are always recorded.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.core.config import Settings

log = logging.getLogger(__name__)

API_SERVICE = "deep-research-api"
WORKER_SERVICE = "deep-research-worker"
# Probes and scrapes would bury real requests.
UNTRACED_URLS = "/health,/ready,/metrics"

_provider: TracerProvider | None = None
_capture_content = False


def setup_telemetry(settings: Settings, service_name: str) -> TracerProvider | None:
    """Install the process's tracer provider and exporter (once per process)."""
    global _provider, _capture_content
    _capture_content = settings.trace_capture_content
    if _provider is not None or not settings.otel_enabled:
        return _provider
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": "0.1.0",
            "deployment.environment.name": settings.environment,
        }
    )
    provider = TracerProvider(resource=resource)
    endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/")
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces")))
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()
    _provider = provider
    log.info("tracing enabled", extra={"service": service_name, "otlp_endpoint": endpoint})
    return provider


def instrument_api(app: FastAPI) -> None:
    """Server spans for every request except probes and scrapes. Added last, so the
    span is outermost and the gateway middleware and handlers run inside it."""
    # exclude_spans: the per-message ASGI "http send/receive" spans add nothing here.
    FastAPIInstrumentor.instrument_app(app, excluded_urls=UNTRACED_URLS, exclude_spans=["receive", "send"])


def shutdown_telemetry() -> None:
    """Flush spans still in the batch processor (the worker calls this on exit)."""
    if _provider is not None:
        _provider.shutdown()


def capture_content() -> bool:
    return _capture_content


def set_capture_content(enabled: bool) -> None:
    """For tests."""
    global _capture_content
    _capture_content = enabled


# Strings that are decisions or labels, not content, so they are always safe to record.
SAFE_STRING_KEYS = frozenset({"action", "stop_reason", "provider", "architecture", "decision"})


def span_attributes(prefix: str, values: dict[str, Any]) -> dict[str, Any]:
    """Flatten a step's input or output into span attributes: numbers and booleans
    always, label-like strings always, other strings only when content capture is on."""
    out: dict[str, Any] = {}
    for key, value in values.items():
        name = f"{prefix}.{key}"
        if isinstance(value, bool | int | float):
            out[name] = value
        elif isinstance(value, str) and (key in SAFE_STRING_KEYS or _capture_content):
            out[name] = value[:500]
        elif isinstance(value, list | tuple):
            out[f"{name}.count"] = len(value)
    return out
