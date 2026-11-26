"""Import, store and look up OpenAPI specifications for a project."""

import hashlib
from pathlib import PurePath

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import APISpecification, Project
from app.services.openapi_parser import SpecLoadError, SpecValidationError, parse_specification

ALLOWED_EXTENSIONS = (".json", ".yaml", ".yml")
MAX_FILENAME_LENGTH = 255


class SpecificationImportError(Exception):
    """The upload was rejected. ``errors`` holds user-facing messages."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _clean_filename(filename: str | None) -> str:
    return PurePath((filename or "").replace("\\", "/")).name.strip()[:MAX_FILENAME_LENGTH]


def import_specification(
    db: Session, project: Project, filename: str | None, content: bytes, max_bytes: int
) -> APISpecification:
    """Validate and store an uploaded document as the project's newest (active) revision."""
    name = _clean_filename(filename)
    if not name:
        raise SpecificationImportError(["Choose a file to upload."])
    if not name.lower().endswith(ALLOWED_EXTENSIONS):
        raise SpecificationImportError(["Upload a .json, .yaml or .yml file."])
    if len(content) > max_bytes:
        raise SpecificationImportError([f"The file is larger than the {max_bytes // (1024 * 1024)} MB limit."])

    try:
        parsed = parse_specification(name, content)
    except SpecLoadError as exc:
        raise SpecificationImportError([str(exc)]) from exc
    except SpecValidationError as exc:
        raise SpecificationImportError(exc.errors) from exc

    digest = hashlib.sha256(content).hexdigest()
    active = get_active_specification(db, project.id)
    if active is not None and active.content_sha256 == digest:
        raise SpecificationImportError([f"This file is identical to the active specification (revision {active.revision})."])

    latest = db.scalar(select(func.max(APISpecification.revision)).where(APISpecification.project_id == project.id))
    model = parsed.model
    spec = APISpecification(
        project_id=project.id,
        revision=(latest or 0) + 1,
        version=parsed.version,
        original_filename=name,
        content_format=parsed.content_format,
        content_sha256=digest,
        title=model["info"]["title"][:255],
        api_version=model["info"]["version"][:100],
        endpoint_count=model["stats"]["endpoints"],
        raw_content=parsed.raw_text,
        parsed_content=model,
    )
    db.add(spec)
    try:
        db.commit()
    except IntegrityError as exc:  # two uploads raced for the same revision number
        db.rollback()
        raise SpecificationImportError(["Another upload for this project finished at the same time. Try again."]) from exc
    db.refresh(spec)
    return spec


def list_specifications(db: Session, project_id: int) -> list[APISpecification]:
    return list(
        db.scalars(
            select(APISpecification)
            .where(APISpecification.project_id == project_id)
            .order_by(APISpecification.revision.desc())
        )
    )


def get_active_specification(db: Session, project_id: int) -> APISpecification | None:
    return db.scalar(
        select(APISpecification)
        .where(APISpecification.project_id == project_id)
        .order_by(APISpecification.revision.desc())
        .limit(1)
    )


def get_specification(db: Session, project_id: int, spec_id: int) -> APISpecification | None:
    """Look up a specification only within its own project."""
    return db.scalar(
        select(APISpecification).where(APISpecification.id == spec_id, APISpecification.project_id == project_id)
    )
