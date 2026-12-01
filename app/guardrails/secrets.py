"""Secret redaction: credential-shaped strings never reach a report or a log line.

A web page or an MCP tool can contain an API key (pasted into a forum post, leaked
in a gist), and a model can copy it into a report. Exceptions from provider SDKs
can echo request headers. The patterns below match the key formats this project
handles plus common ones; matches become ``[REDACTED]``. Used by the output
guardrail ``secret_redaction`` and by the JSON log formatter.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),  # Groq
    re.compile(r"\bsk-(?:or-|proj-|ant-)?[A-Za-z0-9_\-]{20,}\b"),  # OpenAI, OpenRouter, Anthropic
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),  # Google / Gemini
    re.compile(r"\btvly-[A-Za-z0-9_\-]{16,}\b"),  # Tavily
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"),  # Slack
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}"),  # Authorization: Bearer …
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]+?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    ),
)


def redact_text(text: str) -> tuple[str, int]:
    """``text`` with every match replaced, and the number of replacements."""
    total = 0
    for pattern in SECRET_PATTERNS:
        text, n = pattern.subn(REDACTED, text)
        total += n
    return text, total


def redact(value: Any) -> tuple[Any, int]:
    """Redact every string inside ``value`` (dicts, lists and tuples are walked)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out, total = {}, 0
        for k, v in value.items():
            out[k], n = redact(v)
            total += n
        return out, total
    if isinstance(value, list | tuple):
        items, total = [], 0
        for v in value:
            item, n = redact(v)
            items.append(item)
            total += n
        return type(value)(items), total
    return value, 0
