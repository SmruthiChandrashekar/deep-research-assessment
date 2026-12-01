"""The architectures callers can choose, by name (docs/ARCHITECTURES.md)."""

from __future__ import annotations

from app.agents.base import ResearchArchitecture
from app.agents.critique import CritiqueArchitecture
from app.agents.plan_parallel import PlanParallelArchitecture
from app.agents.react import ReactArchitecture

ARCHITECTURES: dict[str, ResearchArchitecture] = {
    a.name: a for a in (ReactArchitecture(), PlanParallelArchitecture(), CritiqueArchitecture())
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
