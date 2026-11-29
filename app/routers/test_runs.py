"""Test execution pages: start a run, follow its progress, inspect results."""

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.dependencies import get_ai_provider, get_db, get_project_or_404, get_settings
from app.models import Project
from app.services import analysis_service, secrets_service, specification_service, test_runner
from app.services.ai_service import AIProvider
from app.services.analysis_service import AnalysisError
from app.services.result_view import build_result_view
from app.services.test_runner import RunRequestError
from app.web import flash, redirect, render, verify_csrf

router = APIRouter(prefix="/projects/{project_id}")


def _new_run_page(
    request: Request,
    project: Project,
    db: Session,
    settings: Settings,
    errors: list[str] | None = None,
    selected: set[int] | None = None,
) -> HTMLResponse:
    tests = test_runner.approved_tests(db, project.id)
    context = {
        "project": project,
        "tests": tests,
        "selected": selected if selected is not None else {t.id for t in tests},
        "target_problem": test_runner.target_problem(settings, project.base_url),
        "running": test_runner.active_run(db, project.id),
        "spec": specification_service.get_active_specification(db, project.id),
        "settings": settings,
        "errors": errors or [],
        "nav": "projects",
    }
    return render(request, "test_runs/new.html", context, status_code=400 if errors else 200)


@router.get("/runs/new", response_class=HTMLResponse)
def new_run_page(
    request: Request,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return _new_run_page(request, project, db, settings)


@router.post("/runs", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def start_run(
    request: Request,
    background: BackgroundTasks,
    test_ids: list[int] = Form([]),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    spec = specification_service.get_active_specification(db, project.id)
    try:
        run = test_runner.create_run(db, project, spec, test_ids, settings)
    except RunRequestError as exc:
        return _new_run_page(request, project, db, settings, exc.errors, set(test_ids))

    state = request.app.state
    background.add_task(
        test_runner.execute_run, state.session_factory, run.id, settings, state.dns_resolver, state.http_transport
    )
    flash(request, f"Started run #{run.id} with {run.total_tests} test(s).", "info")
    return redirect(f"/projects/{project.id}/runs/{run.id}")


@router.get("/runs", response_class=HTMLResponse)
def run_history(
    request: Request,
    page: int = Query(1, ge=1, le=100_000),
    status: str = Query("", max_length=12),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    outcome = status if status in test_runner.OUTCOME_FILTERS else ""
    context = {
        "project": project,
        "history": test_runner.run_history(db, project.id, page, outcome),
        "trend": test_runner.pass_rate_trend(db, project.id),
        "status_filter": outcome,
        "nav": "projects",
    }
    return render(request, "test_runs/list.html", context)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(
    request: Request,
    run_id: int,
    status: str = Query("", max_length=10),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    run = test_runner.get_run(db, project.id, run_id)
    if run is None:
        raise HTTPException(status_code=404)
    context = {
        "project": project,
        "run": run,
        "results": test_runner.run_results(db, run.id, status),
        "summary": test_runner.result_summary(run),
        "status_filter": status,
        "nav": "projects",
    }
    return render(request, "test_runs/detail.html", context)


def _load_result(db: Session, project: Project, run_id: int, result_id: int):  # type: ignore[no-untyped-def]
    run = test_runner.get_run(db, project.id, run_id)
    result = test_runner.get_result(db, run_id, result_id) if run else None
    if run is None or result is None:
        raise HTTPException(status_code=404)
    return run, result


def _analysis_view(analysis) -> dict:  # type: ignore[no-untyped-def]
    """Plain data for the template (the ORM row links back to the unredacted result)."""
    details = analysis.details or {}
    return {
        "id": analysis.id,
        "created_at": analysis.created_at,
        "model": analysis.model,
        "summary": analysis.analysis,
        "suggested_actions": analysis.suggested_actions or [],
        "likely_causes": details.get("likely_causes", []),
        "confirmed_evidence": details.get("confirmed_evidence", []),
        "possible_explanations": details.get("possible_explanations", []),
        "spec_mismatches": details.get("spec_mismatches", []),
    }


@router.get("/runs/{run_id}/results/{result_id}", response_class=HTMLResponse)
def result_detail(
    request: Request,
    run_id: int,
    result_id: int,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    provider: AIProvider | None = Depends(get_ai_provider),
) -> HTMLResponse:
    run, result = _load_result(db, project, run_id, result_id)
    # The template only sees this re-redacted view, never the stored row.
    secrets = secrets_service.values_to_redact(project, settings.encryption_key.get_secret_value())
    analyses = [_analysis_view(a) for a in analysis_service.list_analyses(db, result.id)]
    context = {
        "project": project,
        "run": run,
        "result": build_result_view(result, secrets),
        "analyses": analyses,
        "analysis_blocked": analysis_service.not_analyzable_reason(result.status),
        "ai_configured": provider is not None,
        "analysis_cap": settings.analysis_max_per_result,
        "nav": "projects",
    }
    return render(request, "test_runs/result.html", context)


@router.post("/runs/{run_id}/results/{result_id}/analyze", dependencies=[Depends(verify_csrf)])
def analyze_result(
    request: Request,
    run_id: int,
    result_id: int,
    reanalyze: str = Form(""),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    provider: AIProvider | None = Depends(get_ai_provider),
) -> Response:
    run, result = _load_result(db, project, run_id, result_id)
    try:
        outcome = analysis_service.analyze_result(
            db, project=project, run=run, result=result, provider=provider, settings=settings,
            reanalyze=reanalyze == "1",
        )
    except AnalysisError as exc:
        flash(request, str(exc), "error")
    else:
        if outcome.reused:
            flash(request, "Showing the existing analysis. Use “Re-analyze” for a fresh one.", "info")
        else:
            flash(request, "AI analysis added. It explains the failure; the test outcome is unchanged.", "success")
    return redirect(f"/projects/{project.id}/runs/{run.id}/results/{result.id}#analysis")
