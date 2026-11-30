"""Schemas for test cases: the canonical stored form, and the raw shape the AI returns.

A test case is *data*, never code. It describes one HTTP request and a list of
declarative expectations drawn from a small fixed vocabulary that the Phase 4
engine evaluates deterministically. Nothing in a test case is ever executed or
rendered as a template.

Two models are defined here:

* :class:`TestDefinition` - the canonical, strictly validated form that is stored
  and later executed. Both AI-generated tests and human edits end up here.
* :class:`AIGeneratedTest` - the flat, string-typed shape requested from the AI
  through structured outputs. It is converted to a ``TestDefinition`` (and so
  validated again) before anything is stored.
"""

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
TEST_CATEGORIES = ("positive", "negative", "edge_case")
Category = Literal["positive", "negative", "edge_case"]

CONDITION_TYPES = (
    "json_path_exists",
    "json_path_not_exists",
    "json_path_equals",
    "json_path_type",
    "json_path_matches",
    "json_array_min_length",
    "header_exists",
    "body_is_json",
    "matches_response_schema",
)
ConditionType = Literal[
    "json_path_exists",
    "json_path_not_exists",
    "json_path_equals",
    "json_path_type",
    "json_path_matches",
    "json_array_min_length",
    "header_exists",
    "body_is_json",
    "matches_response_schema",
]
JSON_TYPES = ("string", "number", "integer", "boolean", "array", "object", "null")

# Limits keep stored tests (and later requests) bounded.
MAX_NAME = 200
MAX_DESCRIPTION = 2000
MAX_REASON = 1000
MAX_PARAMS = 30
MAX_PARAM_VALUE = 2000
MAX_BODY_BYTES = 64 * 1024
MAX_CONDITIONS = 20
MAX_STATUS_CODES = 5
MAX_REGEX = 200
MAX_EQUALS_VALUE_BYTES = 4096

