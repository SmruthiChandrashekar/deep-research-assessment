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
    assert gateway.breakers.get("fake-a:model-a").state is BreakerState.OPEN  # threshold 2


def test_open_breaker_skips_the_provider_entirely():
    models = {"model-a": FakeChatModel(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    for _ in range(2):
        gateway.breakers.get("fake-a:model-a").record_failure()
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
    assert gateway.breakers.get("fake-a:model-a").consecutive_failures == 0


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
    # Gemini has a key but is the judge's family, so it is never a writer fallback.
    # Groq's other model comes before other providers (its quota is separate).
    planner = policy.resolve(ModelRole.PLANNER).targets
    assert [(t.provider, t.tier.value) for t in planner] == [
        ("groq", "strong"),
        ("groq", "fast"),
        ("openrouter", "strong"),
    ]
    judge = policy.resolve(ModelRole.JUDGE).targets
    assert judge[0].provider == "gemini"
    assert all(t.family != "llama" for t in judge)


def test_providers_without_keys_are_not_used_as_fallbacks():
    policy = policy_from_settings(
        settings(llm_provider="groq", judge_provider="gemini", groq_api_key="g", gemini_api_key="m")
    )
    assert [t.provider for t in policy.resolve(ModelRole.PLANNER).targets] == ["groq", "groq"]
    worker = policy.resolve(ModelRole.WORKER).targets
    assert [t.tier.value for t in worker] == ["fast", "strong"]  # 20b, then 120b


def test_same_family_for_judge_and_writers_is_refused_at_startup():
    with pytest.raises(RoutingPolicyError, match="share the model family"):
        policy_from_settings(settings(llm_provider="gemini", judge_provider="gemini", gemini_api_key="m"))


@pytest.mark.parametrize(
    ("model", "family"),
    [
        ("openai/gpt-oss-120b", "gpt-oss"),
        ("llama-3.3-70b-versatile", "llama"),
        ("meta-llama/llama-3.3-70b-instruct", "llama"),
        ("qwen/qwen3.8-27b", "qwen"),
        ("gemini-2.5-flash", "gemini"),
        ("mistralai/mistral-small-3.2-24b-instruct", "mistral"),
    ],
)
def test_model_family_comes_from_the_model_not_the_host(model, family):
    from app.llm.models import model_family

    assert model_family(model) == family


def test_groq_hosted_gpt_oss_with_gemini_judge_is_a_valid_policy():
    policy = policy_from_settings(
        settings(llm_provider="groq", judge_provider="gemini", groq_api_key="g", gemini_api_key="m")
    )
    assert policy.resolve(ModelRole.PLANNER).targets[0].family == "gpt-oss"
    assert policy.resolve(ModelRole.JUDGE).targets[0].family == "gemini"


def test_a_provider_that_cannot_serve_the_model_is_skipped_for_the_next_one():
    class ModelNotFound(Exception):
        status_code = 404

    class Retired(FakeChatModel):
        def _generate(self, *args, **kwargs):
            raise ModelNotFound("model retired")

    models = {"model-a": Retired(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    run(llm.chat(ModelRole.PLANNER, "question"))
    assert [c.model for c in recorder.named("llm.chat")] == ["model-a", "model-b"]  # no retries on a 404
    assert gateway.breakers.get("fake-a:model-a").consecutive_failures == 1


def test_forced_tool_refusals_are_retried():
    from app.llm.errors import is_retryable

    class BadRequest(Exception):
        status_code = 400

    assert is_retryable(BadRequest("Error code: 400 - {'code': 'tool_use_failed'}"))
    assert not is_retryable(BadRequest("context length exceeded"))


GROQ_BAD_JSON = (
    "Error code: 400 - {'error': {'message': \"Failed to generate JSON. Please adjust your prompt.\", "
    "'type': 'invalid_request_error', 'code': 'json_validate_failed'}}"
)


class _BadRequest(Exception):
    status_code = 400


class _BadJsonThenOk(FakeChatModel):
    """Fails like Groq's server-side JSON validation ``bad_times`` times, then answers."""

    bad_times: int = 0
    bad_calls: int = 0

    def _generate(self, *args, **kwargs):
        if self.bad_calls < self.bad_times:
            self.bad_calls += 1
            raise _BadRequest(GROQ_BAD_JSON)
        return super()._generate(*args, **kwargs)


def test_bad_generations_are_retried_but_not_provider_failures():
    from app.llm.errors import is_bad_generation, is_provider_unusable, is_retryable

    for code in ("json_validate_failed", "tool_use_failed", "output_parse_failed"):
        error = _BadRequest(f"Error code: 400 - {{'code': '{code}'}}")
        assert is_bad_generation(error)
        assert is_retryable(error)
        assert not is_provider_unusable(error)
    assert not is_bad_generation(_BadRequest("context length exceeded"))
    assert not is_bad_generation(_BadRequest("Error code: 429 - rate limit"))


def test_json_validate_failed_is_retried_on_the_same_model_without_tripping_the_breaker():
    models = {
        "model-a": _BadJsonThenOk(model_name="model-a", bad_times=1),
        "model-b": FakeChatModel(model_name="model-b"),
    }
    gateway, llm, recorder, _ = make_gateway(models)
    reply = run(llm.structured(ModelRole.WORKER, "Plan research on heat pumps", Plan))
    assert len(reply.subquestions) >= 2
    calls = recorder.named("llm.chat")
    assert [c.model for c in calls] == ["model-a", "model-a"]  # one bad generation, then a retry
    assert "json_validate_failed" in (calls[0].error or "")
    assert gateway.breakers.get("fake-a:model-a").consecutive_failures == 0


def test_repeated_bad_json_falls_back_to_the_next_model_and_keeps_the_breaker_closed():
    models = {
        "model-a": _BadJsonThenOk(model_name="model-a", bad_times=99),
        "model-b": FakeChatModel(model_name="model-b"),
    }
    gateway, llm, recorder, _ = make_gateway(models, economy=False)
    reply = run(llm.structured(ModelRole.WORKER, "Plan research on heat pumps", Plan))
    assert len(reply.subquestions) >= 2
    assert [c.model for c in recorder.named("llm.chat")] == ["model-a", "model-a", "model-b"]
    assert gateway.breakers.get("fake-a:model-a").state is BreakerState.CLOSED
    assert gateway.breakers.get("fake-a:model-a").consecutive_failures == 0


def test_token_limiter_waits_for_the_window_instead_of_overspending():
    from app.llm.token_limiter import TokenRateLimiter

    now = {"t": 0.0}
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        now["t"] += seconds

    limiter = TokenRateLimiter(1000, clock=lambda: now["t"], sleep=fake_sleep)

    async def go():
        assert await limiter.acquire(600) == 0
        assert await limiter.acquire(300) == 0
        waited = await limiter.acquire(300)  # 1200 > 1000: wait for the first to expire
        return waited

    waited = run(go())
    assert waited == pytest.approx(60.05)
    assert slept == [pytest.approx(60.05)]


def test_token_limits_are_kept_per_model_not_per_provider():
    s = settings(groq_api_key="g", groq_tokens_per_minute=8000)
    gateway = AIGateway(
        s,
        policy=policy_from_settings(s.model_copy(update={"llm_provider": "groq", "judge_provider": "fake"})),
    )
    strong = ModelTarget("groq", "openai/gpt-oss-120b", "gpt-oss", Tier.STRONG)
    fast = ModelTarget("groq", "openai/gpt-oss-20b", "gpt-oss", Tier.FAST)
    assert gateway.token_limiter(strong) is gateway.token_limiter(strong)
    assert gateway.token_limiter(strong) is not gateway.token_limiter(fast)
    assert gateway.token_limiter(JUDGE) is None  # no limit configured for that provider


def test_gpt_oss_on_groq_gets_low_reasoning_effort():
    s = settings(groq_api_key="g")
    model = ModelFactory(s).model(ModelTarget("groq", "openai/gpt-oss-20b", "gpt-oss", Tier.FAST), 0.0)
    other = ModelFactory(s).model(ModelTarget("groq", "qwen/qwen3.8-27b", "qwen", Tier.FAST), 0.0)
    assert model.reasoning_effort == "low"
    assert other.reasoning_effort is None


def test_a_request_too_large_for_one_provider_falls_back_to_the_next():
    class RequestTooLarge(Exception):
        status_code = 413

    class Small(FakeChatModel):
        def _generate(self, *args, **kwargs):
            raise RequestTooLarge("Request too large for model on tokens per minute")

    models = {"model-a": Small(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    _, llm, recorder, _ = make_gateway(models)
    run(llm.chat(ModelRole.PLANNER, "question"))
    assert [c.model for c in recorder.named("llm.chat")] == ["model-a", "model-b"]  # no retries on a 413


def test_token_estimate_counts_what_is_sent_not_message_metadata():
    from langchain_core.messages import AIMessage, HumanMessage

    from app.llm.token_limiter import estimate_tokens

    reply = AIMessage(
        "",
        tool_calls=[{"name": "web_search", "args": {"query": "heat pumps"}, "id": "c1"}],
        additional_kwargs={"reasoning_content": "x" * 8_000},
        response_metadata={"token_usage": {"prompt_tokens": 1}, "model_name": "m" * 2_000},
    )
    plain = estimate_tokens([HumanMessage("q" * 400)], output_allowance=0)
    with_reply = estimate_tokens([HumanMessage("q" * 400), reply], output_allowance=0)
    assert plain == 100
    assert with_reply - plain < 50  # the tool call counts; reasoning and metadata do not
    assert estimate_tokens("x" * 400, output_allowance=0) == 100


def test_a_daily_quota_is_not_retried_and_moves_to_the_next_model():
    from app.llm.errors import is_provider_unusable, is_retryable

    class RateLimitError(Exception):
        status_code = 429

    daily = RateLimitError(
        "Error code: 429 - Rate limit reached for model `openai/gpt-oss-20b` on tokens per day (TPD): "
        "Limit 200000, Used 199466"
    )
    per_minute = RateLimitError("Error code: 429 - Rate limit reached on tokens per minute (TPM)")
    assert not is_retryable(daily)
    assert is_provider_unusable(daily)
    assert is_retryable(per_minute)
    assert not is_provider_unusable(per_minute)

    class OutOfQuota(FakeChatModel):
        def _generate(self, *args, **kwargs):
            raise RateLimitError(str(daily))

    models = {"model-a": OutOfQuota(model_name="model-a"), "model-b": FakeChatModel(model_name="model-b")}
    gateway, llm, recorder, _ = make_gateway(models)
    run(llm.chat(ModelRole.PLANNER, "question"))
    assert [c.model for c in recorder.named("llm.chat")] == ["model-a", "model-b"]  # no retries
    # The breaker is per model, so the other model of the same provider stays usable.
    assert gateway.breakers.get("fake-a:model-a").consecutive_failures == 1
    assert gateway.breakers.get("fake-b:model-b").consecutive_failures == 0


def test_economy_mode_cheapens_planning_but_never_drops_fallbacks():
    policy = policy_from_settings(
        settings(llm_provider="groq", judge_provider="gemini", groq_api_key="g", gemini_api_key="m")
    )
    for role in ModelRole:
        if role is ModelRole.JUDGE:
            continue
        normal = policy.resolve(role).targets
        low = policy.resolve(role, remaining_budget=0.05).targets
        assert len(low) >= len(normal) >= 2, role  # 20b and 120b are always both reachable
    assert policy.resolve(ModelRole.PLANNER, remaining_budget=0.05).targets[0].tier.value == "fast"
    assert policy.resolve(ModelRole.SYNTHESIZER, remaining_budget=0.05).targets[0].tier.value == "strong"
