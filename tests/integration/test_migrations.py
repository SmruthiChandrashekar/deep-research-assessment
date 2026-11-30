import asyncio

import pytest
from alembic import command
from sqlalchemy import pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.conftest import alembic_config

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "research_queries",
    "research_runs",
    "research_plans",
    "research_steps",
    "sources",
    "reports",
    "guardrail_events",
    "comparisons",
    "evaluations",
    "jobs",
}


def table_names(url: str) -> set[str]:
    async def fetch() -> set[str]:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.connect() as conn:
                rows = await conn.execute(
                    text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
                )
                return {r[0] for r in rows}
        finally:
            await engine.dispose()

    return asyncio.run(fetch())


def test_upgrade_downgrade_round_trip_and_no_model_drift(database_url):
    cfg = alembic_config(database_url)
    assert table_names(database_url) >= EXPECTED_TABLES

    command.downgrade(cfg, "base")
    assert table_names(database_url) == {"alembic_version"}

    command.upgrade(cfg, "head")
    assert table_names(database_url) >= EXPECTED_TABLES
    # Fails if the models and the migrated schema disagree.
    command.check(cfg)
