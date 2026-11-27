import json

import pytest

from app.schemas.test_case import ResponseCondition
from app.services.response_validator import (
    CapturedResponse,
    evaluate,
    has_type,
    json_equal,
    resolve_path,
    response_schema_for,
    schema_errors,
)

PET = {"id": 1, "name": "Rex", "tag": None, "tags": ["a", "b"], "owner": {"email": "o@x.io"}, "price": 9.5}


def resp(body=PET, status=200, headers=None) -> CapturedResponse:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return CapturedResponse(status, headers or [("Content-Type", "application/json")], raw)


def cond(type_: str, path: str = "", value=None) -> ResponseCondition:
    return ResponseCondition(type=type_, path=path, value=value)


def check(condition: ResponseCondition, response: CapturedResponse | None = None, endpoint=None) -> bool:
    results = evaluate([200], [condition], response or resp(), endpoint)
    assert results[0].name == "status_code"
    return results[1].passed


def test_status_code_assertion() -> None:
    [ok] = evaluate([200, 201], [], resp(status=201))
    [bad] = evaluate([200], [], resp(status=404))
    assert ok.passed and not bad.passed
    assert bad.expected == [200] and bad.actual == 404 and "got 404" in bad.message


@pytest.mark.parametrize(
    ("path", "expected"),
    [("$", PET), ("$.id", 1), ("$.tag", None), ("$.tags[1]", "b"), ("$.owner.email", "o@x.io")],
)
def test_resolve_path(path, expected) -> None:
    assert resolve_path(PET, path) == expected


@pytest.mark.parametrize("path", ["$.missing", "$.tags[5]", "$.id.deeper", "$.owner[0]", "$.tags.length"])
def test_resolve_missing(path) -> None:
    assert not check(cond("json_path_exists", path))
    assert check(cond("json_path_not_exists", path))


def test_null_value_exists() -> None:
    assert check(cond("json_path_exists", "$.tag"))
    assert not check(cond("json_path_not_exists", "$.tag"))


@pytest.mark.parametrize(
    ("path", "value", "passed"),
    [
        ("$.id", 1, True),
        ("$.id", 1.0, True),
        ("$.id", "1", False),
        ("$.id", True, False),
        ("$.tag", None, True),
        ("$.tags", ["a", "b"], True),
        ("$.owner", {"email": "o@x.io"}, True),
        ("$.missing", None, False),
    ],
)
def test_equals(path, value, passed) -> None:
    assert check(cond("json_path_equals", path, value)) is passed


@pytest.mark.parametrize(
    ("path", "type_", "passed"),
    [
        ("$.id", "integer", True),
        ("$.id", "number", True),
        ("$.price", "integer", False),
        ("$.price", "number", True),
        ("$.name", "string", True),
        ("$.tag", "null", True),
        ("$.tags", "array", True),
        ("$.owner", "object", True),
        ("$.id", "boolean", False),
    ],
)
def test_type(path, type_, passed) -> None:
    assert check(cond("json_path_type", path, type_)) is passed


def test_matches() -> None:
    assert check(cond("json_path_matches", "$.owner.email", r"^[^@]+@[^@]+$"))
    assert not check(cond("json_path_matches", "$.name", r"^\d+$"))
    assert not check(cond("json_path_matches", "$.id", r"1"))  # numbers are not strings


def test_array_min_length() -> None:
    assert check(cond("json_array_min_length", "$.tags", 2))
    assert not check(cond("json_array_min_length", "$.tags", 3))
    assert not check(cond("json_array_min_length", "$.name", 0))


def test_header_exists_case_insensitive() -> None:
    assert check(cond("header_exists", "content-type"))
    assert not check(cond("header_exists", "X-Request-Id"))


def test_invalid_json_body() -> None:
    bad = resp(b"<html>oops</html>")
    assert not check(cond("body_is_json"), bad)
    results = evaluate([200], [cond("json_path_exists", "$.id"), cond("json_path_not_exists", "$.x")], bad)
    assert [r.passed for r in results] == [True, False, False]
    assert "not valid JSON" in results[1].message
    assert check(cond("body_is_json"))
    assert not check(cond("body_is_json"), resp(b""))


