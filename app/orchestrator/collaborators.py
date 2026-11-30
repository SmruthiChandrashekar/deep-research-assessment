"""Model gateway and tools available to a run.

Until Phase 6 builds the LangChain-based AI gateway and the tool layer, runs get
these stand-ins. They satisfy the contracts in ``app/agents/base.py`` and fail
loudly if anything calls them; the Phase 5 placeholder graphs never do.
"""

from __future__ import annotations

from typing import Any, NoReturn, TypeVar

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel

from app.llm.routing import ModelRole

T = TypeVar("T", bound=BaseModel)


class NotConfiguredYet(RuntimeError):
    pass


def _missing(what: str) -> NoReturn:
    raise NotConfiguredYet(f"{what} is not available yet; it arrives in Phase 6")


class UnavailableModelGateway:
    def chat_model(self, role: ModelRole) -> BaseChatModel:
        _missing(f"the model gateway ({role.value})")

    async def chat(
        self, role: ModelRole, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None
    ) -> Any:
        _missing(f"the model gateway ({role.value})")

    async def structured(self, role: ModelRole, messages: list[dict[str, Any]], schema: type[T]) -> T:
        _missing(f"the model gateway ({role.value})")


class UnavailableTools:
    async def search(self, query: str) -> list[Any]:
        _missing("web search")

    async def read(self, source: Any, *, question: str) -> None:
        _missing("page reading")

    def notes_for(self, question: str | None = None) -> list[Any]:
        return []
