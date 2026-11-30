"""End-to-end: the whole workflow through the web UI, against the real local mock API.

project with credentials -> upload the sample spec -> AI generation (fake
provider) -> review: approve / edit / reject -> run over real sockets against
scripts/mock_api.py -> inspect results -> AI failure analysis -> dashboard.

Along the way the project's credential must never appear in a rendered page,
a database column (other than the encrypted secret), a log record or an AI
prompt.
"""

import json
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import create_app
from scripts import mock_api
from tests.conftest import csrf
from tests.fakes import ScriptedProvider, ai_test, reply
from tests.test_analysis_prompts import valid_output
from tests.test_engine_integration import mock_server  # noqa: F401  (module-scoped fixture)

SECRET = "e2e-SECRET-bearer-7f3a9c41d2"
SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml"


def _generation_reply(prompt: str) -> dict:
    """What a well-behaved model might return for each endpoint in the batch."""
    start = prompt.index("<generation_request>") + len("<generation_request>")
    batch = json.loads(prompt[start : prompt.index("</generation_request>")])["endpoints_in_this_batch"]
    tests = []
    if "GET /pets/{petId}" in batch:
        tests += [
            ai_test(name="Get existing pet", expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value_json": "\"Rex\""}]),
            ai_test(name="Get missing pet", category="negative", path_params=[{"name": "petId", "value": "999"}],
                    expected_status_codes=[404], expected_conditions=[]),
            ai_test(name="Pet 2 is called Rex", category="edge_case", path_params=[{"name": "petId", "value": "2"}],
                    expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value_json": "\"Rex\""}]),
        ]
    if "POST /pets" in batch:
        tests += [
            ai_test(name="Create a pet", endpoint_path="/pets", http_method="POST", path_params=[], body_kind="json",
                    body_text='{"name": "Max"}', content_type="application/json", expected_status_codes=[201],
                    expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value_json": "\"Max\""}]),
            ai_test(name="Create without credentials", category="negative", endpoint_path="/pets", http_method="POST",
                    path_params=[], use_auth=False, body_kind="json", body_text='{"name": "Max"}',
                    content_type="application/json", expected_status_codes=[401], expected_conditions=[]),
        ]
    if "GET /pets" in batch:
        tests.append(ai_test(name="List pets", endpoint_path="/pets", path_params=[], expected_conditions=[]))
    return reply(*tests)


def _fake_ai(prompt: str) -> dict:
    if "<generation_request>" in prompt:
        return _generation_reply(prompt)
    return valid_output(summary="Pet 2 is named Tom, not Rex.", suggested_actions=["Check the fixture data for pet 2"])


@pytest.fixture
def e2e(settings, mock_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mock_api, "TOKEN", SECRET)  # the mock API accepts only this bearer token
    port = mock_server.rsplit(":", 1)[1]
    app = create_app(settings.model_copy(update={
        "allowed_target_hosts": f"127.0.0.1:{port}",
        "allow_private_network_targets": True,
        "request_timeout_seconds": 5.0,
    }))
    provider = ScriptedProvider(_fake_ai)
    app.state.ai_provider = provider
    with TestClient(app) as client:
        yield app, client, provider, mock_server


