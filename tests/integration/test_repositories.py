import asyncio

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.db import repositories as repo
from app.db.models import ResearchPlan, ResearchQuery, ResearchRun, ResearchStep, Source
from app.domain.enums import JobStatus, JobType
from app.domain.report import Citation, ReportSection, ResearchReport
from app.domain.run_state import InvalidTransition, RunPhase, RunStatus
from app.guardrails.base import Action, GuardrailResult, Stage

pytestmark = pytest.mark.integration


async def new_run(sessions, *, key=None, comparison_id=None):
    async with sessions() as s, s.begin():
        query = await repo.runs.create_query(s, "What is retrieval-augmented generation?")
        run = await repo.runs.create_run(
            s,
            query=query,
            architecture="react",
            budget={"max_steps": 5},
            idempotency_key=key,
            comparison_id=comparison_id,
        )
        return run.id, query.id


async def test_lifecycle_sets_timestamps_and_phase(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        run = await repo.runs.transition(s, run_id, RunStatus.PLANNING)
        assert run.started_at is not None
        run = await repo.runs.transition(s, run_id, RunStatus.RUNNING, phase=RunPhase.RESEARCHING)
        assert run.phase is RunPhase.RESEARCHING
        await repo.runs.set_phase(s, run_id, RunPhase.SYNTHESIZING)
        run = await repo.runs.transition(s, run_id, RunStatus.DONE)
        assert run.finished_at is not None
        assert run.phase is None
    async with sessions() as s:
        stored = await repo.runs.get(s, run_id)
        assert stored is not None
        assert stored.status is RunStatus.DONE


async def test_illegal_transition_is_rejected_and_rolled_back(sessions):
    run_id, _ = await new_run(sessions)
    with pytest.raises(InvalidTransition):
        async with sessions() as s, s.begin():
            await repo.runs.transition(s, run_id, RunStatus.DONE)
    async with sessions() as s:
        assert (await repo.runs.get_or_raise(s, run_id)).status is RunStatus.QUEUED


async def test_requeue_after_worker_loss_increments_attempt(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        await repo.runs.transition(s, run_id, RunStatus.PLANNING)
        run = await repo.runs.transition(s, run_id, RunStatus.QUEUED)
        assert run.attempt == 1


async def test_failed_run_stores_error_code(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        await repo.runs.transition(s, run_id, RunStatus.PLANNING)
        run = await repo.runs.transition(
            s, run_id, RunStatus.FAILED, error={"code": "deadline_exceeded", "message": "300 s"}
        )
        assert run.error == {"code": "deadline_exceeded", "message": "300 s"}


async def test_idempotency_key_is_unique(sessions):
    run_id, _ = await new_run(sessions, key="demo-key")
    with pytest.raises(IntegrityError):
        await new_run(sessions, key="demo-key")
    async with sessions() as s:
        found = await repo.runs.get_by_idempotency_key(s, "demo-key")
        assert found is not None
        assert found.id == run_id


async def test_check_constraint_rejects_unknown_status(sessions):
    run_id, _ = await new_run(sessions)
    with pytest.raises(IntegrityError, match="ck_research_runs_run_status"):
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE research_runs SET status = 'bogus' WHERE id = :id"), {"id": run_id})


async def test_concurrent_replans_get_consecutive_versions(sessions):
    run_id, _ = await new_run(sessions)

    async def add(i: int) -> int:
        async with sessions() as s, s.begin():
            return await repo.plans.add_version(s, run_id, {"round": i}, f"reason {i}")

    versions = await asyncio.gather(*(add(i) for i in range(5)))
    assert sorted(versions) == [1, 2, 3, 4, 5]
    async with sessions() as s:
        assert [p.version for p in await repo.plans.list_for_run(s, run_id)] == [1, 2, 3, 4, 5]


async def test_sources_are_deduplicated_by_normalized_url(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        first = await repo.sources.upsert(s, run_id, url="https://www.Example.org/a/?utm_source=x", title="A")
        second = await repo.sources.upsert(
            s, run_id, url="https://www.example.org/a", title="Other title", content_excerpt="body"
        )
    assert first.id == second.id
    assert second.title == "A"  # first title kept
    assert second.content_excerpt == "body"  # missing field filled in
    assert second.domain == "example.org"
    async with sessions() as s:
        assert len(await repo.sources.list_for_run(s, run_id)) == 1


async def test_mark_cited_records_citation_numbers(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        a = await repo.sources.upsert(s, run_id, url="https://example.org/a")
        b = await repo.sources.upsert(s, run_id, url="https://example.org/b")
        await repo.sources.mark_cited(s, run_id, {b.id: 1})
    async with sessions() as s:
        rows = {r.id: r for r in await repo.sources.list_for_run(s, run_id)}
    assert rows[b.id].cited
    assert rows[b.id].citation_number == 1
    assert not rows[a.id].cited


def make_report(title: str) -> ResearchReport:
    return ResearchReport(
        title=title,
        executive_summary="Summary [1].",
        sections=[ReportSection(heading="One", content="A [1]."), ReportSection(heading="Two", content="B.")],
        citations=[Citation(number=1, source_id="s1", url="https://example.org/a")],
    )


async def test_report_save_replaces_an_earlier_attempt(sessions):
    run_id, _ = await new_run(sessions)
    async with sessions() as s, s.begin():
        await repo.reports.save(s, run_id, make_report("First"), {"valid": 1})
        saved = await repo.reports.save(s, run_id, make_report("Second"), {"valid": 2})
    assert saved.title == "Second"
    assert saved.structured["sections"][0]["heading"] == "One"
    assert saved.markdown.startswith("# Second")
    async with sessions() as s:
        report = await repo.reports.get_for_run(s, run_id)
        assert report is not None
        assert report.citation_stats == {"valid": 2}


async def test_guardrail_events_store_findings_only(sessions):
    run_id, _ = await new_run(sessions)
    results = [
        GuardrailResult("query_hygiene", Stage.INPUT, Action.ALLOW),
        GuardrailResult(
            "prompt_injection_heuristic", Stage.INPUT, Action.FLAG, "ignore previous instructions"
        ),
    ]
    async with sessions() as s, s.begin():
        stored = await repo.guardrail_events.record(s, results, run_id=run_id, request_id="req-1")
    assert stored == 1
    async with sessions() as s:
        events = await repo.guardrail_events.list_for_run(s, run_id)
    assert [(e.guardrail, e.action) for e in events] == [("prompt_injection_heuristic", Action.FLAG)]


async def test_comparison_knows_when_all_runs_are_terminal(sessions):
    async with sessions() as s, s.begin():
        query = await repo.runs.create_query(s, "compare me")
        comparison = await repo.comparisons.create(s, query)
        comparison_id = comparison.id
    run_a, _ = await new_run(sessions, comparison_id=comparison_id)
    run_b, _ = await new_run(sessions, comparison_id=comparison_id)
    async with sessions() as s, s.begin():
        for run_id in (run_a, run_b):
            await repo.runs.transition(s, run_id, RunStatus.CANCELLED)
        assert await repo.comparisons.all_runs_terminal(s, comparison_id)
        loaded = await repo.comparisons.get(s, comparison_id, for_update=True)
        assert loaded is not None
        assert {r.id for r in loaded.runs} == {run_a, run_b}


async def test_enqueue_creates_a_queued_job(sessions):
    async with sessions() as s, s.begin():
        job = await repo.jobs.enqueue(s, JobType.RUN_RESEARCH, {"run_id": "x"}, traceparent="00-abc-def-01")
    assert job.status is JobStatus.QUEUED
    assert job.attempts == 0
    assert job.max_attempts == 3


async def test_deleting_a_query_cascades_to_everything_below_it(sessions):
    run_id, query_id = await new_run(sessions)
    async with sessions() as s, s.begin():
        await repo.plans.add_version(s, run_id, {"a": 1}, "initial")
        await repo.sources.upsert(s, run_id, url="https://example.org/a")
        await repo.reports.save(s, run_id, make_report("R"), {})
    async with sessions() as s, s.begin():
        await s.execute(delete(ResearchQuery).where(ResearchQuery.id == query_id))
    async with sessions() as s:
        for model in (ResearchRun, ResearchPlan, ResearchStep, Source):
            assert await s.scalar(select(func.count()).select_from(model)) == 0
