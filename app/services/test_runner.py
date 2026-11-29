"""Test runs: creation, background execution and recovery.

Flow:

1. ``create_run`` checks that execution is possible (allowlist configured, base
   URL allowed, an active specification), that every selected test is an
   approved test of this project, and that no other run is active. It stores a
   ``pending`` run with the selected test IDs.
2. ``execute_run`` (in a background thread) marks the run ``running`` and
   executes the tests concurrently on a thread pool of ``WORKER_CONCURRENCY``
   workers. Each worker only sends HTTP requests; this thread alone writes to
   the database, recording every result and the run's counters as soon as a
   test finishes, so progress survives a crash.
3. ``mark_interrupted_runs`` fails runs left ``pending``/``running`` by a
   previous process at startup.

No AI is involved: results are produced and persisted by deterministic code.
"""

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import utcnow
from app.core.security import EncryptionNotConfiguredError, SecretBox, SecretDecryptionError
from app.models import APISpecification, Project, TestCase, TestResult, TestRun
from app.services import secrets_service
from app.services.http_client import ClientLimits, SafeHttpClient
from app.services.network_guard import DEFAULT_PORTS, NetworkPolicy, Resolver, TargetBlockedError, normalize_host
from app.services.request_builder import AuthConfig
from app.services.test_executor import ExecutionOutcome, execute_test
from app.services.test_validation import find_endpoint

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("pending", "running")
_COUNTER = {"PASSED": "passed_tests", "FAILED": "failed_tests", "ERROR": "error_tests", "SKIPPED": "skipped_tests"}


class RunRequestError(Exception):
    """The run cannot be started. ``errors`` are user-facing."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def build_policy(settings: Settings, resolver: Resolver | None = None) -> NetworkPolicy:
    return NetworkPolicy(settings.allowed_hosts, settings.allow_private_network_targets, resolver)


def target_problem(settings: Settings, base_url: str) -> str | None:
    """Why runs against ``base_url`` cannot start, without contacting the network."""
    policy = build_policy(settings)
    if not policy.configured:
        return (
            "Test execution is disabled: ALLOWED_TARGET_HOSTS is empty. Add the API hosts you are "
            "authorized to test and restart the application."
        )
    try:
        parts = urlsplit(base_url)
        scheme = parts.scheme.lower()
        port = parts.port or DEFAULT_PORTS[scheme]
        host = normalize_host(parts.hostname or "")
    except (KeyError, ValueError):
        return "The project's base URL is not a valid http(s) URL."
    if not policy.host_allowed(scheme, host, port):
        shown = host if port == DEFAULT_PORTS[scheme] else f"{host}:{port}"
        return f"{shown} is not in ALLOWED_TARGET_HOSTS, so tests for this project cannot run."
    return None


def active_run(db: Session, project_id: int) -> TestRun | None:
    return db.scalar(
        select(TestRun).where(TestRun.project_id == project_id, TestRun.status.in_(ACTIVE_STATUSES)).limit(1)
    )


def approved_tests(db: Session, project_id: int) -> list[TestCase]:
    return list(
        db.scalars(
            select(TestCase)
            .where(TestCase.project_id == project_id, TestCase.review_status == "approved")
            .order_by(TestCase.endpoint_path, TestCase.http_method, TestCase.id)
        )
    )


def create_run(
    db: Session, project: Project, spec: APISpecification | None, test_case_ids: list[int], settings: Settings
) -> TestRun:
    errors: list[str] = []
    problem = target_problem(settings, project.base_url)
    if problem:
        errors.append(problem)
    if spec is None:
        errors.append("Upload an OpenAPI specification before running tests.")
    if active_run(db, project.id) is not None:
        errors.append("A test run is already in progress for this project. Wait for it to finish.")

    ids = list(dict.fromkeys(test_case_ids))
    if not ids:
        errors.append("Select at least one approved test.")
    elif len(ids) > settings.run_max_tests:
        errors.append(f"Select at most {settings.run_max_tests} tests per run.")
    else:
        approved = set(
            db.scalars(
                select(TestCase.id).where(
                    TestCase.project_id == project.id, TestCase.id.in_(ids), TestCase.review_status == "approved"
                )
            )
        )
        if len(approved) != len(ids):
            errors.append("Only approved tests of this project can be run. Refresh the page and try again.")
    if errors:
        raise RunRequestError(errors)

    run = TestRun(
        project_id=project.id,
        status="pending",
        total_tests=len(ids),
        test_case_ids=ids,
        base_url=project.base_url,
        specification_id=spec.id if spec else None,
    )
    db.add(run)
    try:
        db.commit()
    except IntegrityError as exc:
        # ux_test_runs_one_active_per_project: a concurrent request started a run
        # between the check above and this insert.
        db.rollback()
        raise RunRequestError(["A test run is already in progress for this project. Wait for it to finish."]) from exc
    db.refresh(run)
    return run


def mark_interrupted_runs(db: Session) -> int:
    runs = list(db.scalars(select(TestRun).where(TestRun.status.in_(ACTIVE_STATUSES))))
    for run in runs:
        run.status = "failed"
        run.error_message = "Interrupted: the application stopped before this run finished. Results so far were kept."
        run.completed_at = utcnow()
    db.commit()
    return len(runs)


# ---------------------------------------------------------------------- execution


def _auth_config(project: Project, settings: Settings) -> tuple[AuthConfig, str | None]:
    """Decrypted credentials for this run, plus a reason when they are unavailable."""
    config = AuthConfig(project.auth_type, dict(project.auth_settings or {}))
    if project.auth_type == "none":
        return config, None
    if project.secret is None:
        return config, "No credentials are stored for this project."
    try:
        payload = secrets_service.load_credentials(SecretBox(settings.encryption_key.get_secret_value()), project)
    except EncryptionNotConfiguredError:
        return config, "Stored credentials cannot be used: ENCRYPTION_KEY is not configured."
    except SecretDecryptionError:
        return config, "Stored credentials could not be decrypted (was ENCRYPTION_KEY changed?)."
    config.secret = (payload or {}).get("value")
    return config, None


def _snapshot(test_case: TestCase) -> SimpleNamespace:
    """Plain copy handed to worker threads (ORM objects stay on this thread)."""
    return SimpleNamespace(
        id=test_case.id,
        name=test_case.name,
        description=test_case.description,
        category=test_case.category,
        generation_reason=test_case.generation_reason,
        endpoint_path=test_case.endpoint_path,
        http_method=test_case.http_method,
        request_configuration=dict(test_case.request_configuration or {}),
        expected_results=dict(test_case.expected_results or {}),
    )


def _record(db: Session, run: TestRun, case: SimpleNamespace | None, case_id: int, outcome: ExecutionOutcome) -> None:
    db.add(
        TestResult(
            test_run_id=run.id,
            test_case_id=case_id if case is not None else None,
            status=outcome.status,
            test_name=case.name if case else f"Test case #{case_id} (no longer available)",
            http_method=case.http_method if case else None,
            endpoint_path=case.endpoint_path if case else None,
            request_details=outcome.request_details,
            response_details=outcome.response_details,
            assertion_results=outcome.assertions,
            error_message=outcome.error_message,
            duration=outcome.duration,
        )
    )
    counter = _COUNTER[outcome.status]
    setattr(run, counter, getattr(run, counter) + 1)
    db.commit()


def execute_run(
    session_factory: sessionmaker[Session],
    run_id: int,
    settings: Settings,
    resolver: Resolver | None = None,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Run a pending test run to completion. Safe to call from a background thread."""
    with session_factory() as db:
        run = db.get(TestRun, run_id)
        if run is None or run.status != "pending":
            return
        try:
            _execute(db, run, settings, resolver, transport)
        except Exception:  # never leave a run stuck in "running"
            logger.exception("Test run %s crashed", run_id)
            db.rollback()
            run = db.get(TestRun, run_id)
            if run is not None:
                run.status = "failed"
                run.error_message = "An unexpected error stopped this run. Results recorded so far were kept."
                run.completed_at = utcnow()
                db.commit()


