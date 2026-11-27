"""AI test generation pipeline with a scripted provider: batching, validation, duplicates, limits."""

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import SecretBox
from app.models import Project, TestCase, TestGenerationJob
from app.services import secrets_service, specification_service
from app.services.ai_service import AIProviderError, AIResponseError
from app.services.test_generator import (
    GenerationRequestError,
    create_job,
    make_batches,
    mark_interrupted_jobs,
    run_generation_job,
)
from app.services.test_prompts import SYSTEM_PROMPT
from tests.fakes import ScriptedProvider, ai_test, reply, reply_per_endpoint

SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml"
GET_PET = "GET /pets/{petId}"
ALL_CATEGORIES = ["positive", "negative", "edge_case"]


@pytest.fixture
def project(db: Session) -> Project:
    project = Project(name="Pets", base_url="https://internal.example.com/v1", auth_type="none", auth_settings={})
    db.add(project)
    db.commit()
    specification_service.import_specification(db, project, "petstore.yaml", SAMPLE.read_bytes(), 5 * 1024 * 1024)
    return project


def spec_of(db: Session, project: Project):
    return specification_service.get_active_specification(db, project.id)


def run(db: Session, app, settings: Settings, project: Project, provider: ScriptedProvider,
        endpoints: list[str] | None = None, categories: list[str] | None = None, per_endpoint: int = 5) -> TestGenerationJob:
    job = create_job(db, project, spec_of(db, project), endpoints or [GET_PET], categories or ALL_CATEGORIES,
                     per_endpoint, settings)
    run_generation_job(app.state.session_factory, provider, job.id, settings)
    db.expire_all()
    return db.get(TestGenerationJob, job.id)


def stored(db: Session, project: Project) -> list[TestCase]:
    return list(db.scalars(select(TestCase).where(TestCase.project_id == project.id).order_by(TestCase.id)))


def rejections(job: TestGenerationJob) -> list[str]:
    return [r["reason"] for entry in job.report for r in entry["rejected"]]


# ------------------------------------------------------------------ happy path


def test_valid_tests_are_stored_pending(db, app, settings, project) -> None:
    provider = ScriptedProvider(reply(
        ai_test(),
        ai_test(name="Unknown pet", category="negative", path_params=[{"name": "petId", "value": "999999"}],
                expected_status_codes=[404], expected_conditions=[]),
    ))
    job = run(db, app, settings, project, provider)

    assert job.status == "completed"
    assert (job.tests_created, job.tests_rejected, job.tests_duplicate) == (2, 0, 0)
    tests = stored(db, project)
    assert [t.name for t in tests] == ["Get an existing pet", "Unknown pet"]
    first = tests[0]
    assert first.generation_source == "ai" and first.review_status == "pending"
    assert first.signature and first.generation_job_id == job.id
    assert first.specification_id == spec_of(db, project).id
    assert first.request_configuration["path_params"] == [{"name": "petId", "value": "1"}]
    assert first.expected_results == {
        "status_codes": [200],
        "conditions": [{"type": "json_path_exists", "path": "$.id", "value": None}],
    }
    assert first.generation_reason == "Covers the main read path"


def test_structured_output_schema_and_system_prompt_sent(db, app, settings, project) -> None:
    provider = ScriptedProvider(reply())
    run(db, app, settings, project, provider)
    call = provider.calls[0]
    assert call["system"] == SYSTEM_PROMPT
    assert call["schema"]["required"] == ["tests", "notes"]


# ------------------------------------------------------------------ batching


def test_endpoints_are_sent_in_batches(db, app, settings, project) -> None:
    settings.generation_endpoints_per_batch = 2
    all_endpoints = [f"{e['method']} {e['path']}" for e in spec_of(db, project).parsed_content["endpoints"]]
    provider = ScriptedProvider(reply_per_endpoint)
    job = run(db, app, settings, project, provider, endpoints=all_endpoints, categories=["positive"])

    assert len(all_endpoints) == 6
    assert len(provider.calls) == 3 and job.batches_total == 3 and job.batches_done == 3
    for call, expected in zip(provider.calls, make_batches(all_endpoints, 2)):
        assert '"endpoints_in_this_batch"' in call["user"]
        for key in all_endpoints:
            method, path = key.split(" ", 1)
            sent = f'"{key}"' in call["user"]
            assert sent == (key in expected)
    assert job.tests_created == 6


