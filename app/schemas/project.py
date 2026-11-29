"""Validation schemas for project forms and read models."""

import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

AuthType = Literal["none", "bearer", "api_key", "basic"]
ApiKeyLocation = Literal["header", "query"]

# RFC 7230 "token" characters, valid for HTTP header names and safe as query keys.
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}$")
MAX_URL_LENGTH = 2048


def normalize_base_url(value: str) -> str:
    """Validate an API base URL and return it in canonical form (no trailing slash)."""
    value = value.strip()
    if not value:
        raise ValueError("Base URL is required.")
    if len(value) > MAX_URL_LENGTH:
        raise ValueError(f"Base URL must be at most {MAX_URL_LENGTH} characters.")
    if any(ch.isspace() for ch in value):
        raise ValueError("Base URL must not contain whitespace.")

    parts = urlsplit(value)
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Base URL must start with http:// or https://.")
    if not parts.hostname:
        raise ValueError("Base URL must include a host name.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Do not put credentials in the base URL; use the authentication settings instead.")
    if parts.query or parts.fragment:
        raise ValueError("Base URL must not contain a query string or fragment.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Base URL has an invalid port.") from exc

    host = parts.hostname.lower()
    netloc = f"[{host}]" if ":" in host else host  # re-bracket IPv6 literals
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))


class ProjectForm(BaseModel):
    """Data submitted by the create/edit project form."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    base_url: str

    auth_type: AuthType = "none"
    api_key_name: str = ""
    api_key_location: ApiKeyLocation = "header"
    username: str = Field(default="", max_length=200)

    # Secret inputs. Empty means "keep the currently stored value" when editing.
    bearer_token: SecretStr = SecretStr("")
    api_key_value: SecretStr = SecretStr("")
    password: SecretStr = SecretStr("")

    @field_validator("base_url")
    @classmethod
    def _valid_base_url(cls, value: str) -> str:
        return normalize_base_url(value)

    @model_validator(mode="after")
    def _valid_auth_settings(self) -> "ProjectForm":
        if self.auth_type == "api_key" and not _HEADER_NAME_RE.fullmatch(self.api_key_name):
            raise ValueError("API key name is required and may only contain letters, digits and - _ . characters.")
        if self.auth_type == "basic":
            if not self.username:
                raise ValueError("Username is required for basic authentication.")
            if ":" in self.username:
                raise ValueError("Username must not contain ':'.")
        for secret in (self.bearer_token, self.api_key_value, self.password):
            if len(secret.get_secret_value()) > 4096:
                raise ValueError("Credential values must be at most 4096 characters.")
        return self

    def auth_settings(self) -> dict[str, str]:
        """Non-secret authentication settings stored alongside the project."""
        if self.auth_type == "api_key":
            return {"name": self.api_key_name, "location": self.api_key_location}
        if self.auth_type == "basic":
            return {"username": self.username}
        return {}

    def secret_payload(self) -> dict[str, str] | None:
        """New secret values submitted with this form, or None if none were entered."""
        value = {
            "bearer": self.bearer_token,
            "api_key": self.api_key_value,
            "basic": self.password,
        }.get(self.auth_type)
        if value is None or not value.get_secret_value():
            return None
        return {"value": value.get_secret_value()}


def _pass_rate(passed: int, failed: int, error: int) -> float | None:
    """Share of executed tests that passed (skipped tests excluded)."""
    executed = passed + failed + error
    return round(100 * passed / executed, 1) if executed else None


class RecentRun(BaseModel):
    id: int
    project_id: int
    project_name: str
    status: str
    total_tests: int
    passed_tests: int
    failed_tests: int
    error_tests: int
    skipped_tests: int = 0
    started_at: datetime
    completed_at: datetime | None = None
    duration: float | None

    @property
    def outcome(self) -> str:
        from app.models.test_run import run_outcome

        return run_outcome(self.status, self.passed_tests, self.failed_tests, self.error_tests)

    @property
    def pass_rate(self) -> float | None:
        return _pass_rate(self.passed_tests, self.failed_tests, self.error_tests)


class DashboardStats(BaseModel):
    total_projects: int
    total_test_cases: int
    approved_test_cases: int = 0
    total_test_runs: int
    active_runs: int = 0
    total_results: int = 0
    passed_tests: int
    failed_tests: int
    error_tests: int
    skipped_tests: int = 0
    total_analyses: int = 0
    recent_runs: list[RecentRun]

    @property
    def pass_rate(self) -> float | None:
        """Share of executed tests that passed (skipped tests excluded)."""
        return _pass_rate(self.passed_tests, self.failed_tests, self.error_tests)


class ProjectCounts(BaseModel):
    specifications: int = 0
    test_cases: int = 0
    test_runs: int = 0
