"""AI failure analysis through the result page (the AI is always a scripted fake)."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AIAnalysis, TestResult
from app.services.ai_service import AIProviderError
from tests.conftest import csrf
from tests.fakes import ScriptedProvider
from tests.run_fixtures import add_test, make_project, seed_run
from tests.test_analysis_prompts import valid_output
from tests.test_result_page import PASSWORD, TOKEN, leaky_result


def seed_result(db: Session, settings, status: str = "FAILED"):
    project, spec = make_project(db, settings, auth_type="bearer", secret=TOKEN)
    case = add_test(db, project, spec)
    run = seed_run(db, project, [])
    run.specification_id = spec.id
    result = leaky_result(run.id, status=status)
    result.test_case_id = case.id
    db.add(result)
    db.commit()
    url = f"/projects/{project.id}/runs/{run.id}/results/{result.id}"
    return project, run, result, url


def post_analyze(client: TestClient, url: str, reanalyze: bool = False):
    data = {"csrf_token": csrf(client)}  # same session token as any form page
    if reanalyze:
        data["reanalyze"] = "1"
    return client.post(url + "/analyze", data=data, follow_redirects=False)


@pytest.fixture
def provider(app: FastAPI) -> ScriptedProvider:
    fake = ScriptedProvider(valid_output(
        likely_causes=[
            {"cause": "Pet 1 is missing", "confidence": "high", "basis": "evidence", "reasoning": "The API said 404"},
            {"cause": "Fixture data reset", "confidence": "low", "basis": "hypothesis", "reasoning": "Common in staging"},
        ],
        spec_mismatches=["404 is not documented for GET /pets/{petId}"],
    ))
    app.state.ai_provider = fake
    return fake


def test_unconfigured_ai_shows_message_and_page_still_works(client: TestClient, db: Session, settings) -> None:
    _, _, _, url = seed_result(db, settings)
    page = client.get(url)
    assert page.status_code == 200
    assert "AI analysis is not configured" in page.text and "Analyze with AI" not in page.text
    assert "Checks" in page.text and "Response" in page.text

    response = post_analyze(client, url)
    assert response.status_code == 303 and response.headers["location"].endswith("#analysis")
    followed = client.get(url).text
    assert "ANTHROPIC_API_KEY" in followed
    assert db.query(AIAnalysis).count() == 0


def test_analyze_reuse_and_reanalyze(client: TestClient, db: Session, settings, provider: ScriptedProvider) -> None:
    _, _, result, url = seed_result(db, settings)
    page = client.get(url).text
    assert "Analyze with AI" in page and "What is sent to the AI" in page

    assert post_analyze(client, url).status_code == 303
    page = client.get(url).text
    assert "AI analysis added" in page
    assert "The API returned 404 for pet 1." in page
    assert "Evidence" in page and "Hypothesis" in page
    assert "Create pet 1 before the test" in page
    assert "404 is not documented" in page
    assert "Re-analyze (2 left)" in page
    assert TOKEN not in page and PASSWORD not in page

    post_analyze(client, url)  # no re-analyze flag: the existing analysis is reused
    assert len(provider.calls) == 1
    assert "Showing the existing analysis" in client.get(url).text

    post_analyze(client, url, reanalyze=True)
    post_analyze(client, url, reanalyze=True)
    page = client.get(url).text
    assert len(provider.calls) == 3
    assert page.count('class="analysis"') == 3 and "Earlier analysis" in page
    assert "Re-analyze" not in page and "reached the limit of 3" in page

    post_analyze(client, url, reanalyze=True)
    assert len(provider.calls) == 3 and "maximum allowed" in client.get(url).text
    assert db.get(TestResult, result.id).status == "FAILED"


def test_ai_error_is_shown_and_result_page_still_works(client: TestClient, db: Session, settings, app: FastAPI) -> None:
    app.state.ai_provider = ScriptedProvider(AIProviderError("The AI service returned an error (HTTP 529)."))
    _, _, _, url = seed_result(db, settings)
    post_analyze(client, url)
    page = client.get(url)
    assert page.status_code == 200
    assert "AI analysis failed: The AI service returned an error (HTTP 529)." in page.text
    assert "Analyze with AI" in page.text and "Checks" in page.text
    assert db.query(AIAnalysis).count() == 0


def test_malformed_ai_reply_is_handled(client: TestClient, db: Session, settings, app: FastAPI) -> None:
    app.state.ai_provider = ScriptedProvider({"unexpected": True})
    _, _, _, url = seed_result(db, settings)
    post_analyze(client, url)
    assert "did not match the expected analysis format" in client.get(url).text


@pytest.mark.parametrize("status", ["PASSED", "SKIPPED"])
def test_passed_and_skipped_cannot_be_analyzed(client: TestClient, db: Session, settings, provider, status) -> None:
    _, _, _, url = seed_result(db, settings, status=status)
    page = client.get(url).text
    assert "Analyze with AI" not in page and "AI analysis is available for FAILED and ERROR results" in page
    post_analyze(client, url)
    assert provider.calls == [] and db.query(AIAnalysis).count() == 0
    assert "no failure to analyse" in client.get(url).text


def test_analyze_requires_csrf(client: TestClient, db: Session, settings, provider) -> None:
    _, _, _, url = seed_result(db, settings)
    client.get(url)
    assert client.post(url + "/analyze", data={}).status_code == 403
    assert client.post(url + "/analyze", data={"csrf_token": "wrong"}).status_code == 403
    assert provider.calls == []


def test_analyze_is_404_across_projects(client: TestClient, db: Session, settings, provider) -> None:
    project, run, result, url = seed_result(db, settings)
    other, _ = make_project(db, settings, name="Other")
    token = csrf(client)
    for bad in (
        f"/projects/{other.id}/runs/{run.id}/results/{result.id}/analyze",
        f"/projects/{project.id}/runs/999999/results/{result.id}/analyze",
        f"/projects/{project.id}/runs/{run.id}/results/999999/analyze",
    ):
        assert client.post(bad, data={"csrf_token": token}).status_code == 404
    assert provider.calls == []


def test_ai_output_is_escaped(client: TestClient, db: Session, settings, app: FastAPI) -> None:
    app.state.ai_provider = ScriptedProvider(valid_output(summary="<script>alert('x')</script>"))
    _, _, _, url = seed_result(db, settings)
    post_analyze(client, url)
    page = client.get(url).text
    assert "<script>alert('x')</script>" not in page and "&lt;script&gt;" in page
