"""Research routes: submit, status, result, trace, cancel, architectures, compare."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents import registry
from app.api.deps import current_trace, get_app_settings, get_session
from app.api.errors import ProblemError
from app.core.config import Settings
from app.core.context import request_id_var
from app.db import repositories as repo
from app.db.models import ResearchRun
from app.db.repositories.runs import RunNotFound
from app.domain.enums import ComparisonStatus
from app.domain.run_state import RunStatus
from app.guardrails.base import GuardrailResult, Stage
from app.guardrails.input import input_guardrails
from app.schemas.research import (
    ArchitectureOut,
    BudgetIn,
    CompareAccepted,
    CompareIn,
    ComparisonOut,
    ComparisonRunOut,
    EvaluationOut,
    GuardrailEventOut,
    PlanOut,
    Progress,
    QueryIn,
    RunAccepted,
    RunLinks,
    RunResultOut,
    RunStatusOut,
    SourceOut,
    TraceOut,
)
from app.services import comparisons as comparison_service
from app.services import research as research_service

router = APIRouter(prefix="/research", tags=["research"])

Session = Annotated[AsyncSession, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Unknown id"}}


def _not_found(kind: str, ident: uuid.UUID) -> ProblemError:
    return ProblemError(404, f"{kind} not found", f"No {kind.lower()} with id {ident}.", type_="not-found")


async def _check_input(
    session_factory: async_sessionmaker[AsyncSession], query: str
) -> list[GuardrailResult]:
    """Run input guardrails; a block is stored (without a run) and returned as 422."""
    outcome = await input_guardrails().run(Stage.INPUT, query)
    blocking = outcome.blocking_result
    if blocking is not None:
        async with session_factory() as session, session.begin():
            await repo.guardrail_events.record(session, outcome.findings, request_id=request_id_var.get())
        raise ProblemError(
            422,
            "Query rejected by input guardrail",
            blocking.reason,
            type_="guardrail-blocked",
            guardrail=blocking.guardrail,
        )
    return outcome.findings


def _resolve_architecture(name: str | None, settings: Settings) -> str:
    chosen = name or settings.default_architecture
    if chosen not in registry.ARCHITECTURES:
        raise ProblemError(
            422,
            "Unknown architecture",
            f"{chosen!r} is not available. Choose one of: {', '.join(registry.names())}.",
            type_="unknown-architecture",
            available=registry.names(),
        )
    return chosen


def _accepted(run: ResearchRun) -> RunAccepted:
    return RunAccepted(
        run_id=run.id, status=run.status, architecture=run.architecture, links=RunLinks.for_run(run.id)
    )


# --------------------------------------------------------------------------- submit


@router.post(
    "/query",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RunAccepted,
    summary="Submit a research query",
    responses={
        422: {"description": "Invalid body, unknown architecture, or blocked by an input guardrail"},
        429: {"description": "Rate limited"},
    },
)
async def submit_query(
    body: QueryIn,
    request: Request,
    response: Response,
    session: Session,
    settings: AppSettings,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> RunAccepted:
    """Validates the query, stores the run and its job in one transaction and returns
    at once. Research runs in the background; poll the `status` link. Repeating a
    request with the same `Idempotency-Key` returns the original run."""
    architecture = _resolve_architecture(body.architecture, settings)
    findings = await _check_input(request.app.state.sessionmaker, body.query)
    traceparent, trace_id = current_trace()
    try:
        async with session.begin():
            submitted = await research_service.submit(
                session,
                query_text=body.query,
                architecture=architecture,
                budget=body.budget.model_dump(),
                findings=findings,
                idempotency_key=idempotency_key,
                request_id=request_id_var.get(),
                traceparent=traceparent,
                trace_id=trace_id,
                max_attempts=settings.job_max_attempts,
            )
    except IntegrityError:
        # Two requests raced with the same Idempotency-Key; the other one won.
        async with request.app.state.sessionmaker() as fresh:
            existing = await repo.runs.get_by_idempotency_key(fresh, idempotency_key or "")
        if existing is None:
            raise
        submitted = research_service.Submitted(existing, created=False)
    response.headers["Location"] = f"/research/{submitted.run.id}/status"
    if not submitted.created:
        response.headers["Idempotent-Replay"] = "true"
    return _accepted(submitted.run)


# --------------------------------------------------------------------------- read


@router.get("/architectures", response_model=list[ArchitectureOut], summary="List the agent architectures")
async def list_architectures() -> list[ArchitectureOut]:
    return [
        ArchitectureOut(
            name=a.name,
            description=a.description,
            control_flow=a.control_flow,
            model_roles=[r.value for r in a.model_roles],
            allowed_tools=sorted(a.allowed_tools),
            implementation=a.implementation,
            default_budget=BudgetIn(),
            graph_mermaid=a.graph_mermaid(),
        )
        for a in registry.ARCHITECTURES.values()
    ]


async def _run_or_404(session: AsyncSession, run_id: uuid.UUID) -> ResearchRun:
    run = await repo.runs.get(session, run_id)
    if run is None:
        raise _not_found("Run", run_id)
    return run


async def _status_out(session: AsyncSession, run: ResearchRun) -> RunStatusOut:
    p = await research_service.progress(session, run.id)
    return RunStatusOut(
        run_id=run.id,
        architecture=run.architecture,
        status=run.status,
        phase=run.phase,
        attempt=run.attempt,
        progress=Progress(steps_completed=p.steps_completed, searches=p.searches, llm_calls=p.llm_calls),
        error=run.error,
        created_at=run.created_at,
        updated_at=run.updated_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


@router.get("/{run_id}/status", response_model=RunStatusOut, responses=NOT_FOUND, summary="Poll a run")
async def get_status(run_id: uuid.UUID, session: Session) -> RunStatusOut:
    return await _status_out(session, await _run_or_404(session, run_id))


@router.get(
    "/{run_id}/result",
    response_model=RunResultOut,
    summary="Get the final report",
    responses={
        **NOT_FOUND,
        202: {"description": "Still running; the body is the current status", "model": RunStatusOut},
        409: {"description": "The run failed or was cancelled"},
    },
)
async def get_result(run_id: uuid.UUID, session: Session) -> Any:
    run = await _run_or_404(session, run_id)
    if run.status in (RunStatus.FAILED, RunStatus.CANCELLED):
        raise ProblemError(
            409,
            f"Run {run.status.value}",
            (run.error or {}).get("message", f"The run is {run.status.value}."),
            type_=f"run-{run.status.value}",
            run_status=run.status.value,
            error=run.error,
        )
    if run.status is not RunStatus.DONE:
        status_body = await _status_out(session, run)
        return JSONResponse(
            status_body.model_dump(mode="json"),
            status_code=202,
            headers={"Retry-After": "5", "Location": f"/research/{run_id}/status"},
        )
    res = await research_service.result(session, run_id)
    if res.report is None:
        raise ProblemError(500, "Report missing", "The run is done but has no stored report.")
    return RunResultOut(
        run_id=run.id,
        architecture=run.architecture,
        status=run.status,
        query=res.query,
        report=res.report.structured,
        markdown=res.report.markdown,
        citation_stats=res.report.citation_stats,
        sources=[
            SourceOut(
                id=s.id,
                url=s.url,
                title=s.title,
                domain=s.domain,
                cited=s.cited,
                citation_number=s.citation_number,
            )
            for s in res.sources
        ],
        usage=run.usage,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


@router.get("/{run_id}/trace", response_model=TraceOut, responses=NOT_FOUND, summary="Get the recorded trace")
async def get_trace(run_id: uuid.UUID, session: Session, settings: AppSettings) -> TraceOut:
    try:
        t = await research_service.trace(session, run_id)
    except RunNotFound:
        raise _not_found("Run", run_id) from None
    return TraceOut(
        run_id=t.run.id,
        architecture=t.run.architecture,
        status=t.run.status,
        trace_id=t.run.trace_id,
        jaeger_url=f"{settings.jaeger_ui_url}/trace/{t.run.trace_id}" if t.run.trace_id else None,
        plans=[
            PlanOut(version=p.version, reason=p.reason, content=p.content, created_at=p.created_at)
            for p in t.plans
        ],
        steps=t.steps,
        guardrail_events=[
            GuardrailEventOut(
                stage=e.stage.value,
                guardrail=e.guardrail,
                action=e.action.value,
                reason=e.reason,
                created_at=e.created_at,
            )
            for e in t.guardrail_events
        ],
    )


@router.post(
    "/{run_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RunStatusOut,
    responses={**NOT_FOUND, 409: {"description": "The run already finished"}},
    summary="Cancel a run",
)
async def cancel_run(run_id: uuid.UUID, session: Session, settings: AppSettings) -> RunStatusOut:
    """A queued run never starts. A running run stops within a few seconds; the
    steps recorded so far stay available through `/trace`."""
    try:
        async with session.begin():
            run = await research_service.cancel(session, run_id)
            if run.comparison_id is not None:
                await comparison_service.advance(
                    session, run.comparison_id, max_attempts=settings.job_max_attempts
                )
    except RunNotFound:
        raise _not_found("Run", run_id) from None
    except research_service.RunAlreadyFinished as exc:
        raise ProblemError(
            409, "Run already finished", f"The run is {exc.status.value}.", type_="run-finished"
        ) from None
    return await _status_out(session, run)


# --------------------------------------------------------------------------- compare


@router.post(
    "/compare",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CompareAccepted,
    summary="Run one query on every architecture",
    responses={
        422: {"description": "Invalid body or blocked by an input guardrail"},
        429: {"description": "Rate limited"},
    },
)
async def compare(
    body: CompareIn, request: Request, response: Response, session: Session, settings: AppSettings
) -> CompareAccepted:
    """Starts one run per architecture with the same query and budget. When all of
    them finish, an evaluation job scores and ranks them (Phase 9)."""
    findings = await _check_input(request.app.state.sessionmaker, body.query)
    traceparent, trace_id = current_trace()
    async with session.begin():
        created = await comparison_service.create(
            session,
            query_text=body.query,
            architectures=registry.names(),
            budget=body.budget.model_dump(),
            findings=findings,
            request_id=request_id_var.get(),
            traceparent=traceparent,
            trace_id=trace_id,
            max_attempts=settings.job_max_attempts,
            sequential=settings.comparison_sequential,
        )
    comparison_id = created.comparison.id
    response.headers["Location"] = f"/research/compare/{comparison_id}"
    return CompareAccepted(
        comparison_id=comparison_id,
        status=ComparisonStatus.PENDING,
        run_ids={name: run.id for name, run in created.runs.items()},
        links={"comparison": f"/research/compare/{comparison_id}"},
    )


@router.get(
    "/compare/{comparison_id}", response_model=ComparisonOut, responses=NOT_FOUND, summary="Get a comparison"
)
async def get_comparison(comparison_id: uuid.UUID, session: Session) -> ComparisonOut:
    view = await comparison_service.get(session, comparison_id)
    if view is None:
        raise _not_found("Comparison", comparison_id)
    c = view.comparison
    architectures = {r.id: r.architecture for r in c.runs}
    return ComparisonOut(
        comparison_id=c.id,
        query=view.query,
        status=c.status,
        runs=[
            ComparisonRunOut(run_id=r.id, architecture=r.architecture, status=r.status, phase=r.phase)
            for r in sorted(c.runs, key=lambda r: r.architecture)
        ],
        evaluations=[
            EvaluationOut(
                run_id=e.run_id,
                architecture=architectures.get(e.run_id, ""),
                overall_score=e.overall_score,
                rank=e.rank,
                metrics=e.metrics,
                judge_scores=e.judge_scores,
                judge_model=e.judge_model,
                judge_prompt_version=e.judge_prompt_version,
                rationale=e.rationale,
            )
            for e in sorted(c.evaluations, key=lambda e: e.rank)
        ],
        winner_run_id=c.winner_run_id,
        summary=c.summary,
        created_at=c.created_at,
        finished_at=c.finished_at,
    )
