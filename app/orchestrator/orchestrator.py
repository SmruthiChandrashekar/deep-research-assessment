"""The run orchestrator: executes one research run from start to finish.

It is the only code that changes a run's status, always through
``repo.runs.transition`` (which enforces the state machine). For each run it:

1. moves the run to ``planning`` (or recovers a run left mid-flight by a dead worker);
2. builds the ``RunContext``: budget, recorder, guardrails, model gateway, tools;
3. runs the architecture's LangGraph graph under the run's deadline, while a
   watcher stops it within a few seconds if the run is cancelled;
4. runs output guardrails on the report, stores it, and moves the run to ``done``;
5. on any failure, moves the run to ``failed`` with an error code and keeps the
   steps recorded so far;
6. if the run belongs to a comparison and was the last to finish, queues the
   comparison's evaluation.

See docs/ARCHITECTURE.md §6.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.base import (
    AllWorkersFailed,
    ArchitectureOptions,
    Budget,
    BudgetTracker,
    ModelGateway,
    PhaseCallback,
    ResearchArchitecture,
    ResearchTools,
    RunContext,
)
from app.agents.citations import validate_citations
from app.agents.recorder import RunRecorder
from app.agents.registry import UnknownArchitecture, get_architecture
from app.core import metrics
from app.core.context import run_id_var
from app.db import repositories as repo
from app.db.models import ResearchQuery
from app.domain.enums import StepType
from app.domain.report import ResearchReport
from app.domain.run_state import FailureCode, InvalidTransition, RunPhase, RunStatus, is_terminal
from app.guardrails.base import Action, GuardrailPipeline, GuardrailResult, Stage
from app.guardrails.output import output_guardrails
from app.llm.errors import ProviderUnavailable
from app.orchestrator.collaborators import UnavailableModelGateway, UnavailableTools
from app.runtime import ResearchRuntime
from app.services import comparisons as comparison_service
from app.tools.search import SearchUnavailable

log = logging.getLogger(__name__)


class RunCancelled(Exception):
    """The run was cancelled while it was being executed."""


class RunOrchestrator:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        cancel_poll_seconds: float = 2.0,
        runtime: ResearchRuntime | None = None,
    ) -> None:
        self.sessions = sessions
        self.cancel_poll_seconds = cancel_poll_seconds
        self.runtime = runtime

    # ------------------------------------------------------------------ public

    async def execute(self, run_id: uuid.UUID) -> RunStatus:
        """Run research for ``run_id``. Returns the final status. Errors in the
        research itself end as a ``failed`` run; only infrastructure errors (for
        example, the database going away) propagate so the job can be retried."""
        token = run_id_var.set(str(run_id))
        try:
            started = await self._start(run_id)
            if started is None:
                return await self._current_status(run_id)
            architecture_name, query_text, budget, attempt, comparison_id = started
            span = trace.get_current_span()
            span.set_attribute("research.run_id", str(run_id))
            span.set_attribute("research.architecture", architecture_name)
            t0 = time.perf_counter()
            try:
                status = await self._research(run_id, architecture_name, query_text, budget, attempt)
            finally:
                if comparison_id is not None:
                    await self._maybe_start_evaluation(comparison_id)
            await self._observe_run(run_id, architecture_name, status, time.perf_counter() - t0)
            return status
        finally:
            run_id_var.reset(token)

    # ------------------------------------------------------------------ steps

    async def _start(self, run_id: uuid.UUID) -> tuple[str, str, Budget, int, uuid.UUID | None] | None:
        async with self.sessions() as session, session.begin():
            run = await repo.runs.get_or_raise(session, run_id, for_update=True)
            if is_terminal(run.status):
                log.info("run already finished; nothing to do", extra={"status": run.status.value})
                return None
            if run.status in (RunStatus.PLANNING, RunStatus.RUNNING):
                # The previous attempt's worker died without the reaper noticing yet.
                run = await repo.runs.transition(session, run_id, RunStatus.QUEUED)
            run = await repo.runs.transition(session, run_id, RunStatus.PLANNING)
            query_text = await session.scalar(
                select(ResearchQuery.text).where(ResearchQuery.id == run.query_id)
            )
            known = {f.name for f in dataclasses.fields(Budget)}
            budget = Budget(**{k: v for k, v in run.budget.items() if k in known})
            log.info("run started", extra={"architecture": run.architecture, "attempt": run.attempt})
            return run.architecture, query_text or "", budget, run.attempt, run.comparison_id

    async def _research(
        self, run_id: uuid.UUID, architecture_name: str, query: str, budget: Budget, attempt: int
    ) -> RunStatus:
        try:
            architecture = get_architecture(architecture_name)
        except UnknownArchitecture as exc:
            return await self._fail(run_id, FailureCode.INTERNAL_ERROR, str(exc))

        recorder = await RunRecorder.open(run_id, self.sessions, attempt=attempt)
        tracker = BudgetTracker(budget)
        llm: ModelGateway
        tools: ResearchTools
        if self.runtime is not None:
            llm, tools = self.runtime.for_run(
                run_id=run_id,
                recorder=recorder,
                tracker=tracker,
                sessions=self.sessions,
                allowed_tools=architecture.allowed_tools,
                architecture=architecture_name,
                question=query,
            )
        else:
            llm, tools = UnavailableModelGateway(), UnavailableTools()
        ctx = RunContext(
            run_id=run_id,
            query=query,
            budget=tracker,
            llm=llm,
            tools=tools,
            recorder=recorder,
            guardrails=GuardrailPipeline(),
            set_phase=self._phase_setter(run_id),
            save_plan=recorder.save_plan,
            options=self._options(),
        )

        try:
            async with recorder.step(
                StepType.NODE, "research.run", {"architecture": architecture_name, "attempt": attempt}
            ) as root:
                report = await self._run_graph(run_id, architecture, ctx, budget.deadline_seconds)
                root.output = {"sections": len(report.sections), "limitations": len(report.limitations)}
        except RunCancelled:
            log.info("run cancelled")
            return RunStatus.CANCELLED
        except TimeoutError:
            return await self._fail(
                run_id,
                FailureCode.DEADLINE_EXCEEDED,
                f"Deadline of {budget.deadline_seconds:.0f} s reached.",
                usage=self._usage(tracker),
            )
        except AllWorkersFailed as exc:
            return await self._fail(
                run_id, FailureCode.ALL_WORKERS_FAILED, str(exc), usage=self._usage(tracker)
            )
        except (ProviderUnavailable, SearchUnavailable) as exc:
            return await self._fail(
                run_id, FailureCode.PROVIDER_UNAVAILABLE, str(exc), usage=self._usage(tracker)
            )
        except Exception as exc:
            if await self._current_status(run_id) is RunStatus.CANCELLED:
                return RunStatus.CANCELLED
            log.exception("research failed")
            return await self._fail(
                run_id, FailureCode.INTERNAL_ERROR, f"{type(exc).__name__}: {exc}", usage=self._usage(tracker)
            )

        return await self._finish(run_id, report, ctx)

    async def _run_graph(
        self, run_id: uuid.UUID, architecture: ResearchArchitecture, ctx: RunContext, deadline: float
    ) -> ResearchReport:
        graph_task = asyncio.create_task(architecture.run(ctx))
        cancelled = asyncio.Event()
        watcher = asyncio.create_task(self._watch_for_cancel(run_id, graph_task, cancelled))
        try:
            # wait_for cancels the graph task itself when the deadline passes.
            return await asyncio.wait_for(graph_task, timeout=deadline)
        except asyncio.CancelledError:
            if cancelled.is_set():
                raise RunCancelled from None
            raise
        finally:
            watcher.cancel()

    async def _watch_for_cancel(
        self, run_id: uuid.UUID, graph_task: asyncio.Task[Any], cancelled: asyncio.Event
    ) -> None:
        while not graph_task.done():
            await asyncio.sleep(self.cancel_poll_seconds)
            if await self._current_status(run_id) is RunStatus.CANCELLED:
                cancelled.set()
                graph_task.cancel()
                return

    async def _finish(self, run_id: uuid.UUID, report: ResearchReport, ctx: RunContext) -> RunStatus:
        async with ctx.recorder.step(
            StepType.NODE, "guardrail.output", {"sections": len(report.sections)}
        ) as check:
            outcome = await output_guardrails().run(Stage.OUTPUT, report)
            findings = list(outcome.findings)
            blocking = outcome.blocking_result
            if blocking is None:
                # citation_validity: drop [n] markers that point to sources this run never retrieved.
                sources = ctx.tools.sources()
                final, stats = validate_citations(ResearchReport.model_validate(outcome.value), sources)
                check.output = {
                    "action": "redact" if stats["invalid"] else "pass",
                    "citations_valid": stats["valid"],
                    "citations_removed": stats["invalid"],
                    "uncited_paragraphs": stats["uncited_paragraphs"],
                }
            else:
                check.output = {"action": "block", "guardrail": blocking.guardrail}
        if blocking is not None:
            async with self.sessions() as session, session.begin():
                await repo.guardrail_events.record(session, findings, run_id=run_id)
            return await self._fail(
                run_id, FailureCode.GUARDRAIL_BLOCKED, f"{blocking.guardrail}: {blocking.reason}"
            )
        if stats["invalid"]:
            findings.append(
                GuardrailResult(
                    "citation_validity",
                    Stage.OUTPUT,
                    Action.REDACT,
                    f"removed {stats['invalid']} citation(s) to sources the run never retrieved",
                    replacement=None,
                )
            )
        by_number = {s.number: s.id for s in sources}
        try:
            async with self.sessions() as session, session.begin():
                await repo.guardrail_events.record(session, findings, run_id=run_id)
                await repo.reports.save(session, run_id, final, stats)
                await repo.sources.mark_cited(
                    session, run_id, {by_number[c.number]: c.number for c in final.citations}
                )
                await repo.runs.update_usage(session, run_id, self._usage(ctx.budget))
                await repo.runs.transition(session, run_id, RunStatus.DONE)
        except InvalidTransition:
            # Cancelled between the graph finishing and this write; cancellation wins.
            return await self._current_status(run_id)
        log.info("run done")
        return RunStatus.DONE

    async def _fail(
        self, run_id: uuid.UUID, code: FailureCode, message: str, *, usage: dict[str, Any] | None = None
    ) -> RunStatus:
        try:
            async with self.sessions() as session, session.begin():
                if usage is not None:
                    await repo.runs.update_usage(session, run_id, usage)
                await repo.runs.transition(
                    session, run_id, RunStatus.FAILED, error={"code": code.value, "message": message[:2_000]}
                )
        except InvalidTransition:
            return await self._current_status(run_id)
        log.warning("run failed", extra={"code": code.value, "reason": message[:500]})
        return RunStatus.FAILED

    # ------------------------------------------------------------------ helpers

    def _phase_setter(self, run_id: uuid.UUID) -> PhaseCallback:
        current: dict[str, RunPhase | None] = {"phase": None}
        lock = asyncio.Lock()

        async def set_phase(phase: RunPhase) -> None:
            async with lock:
                if current["phase"] is phase:
                    return
                async with self.sessions() as session, session.begin():
                    run = await repo.runs.get_or_raise(session, run_id, for_update=True)
                    if run.status is RunStatus.CANCELLED:
                        raise RunCancelled
                    if run.status is RunStatus.PLANNING:
                        await repo.runs.transition(session, run_id, RunStatus.RUNNING, phase=phase)
                    elif run.status is RunStatus.RUNNING:
                        await repo.runs.set_phase(session, run_id, phase)
                current["phase"] = phase

        return set_phase

    async def _observe_run(
        self, run_id: uuid.UUID, architecture: str, status: RunStatus, seconds: float
    ) -> None:
        """Count the finished run and put its outcome on the job span."""
        error_code = ""
        if status is RunStatus.FAILED:
            async with self.sessions() as session:
                run = await repo.runs.get_or_raise(session, run_id)
                error_code = str((run.error or {}).get("code", ""))
        metrics.RUNS.labels(architecture, status.value, error_code).inc()
        metrics.RUN_DURATION.labels(architecture).observe(seconds)
        span = trace.get_current_span()
        span.set_attribute("research.status", status.value)
        if error_code:
            span.set_attribute("research.error_code", error_code)
            span.set_status(Status(StatusCode.ERROR, error_code))

    async def _current_status(self, run_id: uuid.UUID) -> RunStatus:
        async with self.sessions() as session:
            run = await repo.runs.get_or_raise(session, run_id)
            return run.status

    async def _maybe_start_evaluation(self, comparison_id: uuid.UUID) -> None:
        try:
            async with self.sessions() as session, session.begin():
                # Continue the current trace, so a comparison's runs and its
                # evaluation are one trace (the runs share the /compare request's).
                carrier: dict[str, str] = {}
                propagate.inject(carrier)
                queued = await comparison_service.advance(
                    session,
                    comparison_id,
                    traceparent=carrier.get("traceparent"),
                    max_attempts=self.runtime.settings.job_max_attempts if self.runtime else 3,
                )
                if queued:
                    log.info(
                        "comparison advanced", extra={"comparison_id": str(comparison_id), "queued": queued}
                    )
        except Exception:
            log.exception(
                "could not queue comparison evaluation", extra={"comparison_id": str(comparison_id)}
            )

    def _options(self) -> ArchitectureOptions:
        if self.runtime is None:
            return ArchitectureOptions()
        s = self.runtime.settings
        return ArchitectureOptions(
            worker_fanout=s.worker_fanout,
            sources_per_question=s.sources_per_question,
            critique_threshold=s.critique_threshold,
            max_revisions=s.max_revisions,
        )

    @staticmethod
    def _usage(tracker: BudgetTracker) -> dict[str, Any]:
        return dataclasses.asdict(tracker.usage)
