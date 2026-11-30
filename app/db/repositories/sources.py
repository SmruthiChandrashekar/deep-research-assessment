"""Sources found during a run, deduplicated by normalized URL."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Source
from app.domain.urls import domain_of, normalize_url


async def upsert(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    url: str,
    title: str | None = None,
    snippet: str | None = None,
    content_excerpt: str | None = None,
    content_hash: str | None = None,
) -> Source:
    """Insert a source, or fill in missing fields of the one already stored for
    the same normalized URL in this run. Returns the stored row."""
    insert_stmt = insert(Source).values(
        run_id=run_id,
        url=url,
        normalized_url=normalize_url(url),
        domain=domain_of(url),
        title=title,
        snippet=snippet,
        content_excerpt=content_excerpt,
        content_hash=content_hash,
    )
    excluded = insert_stmt.excluded
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[Source.run_id, Source.normalized_url],
        set_={
            "title": func.coalesce(Source.title, excluded.title),
            "snippet": func.coalesce(Source.snippet, excluded.snippet),
            "content_excerpt": func.coalesce(excluded.content_excerpt, Source.content_excerpt),
            "content_hash": func.coalesce(excluded.content_hash, Source.content_hash),
        },
    ).returning(Source)
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    source: Source = result.scalar_one()
    return source


async def list_for_run(session: AsyncSession, run_id: uuid.UUID) -> list[Source]:
    stmt = select(Source).where(Source.run_id == run_id).order_by(Source.retrieved_at, Source.id)
    return list((await session.execute(stmt)).scalars())


async def mark_cited(session: AsyncSession, run_id: uuid.UUID, citations: Mapping[uuid.UUID, int]) -> None:
    """Record which sources the final report cites, and under which ``[n]``."""
    await session.execute(
        update(Source).where(Source.run_id == run_id).values(cited=False, citation_number=None)
    )
    for source_id, number in citations.items():
        await session.execute(
            update(Source)
            .where(Source.run_id == run_id, Source.id == source_id)
            .values(cited=True, citation_number=number)
        )
