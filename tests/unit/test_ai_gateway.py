import asyncio

import pytest
from pydantic import BaseModel, Field

from app.agents.base import Budget, BudgetExceeded, BudgetTracker
from app.core.config import Settings
from app.llm.circuit_breaker import BreakerRegistry, BreakerState
from app.llm.errors import ProviderUnavailable
from app.llm.fake import FakeChatModel
from app.llm.gateway import AIGateway
from app.llm.models import ModelFactory, policy_from_settings
from app.llm.routing import ModelRole, ModelTarget, Route, RoutingPolicy, RoutingPolicyError, Tier
from tests.fakes import MemoryRecorder

PRIMARY = ModelTarget("fake-a", "model-a", "family-a", Tier.STRONG)
BACKUP = ModelTarget("fake-b", "model-b", "family-a", Tier.STRONG)
FAST = ModelTarget("fake-a", "model-a-fast", "family-a", Tier.FAST)
JUDGE = ModelTarget("fake-j", "judge", "family-j", Tier.STRONG)


class Plan(BaseModel):
    subquestions: list[str] = Field(min_length=2, max_length=4)


def settings(**overrides) -> Settings:
    base = {"llm_max_attempts": 2, "llm_retry_initial_seconds": 0, "breaker_failure_threshold": 2}
    return Settings(_env_file=None, **{**base, **overrides})


def make_gateway(models: dict[str, FakeChatModel], *, economy=True, s=None):
    routes = {role: Route((PRIMARY, BACKUP)) for role in ModelRole}
    routes[ModelRole.JUDGE] = Route((JUDGE,))
    policy = RoutingPolicy(routes, {ModelRole.WORKER: Route((FAST,))} if economy else None)
    s = s or settings()
    factory = ModelFactory(s, fake_builder=lambda target, temp: models[target.model])
    breakers = BreakerRegistry(failure_threshold=s.breaker_failure_threshold, reset_timeout=30)
    gateway = AIGateway(s, policy=policy, factory=factory, breakers=breakers)
    recorder, tracker = MemoryRecorder(), BudgetTracker(Budget())
    return gateway, gateway.for_run(tracker, recorder), recorder, tracker


def run(coro):
    return asyncio.run(coro)


