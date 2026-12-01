"""End-to-end tests against a running stack (``docker compose up``), over real HTTP.

Skipped unless the stack answers at ``E2E_BASE_URL`` (default http://localhost:8000).
CI starts the stack with fake providers and runs these. They exercise what the
in-process tests cannot: the Docker images, the migration job, the real worker
process and the network between the containers.
"""

import os
import time

import httpx
import pytest

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("E2E_BASE_URL", "http://localhost:8000")
TIMEOUT = float(os.environ.get("E2E_TIMEOUT", "600"))


@pytest.fixture(scope="module")
def http():
    headers = {"X-API-Key": os.environ["API_KEY"]} if os.environ.get("API_KEY") else {}
    with httpx.Client(base_url=BASE_URL, headers=headers, timeout=30) as client:
        try:
            client.get("/ready").raise_for_status()
        except httpx.HTTPError:
            pytest.skip(f"no running stack at {BASE_URL}")
        yield client


def post(http, path, body):
    """POST, retrying a 429 from the gateway's rate limit after its Retry-After."""
    for _ in range(6):
        response = http.post(path, json=body)
        if response.status_code != 429:
            return response
        time.sleep(int(response.headers.get("Retry-After", "2")))
    return response


def wait(http, path, done):
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        body = http.get(path).json()
        if done(body):
            return body
        time.sleep(3)
    pytest.fail(f"timed out waiting for {path}")


def test_submit_poll_result_and_trace(http):
    accepted = post(http, "/research/query", {"query": "How do heat pumps perform in cold climates?"})
    assert accepted.status_code == 202
    run_id = accepted.json()["run_id"]
    status = wait(
        http, f"/research/{run_id}/status", lambda d: d["status"] in ("done", "failed", "cancelled")
    )
    assert status["status"] == "done", status
    result = http.get(f"/research/{run_id}/result").json()
    assert len(result["report"]["sections"]) >= 2
    assert result["citation_stats"]["invalid"] == 0
    trace = http.get(f"/research/{run_id}/trace").json()
    assert trace["steps"]
    assert trace["trace_id"]


def test_compare_stores_a_judged_evaluation(http):
    accepted = post(http, "/research/compare", {"query": "Is nuclear power cheaper than solar?"})
    comparison_id = accepted.json()["comparison_id"]
    body = wait(http, f"/research/compare/{comparison_id}", lambda d: d["status"] in ("done", "failed"))
    assert body["status"] == "done"
    assert len(body["evaluations"]) == 3
    assert body["winner_run_id"]


def test_problem_json_errors(http):
    response = post(http, "/research/query", {"query": "q", "architecture": "nope"})
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["x-request-id"]


def test_metrics_and_mcp(http):
    assert "research_queue_depth" in http.get("/metrics").text
    tools = http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Accept": "application/json, text/event-stream"},
    ).json()
    assert len(tools["result"]["tools"]) == 7
