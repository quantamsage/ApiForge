"""Database consistency checks (used by ``scripts/check_db.py`` and the test suite).

Most invariants are enforced by the schema itself (foreign keys with cascades,
check constraints, unique and partial unique indexes). These checks verify
what the schema cannot express, and detect damage from manual edits or a
database copied while the application was writing to it:

* SQLite's own integrity check and foreign-key check (orphaned rows);
* every run's counters equal its result rows, per status;
* finished runs have a completion time, and completed runs one result per test;
* runs and generation jobs left active (only valid while the app is running);
* AI analyses attached only to FAILED or ERROR results;
* projects that require credentials have them stored.
"""

from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import AIAnalysis, Project, ProjectSecret, TestGenerationJob, TestResult, TestRun

_COUNTERS = {"PASSED": "passed_tests", "FAILED": "failed_tests", "ERROR": "error_tests", "SKIPPED": "skipped_tests"}


@dataclass(frozen=True)
class Issue:
    level: str  # "error" (inconsistent data) or "warning" (worth a look)
    message: str


def check_database(db: Session) -> list[Issue]:
    issues: list[Issue] = []

    integrity = db.execute(text("PRAGMA integrity_check")).scalars().all()
    if integrity != ["ok"]:
        issues.extend(Issue("error", f"SQLite integrity check: {row}") for row in integrity[:20])
    for table, rowid, parent, _fk in db.execute(text("PRAGMA foreign_key_check")).all()[:50]:
        issues.append(Issue("error", f"Orphaned row: {table} rowid {rowid} references a missing {parent} row."))

    counts: dict[int, dict[str, int]] = {}
    for run_id, status, n in db.execute(
        select(TestResult.test_run_id, TestResult.status, func.count()).group_by(TestResult.test_run_id, TestResult.status)
    ):
        counts.setdefault(run_id, {})[status] = n
    for run in db.scalars(select(TestRun).order_by(TestRun.id)):
        actual = counts.get(run.id, {})
        for status, attr in _COUNTERS.items():
            stored = getattr(run, attr)
            if stored != actual.get(status, 0):
                issues.append(Issue("error", f"Run #{run.id}: {attr} is {stored} but it has {actual.get(status, 0)} {status} result(s)."))
        recorded = sum(actual.values())
        if recorded > run.total_tests:
            issues.append(Issue("error", f"Run #{run.id}: {recorded} results recorded for {run.total_tests} test(s)."))
        if run.status == "completed" and recorded != run.total_tests:
            issues.append(Issue("error", f"Run #{run.id} is completed with {recorded} of {run.total_tests} result(s)."))
        if run.finished and run.completed_at is None:
            issues.append(Issue("error", f"Run #{run.id} is {run.status} but has no completion time."))
        if not run.finished:
            issues.append(Issue("warning", f"Run #{run.id} is {run.status}. If the application is not running, it was interrupted."))

    for job_id, status in db.execute(
        select(TestGenerationJob.id, TestGenerationJob.status).where(TestGenerationJob.status.in_(("pending", "running")))
    ):
        issues.append(Issue("warning", f"Generation job #{job_id} is {status}. If the application is not running, it was interrupted."))

    misplaced = db.execute(
        select(AIAnalysis.id, TestResult.status)
        .join(TestResult, TestResult.id == AIAnalysis.test_result_id)
        .where(TestResult.status.not_in(("FAILED", "ERROR")))
    ).all()
    for analysis_id, status in misplaced:
        issues.append(Issue("error", f"AI analysis #{analysis_id} is attached to a {status} result."))

    missing_secrets = db.scalars(
        select(Project.name)
        .outerjoin(ProjectSecret, ProjectSecret.project_id == Project.id)
        .where(Project.auth_type != "none", ProjectSecret.id.is_(None))
    ).all()
    for name in missing_secrets:
        issues.append(Issue("warning", f"Project “{name}” uses authentication but has no stored credentials."))
    return issues
