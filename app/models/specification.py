"""Uploaded OpenAPI specifications.

Each upload creates a new revision for the project; the highest revision is the
active specification used by the explorer (and later by test generation).
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.project import Project


class APISpecification(Base):
    __tablename__ = "api_specifications"
    __table_args__ = (UniqueConstraint("project_id", "revision", name="uq_api_specifications_project_revision"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    # 1, 2, 3... per project; the highest is the active one.
    revision: Mapped[int] = mapped_column(Integer)
    # OpenAPI version declared by the document, e.g. "3.0.3"
    version: Mapped[str] = mapped_column(String(20))
    original_filename: Mapped[str] = mapped_column(String(255))
    content_format: Mapped[str] = mapped_column(String(10))  # "json" or "yaml"
    content_sha256: Mapped[str] = mapped_column(String(64))
    # Copied from the document for listings without loading parsed_content.
    title: Mapped[str] = mapped_column(String(255))
    api_version: Mapped[str] = mapped_column(String(100))
    endpoint_count: Mapped[int] = mapped_column(Integer)
    raw_content: Mapped[str] = mapped_column(Text)
    # Normalized model produced by app.services.openapi_parser
    parsed_content: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped["Project"] = relationship(back_populates="specifications")
