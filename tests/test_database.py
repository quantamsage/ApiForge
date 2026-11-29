"""Model relationships, cascades, constraints and migration consistency."""

from datetime import timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import Base, utcnow
from app.models import AIAnalysis, APISpecification, Project, TestCase, TestResult, TestRun
from app.services.project_service import dashboard_stats, delete_project, recent_runs


def _project(db: Session, name: str = "Demo") -> Project:
    project = Project(name=name, base_url="https://api.example.com")
    db.add(project)
    db.commit()
    return project


def _test_case(project: Project, **kw) -> TestCase:
    defaults = dict(endpoint_path="/pets", http_method="GET", name="List pets", category="positive")
    return TestCase(project=project, **{**defaults, **kw})


def _populate(db: Session) -> tuple[Project, TestRun, TestCase]:
    project = _project(db)
    db.add(
        APISpecification(
            project=project, revision=1, version="3.0.3", original_filename="a.yaml", content_format="yaml",
            content_sha256="0" * 64, title="Demo", api_version="1.0", endpoint_count=0,
            raw_content="{}", parsed_content={},
        )
    )
    case = _test_case(project, review_status="approved")
    run = TestRun(project=project, status="completed", total_tests=1, passed_tests=0, failed_tests=1)
    result = TestResult(test_run=run, test_case=case, status="FAILED", assertion_results=[{"ok": False}])
    db.add_all([case, run, result, AIAnalysis(test_result=result, analysis="Because…", suggested_actions=["Check"])])
    db.commit()
    return project, run, case