# $ / $.field / $.items[0].name - a deliberately tiny JSONPath subset.
JSON_PATH_RE = re.compile(r"^\$(?:\.[A-Za-z_][A-Za-z0-9_\-]*|\[\d{1,6}\])*$")
# RFC 7230 token characters for header names.
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}$")
MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]{1,64}/[A-Za-z0-9!#$&^_.+-]{1,64}(?:\s*;\s*[A-Za-z0-9_-]+=[A-Za-z0-9_.\"-]+)*$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Patterns that invite catastrophic backtracking: a quantified group that itself
# contains a quantifier, e.g. (a+)+, or an alternation, e.g. (a|aa)*; and
# back-references.
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*}][^)]*\)\s*[+*{]")
_QUANTIFIED_ALTERNATION_RE = re.compile(r"\([^)]*\|[^)]*\)\s*[+*{]")
_BACKREFERENCE_RE = re.compile(r"\\[1-9]|\(\?P=")


# Quantifier budgets. Adjacent unbounded quantifiers that can match the same
# characters (a*a*a*b, .*x.*x.*x) backtrack polynomially, and many optional items
# (a?a?a?...aaa) exponentially, even without nesting. A pattern is split into
# segments at literal characters that no unbounded atom can match (the "@" in
# [a-z]+@[a-z]+): backtracking cannot move across such a separator, so the
# budgets below apply per segment, with a looser cap on the whole pattern.
MAX_UNBOUNDED_PER_SEGMENT = 2
MAX_UNBOUNDED_TOTAL = 4
MAX_VARIABLE_PER_SEGMENT = 6
MAX_VARIABLE_TOTAL = 10
_LARGE_REPEAT = 16
_BRACE_QUANTIFIER_RE = re.compile(r"\{(\d*)(,?)(\d*)\}")


def _skip_class(pattern: str, i: int) -> int:
    """Index just after the character class starting at ``pattern[i] == '['``."""
    n = len(pattern)
    i += 1
    if i < n and pattern[i] == "^":
        i += 1
    if i < n and pattern[i] == "]":  # a leading ] is a literal
        i += 1
    while i < n and pattern[i] != "]":
        i += 2 if pattern[i] == "\\" else 1
    return i + 1


def _skip_group(pattern: str, i: int) -> int:
    """Index just after the group starting at ``pattern[i] == '('``."""
    depth, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i = _skip_class(pattern, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _quantifier_at(pattern: str, i: int) -> tuple[str | None, int]:
    """Kind of quantifier at ``i`` ("unbounded", "variable" or None) and the index after it."""
    if i >= len(pattern):
        return None, i
    ch = pattern[i]
    kind: str | None = None
    if ch in "*+":
        kind, i = "unbounded", i + 1
    elif ch == "?":
        kind, i = "variable", i + 1
    elif ch == "{":
        m = _BRACE_QUANTIFIER_RE.match(pattern, i)
        if not (m and (m.group(1) or m.group(3))):
            return None, i
        low, comma, high = m.group(1), m.group(2), m.group(3)
        if comma and (not high or int(high) > _LARGE_REPEAT):
            kind = "unbounded"
        elif comma and high != low:
            kind = "variable"
        i = m.end()
    else:
        return None, i
    if i < len(pattern) and pattern[i] in "?+":  # lazy or possessive modifier
        i += 1
    return kind, i


def _tokens(pattern: str) -> list[tuple[str, str | None]]:
    """Top-level (atom source, quantifier kind) pairs; groups are analysed recursively."""
    tokens: list[tuple[str, str | None]] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            j = i + 2
        elif ch == "[":
            j = _skip_class(pattern, i)
        elif ch == "(":
            j = _skip_group(pattern, i)
        else:
            j = i + 1
        atom = pattern[i:j]
        kind, i = _quantifier_at(pattern, j)
        tokens.append((atom, kind))
        if atom.startswith("(") and len(atom) > 2:
            inner = atom[1:-1]
            if inner.startswith("?"):  # (?:...), (?P<name>...), lookarounds
                inner = re.sub(r"^\?(?:P<\w+>|<?[=!]|[:>]|[aiLmsux-]+:)?", "", inner)
            tokens.extend(("(", k) for _a, k in _tokens(inner) if k)  # inner quantifiers count, never separate
    return tokens


def _literal_char(atom: str) -> str | None:
    if len(atom) == 1 and atom not in ".^$|()[]{}*+?":
        return atom
    if len(atom) == 2 and atom[0] == "\\" and not atom[1].isalnum():
        return atom[1]
    return None


def _budget_problem(pattern: str) -> str | None:
    tokens = _tokens(pattern)
    unbounded_atoms = [a for a, k in tokens if k == "unbounded"]

    def separates(char: str) -> bool:
        for atom in unbounded_atoms:
            try:
                if atom == "(" or re.fullmatch(atom, char, re.S):
                    return False
            except re.error:
                return False
        return True

    total_unbounded = total_variable = seg_unbounded = seg_variable = 0
    for atom, kind in tokens:
        if kind is None:
            char = _literal_char(atom)
            if char is not None and separates(char):
                seg_unbounded = seg_variable = 0
            continue
        total_variable += 1
        seg_variable += 1
        if kind == "unbounded":
            total_unbounded += 1
            seg_unbounded += 1
        if seg_unbounded > MAX_UNBOUNDED_PER_SEGMENT or total_unbounded > MAX_UNBOUNDED_TOTAL:
            return "too many unbounded quantifiers (*, +, {n,}) that can match the same text"
        if seg_variable > MAX_VARIABLE_PER_SEGMENT or total_variable > MAX_VARIABLE_TOTAL:
            return "too many variable quantifiers (*, +, ?, {n,m})"
        if seg_unbounded == MAX_UNBOUNDED_PER_SEGMENT and seg_variable - seg_unbounded > 1:
            return "two adjacent unbounded quantifiers may be combined with at most one optional part"
    return None


def regex_problem(pattern: str) -> str | None:
    """Why a regular expression is unsafe to run against untrusted text, or None."""
    problem = _budget_problem(pattern)
    if problem:
        return problem
    if _NESTED_QUANTIFIER_RE.search(pattern):
        return "nested quantifiers are not allowed"
    if _QUANTIFIED_ALTERNATION_RE.search(pattern):
        return "repeated groups containing alternatives (a|b)* are not allowed"
    if _BACKREFERENCE_RE.search(pattern):
        return "back-references are not allowed"
    return None

# Authentication is applied by the execution engine from the project's encrypted
# credentials, so tests may never carry credentials of their own.
FORBIDDEN_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    # set by the HTTP client / engine
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
}
_SECRET_NAME_RE = re.compile(r"(auth|token|secret|api[-_]?key|apikey|session|cookie|password|passwd|credential)", re.I)


def is_secret_name(name: str) -> bool:
    return name.lower() in FORBIDDEN_HEADERS or bool(_SECRET_NAME_RE.search(name))


def _no_control_chars(value: str, what: str) -> str:
    if _CONTROL_RE.search(value):
        raise ValueError(f"{what} must not contain control characters or line breaks.")
    return value


class NameValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    value: str = Field(max_length=MAX_PARAM_VALUE)

    @field_validator("name", "value")
    @classmethod
    def _printable(cls, v: str) -> str:
        return _no_control_chars(v, "Names and values")


class ResponseCondition(BaseModel):
    """One declarative expectation about the response."""

    model_config = ConfigDict(extra="forbid")

    type: ConditionType
    path: str = ""
    value: Any = None

    @model_validator(mode="after")
    def _check(self) -> "ResponseCondition":
        t = self.type
        if t.startswith("json_"):
            if not JSON_PATH_RE.fullmatch(self.path):
                raise ValueError(f"{t}: path must look like $, $.field or $.items[0].name (got {self.path!r}).")
        elif t == "header_exists":
            if not HEADER_NAME_RE.fullmatch(self.path):
                raise ValueError("header_exists: path must be a header name.")
        elif self.path:
            raise ValueError(f"{t} does not take a path.")

        if t in ("json_path_exists", "json_path_not_exists", "header_exists", "body_is_json", "matches_response_schema"):
            if self.value is not None:
                raise ValueError(f"{t} does not take a value.")
        elif t == "json_path_equals":
            if len(json.dumps(self.value)) > MAX_EQUALS_VALUE_BYTES:
                raise ValueError("json_path_equals: value is too large.")
        elif t == "json_path_type":
            if self.value not in JSON_TYPES:
                raise ValueError(f"json_path_type: value must be one of {', '.join(JSON_TYPES)}.")
        elif t == "json_path_matches":
            if not isinstance(self.value, str) or not 0 < len(self.value) <= MAX_REGEX:
                raise ValueError(f"json_path_matches: value must be a regular expression of 1-{MAX_REGEX} characters.")
            problem = regex_problem(self.value)
            if problem:
                raise ValueError(f"json_path_matches: {problem}.")
            try:
                re.compile(self.value)
            except re.error as exc:
                raise ValueError(f"json_path_matches: invalid regular expression ({exc}).") from exc
        elif t == "json_array_min_length":
            if isinstance(self.value, bool) or not isinstance(self.value, int) or not 0 <= self.value <= 10_000:
                raise ValueError("json_array_min_length: value must be a whole number between 0 and 10000.")
        return self


class RequestBody(BaseModel):
    """Either a JSON value, or raw text (used for deliberately malformed bodies)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["json", "raw"]
    json_value: Any = None
    raw_text: str | None = None
    content_type: str = "application/json"

    @field_validator("content_type")
    @classmethod
    def _media_type(cls, v: str) -> str:
        if not MEDIA_TYPE_RE.fullmatch(v.strip()):
            raise ValueError("Content type must look like type/subtype.")
        return v.strip()

    @model_validator(mode="after")
    def _check(self) -> "RequestBody":
        if self.kind == "json":
            if self.raw_text is not None:
                raise ValueError("A JSON body must not also have raw text.")
            size = len(json.dumps(self.json_value).encode("utf-8"))
        else:
            if self.raw_text is None or self.json_value is not None:
                raise ValueError("A raw body needs raw text (and no JSON value).")
            size = len(self.raw_text.encode("utf-8"))
        if size > MAX_BODY_BYTES:
            raise ValueError(f"Request body must be at most {MAX_BODY_BYTES // 1024} KB.")
        return self


class TestDefinition(BaseModel):
    """Canonical test case, validated independently of where it came from."""

    __test__ = False  # not a pytest test class
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=MAX_NAME)
    description: str = Field(default="", max_length=MAX_DESCRIPTION)
    category: Category
    reason: str = Field(default="", max_length=MAX_REASON)

    endpoint_path: str = Field(min_length=1, max_length=2048)
    http_method: str
    # False sends the request without the project's credentials (e.g. to check
    # that the API rejects unauthenticated calls).
    use_auth: bool = True

    path_params: list[NameValue] = Field(default_factory=list, max_length=MAX_PARAMS)
    query_params: list[NameValue] = Field(default_factory=list, max_length=MAX_PARAMS)
    headers: list[NameValue] = Field(default_factory=list, max_length=MAX_PARAMS)
    body: RequestBody | None = None

    expected_status_codes: list[int] = Field(min_length=1, max_length=MAX_STATUS_CODES)
    expected_conditions: list[ResponseCondition] = Field(default_factory=list, max_length=MAX_CONDITIONS)

    @field_validator("http_method")
    @classmethod
    def _method(cls, v: str) -> str:
        method = v.strip().upper()
        if method not in HTTP_METHODS:
            raise ValueError(f"HTTP method must be one of {', '.join(HTTP_METHODS)}.")
        return method

    @field_validator("endpoint_path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("Endpoint path must start with '/'.")
        return _no_control_chars(v, "Endpoint path")

    @field_validator("expected_status_codes")
    @classmethod
    def _statuses(cls, v: list[int]) -> list[int]:
        if any(isinstance(code, bool) or not 100 <= code <= 599 for code in v):
            raise ValueError("Expected status codes must be between 100 and 599.")
        return sorted(set(v))

    @field_validator("headers")
    @classmethod
    def _headers(cls, v: list[NameValue]) -> list[NameValue]:
        for header in v:
            if not HEADER_NAME_RE.fullmatch(header.name):
                raise ValueError(f"Header name {header.name!r} is not a valid HTTP header name.")
            if is_secret_name(header.name):
                raise ValueError(
                    f"Header {header.name!r} is not allowed: authentication is applied from the project's "
                    "stored credentials, never from test data."
                )
        return v

    @field_validator("query_params")
    @classmethod
    def _query(cls, v: list[NameValue]) -> list[NameValue]:
        for param in v:
            if is_secret_name(param.name):
                raise ValueError(f"Query parameter {param.name!r} looks like a credential and is not allowed.")
        return v

    @field_validator("path_params")
    @classmethod
    def _path_params(cls, v: list[NameValue]) -> list[NameValue]:
        names = [p.name for p in v]
        if len(names) != len(set(names)):
            raise ValueError("Path parameters must not repeat.")
        return v

    @model_validator(mode="after")
    def _body_vs_method(self) -> "TestDefinition":
        if self.body is not None and self.http_method in ("GET", "HEAD", "OPTIONS"):
            raise ValueError(f"{self.http_method} requests must not have a body.")
        return self

    # ------------------------------------------------------------------ storage

    def request_configuration(self) -> dict[str, Any]:
        return {
            "use_auth": self.use_auth,
            "path_params": [p.model_dump() for p in self.path_params],
            "query_params": [p.model_dump() for p in self.query_params],
            "headers": [h.model_dump() for h in self.headers],
            "body": self.body.model_dump() if self.body else None,
        }

    def expected_results(self) -> dict[str, Any]:
        return {
            "status_codes": self.expected_status_codes,
            "conditions": [c.model_dump() for c in self.expected_conditions],
        }

    @classmethod
    def from_stored(cls, test_case: Any) -> "TestDefinition":
        request = test_case.request_configuration or {}
        expected = test_case.expected_results or {}
        return cls(
            name=test_case.name,
            description=test_case.description,
            category=test_case.category,
            reason=test_case.generation_reason,
            endpoint_path=test_case.endpoint_path,
            http_method=test_case.http_method,
            use_auth=request.get("use_auth", True),
            path_params=request.get("path_params", []),
            query_params=request.get("query_params", []),
            headers=request.get("headers", []),
            body=request.get("body"),
            expected_status_codes=expected.get("status_codes", []),
            expected_conditions=expected.get("conditions", []),
        )

    def signature(self) -> str:
        """Stable fingerprint of what the test *does* (not what it is called).

        Two tests with the same method, path, parameters, headers, body, auth
        setting and expected status codes are duplicates even if their names or
        descriptions differ.
        """
        canonical = {
            "method": self.http_method,
            "path": self.endpoint_path,
            "use_auth": self.use_auth,
            "path_params": sorted((p.name, p.value) for p in self.path_params),
            "query_params": sorted((p.name, p.value) for p in self.query_params),
            "headers": sorted((h.name.lower(), h.value) for h in self.headers),
            "body": None
            if self.body is None
            else [self.body.kind, self.body.content_type.lower(), self.body.json_value, self.body.raw_text],
            "status": self.expected_status_codes,
        }
        encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------- AI output


class _AINameValue(BaseModel):
    name: str
    value: str


class _AICondition(BaseModel):
    type: str
    path: str
    # JSON text of the expected value, or null.
    value_json: str | None


class AIGeneratedTest(BaseModel):
    """The flat shape requested from the AI. Values arrive as strings and are
    parsed and validated when converting to :class:`TestDefinition`."""

    name: str
    description: str
    category: str
    reason: str
    endpoint_path: str
    http_method: str
    use_auth: bool
    path_params: list[_AINameValue]
    query_params: list[_AINameValue]
    headers: list[_AINameValue]
    body_kind: str  # "none", "json" or "raw"
    body_text: str | None
    content_type: str | None
    expected_status_codes: list[int]
    expected_conditions: list[_AICondition]

    def to_definition(self) -> TestDefinition:
        """Convert and fully validate. Raises ValueError with a readable message."""
        body: dict[str, Any] | None
        kind = self.body_kind.strip().lower()
        if kind == "none":
            body = None
        elif kind == "json":
            try:
                value = json.loads(self.body_text or "")
            except json.JSONDecodeError as exc:
                raise ValueError("body_kind is 'json' but body_text is not valid JSON.") from exc
            body = {"kind": "json", "json_value": value, "content_type": self.content_type or "application/json"}
        elif kind == "raw":
            if self.body_text is None:
                raise ValueError("body_kind is 'raw' but body_text is missing.")
            body = {"kind": "raw", "raw_text": self.body_text, "content_type": self.content_type or "application/json"}
        else:
            raise ValueError(f"Unknown body_kind {self.body_kind!r}.")

        conditions = []
        for condition in self.expected_conditions:
            value = None
            if condition.value_json is not None and condition.value_json.strip() != "":
                try:
                    value = json.loads(condition.value_json)
                except json.JSONDecodeError as exc:
                    # A bare type name or regex is unambiguous text; accept it as a string.
                    # json_path_equals must be real JSON, since "1" and 1 differ.
                    if condition.type not in ("json_path_type", "json_path_matches"):
                        raise ValueError(f"Condition {condition.type!r} has a value that is not valid JSON.") from exc
                    value = condition.value_json.strip()
            conditions.append({"type": condition.type, "path": condition.path, "value": value})

        try:
            return TestDefinition(
                name=self.name,
                description=self.description,
                category=self.category,
                reason=self.reason,
                endpoint_path=self.endpoint_path,
                http_method=self.http_method,
                use_auth=self.use_auth,
                path_params=[p.model_dump() for p in self.path_params],
                query_params=[p.model_dump() for p in self.query_params],
                headers=[h.model_dump() for h in self.headers],
                body=body,
                expected_status_codes=self.expected_status_codes,
                expected_conditions=conditions,
            )
        except ValidationError as exc:
            raise ValueError(format_validation_error(exc)) from exc


def format_validation_error(exc: ValidationError, limit: int = 3) -> str:
    """Compact, user-facing summary of a Pydantic validation error."""
    parts = []
    for error in exc.errors()[:limit]:
        where = ".".join(str(p) for p in error["loc"])
        message = error["msg"].removeprefix("Value error, ")
        parts.append(f"{where}: {message}" if where else message)
    extra = len(exc.errors()) - limit
    if extra > 0:
        parts.append(f"and {extra} more problem(s)")
    return "; ".join(parts)


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


_NAME_VALUE_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "value": {"type": "string"}},
    "required": ["name", "value"],
    "additionalProperties": False,
}

# JSON Schema sent to the AI (structured outputs). Only structural constraints
# are expressed here; lengths and semantics are enforced by TestDefinition.
GENERATION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "category": {"type": "string", "enum": list(TEST_CATEGORIES)},
                    "reason": {"type": "string"},
                    "endpoint_path": {"type": "string"},
                    "http_method": {"type": "string", "enum": list(HTTP_METHODS)},
                    "use_auth": {"type": "boolean"},
                    "path_params": {"type": "array", "items": _NAME_VALUE_SCHEMA},
                    "query_params": {"type": "array", "items": _NAME_VALUE_SCHEMA},
                    "headers": {"type": "array", "items": _NAME_VALUE_SCHEMA},
                    "body_kind": {"type": "string", "enum": ["none", "json", "raw"]},
                    "body_text": _nullable({"type": "string"}),
                    "content_type": _nullable({"type": "string"}),
                    "expected_status_codes": {"type": "array", "items": {"type": "integer"}},
                    "expected_conditions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": list(CONDITION_TYPES)},
                                "path": {"type": "string"},
                                "value_json": _nullable({"type": "string"}),
                            },
                            "required": ["type", "path", "value_json"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": [
                    "name",
                    "description",
                    "category",
                    "reason",
                    "endpoint_path",
                    "http_method",
                    "use_auth",
                    "path_params",
                    "query_params",
                    "headers",
                    "body_kind",
                    "body_text",
                    "content_type",
                    "expected_status_codes",
                    "expected_conditions",
                ],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["tests", "notes"],
    "additionalProperties": False,
}
