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


# 413: the request is larger than this provider accepts at all (Groq: one request above
# the per-minute token limit). Retrying cannot help; a provider with larger limits can.
UNUSABLE_STATUS = frozenset({401, 403, 404, 413})
_UNUSABLE_NAME_HINTS = ("NotFound", "PermissionDenied", "Authentication", "Unauthorized", "TooLarge")


# A daily quota resets in hours, not seconds: retrying burns time, the next model may work.
_DAILY_QUOTA_HINTS = ("tokens per day", "requests per day", "(TPD)", "(RPD)", "per day")


def is_daily_quota(exc: BaseException) -> bool:
    return any(hint in str(exc) for hint in _DAILY_QUOTA_HINTS)


def is_provider_unusable(exc: BaseException) -> bool:
    """Wrong key, no access, a retired model, a request too large for this
    provider, or its daily quota used up: retrying the same model is pointless, but
    the next target in the chain may work."""
    if is_daily_quota(exc):
        return True
    status = status_code_of(exc)
    if status is not None:
        return status in UNUSABLE_STATUS
    return any(hint in type(exc).__name__ for hint in _UNUSABLE_NAME_HINTS)


# The provider checked the model's output and rejected it (Groq returns 400 with these
# codes): the model ignored a forced tool call, wrote JSON that fails the schema, or
# wrote prose where structured output was required. Sampling again usually works;
# the provider itself is healthy.
_BAD_GENERATION_CODES = ("tool_use_failed", "json_validate_failed", "output_parse_failed")


def is_bad_generation(exc: BaseException) -> bool:
    """One bad answer from a working model: worth retrying (and falling back on),
    but not a sign of an outage, so it must not count toward the circuit breaker."""
    return any(code in str(exc) for code in _BAD_GENERATION_CODES)


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ProviderUnavailable | TransientProviderError):
        return True
    if is_daily_quota(exc):
        return False  # a 429, but not one that clears in seconds
    if is_bad_generation(exc):
        return True
    if isinstance(exc, httpx.TimeoutException | httpx.TransportError | TimeoutError | ConnectionError):
        return True
    status = status_code_of(exc)
    if status is not None:
        return status in RETRYABLE_STATUS
    return any(hint in type(exc).__name__ for hint in _RETRYABLE_NAME_HINTS)
