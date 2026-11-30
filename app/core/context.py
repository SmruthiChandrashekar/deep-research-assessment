"""Per-request and per-run context, carried by ``contextvars`` so it reaches every
log line (and, later, every span) without being passed around explicitly."""

from __future__ import annotations

from contextvars import ContextVar

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
run_id_var: ContextVar[str | None] = ContextVar("run_id", default=None)
