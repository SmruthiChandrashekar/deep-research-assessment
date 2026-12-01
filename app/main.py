"""FastAPI application factory.

Run with ``uvicorn app.main:create_app --factory``. Using a factory keeps imports
free of side effects, so tests can build an app with their own settings.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health, metrics, research
from app.api.errors import install_error_handlers
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.telemetry import API_SERVICE, instrument_api, setup_telemetry
from app.db.session import create_engine, create_sessionmaker
from app.gateway import install_gateway
from app.mcp_server import mount_mcp

log = logging.getLogger(__name__)

API_DESCRIPTION = """
Deep research as an API: submit one question, poll while an agent researches in
the background, then fetch a cited report and the full trace.

1. `POST /research/query` returns **202** with a `run_id` at once.
2. Poll `GET /research/{run_id}/status` (queued → planning → running → done).
3. Read `GET /research/{run_id}/result` and `GET /research/{run_id}/trace`.

`POST /research/compare` runs one query on every architecture. Errors use
`application/problem+json`. Every response carries `X-Request-ID`.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_telemetry(settings, API_SERVICE)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, json_output=settings.log_json, stream=settings.log_stream)
        engine = create_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = create_sessionmaker(engine)
        log.info(
            "api started", extra={"environment": settings.environment, "auth_enabled": settings.auth_enabled}
        )
        try:
            async with mcp.session_manager.run():  # the /mcp transport's task group
                yield
        finally:
            await engine.dispose()
            log.info("api stopped")

    app = FastAPI(
        title="Deep Research Platform",
        version="0.1.0",
        description=API_DESCRIPTION,
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_error_handlers(app)
    install_gateway(app, settings)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(research.router)
    mcp = mount_mcp(app, settings)  # MCP at /mcp, behind the same gateway layer
    instrument_api(app)  # last, so the server span wraps the gateway middleware
    return app
