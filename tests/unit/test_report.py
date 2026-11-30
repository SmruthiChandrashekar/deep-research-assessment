import pytest
from pydantic import ValidationError

from app.domain.report import Citation, ReportSection, ResearchReport


def make_report(**overrides):
    data = {
        "title": "Solid-state batteries",
        "executive_summary": "Promising but not yet at scale [1].",
        "sections": [
            ReportSection(heading="Energy density", content="Higher in lab cells [1]."),
            ReportSection(heading="Manufacturing", content="Dendrites and cost remain issues [2]."),
        ],
        "limitations": ["Few independent field tests."],
        "citations": [
            Citation(number=1, source_id="s1", url="https://example.org/a", title="Study A"),
            Citation(number=2, source_id="s2", url="https://example.org/b"),
        ],
    }
    data.update(overrides)
    return ResearchReport(**data)


def test_report_needs_at_least_two_sections():
    with pytest.raises(ValidationError):
        make_report(sections=[ReportSection(heading="Only", content="one")])


def test_markdown_rendering_includes_sections_and_sources():
    md = make_report().to_markdown()
    assert md.startswith("# Solid-state batteries")
    assert "## Manufacturing" in md
    assert "## Limitations" in md
    assert "[2] https://example.org/b" in md
