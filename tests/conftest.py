"""Shared fixtures: each test gets a fresh SQLite database built by the Alembic migrations."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def run_migrations(database_url: str, revision: str = "head") -> None:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logger"] = False
    command.upgrade(config, revision)


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    url = f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    run_migrations(url)
    return url


@pytest.fixture
def settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=database_url,
        secret_key="test-secret-key",
        encryption_key=Fernet.generate_key().decode(),
        # Never pick up a real key from the environment: tests must not call the API.
        anthropic_api_key="",
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db(app: FastAPI) -> Iterator[Session]:
    session = app.state.session_factory()
    yield session
    session.close()


_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf(client: TestClient, page: str = "/projects/new") -> str:
    match = _CSRF_RE.search(client.get(page).text)
    assert match, "CSRF token not found in page"
    return match.group(1)


def create_project(client: TestClient, **fields: str):
    data = {"name": "Pet Store", "base_url": "https://api.example.com/v1", "auth_type": "none", **fields}
    data["csrf_token"] = csrf(client)
    return client.post("/projects", data=data, follow_redirects=False)


def project_id_from(response) -> int:
    match = re.fullmatch(r"/projects/(\d+)", response.headers["location"])
    assert match, response.headers.get("location")
    return int(match.group(1))
