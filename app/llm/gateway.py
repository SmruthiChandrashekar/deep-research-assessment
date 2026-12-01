"""The AI gateway: every model call names a role; routing, retries, fallback,
circuit breakers, rate limits, budgets and recording happen here
(docs/ARCHITECTURE.md §7, docs/adr/003, docs/adr/009).

Per call the chain is:

    role → RoutingPolicy.resolve (skips open breakers, economy mode near budget end)
         → for each target: LangChain model (+ bind_tools / with_structured_output)
                            .with_retry(transient errors only)
                            → transient failure becomes ProviderUnavailable
         → primary.with_fallbacks([others], on ProviderUnavailable)
         → RecordingCallbackHandler on every call (steps, spans, usage, breakers)

``AIGateway`` is built once per process; ``for_run`` gives a run its own view
bound to that run's budget and recorder.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any, TypeVar, cast

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.prompt_values import PromptValue
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from langchain_core.tools import BaseTool
from opentelemetry import trace
from pydantic import BaseModel, ValidationError

from app.agents.base import BudgetTracker
from app.core import metrics
from app.core.config import Settings
from app.llm.callbacks import RecordingCallbackHandler, StepLifecycle
from app.llm.circuit_breaker import BreakerRegistry, BreakerState
from app.llm.errors import ProviderUnavailable, is_provider_unusable, is_retryable
from app.llm.models import ModelFactory, policy_from_settings
from app.llm.routing import ModelRole, ModelTarget, NoRouteAvailable, RoutingDecision, RoutingPolicy
from app.llm.token_limiter import TokenRateLimiter, estimate_tokens

T = TypeVar("T", bound=BaseModel)
log = logging.getLogger(__name__)
Tools = Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool]


def breaker_changed(name: str, old: BreakerState, new: BreakerState) -> None:
    """Log every breaker transition and publish it as the ``circuit_breaker_state`` gauge."""
    level = logging.WARNING if new is BreakerState.OPEN else logging.INFO
    log.log(level, "circuit breaker changed", extra={"provider": name, "from": old.value, "to": new.value})
    metrics.breaker_changed(name, old, new)


class AIGateway:
    """Process-wide: models, rate limiters, routing policy and breakers are shared
    by every run in this worker."""

    def __init__(
        self,
        settings: Settings,
        *,
        policy: RoutingPolicy | None = None,
        factory: ModelFactory | None = None,
        breakers: BreakerRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.policy = policy or policy_from_settings(settings)
        self.factory = factory or ModelFactory(settings)
        self.breakers = breakers or BreakerRegistry(
            failure_threshold=settings.breaker_failure_threshold,
            reset_timeout=settings.breaker_reset_seconds,
            on_state_change=breaker_changed,
        )
        tpm = {
            "groq": settings.groq_tokens_per_minute,
            "gemini": settings.gemini_tokens_per_minute,
            "openrouter": settings.openrouter_tokens_per_minute,
        }
        self.tokens_per_minute = {p: limit for p, limit in tpm.items() if limit > 0}
        self._token_limiters: dict[tuple[str, str], TokenRateLimiter] = {}
        # How each provider produces structured output. Groq's gpt-oss models often ignore a
        # forced tool call ("tool_use_failed"), so Groq uses native JSON-schema output.
        self.structured_methods: dict[str, str] = {"groq": settings.groq_structured_method}

    def token_limiter(self, target: ModelTarget) -> TokenRateLimiter | None:
        """One tokens-per-minute limiter per model: providers like Groq limit each
        model separately, so two models on one provider do not share a window."""
        limit = self.tokens_per_minute.get(target.provider)
        if limit is None:
            return None
        key = (target.provider, target.model)
        if key not in self._token_limiters:
            self._token_limiters[key] = TokenRateLimiter(limit)
        return self._token_limiters[key]

    def for_run(
        self, tracker: BudgetTracker, recorder: StepLifecycle, *, architecture: str = ""
    ) -> RunModelGateway:
        handler = RecordingCallbackHandler(
            recorder, tracker, self.breakers, self.settings.model_prices, architecture=architecture
        )
        return RunModelGateway(self, tracker, [handler])


def _unavailable_on_failure(
    inner: Runnable[Any, Any], target: ModelTarget, tokens: TokenRateLimiter | None
) -> Runnable[Any, Any]:
    """Wait for token-per-minute room, call the target (with its own retries), and
    turn a transient failure, or a provider that cannot serve this model at all
    (401/403/404) or this request (413), into ``ProviderUnavailable`` so the fallback chain moves on.
    Anything else (bad request, invalid output, budget) passes through unchanged."""

    def convert(exc: Exception) -> Exception:
        if isinstance(exc, ProviderUnavailable):
            return exc
        if is_retryable(exc) or is_provider_unusable(exc):
            return ProviderUnavailable(target.provider, target.model, exc)
        return exc

    def call(value: Any, config: RunnableConfig) -> Any:
        try:
            return inner.invoke(value, config)
        except Exception as exc:
            converted = convert(exc)
            if converted is exc:
                raise
            raise converted from exc

    async def acall(value: Any, config: RunnableConfig) -> Any:
        if tokens is not None:
            waited = await tokens.acquire(estimate_tokens(value))
            metrics.LLM_RATE_LIMIT_WAIT.labels(target.provider, target.model).observe(waited)
            if waited > 0:
                # Shows up on the calling step's span, explaining a gap before the model call.
                trace.get_current_span().add_event(
                    "token_limiter.wait",
                    {"seconds": round(waited, 2), "provider": target.provider, "model": target.model},
                )
        try:
            return await inner.ainvoke(value, config)
        except Exception as exc:
            converted = convert(exc)
            if converted is exc:
                raise
            raise converted from exc

    return RunnableLambda(call, afunc=acall, name=f"{target.provider}:{target.model}")


def _as_messages(value: LanguageModelInput) -> list[BaseMessage]:
    if isinstance(value, PromptValue):
        return value.to_messages()
    if isinstance(value, str):
        return [HumanMessage(value)]
    return [m if isinstance(m, BaseMessage) else HumanMessage(str(m)) for m in value]


class RunModelGateway:
    """Implements ``app.agents.base.ModelGateway`` for one run."""

    def __init__(
        self, gateway: AIGateway, tracker: BudgetTracker, callbacks: list[BaseCallbackHandler]
    ) -> None:
        self.gateway = gateway
        self.tracker = tracker
        self.callbacks = callbacks

    def decide(self, role: ModelRole) -> RoutingDecision:
        try:
            return self.gateway.policy.resolve(
                role,
                remaining_budget=self.tracker.remaining_fraction(),
                unavailable_providers=self.gateway.breakers.open_providers(),
            )
        except NoRouteAvailable as exc:
            raise ProviderUnavailable(",".join(exc.skipped) or "none", role.value, exc) from exc

    def _chain(
        self,
        role: ModelRole,
        adapt: Callable[[BaseChatModel, ModelTarget], Runnable[LanguageModelInput, Any]],
    ) -> Runnable[LanguageModelInput, Any]:
        decision = self.decide(role)
        settings = self.gateway.settings
        links: list[Runnable[LanguageModelInput, Any]] = []
        for index, target in enumerate(decision.targets):
            model = self.gateway.factory.model(target, decision.temperature)
            retried = adapt(model, target).with_retry(
                retry_if_exception_type=is_retryable,
                stop_after_attempt=settings.llm_max_attempts,
                wait_exponential_jitter=settings.llm_retry_initial_seconds > 0,
                exponential_jitter_params={"initial": settings.llm_retry_initial_seconds, "max": 20},
            )
            link = _unavailable_on_failure(retried, target, self.gateway.token_limiter(target)).with_config(
                run_name=f"llm:{role.value}:{target.provider}",
                metadata={
                    "provider": target.provider,
                    "model": target.model,
                    "role": role.value,
                    "economy": decision.economy,
                    "fallback_index": index,
                },
            )
            links.append(link)
        chain = (
            links[0]
            if len(links) == 1
            else links[0].with_fallbacks(links[1:], exceptions_to_handle=(ProviderUnavailable,))
        )
        return chain.with_config(callbacks=self.callbacks)

    # ------------------------------------------------------------------ ModelGateway

    def chat_model(
        self, role: ModelRole, *, tools: Tools | None = None
    ) -> Runnable[LanguageModelInput, BaseMessage]:
        """The routed model for ``role``, with tools bound on every provider in the
        chain, ready to ``ainvoke``. Used by LangGraph nodes (Phase 7)."""
        if tools:
            bound = list(tools)
            return cast(
                Runnable[LanguageModelInput, BaseMessage],
                self._chain(role, lambda m, _t: m.bind_tools(bound)),
            )
        return cast(Runnable[LanguageModelInput, BaseMessage], self._chain(role, lambda m, _t: m))

    async def chat(
        self, role: ModelRole, messages: LanguageModelInput, *, tools: Tools | None = None
    ) -> AIMessage:
        self.tracker.check("llm_calls", "tokens", "deadline")
        result = await self.chat_model(role, tools=tools).ainvoke(messages)
        return cast(AIMessage, result)

    async def structured(self, role: ModelRole, messages: LanguageModelInput, schema: type[T]) -> T:
        """Validated structured output. If the model's answer does not match the
        schema, the validation error is sent back once and the model asked again."""
        self.tracker.check("llm_calls", "tokens", "deadline")
        methods = self.gateway.structured_methods

        def structured_for(model: BaseChatModel, target: ModelTarget) -> Runnable[LanguageModelInput, Any]:
            method = methods.get(target.provider)
            if method is None:
                return model.with_structured_output(schema)
            return model.with_structured_output(schema, method=method)

        chain = self._chain(role, structured_for)
        try:
            return cast(T, await chain.ainvoke(messages))
        except (ValidationError, OutputParserException) as err:
            history = _as_messages(messages)
            repair = HumanMessage(
                f"Your previous answer did not match the required schema ({str(err)[:500]}). "
                "Answer again, filling every required field."
            )
            self.tracker.check("llm_calls", "tokens", "deadline")
            return cast(T, await chain.ainvoke([*history, repair]))
