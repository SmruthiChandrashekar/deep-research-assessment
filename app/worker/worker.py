"""The worker: claims jobs, runs them with a heartbeat, retries failures, and
reaps jobs whose worker died.

``Worker.run_once()`` processes at most one job and is what tests call;
``Worker.run_forever()`` is the production loop with bounded concurrency.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import uuid
from collections.abc import Awaitable, Callable

from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import metrics
from app.core.config import Settings
from app.db import repositories as repo
from app.domain.enums import JobStatus, JobType
from app.domain.run_state import FailureCode, InvalidTransition, RunStatus
from app.evaluation.evaluator import evaluate_comparison
from app.orchestrator.orchestrator import RunOrchestrator
from app.runtime import ResearchRuntime
from app.services import comparisons as comparison_service
from app.worker import queue

log = logging.getLogger("app.worker")
tracer = trace.get_tracer("deep_research.worker")

Handler = Callable[[queue.ClaimedJob], Awaitable[None]]


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"


class Worker:
    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        orchestrator: RunOrchestrator | None = None,
        *,
        runtime: ResearchRuntime | None = None,
        worker_id: str | None = None,
        retry_base_delay_seconds: float = 10.0,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.orchestrator = orchestrator or RunOrchestrator(
            sessions, cancel_poll_seconds=settings.cancel_poll_seconds, runtime=runtime
        )
        self.worker_id = worker_id or default_worker_id()
        self.retry_base_delay_seconds = retry_base_delay_seconds
        self.runtime = runtime
        self.handlers: dict[JobType, Handler] = {
            JobType.RUN_RESEARCH: self._run_research,
            JobType.EVALUATE_COMPARISON: self._evaluate_comparison,
        }

    # ------------------------------------------------------------------ one job

    async def run_once(self) -> bool:
        """Claim and process one job. Returns False when the queue had nothing ready."""
        async with self.sessions() as session, session.begin():
            job = await queue.claim(session, self.worker_id)
        if job is None:
            return False
        await self.process(job)
        return True

    async def drain(self, max_jobs: int = 100) -> int:
        """Process jobs until none are ready (used by tests and the seed/demo tools)."""
        processed = 0
        while processed < max_jobs and await self.run_once():
            processed += 1
        return processed

    async def process(self, job: queue.ClaimedJob) -> None:
        # Continue the trace the API started (its traceparent is on the job), so a
        # run is one trace across both processes. Everything the job records nests
        # under this consumer span.
        carrier = {"traceparent": job.traceparent} if job.traceparent else {}
        metrics.QUEUE_WAIT.labels(job.type.value).observe(job.waited_seconds)
        with tracer.start_as_current_span(
            f"job.{job.type.value}",
            context=propagate.extract(carrier),
            kind=SpanKind.CONSUMER,
            attributes={
                "messaging.system": "postgresql",
                "job.id": job.id,
                "job.attempt": job.attempts,
                "job.max_attempts": job.max_attempts,
                "job.queue_wait_seconds": round(job.waited_seconds, 3),
                **{f"job.{k}": str(v) for k, v in job.payload.items() if k.endswith("_id")},
            },
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            await self._process(job, span)

    async def _process(self, job: queue.ClaimedJob, span: trace.Span) -> None:
        beat = asyncio.create_task(self._heartbeat(job.id))
        try:
            log.info(
                "job started", extra={"job_id": job.id, "job_type": job.type.value, "attempt": job.attempts}
            )
            await self.handlers[job.type](job)
            async with self.sessions() as session, session.begin():
                await queue.complete(session, job.id, self.worker_id)
            log.info("job done", extra={"job_id": job.id})
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}"[:500]))
            log.exception("job failed", extra={"job_id": job.id})
            async with self.sessions() as session, session.begin():
                status = await queue.retry_or_fail(
                    session,
                    job.id,
                    self.worker_id,
                    f"{type(exc).__name__}: {exc}",
                    base_delay_seconds=self.retry_base_delay_seconds,
                )
            if status is JobStatus.FAILED and job.type is JobType.RUN_RESEARCH:
                await self._fail_run(job.payload, FailureCode.INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
        finally:
            beat.cancel()

    async def _heartbeat(self, job_id: int) -> None:
        while True:
            await asyncio.sleep(self.settings.worker_heartbeat_seconds)
            with contextlib.suppress(Exception):
                async with self.sessions() as session, session.begin():
                    await queue.heartbeat(session, job_id, self.worker_id)

    # ------------------------------------------------------------------ handlers

    async def _run_research(self, job: queue.ClaimedJob) -> None:
        await self.orchestrator.execute(uuid.UUID(job.payload["run_id"]))

    async def _evaluate_comparison(self, job: queue.ClaimedJob) -> None:
        await evaluate_comparison(self.sessions, self.runtime, uuid.UUID(job.payload["comparison_id"]))

    # ------------------------------------------------------------------ reaper

    async def reap_once(self) -> int:
        """Requeue jobs whose worker stopped sending heartbeats, and put their runs
        back to ``queued`` (or fail them with ``worker_lost`` after the last attempt)."""
        async with self.sessions() as session, session.begin():
            reaped = await queue.reap_stale(session, self.settings.job_stale_after_seconds)
        for job in reaped:
            log.warning("reaped stale job", extra={"job_id": job.id, "new_status": job.status.value})
            if job.type is not JobType.RUN_RESEARCH:
                continue
            if job.status is JobStatus.FAILED:
                await self._fail_run(job.payload, FailureCode.WORKER_LOST, "The worker stopped responding.")
            else:
                await self._requeue_run(job.payload)
        return len(reaped)

    async def _requeue_run(self, payload: dict[str, object]) -> None:
        run_id = uuid.UUID(str(payload["run_id"]))
        async with self.sessions() as session, session.begin():
            run = await repo.runs.get(session, run_id)
            if run is not None and run.status in (RunStatus.PLANNING, RunStatus.RUNNING):
                await repo.runs.transition(session, run_id, RunStatus.QUEUED)

    async def _fail_run(self, payload: dict[str, object], code: FailureCode, message: str) -> None:
        run_id = uuid.UUID(str(payload["run_id"]))
        with contextlib.suppress(InvalidTransition):
            async with self.sessions() as session, session.begin():
                run = await repo.runs.get(session, run_id)
                if run is None:
                    return
                await repo.runs.transition(
                    session, run_id, RunStatus.FAILED, error={"code": code.value, "message": message}
                )
                comparison_id = run.comparison_id
            if comparison_id is not None:
                async with self.sessions() as session, session.begin():
                    await comparison_service.advance(
                        session, comparison_id, max_attempts=self.settings.job_max_attempts
                    )

    # ------------------------------------------------------------------ loops

    async def run_forever(self, stop: asyncio.Event) -> None:
        slots = asyncio.Semaphore(self.settings.worker_concurrency)
        running: set[asyncio.Task[None]] = set()
        reaper = asyncio.create_task(self._reap_forever(stop))
        log.info(
            "worker started",
            extra={
                "worker_id": self.worker_id,
                "concurrency": self.settings.worker_concurrency,
                "llm_provider": self.settings.llm_provider,
                "search_provider": self.settings.search_provider,
            },
        )
        try:
            while not stop.is_set():
                await slots.acquire()
                try:
                    async with self.sessions() as session, session.begin():
                        job = await queue.claim(session, self.worker_id)
                except Exception:
                    slots.release()
                    log.exception("claim failed; retrying")
                    await self._sleep_or_stop(stop, self.settings.worker_poll_seconds)
                    continue
                if job is None:
                    slots.release()
                    await self._sleep_or_stop(stop, self.settings.worker_poll_seconds)
                    continue
                task = asyncio.create_task(self.process(job))
                running.add(task)

                def _done(t: asyncio.Task[None]) -> None:
                    running.discard(t)
                    slots.release()

                task.add_done_callback(_done)
        finally:
            # Graceful shutdown: stop claiming, let in-flight jobs finish.
            log.info("worker stopping", extra={"in_flight": len(running)})
            await asyncio.gather(*running, return_exceptions=True)
            reaper.cancel()
            log.info("worker stopped", extra={"worker_id": self.worker_id})

    async def _reap_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            with contextlib.suppress(Exception):
                await self.reap_once()
            await self._sleep_or_stop(stop, self.settings.reaper_interval_seconds)

    @staticmethod
    async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)
