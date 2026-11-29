"""Centralised application configuration, read from environment variables / .env."""

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "ApiForge"
    database_url: str = "sqlite:///./data/apiforge.db"

    secret_key: SecretStr = SecretStr("")
    encryption_key: SecretStr = SecretStr("")

    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model: str = "claude-opus-5-5"
    # How much the model reasons before answering: low, medium, high, xhigh or max.
    ai_effort: str = Field(default="high", pattern="^(low|medium|high|xhigh|max)$")
    ai_max_tokens: int = Field(default=16000, ge=1024, le=64000)
    ai_timeout_seconds: float = Field(default=180.0, gt=0, le=900)

    # Failure analysis: wall-clock limit per request, and how many analyses one result may have.
    analysis_timeout_seconds: float = Field(default=120.0, gt=0, le=900)
    analysis_max_per_result: int = Field(default=3, ge=1, le=20)

    # Test generation limits. Endpoints are sent to the AI in small batches so a
    # large specification never goes out in a single request.
    generation_endpoints_per_batch: int = Field(default=4, ge=1, le=20)
    generation_max_tests_per_endpoint: int = Field(default=8, ge=1, le=30)
    generation_max_endpoints_per_job: int = Field(default=60, ge=1, le=500)
    generation_max_tests_per_job: int = Field(default=300, ge=1, le=2000)

    request_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    max_response_size_bytes: int = Field(default=1024 * 1024, gt=0)
    max_upload_size_mb: int = Field(default=5, gt=0, le=50)
    worker_concurrency: int = Field(default=2, ge=1, le=16)
    max_redirects: int = Field(default=5, ge=0, le=10)
    run_max_tests: int = Field(default=500, ge=1, le=5000)

    # Comma-separated host patterns; use the `allowed_hosts` property for the parsed list.
    allowed_target_hosts: str = ""
    allow_private_network_targets: bool = False

    session_https_only: bool = False

    @field_validator("allowed_target_hosts")
    @classmethod
    def _valid_target_hosts(cls, value: str) -> str:
        from app.services.network_guard import AllowRule  # local import: keeps config import-light

        for entry in value.split(","):
            if entry.strip():
                try:
                    AllowRule.parse(entry)
                except ValueError as exc:
                    raise ValueError(f"ALLOWED_TARGET_HOSTS entry {entry.strip()!r} is invalid: {exc}") from exc
        return value

    @property
    def allowed_hosts(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_target_hosts.split(",") if h.strip()]

    @property
    def ai_configured(self) -> bool:
        return bool(self.anthropic_api_key.get_secret_value().strip())

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
