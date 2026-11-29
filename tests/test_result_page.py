"""Result inspection: everything shown is redacted again, even if a stored row was not."""

import base64

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import TestResult
from app.services import secrets_service
from app.services.result_view import build_result_view
from tests.run_fixtures import make_project, seed_run

TOKEN = "tok_live_SECRET_9f8e7d6c"
PASSWORD = "hunter2-very-secret"


def leaky_result(run_id: int, status: str = "FAILED") -> TestResult:
    """A result as a buggy or older engine might have stored it: secrets in clear text."""
    return TestResult(
        test_run_id=run_id,
        status=status,
        test_name="Get pet",
        http_method="GET",
        endpoint_path="/pets/{petId}",
        request_details={
            "method": "GET",
            "url": f"https://api.example.com/v1/pets/1?api_key={TOKEN}&q=ok",
            "headers": [["Authorization", f"Bearer {TOKEN}"], ["X-Trace", f"t={TOKEN}"], ["Accept", "application/json"]],
            "body": {"text": "", "truncated": False, "size": 0},
            "auth_applied": True,
            "hops": [
                {"method": "GET", "url": "https://api.example.com/v1/pets/1", "status_code": 302,
                 "location": f"/v1/pets/one?token={TOKEN}"},
                {"method": "GET", "url": "https://api.example.com/v1/pets/one", "status_code": 200, "location": None},
            ],
        },
        response_details={
            "status_code": 200,
            "headers": [["Set-Cookie", f"session={TOKEN}"], ["Content-Type", "application/json"]],
            "body": {"text": f'{{"id": 1, "password": "{PASSWORD}", "echo": "{TOKEN}"}}', "truncated": False, "size": 77},
            "elapsed_ms": 12.5,
        },
        assertion_results=[
            {"name": "status_code", "passed": True, "expected": [200], "actual": 200, "message": "ok"},
            {"name": "json_path_equals $.echo", "passed": False, "expected": "Rex", "actual": TOKEN,
             "message": f"Expected Rex, got {TOKEN}"},
        ],
        error_message=f"Expected Rex, got {TOKEN}",
        duration=0.02,
    )


def test_result_page_never_shows_stored_secrets(client: TestClient, db: Session, settings) -> None:
    project, _ = make_project(db, settings, auth_type="bearer", secret=TOKEN)
    run = seed_run(db, project, [])
    result = leaky_result(run.id)
    db.add(result)
    db.commit()

    page = client.get(f"/projects/{project.id}/runs/{run.id}/results/{result.id}")
    assert page.status_code == 200
    assert TOKEN not in page.text
    assert PASSWORD not in page.text
    assert "[REDACTED]" in page.text
    # Inspection details are all present.
    assert "Redirect chain" in page.text and "302" in page.text
    assert "Raw request" in page.text and "Raw response" in page.text and "HTTP/1.1 200" in page.text
    assert "12.5 ms" in page.text and "77 bytes" in page.text
    assert "1 of 2 passed" in page.text
    assert 'data-copy="res-body"' in page.text and "js/copy.js" in page.text
    assert "X-Trace" in page.text and "Accept: application/json" in page.text


def test_view_scrubs_basic_credentials_and_derived_token(db: Session, settings) -> None:
    project, _ = make_project(db, settings, auth_type="basic", auth_settings={"username": "alice"}, secret=PASSWORD)
    derived = base64.b64encode(f"alice:{PASSWORD}".encode()).decode()
    run = seed_run(db, project, [])
    result = leaky_result(run.id)
    result.response_details["body"]["text"] = f"credentials {derived} and {PASSWORD}"
    db.add(result)
    db.commit()
    secrets = secrets_service.values_to_redact(project, settings.encryption_key.get_secret_value())
    assert derived in secrets
    rendered = repr(build_result_view(result, secrets))
    assert PASSWORD not in rendered and derived not in rendered


def test_view_without_decryptable_credentials_still_masks_patterns(db: Session, settings) -> None:
    project, _ = make_project(db, settings, auth_type="bearer", secret=TOKEN)
    assert secrets_service.values_to_redact(project, "") == []  # no key: nothing to decrypt
    run = seed_run(db, project, [])
    result = leaky_result(run.id)
    db.add(result)
    db.commit()
    view = build_result_view(result, [])
    assert view["request"]["headers"][0] == ["Authorization", "[REDACTED]"]
    assert "[REDACTED]" in view["request"]["url"] and TOKEN not in view["request"]["url"]
    assert PASSWORD not in view["response"]["body"]["text"]
    assert view["response"]["headers"][0] == ["Set-Cookie", "[REDACTED]"]


def test_error_result_without_response(client: TestClient, db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    run = seed_run(db, project, [])
    result = TestResult(test_run_id=run.id, status="ERROR", test_name="Timeout", error_message="The request timed out.",
                        request_details={"method": "GET", "url": "https://api.example.com/v1/pets/1", "headers": [],
                                         "body": {"text": "", "truncated": False, "size": 0}})
    db.add(result)
    db.commit()
    page = client.get(f"/projects/{project.id}/runs/{run.id}/results/{result.id}").text
    assert "No response was received" in page and "The request timed out." in page
