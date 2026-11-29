"""Error handling: friendly pages, no stack traces or internal details."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import create_app

INTERNAL = "sqlite3.OperationalError: secret internal detail at C:\app\db.py line 42"


def _app_with_crashing_route(settings) -> FastAPI:
    app = create_app(settings)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError(INTERNAL)

    return app


def test_unhandled_exception_shows_generic_500_page(settings, caplog) -> None:
    with TestClient(_app_with_crashing_route(settings), raise_server_exceptions=False) as client:
        response = client.get("/boom")
    assert response.status_code == 500
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert "Something went wrong" in body and "Back to dashboard" in body
    for leak in ("Traceback", "RuntimeError", "secret internal detail", "db.py", "sqlite3"):
        assert leak not in body
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    # The details are logged for the operator.
    assert any("Unhandled error on GET /boom" in r.getMessage() for r in caplog.records)


def test_404_and_405_and_400_are_friendly(client: TestClient) -> None:
    not_found = client.get("/projects/123456")
    assert not_found.status_code == 404 and "could not be found" in not_found.text
    not_allowed = client.put("/projects")
    assert not_allowed.status_code == 405 and "not allowed" in not_allowed.text
    bad = client.get("/projects/not-a-number")
    assert bad.status_code in (400, 404) and "Traceback" not in bad.text
    assert "detail" not in bad.text.lower() or "{\"detail\"" not in bad.text  # never FastAPI's JSON error body
