"""Project run history: pagination, outcome filters and the pass-rate trend."""

import re
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.database import utcnow
from app.services import test_runner
from tests.run_fixtures import make_project, seed_run


def _seed_many(db: Session, project, n: int) -> list[int]:
    start = utcnow() - timedelta(days=1)
    ids = []
    for i in range(n):
        statuses = ["PASSED", "FAILED"] if i % 3 == 0 else ["PASSED", "PASSED"]
        ids.append(seed_run(db, project, statuses, started_at=start + timedelta(minutes=i)).id)
    return ids


def test_pagination_is_newest_first_and_exact(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    ids = _seed_many(db, project, 45)
    first = test_runner.run_history(db, project.id, page=1)
    assert first.total == 45 and first.pages == 3
    assert [r.id for r in first.items] == ids[::-1][:20]
    last = test_runner.run_history(db, project.id, page=3)
    assert [r.id for r in last.items] == ids[::-1][40:]
    assert last.has_previous and not last.has_next
    # Out-of-range pages clamp to the last page.
    assert test_runner.run_history(db, project.id, page=99).page == 3


def test_outcome_filters(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    passed = seed_run(db, project, ["PASSED"])
    failed = seed_run(db, project, ["PASSED", "FAILED"])
    errored = seed_run(db, project, ["ERROR"])
    skipped = seed_run(db, project, ["SKIPPED"])
    incomplete = seed_run(db, project, ["PASSED"], status="failed")
    running = seed_run(db, project, [], status="running")

    def ids(outcome: str) -> set[int]:
        return {r.id for r in test_runner.run_history(db, project.id, outcome=outcome).items}

    assert ids("PASSED") == {passed.id}
    assert ids("FAILED") == {failed.id, errored.id}
    assert ids("SKIPPED") == {skipped.id}
    assert ids("INCOMPLETE") == {incomplete.id}
    assert ids("RUNNING") == {running.id}
    assert len(ids("")) == 6 and ids("bogus") == ids("")


def test_history_is_scoped_to_project(db: Session, settings) -> None:
    pets, _ = make_project(db, settings, name="Pets")
    shop, _ = make_project(db, settings, name="Shop")
    seed_run(db, pets, ["PASSED"])
    other = seed_run(db, shop, ["FAILED"])
    assert other.id not in {r.id for r in test_runner.run_history(db, pets.id).items}


def test_trend_uses_last_completed_runs_oldest_first(db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    start = utcnow() - timedelta(hours=1)
    runs = [seed_run(db, project, ["PASSED"] * (i + 1) + ["FAILED"], started_at=start + timedelta(minutes=i)) for i in range(12)]
    seed_run(db, project, ["SKIPPED"], started_at=start + timedelta(minutes=30))  # nothing executed
    seed_run(db, project, ["PASSED"], status="failed", started_at=start + timedelta(minutes=31))  # incomplete
    trend = test_runner.pass_rate_trend(db, project.id)
    assert [p["id"] for p in trend] == [r.id for r in runs[2:]]
    assert trend[-1]["pass_rate"] == round(100 * 12 / 13, 1)
    assert trend[0]["passed"] == 3 and trend[0]["executed"] == 4


def test_history_page_renders_filters_pagination_and_trend(client: TestClient, db: Session, settings) -> None:
    project, _ = make_project(db, settings)
    ids = _seed_many(db, project, 25)
    page = client.get(f"/projects/{project.id}/runs")
    assert page.status_code == 200
    assert "Page 1 of 2" in page.text and 'rel="next"' in page.text
    assert "Pass rate, last 10 completed runs" in page.text
    assert f"/projects/{project.id}/runs/{ids[-1]}" in page.text

    page2 = client.get(f"/projects/{project.id}/runs?page=2").text
    assert "Page 2 of 2" in page2 and 'rel="prev"' in page2

    failed = client.get(f"/projects/{project.id}/runs?status=FAILED").text.split("<h2>Runs", 1)[1]
    shown = {int(i) for i in re.findall(rf'href="/projects/{project.id}/runs/(\d+)">#', failed)}
    assert shown == {ids[i] for i in range(0, 25, 3)}

    assert client.get(f"/projects/{project.id}/runs?page=0").status_code == 400
    assert client.get("/projects/9999/runs").status_code == 404
