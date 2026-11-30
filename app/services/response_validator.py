"""Deterministic evaluation of a response against a test's expectations.

Only this module decides whether a test passed. It evaluates the expected status
codes and each declarative condition from the fixed vocabulary in
``app.schemas.test_case``, producing one structured assertion result per check.
No AI is involved.

JSON path semantics (``$``, ``$.field``, ``$[0]``, ``$.items[0].name``):

* ``.field`` only matches an object key; ``[n]`` only matches an array index;
* a key whose value is ``null`` *exists*;
* when the body is not valid JSON, every JSON-path condition fails with an
  explanation (nothing can be checked).
"""

import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any

from app.schemas.test_case import ResponseCondition, regex_problem

# Characters a regex is applied to. Together with the quantifier limits in
# regex_problem this bounds the worst-case matching time per value.
MAX_MATCH_SUBJECT = 1_000
MAX_SCHEMA_ERRORS = 10
MAX_SCHEMA_DEPTH = 64
_TOKEN_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_\-]*)|\[(\d+)\]")
_MISSING = object()


@dataclass
class CapturedResponse:
    status_code: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None

    def json(self) -> Any:
        """Parsed body, or _MISSING when the body is not valid JSON."""
        if not hasattr(self, "_json"):
            try:
                self._json = json.loads(self.body.decode("utf-8")) if self.body.strip() else _MISSING
            except (ValueError, UnicodeDecodeError):
                self._json = _MISSING
        return self._json


@dataclass
class AssertionResult:
    name: str
    expected: Any
    actual: Any
    passed: bool
    message: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------- JSON helpers


def resolve_path(document: Any, path: str) -> Any:
    """Value at ``path`` or _MISSING."""
    if path == "$":
        return document
    current = document
    for key, index in _TOKEN_RE.findall(path[1:]):
        if key:
            if not isinstance(current, dict) or key not in current:
                return _MISSING
            current = current[key]
        else:
            i = int(index)
            if not isinstance(current, list) or i >= len(current):
                return _MISSING
            current = current[i]
    return current


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def has_type(value: Any, expected: str) -> bool:
    actual = json_type(value)
    if expected == "number":
        return actual in ("integer", "number")
    if expected == "integer":
        return actual == "integer" or (actual == "number" and math.isfinite(value) and float(value).is_integer())
    return actual == expected


