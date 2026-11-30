"""FastAPI application factory.

Run with ``uvicorn app.main:create_app --factory``. Using a factory keeps imports
free of side effects, so tests can build an app with their own settings.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import create_engine, create_sessionmaker

log = logging.getLogger(__name__)

API_DESCRIPTION = """
Deep research as an API: submit one question, poll while agents research in the
background, then fetch a cited report and the full trace.

Phase 3 exposes health endpoints only; research routes arrive in Phase 5.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, json_output=settings.log_json)
        engine = create_engine(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = create_sessionmaker(engine)
        log.info(
            "api started", extra={"environment": settings.environment, "auth_enabled": settings.auth_enabled}
        )
        try:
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
    app.include_router(health.router)
    return app
