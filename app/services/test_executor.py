"""Execute one approved test case and classify the outcome deterministically.

Statuses:

* ``PASSED``  - a response arrived and every assertion held;
* ``FAILED``  - a response arrived but at least one assertion did not hold;
* ``ERROR``   - no usable response: blocked target, timeout, connection failure,
  oversized response, too many redirects or an invalid test configuration;
* ``SKIPPED`` - the test could not meaningfully run: its endpoint is no longer
  in the active specification, or it needs credentials the project lacks.

Everything returned here is already redacted and safe to persist. This module
never talks to the AI.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import ValidationError

from app.schemas.test_case import TestDefinition, format_validation_error
from app.services import redaction
from app.services.http_client import (
    DeadlineExceededError,
    ResponseTooLargeError,
    SafeHttpClient,
    SendResult,
    TooManyRedirectsError,
)
from app.services.network_guard import TargetBlockedError
from app.services.request_builder import (
    AuthConfig,
    MissingCredentialsError,
    PreparedRequest,
    RequestBuildError,
    build_request,
)
from app.services.response_validator import evaluate

logger = logging.getLogger(__name__)


@dataclass
class ExecutionOutcome:
    status: str
    request_details: dict[str, Any] = field(default_factory=dict)
    response_details: dict[str, Any] = field(default_factory=dict)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    error_message: str | None = None
    duration: float = 0.0


def load_definition(test_case: Any) -> TestDefinition:
    """Re-validate a stored test with the canonical schema before running it."""
    try:
        return TestDefinition.from_stored(test_case)
    except ValidationError as exc:
        raise RequestBuildError("The stored test is no longer valid: " + format_validation_error(exc)) from exc


def _request_details(prepared: PreparedRequest, result: SendResult | None) -> dict[str, Any]:
    secrets = prepared.secret_values
    details: dict[str, Any] = {
        "method": prepared.method,
        "url": redaction.redact_url(prepared.url, secrets, prepared.secret_query_names),
        "headers": redaction.redact_headers(prepared.headers, secrets, prepared.secret_header_names),
        "body": redaction.redact_body(prepared.body, secrets),
        "auth_applied": prepared.auth_applied,
    }
    if result is not None:
        details["hops"] = [
            {
                "method": hop.method,
                "url": redaction.redact_url(hop.url, secrets, prepared.secret_query_names),
                "ip": hop.ip,
                "status_code": hop.status_code,
                "location": redaction.redact_text(hop.location, secrets) if hop.location else None,
            }
            for hop in result.hops
        ]
    return details


def _response_details(prepared: PreparedRequest, result: SendResult) -> dict[str, Any]:
    secrets = prepared.secret_values
    return {
        "status_code": result.response.status_code,
        "headers": redaction.redact_headers(result.response.headers, secrets, prepared.secret_header_names),
        "body": redaction.redact_body(result.response.body, secrets),
        "elapsed_ms": round(result.elapsed * 1000, 1),
    }


def _error_text(exc: Exception, limits_timeout: float) -> str:
    if isinstance(exc, TargetBlockedError):
        return f"Blocked: {exc}"
    if isinstance(exc, httpx.TimeoutException):
        return f"The request timed out after {limits_timeout:g} seconds ({type(exc).__name__})."
    if isinstance(exc, httpx.ConnectError):
        return "Could not connect to the API (connection refused, reset or TLS failure)."
    if isinstance(exc, (ResponseTooLargeError, TooManyRedirectsError, DeadlineExceededError)):
        return str(exc)
    if isinstance(exc, httpx.HTTPError):
        return f"The request failed: {type(exc).__name__}."
    return f"Unexpected error while sending the request: {type(exc).__name__}."


def execute_test(
    test_case: Any,
    *,
    base_url: str,
    auth: AuthConfig,
    endpoint: dict[str, Any] | None,
    client: SafeHttpClient,
) -> ExecutionOutcome:
    started = time.monotonic()

    def done(outcome: ExecutionOutcome) -> ExecutionOutcome:
        outcome.duration = round(time.monotonic() - started, 4)
        return outcome

    try:
        definition = load_definition(test_case)
    except RequestBuildError as exc:
        return done(ExecutionOutcome("ERROR", error_message=str(exc)))

    if endpoint is None:
        return done(ExecutionOutcome(
            "SKIPPED",
            error_message=f"{definition.http_method} {definition.endpoint_path} is not in the active specification.",
        ))

    try:
        prepared = build_request(base_url, definition, auth)
    except MissingCredentialsError as exc:
        return done(ExecutionOutcome("SKIPPED", error_message=str(exc)))
    except RequestBuildError as exc:
        return done(ExecutionOutcome("ERROR", error_message=str(exc)))

    # A test that expects a redirect checks the redirect itself.
    follow = not any(300 <= code < 400 for code in definition.expected_status_codes)
    try:
        result = client.send(prepared, follow_redirects=follow)
    except Exception as exc:  # classified, never re-raised: one test must not stop a run
        message = redaction.redact_text(_error_text(exc, client.limits.timeout_seconds), prepared.secret_values)
        if not isinstance(exc, (TargetBlockedError, httpx.HTTPError, ResponseTooLargeError,
                                TooManyRedirectsError, DeadlineExceededError)):
            logger.warning("Unexpected error executing test %s: %s", getattr(test_case, "id", "?"), type(exc).__name__)
        return done(ExecutionOutcome("ERROR", request_details=_request_details(prepared, None), error_message=message))

    assertions = [a.as_dict() for a in evaluate(
        definition.expected_status_codes, definition.expected_conditions, result.response, endpoint
    )]
    for item in assertions:  # values copied from the response may contain echoed secrets
        item["actual"] = _redact_value(item["actual"], prepared.secret_values)
        item["message"] = redaction.redact_text(item["message"], prepared.secret_values)

    status = "PASSED" if all(a["passed"] for a in assertions) else "FAILED"
    failed = [a["message"] for a in assertions if not a["passed"]]
    return done(ExecutionOutcome(
        status,
        request_details=_request_details(prepared, result),
        response_details=_response_details(prepared, result),
        assertions=assertions,
        error_message="; ".join(failed[:3]) if failed else None,
    ))


def _redact_value(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return redaction.redact_text(value, secrets)
    if isinstance(value, list):
        return [_redact_value(v, secrets) for v in value]
    return value
