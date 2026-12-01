"""Model router: callers name a role, the policy decides which models to try.

- Each role maps to an ordered list of targets; later targets are fallbacks.
- Roles with an economy route switch to it when the run's remaining budget
  falls below a threshold.
- Providers whose circuit breaker is open are skipped.
- The judge must not share a model family with the synthesizer (requirement N11).

See docs/ARCHITECTURE.md §7.1 and docs/adr/003-ai-gateway-router-fallback.md.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum


class ModelRole(StrEnum):
    PLANNER = "planner"
    WORKER = "worker"
    NOTES = "notes"
    CRITIC = "critic"
    SYNTHESIZER = "synthesizer"
    JUDGE = "judge"


class Tier(StrEnum):
    FAST = "fast"
    STRONG = "strong"


@dataclass(frozen=True, slots=True)
class ModelTarget:
    provider: str  # "groq", "openrouter", "gemini", "fake"
    model: str
    family: str  # model family, e.g. "llama", "gemini"; used for judge independence
    tier: Tier

    @property
    def key(self) -> str:
        """Circuit-breaker key. Per model, because providers limit each model
        separately (Groq's daily token cap is per model)."""
        return f"{self.provider}:{self.model}"


@dataclass(frozen=True, slots=True)
class Route:
    targets: tuple[ModelTarget, ...]
    temperature: float = 0.2

    def __post_init__(self) -> None:
        if not self.targets:
            raise ValueError("a route needs at least one target")


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    role: ModelRole
    targets: tuple[ModelTarget, ...]
    temperature: float
    economy: bool
    skipped_providers: tuple[str, ...]


class NoRouteAvailable(RuntimeError):
    def __init__(self, role: ModelRole, skipped: Iterable[str]) -> None:
        skipped = tuple(skipped)
        super().__init__(
            f"no available model for role {role.value!r} (skipped: {', '.join(skipped) or 'none'})"
        )
        self.role = role
        self.skipped = skipped


class RoutingPolicyError(ValueError):
    """The routing policy itself is invalid."""


class RoutingPolicy:
    def __init__(
        self,
        routes: Mapping[ModelRole, Route],
        economy_routes: Mapping[ModelRole, Route] | None = None,
        economy_threshold: float = 0.2,
    ) -> None:
        missing = set(ModelRole) - set(routes)
        if missing:
            raise RoutingPolicyError(f"missing routes for: {sorted(r.value for r in missing)}")
        if not 0.0 <= economy_threshold <= 1.0:
            raise RoutingPolicyError("economy_threshold must be between 0 and 1")
        judge_family = routes[ModelRole.JUDGE].targets[0].family
        writer_family = routes[ModelRole.SYNTHESIZER].targets[0].family
        if judge_family == writer_family:
            raise RoutingPolicyError(
                f"judge and synthesizer share the model family {judge_family!r}; "
                "use a different family for the judge to reduce self-preference bias"
            )
        self._routes = dict(routes)
        self._economy = dict(economy_routes or {})
        self._threshold = economy_threshold

    def resolve(
        self,
        role: ModelRole,
        *,
        remaining_budget: float = 1.0,
        unavailable_providers: Iterable[str] = (),
    ) -> RoutingDecision:
        """Pick the ordered targets for ``role``.

        ``remaining_budget`` is the fraction of the run budget left (0–1).
        ``unavailable_providers`` are open circuit breakers: a whole provider
        (``"groq"``) or one model (``"groq:openai/gpt-oss-20b"``).
        """
        economy = remaining_budget < self._threshold and role in self._economy
        route = self._economy[role] if economy else self._routes[role]
        blocked = set(unavailable_providers)

        def is_blocked(t: ModelTarget) -> bool:
            return t.provider in blocked or t.key in blocked

        targets = tuple(t for t in route.targets if not is_blocked(t))
        skipped = tuple(dict.fromkeys(t.key for t in route.targets if is_blocked(t)))
        if not targets:
            raise NoRouteAvailable(role, skipped)
        return RoutingDecision(role, targets, route.temperature, economy, skipped)


def default_policy() -> RoutingPolicy:
    """Example policy. Model names are placeholders set from configuration in Phase 6;
    check each provider's current model list before using them."""
    strong = ModelTarget("groq", "openai/gpt-oss-120b", "gpt-oss", Tier.STRONG)
    fast = ModelTarget("groq", "openai/gpt-oss-20b", "gpt-oss", Tier.FAST)
    strong_fb = ModelTarget("openrouter", "meta-llama/llama-3.3-70b-instruct", "llama", Tier.STRONG)
    judge = ModelTarget("gemini", "gemini-3.5-flash", "gemini", Tier.STRONG)
    judge_fb = ModelTarget("openrouter", "mistralai/mistral-small", "mistral", Tier.STRONG)

    routes = {
        ModelRole.PLANNER: Route((strong, strong_fb), temperature=0.2),
        ModelRole.WORKER: Route((fast, strong_fb), temperature=0.2),
        ModelRole.NOTES: Route((fast, strong_fb), temperature=0.0),
        ModelRole.CRITIC: Route((strong, strong_fb), temperature=0.0),
        ModelRole.SYNTHESIZER: Route((strong, strong_fb), temperature=0.3),
        ModelRole.JUDGE: Route((judge, judge_fb), temperature=0.0),
    }
    economy = {
        ModelRole.WORKER: Route((fast,), temperature=0.2),
        ModelRole.NOTES: Route((fast,), temperature=0.0),
    }
    return RoutingPolicy(routes, economy)
