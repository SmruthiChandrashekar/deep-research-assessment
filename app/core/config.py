"""Typed settings, read from environment variables (and ``.env`` in development).

Every variable is documented in ``.env.example``. Secrets are ``SecretStr`` so they
never appear in logs or reprs.

Provider keys are checked where they are used: the worker calls
``missing_provider_keys()`` at startup and refuses to run without them, while the
API process (which never calls an LLM) starts with only a database URL.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProvider = Literal["groq", "openrouter", "gemini", "fake"]
SearchProvider = Literal["tavily", "duckduckgo", "fake"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ----------------------------------------------------------------- runtime
    environment: Literal["local", "ci", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # ----------------------------------------------------------------- database
    database_url: str = "postgresql+asyncpg://research:research@localhost:5433/research"
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0)

    # ----------------------------------------------------------------- observability
    otel_exporter_otlp_endpoint: str = "http://localhost:4317"
    jaeger_ui_url: str = "http://localhost:16686"
    trace_capture_content: bool = False

    # ----------------------------------------------------------------- API gateway layer
    api_keys: list[SecretStr] = Field(default_factory=list)  # empty = auth off
    rate_limit_per_minute: int = Field(default=30, ge=1)
    submit_rate_limit_per_minute: int = Field(default=5, ge=1)
    max_body_bytes: int = Field(default=16_384, ge=1_024)

    # ----------------------------------------------------------------- providers
    llm_provider: LLMProvider = "groq"
    judge_provider: LLMProvider = "gemini"
    search_provider: SearchProvider = "tavily"
    groq_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    tavily_api_key: SecretStr | None = None
    mcp_servers: list[str] = Field(default_factory=list)  # allowlisted MCP servers

    # ----------------------------------------------------------------- research defaults
    default_architecture: Literal["react", "plan_parallel", "critique"] = "plan_parallel"
    worker_concurrency: int = Field(default=4, ge=1, le=64)
    worker_poll_seconds: float = Field(default=1.5, gt=0)
    worker_heartbeat_seconds: float = Field(default=10.0, gt=0)
    job_stale_after_seconds: float = Field(default=60.0, gt=0)  # reaper requeues after this
    reaper_interval_seconds: float = Field(default=30.0, gt=0)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    cancel_poll_seconds: float = Field(default=2.0, gt=0)
    worker_fanout: int = Field(default=4, ge=1, le=16)
    critique_threshold: int = Field(default=8, ge=0, le=10)
    max_revisions: int = Field(default=3, ge=1, le=10)

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use the async driver: postgresql+asyncpg://...")
        return value

    @field_validator("groq_api_key", "openrouter_api_key", "gemini_api_key", "tavily_api_key", mode="before")
    @classmethod
    def _blank_key_is_unset(cls, value: object) -> object:
        # `GROQ_API_KEY=` (as in .env.example) must count as missing, not as an empty key.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def missing_provider_keys(self) -> list[str]:
        """Names of API keys required by the selected providers but not set."""
        keys: dict[str, SecretStr | None] = {
            "groq": self.groq_api_key,
            "openrouter": self.openrouter_api_key,
            "gemini": self.gemini_api_key,
            "tavily": self.tavily_api_key,
        }
        selected = {self.llm_provider, self.judge_provider, self.search_provider}
        return sorted(
            f"{provider.upper()}_API_KEY"
            for provider in selected
            if provider in keys and keys[provider] is None
        )

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_keys)


@lru_cache
def get_settings() -> Settings:
    return Settings()