def json_equal(a: Any, b: Any) -> bool:
    """JSON equality: booleans never equal numbers, 1 equals 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def _short(value: Any, limit: int = 200) -> Any:
    if value is _MISSING:
        return "(missing)"
    text = json.dumps(value, ensure_ascii=False)
    return value if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------------- schema subset


def schema_errors(value: Any, schema: Any, path: str = "$", depth: int = 0) -> list[str]:
    """Validate ``value`` against an (expanded) OpenAPI/JSON Schema subset.

    Supported: type (string or list, plus OpenAPI 3.0 ``nullable``), enum, const,
    properties, required, additionalProperties, items, allOf, anyOf, oneOf,
    minimum/maximum (and exclusive forms), minLength/maxLength, pattern,
    minItems/maxItems. ``format`` and unknown keywords are ignored. Nodes marked
    as circular or truncated by the parser accept any value.
    """
    if depth > MAX_SCHEMA_DEPTH or not isinstance(schema, dict) or schema.get("x-circular") or schema.get("x-truncated"):
        return []
    errors: list[str] = []

    types = schema.get("type")
    if types is not None:
        allowed = [types] if isinstance(types, str) else list(types)
        if schema.get("nullable") is True:
            allowed.append("null")
        if not any(has_type(value, t) for t in allowed):
            return [f"{path}: expected {' or '.join(allowed)}, got {json_type(value)}"]
    elif value is None and schema.get("nullable") is False:
        return [f"{path}: null is not allowed"]

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(json_equal(value, option) for option in schema["enum"]):
            errors.append(f"{path}: {_short(value)} is not one of the allowed values")
    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(f"{path}: must equal {_short(schema['const'])}")

    if isinstance(value, dict):
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for name in schema.get("required", []) if isinstance(schema.get("required"), list) else []:
            if name not in value:
                errors.append(f"{path}: missing required property {name!r}")
        for name, item in value.items():
            if name in properties:
                errors.extend(schema_errors(item, properties[name], f"{path}.{name}", depth + 1))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property {name!r}")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors.extend(schema_errors(item, schema["additionalProperties"], f"{path}.{name}", depth + 1))
    if isinstance(value, list):
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(value):
                errors.extend(schema_errors(item, schema["items"], f"{path}[{i}]", depth + 1))
                if len(errors) >= MAX_SCHEMA_ERRORS:
                    break
        _bound(errors, path, len(value), schema, "minItems", "maxItems", "items")
    if isinstance(value, str):
        _bound(errors, path, len(value), schema, "minLength", "maxLength", "characters")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and len(pattern) <= 500 and regex_problem(pattern) is None:
            try:
                if re.search(pattern, value[:MAX_MATCH_SUBJECT]) is None:
                    errors.append(f"{path}: does not match pattern {pattern!r}")
            except re.error:
                pass  # an invalid pattern in the spec is not the API's fault
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        _numeric_bounds(errors, path, value, schema)

    for sub in schema.get("allOf", []) if isinstance(schema.get("allOf"), list) else []:
        errors.extend(schema_errors(value, sub, path, depth + 1))
    if isinstance(schema.get("anyOf"), list) and schema["anyOf"]:
        if all(schema_errors(value, sub, path, depth + 1) for sub in schema["anyOf"]):
            errors.append(f"{path}: does not match any of the allowed schemas (anyOf)")
    if isinstance(schema.get("oneOf"), list) and schema["oneOf"]:
        matches = sum(1 for sub in schema["oneOf"] if not schema_errors(value, sub, path, depth + 1))
        if matches != 1:
            errors.append(f"{path}: must match exactly one schema (oneOf), matched {matches}")
    return errors[:MAX_SCHEMA_ERRORS]


def _bound(errors: list[str], path: str, size: int, schema: dict, low_key: str, high_key: str, unit: str) -> None:
    low, high = schema.get(low_key), schema.get(high_key)
    if isinstance(low, int) and size < low:
        errors.append(f"{path}: needs at least {low} {unit}, has {size}")
    if isinstance(high, int) and size > high:
        errors.append(f"{path}: allows at most {high} {unit}, has {size}")


def _numeric_bounds(errors: list[str], path: str, value: float, schema: dict) -> None:
    minimum, maximum = schema.get("minimum"), schema.get("maximum")
    ex_min, ex_max = schema.get("exclusiveMinimum"), schema.get("exclusiveMaximum")
    # OpenAPI 3.0 uses boolean exclusive flags; 3.1 uses numbers.
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        if value < minimum or (ex_min is True and value == minimum):
            errors.append(f"{path}: {value} is below the minimum {minimum}")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        if value > maximum or (ex_max is True and value == maximum):
            errors.append(f"{path}: {value} is above the maximum {maximum}")
    if isinstance(ex_min, (int, float)) and not isinstance(ex_min, bool) and value <= ex_min:
        errors.append(f"{path}: {value} must be greater than {ex_min}")
    if isinstance(ex_max, (int, float)) and not isinstance(ex_max, bool) and value >= ex_max:
        errors.append(f"{path}: {value} must be less than {ex_max}")


def response_schema_for(endpoint: dict[str, Any] | None, status: int) -> Any:
    """JSON schema documented for ``status`` (exact, then NXX, then default), or None."""
    if not endpoint:
        return None
    by_status = {str(r["status"]).upper(): r for r in endpoint.get("responses", [])}
    for key in (str(status), f"{str(status)[0]}XX", "DEFAULT"):
        response = by_status.get(key)
        if response is None:
            continue
        for media_type, media in (response.get("content") or {}).items():
            if "json" in media_type.lower() and media.get("schema") is not None:
                return media["schema"]
        return None
    return None


# ---------------------------------------------------------------------- evaluation


def evaluate(
    expected_status_codes: list[int],
    conditions: list[ResponseCondition],
    response: CapturedResponse,
    endpoint: dict[str, Any] | None = None,
) -> list[AssertionResult]:
    results = [
        AssertionResult(
            name="status_code",
            expected=expected_status_codes,
            actual=response.status_code,
            passed=response.status_code in expected_status_codes,
            message=(
                f"Status {response.status_code} is expected."
                if response.status_code in expected_status_codes
                else f"Expected status {' or '.join(map(str, expected_status_codes))}, got {response.status_code}."
            ),
        )
    ]
    for condition in conditions:
        results.append(_evaluate_condition(condition, response, endpoint))
    return results


def _evaluate_condition(c: ResponseCondition, response: CapturedResponse, endpoint: dict[str, Any] | None) -> AssertionResult:
    label = f"{c.type}({c.path})" if c.path else c.type

    def result(passed: bool, actual: Any, message: str, expected: Any = c.value) -> AssertionResult:
        return AssertionResult(name=label, expected=expected, actual=actual, passed=passed, message=message)

    if c.type == "header_exists":
        value = response.header(c.path)
        return result(value is not None, "present" if value is not None else "(missing)",
                      f"Header {c.path} is present." if value is not None else f"Header {c.path} is missing.", "present")

    document = response.json()
    if c.type == "body_is_json":
        ok = document is not _MISSING
        return result(ok, json_type(document) if ok else "not JSON",
                      "The body is valid JSON." if ok else "The body is not valid JSON.", "valid JSON")

    if document is _MISSING:
        return result(False, "not JSON", "The response body is not valid JSON, so this could not be checked.")

    if c.type == "matches_response_schema":
        schema = response_schema_for(endpoint, response.status_code)
        if schema is None:
            return result(False, "(no schema)", f"The specification documents no JSON schema for status {response.status_code}.",
                          "documented schema")
        problems = schema_errors(document, schema)
        return result(not problems, problems or "valid",
                      "The body matches the documented schema." if not problems else "; ".join(problems[:3]),
                      "documented schema")

    value = resolve_path(document, c.path)
    found = value is not _MISSING
    if c.type == "json_path_exists":
        return result(found, _short(value), f"{c.path} {'exists' if found else 'does not exist'}.", "exists")
    if c.type == "json_path_not_exists":
        return result(not found, _short(value), f"{c.path} {'exists' if found else 'does not exist'}.", "does not exist")
    if not found:
        return result(False, "(missing)", f"{c.path} does not exist.")

    if c.type == "json_path_equals":
        ok = json_equal(value, c.value)
        return result(ok, _short(value), f"{c.path} equals {_short(c.value)}." if ok
                      else f"{c.path} is {_short(value)}, expected {_short(c.value)}.")
    if c.type == "json_path_type":
        ok = has_type(value, str(c.value))
        return result(ok, json_type(value), f"{c.path} is {'a' if ok else 'not a'} {c.value} (it is {json_type(value)}).")
    if c.type == "json_path_matches":
        if not isinstance(value, str):
            return result(False, json_type(value), f"{c.path} is {json_type(value)}, not a string.")
        problem = regex_problem(str(c.value))
        if problem:  # stored before the rule existed; refuse rather than risk a hang
            return result(False, _short(value), f"The pattern was not evaluated: {problem}.")
        ok = re.search(str(c.value), value[:MAX_MATCH_SUBJECT]) is not None
        return result(ok, _short(value), f"{c.path} {'matches' if ok else 'does not match'} /{c.value}/.")
    if c.type == "json_array_min_length":
        if not isinstance(value, list):
            return result(False, json_type(value), f"{c.path} is {json_type(value)}, not an array.")
        ok = len(value) >= int(c.value)
        return result(ok, len(value), f"{c.path} has {len(value)} item(s); at least {c.value} expected.")
    return result(False, None, f"Unknown condition type {c.type!r}.")  # unreachable: schema restricts types
