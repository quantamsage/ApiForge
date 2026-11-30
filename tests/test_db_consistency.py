"""Database consistency: cascades, orphan prevention, run counters and interrupted-work recovery."""

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import (
    AIAnalysis,
    APISpecification,
    Project,
    ProjectSecret,
    TestCase,
    TestGenerationJob,
    TestResult,
    TestRun,
)
from app.services.db_consistency import check_database
from app.services.project_service import delete_project
from app.services.test_runner import create_run, execute_run
from scripts import check_db
from tests.test_test_runner import RESOLVER, pet_api
from tests.run_fixtures import add_test, engine_settings, make_project, seed_run


def _errors(db: Session) -> list[str]:
    db.expire_all()
    return [i.message for i in check_database(db) if i.level == "error"]


def _executed_run(app, db: Session, settings) -> tuple[Project, TestRun]:
    s = engine_settings(settings)
    project, spec = make_project(db, s, auth_type="bearer", secret="tok-consistency-123")
    ids = [
        add_test(db, project, spec).id,
        add_test(db, project, spec, name="Missing", path_params=[{"name": "petId", "value": "404"}]).id,
        add_test(db, project, spec, name="Slow", path_params=[{"name": "petId", "value": "3"}]).id,
    ]
    run = create_run(db, project, spec, ids, s)
    execute_run(app.state.session_factory, run.id, s, RESOLVER, httpx.MockTransport(pet_api))
    db.expire_all()
    return project, db.get(TestRun, run.id)


def test_executed_runs_have_counters_equal_to_their_results(app, db: Session, settings) -> None:
    _project, run = _executed_run(app, db, settings)
    rows = dict(db.execute(select(TestResult.status, func.count()).where(TestResult.test_run_id == run.id)
                           .group_by(TestResult.status)).all())
    assert rows == {"PASSED": 1, "FAILED": 1, "ERROR": 1}
    assert (run.passed_tests, run.failed_tests, run.error_tests, run.skipped_tests) == (1, 1, 1, 0)
    assert check_database(db) == []


def test_checker_reports_tampered_counters_and_misplaced_analyses(app, db: Session, settings) -> None:
    _project, run = _executed_run(app, db, settings)
    run.passed_tests = 5
    passed = db.scalar(select(TestResult).where(TestResult.test_run_id == run.id, TestResult.status == "PASSED"))
    db.add(AIAnalysis(test_result_id=passed.id, analysis="x", suggested_actions=[]))
    db.commit()
    errors = _errors(db)
    assert any("passed_tests is 5 but it has 1 PASSED" in e for e in errors)
    assert any("attached to a PASSED result" in e for e in errors)


def test_checker_reports_orphans_written_with_foreign_keys_off(app, db: Session, settings) -> None:
    _project, run = _executed_run(app, db, settings)
    with app.state.engine.connect() as conn:  # simulate a manual edit bypassing the constraints
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(text("DELETE FROM test_runs WHERE id = :id"), {"id": run.id})
        conn.commit()
        conn.execute(text("PRAGMA foreign_keys=ON"))
    assert any("Orphaned row: test_results" in e for e in _errors(db))


def test_orphans_are_prevented_by_foreign_keys(db: Session) -> None:
    for row in (
        TestResult(test_run_id=999_999, status="PASSED"),
        TestRun(project_id=999_999, status="completed"),
        AIAnalysis(test_result_id=999_999, analysis="x", suggested_actions=[]),
        TestCase(project_id=999_999, endpoint_path="/x", http_method="GET", name="x", category="positive"),
    ):
        db.add(row)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_deleting_a_project_removes_every_dependent_row(app, db: Session, settings) -> None:
    project, run = _executed_run(app, db, settings)
    failed = db.scalar(select(TestResult).where(TestResult.test_run_id == run.id, TestResult.status == "FAILED"))
    db.add_all([
        AIAnalysis(test_result_id=failed.id, analysis="x", suggested_actions=[]),
        TestGenerationJob(project_id=project.id, status="completed"),
    ])
    db.commit()
    other, _ = make_project(db, settings, name="Survivor")
    seed_run(db, other, ["PASSED"])
    project_id, run_id, other_id = project.id, run.id, other.id

    delete_project(db, db.get(Project, project.id))
    db.expire_all()
    for model in (APISpecification, TestCase, TestGenerationJob, TestRun, ProjectSecret):
        assert db.scalar(select(func.count()).select_from(model).where(model.project_id == project_id)) == 0, model
    assert db.scalar(select(func.count()).select_from(TestResult).where(TestResult.test_run_id == run_id)) == 0
    assert db.scalar(select(func.count()).select_from(AIAnalysis)) == 0
    # The other project is untouched and the database is still consistent.
    assert db.scalar(select(func.count()).select_from(TestRun).where(TestRun.project_id == other_id)) == 1
    assert _errors(db) == []


def test_interrupted_run_and_job_are_recovered_at_startup_keeping_results(settings) -> None:
    app = create_app(engine_settings(settings))
    with app.state.session_factory() as db:
        project, spec = make_project(db, app.state.settings)
        cases = [add_test(db, project, spec, name=f"T{i}", path_params=[{"name": "petId", "value": str(i)}]) for i in (1, 2)]
        run = create_run(db, project, spec, [c.id for c in cases], app.state.settings)
        # Simulate a crash after the first result was recorded.
        run.status = "running"
        run.passed_tests = 1
        db.add(TestResult(test_run_id=run.id, test_case_id=cases[0].id, status="PASSED", test_name="T1"))
        db.add(TestGenerationJob(project_id=project.id, status="running"))
        db.commit()
        run_id = run.id
        assert any("is running" in i.message for i in check_database(db))
    with TestClient(app):
        pass
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run.status == "failed" and "Interrupted" in run.error_message and run.completed_at
        assert run.passed_tests == 1 and len(run.results) == 1  # results so far were kept
        assert db.scalar(select(TestGenerationJob.status)) == "failed"
        assert [i for i in check_database(db) if i.level == "error"] == []
        assert not any("is running" in i.message for i in check_database(db))


def test_check_db_script(settings, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setattr(check_db, "get_settings", lambda: settings)
    app = create_app(settings)
    with app.state.session_factory() as db:
        project, _ = make_project(db, settings)
        db.add(TestRun(project_id=project.id, status="running", total_tests=0))
        db.commit()
    app.state.engine.dispose()
    assert check_db.main([]) == 0
    assert "Run #1 is running" in capsys.readouterr().out
    assert check_db.main(["--recover"]) == 0
    out = capsys.readouterr().out
    assert "Recovered 1 interrupted run(s)" in out and "0 error(s), 0 warning(s)." in out
