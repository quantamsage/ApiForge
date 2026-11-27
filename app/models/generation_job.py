"""A request to generate test cases with AI, processed in batches in the background."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.project import Project
    from app.models.specification import APISpecification
    from app.models.test_case import TestCase

GENERATION_JOB_STATUSES = ("pending", "running", "completed", "failed")


class TestGenerationJob(Base):
    __tablename__ = "test_generation_jobs"
    __test__ = False
    __table_args__ = (
        CheckConstraint(f"status IN {GENERATION_JOB_STATUSES}", name="status_valid"),
        Index("ix_test_generation_jobs_project_created", "project_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    specification_id: Mapped[int | None] = mapped_column(ForeignKey("api_specifications.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(20), default="pending")

    # What was requested: [[METHOD, path], ...], categories, per-endpoint cap.
    endpoints: Mapped[list[list[str]]] = mapped_column(JSON, default=list)
    categories: Mapped[list[str]] = mapped_column(JSON, default=list)
    max_tests_per_endpoint: Mapped[int] = mapped_column(Integer, default=5)

    batches_total: Mapped[int] = mapped_column(Integer, default=0)
    batches_done: Mapped[int] = mapped_column(Integer, default=0)
    tests_created: Mapped[int] = mapped_column(Integer, default=0)
    tests_rejected: Mapped[int] = mapped_column(Integer, default=0)
    tests_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    # Per-batch outcome: errors, rejected tests with reasons, duplicates, AI notes.
    report: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error_message: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped["Project"] = relationship()
    specification: Mapped["APISpecification | None"] = relationship()
    test_cases: Mapped[list["TestCase"]] = relationship(back_populates="generation_job", passive_deletes=True)

    @property
    def finished(self) -> bool:
        return self.status in ("completed", "failed")
