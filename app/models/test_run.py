"""A single execution of a project's approved test cases."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.project import Project
    from app.models.test_result import TestResult

RUN_STATUSES = ("pending", "running", "completed", "failed", "cancelled")


def run_outcome(status: str, passed: int, failed: int, error: int) -> str:
    """Overall verdict of a run, derived only from the engine's counters.

    RUNNING while active, INCOMPLETE if the run stopped early, FAILED when any
    test failed or errored, PASSED when at least one test passed and none
    failed, and SKIPPED when nothing was executed.
    """
    if status in ("pending", "running"):
        return "RUNNING"
    if status != "completed":
        return "INCOMPLETE"
    if failed or error:
        return "FAILED"
    return "PASSED" if passed else "SKIPPED"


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
        # Newest runs across all projects (dashboard "recent runs").
        Index("ix_test_runs_started", "started_at"),
        # At most one active (pending/running) run per project, enforced by the
        # database so two concurrent "start run" requests cannot both succeed.
        Index(
            "ux_test_runs_one_active_per_project",
            "project_id",
            unique=True,
            sqlite_where=text("status IN ('pending', 'running')"),
        ),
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
    def outcome(self) -> str:
        return run_outcome(self.status, self.passed_tests, self.failed_tests, self.error_tests)

    @property
    def pass_rate(self) -> float | None:
        executed = self.passed_tests + self.failed_tests + self.error_tests
        return round(100 * self.passed_tests / executed, 1) if executed else None

    @property
    def finished(self) -> bool:
        return self.status in ("completed", "failed", "cancelled")

    @property
    def progress_percent(self) -> int:
        return 100 if not self.total_tests else round(100 * self.completed_tests / self.total_tests)
