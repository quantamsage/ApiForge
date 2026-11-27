"""A single execution of a project's approved test cases."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.project import Project
    from app.models.test_result import TestResult

RUN_STATUSES = ("pending", "running", "completed", "failed", "cancelled")


class TestRun(Base):
    __tablename__ = "test_runs"
    __test__ = False
    __table_args__ = (
        CheckConstraint(f"status IN {RUN_STATUSES}", name="status_valid"),
        CheckConstraint(
            "total_tests >= 0 AND passed_tests >= 0 AND failed_tests >= 0 AND error_tests >= 0 AND skipped_tests >= 0",
            name="counts_non_negative",
        ),
        Index("ix_test_runs_project_started", "project_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    total_tests: Mapped[int] = mapped_column(Integer, default=0)
    passed_tests: Mapped[int] = mapped_column(Integer, default=0)
    failed_tests: Mapped[int] = mapped_column(Integer, default=0)
    error_tests: Mapped[int] = mapped_column(Integer, default=0)
    skipped_tests: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Seconds
    duration: Mapped[float | None] = mapped_column(Float)
    # IDs of the approved test cases selected for this run, in order.
    test_case_ids: Mapped[list[int]] = mapped_column(JSON, default=list, server_default="[]")
    # Snapshot of the target at run creation, so history shows what was tested.
    base_url: Mapped[str | None] = mapped_column(String(2048))
    specification_id: Mapped[int | None] = mapped_column(ForeignKey("api_specifications.id", ondelete="SET NULL"))
    # Run-level problem (e.g. interrupted by a restart); per-test problems live on results.
    error_message: Mapped[str | None] = mapped_column(Text)

    project: Mapped["Project"] = relationship(back_populates="test_runs")
    results: Mapped[list["TestResult"]] = relationship(
        back_populates="test_run", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def completed_tests(self) -> int:
        return self.passed_tests + self.failed_tests + self.error_tests + self.skipped_tests

    @property
    def finished(self) -> bool:
        return self.status in ("completed", "failed", "cancelled")

    @property
    def progress_percent(self) -> int:
        return 100 if not self.total_tests else round(100 * self.completed_tests / self.total_tests)
