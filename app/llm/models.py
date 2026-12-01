"""Turn settings into a routing policy, and routing targets into LangChain models.

Which providers exist depends on configuration: the primary provider for writing
roles (``LLM_PROVIDER``), the judge provider (``JUDGE_PROVIDER``), and any other
provider with a key, which becomes a fallback. Model names are settings, not code.
"""

from __future__ import annotations

from collections.abc import Callable

from langchain_core.language_models import BaseChatModel
from langchain_core.rate_limiters import InMemoryRateLimiter

from app.core.config import Settings
from app.llm.fake import FakeChatModel
from app.llm.routing import ModelRole, ModelTarget, Route, RoutingPolicy, Tier

ModelBuilder = Callable[[ModelTarget, float], BaseChatModel]


_FAMILIES = (
    ("gpt-oss", "gpt-oss"),
    ("gpt-", "gpt"),
    ("llama", "llama"),
    ("qwen", "qwen"),
    ("mistral", "mistral"),
    ("mixtral", "mistral"),
    ("gemma", "gemma"),
    ("gemini", "gemini"),
    ("claude", "claude"),
    ("deepseek", "deepseek"),
)


def model_family(model: str) -> str:
    """Model family from its id (e.g. ``openai/gpt-oss-120b`` → ``gpt-oss``). The
    judge-independence check compares families, so this must not depend on which
    provider hosts the model."""
    name = model.lower().rsplit("/", 1)[-1]
    for marker, family in _FAMILIES:
        if marker in name:
            return family
    return name.split("-")[0]


def _target(provider: str, model: str, tier: Tier) -> ModelTarget:
    return ModelTarget(provider, model, model_family(model), tier)


def _targets(settings: Settings) -> dict[str, dict[str, ModelTarget]]:
    s = settings
    return {
        "groq": {
            "strong": _target("groq", s.groq_strong_model, Tier.STRONG),
            "fast": _target("groq", s.groq_fast_model, Tier.FAST),
        },
        "openrouter": {
            "strong": _target("openrouter", s.openrouter_model, Tier.STRONG),
            "fast": _target("openrouter", s.openrouter_model, Tier.FAST),
            "judge": _target("openrouter", s.openrouter_judge_model, Tier.STRONG),
        },
        "gemini": {
            "strong": _target("gemini", s.gemini_model, Tier.STRONG),
            "fast": _target("gemini", s.gemini_model, Tier.FAST),
            "judge": _target("gemini", s.gemini_model, Tier.STRONG),
        },
        "fake": {
            "strong": ModelTarget("fake", "fake-writer", "fake-writer", Tier.STRONG),
            "fast": ModelTarget("fake", "fake-writer-fast", "fake-writer", Tier.FAST),
            "judge": ModelTarget("fake", "fake-judge", "fake-judge", Tier.STRONG),
        },
    }


def _has_key(settings: Settings, provider: str) -> bool:
    keys = {
        "groq": settings.groq_api_key,
        "openrouter": settings.openrouter_api_key,
        "gemini": settings.gemini_api_key,
        "fake": True,
    }
    return bool(keys.get(provider))


