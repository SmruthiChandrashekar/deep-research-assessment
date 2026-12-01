"""LangChain callback handler: every model and tool call becomes a recorded step
and a span, updates the run's usage and the Prometheus metrics, and feeds the
provider's circuit breaker. Model spans carry OpenTelemetry GenAI attributes
(``gen_ai.*``); prompt and answer previews only with ``TRACE_CAPTURE_CONTENT``.

It also enforces the budget: ``on_chat_model_start`` raises ``BudgetExceeded``
before a call that would go over it (``raise_error = True`` lets it propagate).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from typing import Any, Protocol

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.agents.base import BudgetTracker
from app.agents.recorder import OpenStep
from app.core import metrics
from app.core.telemetry import capture_content
from app.domain.enums import StepType
from app.llm.circuit_breaker import BreakerRegistry
from app.llm.errors import is_bad_generation, is_provider_unusable, is_retryable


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


def _preview(messages: list[list[BaseMessage]]) -> str:
    last = messages[-1][-1] if messages and messages[-1] else None
    return str(last.content)[:500] if last is not None else ""


class RecordingCallbackHandler(AsyncCallbackHandler):
    raise_error = True  # BudgetExceeded from on_chat_model_start must stop the call
    run_inline = True  # run in the caller's context, so steps get the right parent

    def __init__(
        self,
        recorder: StepLifecycle,
        tracker: BudgetTracker,
        breakers: BreakerRegistry,
        prices: dict[str, dict[str, float]] | None = None,
        *,
        architecture: str = "",
    ) -> None:
        self.recorder = recorder
        self.tracker = tracker
        self.breakers = breakers
        self.prices = prices or {}
        self.architecture = architecture
        self._open: dict[uuid.UUID, tuple[OpenStep, str]] = {}
        # LangChain run id -> (role or tool name, MCP server, start time), for metrics.
        self._calls: dict[uuid.UUID, tuple[str, str, float]] = {}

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
        role = str(md.get("role"))
        fallback_used = int(md.get("fallback_index", 0)) > 0
        step.handle.attributes.update(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.system": provider,
                "gen_ai.request.model": str(model),
                "router.role": role,
                "router.economy": bool(md.get("economy", False)),
                "router.fallback_used": fallback_used,
            }
        )
        if capture_content():
            step.handle.attributes["gen_ai.prompt.preview"] = _preview(messages)
        if fallback_used:
            metrics.LLM_FALLBACKS.labels(role, provider).inc()
        self._open[run_id] = (step, provider)
        self._calls[run_id] = (role, "", time.perf_counter())

    async def on_llm_end(self, response: LLMResult, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, provider = entry
        role, _, started = self._calls.pop(run_id, ("unknown", "", time.perf_counter()))
        tokens_in, tokens_out = token_usage(response)
        cost = estimate_cost(self.prices, step.handle.model, tokens_in, tokens_out)
        self.tracker.record_llm_call(tokens_in, tokens_out, cost)
        step.handle.tokens_in, step.handle.tokens_out = tokens_in, tokens_out
        step.handle.output = _summary(response)
        step.handle.attributes.update(
            {"gen_ai.usage.input_tokens": tokens_in, "gen_ai.usage.output_tokens": tokens_out}
        )
        if capture_content() and "text" in step.handle.output:
            step.handle.attributes["gen_ai.completion.preview"] = str(step.handle.output["text"])[:500]
        self.breakers.get(f"{provider}:{step.handle.model}").record_success()
        self._observe_llm(provider, step.handle.model, role, "ok", started)
        metrics.LLM_TOKENS.labels(provider, role, "input").inc(tokens_in)
        metrics.LLM_TOKENS.labels(provider, role, "output").inc(tokens_out)
        metrics.LLM_COST.labels(provider, self.architecture or "none").inc(cost)
        await self.recorder.end(step)

    async def on_llm_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, provider = entry
        role, _, started = self._calls.pop(run_id, ("unknown", "", time.perf_counter()))
        # A bad generation is retried like an outage, but the provider is healthy: it
        # must not open the breaker and block this model for every other run.
        if (is_retryable(error) or is_provider_unusable(error)) and not is_bad_generation(error):
            self.breakers.get(f"{provider}:{step.handle.model}").record_failure()
        self._observe_llm(provider, step.handle.model, role, "error", started)
        await self.recorder.end(step, error=error)

    @staticmethod
    def _observe_llm(provider: str, model: str | None, role: str, outcome: str, started: float) -> None:
        metrics.LLM_REQUESTS.labels(provider, str(model), role, outcome).inc()
        metrics.LLM_DURATION.labels(provider, role).observe(time.perf_counter() - started)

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
        server = str((metadata or {}).get("mcp_server") or "")
        if server:
            step.handle.attributes.update({"mcp.server": server, "mcp.tool": name})
        self._open[run_id] = (step, f"tool:{name}")
        self._calls[run_id] = (name, server, time.perf_counter())

    async def on_tool_end(self, output: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        step, _ = entry
        step.handle.output = {"output": str(getattr(output, "content", output))[:2_000]}
        self._observe_tool(run_id, "ok")
        await self.recorder.end(step)

    async def on_tool_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        entry = self._open.pop(run_id, None)
        if entry is not None:
            self._observe_tool(run_id, "error")
            await self.recorder.end(entry[0], error=error)

    def _observe_tool(self, run_id: uuid.UUID, outcome: str) -> None:
        name, server, _ = self._calls.pop(run_id, ("", "", 0.0))
        if server:
            metrics.MCP_TOOL_CALLS.labels(server, name, outcome).inc()


def handlers(*items: AsyncCallbackHandler) -> Sequence[AsyncCallbackHandler]:
    return list(items)
