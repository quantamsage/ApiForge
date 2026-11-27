"""FastAPI dependencies shared by routers."""

from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import session_scope
from app.core.security import SecretBox
from app.models import Project
from app.services.ai_service import AIProvider
from app.services.project_service import SecretBoxFactory, get_project


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Iterator[Session]:
    yield from session_scope(request.app.state.session_factory)


def get_secret_box_factory(settings: Settings = Depends(get_settings)) -> SecretBoxFactory:
    return lambda: SecretBox(settings.encryption_key.get_secret_value())


def get_project_or_404(project_id: int, db: Session = Depends(get_db)) -> Project:
    project = get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404)
    return project


def get_ai_provider(request: Request) -> AIProvider | None:
    """The configured AI provider, or None when no API key is set."""
    return request.app.state.ai_provider
