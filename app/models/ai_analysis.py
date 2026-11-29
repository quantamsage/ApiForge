"""AI-generated explanation of a failed test result (never changes the result itself)."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, utcnow

if TYPE_CHECKING:
    from app.models.test_result import TestResult


class AIAnalysis(Base):
    __tablename__ = "ai_analyses"

    id: Mapped[int] = mapped_column(primary_key=True)
    test_result_id: Mapped[int] = mapped_column(ForeignKey("test_results.id", ondelete="CASCADE"), index=True)
    # Plain-text summary of the analysis.
    analysis: Mapped[str] = mapped_column(Text)
    suggested_actions: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # Full validated analysis (causes with confidence and basis, evidence, explanations, spec mismatches).
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    # AI model that produced it.
    model: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    test_result: Mapped["TestResult"] = relationship(back_populates="analyses")
