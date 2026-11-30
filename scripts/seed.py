"""Insert one finished demo run so /status, /result and /trace have data to show.

    uv run python -m scripts.seed        (or: make seed / ./scripts/dev.ps1 seed)

The run is clearly marked as demo data: the query starts with "[demo]" and every
source points at example.org. It goes through the real state machine, recorder
and repositories, so it also exercises the Phase 4 data layer end to end.
"""

from __future__ import annotations

import asyncio
import sys

from app.agents.recorder import RunRecorder
from app.core.config import get_settings
from app.db import repositories as repo
from app.db.session import create_engine, create_sessionmaker
from app.domain.enums import JobType, StepType
from app.domain.report import Citation, ReportSection, ResearchReport
from app.domain.run_state import RunPhase, RunStatus

DEMO_QUERY = "[demo] What are the main tradeoffs of solid-state batteries for electric vehicles?"
SUBQUESTIONS = [
    "How does energy density compare with lithium-ion cells?",
    "What blocks mass manufacturing today?",
]


async def seed() -> str:
    settings = get_settings()
    engine = create_engine(settings)
    sessions = create_sessionmaker(engine)
    try:
        async with sessions() as session, session.begin():
            query = await repo.runs.create_query(session, DEMO_QUERY)
            run = await repo.runs.create_run(
                session, query=query, architecture="plan_parallel", budget={"max_llm_calls": 40}
            )
            await repo.jobs.enqueue(session, JobType.RUN_RESEARCH, {"run_id": str(run.id), "demo": True})
            run_id = run.id

        async with sessions() as session, session.begin():
            await repo.runs.transition(session, run_id, RunStatus.PLANNING)

        recorder = await RunRecorder.open(run_id, sessions)
        async with recorder.step(StepType.PLAN, "agent.plan", {"query": DEMO_QUERY}, node="plan") as step:
            step.output = {"subquestions": SUBQUESTIONS}
        await recorder.save_plan({"subquestions": SUBQUESTIONS}, "initial decomposition")

        async with sessions() as session, session.begin():
            await repo.runs.transition(session, run_id, RunStatus.RUNNING, phase=RunPhase.RESEARCHING)

        source_ids = []
        for i, question in enumerate(SUBQUESTIONS):
            async with recorder.step(
                StepType.WORKER, f"agent.worker[{i}]", {"question": question}, node="worker"
            ):
                async with recorder.step(StepType.SEARCH, "tool.web_search", {"query": question}) as s:
                    s.output = {"results": 1}
                async with sessions() as session, session.begin():
                    source = await repo.sources.upsert(
                        session,
                        run_id,
                        url=f"https://example.org/demo/source-{i + 1}?utm_source=seed",
                        title=f"Demo source {i + 1}",
                        snippet="Demo data for local development.",
                    )
                    source_ids.append(source.id)
                async with recorder.step(
                    StepType.LLM_CALL, "llm.chat", {"role": "worker"}, model="fake"
                ) as s:
                    s.output = {"answer": f"Demo finding for: {question} [{i + 1}]"}
                    s.tokens_in, s.tokens_out = 120, 40

        async with sessions() as session, session.begin():
            await repo.runs.set_phase(session, run_id, RunPhase.SYNTHESIZING)
        async with recorder.step(StepType.SYNTHESIZE, "agent.synthesize", node="synthesize") as s:
            report = ResearchReport(
                title="Solid-state batteries for EVs (demo)",
                executive_summary="Demo report: higher energy density in the lab [1], hard to manufacture at scale [2].",
                sections=[
                    ReportSection(heading="Energy density", content="Lab cells beat lithium-ion [1]."),
                    ReportSection(heading="Manufacturing", content="Dendrites and cost remain issues [2]."),
                ],
                limitations=["Demo data only."],
                citations=[
                    Citation(number=n, source_id=str(sid), url=f"https://example.org/demo/source-{n}")
                    for n, sid in enumerate(source_ids, start=1)
                ],
            )
            s.output = {"sections": len(report.sections)}

        async with sessions() as session, session.begin():
            await repo.reports.save(
                session, run_id, report, {"valid": 2, "invalid": 0, "uncited_paragraphs": 0}
            )
            await repo.sources.mark_cited(
                session, run_id, {sid: n for n, sid in enumerate(source_ids, start=1)}
            )
            await repo.runs.update_usage(
                session, run_id, {"llm_calls": 2, "tokens_in": 240, "tokens_out": 80}
            )
            await repo.runs.transition(session, run_id, RunStatus.DONE)
        return str(run_id)
    finally:
        await engine.dispose()


def main() -> None:
    run_id = asyncio.run(seed())
    sys.stdout.write(f"seeded demo run {run_id}\n")


if __name__ == "__main__":
    main()
