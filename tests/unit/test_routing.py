import pytest

from app.llm.routing import (
    ModelRole,
    ModelTarget,
    NoRouteAvailable,
    Route,
    RoutingPolicy,
    RoutingPolicyError,
    Tier,
    default_policy,
)

FAST = ModelTarget("groq", "small", "llama", Tier.FAST)
STRONG = ModelTarget("groq", "large", "llama", Tier.STRONG)
STRONG_FB = ModelTarget("openrouter", "large", "llama", Tier.STRONG)
JUDGE = ModelTarget("gemini", "judge", "gemini", Tier.STRONG)


def make_routes(judge: ModelTarget = JUDGE) -> dict[ModelRole, Route]:
    routes = {role: Route((STRONG, STRONG_FB)) for role in ModelRole}
    routes[ModelRole.WORKER] = Route((FAST, STRONG_FB))
    routes[ModelRole.JUDGE] = Route((judge,), temperature=0.0)
    return routes


def test_default_policy_loads_and_routes_every_role():
    policy = default_policy()
    for role in ModelRole:
        assert policy.resolve(role).targets


def test_primary_then_fallback_order():
    decision = RoutingPolicy(make_routes()).resolve(ModelRole.PLANNER)
    assert [t.provider for t in decision.targets] == ["groq", "openrouter"]
    assert decision.economy is False


def test_open_breaker_skips_provider():
    decision = RoutingPolicy(make_routes()).resolve(ModelRole.PLANNER, unavailable_providers={"groq"})
    assert [t.provider for t in decision.targets] == ["openrouter"]
    assert decision.skipped_providers == ("groq:large",)


def test_an_open_breaker_for_one_model_skips_only_that_model():
    routes = make_routes()
    planner = routes[ModelRole.PLANNER]
    blocked = planner.targets[0].key
    decision = RoutingPolicy(routes).resolve(ModelRole.PLANNER, unavailable_providers={blocked})
    assert planner.targets[0] not in decision.targets
    assert decision.skipped_providers == (blocked,)


def test_no_available_provider_raises():
    with pytest.raises(NoRouteAvailable):
        RoutingPolicy(make_routes()).resolve(ModelRole.JUDGE, unavailable_providers={"gemini"})


def test_economy_route_used_when_budget_is_low():
    policy = RoutingPolicy(make_routes(), economy_routes={ModelRole.WORKER: Route((FAST,))})
    low = policy.resolve(ModelRole.WORKER, remaining_budget=0.1)
    assert low.economy is True
    assert low.targets == (FAST,)
    normal = policy.resolve(ModelRole.WORKER, remaining_budget=0.9)
    assert normal.economy is False


def test_roles_without_economy_route_are_unchanged_when_budget_is_low():
    policy = RoutingPolicy(make_routes(), economy_routes={ModelRole.WORKER: Route((FAST,))})
    decision = policy.resolve(ModelRole.SYNTHESIZER, remaining_budget=0.05)
    assert decision.economy is False
    assert decision.targets[0] == STRONG


def test_judge_must_use_a_different_family_than_the_synthesizer():
    same_family_judge = ModelTarget("openrouter", "llama-judge", "llama", Tier.STRONG)
    with pytest.raises(RoutingPolicyError, match="share the model family"):
        RoutingPolicy(make_routes(judge=same_family_judge))


def test_every_role_needs_a_route():
    routes = make_routes()
    del routes[ModelRole.NOTES]
    with pytest.raises(RoutingPolicyError, match="notes"):
        RoutingPolicy(routes)
