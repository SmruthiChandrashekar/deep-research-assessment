"""A tiny deterministic "web" for offline runs: search results and page text for
any query, all on example.org, clearly labelled as fake."""

from __future__ import annotations

import hashlib
import re

FAKE_HOST = "example.org"

_ANGLES = [
    (
        "overview",
        "An overview of {topic}. Researchers describe {topic} as an active field with several open questions.",
    ),
    (
        "evidence",
        "Evidence on {topic}. Field measurements of {topic} vary widely between studies and conditions.",
    ),
    (
        "debate",
        "Debates about {topic}. Critics of {topic} point to cost and reliability, while supporters cite recent gains.",
    ),
]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "topic"


def _topic(query: str) -> str:
    return " ".join(query.split())[:120].rstrip("?.!") or "the topic"


def search_results(query: str, k: int) -> list[dict[str, str]]:
    topic = _topic(query)
    digest = hashlib.sha1(topic.encode()).hexdigest()[:8]
    results = []
    for angle, sentence in _ANGLES[: max(1, min(k, len(_ANGLES)))]:
        results.append(
            {
                "url": f"https://{FAKE_HOST}/fake/{_slug(topic)}-{digest}/{angle}",
                "title": f"[fake] {angle.title()}: {topic}",
                "snippet": sentence.format(topic=topic),
            }
        )
    return results


def page_text(url: str) -> str | None:
    if f"//{FAKE_HOST}/fake/" not in url:
        return None
    parts = url.rstrip("/").split("/")
    angle = parts[-1]
    topic = parts[-2].rsplit("-", 1)[0].replace("-", " ")
    template = dict(_ANGLES).get(angle, _ANGLES[0][1])
    return (
        f"{template.format(topic=topic)} "
        f"This page is synthetic data produced by the offline fake provider for {topic}. "
        "It exists so the pipeline can run without network access or API keys. "
        "Nothing on this page should be treated as a real finding."
    )
