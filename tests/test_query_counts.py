"""Page query counts stay constant as data grows (no N+1 queries)."""

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import TestResult
from tests.run_fixtures import add_test, make_project, seed_run


@contextmanager
def count_queries(engine):
    statements: list[str] = []

    def before(_conn, _cursor, statement, *_args):  # type: ignore[no-untyped-def]
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _grow(db: Session, settings, n: int, offset: int) -> int:
    """Add n projects, each with a test, a run of 3 results; return the first project's id."""
    first = None
    for i in range(offset, offset + n):
        project, spec = make_project(db, settings, name=f"P{i}")
        add_test(db, project, spec)
        add_test(db, project, spec, name=f"Other {i}", path_params=[{"name": "petId", "value": "2"}])
        seed_run(db, project, ["PASSED", "FAILED", "ERROR"])
        first = first or project.id
    return first


PAGES = [
    "/",
    "/projects",
    "/projects/{p}",
    "/projects/{p}/runs",
    "/projects/{p}/runs/{r}",
    "/projects/{p}/test-cases",
    "/projects/{p}/runs/new",
    "/projects/{p}/specifications",
    "/projects/{p}/endpoints",
]


@pytest.mark.parametrize("page", PAGES)
def test_query_count_does_not_grow_with_data(app, client: TestClient, db: Session, settings, page: str) -> None:
    project_id = _grow(db, settings, 2, 0)
    run_id = db.query(TestResult.test_run_id).first()[0]
    url = page.format(p=project_id, r=run_id)
    client.get(url)  # warm up the session cookie
    with count_queries(app.state.engine) as small:
        assert client.get(url).status_code == 200
    _grow(db, settings, 6, 10)
    # More runs, results and tests in the same project too.
    project = db.get(type(db.get(TestResult, 1).test_run.project), project_id)
    for i in range(5):
        seed_run(db, project, ["PASSED", "FAILED"] * 3)
        add_test(db, project, None, name=f"Extra {i}", path_params=[{"name": "petId", "value": str(10 + i)}])
    with count_queries(app.state.engine) as large:
        assert client.get(url).status_code == 200
    assert len(large) == len(small), f"{page}: {len(small)} -> {len(large)} queries\n" + "\n".join(large)
    assert len(small) <= 15, f"{page}: {len(small)} queries"


@pytest.mark.parametrize(
    ("query", "index"),
    [
        ("SELECT status, count(*) FROM test_results GROUP BY status", "COVERING INDEX ix_test_results_status"),
        ("SELECT * FROM test_results WHERE test_run_id = 1 AND status = 'FAILED'", "ix_test_results_run_status"),
        ("SELECT * FROM test_runs ORDER BY started_at DESC, id DESC LIMIT 10", "ix_test_runs_started"),
        ("SELECT * FROM test_runs WHERE project_id = 1 ORDER BY started_at DESC LIMIT 20", "ix_test_runs_project_started"),
        ("SELECT * FROM test_runs WHERE project_id = 1 AND status IN ('pending', 'running')",
         "ux_test_runs_one_active_per_project"),
        ("SELECT * FROM test_cases WHERE project_id = 1 AND review_status = 'approved'", "ix_test_cases_project_review"),
    ],
)
def test_hot_queries_use_indexes(db: Session, query: str, index: str) -> None:
    from sqlalchemy import text

    plan = " | ".join(row[3] for row in db.execute(text("EXPLAIN QUERY PLAN " + query)))
    assert index in plan, plan
