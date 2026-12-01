import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.config import get_settings

# Spans go to memory, never to a collector, so tests can assert the trace tree.
SPANS = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_provider)


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    """Tests never read a developer's .env, never reuse cached settings, and never
    export spans."""
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("JUDGE_PROVIDER", "fake")
    monkeypatch.setenv("SEARCH_PROVIDER", "fake")
    monkeypatch.setenv("OTEL_ENABLED", "false")
    get_settings.cache_clear()
    SPANS.clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def spans() -> InMemorySpanExporter:
    return SPANS
