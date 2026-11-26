"""OpenAPI specification pages: upload, revision list, summary and endpoint explorer."""

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.dependencies import get_db, get_project_or_404, get_settings
from app.models import APISpecification, Project
from app.services import specification_service
from app.services.explorer import filter_endpoints, group_endpoints
from app.services.specification_service import SpecificationImportError
from app.web import flash, redirect, render, verify_csrf

router = APIRouter(prefix="/projects/{project_id}")


def _specs_page(
    request: Request, project: Project, db: Session, settings: Settings, errors: list[str] | None = None
) -> HTMLResponse:
    specs = specification_service.list_specifications(db, project.id)
    context = {
        "project": project,
        "specs": specs,
        "active": specs[0] if specs else None,
        "max_size_mb": settings.max_upload_size_mb,
        "errors": errors or [],
        "nav": "projects",
    }
    return render(request, "specifications/list.html", context, status_code=400 if errors else 200)


def _spec_or_404(db: Session, project: Project, spec_id: int) -> APISpecification:
    spec = specification_service.get_specification(db, project.id, spec_id)
    if spec is None:
        raise HTTPException(status_code=404)
    return spec


@router.get("/specifications", response_class=HTMLResponse)
def specifications_page(
    request: Request,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return _specs_page(request, project, db, settings)


@router.post("/specifications", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def upload_specification(
    request: Request,
    file: UploadFile = File(...),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    limit = settings.max_upload_size_bytes
    content = file.file.read(limit + 1)  # never read more than one byte past the limit
    try:
        spec = specification_service.import_specification(db, project, file.filename, content, limit)
    except SpecificationImportError as exc:
        return _specs_page(request, project, db, settings, errors=exc.errors)

    message = f"Imported “{spec.title}” (OpenAPI {spec.version}) as revision {spec.revision}: {spec.endpoint_count} endpoints."
    flash(request, message, "success")
    for warning in spec.parsed_content.get("warnings", [])[:5]:
        flash(request, warning, "info")
    return redirect(f"/projects/{project.id}/specifications/{spec.id}")


@router.get("/specifications/{spec_id}", response_class=HTMLResponse)
def specification_detail(
    request: Request,
    spec_id: int,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    spec = _spec_or_404(db, project, spec_id)
    active = specification_service.get_active_specification(db, project.id)
    model: dict[str, Any] = spec.parsed_content
    context = {
        "project": project,
        "spec": spec,
        "model": model,
        "is_active": active is not None and active.id == spec.id,
        "groups": group_endpoints(model),
        "nav": "projects",
    }
    return render(request, "specifications/detail.html", context)


@router.get("/endpoints", response_class=HTMLResponse)
def endpoint_explorer(
    request: Request,
    spec: int | None = Query(None),
    q: str = Query("", max_length=200),
    method: str = Query("", max_length=10),
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    active = specification_service.get_active_specification(db, project.id)
    selected = _spec_or_404(db, project, spec) if spec is not None else active
    context: dict[str, Any] = {"project": project, "spec": selected, "nav": "projects", "q": q, "method": method.upper()}
    if selected is not None:
        model = selected.parsed_content
        endpoints = filter_endpoints(model["endpoints"], q, method)
        context.update(
            {
                "model": model,
                "is_active": active is not None and active.id == selected.id,
                "groups": group_endpoints(model, endpoints),
                "match_count": len(endpoints),
                "methods": sorted({e["method"] for e in model["endpoints"]}),
            }
        )
    return render(request, "specifications/explorer.html", context)
