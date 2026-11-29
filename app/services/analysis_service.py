"""On-demand AI failure analysis of a single FAILED or ERROR test result.

Guarantees:

* **Optional.** Test execution never calls this module. If the AI is not
  configured, fails, times out, refuses or answers with malformed JSON, an
  ``AnalysisError`` with a user-facing message is raised and nothing is stored;
  the result itself is untouched.
* **Non-authoritative.** The only write is a new ``AIAnalysis`` row. The
  result's status, check results and the run's counters are never modified,
  and this is verified before the analysis is committed.
* **No secrets.** The prompt is built from the re-redacted result view and
  checked for every known secret value before it is sent
  (see ``analysis_prompts``).
* **Bounded.** An existing analysis is reused unless re-analysis is requested,
  and each result may have at most ``analysis_max_per_result`` analyses.
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import AIAnalysis, APISpecification, Project, TestCase, TestResult, TestRun
from app.schemas.ai_analysis import FAILURE_ANALYSIS_SCHEMA, FailureAnalysisOutput
from app.services import redaction, secrets_service
from app.services.ai_service import AIProvider, AIProviderError, AIResponseError
from app.services.analysis_prompts import (
    SYSTEM_PROMPT,
    PromptSafetyError,
    build_analysis_prompt,
    definition_payload,
)
from app.services.result_view import build_result_view
from app.services.test_validation import find_endpoint

logger = logging.getLogger(__name__)

ANALYZABLE_STATUSES = ("FAILED", "ERROR")


class AnalysisError(Exception):
    """Analysis could not be produced. The message is user-facing."""


class AnalysisNotAllowed(AnalysisError):
    """This result cannot be analysed (wrong status or limit reached)."""


class AINotConfigured(AnalysisError):
    """No AI provider is configured."""


@dataclass
class AnalysisOutcome:
    analysis: AIAnalysis
    reused: bool


def list_analyses(db: Session, result_id: int) -> list[AIAnalysis]:
    return list(
        db.scalars(
            select(AIAnalysis)
            .where(AIAnalysis.test_result_id == result_id)
            .order_by(AIAnalysis.created_at.desc(), AIAnalysis.id.desc())
        )
    )


def count_analyses(db: Session, result_id: int) -> int:
    return db.scalar(select(func.count()).select_from(AIAnalysis).where(AIAnalysis.test_result_id == result_id)) or 0


def not_analyzable_reason(status: str) -> str | None:
    if status in ANALYZABLE_STATUSES:
        return None
    if status == "PASSED":
        return "This test passed, so there is no failure to analyse."
    return "This test was skipped and never sent a request, so there is no failure to analyse."


def _scrub_list(settings: Settings, project: Project) -> list[str]:
    """Values that must never appear in a prompt (used only to scrub, never sent)."""
    values = secrets_service.values_to_redact(project, settings.encryption_key.get_secret_value())
    for secret in (settings.encryption_key, settings.secret_key, settings.anthropic_api_key):
        value = secret.get_secret_value().strip()
        if value:
            values.append(value)
    return values


def build_prompt_for_result(
    db: Session, settings: Settings, project: Project, run: TestRun, result: TestResult
) -> str:
    """The exact user message that would be sent to the AI for this result."""
    secrets = _scrub_list(settings, project)
    view = build_result_view(result, secrets)
    test_case = db.get(TestCase, result.test_case_id) if result.test_case_id else None
    if test_case is not None and test_case.project_id != project.id:
        test_case = None
    spec = db.get(APISpecification, run.specification_id) if run.specification_id else None
    endpoint = None
    if spec is not None and result.http_method and result.endpoint_path:
        endpoint = find_endpoint(spec.parsed_content or {}, result.http_method, result.endpoint_path)
    return build_analysis_prompt(
        view,
        definition_payload(test_case),
        endpoint,
        secrets=secrets,
        base_url=run.base_url or project.base_url,
    )


def _fingerprint(result: TestResult, run: TestRun) -> str:
    return json.dumps(
        [
            result.status,
            result.assertion_results,
            result.error_message,
            run.status,
            run.passed_tests,
            run.failed_tests,
            run.error_tests,
            run.skipped_tests,
        ],
        sort_keys=True,
        default=str,
    )


def _call_provider(provider: AIProvider, prompt: str, timeout: float) -> dict[str, Any]:
    """Call the AI with a wall-clock limit, so a slow provider cannot hold the page for long."""
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis")
    try:
        future = pool.submit(provider.complete_json, SYSTEM_PROMPT, prompt, FAILURE_ANALYSIS_SCHEMA)
        return future.result(timeout=timeout)
    except FuturesTimeoutError as exc:
        raise AnalysisError(f"The AI did not respond within {timeout:g} seconds. Try again later.") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def analyze_result(
    db: Session,
    *,
    project: Project,
    run: TestRun,
    result: TestResult,
    provider: AIProvider | None,
    settings: Settings,
    reanalyze: bool = False,
) -> AnalysisOutcome:
    reason = not_analyzable_reason(result.status)
    if reason:
        raise AnalysisNotAllowed(reason)

    existing = list_analyses(db, result.id)
    if existing and not reanalyze:
        return AnalysisOutcome(existing[0], reused=True)
    if len(existing) >= settings.analysis_max_per_result:
        raise AnalysisNotAllowed(
            f"This result already has {len(existing)} analyses, the maximum allowed. Review the existing ones below."
        )
    if provider is None:
        raise AINotConfigured("AI analysis is not configured. Set ANTHROPIC_API_KEY and restart the application.")

    before = _fingerprint(result, run)
    try:
        prompt = build_prompt_for_result(db, settings, project, run, result)
    except PromptSafetyError as exc:
        logger.error("Blocked an analysis prompt for result %s that contained a secret value", result.id)
        raise AnalysisError(str(exc)) from exc

    try:
        raw = _call_provider(provider, prompt, settings.analysis_timeout_seconds)
    except AnalysisError:
        raise
    except (AIProviderError, AIResponseError) as exc:
        raise AnalysisError(f"AI analysis failed: {exc}") from exc
    except Exception as exc:  # the result page must keep working whatever the provider does
        logger.exception("AI analysis of result %s failed unexpectedly", result.id)
        raise AnalysisError(f"AI analysis failed unexpectedly ({type(exc).__name__}).") from exc

    try:
        parsed = FailureAnalysisOutput.model_validate(raw)
    except ValidationError as exc:
        raise AnalysisError("The AI response did not match the expected analysis format. Try again.") from exc

    # The AI never saw secrets, but scrub its answer anyway before storing it.
    details = redaction.redact_value(parsed.model_dump(), _scrub_list(settings, project))

    # Defence in depth: nothing in this flow may change the deterministic outcome.
    db.refresh(result)
    db.refresh(run)
    if _fingerprint(result, run) != before:
        db.rollback()
        raise AnalysisError("The test result changed while it was being analysed. Reload the page and try again.")

    analysis = AIAnalysis(
        test_result_id=result.id,
        analysis=details["summary"],
        suggested_actions=details["suggested_actions"],
        details=details,
        model=getattr(provider, "model_name", None) or settings.anthropic_model,
    )
    db.add(analysis)
    try:
        # Re-count inside the writing transaction: SQLite serialises writers, so a
        # concurrent request that also passed the check above sees this row (or
        # this request sees its row) and the per-result cap cannot be exceeded.
        db.flush()
        if count_analyses(db, result.id) > settings.analysis_max_per_result:
            db.rollback()
            raise AnalysisNotAllowed(
                "This result reached the maximum number of analyses while this one was running. "
                "Review the existing ones below."
            )
        db.commit()
    except OperationalError as exc:  # e.g. database locked by a concurrent writer for too long
        db.rollback()
        raise AnalysisError("The analysis could not be saved because the database was busy. Try again.") from exc
    db.refresh(analysis)
    return AnalysisOutcome(analysis, reused=False)
