from fastapi.testclient import TestClient

from app.core.config import Settings
from tests.conftest import create_project, project_id_from


def test_dashboard_empty_state(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert "No projects yet" in page.text
    assert "Pass rate" in page.text


def test_dashboard_counts_projects(client: TestClient) -> None:
    create_project(client, name="One")
    create_project(client, name="Two")
    page = client.get("/")
    assert "No test runs yet" in page.text
    assert '<div class="stat-value">2</div>' in page.text


def test_static_files_served(client: TestClient) -> None:
    assert client.get("/static/css/style.css").status_code == 200


def test_navigation_present(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    for page in ("/", "/projects", "/projects/new", f"/projects/{project_id}", f"/projects/{project_id}/edit"):
        html = client.get(page).text
        assert 'href="/projects"' in html and 'href="/"' in html


def test_html_is_escaped(client: TestClient) -> None:
    project_id = project_id_from(create_project(client, name="<script>alert(1)</script>"))
    html = client.get(f"/projects/{project_id}").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_settings_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("REQUEST_TIMEOUT_SECONDS", "3.5")
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "API.example.com, *.staging.example.com ,")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    settings = Settings(_env_file=None)
    assert settings.request_timeout_seconds == 3.5
    assert settings.allowed_hosts == ["api.example.com", "*.staging.example.com"]
    assert "sk-test" not in repr(settings)
