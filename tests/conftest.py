import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    """Tests never read a developer's .env and never reuse cached settings."""
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("JUDGE_PROVIDER", "fake")
    monkeypatch.setenv("SEARCH_PROVIDER", "fake")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
