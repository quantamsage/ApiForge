"""Display-safe views of stored test results.

Results are redacted by the engine before they are stored. This module applies
redaction again whenever a result leaves the database for a page or an AI
prompt, so a value that slipped through (an older row, an unusual header name,
a bug) is still masked: sensitive header and query names, secret-looking JSON
keys, ``Bearer``/``Basic`` credentials, ``key=value`` secrets and the
project's current credential values.

Templates receive only the plain dictionaries built here, never the ORM row.
"""

from typing import Any
from urllib.parse import urlsplit

from app.models import TestResult
from app.services import redaction

MAX_HEADERS = 100
MAX_HOPS = 20
MAX_ASSERTIONS = 200


def _headers(value: Any, secrets: list[str]) -> list[list[str]]:
    pairs = []
    for item in (value or [])[:MAX_HEADERS]:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            pairs.append((str(item[0]), str(item[1])))
    return redaction.redact_headers(pairs, secrets)


def _url(value: Any, secrets: list[str]) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        return redaction.redact_text(redaction.redact_url(value, secrets), secrets)
    except ValueError:
        return redaction.redact_text(value, secrets)


def _text(value: Any, secrets: list[str]) -> str | None:
    return redaction.redact_text(value, secrets) if isinstance(value, str) else None


def _request(details: dict[str, Any], secrets: list[str]) -> dict[str, Any]:
    if not details:
        return {}
    view: dict[str, Any] = {
        "method": str(details.get("method") or ""),
        "url": _url(details.get("url"), secrets),
        "headers": _headers(details.get("headers"), secrets),
        "body": redaction.redact_stored_body(details.get("body"), secrets),
        "auth_applied": bool(details.get("auth_applied")),
        "hops": [
            {
                "method": str(hop.get("method") or ""),
                "url": _url(hop.get("url"), secrets),
                "status_code": hop.get("status_code") if isinstance(hop.get("status_code"), int) else None,
                "location": _text(hop.get("location"), secrets),
            }
            for hop in (details.get("hops") or [])[:MAX_HOPS]
            if isinstance(hop, dict)
        ],
    }
    view["http_text"] = _http_request_text(view)
    return view


def _response(details: dict[str, Any], secrets: list[str]) -> dict[str, Any]:
    if not details:
        return {}
    status = details.get("status_code")
    elapsed = details.get("elapsed_ms")
    view: dict[str, Any] = {
        "status_code": status if isinstance(status, int) else None,
        "headers": _headers(details.get("headers"), secrets),
        "body": redaction.redact_stored_body(details.get("body"), secrets),
        "elapsed_ms": elapsed if isinstance(elapsed, (int, float)) else None,
    }
    view["http_text"] = _http_response_text(view)
    return view


def _assertions(items: Any, secrets: list[str]) -> list[dict[str, Any]]:
    out = []
    for item in (items or [])[:MAX_ASSERTIONS]:
        if not isinstance(item, dict):
            continue
        out.append({
            "name": redaction.redact_text(str(item.get("name") or ""), secrets),
            "passed": bool(item.get("passed")),
            "expected": redaction.redact_value(item.get("expected"), secrets),
            "actual": redaction.redact_value(item.get("actual"), secrets),
            "message": redaction.redact_text(str(item.get("message") or ""), secrets),
        })
    return out


def _http_request_text(view: dict[str, Any]) -> str:
    """Raw HTTP/1.1-style request text, convenient for copying into notes or bug reports."""
    lines = []
    if view["url"]:
        parts = urlsplit(view["url"])
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        lines.append(f"{view['method']} {target} HTTP/1.1")
        if parts.netloc and not any(h[0].lower() == "host" for h in view["headers"]):
            lines.append(f"Host: {parts.netloc}")
    else:
        lines.append(f"{view['method']} HTTP/1.1")
    lines += [f"{name}: {value}" for name, value in view["headers"]]
    text = "\n".join(lines)
    if view["body"]["text"]:
        text += "\n\n" + view["body"]["text"]
    return text


def _http_response_text(view: dict[str, Any]) -> str:
    lines = [f"HTTP/1.1 {view['status_code'] or ''}".rstrip()]
    lines += [f"{name}: {value}" for name, value in view["headers"]]
    text = "\n".join(lines)
    if view["body"]["text"]:
        text += "\n\n" + view["body"]["text"]
    return text


def build_result_view(result: TestResult, secrets: list[str]) -> dict[str, Any]:
    """Everything the result page (or an AI prompt) may show about one result, redacted."""
    return {
        "id": result.id,
        "test_run_id": result.test_run_id,
        "test_case_id": result.test_case_id,
        "status": result.status,
        "test_name": redaction.redact_text(result.test_name or "", secrets),
        "http_method": result.http_method,
        "endpoint_path": result.endpoint_path,
        "duration": result.duration,
        "executed_at": result.executed_at,
        "error_message": _text(result.error_message, secrets),
        "assertions": _assertions(result.assertion_results, secrets),
        "request": _request(result.request_details or {}, secrets),
        "response": _response(result.response_details or {}, secrets),
    }
