from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.errors import install_error_handlers
from app.core.config import Settings
from app.gateway import install_gateway
from app.gateway.rate_limit import TokenBucket


def make_client(**overrides) -> TestClient:
    settings = Settings(
        _env_file=None,
        rate_limit_per_minute=overrides.pop("rate_limit_per_minute", 1000),
        submit_rate_limit_per_minute=overrides.pop("submit_rate_limit_per_minute", 1000),
        **overrides,
    )
    app = FastAPI()
    install_error_handlers(app)
    install_gateway(app, settings)

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"pong": "yes"}

    @app.post("/research/query")
    async def submit(body: dict) -> dict:
        return {"received": len(str(body))}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return TestClient(app, raise_server_exceptions=False)


def test_request_id_is_generated_and_returned():
    response = make_client().get("/ping")
    assert len(response.headers["X-Request-ID"]) == 32


def test_valid_incoming_request_id_is_kept_and_unsafe_one_replaced():
    client = make_client()
    assert client.get("/ping", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"
    replaced = client.get("/ping", headers={"X-Request-ID": "bad id with spaces"}).headers["X-Request-ID"]
    assert replaced != "bad id with spaces"


def test_oversized_body_is_rejected_with_413():
    client = make_client(max_body_bytes=1024)
    response = client.post("/research/query", json={"query": "x" * 5000})
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["type"].endswith("/body-too-large")


def test_streamed_body_without_content_length_is_also_limited():
    client = make_client(max_body_bytes=1024)

    def chunks():
        for _ in range(10):
            yield b"x" * 512

    response = client.post("/research/query", content=chunks(), headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_auth_off_by_default():
    assert make_client().get("/ping").status_code == 200


def test_api_key_required_when_configured_and_open_paths_stay_open():
    client = make_client(api_keys=["secret-1", "secret-2"])
    denied = client.get("/ping")
    assert denied.status_code == 401
    assert denied.json()["title"] == "Missing or invalid API key"
    assert denied.headers["WWW-Authenticate"] == "ApiKey"
    assert client.get("/ping", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/ping", headers={"X-API-Key": "secret-2"}).status_code == 200
    assert client.get("/health").status_code == 200


def test_rate_limit_returns_429_with_retry_after():
    client = make_client(rate_limit_per_minute=3)
    codes = [client.get("/ping").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    limited = client.get("/ping")
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.json()["type"].endswith("/rate-limited")


def test_submit_routes_have_a_stricter_bucket():
    client = make_client(rate_limit_per_minute=100, submit_rate_limit_per_minute=2)
    codes = [client.post("/research/query", json={"q": 1}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert client.get("/ping").status_code == 200


def test_rate_limit_is_per_client_key():
    client = make_client(rate_limit_per_minute=1)
    assert client.get("/ping", headers={"X-API-Key": "a"}).status_code == 200
    assert client.get("/ping", headers={"X-API-Key": "b"}).status_code == 200
    assert client.get("/ping", headers={"X-API-Key": "a"}).status_code == 429


def test_health_is_never_rate_limited():
    client = make_client(rate_limit_per_minute=1)
    assert all(client.get("/health").status_code == 200 for _ in range(5))


def test_unhandled_error_is_a_problem_with_request_id():
    response = make_client().get("/boom", headers={"X-Request-ID": "trace-me"})
    assert response.status_code == 500
    body = response.json()
    assert body["request_id"] == "trace-me"
    assert "kaboom" not in body["detail"]


def test_token_bucket_refills_over_time():
    bucket = TokenBucket(capacity=2, refill_per_second=1, tokens=2, updated=0)
    assert bucket.take(0) == 0
    assert bucket.take(0) == 0
    assert bucket.take(0) == 1.0
    assert bucket.take(1.0) == 0
