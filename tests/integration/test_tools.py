"""The run's tools and AI gateway against the real database, with offline providers."""

import uuid

import pytest
from sqlalchemy import select

from app.agents.base import Budget, BudgetTracker
from app.agents.recorder import RunRecorder
from app.db import repositories as repo
from app.db.models import Source
from app.domain.enums import StepStatus, StepType
from app.domain.report import ReportSection, ResearchReport
from app.domain.run_state import RunPhase
from app.llm.routing import ModelRole
from app.orchestrator import orchestrator as orchestrator_module
from app.orchestrator.orchestrator import RunOrchestrator
from app.runtime import ResearchRuntime

pytestmark = pytest.mark.integration

QUERY = "How do heat pumps perform in cold climates?"


@pytest.fixture
async def runtime(app_settings):
    rt = ResearchRuntime.build(app_settings.model_copy(update={"llm_retry_initial_seconds": 0}))
    await rt.start()
    yield rt
    await rt.aclose()


async def new_run(sessions):
    async with sessions() as s, s.begin():
        q = await repo.runs.create_query(s, QUERY)
        run = await repo.runs.create_run(s, query=q, architecture="react", budget={})
        return run.id


async def run_tools(runtime, sessions):
    run_id = await new_run(sessions)
    recorder = await RunRecorder.open(run_id, sessions)
    tracker = BudgetTracker(Budget())
    llm, tools = runtime.for_run(
        run_id=run_id,
        recorder=recorder,
        tracker=tracker,
        sessions=sessions,
        allowed_tools=frozenset({"web_search", "read_source", "finish"}),
        architecture="react",
        question=QUERY,
    )
    return run_id, llm, tools, tracker


async def test_search_stores_sources_once_with_stable_numbers(runtime, sessions):
    run_id, _, tools, tracker = await run_tools(runtime, sessions)
    first = await tools.search(QUERY)
    again = await tools.search(QUERY)  # served from the cache
    assert [r.number for r in first] == [1, 2, 3]
    assert [r.id for r in again] == [r.id for r in first]
    assert tracker.usage.searches == 1  # cached searches do not spend budget
    async with sessions() as s:
        stored = list((await s.execute(select(Source).where(Source.run_id == run_id))).scalars())
        steps = await repo.steps.list_for_run(s, run_id)
    assert len(stored) == 3
    assert [st.output["cached"] for st in steps if st.step_type is StepType.SEARCH] == [False, True]


async def test_read_fetches_extracts_verified_notes_and_records_the_model_call(runtime, sessions):
    run_id, _, tools, tracker = await run_tools(runtime, sessions)
    [ref, *_] = await tools.search(QUERY)
    notes = await tools.read(ref, question=QUERY)
    assert notes
    assert all(n.source_number == ref.number for n in notes)
    assert tools.notes_for(QUERY) == notes
    async with sessions() as s:
        source = await s.get(Source, ref.id)
        steps = await repo.steps.list_for_run(s, run_id)
    assert source.content_hash is not None
    assert "synthetic data" in source.content_excerpt
    [llm_step] = [st for st in steps if st.step_type is StepType.LLM_CALL]
    assert llm_step.model == "fake-writer-fast"  # notes use the fast tier
    assert llm_step.tokens_in > 0
    assert tracker.usage.llm_calls == 1


async def test_unreadable_source_is_a_failed_step_not_a_failed_run(runtime, sessions):
    run_id, _, tools, _ = await run_tools(runtime, sessions)
    async with sessions() as s, s.begin():
        row = await repo.sources.upsert(s, run_id, url="https://real-site.example.com/page")
    ref = tools._remember(row.id, row.url, "real", "")
    assert await tools.read(ref, question=QUERY) == []
    async with sessions() as s:
        [fetch] = [st for st in await repo.steps.list_for_run(s, run_id) if st.step_type is StepType.FETCH]
    assert fetch.status is StepStatus.ERROR
    assert "FetchError" in fetch.error


async def test_langchain_tools_respect_the_allowlist_and_work(runtime, sessions):
    _, _, tools, _ = await run_tools(runtime, sessions)
    assert {t.name for t in tools.langchain_tools()} == {"web_search", "read_source", "finish"}
    tools.allowed_tools = frozenset({"web_search"})
    [web_search] = tools.langchain_tools()
    listing = await web_search.ainvoke({"query": QUERY})
    assert listing.startswith("[1] [fake] Overview")


async def test_structured_call_through_the_runtime(runtime, sessions):
    from pydantic import BaseModel, Field

    class Plan(BaseModel):
        subquestions: list[str] = Field(min_length=2)

    _, llm, _, _ = await run_tools(runtime, sessions)
    plan = await llm.structured(ModelRole.PLANNER, f"Plan: {QUERY}", Plan)
    assert len(plan.subquestions) >= 2


class ModelCallingArchitecture:
    """Test double: a graph step that calls the model, to check failure mapping."""

    name = "react"
    description = control_flow = "test"
    model_roles = ()
    allowed_tools = frozenset({"web_search"})
    implementation = "test"

    def graph_mermaid(self):
        return ""

    def build_graph(self, ctx):
        raise NotImplementedError

    async def run(self, ctx):
        await ctx.set_phase(RunPhase.RESEARCHING)
        await ctx.llm.chat(ModelRole.PLANNER, "hello")
        return ResearchReport(
            title="t", executive_summary="s", sections=[ReportSection(heading="a", content="b")] * 2
        )


async def test_provider_outage_fails_the_run_with_provider_unavailable(
    runtime, sessions, client, monkeypatch
):
    monkeypatch.setattr(orchestrator_module, "get_architecture", lambda name: ModelCallingArchitecture())
    for target in runtime.gateway.policy.resolve(ModelRole.PLANNER).targets:
        for _ in range(runtime.settings.breaker_failure_threshold):
            runtime.gateway.breakers.get(target.provider).record_failure()
    run_id = (await client.post("/research/query", json={"query": QUERY, "architecture": "react"})).json()[
        "run_id"
    ]
    status = await RunOrchestrator(sessions, cancel_poll_seconds=0.05, runtime=runtime).execute(
        uuid.UUID(run_id)
    )
    assert status.value == "failed"
    body = (await client.get(f"/research/{run_id}/status")).json()
    assert body["error"]["code"] == "provider_unavailable"


async def test_model_calls_inside_a_run_are_recorded_under_the_graph(runtime, sessions, client, monkeypatch):
    monkeypatch.setattr(orchestrator_module, "get_architecture", lambda name: ModelCallingArchitecture())
    run_id = (await client.post("/research/query", json={"query": QUERY, "architecture": "react"})).json()[
        "run_id"
    ]
    status = await RunOrchestrator(sessions, cancel_poll_seconds=0.05, runtime=runtime).execute(
        uuid.UUID(run_id)
    )
    assert status.value == "done"
    trace = (await client.get(f"/research/{run_id}/trace")).json()
    [root] = trace["steps"]
    [llm] = root["children"]
    assert llm["name"] == "llm.chat"
    assert llm["model"] == "fake-writer"
    usage = (await client.get(f"/research/{run_id}/result")).json()["usage"]
    assert usage["llm_calls"] == 1
