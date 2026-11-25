from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project, ProjectSecret
from tests.conftest import create_project, csrf, project_id_from


def _get_project(db: Session, project_id: int) -> Project | None:
    db.expire_all()
    return db.get(Project, project_id)


# ------------------------------------------------------------------ create


def test_create_project(client: TestClient, db: Session) -> None:
    response = create_project(client, description="Pets API", base_url="https://API.example.com/v1/")
    assert response.status_code == 303
    project_id = project_id_from(response)

    project = _get_project(db, project_id)
    assert project is not None
    assert project.name == "Pet Store"
    assert project.base_url == "https://api.example.com/v1"
    assert project.auth_type == "none"
    assert project.created_at is not None

    page = client.get(f"/projects/{project_id}")
    assert page.status_code == 200
    assert "Pet Store" in page.text and "Pets API" in page.text
    assert "created" in page.text  # flash message


def test_create_project_validation_errors(client: TestClient, db: Session) -> None:
    response = create_project(client, name="", base_url="ftp://nope")
    assert response.status_code == 400
    assert "http:// or https://" in response.text
    assert db.scalar(select(Project)) is None


def test_create_project_duplicate_name(client: TestClient) -> None:
    create_project(client)
    response = create_project(client, name="pet store")
    assert response.status_code == 400
    assert "already exists" in response.text


def test_form_values_are_preserved_after_error(client: TestClient) -> None:
    response = create_project(client, name="Keep me", base_url="not a url", description="My notes")
    assert 'value="Keep me"' in response.text
    assert "My notes" in response.text


# ------------------------------------------------------------------ list & detail


def test_list_projects(client: TestClient) -> None:
    assert "No projects yet" in client.get("/projects").text
    create_project(client, name="Alpha")
    create_project(client, name="Beta", base_url="https://beta.example.com")
    page = client.get("/projects")
    assert "Alpha" in page.text and "Beta" in page.text
    assert "https://beta.example.com" in page.text


def test_unknown_project_is_404(client: TestClient) -> None:
    assert client.get("/projects/999").status_code == 404
    assert client.get("/projects/999/edit").status_code == 404
    assert client.get("/projects/abc").status_code == 400


# ------------------------------------------------------------------ edit


def test_edit_project(client: TestClient, db: Session) -> None:
    project_id = project_id_from(create_project(client))
    edit_page = client.get(f"/projects/{project_id}/edit")
    assert 'value="Pet Store"' in edit_page.text

    response = client.post(
        f"/projects/{project_id}/edit",
        data={
            "name": "Pet Store v2",
            "description": "Updated",
            "base_url": "https://v2.example.com",
            "auth_type": "none",
            "csrf_token": csrf(client),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    project = _get_project(db, project_id)
    assert project.name == "Pet Store v2"
    assert project.base_url == "https://v2.example.com"
    assert project.updated_at >= project.created_at


def test_edit_rejects_name_of_other_project(client: TestClient) -> None:
    create_project(client, name="Alpha")
    beta_id = project_id_from(create_project(client, name="Beta"))
    response = client.post(
        f"/projects/{beta_id}/edit",
        data={"name": "ALPHA", "base_url": "https://x.example.com", "csrf_token": csrf(client)},
    )
    assert response.status_code == 400
    assert "already exists" in response.text


def test_edit_keeping_same_name_is_allowed(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    response = client.post(
        f"/projects/{project_id}/edit",
        data={"name": "Pet Store", "base_url": "https://other.example.com", "csrf_token": csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303


# ------------------------------------------------------------------ delete


def test_delete_project(client: TestClient, db: Session) -> None:
    project_id = project_id_from(create_project(client, auth_type="bearer", bearer_token="tok"))
    response = client.post(
        f"/projects/{project_id}/delete", data={"csrf_token": csrf(client)}, follow_redirects=False
    )
    assert response.status_code == 303
    assert _get_project(db, project_id) is None
    assert db.scalar(select(ProjectSecret)) is None  # credentials removed too
    assert client.get(f"/projects/{project_id}").status_code == 404


def test_delete_requires_post(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    assert client.get(f"/projects/{project_id}/delete").status_code == 405
    assert client.get(f"/projects/{project_id}").status_code == 200


# ------------------------------------------------------------------ CSRF


def test_post_without_csrf_token_is_rejected(client: TestClient, db: Session) -> None:
    response = client.post("/projects", data={"name": "X", "base_url": "https://x.example.com"})
    assert response.status_code == 403
    assert db.scalar(select(Project)) is None


def test_post_with_wrong_csrf_token_is_rejected(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    response = client.post(f"/projects/{project_id}/delete", data={"csrf_token": "forged"})
    assert response.status_code == 403
    assert client.get(f"/projects/{project_id}").status_code == 200


def test_csrf_token_from_another_session_is_rejected(app, client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    # A token is bound to the session that issued it; it cannot be replayed with another session's cookie.
    with TestClient(app) as other:
        foreign_token = csrf(other)
    response = client.post(f"/projects/{project_id}/delete", data={"csrf_token": foreign_token})
    assert response.status_code == 403
    assert client.get(f"/projects/{project_id}").status_code == 200
