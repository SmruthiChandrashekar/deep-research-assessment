"""Per-client token-bucket rate limiting.

Each client (its API key, otherwise its IP address) has a general bucket and a
stricter one for submit routes, which start expensive research. Over-limit
requests get 429 with ``Retry-After``. State is per process; behind several API
replicas it would move to Redis or a managed gateway (ADR 007).
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from starlette.types import ASGIApp, Receive, Scope, Send

from app.gateway._asgi import header, send_problem

SUBMIT_ROUTES = frozenset({"/research/query", "/research/compare"})
MAX_TRACKED_CLIENTS = 10_000


@dataclass
class TokenBucket:
    capacity: float
    refill_per_second: float
    tokens: float
    updated: float

    def take(self, now: float) -> float:
        """Take one token. Returns 0 if allowed, else seconds until one is available."""
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.refill_per_second)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.refill_per_second


class BucketStore:
    """Buckets per key with least-recently-used eviction, so memory stays bounded."""

    def __init__(self, per_minute: int, clock: Callable[[], float]) -> None:
        self.per_minute = per_minute
        self.clock = clock
        self._buckets: OrderedDict[str, TokenBucket] = OrderedDict()

    def take(self, key: str) -> float:
        now = self.clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(self.per_minute, self.per_minute / 60, self.per_minute, now)
            self._buckets[key] = bucket
            if len(self._buckets) > MAX_TRACKED_CLIENTS:
                self._buckets.popitem(last=False)
        else:
            self._buckets.move_to_end(key)
        return bucket.take(now)


class RateLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        per_minute: int,
        submit_per_minute: int,
        open_paths: frozenset[str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.open_paths = open_paths
        self.general = BucketStore(per_minute, clock)
        self.submit = BucketStore(submit_per_minute, clock)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path in self.open_paths:
            await self.app(scope, receive, send)
            return

        api_key = header(scope, b"x-api-key")
        client = scope.get("client")
        key = f"key:{api_key}" if api_key else f"ip:{client[0] if client else 'unknown'}"

        wait = self.general.take(key)
        if not wait and scope.get("method") == "POST" and path in SUBMIT_ROUTES:
            wait = self.submit.take(key)
        if wait:
            retry_after = max(1, math.ceil(wait))
            await send_problem(
                scope,
                receive,
                send,
                429,
                "Too many requests",
                f"Rate limit reached. Retry in {retry_after} s.",
                type_="rate-limited",
                headers={"Retry-After": str(retry_after)},
            )
            return
        await self.app(scope, receive, send)
