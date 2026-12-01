"""Integration fixtures: a dedicated ``<db>_test`` database, migrated once per session
and truncated before each test, so developer data is never touched."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import pool, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.db.session import create_engine, create_sessionmaker
from app.main import create_app
from app.runtime import ResearchRuntime
from app.worker.worker import Worker

ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "jobs, guardrail_events, evaluations, reports, sources, research_steps, "
    "research_plans, research_runs, comparisons, research_queries"
)


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


async def _ensure_database(admin_url: str, name: str) -> bool:
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
        return True
    except Exception:
        return False
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def database_url() -> str:
    base = make_url(Settings().database_url)
    test_db = f"{base.database}_test"
    if not asyncio.run(_ensure_database(base.render_as_string(hide_password=False), test_db)):
        pytest.skip(f"PostgreSQL not reachable at {base.host}:{base.port}")
    url = base.set(database=test_db).render_as_string(hide_password=False)
    cfg = alembic_config(url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    return url


@pytest.fixture
def app_settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=database_url,
        log_json=False,
        rate_limit_per_minute=10_000,
        submit_rate_limit_per_minute=10_000,
        cancel_poll_seconds=0.05,
        llm_retry_initial_seconds=0,
        worker_heartbeat_seconds=0.05,
        llm_provider="fake",
        judge_provider="fake",
        search_provider="fake",
    )


@pytest.fixture
async def client(
    app_settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> AsyncIterator[AsyncClient]:
    """The real app (gateway, routes, lifespan) over ASGI, on the test database."""
    app = create_app(app_settings)
    async with running(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[None]:
    """Run the app's lifespan in a task of its own, as a server would. The MCP
    transport's task group must close in the task that opened it, and an async
    fixture's teardown runs in a different task from its setup."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def lifespan() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    ready = asyncio.create_task(started.wait())
    await asyncio.wait({task, ready}, return_when=asyncio.FIRST_COMPLETED)
    ready.cancel()
    if task.done():
        task.result()  # startup failed: raise its error
    try:
        yield
    finally:
        stop.set()
        await task


@pytest.fixture
async def runtime(app_settings: Settings) -> AsyncIterator[ResearchRuntime]:
    """Offline research runtime: fake model, fake web, no retry delays."""
    rt = ResearchRuntime.build(app_settings)
    await rt.start()
    try:
        yield rt
    finally:
        await rt.aclose()


@pytest.fixture
def worker(
    app_settings: Settings, sessions: async_sessionmaker[AsyncSession], runtime: ResearchRuntime
) -> Worker:
    return Worker(
        app_settings, sessions, runtime=runtime, worker_id="test-worker", retry_base_delay_seconds=0
    )


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(Settings(), database_url=database_url)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    try:
        yield create_sessionmaker(engine)
    finally:
        await engine.dispose()
