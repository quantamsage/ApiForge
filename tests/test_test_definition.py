"""Strict validation of test definitions and AI-generated tests (no database needed)."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.models import Project
from app.schemas.test_case import AIGeneratedTest, TestDefinition
from app.services.openapi_parser import parse_specification
from app.services.test_validation import credential_parameter_names, validate_against_spec

SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml"


@pytest.fixture(scope="module")
def model() -> dict[str, Any]:
    return parse_specification("petstore.yaml", SAMPLE.read_bytes()).model


def definition(**overrides: Any) -> TestDefinition:
    data: dict[str, Any] = {
        "name": "Get a pet",
        "category": "positive",
        "endpoint_path": "/pets/{petId}",
        "http_method": "GET",
        "path_params": [{"name": "petId", "value": "1"}],
        "expected_status_codes": [200],
        **overrides,
    }
    return TestDefinition(**data)


def ai_test(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "Create pet",
        "description": "Valid pet is created",
        "category": "positive",
        "reason": "Happy path",
        "endpoint_path": "/pets",
        "http_method": "POST",
        "use_auth": True,
        "path_params": [],
        "query_params": [],
        "headers": [],
        "body_kind": "json",
        "body_text": '{"name": "Rex"}',
        "content_type": None,
        "expected_status_codes": [201],
        "expected_conditions": [{"type": "json_path_exists", "path": "$.id", "value_json": None}],
    }
    base.update(overrides)
    return base


# ------------------------------------------------------------------ TestDefinition


def test_valid_definition_round_trip() -> None:
    d = definition(
        query_params=[{"name": "verbose", "value": "true"}],
        headers=[{"name": "X-Request-Id", "value": "abc"}],
        expected_status_codes=[404, 200, 200],
        expected_conditions=[
            {"type": "json_path_equals", "path": "$.id", "value": 1},
            {"type": "json_path_type", "path": "$.name", "value": "string"},
            {"type": "json_path_matches", "path": "$.tag", "value": "^[a-z]+$"},
            {"type": "json_array_min_length", "path": "$.items", "value": 0},
            {"type": "header_exists", "path": "Content-Type"},
            {"type": "body_is_json"},
        ],
    )
    assert d.expected_status_codes == [200, 404]  # sorted, de-duplicated
    assert d.request_configuration()["path_params"] == [{"name": "petId", "value": "1"}]
    assert d.expected_results()["conditions"][0] == {"type": "json_path_equals", "path": "$.id", "value": 1}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"http_method": "FETCH"}, "HTTP method"),
        ({"http_method": "TRACE"}, "HTTP method"),
        ({"category": "smoke"}, "category"),
        ({"endpoint_path": "pets"}, "start with '/'"),
        ({"name": ""}, "name"),
        ({"name": "x" * 201}, "name"),
        ({"expected_status_codes": []}, "expected_status_codes"),
        ({"expected_status_codes": [99]}, "between 100 and 599"),
        ({"expected_status_codes": [600]}, "between 100 and 599"),
        ({"expected_status_codes": [200, 201, 202, 203, 204, 205]}, "expected_status_codes"),
        ({"body": {"kind": "json", "json_value": {"a": 1}}}, "must not have a body"),
        ({"headers": [{"name": "Bad Header", "value": "x"}]}, "valid HTTP header"),
        ({"headers": [{"name": "X-Trace", "value": "a\r\nInjected: 1"}]}, "control characters"),
        ({"path_params": [{"name": "petId", "value": "1"}, {"name": "petId", "value": "2"}]}, "repeat"),
        ({"surprise": "field"}, "Extra inputs"),
    ],
)
def test_invalid_definitions(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        definition(**overrides)


@pytest.mark.parametrize(
    "header",
    ["Authorization", "authorization", "Cookie", "Proxy-Authorization", "X-API-Key", "Api-Key", "X-Auth-Token",
     "X-Session-Id", "X-Access-Token", "Host", "Content-Length"],
)
def test_secret_and_reserved_headers_rejected(header: str) -> None:
    with pytest.raises(ValidationError, match="not allowed"):
        definition(headers=[{"name": header, "value": "anything"}])


@pytest.mark.parametrize("name", ["api_key", "apikey", "access_token", "password", "token"])
def test_secret_query_params_rejected(name: str) -> None:
    with pytest.raises(ValidationError, match="credential"):
        definition(query_params=[{"name": name, "value": "x"}])


@pytest.mark.parametrize(
    ("condition", "message"),
    [
        ({"type": "json_path_exists", "path": "id"}, "path must look like"),
        ({"type": "json_path_exists", "path": "$..id"}, "path must look like"),
        ({"type": "json_path_exists", "path": "$.id", "value": 1}, "does not take a value"),
        ({"type": "json_path_type", "path": "$.id", "value": "uuid"}, "must be one of"),
        ({"type": "json_path_matches", "path": "$.id", "value": "("}, "invalid regular expression"),
        ({"type": "json_path_matches", "path": "$.id", "value": "(a+)+$"}, "nested quantifiers"),
        ({"type": "json_path_matches", "path": "$.id", "value": "a" * 201}, "regular expression of"),
        ({"type": "json_array_min_length", "path": "$", "value": -1}, "whole number"),
        ({"type": "json_array_min_length", "path": "$", "value": True}, "whole number"),
        ({"type": "json_path_equals", "path": "$.x", "value": "x" * 5000}, "too large"),
        ({"type": "body_is_json", "path": "$.x"}, "does not take a path"),
        ({"type": "header_exists", "path": "Bad Header"}, "header name"),
        ({"type": "eval", "path": "$"}, "type"),
    ],
)
def test_invalid_conditions(condition: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        definition(expected_conditions=[condition])


def test_body_rules() -> None:
    ok = definition(http_method="DELETE", body={"kind": "raw", "raw_text": "{not json", "content_type": "application/json"})
    assert ok.body.raw_text == "{not json"
    with pytest.raises(ValidationError, match="at most 64 KB"):
        definition(http_method="DELETE", body={"kind": "raw", "raw_text": "x" * (65 * 1024)})
    with pytest.raises(ValidationError, match="raw text"):
        definition(http_method="DELETE", body={"kind": "raw"})
    with pytest.raises(ValidationError, match="type/subtype"):
        definition(http_method="DELETE", body={"kind": "json", "json_value": 1, "content_type": "nonsense"})


def test_signature_ignores_names_but_not_behaviour() -> None:
    a = definition(name="A", description="first")
    b = definition(name="B", description="second", reason="different")
    c = definition(path_params=[{"name": "petId", "value": "2"}])
    d = definition(expected_status_codes=[404])
    e = definition(use_auth=False)
    assert a.signature() == b.signature()
    assert len({a.signature(), c.signature(), d.signature(), e.signature()}) == 4
    # Header name case does not matter, order of parameters does not matter.
    h1 = definition(headers=[{"name": "X-A", "value": "1"}, {"name": "X-B", "value": "2"}])
    h2 = definition(headers=[{"name": "x-b", "value": "2"}, {"name": "x-a", "value": "1"}])
    assert h1.signature() == h2.signature()


# ------------------------------------------------------------------ AI output conversion


def test_ai_test_converts() -> None:
    d = AIGeneratedTest(**ai_test()).to_definition()
    assert d.body.kind == "json" and d.body.json_value == {"name": "Rex"}
    assert d.expected_conditions[0].type == "json_path_exists"


def test_ai_malformed_body_test_uses_raw_kind() -> None:
    d = AIGeneratedTest(**ai_test(body_kind="raw", body_text='{"name": ', expected_status_codes=[400])).to_definition()
    assert d.body.kind == "raw"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"body_kind": "json", "body_text": "{broken"}, "not valid JSON"),
        ({"body_kind": "raw", "body_text": None}, "missing"),
        ({"body_kind": "yaml"}, "Unknown body_kind"),
        ({"http_method": "FETCH"}, "HTTP method"),
        ({"headers": [{"name": "Authorization", "value": "Bearer abc"}]}, "not allowed"),
        ({"expected_conditions": [{"type": "json_path_equals", "path": "$.id", "value_json": "{oops"}]}, "not valid JSON"),
        ({"category": "fuzz"}, "category"),
    ],
)
def test_ai_conversion_errors(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AIGeneratedTest(**ai_test(**overrides)).to_definition()


def test_ai_missing_fields_rejected() -> None:
    data = ai_test()
    del data["expected_status_codes"]
    with pytest.raises(ValidationError):
        AIGeneratedTest(**data)


# ------------------------------------------------------------------ spec-aware validation


def test_validate_against_spec_ok(model: dict[str, Any]) -> None:
    assert validate_against_spec(definition(), model, None) == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"endpoint_path": "/admin"}, "not an endpoint"),
        ({"http_method": "PUT"}, "not an endpoint"),
        ({"path_params": []}, "Missing value"),
        ({"path_params": [{"name": "petId", "value": "1"}, {"name": "other", "value": "x"}]}, "Unknown path parameter"),
        ({"path_params": [{"name": "petId", "value": ""}]}, "must not be empty"),
    ],
)
def test_validate_against_spec_errors(model: dict[str, Any], overrides: dict[str, Any], message: str) -> None:
    errors = validate_against_spec(definition(**overrides), model, None)
    assert any(message in e for e in errors), errors


def test_spec_api_key_names_are_blocked(model: dict[str, Any]) -> None:
    patched = json.loads(json.dumps(model))
    patched["security_schemes"]["partnerKey"] = {"type": "apiKey", "in": "header", "name": "X-Partner"}
    errors = validate_against_spec(definition(headers=[{"name": "X-Partner", "value": "k"}]), patched, None)
    assert any("credentials" in e for e in errors)


def test_project_api_key_name_is_blocked(model: dict[str, Any]) -> None:
    project = Project(name="p", base_url="https://x.io", auth_type="api_key", auth_settings={"name": "Partner", "location": "query"})
    names = credential_parameter_names(model, project)
    assert "partner" in names["query"]
    errors = validate_against_spec(definition(query_params=[{"name": "partner", "value": "k"}]), model, project)
    assert any("credentials" in e for e in errors)


def test_matches_response_schema_requires_documented_schema(model: dict[str, Any]) -> None:
    cond = [{"type": "matches_response_schema"}]
    assert validate_against_spec(definition(expected_conditions=cond), model, None) == []
    errors = validate_against_spec(definition(expected_conditions=cond, expected_status_codes=[418]), model, None)
    assert any("documented JSON response schema" in e for e in errors)


def test_ai_condition_values_plain_text_accepted_where_unambiguous() -> None:
    conditions = [
        {"type": "json_path_type", "path": "$.name", "value_json": "string"},
        {"type": "json_path_type", "path": "$.id", "value_json": '"integer"'},
        {"type": "json_path_matches", "path": "$.tag", "value_json": "^[a-z]+$"},
        {"type": "json_array_min_length", "path": "$", "value_json": "1"},
    ]
    d = AIGeneratedTest(**ai_test(expected_conditions=conditions)).to_definition()
    assert [c.value for c in d.expected_conditions] == ["string", "integer", "^[a-z]+$", 1]
    with pytest.raises(ValueError, match="not valid JSON"):
        AIGeneratedTest(**ai_test(expected_conditions=[
            {"type": "json_path_equals", "path": "$.name", "value_json": "Rex"}])).to_definition()
