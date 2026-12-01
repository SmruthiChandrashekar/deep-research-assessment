"""A deterministic LangChain chat model for tests, CI and keyless demos.

It behaves like a tool-calling model, so everything above it (``bind_tools``,
``with_structured_output``, retries, fallbacks, callbacks) runs the same code
path as with real providers:

- **Forced tool call** (how ``with_structured_output`` works): returns arguments
  built from the tool's JSON Schema, quoting sentences from the prompt's source
  text where the schema asks for quotes or claims.
- **Agent with tools** (ReAct): calls ``web_search`` until two observations exist,
  then ``read_source`` once if offered, then ``finish``.
- **No tools:** a short text answer.

``fail_times`` and ``invalid_times`` make it raise a transient error or return
invalid structured output for its first calls, to test fallbacks and repairs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from app.llm.errors import TransientProviderError
from app.llm.schema_example import example_for

_SOURCE_BLOCK = re.compile(r"<source[^>]*>(.*?)</source>", re.S)


def _text_of(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return " ".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)


class FakeChatModel(BaseChatModel):
    provider: str = "fake"
    model_name: str = "fake-model"
    fail_times: int = 0
    invalid_times: int = 0
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)
    tool_choice: str | None = None
    # Shared across copies made by bind_tools, so failure counters span a whole test.
    counters: dict[str, int] = Field(default_factory=lambda: {"calls": 0, "invalid": 0})

    @property
    def _llm_type(self) -> str:
        return "fake-research"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": self.model_name, "provider": self.provider}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self.model_copy(
            update={"bound_tools": [convert_to_openai_tool(t) for t in tools], "tool_choice": tool_choice}
        )

    # ------------------------------------------------------------------ generation

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.counters["calls"] += 1
        if self.counters["calls"] <= self.fail_times:
            raise TransientProviderError(f"{self.provider} is unavailable (simulated)")
        message = self._respond(messages)
        prompt_chars = sum(len(_text_of(m)) for m in messages)
        completion = message.content or json.dumps([tc["args"] for tc in message.tool_calls])
        tokens_in, tokens_out = max(1, prompt_chars // 4), max(1, len(str(completion)) // 4)
        message.usage_metadata = UsageMetadata(
            input_tokens=tokens_in, output_tokens=tokens_out, total_tokens=tokens_in + tokens_out
        )
        usage = {"input_tokens": tokens_in, "output_tokens": tokens_out}
        message.response_metadata = {"model_name": self.model_name}
        return ChatResult(
            generations=[ChatGeneration(message=message)],
            llm_output={"model_name": self.model_name, "token_usage": usage},
        )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, **kwargs)

    def _respond(self, messages: list[BaseMessage]) -> AIMessage:
        question = next((_text_of(m) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
        if not self.bound_tools:
            return AIMessage(content=f"[fake answer] {question[:300]}")

        names = [t["function"]["name"] for t in self.bound_tools]
        forced = self.tool_choice not in (None, "auto", "none")
        call_id = f"call_{self.counters['calls']}"

        if forced or len(names) == 1:
            tool = self.bound_tools[0]
            hint = " ".join(_SOURCE_BLOCK.findall(question)) or question
            args = example_for(tool["function"].get("parameters", {}), hint=hint)
            if self.counters["invalid"] < self.invalid_times:
                self.counters["invalid"] += 1
                args = {}  # missing required fields: fails validation, triggers a repair
            return AIMessage(content="", tool_calls=[{"name": names[0], "args": args, "id": call_id}])

        observations = sum(isinstance(m, ToolMessage) for m in messages)
        reads = sum(
            1
            for m in messages
            if isinstance(m, AIMessage)
            for c in m.tool_calls
            if c["name"] == "read_source"
        )
        last = messages[-1] if messages else None
        refused = isinstance(last, ToolMessage) and str(last.content).startswith("Not finished")
        if refused and "read_source" in names:
            # The finish was refused for lack of evidence: read the next source.
            name, args = "read_source", {"source_id": reads + 1}
        elif "web_search" in names and observations < 2:
            name, args = "web_search", {"query": question[:200] or "background"}
        elif "read_source" in names and observations < 3:
            name, args = "read_source", {"source_id": 1}
        elif "finish" in names:
            name, args = "finish", {}
        else:
            name = names[0]
            args = example_for(self.bound_tools[0]["function"].get("parameters", {}), hint=question)
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])
