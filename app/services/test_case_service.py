"""Reviewing test cases: listing, editing (re-validated) and approve/reject decisions."""

import json
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Project, TestCase, TestGenerationJob
from app.models.test_case import REVIEW_STATUSES
from app.schemas.test_case import TEST_CATEGORIES, TestDefinition, format_validation_error
from app.services.specification_service import get_active_specification
from app.services.test_validation import validate_against_spec

MAX_BULK = 500


class TestCaseEditError(Exception):
    """An edit was rejected. ``errors`` are user-facing."""

    __test__ = False

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def list_test_cases(
    db: Session,
    project_id: int,
    status: str = "",
    category: str = "",
    endpoint: str = "",
    job_id: int | None = None,
) -> list[TestCase]:
    query = select(TestCase).where(TestCase.project_id == project_id)
    if status in REVIEW_STATUSES:
        query = query.where(TestCase.review_status == status)
    if category in TEST_CATEGORIES:
        query = query.where(TestCase.category == category)
    if endpoint and " " in endpoint:
        method, path = endpoint.split(" ", 1)
        query = query.where(TestCase.http_method == method, TestCase.endpoint_path == path)
    if job_id is not None:
        query = query.where(TestCase.generation_job_id == job_id)
    return list(db.scalars(query.order_by(TestCase.endpoint_path, TestCase.http_method, TestCase.id)))


def endpoint_choices(db: Session, project_id: int) -> list[str]:
    rows = db.execute(
        select(TestCase.http_method, TestCase.endpoint_path)
        .where(TestCase.project_id == project_id)
        .distinct()
        .order_by(TestCase.endpoint_path, TestCase.http_method)
    )
    return [f"{method} {path}" for method, path in rows]


def review_counts(db: Session, project_id: int) -> dict[str, int]:
    rows = db.execute(
        select(TestCase.review_status, func.count()).where(TestCase.project_id == project_id).group_by(TestCase.review_status)
    )
    counts = {status: 0 for status in REVIEW_STATUSES}
    counts.update(dict(rows.all()))
    return counts


def get_test_case(db: Session, project_id: int, test_case_id: int) -> TestCase | None:
    return db.scalar(select(TestCase).where(TestCase.id == test_case_id, TestCase.project_id == project_id))


def recent_jobs(db: Session, project_id: int, limit: int = 5) -> list[TestGenerationJob]:
    return list(
        db.scalars(
            select(TestGenerationJob)
            .where(TestGenerationJob.project_id == project_id)
            .order_by(TestGenerationJob.created_at.desc(), TestGenerationJob.id.desc())
            .limit(limit)
        )
    )


def get_job(db: Session, project_id: int, job_id: int) -> TestGenerationJob | None:
    return db.scalar(
        select(TestGenerationJob).where(TestGenerationJob.id == job_id, TestGenerationJob.project_id == project_id)
    )


def set_review_status(db: Session, test_case: TestCase, status: str) -> None:
    if status not in REVIEW_STATUSES:
        raise ValueError(f"Unknown review status {status!r}.")
    test_case.review_status = status
    db.commit()


def bulk_set_review_status(db: Session, project_id: int, ids: list[int], status: str) -> int:
    """Set the status of the given tests that belong to this project. Returns how many changed."""
    if status not in REVIEW_STATUSES:
        raise ValueError(f"Unknown review status {status!r}.")
    ids = list(dict.fromkeys(ids))[:MAX_BULK]
    if not ids:
        return 0
    tests = list(db.scalars(select(TestCase).where(TestCase.project_id == project_id, TestCase.id.in_(ids))))
    for test_case in tests:
        test_case.review_status = status
    db.commit()
    return len(tests)


def update_test_case(db: Session, project: Project, test_case: TestCase, data: dict[str, Any]) -> TestCase:
    """Apply an edit after the same validation AI-generated tests go through.

    The endpoint and method are fixed; everything else may change. The edit is
    checked against the project's *active* specification.
    """
    try:
        definition = TestDefinition(
            **data, endpoint_path=test_case.endpoint_path, http_method=test_case.http_method
        )
    except ValidationError as exc:
        raise TestCaseEditError([format_validation_error(exc, limit=10)]) from exc

    spec = get_active_specification(db, project.id)
    if spec is None:
        raise TestCaseEditError(["The project has no specification to validate this test against."])
    errors = validate_against_spec(definition, spec.parsed_content, project)
    if errors:
        raise TestCaseEditError(errors)

    signature = definition.signature()
    clash = db.scalar(
        select(TestCase.id).where(
            TestCase.project_id == project.id, TestCase.signature == signature, TestCase.id != test_case.id
        )
    )
    if clash is not None:
        raise TestCaseEditError([f"Another test (#{clash}) already makes exactly this request with these expectations."])

    test_case.name = definition.name
    test_case.description = definition.description
    test_case.category = definition.category
    test_case.generation_reason = definition.reason
    test_case.request_configuration = definition.request_configuration()
    test_case.expected_results = definition.expected_results()
    test_case.signature = signature
    test_case.specification_id = spec.id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise TestCaseEditError(["Another test already makes exactly this request with these expectations."]) from exc
    db.refresh(test_case)
    return test_case


