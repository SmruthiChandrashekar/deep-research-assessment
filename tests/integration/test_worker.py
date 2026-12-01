import asyncio
import uuid

import pytest
from sqlalchemy import select, text

from app.db import repositories as repo
from app.db.models import Job
from app.domain.enums import JobStatus, JobType
from app.domain.run_state import RunStatus
from app.worker import queue

pytestmark = pytest.mark.integration


async def enqueue(sessions, n=1, max_attempts=3):
    async with sessions() as s, s.begin():
        for i in range(n):
            await repo.jobs.enqueue(s, JobType.EVALUATE_COMPARISON, {"i": i}, max_attempts=max_attempts)


async def test_concurrent_claims_never_take_the_same_job(sessions):
    await enqueue(sessions, n=5)

    async def claim(worker_id):
        async with sessions() as s, s.begin():
            return await queue.claim(s, worker_id)

    jobs = await asyncio.gather(*(claim(f"w{i}") for i in range(8)))
    claimed = [j.id for j in jobs if j is not None]
    assert len(claimed) == 5
    assert len(set(claimed)) == 5
    assert all(j.attempts == 1 for j in jobs if j)


async def test_retry_uses_backoff_then_fails_after_max_attempts(sessions):
    await enqueue(sessions, max_attempts=2)
    async with sessions() as s, s.begin():
        job = await queue.claim(s, "w")
        assert await queue.retry_or_fail(s, job.id, "w", "boom", base_delay_seconds=60) is JobStatus.QUEUED
    async with sessions() as s, s.begin():
        assert await queue.claim(s, "w") is None  # backoff: not ready yet
        await s.execute(text("UPDATE jobs SET run_after = now()"))
    async with sessions() as s, s.begin():
        job = await queue.claim(s, "w")
        assert job.attempts == 2
        assert await queue.retry_or_fail(s, job.id, "w", "boom again") is JobStatus.FAILED
    async with sessions() as s:
        stored = await s.get(Job, job.id)
        assert stored.status is JobStatus.FAILED
        assert stored.last_error == "boom again"


async def test_only_the_holding_worker_can_complete_a_job(sessions):
    await enqueue(sessions)
    async with sessions() as s, s.begin():
        job = await queue.claim(s, "owner")
        await queue.complete(s, job.id, "intruder")
    async with sessions() as s:
        assert (await s.get(Job, job.id)).status is JobStatus.RUNNING


async def new_run_with_job(sessions, max_attempts=3):
    async with sessions() as s, s.begin():
        query = await repo.runs.create_query(s, "reaper test query")
        run = await repo.runs.create_run(s, query=query, architecture="react", budget={})
        await repo.jobs.enqueue(s, JobType.RUN_RESEARCH, {"run_id": str(run.id)}, max_attempts=max_attempts)
        return run.id


async def simulate_dead_worker(sessions, run_id):
    """Claim the job and move the run along, then let the heartbeat go stale."""
    async with sessions() as s, s.begin():
        await queue.claim(s, "dead-worker")
        await repo.runs.transition(s, run_id, RunStatus.PLANNING)
        await s.execute(text("UPDATE jobs SET heartbeat_at = now() - interval '10 minutes'"))


async def test_reaper_requeues_a_dead_workers_job_and_run(sessions, worker):
    run_id = await new_run_with_job(sessions)
    await simulate_dead_worker(sessions, run_id)

    assert await worker.reap_once() == 1
    async with sessions() as s:
        run = await repo.runs.get(s, run_id)
        assert run.status is RunStatus.QUEUED
        assert run.attempt == 1
        job = (await s.execute(text("SELECT status, last_error FROM jobs"))).one()
        assert job.status == "queued"
        assert job.last_error == "worker heartbeat lost"

    # The next worker picks it up and finishes the run.
    assert await worker.run_once()
    async with sessions() as s:
        assert (await repo.runs.get(s, run_id)).status is RunStatus.DONE


async def test_reaper_fails_the_run_after_the_last_attempt(sessions, worker):
    run_id = await new_run_with_job(sessions, max_attempts=1)
    await simulate_dead_worker(sessions, run_id)

    await worker.reap_once()
    async with sessions() as s:
        run = await repo.runs.get(s, run_id)
        assert run.status is RunStatus.FAILED
        assert run.error["code"] == "worker_lost"


async def test_fresh_heartbeats_are_not_reaped(sessions, worker):
    run_id = await new_run_with_job(sessions)
    async with sessions() as s, s.begin():
        await queue.claim(s, "alive")
    assert await worker.reap_once() == 0
    async with sessions() as s:
        assert (await repo.runs.get(s, run_id)).status is RunStatus.QUEUED


async def test_job_for_an_already_cancelled_run_is_a_no_op(sessions, worker):
    run_id = await new_run_with_job(sessions)
    async with sessions() as s, s.begin():
        await repo.runs.transition(s, run_id, RunStatus.CANCELLED)
    assert await worker.run_once()
    async with sessions() as s:
        assert (await repo.runs.get(s, run_id)).status is RunStatus.CANCELLED
        steps = await repo.steps.list_for_run(s, uuid.UUID(str(run_id)))
    assert steps == []


async def test_shutdown_stops_claiming_and_lets_in_flight_jobs_finish(sessions, worker):
    """SIGTERM sets ``stop``: the worker finishes the job it holds, claims nothing
    new, and exits (docs/adr/001-postgres-job-queue.md)."""
    started, finished = asyncio.Event(), asyncio.Event()

    async def slow_job(job):
        started.set()
        await asyncio.sleep(0.3)
        finished.set()

    worker.handlers[JobType.EVALUATE_COMPARISON] = slow_job
    await enqueue(sessions)
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop))
    await asyncio.wait_for(started.wait(), timeout=5)
    stop.set()
    await enqueue(sessions)  # arrives after shutdown began: must stay queued
    await asyncio.wait_for(loop, timeout=5)

    assert finished.is_set()  # the in-flight job was not cut off
    async with sessions() as s:
        statuses = [j.status.value for j in (await s.execute(select(Job).order_by(Job.id))).scalars()]
    assert statuses == ["done", "queued"]
