"""Outcome of one test case within a test run (decided by the deterministic engine)."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, DateTime, Float, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.ai_analysis import AIAnalysis
    from app.models.test_case import TestCase
    from app.models.test_run import TestRun

RESULT_STATUSES = ("PASSED", "FAILED", "ERROR", "SKIPPED")


class TestResult(Base):
    __tablename__ = "test_results"
    __test__ = False
    __table_args__ = (
        CheckConstraint(f"status IN {RESULT_STATUSES}", name="status_valid"),
        # A test case is recorded at most once per run.
        UniqueConstraint("test_run_id", "test_case_id", name="uq_test_results_run_case"),
        # Covering indexes for the dashboard's per-status totals and for a run's
        # results filtered by status, so neither reads the large JSON snapshots.
        Index("ix_test_results_status", "status"),
        Index("ix_test_results_run_status", "test_run_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    test_run_id: Mapped[int] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), index=True)
    # SET NULL keeps run history intact if a test case is later deleted.
    test_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_cases.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(10))
    # Snapshot of what was run, kept even if the test case is later edited or deleted.
    test_name: Mapped[str | None] = mapped_column(String(200))
    http_method: Mapped[str | None] = mapped_column(String(10))
    endpoint_path: Mapped[str | None] = mapped_column(String(2048))
    # Redacted request/response snapshots.
    request_details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    response_details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    assertion_results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error_message: Mapped[str | None] = mapped_column(Text)
    # Seconds
    duration: Mapped[float | None] = mapped_column(Float)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    test_run: Mapped["TestRun"] = relationship(back_populates="results")
    test_case: Mapped["TestCase | None"] = relationship(back_populates="results")
    analyses: Mapped[list["AIAnalysis"]] = relationship(
        back_populates="test_result", cascade="all, delete-orphan", passive_deletes=True
    )
