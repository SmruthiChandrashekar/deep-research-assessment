"""Reject request bodies above a size limit before anything parses them.

``Content-Length`` is checked up front. Bodies without it (chunked uploads) are
read here up to the limit and then replayed to the app; reading them here, rather
than raising mid-stream, matters because FastAPI turns errors raised while it
reads a body into a 400, which would hide the real reason. Bodies are capped at a
few kilobytes, so buffering them is cheap.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.gateway._asgi import header, send_problem


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = header(scope, b"content-length")
        if declared is not None and declared.isdigit():
            if int(declared) > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            await self.app(scope, receive, send)  # the server enforces Content-Length itself
            return

        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            size += len(message.get("body", b""))
            if size > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        await send_problem(
            scope,
            receive,
            send,
            413,
            "Request body too large",
            f"Request bodies are limited to {self.max_bytes} bytes.",
            type_="body-too-large",
        )
