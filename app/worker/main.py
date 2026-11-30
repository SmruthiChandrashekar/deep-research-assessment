"""Worker entrypoint: ``python -m app.worker.main``.

Phase 3 skeleton. It does everything a real worker must do around the job loop:
fail fast on missing provider keys, wait for the database, run until SIGTERM or
SIGINT, and shut down cleanly. Claiming and running jobs is added in Phase 5
(docs/adr/001-postgres-job-queue.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket
import sys

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import create_engine, ping

log = logging.getLogger("app.worker")

WORKER_ID = f"{socket.gethostname()}:{id(object()):x}"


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

    stop = asyncio.Event()
    install_signal_handlers(stop)
    log.info(
        "worker started",
        extra={
            "worker_id": WORKER_ID,
            "concurrency": settings.worker_concurrency,
            "llm_provider": settings.llm_provider,
            "search_provider": settings.search_provider,
        },
    )

    while not stop.is_set():
        # Phase 5: claim a job with FOR UPDATE SKIP LOCKED and run it here.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_seconds)

    log.info("worker stopped", extra={"worker_id": WORKER_ID})
    return 0


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)
    try:
        code = asyncio.run(run(settings))
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
