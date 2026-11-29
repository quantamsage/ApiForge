"""Import every model so Base.metadata is complete (used by Alembic and tests)."""

from app.models.ai_analysis import AIAnalysis
from app.models.generation_job import GENERATION_JOB_STATUSES, TestGenerationJob
from app.models.project import AUTH_TYPES, Project, ProjectSecret
from app.models.specification import APISpecification
from app.models.test_case import TestCase
from app.models.test_result import TestResult
from app.models.test_run import TestRun, run_outcome

__all__ = [
    "AUTH_TYPES",
    "AIAnalysis",
    "GENERATION_JOB_STATUSES",
    "TestGenerationJob",
    "APISpecification",
    "Project",
    "ProjectSecret",
    "TestCase",
    "TestResult",
    "TestRun",
    "run_outcome",
]