def test_primary_answers_and_the_call_is_recorded_with_usage():
    models = {"model-a": FakeChatModel(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    _, llm, recorder, tracker = make_gateway(models)
    reply = run(llm.chat(ModelRole.PLANNER, "Plan research on heat pumps"))
    assert "heat pumps" in reply.content
    [step] = recorder.named("llm.chat")
    assert step.model == "model-a"
    assert step.ended
    assert step.error is None
    assert step.handle.tokens_in > 0
    assert step.handle.attributes["router.role"] == "planner"
    assert step.handle.attributes["router.fallback_used"] is False
    assert tracker.usage.llm_calls == 1
    assert tracker.usage.tokens == step.handle.tokens_in + step.handle.tokens_out


def test_transient_failures_retry_then_fall_back_and_feed_the_breaker():
    flaky = FakeChatModel(model_name="model-a", fail_times=10)
    models = {"model-a": flaky, "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    reply = run(llm.chat(ModelRole.PLANNER, "question"))
    assert reply.content
    calls = recorder.named("llm.chat")
    assert [c.model for c in calls] == ["model-a", "model-a", "model-b"]  # 2 attempts, then fallback
    assert all(c.error and "TransientProviderError" in c.error for c in calls[:2])
    assert calls[2].handle.attributes["router.fallback_used"] is True
    assert gateway.breakers.get("fake-a").state is BreakerState.OPEN  # threshold 2


def test_open_breaker_skips_the_provider_entirely():
    models = {"model-a": FakeChatModel(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    for _ in range(2):
        gateway.breakers.get("fake-a").record_failure()
    run(llm.chat(ModelRole.PLANNER, "question"))
    assert [c.model for c in recorder.named("llm.chat")] == ["model-b"]


def test_all_providers_failing_raises_provider_unavailable():
    models = {
        "model-a": FakeChatModel(model_name="model-a", fail_times=99),
        "model-b": FakeChatModel(model_name="model-b", fail_times=99),
    }
    _, llm, _, _ = make_gateway(models, s=settings(breaker_failure_threshold=99))
    with pytest.raises(ProviderUnavailable):
        run(llm.chat(ModelRole.PLANNER, "question"))


def test_client_errors_fail_fast_without_retry_or_fallback():
    class BadRequest(Exception):
        status_code = 400

    class Broken(FakeChatModel):
        def _generate(self, *args, **kwargs):
            raise BadRequest("context too long")

    models = {"model-a": Broken(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    with pytest.raises(BadRequest):
        run(llm.chat(ModelRole.PLANNER, "question"))
    assert [c.model for c in recorder.named("llm.chat")] == ["model-a"]
    assert gateway.breakers.get("fake-a").consecutive_failures == 0


def test_structured_output_is_validated_and_repaired_once():
    models = {
        "model-a": FakeChatModel(model_name="model-a", invalid_times=1),
        "model-b": FakeChatModel(model_name="model-b"),
    }
    _, llm, recorder, _ = make_gateway(models)
    plan = run(llm.structured(ModelRole.PLANNER, "Plan research on heat pumps", Plan))
    assert len(plan.subquestions) >= 2
    assert len(recorder.named("llm.chat")) == 2  # the invalid answer and the repaired one


def test_economy_route_near_the_end_of_the_budget():
    models = {
        "model-a": FakeChatModel(model_name="model-a"),
        "model-b": FakeChatModel(model_name="model-b"),
        "model-a-fast": FakeChatModel(model_name="model-a-fast"),
    }
    _, llm, recorder, tracker = make_gateway(models)
    tracker.budget = Budget(max_llm_calls=10)
    tracker.usage.llm_calls = 9
    run(llm.chat(ModelRole.WORKER, "question"))
    [step] = recorder.named("llm.chat")
    assert step.model == "model-a-fast"
    assert step.handle.attributes["router.economy"] is True


def test_spent_budget_stops_the_call_before_it_is_made():
    models = {"model-a": FakeChatModel(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    _, llm, recorder, tracker = make_gateway(models)
    tracker.budget = Budget(max_llm_calls=1)
    tracker.usage.llm_calls = 1
    with pytest.raises(BudgetExceeded):
        run(llm.chat(ModelRole.PLANNER, "question"))
    assert models["model-a"].counters["calls"] == 0
    assert recorder.named("llm.chat") == []


def test_bound_tools_reach_every_provider_in_the_chain():
    from langchain_core.tools import tool

    @tool
    def web_search(query: str) -> str:
        """Search."""
        return "results"

    models = {
        "model-a": FakeChatModel(model_name="model-a", fail_times=5),
        "model-b": FakeChatModel(model_name="model-b"),
    }
    _, llm, _, _ = make_gateway(models)
    reply = run(llm.chat(ModelRole.WORKER, "research heat pumps", tools=[web_search]))
    assert reply.tool_calls[0]["name"] == "web_search"


# --------------------------------------------------------------------------- policy from settings


def test_fake_policy_uses_separate_writer_and_judge_families():
    policy = policy_from_settings(settings(llm_provider="fake", judge_provider="fake"))
    assert policy.resolve(ModelRole.SYNTHESIZER).targets[0].model == "fake-writer"
    assert policy.resolve(ModelRole.NOTES).targets[0].model == "fake-writer-fast"
    assert policy.resolve(ModelRole.JUDGE).targets[0].family == "fake-judge"


def test_keyed_providers_become_fallbacks_and_judge_differs_from_writers():
    policy = policy_from_settings(
        settings(
            llm_provider="groq",
            judge_provider="gemini",
            groq_api_key="g",
            gemini_api_key="m",
            openrouter_api_key="o",
        )
    )
    assert [t.provider for t in policy.resolve(ModelRole.PLANNER).targets] == ["groq", "openrouter", "gemini"]
    judge = policy.resolve(ModelRole.JUDGE).targets
    assert judge[0].provider == "gemini"
    assert all(t.family != "llama" for t in judge)


def test_providers_without_keys_are_not_used_as_fallbacks():
    policy = policy_from_settings(
        settings(llm_provider="groq", judge_provider="gemini", groq_api_key="g", gemini_api_key="m")
    )
    assert [t.provider for t in policy.resolve(ModelRole.PLANNER).targets] == ["groq", "gemini"]


def test_same_family_for_judge_and_writers_is_refused_at_startup():
    with pytest.raises(RoutingPolicyError, match="share the model family"):
        policy_from_settings(settings(llm_provider="gemini", judge_provider="gemini", gemini_api_key="m"))
