from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.core import telemetry
from app.core.telemetry import span_attributes
from app.gateway.metrics import RequestMetricsMiddleware
from app.llm.circuit_breaker import BreakerState
from app.llm.gateway import breaker_changed


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_span_attributes_keep_numbers_and_labels_but_not_content():
    values = {
        "score": 8,
        "covered": True,
        "action": "refuse",
        "query": "how do heat pumps work",
        "results": [1, 2, 3],
        "nested": {"a": 1},
    }
    telemetry.set_capture_content(False)
    attrs = span_attributes("research.output", values)
    assert attrs == {
        "research.output.score": 8,
        "research.output.covered": True,
        "research.output.action": "refuse",
        "research.output.results.count": 3,
    }
    telemetry.set_capture_content(True)
    try:
        assert span_attributes("x", {"query": "q" * 900})["x.query"] == "q" * 500
    finally:
        telemetry.set_capture_content(False)


def test_breaker_changes_are_published_as_a_gauge():
    breaker_changed("test-provider", BreakerState.CLOSED, BreakerState.OPEN)
    assert sample("circuit_breaker_state", provider="test-provider") == 2
    breaker_changed("test-provider", BreakerState.OPEN, BreakerState.HALF_OPEN)
    assert sample("circuit_breaker_state", provider="test-provider") == 1
    breaker_changed("test-provider", BreakerState.HALF_OPEN, BreakerState.CLOSED)
    assert sample("circuit_breaker_state", provider="test-provider") == 0


def test_request_metrics_use_the_route_template_not_the_raw_path():
    app = FastAPI()
    app.add_middleware(RequestMetricsMiddleware)

    @app.get("/things/{thing_id}")
    async def get_thing(thing_id: str) -> dict[str, str]:
        return {"id": thing_id}

    labels = {"route": "/things/{thing_id}", "method": "GET", "status": "200"}
    before = sample("http_server_request_duration_seconds_count", **labels)
    with TestClient(app) as http:
        assert http.get("/things/abc").status_code == 200
        assert http.get("/things/def").status_code == 200
        assert http.get("/nowhere").status_code == 404
    assert sample("http_server_request_duration_seconds_count", **labels) == before + 2
    assert (
        sample("http_server_request_duration_seconds_count", route="unmatched", method="GET", status="404")
        >= 1
    )
