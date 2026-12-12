"""Route-table driven checks: CSRF on every POST and project isolation on every project route.

These tests enumerate ``app.routes`` instead of listing URLs by hand, so a new
route that forgets CSRF protection or project scoping fails here.
"""

import re

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.dependencies import get_project_or_404
from app.models import AIAnalysis, APISpecification, Project, TestCase, TestGenerationJob, TestResult, TestRun
from app.web import verify_csrf
from tests.conftest import csrf
from tests.run_fixtures import add_test, make_project, seed_run

try:  # FastAPI 0.164+
    from fastapi.routing import iter_route_contexts
except ImportError:  # older FastAPI lists every route directly in app.routes
    iter_route_contexts = None

_PARAM_RE = re.compile(r"\{(\w+)\}")
# Every path parameter used by the app must be listed here (a new one fails the test).
KNOWN_PARAMS = {"project_id", "spec_id", "test_case_id", "job_id", "run_id", "result_id"}


def _api_routes(app: FastAPI) -> list:
    """Every API route with its effective path, methods and dependencies.

    FastAPI 0.164+ keeps each included router as one wrapper entry in app.routes, so
    walking app.routes alone finds none of the app's own routes. iter_route_contexts
    flattens the wrappers. The length check stops every test below from passing
    vacuously if the route table is ever read wrongly again.
    """
    entries = iter_route_contexts(app.routes) if iter_route_contexts else app.routes
    routes = [r for r in entries if isinstance(getattr(r, "original_route", r), APIRoute)]
    assert len(routes) >= 26, f"route table looks incomplete: {[r.path for r in routes]}"
    return routes


def _routes(app: FastAPI, method: str) -> list:
    return [r for r in _api_routes(app) if method in r.methods]


def _depends_on(route, call) -> bool:  # type: ignore[no-untyped-def]
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        if dep.call is call:
            return True
        stack.extend(dep.dependencies)
    return False


def _world(db: Session, settings) -> dict[str, dict[str, int]]:
    """Two projects, each with a spec, test case, generation job, run and result."""
    world = {}
    for name in ("Alpha", "Beta"):
        project, spec = make_project(db, settings, name=name)
        case = add_test(db, project, spec)
        job = TestGenerationJob(project_id=project.id, specification_id=spec.id, status="completed")
        db.add(job)
        run = seed_run(db, project, ["FAILED"])
        result = db.scalar(select(TestResult).where(TestResult.test_run_id == run.id))
        db.commit()
        world[name] = {
            "project_id": project.id, "spec_id": spec.id, "test_case_id": case.id,
            "job_id": job.id, "run_id": run.id, "result_id": result.id,
        }
    return world


def _fill(path: str, ids: dict[str, int]) -> str:
    return _PARAM_RE.sub(lambda m: str(ids[m.group(1)]), path)


def _snapshot(db: Session) -> tuple:
    db.expire_all()
    counts = tuple(
        db.scalar(select(func.count()).select_from(model))
        for model in (Project, APISpecification, TestCase, TestGenerationJob, TestRun, TestResult, AIAnalysis)
    )
    reviews = tuple(db.scalars(select(TestCase.review_status).order_by(TestCase.id)))
    names = tuple(db.scalars(select(Project.name).order_by(Project.id)))
    return counts, reviews, names


def test_route_table_only_uses_known_path_parameters(app: FastAPI) -> None:
    for route in _api_routes(app):
        unknown = set(_PARAM_RE.findall(route.path)) - KNOWN_PARAMS
        assert not unknown, f"{route.path}: add {unknown} to KNOWN_PARAMS and to the fixtures"


def test_every_post_route_requires_csrf(app: FastAPI) -> None:
    posts = _routes(app, "POST")
    assert len(posts) >= 9  # sanity: the table was actually read
    missing = [r.path for r in posts if not _depends_on(r, verify_csrf)]
    assert missing == [], f"POST routes without CSRF protection: {missing}"
    # No state-changing verbs other than POST are exposed.
    for verb in ("PUT", "PATCH", "DELETE"):
        assert _routes(app, verb) == []


