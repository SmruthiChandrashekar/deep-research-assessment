"""Which provider errors are worth retrying or falling back on.

Retry and fallback only on transient problems: rate limits, timeouts, connection
errors and 5xx. Client errors (bad request, auth, context too long) indicate a bug
or misconfiguration, so they fail fast instead of being repeated elsewhere
(docs/ARCHITECTURE.md §7.2).
"""

from __future__ import annotations

import httpx

RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_RETRYABLE_NAME_HINTS = ("RateLimit", "Timeout", "Connection", "ServiceUnavailable", "Overloaded")


class TransientProviderError(Exception):
    """Raised by the fake provider to simulate an outage."""

    status_code = 503


class ProviderUnavailable(Exception):
    """A provider failed with a transient error after its retries. The fallback
    chain moves on; if every provider raises this, the run fails with
    ``provider_unavailable``."""

    def __init__(self, provider: str, model: str, cause: BaseException) -> None:
        super().__init__(f"{provider}/{model} unavailable: {type(cause).__name__}: {cause}")
        self.provider = provider
        self.model = model
        self.cause = cause


def status_code_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ProviderUnavailable | TransientProviderError):
        return True
    if isinstance(exc, httpx.TimeoutException | httpx.TransportError | TimeoutError | ConnectionError):
        return True
    status = status_code_of(exc)
    if status is not None:
        return status in RETRYABLE_STATUS
    return any(hint in type(exc).__name__ for hint in _RETRYABLE_NAME_HINTS)
