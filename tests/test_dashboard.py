"""Dashboard statistics: SQL aggregates over seeded runs and results."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.database import utcnow
from app.models import TestRun, run_outcome
from app.services.project_service import dashboard_stats
from tests.run_fixtures import add_test, make_project, seed_run


def test_empty_dashboard(db: Session, client: TestClient) -> None:
    stats = dashboard_stats(db)
    assert stats.total_projects == stats.total_test_runs == stats.total_results == 0
    assert stats.pass_rate is None
    page = client.get("/")
    assert page.status_code == 200 and "No projects yet" in page.text


def test_aggregates_across_projects(db: Session, settings, client: TestClient) -> None:
    pets, spec = make_project(db, settings, name="Pets")
    shop, _ = make_project(db, settings, name="Shop")
    add_test(db, pets, spec)
    add_test(db, pets, spec, approve=False, name="Pending", path_params=[{"name": "petId", "value": "2"}])
    now = utcnow()
    seed_run(db, pets, ["PASSED", "PASSED", "FAILED"], started_at=now - timedelta(hours=3))
    seed_run(db, pets, ["ERROR", "SKIPPED"], started_at=now - timedelta(hours=2))
    seed_run(db, shop, ["PASSED"] * 3, started_at=now - timedelta(hours=1))
    seed_run(db, shop, [], status="running", started_at=now)

    stats = dashboard_stats(db)
    assert stats.total_projects == 2
    assert stats.total_test_cases == 2 and stats.approved_test_cases == 1
    assert stats.total_test_runs == 4 and stats.active_runs == 1
    assert (stats.passed_tests, stats.failed_tests, stats.error_tests, stats.skipped_tests) == (5, 1, 1, 1)
    assert stats.total_results == 8
    assert stats.pass_rate == round(100 * 5 / 7, 1)  # skipped tests are excluded
    # Most recent first, with the run's own counts and outcome.
    assert [r.project_name for r in stats.recent_runs] == ["Shop", "Shop", "Pets", "Pets"]
    assert [r.outcome for r in stats.recent_runs] == ["RUNNING", "PASSED", "FAILED", "FAILED"]
    assert stats.recent_runs[3].pass_rate == round(100 * 2 / 3, 1)

    page = client.get("/").text
    assert "71.4%" in page
    assert "Pets" in page and "Shop" in page
    assert "Completed" in page


def test_recent_runs_are_limited(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    for _ in range(12):
        seed_run(db, project, ["PASSED"])
    assert len(dashboard_stats(db).recent_runs) == 10


def test_run_outcome_rules() -> None:
    assert run_outcome("running", 1, 0, 0) == "RUNNING"
    assert run_outcome("failed", 3, 0, 0) == "INCOMPLETE"
    assert run_outcome("completed", 3, 1, 0) == "FAILED"
    assert run_outcome("completed", 3, 0, 1) == "FAILED"
    assert run_outcome("completed", 3, 0, 0) == "PASSED"
    assert run_outcome("completed", 0, 0, 0) == "SKIPPED"


def test_run_pass_rate_property(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    run = seed_run(db, project, ["PASSED", "FAILED", "SKIPPED", "SKIPPED"])
    assert db.get(TestRun, run.id).pass_rate == 50.0
