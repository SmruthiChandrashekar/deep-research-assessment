"""Async SQLAlchemy engine and session factory.

One engine per process. Sessions are short-lived and never shared between
concurrent tasks (docs/ARCHITECTURE.md, Phase 4 notes).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings


def _json_dumps(value: Any) -> str:
    # Step inputs and outputs may hold UUIDs, datetimes or enums; store them as text
    # rather than failing the write.
    return json.dumps(value, default=str, ensure_ascii=False)


def create_engine(settings: Settings, *, database_url: str | None = None) -> AsyncEngine:
    return create_async_engine(
        database_url or settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_pool_size,
        pool_pre_ping=True,
        connect_args={"timeout": settings.db_connect_timeout_seconds},
        json_serializer=_json_dumps,
    )


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def ping(engine: AsyncEngine, within_seconds: float = 2.0) -> bool:
    """True if the database answers ``SELECT 1`` within ``within_seconds``."""
    try:
        async with asyncio.timeout(within_seconds), engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        return False
    return True
