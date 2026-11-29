"""AI failure analysis service, with the AI replaced by scripted fakes."""

import copy
import time

import pytest
from sqlalchemy.orm import Session

from app.models import AIAnalysis, TestResult, TestRun
from app.services import analysis_service
from app.services.ai_service import AIProviderError, AIResponseError
from app.services.analysis_service import AINotConfigured, AnalysisError, AnalysisNotAllowed, analyze_result
from tests.fakes import ScriptedProvider
from tests.run_fixtures import add_test, make_project, seed_run
from tests.test_analysis_prompts import valid_output
from tests.test_result_page import PASSWORD, TOKEN, leaky_result


@pytest.fixture
def failed(db: Session, settings):
    """A FAILED result whose stored data still contains the project's secret and a password."""
    project, spec = make_project(db, settings, auth_type="bearer", secret=TOKEN)
    case = add_test(db, project, spec)
    run = seed_run(db, project, ["PASSED"])
    run.specification_id = spec.id
    run.total_tests += 1
    run.failed_tests += 1
    result = leaky_result(run.id)
    result.test_case_id = case.id
    db.add(result)
    db.commit()
    return project, run, result


def analyze(db, settings, failed, provider, **kwargs):
    project, run, result = failed
    return analyze_result(db, project=project, run=run, result=result, provider=provider, settings=settings, **kwargs)


def test_happy_path_stores_analysis(db: Session, settings, failed) -> None:
    provider = ScriptedProvider(valid_output())
    outcome = analyze(db, settings, failed, provider)
    assert not outcome.reused
    stored = db.get(AIAnalysis, outcome.analysis.id)
    assert stored.analysis == "The API returned 404 for pet 1."
    assert stored.suggested_actions == ["Create pet 1 before the test"]
    assert stored.details["likely_causes"][0]["basis"] == "evidence"
    assert stored.model == settings.anthropic_model and stored.created_at is not None
    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["schema"]["required"] and "<test_result>" in call["user"]
    assert "/pets/{petId}" in call["user"]
    assert '"expected_status_codes": [\n  200\n ]' in call["user"]  # test definition included


def test_secrets_never_reach_the_prompt(db: Session, settings, failed) -> None:
    provider = ScriptedProvider(valid_output())
    analyze(db, settings, failed, provider)
    prompts = provider.all_prompts
    assert TOKEN not in prompts  # stored credential, also planted in headers, URL and body
    assert PASSWORD not in prompts  # secret-looking field in the response body
    for value in (settings.encryption_key, settings.secret_key):
        assert value.get_secret_value() not in prompts
    assert "api.example.com" not in prompts  # base URL replaced by a placeholder
    assert "[REDACTED]" in prompts


def test_analysis_never_changes_results(db: Session, settings, failed) -> None:
    project, run, result = failed
    before_result = (result.status, copy.deepcopy(result.assertion_results), result.error_message,
                     copy.deepcopy(result.response_details))
    before_run = (run.status, run.total_tests, run.passed_tests, run.failed_tests, run.error_tests, run.skipped_tests)
    analyze(db, settings, failed, ScriptedProvider(valid_output()))
    analyze(db, settings, failed, ScriptedProvider(valid_output(summary="Second")), reanalyze=True)
    db.expire_all()
    fresh = db.get(TestResult, result.id)
    fresh_run = db.get(TestRun, run.id)
    assert (fresh.status, fresh.assertion_results, fresh.error_message, fresh.response_details) == before_result
    assert (fresh_run.status, fresh_run.total_tests, fresh_run.passed_tests, fresh_run.failed_tests,
            fresh_run.error_tests, fresh_run.skipped_tests) == before_run


