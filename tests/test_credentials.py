"""Credentials must be encrypted at rest and never rendered back to the browser."""

import logging

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import EncryptionNotConfiguredError, SecretBox, SecretDecryptionError
from app.main import create_app
from app.models import Project, ProjectSecret
from app.services import secrets_service
from tests.conftest import create_project, csrf, project_id_from

TOKEN = "tok_live_9f8e7d6c5b4a"


def _box(settings: Settings) -> SecretBox:
    return SecretBox(settings.encryption_key.get_secret_value())


def _project(db: Session, project_id: int) -> Project:
    db.expire_all()
    project = db.get(Project, project_id)
    assert project is not None
    return project


def test_secret_box_round_trip_and_wrong_key() -> None:
    box = SecretBox(Fernet.generate_key().decode())
    token = box.encrypt({"value": TOKEN})
    assert TOKEN.encode() not in token
    assert box.decrypt(token) == {"value": TOKEN}
    with pytest.raises(SecretDecryptionError):
        SecretBox(Fernet.generate_key().decode()).decrypt(token)


@pytest.mark.parametrize("key", ["", "not-a-valid-key"])
def test_secret_box_requires_valid_key(key: str) -> None:
    with pytest.raises(EncryptionNotConfiguredError):
        SecretBox(key)


def test_bearer_token_is_encrypted_at_rest(client: TestClient, db: Session, settings: Settings) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    project = _project(db, project_id)

    assert project.auth_type == "bearer"
    assert TOKEN not in str(project.auth_settings)
    raw = db.execute(text("SELECT ciphertext FROM project_secrets")).scalar_one()
    assert TOKEN.encode() not in raw
    assert secrets_service.load_credentials(_box(settings), project) == {"value": TOKEN}

    # No plaintext anywhere in the database file's tables.
    for table in ("projects", "project_secrets"):
        for row in db.execute(text(f"SELECT * FROM {table}")):
            assert TOKEN not in str(row)


def test_api_key_and_basic_settings(client: TestClient, db: Session, settings: Settings) -> None:
    api_id = project_id_from(
        create_project(
            client, name="Keyed", auth_type="api_key", api_key_name="X-API-Key", api_key_location="header",
            api_key_value="key-123",
        )
    )
    basic_id = project_id_from(
        create_project(client, name="Basic", auth_type="basic", username="alice", password="pa55word")
    )
    api, basic = _project(db, api_id), _project(db, basic_id)
    assert api.auth_settings == {"name": "X-API-Key", "location": "header"}
    assert basic.auth_settings == {"username": "alice"}
    assert secrets_service.load_credentials(_box(settings), basic) == {"value": "pa55word"}


def test_credentials_never_rendered(client: TestClient) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    for page in (f"/projects/{project_id}", f"/projects/{project_id}/edit", "/projects", "/"):
        assert TOKEN not in client.get(page).text
    assert "stored (encrypted)" in client.get(f"/projects/{project_id}").text


def test_secret_not_echoed_after_validation_error(client: TestClient) -> None:
    response = create_project(client, base_url="not-a-url", auth_type="bearer", bearer_token=TOKEN)
    assert response.status_code == 400
    assert TOKEN not in response.text


def test_secret_required_when_enabling_auth(client: TestClient) -> None:
    response = create_project(client, auth_type="bearer", bearer_token="")
    assert response.status_code == 400
    assert "Bearer token is required" in response.text


def _edit(client: TestClient, project_id: int, **fields: str):
    data = {"name": "Pet Store", "base_url": "https://api.example.com/v1", "csrf_token": csrf(client), **fields}
    return client.post(f"/projects/{project_id}/edit", data=data, follow_redirects=False)


def test_edit_keeps_secret_when_left_blank(client: TestClient, db: Session, settings: Settings) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    assert _edit(client, project_id, auth_type="bearer", bearer_token="", description="new").status_code == 303
    assert secrets_service.load_credentials(_box(settings), _project(db, project_id)) == {"value": TOKEN}


def test_edit_replaces_secret(client: TestClient, db: Session, settings: Settings) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    _edit(client, project_id, auth_type="bearer", bearer_token="new-token")
    assert secrets_service.load_credentials(_box(settings), _project(db, project_id)) == {"value": "new-token"}
    assert db.scalar(select(ProjectSecret).where(ProjectSecret.project_id == project_id)) is not None


def test_changing_auth_type_requires_new_secret(client: TestClient, db: Session, settings: Settings) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    response = _edit(client, project_id, auth_type="basic", username="bob", password="")
    assert response.status_code == 400
    assert "Password is required" in response.text
    # Nothing changed
    project = _project(db, project_id)
    assert project.auth_type == "bearer"
    assert secrets_service.load_credentials(_box(settings), project) == {"value": TOKEN}


def test_switching_to_no_auth_deletes_secret(client: TestClient, db: Session) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    assert _edit(client, project_id, auth_type="none").status_code == 303
    project = _project(db, project_id)
    assert project.auth_type == "none" and project.auth_settings == {}
    assert db.scalar(select(ProjectSecret)) is None


def test_missing_encryption_key_blocks_saving_credentials(database_url: str) -> None:
    settings = Settings(_env_file=None, database_url=database_url, secret_key="s", encryption_key="")
    with TestClient(create_app(settings)) as client:
        # Projects without credentials still work...
        assert create_project(client, name="Open API").status_code == 303
        # ...but credentials are refused rather than stored unencrypted.
        response = create_project(client, name="Secured", auth_type="bearer", bearer_token=TOKEN)
        assert response.status_code == 400
        assert "ENCRYPTION_KEY is not set" in response.text


def test_credentials_not_logged(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    _edit(client, project_id, auth_type="bearer", bearer_token=TOKEN + "x")
    assert TOKEN not in caplog.text


def test_secret_repr_hides_ciphertext(db: Session, client: TestClient) -> None:
    project_id_from(create_project(client, auth_type="bearer", bearer_token=TOKEN))
    secret = db.scalar(select(ProjectSecret))
    assert "ciphertext" not in repr(secret)
