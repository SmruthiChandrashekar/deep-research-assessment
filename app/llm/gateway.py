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

from collections.abc import Callable, Sequence
from typing import Any, TypeVar, cast

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.prompt_values import PromptValue
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError

from app.agents.base import BudgetTracker
from app.core.config import Settings
from app.llm.callbacks import RecordingCallbackHandler, StepLifecycle
from app.llm.circuit_breaker import BreakerRegistry
from app.llm.errors import ProviderUnavailable, is_retryable
from app.llm.models import ModelFactory, policy_from_settings
from app.llm.routing import ModelRole, ModelTarget, NoRouteAvailable, RoutingDecision, RoutingPolicy

T = TypeVar("T", bound=BaseModel)
Tools = Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool]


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
            failure_threshold=settings.breaker_failure_threshold, reset_timeout=settings.breaker_reset_seconds
        )

    def for_run(self, tracker: BudgetTracker, recorder: StepLifecycle) -> RunModelGateway:
        handler = RecordingCallbackHandler(recorder, tracker, self.breakers, self.settings.model_prices)
        return RunModelGateway(self, tracker, [handler])


def _unavailable_on_transient(inner: Runnable[Any, Any], target: ModelTarget) -> Runnable[Any, Any]:
    """After the target's own retries, turn a transient failure into
    ``ProviderUnavailable`` so the fallback chain moves on. Anything else
    (bad request, invalid output, budget) passes through unchanged."""

    def call(value: Any, config: RunnableConfig) -> Any:
        try:
            return inner.invoke(value, config)
        except Exception as exc:
            if is_retryable(exc) and not isinstance(exc, ProviderUnavailable):
                raise ProviderUnavailable(target.provider, target.model, exc) from exc
            raise

    async def acall(value: Any, config: RunnableConfig) -> Any:
        try:
            return await inner.ainvoke(value, config)
        except Exception as exc:
            if is_retryable(exc) and not isinstance(exc, ProviderUnavailable):
                raise ProviderUnavailable(target.provider, target.model, exc) from exc
            raise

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
        self, role: ModelRole, adapt: Callable[[BaseChatModel], Runnable[LanguageModelInput, Any]]
    ) -> Runnable[LanguageModelInput, Any]:
        decision = self.decide(role)
        settings = self.gateway.settings
        links: list[Runnable[LanguageModelInput, Any]] = []
        for index, target in enumerate(decision.targets):
            model = self.gateway.factory.model(target, decision.temperature)
            retried = adapt(model).with_retry(
                retry_if_exception_type=is_retryable,
                stop_after_attempt=settings.llm_max_attempts,
                wait_exponential_jitter=settings.llm_retry_initial_seconds > 0,
                exponential_jitter_params={"initial": settings.llm_retry_initial_seconds, "max": 20},
            )
            link = _unavailable_on_transient(retried, target).with_config(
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
                Runnable[LanguageModelInput, BaseMessage], self._chain(role, lambda m: m.bind_tools(bound))
            )
        return cast(Runnable[LanguageModelInput, BaseMessage], self._chain(role, lambda m: m))

    async def chat(
        self, role: ModelRole, messages: LanguageModelInput, *, tools: Tools | None = None
    ) -> AIMessage:
        self.tracker.check()
        result = await self.chat_model(role, tools=tools).ainvoke(messages)
        return cast(AIMessage, result)

    async def structured(self, role: ModelRole, messages: LanguageModelInput, schema: type[T]) -> T:
        """Validated structured output. If the model's answer does not match the
        schema, the validation error is sent back once and the model asked again."""
        self.tracker.check()
        chain = self._chain(role, lambda m: m.with_structured_output(schema))
        try:
            return cast(T, await chain.ainvoke(messages))
        except (ValidationError, OutputParserException) as err:
            history = _as_messages(messages)
            repair = HumanMessage(
                f"Your previous answer did not match the required schema ({str(err)[:500]}). "
                "Answer again, filling every required field."
            )
            self.tracker.check()
            return cast(T, await chain.ainvoke([*history, repair]))
