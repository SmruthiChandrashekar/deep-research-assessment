"""Final reports, one per run."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Report
from app.domain.report import ResearchReport


async def save(
    session: AsyncSession, run_id: uuid.UUID, report: ResearchReport, citation_stats: dict[str, Any]
) -> Report:
    """Store the report; a retried run replaces the earlier attempt's report."""
    values = {
        "run_id": run_id,
        "title": report.title,
        "structured": report.model_dump(mode="json"),
        "markdown": report.to_markdown(),
        "citation_stats": citation_stats,
    }
    insert_stmt = insert(Report).values(**values)
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[Report.run_id],
        set_={k: insert_stmt.excluded[k] for k in ("title", "structured", "markdown", "citation_stats")},
    ).returning(Report)
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    report_row: Report = result.scalar_one()
    return report_row


async def get_for_run(session: AsyncSession, run_id: uuid.UUID) -> Report | None:
    return (await session.execute(select(Report).where(Report.run_id == run_id))).scalar_one_or_none()
