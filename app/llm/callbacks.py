"""LangChain callback handler: every model and tool call becomes a recorded step
and a span, updates the run's usage, and feeds the provider's circuit breaker.

It also enforces the budget: ``on_chat_model_start`` raises ``BudgetExceeded``
before a call that would go over it (``raise_error = True`` lets it propagate).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, Protocol

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.agents.base import BudgetTracker
from app.agents.recorder import OpenStep
from app.domain.enums import StepType
from app.llm.circuit_breaker import BreakerRegistry
from app.llm.errors import is_provider_unusable, is_retryable


class StepLifecycle(Protocol):
    async def begin(
        self,
        step_type: StepType,
        name: str,
        input: dict[str, Any] | None = None,
        *,
        node: str | None = None,
        model: str | None = None,
    ) -> OpenStep: ...

    async def end(self, open_step: OpenStep, *, error: BaseException | None = None) -> None: ...


def token_usage(response: LLMResult) -> tuple[int, int]:
    for generations in response.generations:
        for generation in generations:
            if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                usage = generation.message.usage_metadata
                if usage:
                    return int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
    raw = (response.llm_output or {}).get("token_usage") or (response.llm_output or {}).get("usage") or {}
    return (
        int(raw.get("input_tokens", raw.get("prompt_tokens", 0)) or 0),
        int(raw.get("output_tokens", raw.get("completion_tokens", 0)) or 0),
    )


def estimate_cost(
    prices: dict[str, dict[str, float]], model: str | None, tokens_in: int, tokens_out: int
) -> float:
    price = prices.get(model or "", {})
    return (tokens_in * price.get("input", 0.0) + tokens_out * price.get("output", 0.0)) / 1_000_000


def _summary(response: LLMResult) -> dict[str, Any]:
    message: BaseMessage | None = None
    for generations in response.generations:
        for generation in generations:
            if isinstance(generation, ChatGeneration):
                message = generation.message
    if message is None:
        return {}
    out: dict[str, Any] = {}
    if isinstance(message.content, str) and message.content:
        out["text"] = message.content[:1_000]
    if isinstance(message, AIMessage) and message.tool_calls:
        out["tool_calls"] = [{"name": c["name"], "args": c["args"]} for c in message.tool_calls]
    return out


class RecordingCallbackHandler(AsyncCallbackHandler):
    raise_error = True  # BudgetExceeded from on_chat_model_start must stop the call
    run_inline = True  # run in the caller's context, so steps get the right parent

    def __init__(
        self,
        recorder: StepLifecycle,
        tracker: BudgetTracker,
        breakers: BreakerRegistry,
        prices: dict[str, dict[str, float]] | None = None,
    ) -> None:
        self.recorder = recorder
        self.tracker = tracker
        self.breakers = breakers
        self.prices = prices or {}
        self._open: dict[uuid.UUID, tuple[OpenStep, str]] = {}

    # ------------------------------------------------------------------ models

    async def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: uuid.UUID,
        parent_run_id: uuid.UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.tracker.check("llm_calls", "tokens", "deadline")
        md = metadata or {}
        provider = str(md.get("provider", "unknown"))
        model = md.get("model") or (serialized.get("kwargs") or {}).get("model_name")
        step = await self.recorder.begin(
            StepType.LLM_CALL,
            "llm.chat",
            {
                "role": md.get("role"),
                "provider": provider,
                "messages": sum(len(batch) for batch in messages),
                "attempt_in_chain": md.get("fallback_index", 0),
            },
            model=model,
        )
        step.handle.attributes.update(
            {
                "gen_ai.system": provider,
                "gen_ai.request.model": str(model),
                "router.role": str(md.get("role")),
                "router.economy": bool(md.get("economy", False)),
                "router.fallback_used": int(md.get("fallback_index", 0)) > 0,
            }
        )
        self._open[run_id] = (step, provider)

    async def on_llm_end(self, response: LLMResult, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, provider = entry
        tokens_in, tokens_out = token_usage(response)
        cost = estimate_cost(self.prices, step.handle.model, tokens_in, tokens_out)
        self.tracker.record_llm_call(tokens_in, tokens_out, cost)
        step.handle.tokens_in, step.handle.tokens_out = tokens_in, tokens_out
        step.handle.output = _summary(response)
        step.handle.attributes.update(
            {"gen_ai.usage.input_tokens": tokens_in, "gen_ai.usage.output_tokens": tokens_out}
        )
        self.breakers.get(provider).record_success()
        await self.recorder.end(step)

    async def on_llm_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, provider = entry
        if is_retryable(error) or is_provider_unusable(error):
            self.breakers.get(provider).record_failure()
        await self.recorder.end(step, error=error)

    # ------------------------------------------------------------------ tools run through LangChain (MCP)

    async def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: uuid.UUID,
        inputs: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        name = str(serialized.get("name", "tool"))
        step = await self.recorder.begin(StepType.TOOL_CALL, f"tool.{name}", inputs or {"input": input_str})
        server = (metadata or {}).get("mcp_server")
        if server:
            step.handle.attributes.update({"mcp.server": str(server), "mcp.tool": name})
        self._open[run_id] = (step, f"tool:{name}")

    async def on_tool_end(self, output: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, _ = entry
        step.handle.output = {"output": str(getattr(output, "content", output))[:2_000]}
        await self.recorder.end(step)

    async def on_tool_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is not None:
            await self.recorder.end(entry[0], error=error)


def handlers(*items: AsyncCallbackHandler) -> Sequence[AsyncCallbackHandler]:
    return list(items)
