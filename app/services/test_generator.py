"""AI test generation: job creation, batching, validation and storage.

Flow for one job:

1. ``create_job`` validates the request (active specification, selected
   endpoints, categories, limits) and stores a pending job.
2. ``run_generation_job`` (run in the background) splits the endpoints into small
   batches and sends each batch to the AI separately.
3. Every returned test goes through the same pipeline: shape check
   (``AIGeneratedTest``) -> canonical validation (``TestDefinition``) ->
   specification checks -> batch scope, category and limit checks -> duplicate
   check. Problems reject that single test with a reason; they never fail the
   batch.
4. Accepted tests are stored as ``pending`` review. The job records progress
   and a per-batch report after every batch, so partial results survive.

AI output never reaches the execution engine directly: only stored tests that a
person approves are ever run (Phase 4).
"""

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import utcnow
from app.models import APISpecification, Project, TestCase, TestGenerationJob
from app.schemas.test_case import (
    GENERATION_RESPONSE_SCHEMA,
    TEST_CATEGORIES,
    AIGeneratedTest,
    TestDefinition,
    format_validation_error,
)
from app.services.ai_service import AIProvider, AIProviderError, AIResponseError
from app.services.test_prompts import SYSTEM_PROMPT, build_batch_prompt
from app.services.test_validation import validate_against_spec

logger = logging.getLogger(__name__)

MAX_REPORT_ITEMS = 50  # rejected/duplicate entries kept per batch
MAX_NOTES = 1000