def test_json_equal_and_types() -> None:
    assert json_equal({"a": [1, 2.0]}, {"a": [1.0, 2]})
    assert not json_equal(True, 1) and not json_equal(0, False)
    assert not json_equal({"a": 1}, {"a": 1, "b": 2})
    assert has_type(3.0, "integer") and not has_type(True, "integer")


# ------------------------------------------------------------------ schema subset

PET_SCHEMA = {
    "type": "object",
    "required": ["id", "name"],
    "properties": {
        "id": {"type": "integer", "minimum": 1},
        "name": {"type": "string", "minLength": 1, "maxLength": 50},
        "tag": {"type": "string", "nullable": True},
        "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "owner": {"type": "object", "properties": {"email": {"type": "string", "pattern": "@"}}},
        "price": {"type": "number", "exclusiveMinimum": 0},
        "status": {"type": "string", "enum": ["available", "sold"]},
    },
}


def test_schema_valid() -> None:
    assert schema_errors(PET, PET_SCHEMA) == []


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"id": "1"}, "expected integer"),
        ({"id": 0}, "below the minimum"),
        ({"name": ""}, "at least 1"),
        ({"tag": 5}, "expected string or null"),
        ({"tags": ["a", 2]}, "$.tags[1]"),
        ({"owner": {"email": "nope"}}, "pattern"),
        ({"price": 0}, "greater than 0"),
        ({"status": "lost"}, "allowed values"),
    ],
)
def test_schema_violations(change, fragment) -> None:
    errors = schema_errors({**PET, **change}, PET_SCHEMA)
    assert errors and any(fragment in e for e in errors), errors


def test_schema_required_and_additional() -> None:
    errors = schema_errors({"id": 1}, PET_SCHEMA)
    assert any("'name'" in e for e in errors)
    strict = {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False}
    assert any("unexpected property 'b'" in e for e in schema_errors({"a": 1, "b": 2}, strict))


def test_schema_combinators_and_31_types() -> None:
    assert schema_errors(None, {"type": ["string", "null"]}) == []
    assert schema_errors(5, {"anyOf": [{"type": "string"}, {"type": "integer"}]}) == []
    assert schema_errors(5.5, {"anyOf": [{"type": "string"}, {"type": "integer"}]})
    assert schema_errors(3, {"oneOf": [{"type": "integer"}, {"type": "number"}]})  # matches both
    assert schema_errors({"a": 1}, {"allOf": [{"required": ["a"]}, {"required": ["b"]}]})


def test_schema_circular_and_truncated_nodes_accept_anything() -> None:
    schema = {"type": "object", "properties": {"child": {"$ref": "#/x", "x-circular": True}}}
    assert schema_errors({"child": {"anything": [1, 2]}}, schema) == []


def test_matches_response_schema_condition() -> None:
    endpoint = {"responses": [
        {"status": "200", "content": {"application/json": {"schema": PET_SCHEMA}}},
        {"status": "4XX", "content": {"application/json": {"schema": {"type": "object", "required": ["error"]}}}},
    ]}
    assert check(cond("matches_response_schema"), resp(), endpoint)
    assert not check(cond("matches_response_schema"), resp({"id": "x"}), endpoint)
    [_, r] = evaluate([404], [cond("matches_response_schema")], resp({"message": "no"}, status=404), endpoint)
    assert not r.passed and "'error'" in r.message
    [_, r] = evaluate([500], [cond("matches_response_schema")], resp({}, status=500), endpoint)
    assert not r.passed and "no JSON schema" in r.message
    assert response_schema_for(endpoint, 418) == {"type": "object", "required": ["error"]}


def test_assertion_results_are_structured() -> None:
    results = evaluate([200], [cond("json_path_equals", "$.name", "Max")], resp())
    item = results[1].as_dict()
    assert set(item) == {"name", "expected", "actual", "passed", "message"}
    assert item["expected"] == "Max" and item["actual"] == "Rex" and item["passed"] is False