# ---------------------------------------------------------------------- edit form


def _parse_pairs(text: str, separator: str, what: str, errors: list[str]) -> list[dict[str, str]]:
    pairs = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        name, found, value = line.partition(separator)
        if not found or not name.strip():
            errors.append(f"{what}, line {number}: expected name{separator}value.")
            continue
        pairs.append({"name": name.strip(), "value": value.strip()})
    return pairs


def form_to_data(form: dict[str, str]) -> dict[str, Any]:
    """Turn the edit form's text fields into TestDefinition input. Raises TestCaseEditError."""
    errors: list[str] = []
    data: dict[str, Any] = {
        "name": form.get("name", ""),
        "description": form.get("description", ""),
        "category": form.get("category", ""),
        "reason": form.get("reason", ""),
        "use_auth": form.get("use_auth") == "on",
        "path_params": _parse_pairs(form.get("path_params", ""), "=", "Path parameters", errors),
        "query_params": _parse_pairs(form.get("query_params", ""), "=", "Query parameters", errors),
        "headers": _parse_pairs(form.get("headers", ""), ":", "Headers", errors),
    }

    kind = form.get("body_kind", "none")
    body_text = form.get("body_text", "")
    content_type = form.get("content_type", "").strip() or "application/json"
    if kind == "json":
        try:
            data["body"] = {"kind": "json", "json_value": json.loads(body_text), "content_type": content_type}
        except json.JSONDecodeError as exc:
            errors.append(f"Body is not valid JSON ({exc.msg} at line {exc.lineno}). Use 'raw' for malformed bodies.")
    elif kind == "raw":
        data["body"] = {"kind": "raw", "raw_text": body_text, "content_type": content_type}
    elif kind == "none":
        data["body"] = None
    else:
        errors.append("Body type must be none, json or raw.")

    codes = []
    for part in form.get("expected_status_codes", "").replace(",", " ").split():
        if part.isdigit():
            codes.append(int(part))
        else:
            errors.append(f"Expected status code {part!r} is not a number.")
    data["expected_status_codes"] = codes

    conditions_text = form.get("expected_conditions", "").strip()
    if conditions_text:
        try:
            conditions = json.loads(conditions_text)
            if not isinstance(conditions, list):
                raise ValueError
            data["expected_conditions"] = conditions
        except (json.JSONDecodeError, ValueError):
            errors.append('Expected conditions must be a JSON list, e.g. [{"type": "json_path_exists", "path": "$.id"}].')
    else:
        data["expected_conditions"] = []

    if errors:
        raise TestCaseEditError(errors)
    return data


def form_values(test_case: TestCase) -> dict[str, str]:
    """Pre-fill the edit form from a stored test."""
    request = test_case.request_configuration or {}
    expected = test_case.expected_results or {}
    body = request.get("body")
    return {
        "name": test_case.name,
        "description": test_case.description,
        "category": test_case.category,
        "reason": test_case.generation_reason,
        "use_auth": "on" if request.get("use_auth", True) else "",
        "path_params": "\n".join(f"{p['name']}={p['value']}" for p in request.get("path_params", [])),
        "query_params": "\n".join(f"{p['name']}={p['value']}" for p in request.get("query_params", [])),
        "headers": "\n".join(f"{h['name']}: {h['value']}" for h in request.get("headers", [])),
        "body_kind": body["kind"] if body else "none",
        "body_text": "" if not body else (
            json.dumps(body.get("json_value"), indent=2, ensure_ascii=False) if body["kind"] == "json" else body.get("raw_text", "")
        ),
        "content_type": body.get("content_type", "") if body else "",
        "expected_status_codes": ", ".join(str(c) for c in expected.get("status_codes", [])),
        "expected_conditions": json.dumps(expected.get("conditions", []), indent=2, ensure_ascii=False),
    }
