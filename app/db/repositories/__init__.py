"""Data access. Agents, services and routes never build queries themselves.

Every function takes an ``AsyncSession`` and leaves transaction control to the
caller, so a service can combine several writes in one transaction (for example
query + run + job on submit).
"""

from app.db.repositories import (
    comparisons,
    guardrail_events,
    jobs,
    plans,
    reports,
    runs,
    sources,
    steps,
)

__all__ = ["comparisons", "guardrail_events", "jobs", "plans", "reports", "runs", "sources", "steps"]
