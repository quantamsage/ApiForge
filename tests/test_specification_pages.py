import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import APISpecification
from tests.conftest import create_project, csrf, project_id_from

SAMPLE = (Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml").read_bytes()


def upload(client: TestClient, project_id: int, filename: str, content: bytes, token: str | None = None):
    token = token if token is not None else csrf(client, f"/projects/{project_id}/specifications")
    return client.post(
        f"/projects/{project_id}/specifications",
        files={"file": (filename, content, "application/octet-stream")},
        data={"csrf_token": token},
        follow_redirects=False,
    )


def spec_id_from(response) -> int:
    match = re.search(r"/specifications/(\d+)$", response.headers["location"])
    assert match, response.headers.get("location")
    return int(match.group(1))


def _project(client: TestClient) -> int:
    return project_id_from(create_project(client))


def test_upload_page_and_empty_state(client: TestClient) -> None:
    project_id = _project(client)
    page = client.get(f"/projects/{project_id}/specifications")
    assert page.status_code == 200
    assert "No specification uploaded yet" in page.text
    assert 'enctype="multipart/form-data"' in page.text
    assert "Upload specification" in client.get(f"/projects/{project_id}").text


def test_upload_yaml_and_view_summary(client: TestClient, db: Session) -> None:
    project_id = _project(client)
    response = upload(client, project_id, "petstore.yaml", SAMPLE)
    assert response.status_code == 303
    spec_id = spec_id_from(response)

    page = client.get(f"/projects/{project_id}/specifications/{spec_id}")
    assert page.status_code == 200
    text = page.text
    assert "Sample Pet Store" in text and "OpenAPI 3.0.3" in text
    assert "Imported" in text and "6 endpoints" in text  # flash message
    assert "Circular references" in text  # warning flashed and listed
    assert "http://127.0.0.1:8900" in text
    assert "X-API-Key" in text and "bearer" in text
    assert "/store/orders" in text and "method-delete" in text

    project_page = client.get(f"/projects/{project_id}").text
    assert "Sample Pet Store" in project_page and "revision 1 of 1" in project_page

    spec = db.scalar(select(APISpecification))
    assert spec.project_id == project_id and spec.revision == 1


def test_upload_json_31(client: TestClient) -> None:
    project_id = _project(client)
    doc = {
        "openapi": "3.1.0",
        "info": {"title": "JSON API", "version": "9"},
        "paths": {"/things": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    spec_id = spec_id_from(upload(client, project_id, "api.json", json.dumps(doc).encode()))
    assert "JSON API" in client.get(f"/projects/{project_id}/specifications/{spec_id}").text


def test_revisions_listed_newest_first(client: TestClient) -> None:
    project_id = _project(client)
    first_id = spec_id_from(upload(client, project_id, "petstore.yaml", SAMPLE))
    v2 = SAMPLE.replace(b"version: 1.0.0", b"version: 2.0.0")
    upload(client, project_id, "petstore-v2.yaml", v2)
    page = client.get(f"/projects/{project_id}/specifications").text
    assert page.index("#2") < page.index("#1")
    assert page.count(">active<") == 1
    assert "superseded" in client.get(f"/projects/{project_id}/specifications/{first_id}").text


def test_invalid_upload_shows_errors(client: TestClient, db: Session) -> None:
    project_id = _project(client)
    bad = json.dumps({"openapi": "3.0.3", "info": {"version": "1"}, "paths": {}}).encode()
    response = upload(client, project_id, "bad.json", bad)
    assert response.status_code == 400
    assert "was not imported" in response.text and "info.title" in response.text
    assert db.scalar(select(APISpecification)) is None


def test_swagger_and_wrong_extension_rejected(client: TestClient) -> None:
    project_id = _project(client)
    swagger = upload(client, project_id, "old.json", b'{"swagger": "2.0", "info": {}, "paths": {}}')
    assert swagger.status_code == 400 and "OpenAPI 2.0" in swagger.text
    txt = upload(client, project_id, "notes.txt", b"openapi: 3.0.3")
    assert txt.status_code == 400 and ".json, .yaml or .yml" in txt.text


def test_upload_size_limit(app, client: TestClient) -> None:
    app.state.settings.max_upload_size_mb = 1
    project_id = _project(client)
    big = b"openapi: 3.0.3\n" + b"#" * (1024 * 1024 + 10)
    response = upload(client, project_id, "big.yaml", big)
    assert response.status_code == 400
    assert "1 MB limit" in response.text


def test_upload_requires_csrf(client: TestClient, db: Session) -> None:
    project_id = _project(client)
    response = upload(client, project_id, "petstore.yaml", SAMPLE, token="forged")
    assert response.status_code == 403
    assert db.scalar(select(APISpecification)) is None


def test_spec_from_other_project_is_404(client: TestClient) -> None:
    a = project_id_from(create_project(client, name="A"))
    b = project_id_from(create_project(client, name="B"))
    spec_id = spec_id_from(upload(client, a, "petstore.yaml", SAMPLE))
    assert client.get(f"/projects/{b}/specifications/{spec_id}").status_code == 404
    assert client.get("/projects/999/specifications").status_code == 404


def test_spec_content_is_escaped(client: TestClient) -> None:
    project_id = _project(client)
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "<script>alert('t')</script>", "version": "1", "description": "<img src=x onerror=alert(1)>"},
        "paths": {"/x": {"get": {"summary": "<b>bold</b>", "responses": {"200": {"description": "ok"}}}}},
    }
    spec_id = spec_id_from(upload(client, project_id, "xss.json", json.dumps(doc).encode()))
    html = client.get(f"/projects/{project_id}/specifications/{spec_id}").text
    assert "<script>alert('t')</script>" not in html
    assert "<img src=x" not in html and "<b>bold</b>" not in html
    assert "&lt;script&gt;" in html


def test_deleting_project_removes_specifications(client: TestClient, db: Session) -> None:
    project_id = _project(client)
    upload(client, project_id, "petstore.yaml", SAMPLE)
    client.post(f"/projects/{project_id}/delete", data={"csrf_token": csrf(client)})
    db.expire_all()
    assert db.scalar(select(APISpecification)) is None
