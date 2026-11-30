"""Runs against a real PostgreSQL (CI service container or `docker compose up db`)."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.session import create_engine, ping
from app.main import create_app

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def settings() -> Settings:
    settings = Settings(log_json=False)

    async def reachable() -> bool:
        engine = create_engine(settings)
        try:
            return await ping(engine)
        finally:
            await engine.dispose()

    if not asyncio.run(reachable()):
        pytest.skip(f"PostgreSQL not reachable at DATABASE_URL ({settings.database_url.split('@')[-1]})")
    return settings


def test_ready_is_200_when_database_answers(settings):
    with TestClient(create_app(settings)) as client:
        response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}
