"""Phase 8 exit criteria: one run is one connected trace across the API and the
worker, parallel branches nest under the right worker, and /metrics exposes the
catalogue."""

import pytest
from opentelemetry.trace import SpanKind, StatusCode

pytestmark = pytest.mark.integration

QUERY = "How do heat pumps perform in cold climates?"


def by_name(spans, name):
    return [s for s in spans if s.name == name]


async def test_one_run_is_one_connected_trace(client, worker, spans):
    response = await client.post("/research/query", json={"query": QUERY, "architecture": "plan_parallel"})
    run_id = response.json()["run_id"]
    assert await worker.drain() == 1
    finished = spans.get_finished_spans()

    [server] = [s for s in by_name(finished, "POST /research/query") if s.kind is SpanKind.SERVER]
    [job] = by_name(finished, "job.run_research")
    [research] = by_name(finished, "research.run")
    trace_id = server.context.trace_id

    # API → (traceparent on the job row) → worker → research.run
    assert job.kind is SpanKind.CONSUMER
    assert job.parent.span_id == server.context.span_id
    assert research.parent.span_id == job.context.span_id
    assert job.attributes["research.status"] == "done"
    assert job.attributes["research.architecture"] == "plan_parallel"

    # Everything the run did belongs to the same trace.
    run_spans = [s for s in finished if s.attributes.get("research.run_id") == run_id]
    assert {s.context.trace_id for s in run_spans} == {trace_id}
    names = {s.name for s in run_spans}
    assert {"agent.plan", "agent.gap_check", "agent.synthesize", "llm.chat", "tool.web_search"} <= names
    assert "guardrail.output" in names

    # Parallel Send branches: each worker's searches nest under that worker.
    span_by_id = {s.context.span_id: s for s in run_spans}
    workers = [s for s in run_spans if s.name.startswith("agent.worker")]
    assert len(workers) >= 2
    searches = by_name(run_spans, "tool.web_search")
    assert searches
    for search in searches:
        assert span_by_id[search.parent.span_id].name.startswith("agent.worker")
    assert {span_by_id[s.parent.span_id].context.span_id for s in searches} == {
        w.context.span_id for w in workers
    }  # every branch searched under its own span

    # Model spans follow the GenAI conventions; content stays out by default.
    llm = by_name(run_spans, "llm.chat")[0]
    assert llm.attributes["gen_ai.operation.name"] == "chat"
    assert llm.attributes["gen_ai.request.model"]
    assert llm.attributes["gen_ai.usage.input_tokens"] > 0
    assert "gen_ai.prompt.preview" not in llm.attributes
    check = by_name(run_spans, "guardrail.output")[0]
    assert check.attributes["research.output.citations_removed"] == 0
    assert check.attributes["research.output.citations_valid"] > 0

    # The run stores the trace id; /trace links straight to it in Jaeger.
    trace_body = (await client.get(f"/research/{run_id}/trace")).json()
    assert trace_body["trace_id"] == format(trace_id, "032x")
    assert trace_body["jaeger_url"].endswith(f"/trace/{trace_body['trace_id']}")


async def test_a_failed_run_marks_its_job_span_as_an_error(client, worker, spans, monkeypatch):
    from app.agents import react

    async def broken(self, ctx):
        raise RuntimeError("boom")

    monkeypatch.setattr(react.ReactArchitecture, "run", broken)
    await client.post("/research/query", json={"query": QUERY, "architecture": "react"})
    await worker.drain()
    [job] = by_name(spans.get_finished_spans(), "job.run_research")
    assert job.attributes["research.status"] == "failed"
    assert job.attributes["research.error_code"] == "internal_error"
    assert job.status.status_code is StatusCode.ERROR


async def test_metrics_expose_the_catalogue(client, worker):
    run_id = (await client.post("/research/query", json={"query": QUERY, "architecture": "react"})).json()[
        "run_id"
    ]
    await worker.drain()
    await client.get(f"/research/{run_id}/status")
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    for metric in (
        'research_runs_total{architecture="react",error_code="",status="done"}',
        'research_queue_depth{job_type="run_research"} 0.0',
        "research_queue_wait_seconds_bucket",
        "research_run_duration_seconds_bucket",
        "llm_requests_total",
        "llm_request_duration_seconds_bucket",
        'llm_tokens_total{direction="input"',
        "llm_cost_usd_total",
        'search_requests_total{outcome="ok",provider="fake"}',
        "guardrail_actions_total",
        'http_server_request_duration_seconds_bucket{le="0.005",method="POST",route="/research/query"',
    ):
        assert metric in text, metric
    # Routes are templates: a run id never becomes a label.
    assert 'route="/research/{run_id}/status"' in text
    assert run_id not in text
