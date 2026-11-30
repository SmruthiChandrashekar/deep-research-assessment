"""Small helpers shared by the gateway middleware."""

from __future__ import annotations

from starlette.types import Receive, Scope, Send

from app.api.errors import problem_response


async def send_problem(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    title: str,
    detail: str,
    *,
    type_: str = "about:blank",
    headers: dict[str, str] | None = None,
) -> None:
    response = problem_response(
        status, title, detail, type_=type_, instance=scope.get("path"), headers=headers
    )
    await response(scope, receive, send)


def header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return str(value.decode("latin-1"))
    return None
