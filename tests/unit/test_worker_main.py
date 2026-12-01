"""The worker entrypoint fails fast with a distinct exit code for each startup
problem, and otherwise starts, serves metrics and shuts down cleanly."""

import asyncio

import pytest

from app.core.config import Settings
from app.llm.routing import RoutingPolicyError
from app.worker import main as worker_main


def settings(**overrides) -> Settings:
    base = {
        "_env_file": None,
        "llm_provider": "fake",
        "judge_provider": "fake",
        "search_provider": "fake",
        "otel_enabled": False,
        "worker_metrics_port": 0,
    }
    return Settings(**{**base, **overrides})


def test_missing_provider_keys_exit_2():
    s = settings(llm_provider="groq", groq_api_key=None)
    assert asyncio.run(worker_main.run(s)) == 2


def test_unreachable_database_exits_3(monkeypatch):
    async def never(*args, **kwargs):
        return False

    monkeypatch.setattr(worker_main, "wait_for_database", never)
    assert asyncio.run(worker_main.run(settings())) == 3


def test_invalid_routing_exits_4(monkeypatch):
    async def ready(*args, **kwargs):
        return True

    def bad_policy(*args, **kwargs):
        raise RoutingPolicyError("judge and writers share a family")

    monkeypatch.setattr(worker_main, "wait_for_database", ready)
    monkeypatch.setattr(worker_main.ResearchRuntime, "build", bad_policy)
    assert asyncio.run(worker_main.run(settings())) == 4


def test_starts_serves_metrics_and_stops_cleanly(monkeypatch):
    calls = []

    async def ready(*args, **kwargs):
        return True

    async def run_forever(self, stop):
        calls.append("run_forever")

    monkeypatch.setattr(worker_main, "wait_for_database", ready)
    monkeypatch.setattr(worker_main.Worker, "run_forever", run_forever)
    monkeypatch.setattr(worker_main, "start_http_server", lambda port: calls.append(f"metrics:{port}"))
    assert asyncio.run(worker_main.run(settings(worker_metrics_port=9999))) == 0
    assert calls == ["metrics:9999", "run_forever"]


def test_wait_for_database_gives_up_after_its_attempts(monkeypatch):
    pings = []

    async def down(engine):
        pings.append(1)
        return False

    monkeypatch.setattr(worker_main, "ping", down)
    assert asyncio.run(worker_main.wait_for_database(settings(), attempts=3, delay=0)) is False
    assert len(pings) == 3


def test_main_exits_with_the_run_code(monkeypatch):
    async def run(s):
        return 3

    monkeypatch.setattr(worker_main, "run", run)
    monkeypatch.setattr(worker_main, "get_settings", settings)
    with pytest.raises(SystemExit) as exit_info:
        worker_main.main()
    assert exit_info.value.code == 3


def test_ctrl_c_exits_0(monkeypatch):
    def interrupted(coro):
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(worker_main, "get_settings", settings)
    monkeypatch.setattr(worker_main.asyncio, "run", interrupted)
    with pytest.raises(SystemExit) as exit_info:
        worker_main.main()
    assert exit_info.value.code == 0
