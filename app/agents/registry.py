"""The architectures callers can choose, by name.

Phase 5 registers the placeholder graphs; Phase 7 swaps in the real ones without
changing anything that reads the registry.
"""

from __future__ import annotations

from app.agents.base import ResearchArchitecture
from app.agents.placeholders import PlaceholderCritique, PlaceholderPlanParallel, PlaceholderReact

ARCHITECTURES: dict[str, ResearchArchitecture] = {
    a.name: a for a in (PlaceholderReact(), PlaceholderPlanParallel(), PlaceholderCritique())
}


class UnknownArchitecture(LookupError):
    def __init__(self, name: str) -> None:
        super().__init__(f"unknown architecture {name!r}; choose one of: {', '.join(sorted(ARCHITECTURES))}")
        self.name = name


def get_architecture(name: str) -> ResearchArchitecture:
    try:
        return ARCHITECTURES[name]
    except KeyError:
        raise UnknownArchitecture(name) from None


def names() -> list[str]:
    return list(ARCHITECTURES)
