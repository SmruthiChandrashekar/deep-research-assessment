"""The whole flow: HTTP submit → job → worker → orchestrator → LangGraph graph →
report, status, result and trace over HTTP."""

import asyncio
import uuid

import pytest

from app.domain.report import ReportSection, ResearchReport
from app.orchestrator import orchestrator as orchestrator_module
from app.orchestrator.orchestrator import RunOrchestrator

pytestmark = pytest.mark.integration

QUERY = "How do heat pumps perform in cold climates?"


def flatten(nodes):
    for node in nodes:
        yield node
        yield from flatten(node["children"])


@pytest.mark.parametrize("architecture", ["react", "plan_parallel", "critique"])
async def test_run_completes_end_to_end(client, worker, architecture):
    run_id = (
        await client.post("/research/query", json={"query": QUERY, "architecture": architecture})
    ).json()["run_id"]
    assert await worker.drain() == 1

    status = (await client.get(f"/research/{run_id}/status")).json()
    assert status["status"] == "done"
    assert status["phase"] is None
    assert status["progress"]["steps_completed"] > 0
    assert status["started_at"] is not None
    assert status["finished_at"] is not None

    result = await client.get(f"/research/{run_id}/result")
    assert result.status_code == 200
    body = result.json()
    assert body["architecture"] == architecture
    assert body["query"] == QUERY
    assert len(body["report"]["sections"]) >= 2
    # Offline evidence is cited, every citation points to a stored source, none was invented.
    assert body["citation_stats"]["valid"] > 0
    assert body["citation_stats"]["invalid"] == 0
    cited = {s["citation_number"] for s in body["sources"] if s["cited"]}
    assert cited == {c["number"] for c in body["report"]["citations"]}
    assert body["usage"]["llm_calls"] > 0
    assert body["usage"]["searches"] > 0

    trace = (await client.get(f"/research/{run_id}/trace")).json()
    root, output_check = trace["steps"]  # the output guardrail runs after the graph
    assert output_check["name"] == "guardrail.output"
    assert root["name"] == "research.run"
    assert root["status"] == "ok"
    names = {step["name"] for step in flatten(trace["steps"])}
    assert {"tool.web_search", "tool.fetch", "llm.chat"} <= names
    assert all(step["status"] == "ok" for step in flatten(trace["steps"]))
    assert trace["plans"][0]["version"] == 1


async def test_parallel_workers_nest_under_the_root_in_the_trace(client, worker):
    run_id = (
        await client.post("/research/query", json={"query": QUERY, "architecture": "plan_parallel"})
    ).json()["run_id"]
    await worker.drain()
    trace = (await client.get(f"/research/{run_id}/trace")).json()
    root, output_check = trace["steps"]  # the output guardrail runs after the graph
    assert output_check["name"] == "guardrail.output"
    workers = [c for c in root["children"] if c["name"].startswith("agent.worker")]
    assert len(workers) >= 2
    for w in workers:
        child_names = {c["name"] for c in w["children"]}
        # Each worker's searches, page reads and model calls nest under that worker.
        assert {"tool.web_search", "tool.fetch", "llm.chat"} <= child_names


async def test_compare_runs_every_architecture_then_closes_the_comparison(client, worker):
    response = await client.post("/research/compare", json={"query": QUERY})
    assert response.status_code == 202
    body = response.json()
    assert set(body["run_ids"]) == {"react", "plan_parallel", "critique"}
    comparison_id = body["comparison_id"]

    assert await worker.drain() == 4  # three runs and one evaluation job

    comparison = (await client.get(f"/research/compare/{comparison_id}")).json()
    assert comparison["status"] == "done"
    assert {r["status"] for r in comparison["runs"]} == {"done"}
    assert "ranked first" in comparison["summary"]
    assert comparison["query"] == QUERY
    assert len(comparison["evaluations"]) == 3
    assert comparison["winner_run_id"] == comparison["evaluations"][0]["run_id"]


class SlowArchitecture:
    name = "react"
    description = control_flow = "test double"
    model_roles = ()
    allowed_tools = frozenset()
    implementation = "test"

    def __init__(self, seconds: float, fail: bool = False) -> None:
        self.seconds, self.fail = seconds, fail

    def graph_mermaid(self) -> str:
        return ""

    def build_graph(self, ctx):
        raise NotImplementedError

    async def run(self, ctx):
        from app.domain.enums import StepType
        from app.domain.run_state import RunPhase

        await ctx.set_phase(RunPhase.RESEARCHING)
        async with ctx.recorder.step(StepType.NODE, "slow.node"):
            await asyncio.sleep(self.seconds)
        if self.fail:
            raise ValueError("graph exploded")
        return ResearchReport(
            title="t",
            executive_summary="s",
            sections=[ReportSection(heading="a", content="b"), ReportSection(heading="c", content="d")],
        )


async def submit(client):
    return (await client.post("/research/query", json={"query": QUERY, "architecture": "react"})).json()[
        "run_id"
    ]


async def test_cancel_stops_a_running_graph(client, worker, monkeypatch):
    monkeypatch.setattr(orchestrator_module, "get_architecture", lambda name: SlowArchitecture(30))
    run_id = await submit(client)

    processing = asyncio.create_task(worker.run_once())
    for _ in range(100):
        if (await client.get(f"/research/{run_id}/status")).json()["status"] == "running":
            break
        await asyncio.sleep(0.02)
    assert (await client.post(f"/research/{run_id}/cancel")).status_code == 202
    await asyncio.wait_for(processing, timeout=5)

    status = (await client.get(f"/research/{run_id}/status")).json()
    assert status["status"] == "cancelled"
    trace = (await client.get(f"/research/{run_id}/trace")).json()
    assert trace["steps"][0]["status"] == "error"  # the interrupted root step is kept


async def test_deadline_fails_the_run_with_its_code(sessions, monkeypatch, client):
    monkeypatch.setattr(orchestrator_module, "get_architecture", lambda name: SlowArchitecture(30))
    run_id = await submit(client)
    async with sessions() as s, s.begin():
        from sqlalchemy import text

        await s.execute(text("UPDATE research_runs SET budget = '{\"deadline_seconds\": 0.2}'"))
    status = await RunOrchestrator(sessions, cancel_poll_seconds=0.05).execute(uuid.UUID(run_id))
    assert status.value == "failed"
    body = (await client.get(f"/research/{run_id}/status")).json()
    assert body["error"]["code"] == "deadline_exceeded"
    result = await client.get(f"/research/{run_id}/result")
    assert result.status_code == 409


async def test_errors_inside_the_graph_fail_the_run_without_retrying(client, worker, monkeypatch, sessions):
    monkeypatch.setattr(orchestrator_module, "get_architecture", lambda name: SlowArchitecture(0, fail=True))
    run_id = await submit(client)
    assert await worker.drain() == 1
    body = (await client.get(f"/research/{run_id}/status")).json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == "internal_error"
    assert "graph exploded" in body["error"]["message"]
    async with sessions() as s:
        from sqlalchemy import text

        assert (await s.execute(text("SELECT status FROM jobs"))).scalar_one() == "done"
