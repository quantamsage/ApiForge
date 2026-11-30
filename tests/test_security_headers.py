"""Security headers and the Content-Security-Policy on every kind of response."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.http_headers import CONTENT_SECURITY_POLICY
from tests.conftest import create_project, project_id_from

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


def assert_secure_headers(response) -> None:
    h = response.headers
    assert h["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "no-referrer"


def test_csp_is_strict() -> None:
    directives = dict(d.strip().split(" ", 1) for d in CONTENT_SECURITY_POLICY.split(";"))
    assert directives["default-src"] == "'none'"
    assert directives["script-src"] == "'self'" and directives["style-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'" and directives["form-action"] == "'self'"
    assert "unsafe-inline" not in CONTENT_SECURITY_POLICY and "unsafe-eval" not in CONTENT_SECURITY_POLICY


@pytest.mark.parametrize("path", ["/", "/projects", "/projects/new", "/projects/999", "/static/css/style.css", "/static/js/app.js"])
def test_headers_on_pages_errors_and_static_files(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert_secure_headers(response)
    if response.headers["content-type"].startswith("text/html"):
        assert response.headers["cache-control"] == "no-store"


def test_headers_on_redirects_and_csrf_rejections(client: TestClient) -> None:
    created = create_project(client)
    assert created.status_code == 303
    assert_secure_headers(created)
    rejected = client.post(f"/projects/{project_id_from(created)}/delete", data={})
    assert rejected.status_code == 403
    assert_secure_headers(rejected)


# Patterns the CSP would block: inline <script> bodies, on* handlers, style attributes,
# <style> blocks and javascript: URLs.
_INLINE = [
    re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.I),
    re.compile(r"\son[a-z]+\s*=", re.I),
    re.compile(r"\sstyle\s*=", re.I),
    re.compile(r"<style", re.I),
    re.compile(r"javascript:", re.I),
]


@pytest.mark.parametrize("template", sorted(p.relative_to(TEMPLATES).as_posix() for p in TEMPLATES.rglob("*.html")))
def test_templates_have_no_inline_script_or_style(template: str) -> None:
    source = (TEMPLATES / template).read_text(encoding="utf-8")
    for pattern in _INLINE:
        assert not pattern.search(source), f"{template}: {pattern.pattern} is blocked by the CSP"


def test_scripts_are_served_from_self(client: TestClient) -> None:
    html = client.get("/projects/new").text
    sources = re.findall(r'<script src="([^"]+)"', html)
    assert sources and all(s.startswith("http://testserver/static/") or s.startswith("/static/") for s in sources)
    assert client.get("/static/js/app.js").status_code == 200


def test_oversized_request_bodies_are_refused_before_parsing(client: TestClient, settings) -> None:
    from tests.conftest import csrf

    token = csrf(client)
    project_id = project_id_from(create_project(client))
    too_big = b"x" * (settings.max_upload_size_bytes + 300 * 1024)
    response = client.post(
        f"/projects/{project_id}/specifications",
        data={"csrf_token": token},
        files={"file": ("huge.yaml", too_big)},
    )
    assert response.status_code == 413 and "larger than this application accepts" in response.text
    assert_secure_headers(response)
    # Slightly over the limit: the upload page itself explains the problem.
    response = client.post(
        f"/projects/{project_id}/specifications",
        data={"csrf_token": token},
        files={"file": ("big.yaml", b"x" * (settings.max_upload_size_bytes + 10))},
    )
    assert response.status_code == 400 and "MB limit" in response.text


def test_chunked_bodies_without_length_are_refused(client: TestClient) -> None:
    def chunks():
        yield b"csrf_token=x"

    response = client.post("/projects", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 411
