from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

# Port 1 on localhost refuses connections immediately, standing in for a down database.
UNREACHABLE_DB = "postgresql+asyncpg://research:research@127.0.0.1:1/research"


def make_client() -> TestClient:
    settings = Settings(
        _env_file=None, database_url=UNREACHABLE_DB, db_connect_timeout_seconds=1, log_json=False
    )
    return TestClient(create_app(settings))


def test_health_is_ok_even_when_database_is_down():
    with make_client() as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_reports_503_when_database_is_down():
    with make_client() as client:
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "unavailable"}}


def test_openapi_lists_health_routes():
    with make_client() as client:
        paths = client.get("/openapi.json").json()["paths"]
    assert {"/health", "/ready"} <= set(paths)
