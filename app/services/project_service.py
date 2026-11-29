"""Project management: create, read, update, delete and dashboard statistics."""

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.security import EncryptionNotConfiguredError, SecretBox
from app.models import AIAnalysis, APISpecification, Project, TestCase, TestResult, TestRun
from app.schemas.project import DashboardStats, ProjectCounts, ProjectForm, RecentRun
from app.services import secrets_service

RECENT_RUNS_LIMIT = 10

# Called lazily so the app works without ENCRYPTION_KEY until a credential is saved.
SecretBoxFactory = Callable[[], SecretBox]


class ProjectError(Exception):
    """A user-facing problem with a project form submission."""


def list_projects(db: Session) -> list[Project]:
    return list(db.scalars(select(Project).order_by(Project.created_at.desc(), Project.id.desc())))


def get_project(db: Session, project_id: int) -> Project | None:
    return db.scalar(select(Project).where(Project.id == project_id).options(selectinload(Project.secret)))


def _name_taken(db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = select(Project.id).where(func.lower(Project.name) == name.lower())
    if exclude_id is not None:
        query = query.where(Project.id != exclude_id)
    return db.scalar(query) is not None


def _apply_form(db: Session, project: Project, form: ProjectForm, box_factory: SecretBoxFactory) -> None:
    """Validate the form against the project's current state, then apply it (no commit)."""
    if _name_taken(db, form.name, exclude_id=project.id):
        raise ProjectError(f"A project named “{form.name}” already exists.")

    new_secret = form.secret_payload()
    auth_type_changed = project.auth_type != form.auth_type
    if form.auth_type != "none" and new_secret is None and (auth_type_changed or project.secret is None):
        labels = {"bearer": "Bearer token", "api_key": "API key value", "basic": "Password"}
        raise ProjectError(f"{labels[form.auth_type]} is required.")

    box: SecretBox | None = None
    if form.auth_type != "none" and new_secret is not None:
        try:
            box = box_factory()
        except EncryptionNotConfiguredError as exc:
            raise ProjectError(f"Credentials cannot be stored: {exc}") from exc

    project.name = form.name
    project.description = form.description
    project.base_url = form.base_url
    project.auth_type = form.auth_type
    project.auth_settings = form.auth_settings()

    if form.auth_type == "none":
        secrets_service.clear_credentials(db, project)
    elif box is not None and new_secret is not None:
        secrets_service.store_credentials(db, box, project, new_secret)


def _commit(db: Session, project: Project) -> Project:
    try:
        db.commit()
    except IntegrityError as exc:  # e.g. a concurrent request created the same name
        db.rollback()
        raise ProjectError("A project with this name already exists.") from exc
    db.refresh(project)
    return project


def create_project(db: Session, form: ProjectForm, box_factory: SecretBoxFactory) -> Project:
    project = Project(name=form.name, base_url=form.base_url, auth_type="none", auth_settings={})
    _apply_form(db, project, form, box_factory)
    db.add(project)
    return _commit(db, project)


def update_project(db: Session, project: Project, form: ProjectForm, box_factory: SecretBoxFactory) -> Project:
    try:
        _apply_form(db, project, form, box_factory)
    except ProjectError:
        db.rollback()  # discard any partially applied changes
        raise
    return _commit(db, project)


def delete_project(db: Session, project: Project) -> None:
    db.delete(project)
    db.commit()


def project_counts(db: Session, project_id: int) -> ProjectCounts:
    def count(model: type, column) -> int:  # type: ignore[no-untyped-def]
        return db.scalar(select(func.count()).select_from(model).where(column == project_id)) or 0

    return ProjectCounts(
        specifications=count(APISpecification, APISpecification.project_id),
        test_cases=count(TestCase, TestCase.project_id),
        test_runs=count(TestRun, TestRun.project_id),
    )


def all_project_counts(db: Session) -> dict[int, ProjectCounts]:
    counts: dict[int, ProjectCounts] = {}
    for model, field in (
        (APISpecification, "specifications"),
        (TestCase, "test_cases"),
        (TestRun, "test_runs"),
    ):
        rows = db.execute(select(model.project_id, func.count()).group_by(model.project_id))
        for project_id, n in rows:
            setattr(counts.setdefault(project_id, ProjectCounts()), field, n)
    return counts


def recent_runs(db: Session, project_id: int | None = None, limit: int = RECENT_RUNS_LIMIT) -> list[RecentRun]:
    query = (
        select(TestRun, Project.name)
        .join(Project, Project.id == TestRun.project_id)
        .order_by(TestRun.started_at.desc(), TestRun.id.desc())
        .limit(limit)
    )
    if project_id is not None:
        query = query.where(TestRun.project_id == project_id)
    return [
        RecentRun(
            id=run.id,
            project_id=run.project_id,
            project_name=name,
            status=run.status,
            total_tests=run.total_tests,
            passed_tests=run.passed_tests,
            failed_tests=run.failed_tests,
            error_tests=run.error_tests,
            skipped_tests=run.skipped_tests,
            started_at=run.started_at,
            completed_at=run.completed_at,
            duration=run.duration,
        )
        for run, name in db.execute(query)
    ]


def dashboard_stats(db: Session) -> DashboardStats:
    """Global statistics, computed with SQL aggregates (no rows are loaded except recent runs)."""

    def count(query) -> int:  # type: ignore[no-untyped-def]
        return db.scalar(query) or 0

    status_counts = dict(db.execute(select(TestResult.status, func.count()).group_by(TestResult.status)).all())
    return DashboardStats(
        total_projects=count(select(func.count()).select_from(Project)),
        total_test_cases=count(select(func.count()).select_from(TestCase)),
        approved_test_cases=count(select(func.count()).select_from(TestCase).where(TestCase.review_status == "approved")),
        total_test_runs=count(select(func.count()).select_from(TestRun)),
        active_runs=count(select(func.count()).select_from(TestRun).where(TestRun.status.in_(("pending", "running")))),
        total_results=sum(status_counts.values()),
        passed_tests=status_counts.get("PASSED", 0),
        failed_tests=status_counts.get("FAILED", 0),
        error_tests=status_counts.get("ERROR", 0),
        skipped_tests=status_counts.get("SKIPPED", 0),
        total_analyses=count(select(func.count()).select_from(AIAnalysis)),
        recent_runs=recent_runs(db),
    )