def test_migrations_match_models(database_url: str) -> None:
    engine = create_engine(database_url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


def test_relationships_and_persistence(db: Session) -> None:
    project, run, case = _populate(db)
    db.expire_all()
    project = db.get(Project, project.id)
    assert len(project.specifications) == 1
    assert project.test_cases[0].approved is True
    assert project.test_runs[0].results[0].test_case.name == "List pets"
    assert project.test_runs[0].results[0].analyses[0].suggested_actions == ["Check"]


def test_deleting_project_cascades_everything(db: Session) -> None:
    project, _, _ = _populate(db)
    delete_project(db, project)
    for model in (APISpecification, TestCase, TestRun, TestResult, AIAnalysis):
        assert db.query(model).count() == 0


def test_database_level_cascade(db: Session) -> None:
    """ON DELETE CASCADE also works for deletes that bypass the ORM."""
    project, _, _ = _populate(db)
    db.execute(Project.__table__.delete().where(Project.id == project.id))
    db.commit()
    for model in (APISpecification, TestCase, TestRun, TestResult, AIAnalysis):
        assert db.query(model).count() == 0


def test_deleting_test_case_keeps_run_history(db: Session) -> None:
    _, run, case = _populate(db)
    db.delete(case)
    db.commit()
    db.expire_all()
    result = db.query(TestResult).one()
    assert result.test_case_id is None
    assert result.test_run_id == run.id


@pytest.mark.parametrize(
    ("model_factory"),
    [
        lambda p: _test_case(p, http_method="FETCH"),
        lambda p: _test_case(p, category="random"),
        lambda p: _test_case(p, review_status="maybe"),
        lambda p: TestRun(project=p, status="exploded"),
        lambda p: TestRun(project=p, total_tests=-1),
    ],
)
def test_check_constraints(db: Session, model_factory) -> None:
    project = _project(db)
    db.add(model_factory(project))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_result_status_constraint(db: Session) -> None:
    project = _project(db)
    run = TestRun(project=project)
    db.add(TestResult(test_run=run, status="MAYBE"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_project_name_unique(db: Session) -> None:
    _project(db, "Same")
    db.add(Project(name="Same", base_url="https://x.example.com"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_run_history_and_dashboard_stats(db: Session) -> None:
    project = _project(db)
    now = utcnow()
    older = TestRun(project=project, status="completed", started_at=now - timedelta(hours=2))
    newer = TestRun(project=project, status="completed", started_at=now)
    db.add_all([older, newer])
    db.flush()
    statuses = ["PASSED", "PASSED", "PASSED", "FAILED", "ERROR", "SKIPPED"]
    db.add_all([TestResult(test_run=newer, status=s) for s in statuses])
    db.add(_test_case(project))
    db.commit()

    runs = recent_runs(db)
    assert [r.id for r in runs] == [newer.id, older.id]
    assert runs[0].project_name == "Demo"

    stats = dashboard_stats(db)
    assert (stats.total_projects, stats.total_test_cases, stats.total_test_runs) == (1, 1, 2)
    assert (stats.passed_tests, stats.failed_tests, stats.error_tests) == (3, 1, 1)
    assert stats.pass_rate == 60.0  # skipped tests excluded


def test_pass_rate_none_without_results(db: Session) -> None:
    assert dashboard_stats(db).pass_rate is None


def test_test_case_signature_unique_per_project(db: Session) -> None:
    project = _project(db)
    other = _project(db, "Other")
    db.add_all([_test_case(project, signature="a" * 64), _test_case(other, signature="a" * 64)])
    db.commit()  # same signature in different projects is fine
    db.add(_test_case(project, signature="a" * 64, name="dup"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    # Rows without a signature (created outside the generator) never collide.
    db.add_all([_test_case(project), _test_case(project)])
    db.commit()


def test_generation_job_links(db: Session) -> None:
    from app.models import TestGenerationJob

    project, _, _ = _populate(db)
    spec = project.specifications[0]
    job = TestGenerationJob(project=project, specification=spec, endpoints=[["GET", "/pets"]], categories=["positive"])
    case = _test_case(project, name="Generated", generation_source="ai", signature="b" * 64, generation_job=job, specification=spec)
    db.add_all([job, case])
    db.commit()

    # Deleting the job or the specification keeps the test case.
    db.delete(job)
    db.commit()
    db.expire_all()
    assert db.get(TestCase, case.id).generation_job_id is None

    db.delete(spec)
    db.commit()
    db.expire_all()
    assert db.get(TestCase, case.id).specification_id is None


def test_deleting_project_removes_generation_jobs(db: Session) -> None:
    from app.models import TestGenerationJob

    project = _project(db)
    db.add(TestGenerationJob(project=project, endpoints=[], categories=[]))
    db.commit()
    delete_project(db, project)
    assert db.query(TestGenerationJob).count() == 0


def test_generation_job_status_constraint(db: Session) -> None:
    from app.models import TestGenerationJob

    db.add(TestGenerationJob(project=_project(db), status="exploded", endpoints=[], categories=[]))
    with pytest.raises(IntegrityError):
        db.commit()


def test_upgrade_from_phase5_database_resolves_duplicate_active_runs(tmp_path) -> None:
    """A Phase 5 database (revision 0005) upgrades cleanly, even if the old race left two active runs."""
    from sqlalchemy import text

    from tests.conftest import run_migrations

    url = f"sqlite:///{(tmp_path / 'phase5.db').as_posix()}"
    run_migrations(url, "0005")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO projects (id, name, description, base_url, auth_type, auth_settings, created_at, updated_at) "
                          "VALUES (1, 'P', '', 'https://api.example.com', 'none', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        for run_id, status in ((1, "running"), (2, "pending"), (3, "completed")):
            conn.execute(text("INSERT INTO test_runs (id, project_id, status, total_tests, passed_tests, failed_tests, "
                              "error_tests, skipped_tests, started_at, test_case_ids) "
                              f"VALUES ({run_id}, 1, '{status}', 0, 0, 0, 0, 0, CURRENT_TIMESTAMP, '[]')"))
    run_migrations(url, "head")
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, status FROM test_runs ORDER BY id")).all())
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert rows == {1: "failed", 2: "pending", 3: "completed"}  # newest active run kept
    assert diff == []
