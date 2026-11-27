"""Generation, review, edit and approve/reject pages (AI replaced by a scripted provider)."""

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import TestCase, TestGenerationJob
from app.services import specification_service
from app.services.test_generator import create_job
from tests.conftest import create_project, csrf, project_id_from
from tests.fakes import ScriptedProvider, ai_test, reply

SAMPLE = (Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml").read_bytes()
GET_PET = "GET /pets/{petId}"


def upload_sample(client: TestClient, project_id: int) -> None:
    token = csrf(client, f"/projects/{project_id}/specifications")
    response = client.post(
        f"/projects/{project_id}/specifications",
        files={"file": ("petstore.yaml", SAMPLE, "application/octet-stream")},
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303


@pytest.fixture
def project_id(client: TestClient) -> int:
    pid = project_id_from(create_project(client))
    upload_sample(client, pid)
    return pid


def generate(client: TestClient, project_id: int, endpoints=(GET_PET,), categories=("positive", "negative"), per_endpoint="5"):
    token = csrf(client)  # tokens are per session, so any form page will do
    data = {"csrf_token": token, "endpoints": list(endpoints), "categories": list(categories), "per_endpoint": per_endpoint}
    return client.post(f"/projects/{project_id}/test-cases/generate", data=data, follow_redirects=False)


def two_tests() -> dict:
    return reply(
        ai_test(),
        ai_test(name="Unknown pet returns 404", category="negative",
                path_params=[{"name": "petId", "value": "999999"}], expected_status_codes=[404], expected_conditions=[]),
        ai_test(name="Sneaky", headers=[{"name": "Authorization", "value": "Bearer x"}]),
    )


def test_ids(db: Session, project_id: int) -> list[int]:
    db.expire_all()
    return list(db.scalars(select(TestCase.id).where(TestCase.project_id == project_id).order_by(TestCase.id)))


test_ids.__test__ = False  # helper, not a test


# ------------------------------------------------------------------ generation


def test_generation_not_configured(client: TestClient, project_id: int, db: Session) -> None:
    page = client.get(f"/projects/{project_id}/test-cases/generate")
    assert page.status_code == 200
    assert "not configured" in page.text
    response = generate(client, project_id)
    assert response.status_code == 503
    assert db.scalar(select(TestGenerationJob)) is None


def test_generate_and_review_flow(app: FastAPI, client: TestClient, project_id: int, db: Session) -> None:
    provider = ScriptedProvider(two_tests())
    app.state.ai_provider = provider

    page = client.get(f"/projects/{project_id}/test-cases/generate")
    assert GET_PET.split(" ")[1] in page.text and "not configured" not in page.text

    response = generate(client, project_id)
    assert response.status_code == 303
    job_url = response.headers["location"]
    assert re.fullmatch(rf"/projects/{project_id}/generation-jobs/\d+", job_url)

    job_page = client.get(job_url)  # background task has run by now
    assert "completed" in job_page.text
    assert "Review 2 new test(s)" in job_page.text
    assert "not allowed" in job_page.text  # the rejected Authorization test and its reason
    assert 'http-equiv="refresh"' not in job_page.text

    listing = client.get(f"/projects/{project_id}/test-cases")
    assert "Get an existing pet" in listing.text and "Unknown pet returns 404" in listing.text
    assert "Sneaky" not in listing.text
    assert "2 pending review" in listing.text


def test_generation_requires_specification(app: FastAPI, client: TestClient) -> None:
    app.state.ai_provider = ScriptedProvider(two_tests())
    pid = project_id_from(create_project(client, name="No spec"))
    assert "Upload an OpenAPI specification first" in client.get(f"/projects/{pid}/test-cases/generate").text
    response = generate(client, pid)
    assert response.status_code == 400
    assert "Upload an OpenAPI specification" in response.text


def test_generation_request_validation(app: FastAPI, client: TestClient, project_id: int) -> None:
    app.state.ai_provider = ScriptedProvider(two_tests())
    response = generate(client, project_id, endpoints=(), categories=())
    assert response.status_code == 400
    assert "Select at least one endpoint" in response.text
    assert "Choose one or more categories" in response.text
    assert generate(client, project_id, per_endpoint="abc").status_code == 400


def test_generation_requires_csrf(app: FastAPI, client: TestClient, project_id: int, db: Session) -> None:
    app.state.ai_provider = ScriptedProvider(two_tests())
    response = client.post(f"/projects/{project_id}/test-cases/generate",
                           data={"endpoints": [GET_PET], "categories": ["positive"], "per_endpoint": "3"})
    assert response.status_code == 403
    assert db.scalar(select(TestGenerationJob)) is None


def test_job_page_refreshes_while_running(client: TestClient, project_id: int, db: Session, settings) -> None:
    project = db.get(__import__("app.models", fromlist=["Project"]).Project, project_id)
    job = create_job(db, project, specification_service.get_active_specification(db, project_id), [GET_PET],
                     ["positive"], 3, settings)
    page = client.get(f"/projects/{project_id}/generation-jobs/{job.id}")
    assert 'http-equiv="refresh"' in page.text
    assert "Generating" in page.text


def test_interrupted_jobs_failed_on_startup(settings, client: TestClient, project_id: int, db: Session) -> None:
    from app.models import Project

    job = create_job(db, db.get(Project, project_id), specification_service.get_active_specification(db, project_id),
                     [GET_PET], ["positive"], 3, settings)
    with TestClient(create_app(settings)):
        pass
    db.expire_all()
    assert db.get(TestGenerationJob, job.id).status == "failed"


# ------------------------------------------------------------------ list, filters and review


@pytest.fixture
def generated(app: FastAPI, client: TestClient, project_id: int) -> int:
    app.state.ai_provider = ScriptedProvider(two_tests())
    assert generate(client, project_id).status_code == 303
    return project_id


def test_filters(client: TestClient, generated: int, db: Session) -> None:
    base = f"/projects/{generated}/test-cases"
    assert "Unknown pet returns 404" not in client.get(f"{base}?category=positive").text
    assert "Get an existing pet" not in client.get(f"{base}?category=negative").text
    assert "No test cases match" in client.get(f"{base}?status=approved").text
    assert "Get an existing pet" in client.get(f"{base}?endpoint=GET+%2Fpets%2F%7BpetId%7D").text
    assert "No test cases match" in client.get(f"{base}?endpoint=GET+%2Fpets").text
    job_id = db.scalar(select(TestGenerationJob.id))
    assert "generation job #" in client.get(f"{base}?job={job_id}").text


def test_approve_reject_single(client: TestClient, generated: int, db: Session) -> None:
    test_id = test_ids(db, generated)[0]
    url = f"/projects/{generated}/test-cases/{test_id}"
    detail = client.get(url)
    assert detail.status_code == 200 and "petId = 1" in detail.text

    for action, status in (("approve", "approved"), ("reject", "rejected"), ("reset", "pending")):
        response = client.post(f"{url}/review", data={"action": action, "csrf_token": csrf(client, url)}, follow_redirects=False)
        assert response.status_code == 303
        db.expire_all()
        assert db.get(TestCase, test_id).review_status == status

    bad = client.post(f"{url}/review", data={"action": "execute", "csrf_token": csrf(client, url)})
    assert bad.status_code == 400


def test_bulk_review(client: TestClient, generated: int, db: Session) -> None:
    other = project_id_from(create_project(client, name="Other project"))
    foreign = TestCase(project_id=other, endpoint_path="/x", http_method="GET", name="Foreign", category="positive")
    db.add(foreign)
    db.commit()

    ids = test_ids(db, generated)
    list_url = f"/projects/{generated}/test-cases"
    response = client.post(
        f"{list_url}/bulk-review",
        data={"action": "approve", "ids": [str(i) for i in ids] + [str(foreign.id)], "csrf_token": csrf(client, list_url),
              "return_to": f"{list_url}?status=pending"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{list_url}?status=pending"
    db.expire_all()
    assert {db.get(TestCase, i).review_status for i in ids} == {"approved"}
    assert db.get(TestCase, foreign.id).review_status == "pending"  # other project untouched
    assert "2 approved" in client.get(list_url).text


def test_bulk_review_return_to_is_restricted(client: TestClient, generated: int) -> None:
    list_url = f"/projects/{generated}/test-cases"
    for target in ("https://evil.example/", "//evil.example", f"/projects/{generated}/test-cases\\..\\x", "/projects/999/test-cases"):
        response = client.post(f"{list_url}/bulk-review", data={"action": "reject", "csrf_token": csrf(client, list_url),
                               "return_to": target}, follow_redirects=False)
        assert response.headers["location"] == list_url


def test_test_case_in_other_project_is_404(client: TestClient, generated: int, db: Session) -> None:
    other = project_id_from(create_project(client, name="Other project"))
    test_id = test_ids(db, generated)[0]
    assert client.get(f"/projects/{other}/test-cases/{test_id}").status_code == 404
    response = client.post(f"/projects/{other}/test-cases/{test_id}/review",
                           data={"action": "approve", "csrf_token": csrf(client)})
    assert response.status_code == 404


# ------------------------------------------------------------------ editing


def edit_form(**overrides: str) -> dict[str, str]:
    data = {
        "name": "Edited name", "description": "Edited", "category": "positive", "reason": "Because",
        "use_auth": "on", "path_params": "petId=7", "query_params": "", "headers": "X-Request-Id: abc",
        "body_kind": "none", "body_text": "", "content_type": "", "expected_status_codes": "200",
        "expected_conditions": '[{"type": "json_path_type", "path": "$.name", "value": "string"}]',
    }
    data.update(overrides)
    return data


def post_edit(client: TestClient, project_id: int, test_id: int, **overrides: str):
    url = f"/projects/{project_id}/test-cases/{test_id}"
    return client.post(f"{url}/edit", data={**edit_form(**overrides), "csrf_token": csrf(client, url)}, follow_redirects=False)


def test_edit_saves_and_revalidates(client: TestClient, generated: int, db: Session) -> None:
    test_id = test_ids(db, generated)[0]
    before = db.get(TestCase, test_id).signature
    response = post_edit(client, generated, test_id)
    assert response.status_code == 303
    db.expire_all()
    test = db.get(TestCase, test_id)
    assert test.name == "Edited name"
    assert test.request_configuration["path_params"] == [{"name": "petId", "value": "7"}]
    assert test.request_configuration["headers"] == [{"name": "X-Request-Id", "value": "abc"}]
    assert test.expected_results["conditions"] == [{"type": "json_path_type", "path": "$.name", "value": "string"}]
    assert test.signature != before
    assert test.http_method == "GET" and test.endpoint_path == "/pets/{petId}"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"headers": "Authorization: Bearer hunter2"}, "not allowed"),
        ({"headers": "Cookie: session=1"}, "not allowed"),
        ({"query_params": "api_key=abc"}, "credential"),
        ({"path_params": ""}, "Missing value for path parameter"),
        ({"path_params": "petId=1\nextra=2"}, "Unknown path parameter"),
        ({"expected_status_codes": "ok"}, "is not a number"),
        ({"expected_status_codes": "999"}, "between 100 and 599"),
        ({"expected_conditions": "{not json"}, "must be a JSON list"),
        ({"expected_conditions": '[{"type": "shell", "path": "$"}]'}, "type"),
        ({"body_kind": "json", "body_text": "{bad"}, "Body is not valid JSON"),
        ({"body_kind": "json", "body_text": '{"a": 1}'}, "must not have a body"),
        ({"category": "chaos"}, "category"),
        ({"name": ""}, "name"),
        ({"headers": "no separator here"}, "expected name:value"),
    ],
)
def test_edit_rejects_invalid_input(client: TestClient, generated: int, db: Session, overrides, message) -> None:
    test_id = test_ids(db, generated)[0]
    response = post_edit(client, generated, test_id, **overrides)
    assert response.status_code == 400
    assert message in response.text, response.text[:2000]
    db.expire_all()
    assert db.get(TestCase, test_id).name == "Get an existing pet"  # unchanged


def test_edit_rejects_duplicate_of_another_test(client: TestClient, generated: int, db: Session) -> None:
    first, second = test_ids(db, generated)
    response = post_edit(client, generated, second, path_params="petId=1", expected_status_codes="200",
                         headers="", expected_conditions="[]")
    assert response.status_code == 400
    assert f"Another test (#{first})" in response.text


def test_edit_secret_not_echoed_unescaped(client: TestClient, generated: int, db: Session) -> None:
    test_id = test_ids(db, generated)[0]
    response = post_edit(client, generated, test_id, name="<script>alert(1)</script>", headers="Authorization: x")
    assert response.status_code == 400
    assert "<script>alert(1)</script>" not in response.text


def test_project_page_links_to_test_cases(client: TestClient, generated: int) -> None:
    page = client.get(f"/projects/{generated}")
    assert f"/projects/{generated}/test-cases/generate" in page.text
    assert "2 test case(s)" in page.text