class GenerationRequestError(Exception):
    """The generation request is invalid. ``errors`` are user-facing."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def endpoint_key(endpoint: dict[str, Any]) -> str:
    return f"{endpoint['method']} {endpoint['path']}"


def make_batches(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


# ---------------------------------------------------------------------- job creation


def active_job(db: Session, project_id: int) -> TestGenerationJob | None:
    return db.scalar(
        select(TestGenerationJob)
        .where(TestGenerationJob.project_id == project_id, TestGenerationJob.status.in_(("pending", "running")))
        .limit(1)
    )


def create_job(
    db: Session,
    project: Project,
    spec: APISpecification | None,
    endpoint_keys: list[str],
    categories: list[str],
    max_tests_per_endpoint: int,
    settings: Settings,
) -> TestGenerationJob:
    errors: list[str] = []
    if spec is None:
        raise GenerationRequestError(["Upload an OpenAPI specification before generating tests."])
    if active_job(db, project.id) is not None:
        raise GenerationRequestError(["A generation job is already running for this project. Wait for it to finish."])

    available = {endpoint_key(e): e for e in spec.parsed_content.get("endpoints", [])}
    selected = list(dict.fromkeys(k.strip() for k in endpoint_keys if k.strip()))
    unknown = [k for k in selected if k not in available]
    if unknown:
        errors.append(f"Unknown endpoint(s) for the active specification: {', '.join(unknown[:5])}.")
    if not selected:
        errors.append("Select at least one endpoint.")
    if len(selected) > settings.generation_max_endpoints_per_job:
        errors.append(f"Select at most {settings.generation_max_endpoints_per_job} endpoints per generation job.")

    chosen_categories = [c for c in TEST_CATEGORIES if c in set(categories)]
    if not chosen_categories or len(set(categories) - set(TEST_CATEGORIES)) > 0:
        errors.append("Choose one or more categories: positive, negative, edge_case.")
    if not 1 <= max_tests_per_endpoint <= settings.generation_max_tests_per_endpoint:
        errors.append(f"Tests per endpoint must be between 1 and {settings.generation_max_tests_per_endpoint}.")
    if errors:
        raise GenerationRequestError(errors)

    job = TestGenerationJob(
        project_id=project.id,
        specification_id=spec.id,
        status="pending",
        endpoints=[[available[k]["method"], available[k]["path"]] for k in selected],
        categories=chosen_categories,
        max_tests_per_endpoint=max_tests_per_endpoint,
        batches_total=len(make_batches(selected, settings.generation_endpoints_per_batch)),
        report=[],
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def mark_interrupted_jobs(db: Session) -> int:
    """Fail jobs left pending/running by a previous process (e.g. after a restart)."""
    jobs = list(db.scalars(select(TestGenerationJob).where(TestGenerationJob.status.in_(("pending", "running")))))
    for job in jobs:
        job.status = "failed"
        job.error_message = "Interrupted: the application stopped before this job finished. Start a new job."
        job.completed_at = utcnow()
    db.commit()
    return len(jobs)


# ---------------------------------------------------------------------- response processing


@dataclass
class BatchOutcome:
    accepted: list[TestDefinition] = field(default_factory=list)
    rejected: list[dict[str, str]] = field(default_factory=list)
    duplicates: list[dict[str, str]] = field(default_factory=list)
    notes: str = ""


def _label(item: Any) -> tuple[str, str]:
    """Best-effort name and endpoint of a raw AI item, for rejection reports."""
    if not isinstance(item, dict):
        return "(not an object)", ""
    name = item.get("name") if isinstance(item.get("name"), str) else "(unnamed)"
    method = item.get("http_method") if isinstance(item.get("http_method"), str) else "?"
    path = item.get("endpoint_path") if isinstance(item.get("endpoint_path"), str) else "?"
    return name[:200], f"{method} {path}"[:300]


def process_ai_response(
    raw: dict[str, Any],
    batch_endpoints: list[dict[str, Any]],
    model: dict[str, Any],
    project: Project,
    categories: list[str],
    max_tests_per_endpoint: int,
    known_signatures: set[str],
    remaining_budget: int,
) -> BatchOutcome:
    """Validate one batch of AI output. Never raises for bad items; reports them instead.

    Raises AIResponseError only when the response as a whole is unusable.
    """
    tests = raw.get("tests")
    if not isinstance(tests, list):
        raise AIResponseError("The AI response did not contain a list of tests.")

    outcome = BatchOutcome(notes=str(raw.get("notes", ""))[:MAX_NOTES])
    in_batch = {endpoint_key(e) for e in batch_endpoints}
    per_endpoint: Counter[str] = Counter()
    # Hard bound on the work one response can cause.
    max_items = max_tests_per_endpoint * len(batch_endpoints) * 2

    for index, item in enumerate(tests):
        name, where = _label(item)

        def reject(reason: str) -> None:
            outcome.rejected.append({"name": name, "endpoint": where, "reason": reason})

        if index >= max_items:
            reject("The AI returned more tests than requested; extra tests were ignored.")
            continue
        try:
            definition = AIGeneratedTest.model_validate(item).to_definition()
        except ValidationError as exc:
            reject("Incomplete or malformed test: " + format_validation_error(exc))
            continue
        except ValueError as exc:
            reject(str(exc))
            continue

        key = f"{definition.http_method} {definition.endpoint_path}"
        if key not in in_batch:
            reject("The test targets an endpoint that was not requested in this batch.")
            continue
        if definition.category not in categories:
            reject(f"Category '{definition.category}' was not requested.")
            continue
        spec_errors = validate_against_spec(definition, model, project)
        if spec_errors:
            reject(" ".join(spec_errors))
            continue
        if per_endpoint[key] >= max_tests_per_endpoint:
            reject(f"More than {max_tests_per_endpoint} tests for this endpoint.")
            continue
        signature = definition.signature()
        if signature in known_signatures:
            outcome.duplicates.append({"name": definition.name, "endpoint": key})
            continue
        if len(outcome.accepted) >= remaining_budget:
            reject("The job's total test limit was reached.")
            continue

        known_signatures.add(signature)
        per_endpoint[key] += 1
        outcome.accepted.append(definition)
    return outcome


def store_test(
    db: Session, project_id: int, definition: TestDefinition, spec_id: int | None, job_id: int | None, source: str = "ai"
) -> TestCase | None:
    """Insert one pending test. Returns None if an identical test already exists."""
    test_case = TestCase(
        project_id=project_id,
        endpoint_path=definition.endpoint_path,
        http_method=definition.http_method,
        name=definition.name,
        description=definition.description,
        category=definition.category,
        request_configuration=definition.request_configuration(),
        expected_results=definition.expected_results(),
        generation_source=source,
        generation_reason=definition.reason,
        review_status="pending",
        signature=definition.signature(),
        specification_id=spec_id,
        generation_job_id=job_id,
    )
    db.add(test_case)
    try:
        db.commit()  # one commit per test: a conflict never discards other tests
    except IntegrityError:  # signature taken by a concurrent edit or job
        db.rollback()
        return None
    return test_case


# ---------------------------------------------------------------------- job runner


def run_generation_job(
    session_factory: sessionmaker[Session], provider: AIProvider, job_id: int, settings: Settings
) -> None:
    """Process a pending job to completion. Safe to run in a background thread."""
    with session_factory() as db:
        job = db.get(TestGenerationJob, job_id)
        if job is None or job.status != "pending":
            return
        try:
            _run(db, provider, job, settings)
        except Exception:  # never leave a job stuck in "running"
            logger.exception("Test generation job %s crashed", job_id)
            db.rollback()
            job = db.get(TestGenerationJob, job_id)
            if job is not None:
                job.status = "failed"
                job.error_message = "An unexpected error stopped this job. Tests generated so far were kept."
                job.completed_at = utcnow()
                db.commit()


def _run(db: Session, provider: AIProvider, job: TestGenerationJob, settings: Settings) -> None:
    job.status = "running"
    job.started_at = utcnow()
    db.commit()

    project = db.get(Project, job.project_id)
    spec = db.get(APISpecification, job.specification_id) if job.specification_id else None
    if project is None or spec is None:
        job.status = "failed"
        job.error_message = "The project or its specification was deleted."
        job.completed_at = utcnow()
        db.commit()
        return

    model = spec.parsed_content
    by_key = {endpoint_key(e): e for e in model.get("endpoints", [])}
    endpoints = [by_key[f"{m} {p}"] for m, p in job.endpoints if f"{m} {p}" in by_key]
    batches = make_batches(endpoints, settings.generation_endpoints_per_batch)
    job.batches_total = len(batches)

    known = set(
        db.scalars(select(TestCase.signature).where(TestCase.project_id == project.id, TestCase.signature.is_not(None)))
    )
    report: list[dict[str, Any]] = []
    succeeded = 0

    for number, batch in enumerate(batches, start=1):
        entry: dict[str, Any] = {
            "batch": number,
            "endpoints": [endpoint_key(e) for e in batch],
            "status": "ok",
            "error": None,
            "created": 0,
            "rejected": [],
            "duplicates": [],
            "notes": "",
        }
        remaining = settings.generation_max_tests_per_job - job.tests_created
        if remaining <= 0:
            entry.update(status="skipped", error="The job's total test limit was reached.")
        else:
            prompt = build_batch_prompt(model, batch, job.categories, job.max_tests_per_endpoint)
            try:
                raw = provider.complete_json(SYSTEM_PROMPT, prompt, GENERATION_RESPONSE_SCHEMA)
                outcome = process_ai_response(
                    raw, batch, model, project, job.categories, job.max_tests_per_endpoint, known, remaining
                )
            except (AIProviderError, AIResponseError) as exc:
                entry.update(status="error", error=str(exc))
            else:
                succeeded += 1
                for definition in outcome.accepted:
                    if store_test(db, project.id, definition, spec.id, job.id) is None:
                        where = f"{definition.http_method} {definition.endpoint_path}"
                        outcome.duplicates.append({"name": definition.name, "endpoint": where})
                    else:
                        entry["created"] += 1
                entry.update(
                    rejected=outcome.rejected[:MAX_REPORT_ITEMS],
                    duplicates=outcome.duplicates[:MAX_REPORT_ITEMS],
                    notes=outcome.notes,
                )
                job.tests_created += entry["created"]
                job.tests_rejected += len(outcome.rejected)
                job.tests_duplicate += len(outcome.duplicates)

        report.append(entry)
        job.report = list(report)  # new list so SQLAlchemy sees the JSON change
        job.batches_done = number
        db.commit()  # progress and tests so far survive later failures

    attempted = sum(1 for e in report if e["status"] != "skipped")
    job.status = "completed" if succeeded or attempted == 0 else "failed"
    if job.status == "failed":
        job.error_message = "Every batch failed. " + (report[0]["error"] or "")
    job.completed_at = utcnow()
    db.commit()