def test_make_batches() -> None:
    assert make_batches([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert make_batches([], 3) == []


def test_failed_batch_does_not_stop_others(db, app, settings, project) -> None:
    settings.generation_endpoints_per_batch = 1
    provider = ScriptedProvider(AIProviderError("The AI service did not respond in time."), reply_per_endpoint)
    job = run(db, app, settings, project, provider, endpoints=[GET_PET, "GET /pets"], categories=["positive"])

    assert job.status == "completed"
    assert [e["status"] for e in job.report] == ["error", "ok"]
    assert job.report[0]["error"] == "The AI service did not respond in time."
    assert job.tests_created == 1


@pytest.mark.parametrize(
    "failure",
    [
        AIProviderError("The AI declined to generate tests for this request."),
        AIResponseError("The AI response was not valid JSON."),
        {"tests": "not a list", "notes": ""},
        {"notes": "no tests key"},
    ],
)
def test_job_fails_when_every_batch_fails(db, app, settings, project, failure: Any) -> None:
    job = run(db, app, settings, project, ScriptedProvider(failure))
    assert job.status == "failed"
    assert job.error_message.startswith("Every batch failed.")
    assert job.report[0]["status"] == "error"
    assert stored(db, project) == []


def test_unexpected_crash_marks_job_failed(db, app, settings, project) -> None:
    job = run(db, app, settings, project, ScriptedProvider(RuntimeError("bug")))
    assert job.status == "failed" and "unexpected error" in job.error_message


# ------------------------------------------------------------------ per-test validation


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"http_method": "FETCH"}, "HTTP method must be one of"),
        ({"endpoint_path": "/admin/users"}, "not requested in this batch"),
        ({"endpoint_path": "/pets", "path_params": []}, "not requested in this batch"),
        ({"headers": [{"name": "Authorization", "value": "Bearer stolen"}]}, "not allowed"),
        ({"query_params": [{"name": "api_key", "value": "x"}]}, "credential"),
        ({"path_params": []}, "Missing value for path parameter"),
        ({"body_kind": "json", "body_text": '{"a": 1}'}, "must not have a body"),
        ({"body_kind": "json", "body_text": "{oops"}, "not valid JSON"),
        ({"expected_status_codes": [700]}, "between 100 and 599"),
        ({"expected_status_codes": []}, "expected_status_codes"),
        ({"expected_conditions": [{"type": "run_script", "path": "$", "value_json": None}]}, "type"),
        ({"category": "edge_case"}, "was not requested"),
    ],
)
def test_invalid_tests_are_rejected_individually(db, app, settings, project, bad, reason) -> None:
    provider = ScriptedProvider(reply(ai_test(**bad), ai_test(name="Good one", path_params=[{"name": "petId", "value": "2"}])))
    job = run(db, app, settings, project, provider, categories=["positive", "negative"])
    assert job.status == "completed"
    assert job.tests_created == 1 and job.tests_rejected == 1
    assert any(reason in r for r in rejections(job)), rejections(job)
    assert [t.name for t in stored(db, project)] == ["Good one"]


def test_missing_fields_are_rejected(db, app, settings, project) -> None:
    incomplete = ai_test()
    del incomplete["expected_status_codes"]
    del incomplete["category"]
    job = run(db, app, settings, project, ScriptedProvider(reply(incomplete, "not even an object")))
    assert job.tests_rejected == 2
    names = [r["name"] for e in job.report for r in e["rejected"]]
    assert names == ["Get an existing pet", "(not an object)"]


def test_unexpected_extra_fields_are_ignored_not_trusted(db, app, settings, project) -> None:
    job = run(db, app, settings, project, ScriptedProvider(reply(ai_test(execute="rm -rf /", python_code="import os"))))
    assert job.tests_created == 1
    stored_test = stored(db, project)[0]
    assert "rm -rf" not in str(stored_test.request_configuration) + str(stored_test.expected_results)


# ------------------------------------------------------------------ duplicates and limits


def test_duplicates_within_batch_and_against_stored(db, app, settings, project) -> None:
    same_behaviour = ai_test(name="Same request, other name", description="different words")
    job1 = run(db, app, settings, project, ScriptedProvider(reply(ai_test(), same_behaviour)))
    assert (job1.tests_created, job1.tests_duplicate) == (1, 1)

    job2 = run(db, app, settings, project, ScriptedProvider(reply(ai_test(name="Again"))))
    assert (job2.tests_created, job2.tests_duplicate) == (0, 1)
    assert job2.report[0]["duplicates"] == [{"name": "Again", "endpoint": GET_PET}]
    assert len(stored(db, project)) == 1


