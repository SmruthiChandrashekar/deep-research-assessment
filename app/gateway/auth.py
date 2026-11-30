"""Optional API-key authentication. Off when ``API_KEYS`` is empty."""

from __future__ import annotations

import hmac
from collections.abc import Iterable

from starlette.types import ASGIApp, Receive, Scope, Send

from app.gateway._asgi import header, send_problem


class ApiKeyAuthMiddleware:
    def __init__(self, app: ASGIApp, *, api_keys: Iterable[str], open_paths: frozenset[str]) -> None:
        self.app = app
        self.keys = [k.encode() for k in api_keys if k]
        self.open_paths = open_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.keys or scope.get("path") in self.open_paths:
            await self.app(scope, receive, send)
            return
        presented = (header(scope, b"x-api-key") or "").encode()
        # Compare against every key in constant time, so timing reveals nothing.
        if not any(hmac.compare_digest(presented, key) for key in self.keys):
            await send_problem(
                scope,
                receive,
                send,
                401,
                "Missing or invalid API key",
                "Send a valid key in the X-API-Key header.",
                type_="unauthorized",
                headers={"WWW-Authenticate": "ApiKey"},
            )
            return
        await self.app(scope, receive, send)
