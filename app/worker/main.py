"""Worker entrypoint: ``python -m app.worker.main``.

Fails fast on missing provider keys, waits for the database, then claims and runs
jobs until SIGTERM or SIGINT, letting in-flight jobs finish before exiting
(docs/adr/001-postgres-job-queue.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from prometheus_client import start_http_server

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.telemetry import WORKER_SERVICE, setup_telemetry, shutdown_telemetry
from app.db.session import create_engine, create_sessionmaker, ping
from app.llm.routing import RoutingPolicyError
from app.runtime import ResearchRuntime
from app.worker.worker import Worker

log = logging.getLogger("app.worker")


async def wait_for_database(settings: Settings, attempts: int = 30, delay: float = 1.0) -> bool:
    engine = create_engine(settings)
    try:
        for attempt in range(1, attempts + 1):
            if await ping(engine):
                return True
            log.warning("database not ready", extra={"attempt": attempt, "max_attempts": attempts})
            await asyncio.sleep(delay)
        return False
    finally:
        await engine.dispose()


def install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # add_signal_handler is not available on Windows; Ctrl+C still raises KeyboardInterrupt there.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)


async def run(settings: Settings) -> int:
    missing = settings.missing_provider_keys()
    if missing:
        log.error(
            "missing provider API keys; set them or use the fake providers",
            extra={"missing": missing, "hint": "LLM_PROVIDER=fake JUDGE_PROVIDER=fake SEARCH_PROVIDER=fake"},
        )
        return 2

    if not await wait_for_database(settings):
        log.error("database unreachable, giving up")
        return 3

    try:
        runtime = ResearchRuntime.build(settings)
    except RoutingPolicyError as exc:
        log.error("invalid model routing configuration", extra={"reason": str(exc)})
        return 4
    await runtime.start()
    if settings.worker_metrics_port:
        start_http_server(settings.worker_metrics_port)
        log.info("worker metrics served", extra={"port": settings.worker_metrics_port, "path": "/metrics"})

    stop = asyncio.Event()
    install_signal_handlers(stop)
    engine = create_engine(settings)
    try:
        await Worker(settings, create_sessionmaker(engine), runtime=runtime).run_forever(stop)
    finally:
        await engine.dispose()
        await runtime.aclose()
    return 0


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)
    setup_telemetry(settings, WORKER_SERVICE)
    try:
        code = asyncio.run(run(settings))
    except KeyboardInterrupt:
        code = 0
    finally:
        shutdown_telemetry()  # flush the last spans before exiting
    sys.exit(code)


if __name__ == "__main__":
    main()
