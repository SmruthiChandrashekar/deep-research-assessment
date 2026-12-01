"""Citation validation (output guardrail ``citation_validity``).

Every ``[n]`` marker in a report must point to a source this run actually
retrieved. Markers that do not are removed and counted, so a made-up citation can
never reach the stored report. The report's citation list is rebuilt from the
markers that remain, and the stats feed the evaluation (Phase 9).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Protocol

from app.domain.report import Citation, ResearchReport

MARKER = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
SUBSTANTIAL_WORDS = 25


class SourceLike(Protocol):
    @property
    def id(self) -> Any: ...
    @property
    def number(self) -> int: ...
    @property
    def url(self) -> str: ...
    @property
    def title(self) -> str: ...


def validate_citations(
    report: ResearchReport, sources: Sequence[SourceLike]
) -> tuple[ResearchReport, dict[str, int]]:
    known = {s.number: s for s in sources}
    counts = {"valid": 0, "invalid": 0}
    used: set[int] = set()

    def fix(match: re.Match[str]) -> str:
        numbers = [int(x) for x in re.split(r"\s*[,;]\s*", match.group(1))]
        keep = [n for n in numbers if n in known]
        counts["valid"] += len(keep)
        counts["invalid"] += len(numbers) - len(keep)
        used.update(keep)
        return "".join(f"[{n}]" for n in keep)

    def clean(text: str) -> str:
        return re.sub(r"[ \t]+([.,;:])", r"\1", MARKER.sub(fix, text)).strip()

    data = report.model_dump()
    data["executive_summary"] = clean(report.executive_summary)
    data["key_findings"] = [clean(x) for x in report.key_findings]
    uncited = 0
    for section in data["sections"]:
        section["content"] = clean(section["content"])
        for paragraph in section["content"].split("\n\n"):
            if len(paragraph.split()) >= SUBSTANTIAL_WORDS and not MARKER.search(paragraph):
                uncited += 1
    data["citations"] = [
        Citation(number=n, source_id=str(known[n].id), url=known[n].url, title=known[n].title or "")
        for n in sorted(used)
    ]
    stats = {
        "valid": counts["valid"],
        "invalid": counts["invalid"],
        "uncited_paragraphs": uncited,
        "distinct_sources_cited": len(used),
    }
    return ResearchReport.model_validate(data), stats
