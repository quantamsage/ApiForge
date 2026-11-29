"""Remove credentials and other secrets from request/response snapshots before storage.

Everything the engine persists (and later shows, or may send to the AI for
failure analysis) passes through these functions. Redaction is layered:

* known secret values (the project's token, key, password and derived Basic
  credential) are replaced wherever they appear - headers, URLs, bodies;
* sensitive header and query names are masked regardless of value;
* JSON bodies have the values of secret-looking keys masked;
* free text has ``Bearer``/``Basic`` credentials and ``key=value`` secrets masked.
"""

import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"
MAX_STORED_BODY_CHARS = 16 * 1024

SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-access-token",
    "x-csrf-token",
    "x-xsrf-token",
}
_SECRET_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[-_]?key|apikey|auth|credential|session|cookie|private[-_]?key|signature)",
    re.I,
)
_BEARER_RE = re.compile(r"\b(Bearer|Basic|Token)\s{1,5}[A-Za-z0-9\-._~+/=]{6,}", re.I)
# Bounded repetitions keep this linear on large, adversarial bodies.
_KV_SECRET_RE = re.compile(
    r"(?<![\w-])(?P<key>[\w-]{0,40}(?:password|passwd|secret|token|api[-_]?key|apikey)[\w-]{0,40})"
    r"(?P<sep>\s{0,5}[=:]\s{0,5}\"?)(?P<val>[^\s\"&,;}]{3,500})",
    re.I,
)


def is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    return lowered in SENSITIVE_HEADERS or bool(_SECRET_KEY_RE.search(lowered))


def _scrub_values(text: str, secrets: list[str]) -> str:
    for secret in sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
        encoded = quote(secret, safe="")
        if encoded != secret:
            text = text.replace(encoded, REDACTED)
    return text


def redact_text(text: str, secrets: list[str]) -> str:
    text = _scrub_values(text, secrets)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    return _KV_SECRET_RE.sub(lambda m: f"{m.group('key')}{m.group('sep')}{REDACTED}", text)


def redact_headers(
    headers: list[tuple[str, str]], secrets: list[str], extra_names: set[str] | None = None
) -> list[list[str]]:
    extra = {n.lower() for n in (extra_names or set())}
    result = []
    for name, value in headers:
        if is_sensitive_name(name) or name.lower() in extra:
            result.append([name, REDACTED])
        else:
            result.append([name, redact_text(value, secrets)])
    return result


def redact_url(url: str, secrets: list[str], extra_query_names: set[str] | None = None) -> str:
    extra = {n.lower() for n in (extra_query_names or set())}
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}" if ":" not in netloc else f"[{netloc}]:{parts.port}"
    elif ":" in netloc:
        netloc = f"[{netloc}]"
    query = [
        (k, REDACTED if (is_sensitive_name(k) or k.lower() in extra) else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, urlencode(query, quote_via=quote, safe="[]"), ""))
    return _scrub_values(rebuilt, secrets)


def _redact_json(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, dict):
        return {
            k: (REDACTED if isinstance(k, str) and is_sensitive_name(k) and v not in (None, "") else _redact_json(v, secrets))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(v, secrets) for v in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def redact_body(body: bytes | None, secrets: list[str]) -> dict[str, Any]:
    """Return a storable, redacted and size-limited view of a body."""
    if not body:
        return {"text": "", "truncated": False, "size": 0}
    size = len(body)
    text = body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        redacted = redact_text(text, secrets)
    else:
        redacted = json.dumps(_redact_json(parsed, secrets), indent=2, ensure_ascii=False)
        redacted = _scrub_values(redacted, secrets)  # secrets embedded in keys or numbers
    truncated = len(redacted) > MAX_STORED_BODY_CHARS
    if truncated:
        redacted = redacted[:MAX_STORED_BODY_CHARS]
    return {"text": redacted, "truncated": truncated, "size": size}


def scrub_secrets(text: str, secrets: list[str]) -> str:
    """Replace known secret values (plain and URL-encoded) with the placeholder."""
    return _scrub_values(text, secrets)


def redact_value(value: Any, secrets: list[str]) -> Any:
    """Redact a JSON-like value: secret-looking keys, credentials in strings, known secrets."""
    return _redact_json(value, secrets)


def redact_stored_body(body: Any, secrets: list[str]) -> dict[str, Any]:
    """Re-redact a body snapshot that was already stored (defence in depth before display)."""
    if not isinstance(body, dict):
        return {"text": "", "truncated": False, "size": 0}
    text = body.get("text") if isinstance(body.get("text"), str) else ""
    try:
        parsed = json.loads(text) if text else None
    except ValueError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        text = _scrub_values(json.dumps(_redact_json(parsed, secrets), indent=2, ensure_ascii=False), secrets)
    else:
        text = redact_text(text, secrets)
    size = body.get("size")
    return {
        "text": text,
        "truncated": bool(body.get("truncated")),
        "size": size if isinstance(size, int) else len(text.encode()),
    }