class Pages:
    """Fetches pages and keeps every body for the final leak scan."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.bodies: dict[str, str] = {}

    def get(self, url: str, status: int = 200) -> str:
        response = self.client.get(url)
        assert response.status_code == status, (url, response.status_code)
        self.bodies[url] = response.text
        return response.text

    def post(self, url: str, data: dict, files=None) -> str:
        response = self.client.post(url, data=data, files=files, follow_redirects=False)
        assert response.status_code == 303, (url, response.status_code, response.text[:2000])
        return response.headers["location"]


def _ids(html: str, pattern: str) -> list[int]:
    return [int(x) for x in re.findall(pattern, html)]


def test_full_workflow_with_no_credential_leaks(e2e, caplog) -> None:
    app, client, provider, base_url = e2e
    caplog.set_level(logging.DEBUG)
    pages = Pages(client)
    token = csrf(client)

    # 1. Project with a bearer credential.
    location = pages.post("/projects", {
        "csrf_token": token, "name": "Mock Pet Store", "description": "Local mock API", "base_url": base_url,
        "auth_type": "bearer", "bearer_token": SECRET,
    })
    project_id = int(location.rsplit("/", 1)[1])
    p = f"/projects/{project_id}"
    assert "stored (encrypted)" in pages.get(p)
    assert 'name="bearer_token"' in pages.get(f"{p}/edit")  # the form never echoes the value

    # 2. Upload the sample specification.
    location = pages.post(f"{p}/specifications", {"csrf_token": token},
                          files={"file": ("petstore.yaml", SAMPLE.read_bytes(), "application/yaml")})
    detail = pages.get(location)
    assert "Pet Store" in detail and "3.0" in detail
    explorer = pages.get(f"{p}/endpoints")
    for path in ("/pets", "/pets/{petId}", "/store/orders", "/health"):
        assert path in explorer

    # 3. Generate tests with the fake AI (runs as a background task).
    pages.get(f"{p}/test-cases/generate")
    location = pages.post(f"{p}/test-cases/generate", {
        "csrf_token": token, "endpoints": ["GET /pets/{petId}", "POST /pets", "GET /pets"],
        "categories": ["positive", "negative", "edge_case"], "per_endpoint": "5",
    })
    job_page = pages.get(location)
    assert "completed" in job_page and "Review 6 new test(s)" in job_page
    assert len(provider.calls) == 1  # 3 endpoints fit in one batch

    # 4. Review: approve everything, reject one test, edit another.
    listing = pages.get(f"{p}/test-cases")
    test_ids = sorted(set(_ids(listing, rf'href="{p}/test-cases/(\d+)"')))
    assert len(test_ids) == 6 and "6 pending review" in listing
    pages.post(f"{p}/test-cases/bulk-review", {"csrf_token": token, "action": "approve", "ids": test_ids})
    by_name = {}
    for test_id in test_ids:
        page = pages.get(f"{p}/test-cases/{test_id}")
        by_name[re.search(r'name="name" value="([^"]*)"', page).group(1)] = test_id
    pages.post(f"{p}/test-cases/{by_name['List pets']}/review", {"csrf_token": token, "action": "reject"})
    edit = {
        "csrf_token": token, "name": "Get missing pet (now expects 200)", "description": "", "category": "negative",
        "reason": "Edited during review", "use_auth": "on", "path_params": "petId=999", "query_params": "",
        "headers": "", "body_kind": "none", "body_text": "", "content_type": "", "expected_status_codes": "200",
        "expected_conditions": "",
    }
    pages.post(f"{p}/test-cases/{by_name['Get missing pet']}/edit", edit)
    assert "now expects 200" in pages.get(f"{p}/test-cases/{by_name['Get missing pet']}")
    listing = pages.get(f"{p}/test-cases")
    assert "5 approved" in listing and "1 rejected" in listing

    # 5. Run every approved test against the mock API (executes as a background task).
    new_run = pages.get(f"{p}/runs/new")
    approved = _ids(new_run, r'name="test_ids" value="(\d+)"')
    assert sorted(approved) == sorted(i for n, i in by_name.items() if n != "List pets")
    location = pages.post(f"{p}/runs", {"csrf_token": token, "test_ids": approved})
    run_page = pages.get(location)
    run_id = int(location.rsplit("/", 1)[1])
    stats = dict(re.findall(r'<div class="stat-label">(\w+)</div><div class="stat-value[^"]*">(\d+)</div>', run_page))
    assert stats == {"Tests": "5", "Passed": "3", "Failed": "2", "Errors": "0", "Skipped": "0"}
    assert "completed" in run_page

    # 6. Inspect results: the failures carry deterministic reasons; credentials are redacted.
    with app.state.session_factory() as db:
        results = {name: (rid, status) for rid, name, status in db.execute(
            text("SELECT id, test_name, status FROM test_results WHERE test_run_id = :r"), {"r": run_id})}
    assert results["Get existing pet"][1] == "PASSED"
    assert results["Create a pet"][1] == "PASSED"  # sent the decrypted bearer token
    assert results["Create without credentials"][1] == "PASSED"  # 401 as expected
    assert results["Pet 2 is called Rex"][1] == "FAILED"
    assert results["Get missing pet (now expects 200)"][1] == "FAILED"
    created = pages.get(f"{p}/runs/{run_id}/results/{results['Create a pet'][0]}")
    assert "Authorization" in created and "[REDACTED]" in created
    failed_url = f"{p}/runs/{run_id}/results/{results['Pet 2 is called Rex'][0]}"
    failed = pages.get(failed_url)
    assert "Tom" in failed and "Analyze with AI" in failed

    # 7. AI failure analysis with the fake provider; the outcome is untouched.
    pages.post(f"{failed_url}/analyze", {"csrf_token": token})
    analysed = pages.get(failed_url)
    assert "Pet 2 is named Tom, not Rex." in analysed and "Check the fixture data for pet 2" in analysed
    assert len(provider.calls) == 2 and "<test_result>" in provider.calls[1]["user"]
    run_page = pages.get(location)
    assert re.search(r'Failed</div><div class="stat-value[^"]*">2<', run_page)

    # 8. Dashboard and history numbers.
    dashboard = pages.get("/")
    stat = lambda label: re.search(rf'<div class="stat-label">{label}</div><div class="stat-value[^"]*">([^<]+)<', dashboard).group(1)  # noqa: E731
    assert (stat("Projects"), stat("Test cases"), stat("Test runs"), stat("AI analyses")) == ("1", "6", "1", "1")
    assert (stat("Passed"), stat("Failed"), stat("Errors"), stat("Skipped")) == ("3", "2", "0", "0")
    assert pages.get("/").count(f"{p}/runs/{run_id}") >= 1
    assert "60.0%" in dashboard
    history = pages.get(f"{p}/runs")
    assert "60.0%" in history and f"#{run_id}" in history
    for url in ("/projects", f"{p}/specifications", f"{p}/test-cases?status=approved", f"{p}/runs/{run_id}?status=FAILED"):
        pages.get(url)

    # 9. The credential never leaks.
    for url, body in pages.bodies.items():
        assert SECRET not in body, f"credential rendered on {url}"
    assert SECRET not in provider.all_prompts
    for record in caplog.records:
        assert SECRET not in record.getMessage() and SECRET not in str(record.exc_text or "")
    with app.state.engine.connect() as conn:
        tables = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars().all()
        assert "project_secrets" in tables
        for table in tables:
            for row in conn.execute(text(f'SELECT * FROM "{table}"')).mappings():
                for column, value in row.items():
                    if (table, column) == ("project_secrets", "ciphertext"):
                        assert isinstance(value, bytes) and SECRET.encode() not in value
                        continue
                    assert SECRET not in str(value), f"credential stored in {table}.{column}"