def test_per_endpoint_limit(db, app, settings, project) -> None:
    tests = [ai_test(name=f"T{i}", path_params=[{"name": "petId", "value": str(i)}]) for i in range(1, 6)]
    job = run(db, app, settings, project, ScriptedProvider(reply(*tests)), per_endpoint=2)
    assert job.tests_created == 2
    # Items 3 and 4 exceed the per-endpoint cap; item 5 is past the hard bound (2 x cap).
    assert sum("More than 2 tests" in r for r in rejections(job)) == 2
    assert sum("more tests than requested" in r for r in rejections(job)) == 1
    assert job.tests_rejected == 3


def test_response_size_is_bounded(db, app, settings, project) -> None:
    tests = [ai_test(name=f"T{i}", path_params=[{"name": "petId", "value": str(i)}]) for i in range(1, 51)]
    job = run(db, app, settings, project, ScriptedProvider(reply(*tests)), per_endpoint=3)
    assert job.tests_created == 3
    assert sum("more tests than requested" in r for r in rejections(job)) == 50 - 6


def test_total_job_limit(db, app, settings, project) -> None:
    settings.generation_max_tests_per_job = 2
    settings.generation_endpoints_per_batch = 1
    tests = [ai_test(name=f"T{i}", path_params=[{"name": "petId", "value": str(i)}]) for i in range(1, 4)]
    provider = ScriptedProvider(reply(*tests), reply_per_endpoint)
    job = run(db, app, settings, project, provider, endpoints=[GET_PET, "GET /pets"], categories=["positive"])
    assert job.tests_created == 2
    assert job.report[1]["status"] == "skipped"
    assert len(provider.calls) == 1  # no AI call once the budget is spent


# ------------------------------------------------------------------ job requests


def test_create_job_validation(db, settings, project) -> None:
    spec = spec_of(db, project)
    cases = [
        (dict(endpoint_keys=["GET /nope"]), "Unknown endpoint"),
        (dict(endpoint_keys=[]), "at least one endpoint"),
        (dict(categories=[]), "Choose one or more categories"),
        (dict(categories=["positive", "chaos"]), "Choose one or more categories"),
        (dict(per_endpoint=0), "between 1 and"),
        (dict(per_endpoint=999), "between 1 and"),
    ]
    for overrides, message in cases:
        args = {"endpoint_keys": [GET_PET], "categories": ["positive"], "per_endpoint": 3, **overrides}
        with pytest.raises(GenerationRequestError) as exc:
            create_job(db, project, spec, args["endpoint_keys"], args["categories"], args["per_endpoint"], settings)
        assert any(message in e for e in exc.value.errors), (overrides, exc.value.errors)

    settings.generation_max_endpoints_per_job = 1
    with pytest.raises(GenerationRequestError, match="at most 1 endpoints"):
        create_job(db, project, spec, [GET_PET, "GET /pets"], ["positive"], 3, settings)


def test_create_job_requires_specification(db, settings) -> None:
    project = Project(name="Empty", base_url="https://x.example.com", auth_type="none", auth_settings={})
    db.add(project)
    db.commit()
    with pytest.raises(GenerationRequestError, match="Upload an OpenAPI specification"):
        create_job(db, project, None, [GET_PET], ["positive"], 3, settings)


def test_only_one_active_job_per_project(db, settings, project) -> None:
    spec = spec_of(db, project)
    create_job(db, project, spec, [GET_PET], ["positive"], 3, settings)
    with pytest.raises(GenerationRequestError, match="already running"):
        create_job(db, project, spec, [GET_PET], ["positive"], 3, settings)


def test_interrupted_jobs_are_marked_failed(db, settings, project) -> None:
    job = create_job(db, project, spec_of(db, project), [GET_PET], ["positive"], 3, settings)
    assert mark_interrupted_jobs(db) == 1
    db.refresh(job)
    assert job.status == "failed" and "Interrupted" in job.error_message


# ------------------------------------------------------------------ prompt safety


def test_credentials_and_project_data_never_reach_the_prompt(db, app, settings, project) -> None:
    token = "tok_live_SUPER_SECRET_9f8e7d"
    project.auth_type = "bearer"
    secrets_service.store_credentials(db, SecretBox(settings.encryption_key.get_secret_value()), project, {"value": token})
    db.commit()
    ciphertext = project.secret.ciphertext.decode()

    provider = ScriptedProvider(reply_per_endpoint)
    all_endpoints = [f"{e['method']} {e['path']}" for e in spec_of(db, project).parsed_content["endpoints"]]
    run(db, app, settings, project, provider, endpoints=all_endpoints, categories=["positive"])

    prompts = provider.all_prompts
    assert provider.calls
    assert token not in prompts
    assert ciphertext not in prompts
    assert settings.encryption_key.get_secret_value() not in prompts
    assert "internal.example.com" not in prompts  # base URL is not sent either