def test_every_post_route_rejects_missing_or_wrong_tokens(app: FastAPI, client: TestClient, db: Session, settings) -> None:
    ids = _world(db, settings)["Alpha"]
    csrf(client)  # establish a session with a real token
    before = _snapshot(db)
    for route in _routes(app, "POST"):
        url = _fill(route.path, ids)
        for data in ({}, {"csrf_token": "forged-token"}, {"csrf_token": ""}):
            response = client.post(url, data={**data, "action": "approve", "name": "x"}, follow_redirects=False)
            assert response.status_code == 403, f"POST {route.path} with {data} returned {response.status_code}"
        # Multipart (the upload form's encoding) is rejected the same way.
        response = client.post(url, files={"file": ("a.json", b"{}")}, follow_redirects=False)
        assert response.status_code == 403, f"multipart POST {route.path} returned {response.status_code}"
    assert _snapshot(db) == before, "a rejected request changed data"


def test_every_project_route_is_scoped_to_its_project(app: FastAPI) -> None:
    for route in _api_routes(app):
        if "{project_id}" in route.path:
            assert _depends_on(route, get_project_or_404), f"{route.path} does not load the project"


def test_child_ids_from_another_project_are_rejected(app: FastAPI, client: TestClient, db: Session, settings) -> None:
    world = _world(db, settings)
    alpha, beta = world["Alpha"], world["Beta"]
    token = csrf(client)
    before = _snapshot(db)
    checked = 0
    for route in _api_routes(app):
        params = set(_PARAM_RE.findall(route.path)) - {"project_id"}
        if not params:
            continue
        # Beta's project with Alpha's child objects: must look like they do not exist.
        url = _fill(route.path, {**alpha, "project_id": beta["project_id"]})
        for method in route.methods & {"GET", "POST"}:
            data = {"csrf_token": token, "action": "approve", "name": "Hijacked", "category": "positive",
                    "expected_status_codes": "200"}
            response = client.request(method, url, data=data if method == "POST" else None, follow_redirects=False)
            assert response.status_code == 404, f"{method} {route.path} leaked across projects ({response.status_code})"
            checked += 1
        # And the same URL with the right project works (proves the fixture IDs are valid).
        if "GET" in route.methods:
            assert client.get(_fill(route.path, alpha)).status_code == 200, route.path
    assert checked >= 8
    assert _snapshot(db) == before


def test_bulk_review_and_run_start_ignore_foreign_test_ids(client: TestClient, db: Session, settings) -> None:
    world = _world(db, settings)
    alpha, beta = world["Alpha"], world["Beta"]
    token = csrf(client)
    before = _snapshot(db)
    response = client.post(
        f"/projects/{beta['project_id']}/test-cases/bulk-review",
        data={"csrf_token": token, "action": "reject", "ids": [alpha["test_case_id"]]},
        follow_redirects=False,
    )
    assert response.status_code == 303
    response = client.post(
        f"/projects/{beta['project_id']}/runs", data={"csrf_token": token, "test_ids": [alpha["test_case_id"]]}
    )
    assert response.status_code == 400 and "Only approved tests of this project" in response.text
    assert _snapshot(db) == before


@pytest.mark.parametrize("bad_id", ["0", "-1", "99999999", "abc", "1.5"])
def test_malformed_and_missing_ids_never_crash(client: TestClient, db: Session, settings, bad_id: str) -> None:
    project_id = _world(db, settings)["Alpha"]["project_id"]
    for path in (f"/projects/{bad_id}", f"/projects/{project_id}/runs/{bad_id}",
                 f"/projects/{project_id}/test-cases/{bad_id}", f"/projects/{project_id}/specifications/{bad_id}"):
        assert client.get(path).status_code in (400, 404), path