def test_reuse_reanalyze_and_cap(db: Session, settings, failed) -> None:
    provider = ScriptedProvider(valid_output())
    first = analyze(db, settings, failed, provider)
    again = analyze(db, settings, failed, provider)
    assert again.reused and again.analysis.id == first.analysis.id and len(provider.calls) == 1
    analyze(db, settings, failed, provider, reanalyze=True)
    analyze(db, settings, failed, provider, reanalyze=True)
    assert analysis_service.count_analyses(db, failed[2].id) == settings.analysis_max_per_result == 3
    with pytest.raises(AnalysisNotAllowed, match="maximum"):
        analyze(db, settings, failed, provider, reanalyze=True)
    assert len(provider.calls) == 3
    listed = analysis_service.list_analyses(db, failed[2].id)
    assert len(listed) == 3 and listed[0].id > listed[-1].id  # newest first


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"summary": "no other fields"}, "expected analysis format"),
        (valid_output(likely_causes=[{"cause": "x", "confidence": "sure", "basis": "evidence", "reasoning": ""}]),
         "expected analysis format"),
        (AIResponseError("The AI response was not valid JSON."), "not valid JSON"),
        (AIProviderError("The AI service returned an error (HTTP 500)."), "HTTP 500"),
        (AIProviderError("The AI service did not respond in time."), "did not respond in time"),
        (AIProviderError("The AI declined this request."), "declined"),
        (RuntimeError("boom"), "unexpectedly"),
    ],
)
def test_ai_failures_are_handled_and_store_nothing(db: Session, settings, failed, reply, message) -> None:
    with pytest.raises(AnalysisError, match=message):
        analyze(db, settings, failed, ScriptedProvider(reply))
    assert db.query(AIAnalysis).count() == 0
    assert db.get(TestResult, failed[2].id).status == "FAILED"


def test_wall_clock_timeout(db: Session, settings, failed) -> None:
    def slow(_prompt):
        time.sleep(1.0)
        return valid_output()

    quick = settings.model_copy(update={"analysis_timeout_seconds": 0.1})
    started = time.monotonic()
    with pytest.raises(AnalysisError, match="did not respond within 0.1 seconds"):
        analyze(db, quick, failed, ScriptedProvider(slow))
    assert time.monotonic() - started < 0.9
    assert db.query(AIAnalysis).count() == 0


def test_unconfigured_ai(db: Session, settings, failed) -> None:
    with pytest.raises(AINotConfigured, match="ANTHROPIC_API_KEY"):
        analyze(db, settings, failed, None)


@pytest.mark.parametrize("status", ["PASSED", "SKIPPED"])
def test_passed_and_skipped_cannot_be_analyzed(db: Session, settings, status) -> None:
    project, _ = make_project(db, settings)
    run = seed_run(db, project, [status])
    result = db.query(TestResult).filter_by(test_run_id=run.id).one()
    provider = ScriptedProvider(valid_output())
    with pytest.raises(AnalysisNotAllowed):
        analyze_result(db, project=project, run=run, result=result, provider=provider, settings=settings)
    assert provider.calls == []


def test_error_result_without_response_or_test_case(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    run = seed_run(db, project, ["ERROR"])
    result = db.query(TestResult).filter_by(test_run_id=run.id).one()
    result.error_message = "Could not connect to the API."
    db.commit()
    provider = ScriptedProvider(valid_output())
    analyze_result(db, project=project, run=run, result=result, provider=provider, settings=settings)
    assert "Could not connect" in provider.calls[0]["user"]
    assert '"response": null' in provider.calls[0]["user"]


def test_results_are_deleted_with_their_analyses(db: Session, settings, failed) -> None:
    analyze(db, settings, failed, ScriptedProvider(valid_output()))
    db.delete(db.get(TestRun, failed[1].id))
    db.commit()
    assert db.query(AIAnalysis).count() == 0


def test_cap_is_rechecked_when_saving(app, db: Session, settings, failed) -> None:
    """Concurrent analyses that all passed the initial check cannot exceed the cap."""
    project, run, result = failed
    cap = settings.analysis_max_per_result

    def fill_cap_meanwhile(_prompt: str):
        # Simulates other requests committing analyses while this one waits for the AI.
        with app.state.session_factory() as other:
            for i in range(cap):
                other.add(AIAnalysis(test_result_id=result.id, analysis=f"concurrent {i}", suggested_actions=[]))
            other.commit()
        return valid_output()

    with pytest.raises(AnalysisNotAllowed, match="maximum"):
        analyze(db, settings, failed, ScriptedProvider(fill_cap_meanwhile))
    db.expire_all()
    assert analysis_service.count_analyses(db, result.id) == cap
