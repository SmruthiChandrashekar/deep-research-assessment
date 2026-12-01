"""Exercise the Phase 6 tool chain once, end to end, and print what happened.

    uv run python -m scripts.tool_smoke "How do heat pumps perform in cold climates?"

Uses the providers from your settings (offline fakes by default without keys):
web search → read the top sources → verified evidence notes → one structured
model call (a research plan). Everything is recorded on a real run in the
database, so the result can also be inspected through /research/{id}/trace.
"""

from __future__ import annotations

import asyncio
import sys

from pydantic import BaseModel, Field

from app.agents.base import Budget, BudgetTracker
from app.agents.recorder import RunRecorder
from app.core.config import get_settings
from app.db import repositories as repo
from app.db.session import create_engine, create_sessionmaker
from app.llm.routing import ModelRole
from app.runtime import ResearchRuntime


class SmokePlan(BaseModel):
    subquestions: list[str] = Field(min_length=2, max_length=4)


async def smoke(query: str) -> str:
    settings = get_settings()
    engine = create_engine(settings)
    sessions = create_sessionmaker(engine)
    runtime = ResearchRuntime.build(settings)
    await runtime.start()
    try:
        async with sessions() as s, s.begin():
            q = await repo.runs.create_query(s, f"[tool smoke] {query}")
            run = await repo.runs.create_run(s, query=q, architecture="react", budget={})
            run_id = run.id
        recorder = await RunRecorder.open(run_id, sessions)
        tracker = BudgetTracker(Budget())
        llm, tools = runtime.for_run(
            run_id=run_id,
            recorder=recorder,
            tracker=tracker,
            sessions=sessions,
            allowed_tools=frozenset({"web_search", "read_source", "finish"}),
            architecture="react",
            question=query,
        )
        out = sys.stdout.write
        out(
            f"providers: llm={settings.llm_provider} judge={settings.judge_provider} search={settings.search_provider}\n"
        )
        refs = await tools.search(query)
        out(f"\nsearch: {len(refs)} results\n")
        for ref in refs:
            out(f"  [{ref.number}] {ref.title} — {ref.url}\n")
        useful = 0
        for ref in refs:  # read on until two sources give evidence
            if useful == 2:
                break
            notes = await tools.read(ref, question=query)
            useful += bool(notes)
            out(f"\nread [{ref.number}]: {len(notes)} verified notes\n")
            for note in notes:
                out(f'  - {note.claim}\n    "{note.quote}"\n')
        plan = await llm.structured(
            ModelRole.PLANNER, f"Split this research question into sub-questions: {query}", SmokePlan
        )
        out(f"\nplan: {plan.subquestions}\n")
        out(f"\nusage: {tracker.usage}\nrun: {run_id}\n")
        return str(run_id)
    finally:
        await runtime.aclose()
        await engine.dispose()


def main() -> None:
    # Web text contains characters the Windows console code page cannot print.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    query = " ".join(sys.argv[1:]) or "How do heat pumps perform in cold climates?"
    asyncio.run(smoke(query))


if __name__ == "__main__":
    main()
