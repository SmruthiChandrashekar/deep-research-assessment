"""Request IDs and one access-log line per request.

Uses the caller's ``X-Request-ID`` when it looks sane, otherwise generates one.
The ID goes into a context variable (so every log line and error body carries it)
and back out on the response.
"""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.context import request_id_var
from app.gateway._asgi import header, send_problem

log = logging.getLogger("app.access")
_VALID = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = header(scope, b"x-request-id")
        request_id = incoming if incoming and _VALID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        response_started = False

        async def send_tracking(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send_with_id(message)

        try:
            await self.app(scope, receive, send_tracking)
        except Exception:
            # Unhandled errors would otherwise reach Starlette's outermost handler after
            # the request ID is gone; answer here so the 500 still carries it.
            if response_started:
                raise
            log.exception("unhandled error", extra={"path": scope.get("path")})
            await send_problem(
                scope,
                receive,
                send_with_id,
                500,
                "Internal server error",
                "Something went wrong. Quote the request_id when reporting it.",
            )
        finally:
            log.info(
                "request",
                extra={
                    "method": scope.get("method"),
                    "path": scope.get("path"),
                    "status": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            request_id_var.reset(token)
