"""Project pages: list, create, detail, edit, delete."""

from typing import Any

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.dependencies import get_db, get_project_or_404, get_secret_box_factory
from app.models import Project
from app.schemas.project import ProjectForm
from app.services import project_service
from app.services.project_service import ProjectError, SecretBoxFactory
from app.services.specification_service import get_active_specification
from app.web import flash, redirect, render, verify_csrf

router = APIRouter(prefix="/projects")

# Fields that are echoed back into the form after a validation error. Secret
# inputs are deliberately excluded so they never appear in rendered HTML.
_ECHO_FIELDS = ("name", "description", "base_url", "auth_type", "api_key_name", "api_key_location", "username")


def project_form_data(
    name: str = Form(""),
    description: str = Form(""),
    base_url: str = Form(""),
    auth_type: str = Form("none"),
    api_key_name: str = Form(""),
    api_key_location: str = Form("header"),
    username: str = Form(""),
    bearer_token: str = Form(""),
    api_key_value: str = Form(""),
    password: str = Form(""),
) -> dict[str, Any]:
    return dict(locals())


def _error_messages(exc: ValidationError) -> list[str]:
    messages = []
    for error in exc.errors():
        msg = error["msg"].removeprefix("Value error, ")
        field = error["loc"][0] if error["loc"] else None
        if field and error["type"] != "value_error":
            msg = f"{str(field).replace('_', ' ').capitalize()}: {msg}"
        messages.append(msg)
    return messages


def _form_values(data: dict[str, Any]) -> dict[str, Any]:
    return {k: data.get(k, "") for k in _ECHO_FIELDS}


def _values_from_project(project: Project) -> dict[str, Any]:
    settings = project.auth_settings or {}
    return {
        "name": project.name,
        "description": project.description,
        "base_url": project.base_url,
        "auth_type": project.auth_type,
        "api_key_name": settings.get("name", ""),
        "api_key_location": settings.get("location", "header"),
        "username": settings.get("username", ""),
    }


def _form_page(
    request: Request, values: dict[str, Any], project: Project | None = None, errors: list[str] | None = None
) -> HTMLResponse:
    context = {
        "values": values,
        "project": project,
        "has_credentials": project is not None and project.secret is not None,
        "errors": errors or [],
        "nav": "projects",
    }
    return render(request, "projects/form.html", context, status_code=400 if errors else 200)


@router.get("", response_class=HTMLResponse)
def project_list(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    context = {
        "projects": project_service.list_projects(db),
        "counts": project_service.all_project_counts(db),
        "nav": "projects",
    }
    return render(request, "projects/list.html", context)


@router.get("/new", response_class=HTMLResponse)
def new_project_page(request: Request) -> HTMLResponse:
    return _form_page(request, {"auth_type": "none", "api_key_location": "header"})


@router.post("", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def create_project(
    request: Request,
    data: dict[str, Any] = Depends(project_form_data),
    db: Session = Depends(get_db),
    box_factory: SecretBoxFactory = Depends(get_secret_box_factory),
) -> Response:
    try:
        project = project_service.create_project(db, ProjectForm(**data), box_factory)
    except ValidationError as exc:
        return _form_page(request, _form_values(data), errors=_error_messages(exc))
    except ProjectError as exc:
        return _form_page(request, _form_values(data), errors=[str(exc)])
    flash(request, f"Project “{project.name}” created.", "success")
    return redirect(f"/projects/{project.id}")


@router.get("/{project_id}", response_class=HTMLResponse)
def project_detail(
    request: Request,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    context = {
        "project": project,
        "counts": project_service.project_counts(db, project.id),
        "runs": project_service.recent_runs(db, project_id=project.id),
        "has_credentials": project.secret is not None,
        "active_spec": get_active_specification(db, project.id),
        "nav": "projects",
    }
    return render(request, "projects/detail.html", context)


@router.get("/{project_id}/edit", response_class=HTMLResponse)
def edit_project_page(request: Request, project: Project = Depends(get_project_or_404)) -> HTMLResponse:
    return _form_page(request, _values_from_project(project), project=project)


@router.post("/{project_id}/edit", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
def update_project(
    request: Request,
    project: Project = Depends(get_project_or_404),
    data: dict[str, Any] = Depends(project_form_data),
    db: Session = Depends(get_db),
    box_factory: SecretBoxFactory = Depends(get_secret_box_factory),
) -> Response:
    try:
        project_service.update_project(db, project, ProjectForm(**data), box_factory)
    except ValidationError as exc:
        return _form_page(request, _form_values(data), project=project, errors=_error_messages(exc))
    except ProjectError as exc:
        return _form_page(request, _form_values(data), project=project, errors=[str(exc)])
    flash(request, "Project updated.", "success")
    return redirect(f"/projects/{project.id}")


@router.post("/{project_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_project(
    request: Request,
    project: Project = Depends(get_project_or_404),
    db: Session = Depends(get_db),
) -> Response:
    name = project.name
    project_service.delete_project(db, project)
    flash(request, f"Project “{name}” deleted.", "info")
    return redirect("/projects")
