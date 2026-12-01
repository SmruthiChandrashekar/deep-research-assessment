"""The ``evaluate_comparison`` job: score every run of a comparison and store it.

1. Load (short transaction): the comparison, each run's report, cited sources and usage.
2. Evaluate (no transaction open while models are called): measured metrics,
   grounding per run, the pairwise judge per pair.
3. Store (short transaction, comparison row locked): one ``evaluations`` row per run,
   the winner, a summary, status ``done``. Re-running replaces earlier rows, so a
   retried job is safe.

If the judge is unavailable the comparison still completes on measured metrics,
and the summary says so; only database errors fail the job (and it is retried).
"""

from __future__ import annotations

import itertools
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.base import Budget, BudgetTracker, ModelGateway
from app.agents.recorder import OpenStep, StepHandle
from app.core import metrics as prom
from app.core.telemetry import span_attributes
from app.db import repositories as repo
from app.db.models import Evaluation, ResearchQuery, Source
from app.domain.enums import ComparisonStatus, StepType
from app.domain.report import ResearchReport
from app.domain.run_state import RunStatus
from app.evaluation.judge import PairResult, check_grounding, judge_pair
from app.evaluation.metrics import RunEvidence, SourceEvidence, measured
from app.evaluation.prompts import JUDGE_PROMPT_VERSION
from app.evaluation.scoring import score_runs, summarize
from app.llm.routing import ModelRole
from app.runtime import ResearchRuntime

log = logging.getLogger(__name__)
tracer = trace.get_tracer("deep_research.evaluation")

# Judge calls per comparison: 2 per pair (both orders) + 1 grounding check per run.
EVAL_BUDGET = Budget(max_steps=1, max_searches=1, max_llm_calls=30, max_tokens=500_000, deadline_seconds=900)


class SpanRecorder:
    """Records model calls as spans only. Evaluation is not a research run, so it
    writes no ``research_steps`` rows; its spans join the comparison's trace."""

    def __init__(self) -> None:
        self._seq = itertools.count(1)

    async def begin(
        self,
        step_type: StepType,
        name: str,
        input: dict[str, Any] | None = None,
        *,
        node: str | None = None,
        model: str | None = None,
    ) -> OpenStep:
        return OpenStep(
            handle=StepHandle(id=uuid.uuid4(), model=model),
            parent=None,
            seq=next(self._seq),
            step_type=step_type,
            name=name,
            node=node,
            input=input or {},
            started_at=datetime.now(UTC),
            t0=time.perf_counter(),
            span=tracer.start_span(name),
        )

    async def end(self, open_step: OpenStep, *, error: BaseException | None = None) -> None:
        span = open_step.span
        attributes = {**span_attributes("research.input", open_step.input), **open_step.handle.attributes}
        for key, value in attributes.items():
            span.set_attribute(key, value)
        if error is not None:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, f"{type(error).__name__}: {error}"[:500]))
        span.end()


# --------------------------------------------------------------------------- load


async def _load(session: AsyncSession, comparison_id: uuid.UUID) -> tuple[str, list[RunEvidence]] | None:
    comparison = await repo.comparisons.get(session, comparison_id)
    if comparison is None or comparison.status is not ComparisonStatus.EVALUATING:
        return None
    question = await session.scalar(select(ResearchQuery.text).where(ResearchQuery.id == comparison.query_id))
    evidence = []
    for run in sorted(comparison.runs, key=lambda r: r.architecture):
        e = RunEvidence(
            run_id=run.id,
            architecture=run.architecture,
            status=run.status.value,
            error_code=str((run.error or {}).get("code", "")),
            usage=dict(run.usage or {}),
            latency_seconds=(run.finished_at - run.started_at).total_seconds()
            if run.started_at and run.finished_at
            else None,
        )
        if run.status is RunStatus.DONE:
            report = await repo.reports.get_for_run(session, run.id)
            if report is not None:
                e.report = ResearchReport.model_validate(report.structured)
                e.citation_stats = dict(report.citation_stats or {})
                rows = (
                    await session.execute(
                        select(Source).where(Source.run_id == run.id, Source.citation_number.is_not(None))
                    )
                ).scalars()
                e.sources = {
                    s.citation_number: SourceEvidence(
                        s.citation_number, str(s.id), s.url, s.domain, s.content_excerpt or s.snippet or ""
                    )
                    for s in rows
                    if s.citation_number is not None
                }
        evidence.append(e)
    return question or "", evidence


# --------------------------------------------------------------------------- evaluate


async def evaluate_comparison(
    sessions: async_sessionmaker[AsyncSession], runtime: ResearchRuntime | None, comparison_id: uuid.UUID
) -> None:
    async with sessions() as session:
        loaded = await _load(session, comparison_id)
    if loaded is None:
        log.info("comparison is not awaiting evaluation", extra={"comparison_id": str(comparison_id)})
        return
    question, evidence = loaded
    metrics = {e.run_id: measured(e) for e in evidence}
    reports = [e for e in evidence if e.has_report]
    pairs: list[PairResult] = []
    judge_model, note = "none", ""

    if runtime is None:
        note = "no model runtime is configured"
    elif len(reports) < 2:
        note = "fewer than two runs produced a report"
    if runtime is not None and reports:
        llm: ModelGateway = runtime.gateway.for_run(
            BudgetTracker(EVAL_BUDGET), SpanRecorder(), architecture="evaluation"
        )
        judge_model = runtime.gateway.policy.resolve(ModelRole.JUDGE).targets[0].model
        for e in reports:
            try:
                grounding = await check_grounding(llm, e)
            except Exception as exc:  # the judge failing must not lose the measured metrics
                log.warning(
                    "grounding check failed", extra={"run_id": str(e.run_id), "error": repr(exc)[:300]}
                )
                metrics[e.run_id]["grounding_error"] = type(exc).__name__
                grounding = None
            if grounding:
                metrics[e.run_id].update(grounding)
        if len(reports) >= 2:
            try:
                for x, y in itertools.combinations(reports, 2):
                    pairs.append(await judge_pair(llm, question, x, y))
            except Exception as exc:
                log.warning("pairwise judge failed", extra={"error": repr(exc)[:300]})
                pairs, note = [], f"the judge was unavailable ({type(exc).__name__})"

    scores = score_runs(evidence, metrics, pairs)
    summary = summarize(scores, judge_model=judge_model, pairs=pairs, judge_note=note)
    winner = scores[0] if scores and scores[0].metrics.get("status") == "done" else None
    trace.get_current_span().set_attribute("eval.winner", winner.architecture if winner else "none")

    async with sessions() as session, session.begin():
        comparison = await repo.comparisons.get(session, comparison_id, for_update=True)
        if comparison is None or comparison.status is not ComparisonStatus.EVALUATING:
            return
        await session.execute(delete(Evaluation).where(Evaluation.comparison_id == comparison_id))
        session.add_all(
            Evaluation(
                comparison_id=comparison_id,
                run_id=s.run_id,
                metrics=s.metrics,
                judge_scores=s.judge,
                judge_model=judge_model,
                judge_prompt_version=JUDGE_PROMPT_VERSION,
                rationale=s.rationale,
                overall_score=s.overall,
                rank=s.rank,
            )
            for s in scores
        )
        comparison.winner_run_id = winner.run_id if winner else None
        comparison.summary = summary
        comparison.status = ComparisonStatus.DONE
        comparison.finished_at = datetime.now(UTC)
    prom.COMPARISONS.labels(winner.architecture if winner else "none").inc()
    log.info(
        "comparison evaluated",
        extra={"comparison_id": str(comparison_id), "winner": winner.architecture if winner else None},
    )
