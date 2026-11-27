"""Test case pages: AI generation, job progress, list with filters, review, edit, approve/reject."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.dependencies import get_ai_provider, get_db, get_project_or_404, get_settings
from app.models import Project, TestCase
from app.schemas.test_case import CONDITION_TYPES, TEST_CATEGORIES
from app.services import specification_service, test_case_service
from app.services.ai_service import AIProvider
from app.services.explorer import group_endpoints
from app.services.test_case_service import TestCaseEditError
from app.services.test_generator import GenerationRequestError, active_job, create_job, run_generation_job
from app.web import flash, redirect, render, verify_csrf

router = APIRouter(prefix="/projects/{project_id}")

_REVIEW_ACTIONS = {"approve": "approved", "reject": "rejected", "reset": "pending"}


def _test_case_or_404(db: Session, project: Project, test_case_id: int) -> TestCase:
    test_case = test_case_service.get_test_case(db, project.id, test_case_id)
    if test_case is None:
        raise HTTPException(status_code=404)
    return test_case


# ---------------------------------------------------------------------- generation


def _generate_page(
    request: Request,
    project: Project,
    db: Session,
    settings: Settings,
    provider: AIProvider | None,
    errors: list[str] | None = None,
    selected: list[str] | None = None,
    categories: list[str] | None = None,
    per_endpoint: int = 5,
) -> HTMLResponse:
    spec = specification_service.get_active_specification(db, project.id)
    context: dict[str, Any] = {
        "project": project,
        "spec": spec,
        "groups": group_endpoints(spec.parsed_content) if spec else [],
        "ai_configured": provider is not None,
        "running_job": active_job(db, project.id),
        "errors": errors or [],
        "selected": set(selected or []),
        "categories": set(categories or TEST_CATEGORIES),
        "all_categories": TEST_CATEGORIES,
        "per_endpoint": per_endpoint,
        "max_per_endpoint": settings.generation_max_tests_per_endpoint,
        "max_endpoints": settings.generation_max_endpoints_per_job,
        "batch_size": settings.generation_endpoints_per_batch,
        "nav": "projects",
    }
    return render(request, "test_cases/generate.html", context, status_code=400 if errors else 200)


@router.get("/test-cases/generate", response_class=HTMLResponse)
def generate_page(
    request: Request,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    provider: AIProvider | None = Depends(get_ai_provider),
) -> HTMLResponse:
    return _generate_page(request, project, db, settings, provider)


@router.post("/test-cases/generate", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def start_generation(
    request: Request,
    background: BackgroundTasks,
    endpoints: list[str] = Form([]),
    categories: list[str] = Form([]),
    per_endpoint: int = Form(5),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    provider: AIProvider | None = Depends(get_ai_provider),
) -> Response:
    if provider is None:
        errors = ["AI test generation is not configured. Set ANTHROPIC_API_KEY and restart the application."]
        page = _generate_page(request, project, db, settings, provider, errors, endpoints, categories, per_endpoint)
        page.status_code = 503
        return page
    spec = specification_service.get_active_specification(db, project.id)
    try:
        job = create_job(db, project, spec, endpoints, categories, per_endpoint, settings)
    except GenerationRequestError as exc:
        return _generate_page(request, project, db, settings, provider, exc.errors, endpoints, categories, per_endpoint)

    background.add_task(run_generation_job, request.app.state.session_factory, provider, job.id, settings)
    flash(request, f"Generating tests for {len(job.endpoints)} endpoint(s) in {job.batches_total} batch(es).", "info")
    return redirect(f"/projects/{project.id}/generation-jobs/{job.id}")


@router.get("/generation-jobs/{job_id}", response_class=HTMLResponse)
def generation_job_page(
    request: Request,
    job_id: int,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    job = test_case_service.get_job(db, project.id, job_id)
    if job is None:
        raise HTTPException(status_code=404)
    return render(request, "test_cases/job.html", {"project": project, "job": job, "nav": "projects"})


# ---------------------------------------------------------------------- list and bulk review


@router.get("/test-cases", response_class=HTMLResponse)
def test_case_list(
    request: Request,
    status: str = Query("", max_length=20),
    category: str = Query("", max_length=20),
    endpoint: str = Query("", max_length=2100),
    job: int | None = Query(None),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    context = {
        "project": project,
        "tests": test_case_service.list_test_cases(db, project.id, status, category, endpoint, job),
        "counts": test_case_service.review_counts(db, project.id),
        "endpoints": test_case_service.endpoint_choices(db, project.id),
        "jobs": test_case_service.recent_jobs(db, project.id),
        "filters": {"status": status, "category": category, "endpoint": endpoint, "job": job},
        "all_categories": TEST_CATEGORIES,
        "nav": "projects",
    }
    return render(request, "test_cases/list.html", context)


@router.post("/test-cases/bulk-review", dependencies=[Depends(verify_csrf)])
def bulk_review(
    request: Request,
    action: str = Form(...),
    ids: list[int] = Form([]),
    return_to: str = Form(""),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> Response:
    status = _REVIEW_ACTIONS.get(action)
    if status is None:
        raise HTTPException(status_code=400)
    changed = test_case_service.bulk_set_review_status(db, project.id, ids, status)
    flash(request, f"{changed} test(s) marked {status}." if changed else "No tests were selected.", "success" if changed else "info")
    target = f"/projects/{project.id}/test-cases"
    # Only keep a query string that points back at this same list page.
    if return_to.startswith(target) and "//" not in return_to and "\\" not in return_to:
        target = return_to
    return redirect(target)


# ---------------------------------------------------------------------- single test review


def _detail_page(
    request: Request,
    project: Project,
    test_case: TestCase,
    values: dict[str, str] | None = None,
    errors: list[str] | None = None,
) -> HTMLResponse:
    context = {
        "project": project,
        "test": test_case,
        "values": values or test_case_service.form_values(test_case),
        "errors": errors or [],
        "all_categories": TEST_CATEGORIES,
        "condition_types": CONDITION_TYPES,
        "nav": "projects",
    }
    return render(request, "test_cases/detail.html", context, status_code=400 if errors else 200)


@router.get("/test-cases/{test_case_id}", response_class=HTMLResponse)
def test_case_detail(
    request: Request,
    test_case_id: int,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return _detail_page(request, project, _test_case_or_404(db, project, test_case_id))


@router.post("/test-cases/{test_case_id}/edit", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def edit_test_case(
    request: Request,
    test_case_id: int,
    name: str = Form(""),
    description: str = Form(""),
    category: str = Form(""),
    reason: str = Form(""),
    use_auth: str = Form(""),
    path_params: str = Form(""),
    query_params: str = Form(""),
    headers: str = Form(""),
    body_kind: str = Form("none"),
    body_text: str = Form(""),
    content_type: str = Form(""),
    expected_status_codes: str = Form(""),
    expected_conditions: str = Form(""),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> Response:
    test_case = _test_case_or_404(db, project, test_case_id)
    values = {
        "name": name, "description": description, "category": category, "reason": reason, "use_auth": use_auth,
        "path_params": path_params, "query_params": query_params, "headers": headers, "body_kind": body_kind,
        "body_text": body_text, "content_type": content_type, "expected_status_codes": expected_status_codes,
        "expected_conditions": expected_conditions,
    }
    try:
        data = test_case_service.form_to_data(values)
        test_case_service.update_test_case(db, project, test_case, data)
    except TestCaseEditError as exc:
        db.rollback()
        return _detail_page(request, project, _test_case_or_404(db, project, test_case_id), values, exc.errors)
    flash(request, "Test case saved.", "success")
    return redirect(f"/projects/{project.id}/test-cases/{test_case.id}")


@router.post("/test-cases/{test_case_id}/review", dependencies=[Depends(verify_csrf)])
def review_test_case(
    request: Request,
    test_case_id: int,
    action: str = Form(...),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> Response:
    test_case = _test_case_or_404(db, project, test_case_id)
    status = _REVIEW_ACTIONS.get(action)
    if status is None:
        raise HTTPException(status_code=400)
    test_case_service.set_review_status(db, test_case, status)
    flash(request, f"Test case marked {status}.", "success")
    return redirect(f"/projects/{project.id}/test-cases/{test_case.id}")
