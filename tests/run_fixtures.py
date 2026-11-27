"""Builders for test-run tests: a project with the sample spec and approved tests."""

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import SecretBox
from app.models import APISpecification, Project, TestCase
from app.schemas.test_case import TestDefinition
from app.services import secrets_service, specification_service
from app.services.test_generator import store_test

SAMPLE = (Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml").read_bytes()


def engine_settings(settings: Settings, **updates: Any) -> Settings:
    values = {"allowed_target_hosts": "api.example.com", "worker_concurrency": 2, "request_timeout_seconds": 5.0}
    values.update(updates)
    return settings.model_copy(update=values)


def make_project(
    db: Session,
    settings: Settings,
    *,
    name: str = "Pets",
    base_url: str = "https://api.example.com/v1",
    auth_type: str = "none",
    auth_settings: dict[str, Any] | None = None,
    secret: str | None = None,
) -> tuple[Project, APISpecification]:
    project = Project(name=name, base_url=base_url, auth_type=auth_type, auth_settings=auth_settings or {})
    db.add(project)
    db.commit()
    if secret is not None:
        secrets_service.store_credentials(db, SecretBox(settings.encryption_key.get_secret_value()), project, {"value": secret})
        db.commit()
    spec = specification_service.import_specification(db, project, "petstore.yaml", SAMPLE, 5 * 1024 * 1024)
    return project, spec


def add_test(db: Session, project: Project, spec: APISpecification | None, approve: bool = True, **overrides: Any) -> TestCase:
    data: dict[str, Any] = {
        "name": "Get pet 1",
        "category": "positive",
        "endpoint_path": "/pets/{petId}",
        "http_method": "GET",
        "path_params": [{"name": "petId", "value": "1"}],
        "expected_status_codes": [200],
        "expected_conditions": [{"type": "json_path_equals", "path": "$.name", "value": "Rex"}],
    }
    data.update(overrides)
    test_case = store_test(db, project.id, TestDefinition(**data), spec.id if spec else None, None, source="manual")
    assert test_case is not None, "duplicate test definition in fixture"
    if approve:
        test_case.review_status = "approved"
        db.commit()
    return test_case
