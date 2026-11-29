"""Run pages through the HTTP interface, with the network replaced by a mock transport."""

import re
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import TestRun
from tests.conftest import csrf
from tests.engine_helpers import PUBLIC, TOKEN, ScriptedResolver, json_response
from tests.run_fixtures import add_test, engine_settings, make_project


def echo_api(request: httpx.Request) -> httpx.Response:
    pet_id = request.url.path.rsplit("/", 1)[-1]
    status = 404 if pet_id == "404" else 200
    return json_response(
        {"id": 1, "name": "Rex", "seen_auth": request.headers.get("authorization", "")},
        status,
        headers={"Set-Cookie": f"session={TOKEN}"},
    )


@pytest.fixture
def engine_app(settings) -> FastAPI:
    app = create_app(engine_settings(settings))
    app.state.dns_resolver = ScriptedResolver({"api.example.com": [[PUBLIC]]})
    app.state.http_transport = httpx.MockTransport(echo_api)
    return app


@pytest.fixture
def web(engine_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(engine_app) as client:
        yield client


@pytest.fixture
def edb(engine_app: FastAPI) -> Iterator[Session]:
    with engine_app.state.session_factory() as session:
        yield session


@pytest.fixture
def project(edb: Session, engine_app: FastAPI):
    project, spec = make_project(edb, engine_app.state.settings, auth_type="bearer", secret=TOKEN)
    add_test(edb, project, spec)
    add_test(edb, project, spec, name="Missing pet", path_params=[{"name": "petId", "value": "404"}])
    add_test(edb, project, spec, approve=False, name="Not approved", path_params=[{"name": "petId", "value": "7"}])
    return project


def start(web: TestClient, project_id: int, ids: list[int] | None = None):
    page = web.get(f"/projects/{project_id}/runs/new").text
    if ids is None:
        ids = [int(i) for i in re.findall(r'name="test_ids" value="(\d+)"', page)]
    return web.post(
        f"/projects/{project_id}/runs", data={"csrf_token": csrf(web, f"/projects/{project_id}/runs/new"), "test_ids": ids},
        follow_redirects=False,
    )


def test_new_run_page_lists_only_approved_tests(web: TestClient, project) -> None:
    page = web.get(f"/projects/{project.id}/runs/new")
    assert page.status_code == 200
    assert "Get pet 1" in page.text and "Missing pet" in page.text
    assert "Not approved" not in page.text
    assert "api.example.com" in page.text and "disabled>" not in page.text


def test_full_run_through_pages(web: TestClient, project) -> None:
    response = start(web, project.id)
    assert response.status_code == 303
    run_url = response.headers["location"]
    assert re.fullmatch(rf"/projects/{project.id}/runs/\d+", run_url)

    page = web.get(run_url)  # the background task already ran (TestClient runs it inline)
    assert page.status_code == 200
    assert "completed" in page.text and 'http-equiv="refresh"' not in page.text
    assert "Missing pet" in page.text and "Expected status 200, got 404" in page.text

    result_links = re.findall(rf'href="({run_url}/results/\d+)"', page.text)
    assert result_links
    for link in set(result_links):
        detail = web.get(link)
        assert detail.status_code == 200
        assert TOKEN not in detail.text
        assert "[REDACTED]" in detail.text

    for url in (run_url, f"/projects/{project.id}", f"/projects/{project.id}/runs", "/"):
        assert TOKEN not in web.get(url).text

    history = web.get(f"/projects/{project.id}/runs")
    assert run_url in history.text


def test_filter_results(web: TestClient, project) -> None:
    run_url = start(web, project.id).headers["location"]
    failed_only = web.get(run_url + "?status=FAILED").text
    assert "Missing pet" in failed_only and "Get pet 1" not in failed_only


def test_start_requires_csrf(web: TestClient, project, edb: Session) -> None:
    response = web.post(f"/projects/{project.id}/runs", data={"test_ids": [1]})
    assert response.status_code == 403
    assert edb.query(TestRun).count() == 0


def test_start_rejects_unapproved_test(web: TestClient, project, edb: Session) -> None:
    response = start(web, project.id, ids=[3])
    assert response.status_code == 400 and "Only approved tests" in response.text
    assert edb.query(TestRun).count() == 0


def test_empty_allowlist_disables_runs(settings) -> None:
    app = create_app(engine_settings(settings, allowed_target_hosts=""))
    with TestClient(app) as web, app.state.session_factory() as db:
        project, spec = make_project(db, app.state.settings)
        add_test(db, project, spec)
        page = web.get(f"/projects/{project.id}/runs/new")
        assert "ALLOWED_TARGET_HOSTS is empty" in page.text and "disabled>" in page.text
        response = start(web, project.id)
        assert response.status_code == 400 and "ALLOWED_TARGET_HOSTS is empty" in response.text


def test_running_page_auto_refreshes(web: TestClient, project, edb: Session) -> None:
    run = TestRun(project_id=project.id, status="running", total_tests=4, passed_tests=1, test_case_ids=[1])
    edb.add(run)
    edb.commit()
    page = web.get(f"/projects/{project.id}/runs/{run.id}").text
    assert 'http-equiv="refresh"' in page and "1 of 4" in page


def test_cross_project_access_is_404(web: TestClient, project, edb: Session, engine_app: FastAPI) -> None:
    run_url = start(web, project.id).headers["location"]
    run_id = int(run_url.rsplit("/", 1)[-1])
    other, _ = make_project(edb, engine_app.state.settings, name="Other")
    assert web.get(f"/projects/{other.id}/runs/{run_id}").status_code == 404
    result_link = re.search(rf'href="({run_url}/results/(\d+))"', web.get(run_url).text)
    result_id = result_link.group(2)
    assert web.get(f"/projects/{other.id}/runs/{run_id}/results/{result_id}").status_code == 404
    assert web.get(f"{run_url}/results/999999").status_code == 404


def test_output_is_escaped(web: TestClient, edb: Session, engine_app: FastAPI) -> None:
    project, spec = make_project(edb, engine_app.state.settings, name="Escapes")
    add_test(edb, project, spec, name="<script>alert(1)</script>")
    run_url = start(web, project.id).headers["location"]
    page = web.get(run_url).text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_project_page_links_to_runs(web: TestClient, project) -> None:
    page = web.get(f"/projects/{project.id}").text
    assert f"/projects/{project.id}/runs/new" in page
