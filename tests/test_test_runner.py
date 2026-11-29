import json
import threading
import time

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import TestResult, TestRun
from app.services import test_runner
from app.services.project_service import dashboard_stats, recent_runs
from app.services.test_runner import RunRequestError, create_run, execute_run, mark_interrupted_runs
from tests.engine_helpers import PUBLIC, TOKEN, RecordingHandler, ScriptedResolver, json_response
from tests.run_fixtures import add_test, engine_settings, make_project

RESOLVER = ScriptedResolver({"api.example.com": [[PUBLIC]]})


def pet_api(request: httpx.Request) -> httpx.Response:
    pet_id = request.url.path.rsplit("/", 1)[-1]
    if pet_id == "3":
        raise httpx.ReadTimeout("slow")
    if pet_id == "404":
        return json_response({"error": "not found"}, 404)
    return json_response({"id": int(pet_id), "name": "Rex", "echo": request.headers.get("authorization", "")})


def run_now(db: Session, app, settings, project, spec, ids, handler=pet_api, resolver=RESOLVER) -> TestRun:
    run = create_run(db, project, spec, ids, settings)
    execute_run(app.state.session_factory, run.id, settings, resolver, httpx.MockTransport(handler))
    db.expire_all()
    return db.get(TestRun, run.id)


# ------------------------------------------------------------------ execution


