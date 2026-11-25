"""Centralised application configuration, read from environment variables / .env."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "ApiForge"
    database_url: str = "sqlite:///./data/apiforge.db"

    secret_key: SecretStr = SecretStr("")
    encryption_key: SecretStr = SecretStr("")

    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model: str = "claude-sonnet-5-5"

    request_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    max_response_size_bytes: int = Field(default=1024 * 1024, gt=0)
    max_upload_size_mb: int = Field(default=5, gt=0, le=50)
    worker_concurrency: int = Field(default=2, ge=1, le=16)

    # Comma-separated host patterns; use the `allowed_hosts` property for the parsed list.
    allowed_target_hosts: str = ""
    allow_private_network_targets: bool = False

    session_https_only: bool = False

    @property
    def allowed_hosts(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_target_hosts.split(",") if h.strip()]

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
