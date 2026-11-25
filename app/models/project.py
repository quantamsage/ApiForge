"""Project and its (encrypted) credentials."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.specification import APISpecification
    from app.models.test_case import TestCase
    from app.models.test_run import TestRun

AUTH_TYPES = ("none", "bearer", "api_key", "basic")


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (CheckConstraint(f"auth_type IN {AUTH_TYPES}", name="auth_type_valid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    base_url: Mapped[str] = mapped_column(String(2048))

    # Authentication: the type and *non-secret* settings (header name, username...)
    # live here; secret values live only in ProjectSecret, encrypted.
    auth_type: Mapped[str] = mapped_column(String(20), default="none")
    auth_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    secret: Mapped["ProjectSecret | None"] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True, uselist=False
    )
    specifications: Mapped[list["APISpecification"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="APISpecification.created_at.desc()",
    )
    test_cases: Mapped[list["TestCase"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    test_runs: Mapped[list["TestRun"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TestRun.started_at.desc()",
    )


class ProjectSecret(Base):
    """Encrypted credential payload for a project.

    Only ``app.services.secrets_service`` reads or writes this table; the
    ciphertext is never rendered, logged or sent to the AI service.
    """

    __tablename__ = "project_secrets"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), unique=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    project: Mapped[Project] = relationship(back_populates="secret")

    def __repr__(self) -> str:  # never include the ciphertext
        return f"<ProjectSecret project_id={self.project_id}>"
