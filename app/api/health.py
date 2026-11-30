"""Liveness and readiness.

- ``/health``: the process is up. Never touches dependencies, so an orchestrator
  does not restart a healthy API just because the database blinked.
- ``/ready``: the API can serve traffic, which means the database answers.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.db.session import ping

router = APIRouter(tags=["health"])


@router.get("/health", summary="Liveness probe")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get(
    "/ready", summary="Readiness probe", responses={503: {"description": "A dependency is unavailable"}}
)
async def ready(request: Request) -> JSONResponse:
    database_ok = await ping(request.app.state.engine)
    body = {
        "status": "ready" if database_ok else "not_ready",
        "checks": {"database": "ok" if database_ok else "unavailable"},
    }
    code = status.HTTP_200_OK if database_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(body, status_code=code)
