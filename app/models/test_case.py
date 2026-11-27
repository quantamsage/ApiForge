"""Test cases (AI-generated or manual) awaiting review or approved for execution."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.generation_job import TestGenerationJob
    from app.models.project import Project
    from app.models.specification import APISpecification
    from app.models.test_result import TestResult

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
TEST_CATEGORIES = ("positive", "negative", "edge_case")
GENERATION_SOURCES = ("ai", "manual")
REVIEW_STATUSES = ("pending", "approved", "rejected")


class TestCase(Base):
    __tablename__ = "test_cases"
    __test__ = False  # not a pytest test class
    __table_args__ = (
        CheckConstraint(f"http_method IN {HTTP_METHODS}", name="http_method_valid"),
        CheckConstraint(f"category IN {TEST_CATEGORIES}", name="category_valid"),
        CheckConstraint(f"generation_source IN {GENERATION_SOURCES}", name="generation_source_valid"),
        CheckConstraint(f"review_status IN {REVIEW_STATUSES}", name="review_status_valid"),
        Index("ix_test_cases_project_review", "project_id", "review_status"),
        # One test per behaviour per project (see TestDefinition.signature).
        UniqueConstraint("project_id", "signature", name="uq_test_cases_project_signature"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    endpoint_path: Mapped[str] = mapped_column(String(2048))
    http_method: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(20))
    # Validated request description: path/query params, headers (no secrets), body.
    request_configuration: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Validated expectations: status codes, response conditions.
    expected_results: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    generation_source: Mapped[str] = mapped_column(String(20), default="manual")
    generation_reason: Mapped[str] = mapped_column(Text, default="")
    # The spec's "approved" flag, extended so rejected tests stay visible but are never run.
    review_status: Mapped[str] = mapped_column(String(20), default="pending")
    # SHA-256 of what the test does (method, path, params, headers, body, auth,
    # expected statuses); used to detect duplicates.
    signature: Mapped[str | None] = mapped_column(String(64))
    # Specification revision the test was generated from or last validated against.
    specification_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_specifications.id", ondelete="SET NULL"), index=True
    )
    generation_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_generation_jobs.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    project: Mapped["Project"] = relationship(back_populates="test_cases")
    specification: Mapped["APISpecification | None"] = relationship()
    generation_job: Mapped["TestGenerationJob | None"] = relationship(back_populates="test_cases")
    results: Mapped[list["TestResult"]] = relationship(back_populates="test_case", passive_deletes=True)

    @property
    def approved(self) -> bool:
        return self.review_status == "approved"
