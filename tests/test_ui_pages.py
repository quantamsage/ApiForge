"""The twelve required pages render with consistent navigation, empty states and safe actions."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AIAnalysis, TestResult
from tests.run_fixtures import add_test, make_project, seed_run


@pytest.fixture
def world(db: Session, settings) -> dict[str, int]:
    project, spec = make_project(db, settings)
    case = add_test(db, project, spec)
    run = seed_run(db, project, ["PASSED", "FAILED"])
    failed = db.scalar(select(TestResult).where(TestResult.test_run_id == run.id, TestResult.status == "FAILED"))
    db.add(AIAnalysis(test_result_id=failed.id, analysis="Pet 1 is missing.", suggested_actions=["Seed pet 1"]))
    db.commit()
    return {"p": project.id, "spec": spec.id, "case": case.id, "run": run.id, "result": failed.id}


# The application's required pages, in the order the product brief lists them.
REQUIRED_PAGES = [
    ("Dashboard", "/", None),
    ("Projects list", "/projects", None),
    ("Create project", "/projects/new", None),
    ("Project details", "/projects/{p}", "overview"),
    ("Upload OpenAPI specification", "/projects/{p}/specifications", "specifications"),
    ("API endpoint explorer", "/projects/{p}/endpoints", "endpoints"),
    ("Generated test cases", "/projects/{p}/test-cases", "test-cases"),
    ("Test case review", "/projects/{p}/test-cases/{case}", "test-cases"),
    ("Test execution", "/projects/{p}/runs/new", "run"),
    ("Test run details", "/projects/{p}/runs/{run}", "runs"),
    ("Individual test result", "/projects/{p}/runs/{run}/results/{result}", "runs"),
    ("AI failure analysis", "/projects/{p}/runs/{run}/results/{result}#analysis", "runs"),
]


@pytest.mark.parametrize(("title", "url", "section"), REQUIRED_PAGES, ids=[p[0] for p in REQUIRED_PAGES])
def test_required_page_has_consistent_navigation(client: TestClient, world, title: str, url: str, section) -> None:
    html = client.get(url.format(**world)).text
    assert '<nav class="topnav">' in html and 'href="/projects/new"' in html  # global navigation
    project_nav = re.search(r'<nav class="project-nav".*?</nav>', html, re.S)
    if section is None:
        assert project_nav is None
        return
    assert project_nav, f"{title}: no project navigation"
    active = re.findall(r'<a href="([^"]+)" class="active" aria-current="page">', project_nav.group(0))
    assert len(active) == 1, f"{title}: {active}"
    assert "Pet" in project_nav.group(0) or "Pets" in project_nav.group(0)


def test_failure_analysis_section_is_shown(client: TestClient, world) -> None:
    html = client.get("/projects/{p}/runs/{run}/results/{result}".format(**world)).text
    assert 'id="analysis"' in html and "Pet 1 is missing." in html and "Seed pet 1" in html


def test_empty_states_guide_the_next_step(client: TestClient, db: Session, settings) -> None:
    assert "Create a project" in client.get("/").text
    assert "empty-state" in client.get("/projects").text
    project, _ = make_project(db, settings, name="Empty")
    p = f"/projects/{project.id}"
    assert "No test runs yet" in client.get(p).text
    assert "empty-state" in client.get(f"{p}/test-cases").text
    assert "no approved tests" in client.get(f"{p}/runs/new").text
    assert "No test runs yet" in client.get(f"{p}/runs").text


def test_destructive_and_slow_actions_are_guarded(client: TestClient, world) -> None:
    detail = client.get("/projects/{p}".format(**world)).text
    assert re.search(r'action="/projects/\d+/delete"[^>]*data-confirm="Delete this project', detail)
    assert 'data-busy-label' in client.get("/projects/{p}/runs/new".format(**world)).text
    assert 'data-busy-label' in client.get("/projects/{p}/specifications".format(**world)).text
    assert 'data-busy-label' in client.get("/projects/{p}/test-cases/generate".format(**world)).text


def test_running_run_shows_progress_and_refreshes(client: TestClient, db: Session, settings) -> None:
    project, _ = make_project(db, settings, name="Busy")
    run = seed_run(db, project, ["PASSED"], status="running")
    run.total_tests = 4
    db.commit()
    html = client.get(f"/projects/{project.id}/runs/{run.id}").text
    assert '<meta http-equiv="refresh"' in html
    assert re.search(r'<progress class="progress"[^>]*value="25"', html)


def test_phone_layout_rules_exist(client: TestClient) -> None:
    css = client.get("/static/css/style.css").text
    assert "@media (max-width: 600px)" in css
    assert ".table-wrap { overflow-x: auto;" in css  # wide tables scroll inside their box, not the page
    assert 'name="viewport" content="width=device-width, initial-scale=1"' in client.get("/").text
