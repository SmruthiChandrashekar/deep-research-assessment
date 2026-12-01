"""API gateway layer: cross-cutting HTTP concerns as pure ASGI middleware
(docs/ARCHITECTURE.md §4, docs/adr/007-in-process-api-gateway.md).

Order, outermost first: request metrics → request ID → body-size limit → API-key
auth → rate limit. The OpenTelemetry server span wraps all of them.
Idempotency is enforced by the submit service using a unique key on the run.
"""

from __future__ import annotations

from fastapi import FastAPI

from app.core.config import Settings
from app.gateway.auth import ApiKeyAuthMiddleware
from app.gateway.body_limit import BodySizeLimitMiddleware
from app.gateway.metrics import RequestMetricsMiddleware
from app.gateway.rate_limit import RateLimitMiddleware
from app.gateway.request_id import RequestIdMiddleware

# Operational endpoints stay reachable without a key and are never rate limited.
OPEN_PATHS = frozenset({"/health", "/ready", "/metrics", "/docs", "/redoc", "/openapi.json"})


def install_gateway(app: FastAPI, settings: Settings) -> None:
    # Starlette makes the last-added middleware the outermost, so add in reverse.
    app.add_middleware(
        RateLimitMiddleware,
        per_minute=settings.rate_limit_per_minute,
        submit_per_minute=settings.submit_rate_limit_per_minute,
        open_paths=OPEN_PATHS,
    )
    app.add_middleware(
        ApiKeyAuthMiddleware,
        api_keys=[k.get_secret_value() for k in settings.api_keys],
        open_paths=OPEN_PATHS,
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(RequestMetricsMiddleware)  # outermost: rejections are measured too
