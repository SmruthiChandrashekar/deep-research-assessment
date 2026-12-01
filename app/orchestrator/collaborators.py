"""Stand-ins used when a run has no AI gateway or tools (unit tests, or an
orchestrator built without a runtime). They satisfy the contracts in ``app/agents/base.py`` and fail
loudly if anything calls them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NoReturn, TypeVar

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import Runnable
from pydantic import BaseModel

from app.llm.routing import ModelRole

T = TypeVar("T", bound=BaseModel)


class NotConfiguredYet(RuntimeError):
    pass


def _missing(what: str) -> NoReturn:
    raise NotConfiguredYet(f"{what} is not configured for this run (no research runtime)")


class UnavailableModelGateway:
    def chat_model(
        self, role: ModelRole, *, tools: Sequence[Any] | None = None
    ) -> Runnable[LanguageModelInput, BaseMessage]:
        _missing(f"the model gateway ({role.value})")

    async def chat(
        self, role: ModelRole, messages: LanguageModelInput, *, tools: Sequence[Any] | None = None
    ) -> AIMessage:
        _missing(f"the model gateway ({role.value})")

    async def structured(self, role: ModelRole, messages: LanguageModelInput, schema: type[T]) -> T:
        _missing(f"the model gateway ({role.value})")


class UnavailableTools:
    async def search(self, query: str) -> list[Any]:
        _missing("web search")

    async def read(self, source: Any, *, question: str) -> list[Any]:
        _missing("page reading")

    def notes_for(self, question: str | None = None) -> list[Any]:
        return []

    def sources(self) -> list[Any]:
        return []

    def langchain_tools(self) -> list[Any]:
        return []
