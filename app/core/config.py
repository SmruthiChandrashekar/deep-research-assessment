"""Typed settings, read from environment variables (and ``.env`` in development).

Every variable is documented in ``.env.example``. Secrets are ``SecretStr`` so they
never appear in logs or reprs.

Provider keys are checked where they are used: the worker calls
``missing_provider_keys()`` at startup and refuses to run without them, while the
API process (which never calls an LLM) starts with only a database URL.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal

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
    log_stream: Literal["stdout", "stderr"] = "stdout"  # the stdio MCP server needs stderr

    # ----------------------------------------------------------------- database
    database_url: str = "postgresql+asyncpg://research:research@localhost:5433/research"
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0)

    # ----------------------------------------------------------------- observability
    otel_enabled: bool = True  # export spans over OTLP; off in tests
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"  # OTLP over HTTP (Jaeger, Phoenix, ...)
    jaeger_ui_url: str = "http://localhost:16686"
    trace_capture_content: bool = False  # prompt and answer previews on spans
    worker_metrics_port: int = Field(default=9464, ge=0, le=65_535)  # 0 = no metrics server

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
    mcp_servers: list[str] = Field(default_factory=list)  # allowlisted MCP servers (outbound)
    # Inbound MCP server at /mcp: Host headers it accepts (DNS-rebinding protection).
    mcp_allowed_hosts: list[str] = Field(
        default_factory=lambda: ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]:*"]
    )
    # Optional custom server definitions, JSON: {"name": {"transport": "stdio", "command": ..., "args": [...]}}
    mcp_server_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # Models per provider and tier. Placeholders: check each provider's current model list.
    groq_strong_model: str = "openai/gpt-oss-120b"
    groq_fast_model: str = "openai/gpt-oss-20b"
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct"
    openrouter_judge_model: str = "mistralai/mistral-small-3.2-24b-instruct"
    gemini_model: str = "gemini-3.5-flash"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Client-side rate limits, kept under each free tier (requests per minute).
    groq_requests_per_minute: int = Field(default=30, ge=1)
    gemini_requests_per_minute: int = Field(default=15, ge=1)
    openrouter_requests_per_minute: int = Field(default=20, ge=1)
    # Client-side tokens-per-minute limits (0 = none). Groq's free tier allows about 8,000 TPM
    # for some models; staying under it avoids 429s.
    groq_tokens_per_minute: int = Field(default=7_500, ge=0)
    gemini_tokens_per_minute: int = Field(default=0, ge=0)
    openrouter_tokens_per_minute: int = Field(default=0, ge=0)
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    # Structured output on Groq: json_schema (native, reliable with gpt-oss), json_mode or function_calling.
    # Reasoning effort for Groq-hosted gpt-oss models (low keeps hidden reasoning tokens, and
    # so tokens-per-minute use, small).
    groq_reasoning_effort: Literal["low", "medium", "high"] = "low"
    groq_structured_method: Literal["json_schema", "json_mode", "function_calling"] = "json_schema"
    llm_max_attempts: int = Field(default=3, ge=1, le=6)  # tries per provider before falling back
    llm_retry_initial_seconds: float = Field(default=1.0, ge=0)  # first backoff; doubles with jitter
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_reset_seconds: float = Field(default=30.0, gt=0)
    # Optional USD prices per million tokens, e.g. {"<model id>": {"input": 0.10, "output": 0.40}} (illustrative).
    # Empty means cost is reported as 0 (free tiers).
    model_prices: dict[str, dict[str, float]] = Field(default_factory=dict)

    # Search and fetch
    search_results_per_query: int = Field(default=5, ge=1, le=20)
    search_cache_ttl_seconds: float = Field(default=3600.0, ge=0)
    fetch_timeout_seconds: float = Field(default=15.0, gt=0)
    fetch_max_bytes: int = Field(default=2_000_000, ge=10_000)
    notes_max_chars_per_source: int = Field(default=6_000, ge=1_000)

    # ----------------------------------------------------------------- research defaults
    default_architecture: Literal["react", "plan_parallel", "critique"] = "plan_parallel"
    worker_concurrency: int = Field(default=4, ge=1, le=64)
    worker_poll_seconds: float = Field(default=1.5, gt=0)
    worker_heartbeat_seconds: float = Field(default=10.0, gt=0)
    job_stale_after_seconds: float = Field(default=60.0, gt=0)  # reaper requeues after this
    reaper_interval_seconds: float = Field(default=30.0, gt=0)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    # Comparisons run their architectures one at a time: free tiers share one per-model
    # token budget, so parallel runs slow each other and their latencies stop being comparable.
    comparison_sequential: bool = True
    cancel_poll_seconds: float = Field(default=2.0, gt=0)
    worker_fanout: int = Field(default=4, ge=1, le=16)
    sources_per_question: int = Field(default=2, ge=1, le=10)  # sources each sub-question reads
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