def _execute(
    db: Session, run: TestRun, settings: Settings, resolver: Resolver | None, transport: httpx.BaseTransport | None
) -> None:
    started = time.monotonic()
    run.status = "running"
    run.started_at = utcnow()
    db.commit()

    project = db.get(Project, run.project_id)
    spec = db.get(APISpecification, run.specification_id) if run.specification_id else None
    if project is None:
        run.status = "failed"
        run.error_message = "The project was deleted."
        run.completed_at = utcnow()
        db.commit()
        return
    model = spec.parsed_content if spec else {}
    auth, auth_problem = _auth_config(project, settings)
    base_url = run.base_url or project.base_url

    # Re-check each selected test now: it may have been rejected or deleted since.
    pending: list[tuple[int, SimpleNamespace]] = []
    for case_id in run.test_case_ids:
        test_case = db.get(TestCase, case_id)
        if test_case is None or test_case.project_id != project.id:
            _record(db, run, None, case_id, ExecutionOutcome("SKIPPED", error_message="The test case was deleted."))
        elif test_case.review_status != "approved":
            _record(db, run, _snapshot(test_case), case_id,
                    ExecutionOutcome("SKIPPED", error_message="The test is no longer approved."))
        else:
            pending.append((case_id, _snapshot(test_case)))

    def run_one(case: SimpleNamespace) -> ExecutionOutcome:
        uses_auth = (case.request_configuration or {}).get("use_auth", True)
        if uses_auth and auth_problem:
            return ExecutionOutcome("SKIPPED", error_message=auth_problem)
        endpoint = find_endpoint(model, case.http_method, case.endpoint_path)
        return execute_test(case, base_url=base_url, auth=auth, endpoint=endpoint, client=client)

    limits = ClientLimits(settings.request_timeout_seconds, settings.max_response_size_bytes, settings.max_redirects)
    with SafeHttpClient(build_policy(settings, resolver), limits, transport) as client:
        with ThreadPoolExecutor(max_workers=settings.worker_concurrency, thread_name_prefix=f"run{run.id}") as pool:
            futures = {pool.submit(run_one, case): (case_id, case) for case_id, case in pending}
            for future in as_completed(futures):
                case_id, case = futures[future]
                try:
                    outcome = future.result()
                except TargetBlockedError as exc:  # defensive: execute_test classifies these itself
                    outcome = ExecutionOutcome("ERROR", error_message=f"Blocked: {exc}")
                except Exception as exc:
                    logger.exception("Test %s crashed in run %s", case_id, run.id)
                    outcome = ExecutionOutcome("ERROR", error_message=f"Internal error: {type(exc).__name__}.")
                _record(db, run, case, case_id, outcome)

    run.status = "completed"
    run.completed_at = utcnow()
    run.duration = round(time.monotonic() - started, 3)
    db.commit()
    logger.info(
        "Run %s completed: %s passed, %s failed, %s errors, %s skipped",
        run.id, run.passed_tests, run.failed_tests, run.error_tests, run.skipped_tests,
    )


