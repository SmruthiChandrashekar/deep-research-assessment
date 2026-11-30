import pytest

from app.core.config import get_settings
from app.db import repositories as repo
from app.domain.run_state import RunStatus
from scripts.seed import seed

pytestmark = pytest.mark.integration


async def test_seed_creates_a_finished_demo_run(sessions, database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()

    run_id = await seed()

    async with sessions() as s:
        runs = await repo.runs.list_runs(s)
        run = next(r for r in runs if str(r.id) == run_id)
        assert run.status is RunStatus.DONE
        assert run.finished_at is not None
        steps = await repo.steps.list_for_run(s, run.id)
        plans = await repo.plans.list_for_run(s, run.id)
        sources = await repo.sources.list_for_run(s, run.id)
        report = await repo.reports.get_for_run(s, run.id)
    assert len(plans) == 1
    assert len(sources) == 2
    assert all(src.cited for src in sources)
    assert report is not None
    assert "(demo)" in report.title
    tree = repo.steps.build_tree(steps)
    workers = [n for n in tree if n.step.name.startswith("agent.worker")]
    assert len(workers) == 2
    assert all(len(w.children) == 2 for w in workers)