def policy_from_settings(settings: Settings) -> RoutingPolicy:
    """Primary provider first, then every other keyed provider as a fallback (the
    fake provider is never a silent fallback for a real one). Raises
    ``RoutingPolicyError`` if the judge would share the writers' model family."""
    targets = _targets(settings)
    primary = settings.llm_provider
    judge_family = (
        "fake-judge"
        if settings.judge_provider == "fake"
        else targets[settings.judge_provider].get("judge", targets[settings.judge_provider]["strong"]).family
    )
    fallbacks = [
        p
        for p in ("groq", "openrouter", "gemini")
        if p != primary and _has_key(settings, p) and targets[p]["strong"].family != judge_family
    ]

    def chain(tier: str) -> tuple[ModelTarget, ...]:
        if primary == "fake":
            return (targets["fake"][tier],)
        # The primary provider's other tier comes first: providers limit each model
        # separately, so when one model's quota runs out its sibling usually still works.
        sibling = targets[primary]["fast" if tier == "strong" else "strong"]
        own = (
            (targets[primary][tier], sibling)
            if sibling.model != targets[primary][tier].model
            else (targets[primary][tier],)
        )
        return (*own, *(targets[p][tier] for p in fallbacks))

    judge = settings.judge_provider
    if judge == "fake":
        judge_chain: tuple[ModelTarget, ...] = (targets["fake"]["judge"],)
    else:
        judge_first = targets[judge].get("judge", targets[judge]["strong"])
        others = (
            tuple(
                targets[p]["judge"]
                for p in ("gemini", "openrouter")
                if p != judge
                and _has_key(settings, p)
                and targets[p]["judge"].family != targets[primary]["strong"].family
            )
            if primary != "fake"
            else ()
        )
        judge_chain = (judge_first, *others)

    strong, fast = chain("strong"), chain("fast")
    routes = {
        ModelRole.PLANNER: Route(strong, temperature=0.2),
        ModelRole.WORKER: Route(fast, temperature=0.2),
        ModelRole.NOTES: Route(fast, temperature=0.0),
        ModelRole.CRITIC: Route(strong, temperature=0.0),
        ModelRole.SYNTHESIZER: Route(strong, temperature=0.3),
        ModelRole.JUDGE: Route(judge_chain, temperature=0.0),
    }
    # Near the end of the budget, planning and critique move to the fast chain (cheaper
    # first, the strong model still a fallback). The synthesizer stays strong: the
    # final report is where quality matters most. No route ever loses its fallbacks:
    # an economy route without them once failed a run when the fast model's quota ran out.
    economy = {
        ModelRole.PLANNER: Route(fast, temperature=0.2),
        ModelRole.CRITIC: Route(fast, temperature=0.0),
    }
    return RoutingPolicy(routes, economy)


class ModelFactory:
    """Builds (and caches) one LangChain model per target and temperature, with a
    shared client-side rate limiter per provider."""

    def __init__(self, settings: Settings, *, fake_builder: ModelBuilder | None = None) -> None:
        self.settings = settings
        self._fake_builder = fake_builder
        self._cache: dict[tuple[str, str, float], BaseChatModel] = {}
        rpm = {
            "groq": settings.groq_requests_per_minute,
            "gemini": settings.gemini_requests_per_minute,
            "openrouter": settings.openrouter_requests_per_minute,
            "fake": 60_000,
        }
        self._limiters = {
            provider: InMemoryRateLimiter(
                requests_per_second=per_minute / 60,
                check_every_n_seconds=0.05,
                max_bucket_size=max(1, per_minute // 10),
            )
            for provider, per_minute in rpm.items()
        }

    def model(self, target: ModelTarget, temperature: float) -> BaseChatModel:
        key = (target.provider, target.model, temperature)
        if key not in self._cache:
            self._cache[key] = self._build(target, temperature)
        return self._cache[key]

    def _build(self, target: ModelTarget, temperature: float) -> BaseChatModel:
        s = self.settings
        limiter = self._limiters.get(target.provider, self._limiters["fake"])
        # max_retries=0: retries, backoff and fallback are owned by the gateway, so they
        # are visible in traces and feed the circuit breakers.
        if target.provider.startswith("fake"):
            if self._fake_builder is not None:
                return self._fake_builder(target, temperature)
            return FakeChatModel(provider="fake", model_name=target.model, rate_limiter=limiter)
        if target.provider == "groq":
            from langchain_groq import ChatGroq

            # gpt-oss models reason before answering; those hidden tokens count against the
            # free tier's tokens-per-minute limit, so keep reasoning short unless configured.
            reasoning = s.groq_reasoning_effort if "gpt-oss" in target.model else None
            return ChatGroq(
                model_name=target.model,
                groq_api_key=s.groq_api_key,
                temperature=temperature,
                request_timeout=s.llm_timeout_seconds,
                max_retries=0,
                rate_limiter=limiter,
                reasoning_effort=reasoning,
            )
        if target.provider == "gemini":
            from langchain_google_genai import ChatGoogleGenerativeAI

            return ChatGoogleGenerativeAI(
                model=target.model,
                google_api_key=s.gemini_api_key,
                temperature=temperature,
                timeout=s.llm_timeout_seconds,
                max_retries=0,
                rate_limiter=limiter,
            )
        if target.provider == "openrouter":
            from langchain_openai import ChatOpenAI

            return ChatOpenAI(
                model=target.model,
                api_key=s.openrouter_api_key,
                base_url=s.openrouter_base_url,
                temperature=temperature,
                timeout=s.llm_timeout_seconds,
                max_retries=0,
                rate_limiter=limiter,
            )
        raise ValueError(f"unknown provider {target.provider!r}")
