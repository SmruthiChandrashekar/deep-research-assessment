import asyncio

import pytest
from sqlalchemy import select

from app.agents.recorder import MAX_TEXT_CHARS, RunRecorder
from app.db import repositories as repo
from app.db.models import ResearchStep
from app.domain.enums import StepStatus, StepType

pytestmark = pytest.mark.integration


async def new_run_id(sessions):
    async with sessions() as s, s.begin():
        query = await repo.runs.create_query(s, "recorder test")
        run = await repo.runs.create_run(s, query=query, architecture="plan_parallel", budget={})
        return run.id


async def all_steps(sessions, run_id):
    async with sessions() as s:
        return await repo.steps.list_for_run(s, run_id)


async def test_parallel_branches_nest_under_their_own_parent(sessions):
    """Mirrors architecture B: three workers run at once, each with its own children."""
    run_id = await new_run_id(sessions)
    recorder = await RunRecorder.open(run_id, sessions)

    async def worker(i: int) -> None:
        async with recorder.step(StepType.WORKER, f"agent.worker[{i}]", {"i": i}, node="worker"):
            await asyncio.sleep(0.01 * (3 - i))  # finish in a different order than started
            async with recorder.step(StepType.SEARCH, "tool.web_search", {"q": f"q{i}"}):
                await asyncio.sleep(0)
            async with recorder.step(StepType.LLM_CALL, "llm.chat", model="fake") as s:
                s.tokens_in, s.tokens_out = 10, 5

    async with recorder.step(StepType.NODE, "research.run"):
        await asyncio.gather(*(worker(i) for i in range(3)))

    steps = await all_steps(sessions, run_id)
    by_id = {s.id: s for s in steps}
    root = next(s for s in steps if s.name == "research.run")
    workers = [s for s in steps if s.step_type is StepType.WORKER]

    assert len(steps) == 1 + 3 * 3
    assert all(s.status is StepStatus.OK for s in steps)
    assert all(w.parent_step_id == root.id for w in workers)
    for child in (s for s in steps if s.step_type in {StepType.SEARCH, StepType.LLM_CALL}):
        parent = by_id[child.parent_step_id]
        assert parent.step_type is StepType.WORKER
        assert child.input.get("q", f"q{parent.input['i']}") == f"q{parent.input['i']}"
    assert sorted(s.seq for s in steps) == list(range(1, 11))

    tree = repo.steps.build_tree(steps)
    assert len(tree) == 1
    assert len(tree[0].children) == 3
    assert all(len(w.children) == 2 for w in tree[0].children)


async def test_errors_are_recorded_and_re_raised(sessions):
    run_id = await new_run_id(sessions)
    recorder = await RunRecorder.open(run_id, sessions)
    with pytest.raises(RuntimeError, match="provider down"):
        async with recorder.step(StepType.LLM_CALL, "llm.chat"):
            raise RuntimeError("provider down")
    [step] = await all_steps(sessions, run_id)
    assert step.status is StepStatus.ERROR
    assert step.error == "RuntimeError: provider down"
    assert step.finished_at is not None


async def test_step_is_visible_as_running_while_in_progress(sessions):
    run_id = await new_run_id(sessions)
    recorder = await RunRecorder.open(run_id, sessions)
    async with recorder.step(StepType.SYNTHESIZE, "agent.synthesize", node="synthesize") as handle:
        async with sessions() as s:
            live = (await s.execute(select(ResearchStep).where(ResearchStep.id == handle.id))).scalar_one()
        assert live.status is StepStatus.RUNNING
        assert live.finished_at is None
        handle.output = {"sections": 3}
    [done] = await all_steps(sessions, run_id)
    assert done.status is StepStatus.OK
    assert done.output == {"sections": 3}
    assert done.node == "synthesize"
    assert done.latency_ms is not None


async def test_retry_continues_numbering_and_marks_the_attempt(sessions):
    run_id = await new_run_id(sessions)
    first = await RunRecorder.open(run_id, sessions)
    for name in ("a", "b"):
        async with first.step(StepType.NODE, name):
            pass
    second = await RunRecorder.open(run_id, sessions, attempt=1)
    async with second.step(StepType.NODE, "c"):
        pass
    steps = await all_steps(sessions, run_id)
    assert [(s.name, s.seq, s.attempt) for s in steps] == [("a", 1, 0), ("b", 2, 0), ("c", 3, 1)]


async def test_long_text_is_truncated_and_odd_types_are_stored(sessions):
    run_id = await new_run_id(sessions)
    recorder = await RunRecorder.open(run_id, sessions)
    async with recorder.step(StepType.FETCH, "tool.fetch", {"page": "x" * (MAX_TEXT_CHARS + 500)}) as h:
        h.output = {"run": run_id}  # a UUID, not JSON-native
    [step] = await all_steps(sessions, run_id)
    assert len(step.input["page"]) < MAX_TEXT_CHARS + 100
    assert step.input["page"].endswith("[truncated 500 chars]")
    assert step.output == {"run": str(run_id)}


async def test_save_plan_returns_increasing_versions(sessions):
    run_id = await new_run_id(sessions)
    recorder = await RunRecorder.open(run_id, sessions)
    assert await recorder.save_plan({"subquestions": ["a"]}, "initial") == 1
    assert await recorder.save_plan({"subquestions": ["a", "b"]}, "gap found") == 2
