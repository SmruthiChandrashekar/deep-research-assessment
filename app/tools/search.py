"""Web search with a provider fallback chain, circuit breakers and a cache
(docs/adr/004-search-provider.md).

Tavily is the primary (built for LLM agents), DuckDuckGo the keyless fallback, and
a fake provider serves offline runs. Results are cached per query string so
re-runs and comparisons do not spend free-tier quota twice.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.core import metrics
from app.core.config import Settings
from app.llm.circuit_breaker import BreakerRegistry
from app.llm.errors import is_retryable
from app.tools import fake_web

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    snippet: str


@dataclass(frozen=True)
class SearchOutcome:
    results: list[SearchResult]
    provider: str
    cached: bool


class SearchUnavailable(Exception):
    pass


class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, k: int) -> list[SearchResult]: ...


class TavilySearch:
    name = "tavily"
    endpoint = "https://api.tavily.com/search"

    def __init__(self, http: httpx.AsyncClient, api_key: str, timeout: float = 20.0) -> None:
        self.http, self.api_key, self.timeout = http, api_key, timeout

    async def search(self, query: str, k: int) -> list[SearchResult]:
        # Check Tavily's current API reference for auth details; a Bearer key is sent here.
        response = await self.http.post(
            self.endpoint,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"query": query, "max_results": k, "search_depth": "basic"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        return [
            SearchResult(url=r["url"], title=r.get("title") or r["url"], snippet=r.get("content") or "")
            for r in response.json().get("results", [])
            if r.get("url")
        ]


class DuckDuckGoSearch:
    name = "duckduckgo"

    async def search(self, query: str, k: int) -> list[SearchResult]:
        from ddgs import DDGS

        rows = await asyncio.to_thread(lambda: list(DDGS().text(query, max_results=k)))  # sync library
        return [
            SearchResult(url=r["href"], title=r.get("title") or r["href"], snippet=r.get("body") or "")
            for r in rows
            if r.get("href")
        ]


class FakeSearch:
    name = "fake"

    async def search(self, query: str, k: int) -> list[SearchResult]:
        return [SearchResult(**r) for r in fake_web.search_results(query, k)]


class SearchService:
    def __init__(
        self,
        providers: Sequence[SearchProvider],
        breakers: BreakerRegistry,
        *,
        cache_ttl_seconds: float = 3600.0,
        cache_size: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not providers:
            raise ValueError("at least one search provider is required")
        self.providers = list(providers)
        self.breakers = breakers
        self.cache_ttl = cache_ttl_seconds
        self.cache_size = cache_size
        self.clock = clock
        self._cache: OrderedDict[tuple[str, int], tuple[float, SearchOutcome]] = OrderedDict()

    async def search(self, query: str, k: int) -> SearchOutcome:
        key = (" ".join(query.lower().split()), k)
        hit = self._cache.get(key)
        if hit and self.clock() - hit[0] < self.cache_ttl:
            self._cache.move_to_end(key)
            metrics.SEARCH_REQUESTS.labels(hit[1].provider, "cache_hit").inc()
            return SearchOutcome(hit[1].results, hit[1].provider, cached=True)

        errors: list[str] = []
        for provider in self.providers:
            breaker = self.breakers.get(f"search:{provider.name}")
            if not breaker.allow_request():
                metrics.SEARCH_REQUESTS.labels(provider.name, "circuit_open").inc()
                errors.append(f"{provider.name}: circuit open")
                continue
            try:
                results = await provider.search(query, k)
            except Exception as exc:
                if is_retryable(exc):
                    breaker.record_failure()
                else:
                    breaker.record_success()  # reachable; the request itself was wrong
                log.warning(
                    "search provider failed", extra={"provider": provider.name, "error": repr(exc)[:300]}
                )
                metrics.SEARCH_REQUESTS.labels(provider.name, "error").inc()
                errors.append(f"{provider.name}: {type(exc).__name__}")
                continue
            breaker.record_success()
            metrics.SEARCH_REQUESTS.labels(provider.name, "ok").inc()
            outcome = SearchOutcome(results[:k], provider.name, cached=False)
            self._cache[key] = (self.clock(), outcome)
            if len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
            return outcome
        raise SearchUnavailable("; ".join(errors) or "no search provider available")


def build_search_service(
    settings: Settings, http: httpx.AsyncClient, breakers: BreakerRegistry
) -> SearchService:
    providers: list[SearchProvider] = []
    if settings.search_provider == "fake":
        providers.append(FakeSearch())
    else:
        if settings.search_provider == "tavily" and settings.tavily_api_key:
            providers.append(TavilySearch(http, settings.tavily_api_key.get_secret_value()))
        providers.append(DuckDuckGoSearch())
    return SearchService(providers, breakers, cache_ttl_seconds=settings.search_cache_ttl_seconds)