# ---------------------------------------------------------------------- queries


def get_run(db: Session, project_id: int, run_id: int) -> TestRun | None:
    return db.scalar(select(TestRun).where(TestRun.id == run_id, TestRun.project_id == project_id))


# Run outcome filters for the history page, expressed in SQL so pagination stays exact.
_NOT_OK = TestRun.failed_tests + TestRun.error_tests
OUTCOME_FILTERS = {
    "PASSED": and_(TestRun.status == "completed", _NOT_OK == 0, TestRun.passed_tests > 0),
    "FAILED": and_(TestRun.status == "completed", _NOT_OK > 0),
    "SKIPPED": and_(TestRun.status == "completed", _NOT_OK == 0, TestRun.passed_tests == 0),
    "INCOMPLETE": TestRun.status.in_(("failed", "cancelled")),
    "RUNNING": TestRun.status.in_(ACTIVE_STATUSES),
}
HISTORY_PAGE_SIZE = 20
TREND_RUNS = 10


@dataclass
class RunPage:
    items: list[TestRun]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page))

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages


def list_runs(db: Session, project_id: int, limit: int = 50) -> list[TestRun]:
    return list(
        db.scalars(
            select(TestRun)
            .where(TestRun.project_id == project_id)
            .order_by(TestRun.started_at.desc(), TestRun.id.desc())
            .limit(limit)
        )
    )


def run_history(
    db: Session, project_id: int, page: int = 1, outcome: str = "", per_page: int = HISTORY_PAGE_SIZE
) -> RunPage:
    """One page of a project's runs, newest first, optionally filtered by outcome."""
    conditions = [TestRun.project_id == project_id]
    if outcome in OUTCOME_FILTERS:
        conditions.append(OUTCOME_FILTERS[outcome])
    total = db.scalar(select(func.count()).select_from(TestRun).where(*conditions)) or 0
    pages = max(1, math.ceil(total / per_page))
    page = min(max(page, 1), pages)
    items = list(
        db.scalars(
            select(TestRun)
            .where(*conditions)
            .order_by(TestRun.started_at.desc(), TestRun.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
    )
    return RunPage(items, total, page, per_page)


def pass_rate_trend(db: Session, project_id: int, limit: int = TREND_RUNS) -> list[dict[str, Any]]:
    """Pass rate of the last ``limit`` completed runs that executed tests, oldest first."""
    executed = TestRun.passed_tests + TestRun.failed_tests + TestRun.error_tests
    rows = db.execute(
        select(TestRun.id, TestRun.started_at, TestRun.passed_tests, executed)
        .where(TestRun.project_id == project_id, TestRun.status == "completed", executed > 0)
        .order_by(TestRun.started_at.desc(), TestRun.id.desc())
        .limit(limit)
    ).all()
    return [
        {"id": run_id, "started_at": started, "passed": passed, "executed": total,
         "pass_rate": round(100 * passed / total, 1)}
        for run_id, started, passed, total in reversed(rows)
    ]


def run_results(db: Session, run_id: int, status: str = "") -> list[TestResult]:
    query = select(TestResult).where(TestResult.test_run_id == run_id)
    if status in _COUNTER:
        query = query.where(TestResult.status == status)
    order = {"ERROR": 0, "FAILED": 1, "SKIPPED": 2, "PASSED": 3}
    return sorted(db.scalars(query), key=lambda r: (order.get(r.status, 9), r.id))


def get_result(db: Session, run_id: int, result_id: int) -> TestResult | None:
    return db.scalar(select(TestResult).where(TestResult.id == result_id, TestResult.test_run_id == run_id))


def result_summary(run: TestRun) -> dict[str, Any]:
    return {
        "passed": run.passed_tests,
        "failed": run.failed_tests,
        "error": run.error_tests,
        "skipped": run.skipped_tests,
        "remaining": max(run.total_tests - run.completed_tests, 0),
    }
