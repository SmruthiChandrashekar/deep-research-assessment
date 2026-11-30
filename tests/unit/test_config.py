import pytest
from pydantic import ValidationError

from app.core.config import Settings


def make(**overrides):
    return Settings(_env_file=None, **overrides)


def test_fake_providers_need_no_keys():
    assert (
        make(llm_provider="fake", judge_provider="fake", search_provider="fake").missing_provider_keys() == []
    )


def test_missing_keys_are_reported_by_name():
    settings = make(llm_provider="groq", judge_provider="gemini", search_provider="tavily", groq_api_key="x")
    assert settings.missing_provider_keys() == ["GEMINI_API_KEY", "TAVILY_API_KEY"]


def test_blank_keys_count_as_missing():
    settings = make(llm_provider="groq", judge_provider="fake", search_provider="fake", groq_api_key="  ")
    assert settings.groq_api_key is None
    assert settings.missing_provider_keys() == ["GROQ_API_KEY"]


def test_duckduckgo_needs_no_key():
    settings = make(llm_provider="fake", judge_provider="fake", search_provider="duckduckgo")
    assert settings.missing_provider_keys() == []


def test_database_url_must_use_async_driver():
    with pytest.raises(ValidationError, match="asyncpg"):
        make(database_url="postgresql://u:p@localhost/db")


def test_secrets_are_hidden_in_repr():
    settings = make(groq_api_key="super-secret-value")
    assert "super-secret-value" not in repr(settings)
    assert settings.groq_api_key is not None
    assert settings.groq_api_key.get_secret_value() == "super-secret-value"


def test_auth_is_off_without_api_keys():
    assert make().auth_enabled is False
    assert make(api_keys=["k1"]).auth_enabled is True


def test_list_settings_parse_from_json_env(monkeypatch):
    monkeypatch.setenv("API_KEYS", '["k1", "k2"]')
    monkeypatch.setenv("MCP_SERVERS", '["fetch"]')
    settings = make()
    assert [k.get_secret_value() for k in settings.api_keys] == ["k1", "k2"]
    assert settings.mcp_servers == ["fetch"]