def test_run_records_every_status_and_counts(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    passed = add_test(db, project, spec)
    failed = add_test(db, project, spec, name="Wrong name", path_params=[{"name": "petId", "value": "2"}], expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value": "Max"}])
    error = add_test(db, project, spec, name="Slow pet", path_params=[{"name": "petId", "value": "3"}])
    skipped = add_test(db, project, spec, name="Later rejected", path_params=[{"name": "petId", "value": "4"}])

    run = create_run(db, project, spec, [passed.id, failed.id, error.id, skipped.id], s)
    skipped.review_status = "rejected"
    db.commit()
    execute_run(app.state.session_factory, run.id, s, RESOLVER, httpx.MockTransport(pet_api))
    db.expire_all()
    run = db.get(TestRun, run.id)

    assert run.status == "completed"
    assert (run.passed_tests, run.failed_tests, run.error_tests, run.skipped_tests) == (1, 1, 1, 1)
    assert run.total_tests == run.completed_tests == 4
    assert run.completed_at is not None and run.duration is not None and run.progress_percent == 100

    by_case = {r.test_case_id: r for r in db.scalars(select(TestResult).where(TestResult.test_run_id == run.id))}
    assert by_case[passed.id].status == "PASSED" and by_case[passed.id].test_name == "Get pet 1"
    assert by_case[failed.id].status == "FAILED" and "Max" in by_case[failed.id].error_message
    assert by_case[error.id].status == "ERROR" and "timed out" in by_case[error.id].error_message
    assert by_case[skipped.id].status == "SKIPPED" and "no longer approved" in by_case[skipped.id].error_message
    assert by_case[failed.id].assertion_results[1]["actual"] == "Rex"


def test_credentials_never_reach_the_database(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s, auth_type="bearer", secret=TOKEN)
    case = add_test(db, project, spec)
    handler = RecordingHandler(pet_api)
    run = run_now(db, app, s, project, spec, [case.id], handler)
    assert run.passed_tests == 1
    assert handler.requests[0].headers["authorization"] == f"Bearer {TOKEN}"  # it was really sent
    for table in ("test_results", "test_runs"):
        for row in db.execute(text(f"SELECT * FROM {table}")):
            assert TOKEN not in str(row)


def test_missing_credentials_skip_only_authenticated_tests(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s, auth_type="bearer")  # no secret stored
    with_auth = add_test(db, project, spec)
    without = add_test(db, project, spec, name="Anonymous", use_auth=False)
    run = run_now(db, app, s, project, spec, [with_auth.id, without.id])
    results = {r.test_case_id: r for r in db.scalars(select(TestResult).where(TestResult.test_run_id == run.id))}
    assert results[with_auth.id].status == "SKIPPED" and "No credentials" in results[with_auth.id].error_message
    assert results[without.id].status == "PASSED"


def test_undecryptable_credentials_are_skipped(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s, auth_type="bearer", secret=TOKEN)
    case = add_test(db, project, spec)
    other_key = s.model_copy(update={"encryption_key": SecretStr(Fernet.generate_key().decode())})
    run = run_now(db, app, other_key, project, spec, [case.id])
    [result] = db.scalars(select(TestResult).where(TestResult.test_run_id == run.id))
    assert result.status == "SKIPPED" and "could not be decrypted" in result.error_message


def test_concurrency_is_limited_by_worker_setting(app, db: Session, settings) -> None:
    s = engine_settings(settings, worker_concurrency=2)
    project, spec = make_project(db, s)
    ids = [add_test(db, project, spec, name=f"Pet {i}", path_params=[{"name": "petId", "value": str(10 + i)}]).id for i in range(6)]
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def slow(request: httpx.Request) -> httpx.Response:
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.15)
        with lock:
            state["now"] -= 1
        return json_response({"id": 1, "name": "Rex"})

    run = run_now(db, app, s, project, spec, ids, slow)
    assert run.passed_tests == 6
    assert state["max"] == 2


def test_test_crash_becomes_error_not_run_failure(app, db: Session, settings, monkeypatch) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    case = add_test(db, project, spec)

    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(test_runner, "execute_test", explode)
    run = run_now(db, app, s, project, spec, [case.id])
    assert run.status == "completed" and run.error_tests == 1


def test_run_level_crash_marks_run_failed_and_keeps_results(app, db: Session, settings, monkeypatch) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    case = add_test(db, project, spec)

    class Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("cannot build client")

    monkeypatch.setattr(test_runner, "SafeHttpClient", Broken)
    run = run_now(db, app, s, project, spec, [case.id])
    assert run.status == "failed" and "unexpected error" in run.error_message


def test_deleted_test_case_is_skipped_and_history_kept(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    keep = add_test(db, project, spec)
    gone = add_test(db, project, spec, name="Deleted", path_params=[{"name": "petId", "value": "8"}])
    run = create_run(db, project, spec, [keep.id, gone.id], s)
    db.delete(gone)
    db.commit()
    execute_run(app.state.session_factory, run.id, s, RESOLVER, httpx.MockTransport(pet_api))
    db.expire_all()
    run = db.get(TestRun, run.id)
    assert (run.passed_tests, run.skipped_tests) == (1, 1)

    db.delete(keep)  # deleting a test later keeps its result (SET NULL)
    db.commit()
    db.expire_all()
    results = list(db.scalars(select(TestResult).where(TestResult.test_run_id == run.id)))
    assert len(results) == 2 and all(r.test_case_id is None for r in results)
    assert any(r.test_name == "Get pet 1" for r in results)


def test_blocked_target_is_error(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    case = add_test(db, project, spec)
    rebinding = ScriptedResolver({"api.example.com": [["169.254.169.254"]]})
    handler = RecordingHandler(pet_api)
    run = run_now(db, app, s, project, spec, [case.id], handler, rebinding)
    [result] = db.scalars(select(TestResult).where(TestResult.test_run_id == run.id))
    assert result.status == "ERROR" and "metadata" in result.error_message
    assert handler.requests == []


# ------------------------------------------------------------------ run creation rules


def test_create_run_validation(db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    other, other_spec = make_project(db, s, name="Other")
    approved = add_test(db, project, spec)
    pending = add_test(db, project, spec, approve=False, name="Pending", path_params=[{"name": "petId", "value": "2"}])
    foreign = add_test(db, other, other_spec)

    for ids, fragment in [([], "at least one"), ([pending.id], "Only approved"), ([foreign.id], "Only approved"), ([999], "Only approved")]:
        with pytest.raises(RunRequestError) as exc:
            create_run(db, project, spec, ids, s)
        assert fragment in str(exc.value)

    with pytest.raises(RunRequestError, match="ALLOWED_TARGET_HOSTS is empty"):
        create_run(db, project, spec, [approved.id], engine_settings(settings, allowed_target_hosts=""))
    with pytest.raises(RunRequestError, match="not in ALLOWED_TARGET_HOSTS"):
        create_run(db, project, spec, [approved.id], engine_settings(settings, allowed_target_hosts="other.example.com"))
    with pytest.raises(RunRequestError, match="at most 1"):
        create_run(db, project, spec, [approved.id, approved.id + 100], engine_settings(settings, run_max_tests=1))
    with pytest.raises(RunRequestError, match="specification"):
        create_run(db, project, None, [approved.id], s)

    create_run(db, project, spec, [approved.id], s)
    with pytest.raises(RunRequestError, match="already in progress"):
        create_run(db, project, spec, [approved.id], s)


def test_target_problem_messages(settings) -> None:
    s = engine_settings(settings, allowed_target_hosts="api.example.com:8443,*.svc.example.com")
    assert test_runner.target_problem(s, "https://api.example.com:8443/v1") is None
    assert test_runner.target_problem(s, "https://a.svc.example.com") is None
    assert "api.example.com" in test_runner.target_problem(s, "https://api.example.com/v1")


def test_invalid_allowlist_rejected_at_startup(settings) -> None:
    with pytest.raises(ValueError, match="ALLOWED_TARGET_HOSTS"):
        type(settings)(_env_file=None, allowed_target_hosts="api.example.com:notaport")


# ------------------------------------------------------------------ recovery and history


def test_interrupted_runs_are_failed(db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    case = add_test(db, project, spec)
    run = create_run(db, project, spec, [case.id], s)
    assert mark_interrupted_runs(db) == 1
    db.refresh(run)
    assert run.status == "failed" and "Interrupted" in run.error_message and run.completed_at


def test_interrupted_runs_recovered_on_startup(settings) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(engine_settings(settings))
    with app.state.session_factory() as db:
        project, spec = make_project(db, app.state.settings)
        case = add_test(db, project, spec)
        run = create_run(db, project, spec, [case.id], app.state.settings)
        run.status = "running"
        db.commit()
        run_id = run.id
    with TestClient(app):
        pass
    with app.state.session_factory() as db:
        assert db.get(TestRun, run_id).status == "failed"


def test_history_and_dashboard_stats(app, db: Session, settings) -> None:
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    ok = add_test(db, project, spec)
    bad = add_test(db, project, spec, name="Missing pet", path_params=[{"name": "petId", "value": "404"}])
    first = run_now(db, app, s, project, spec, [ok.id, bad.id])
    second = run_now(db, app, s, project, spec, [ok.id])
    assert [r.id for r in test_runner.list_runs(db, project.id)] == [second.id, first.id]
    assert [r.id for r in recent_runs(db, project_id=project.id)] == [second.id, first.id]
    stats = dashboard_stats(db)
    assert (stats.passed_tests, stats.failed_tests, stats.total_test_runs) == (2, 1, 2)
    assert stats.pass_rate == pytest.approx(66.7)


def test_results_persist_without_ai(app, db: Session, settings) -> None:
    assert app.state.ai_provider is None  # no API key in tests
    s = engine_settings(settings)
    project, spec = make_project(db, s)
    run = run_now(db, app, s, project, spec, [add_test(db, project, spec).id])
    stored = db.scalars(select(TestResult).where(TestResult.test_run_id == run.id)).one()
    assert stored.status == "PASSED"
    assert json.dumps(stored.request_details)  # serialisable, stored


def test_database_allows_only_one_active_run_per_project(app, db: Session, settings) -> None:
    """The partial unique index closes the check-then-insert race in create_run."""
    import pytest
    from sqlalchemy.exc import IntegrityError

    project, _spec = make_project(db, settings)
    db.add(TestRun(project_id=project.id, status="pending", total_tests=1, test_case_ids=[1]))
    db.commit()
    db.add(TestRun(project_id=project.id, status="running", total_tests=1, test_case_ids=[1]))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    # Finished runs are unrestricted, and other projects are independent.
    other, _ = make_project(db, settings, name="Other")
    db.add_all([
        TestRun(project_id=project.id, status="completed"),
        TestRun(project_id=project.id, status="failed"),
        TestRun(project_id=other.id, status="pending"),
    ])
    db.commit()


def test_create_run_reports_a_lost_race_as_a_user_error(app, db: Session, settings, monkeypatch) -> None:
    import pytest

    s = engine_settings(settings)
    project, spec = make_project(db, settings)
    case = add_test(db, project, spec)
    # Simulate the competing request: the pre-check sees no active run, but one
    # is committed before this request inserts its own.
    db.add(TestRun(project_id=project.id, status="running", total_tests=1, test_case_ids=[case.id]))
    db.commit()
    monkeypatch.setattr(test_runner, "active_run", lambda *_a, **_k: None)
    with pytest.raises(test_runner.RunRequestError, match="already in progress"):
        test_runner.create_run(db, project, spec, [case.id], s)
    assert db.query(TestRun).filter_by(project_id=project.id).count() == 1
