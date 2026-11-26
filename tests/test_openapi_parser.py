import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.services.openapi_parser import (
    SpecLoadError,
    SpecValidationError,
    normalize,
    parse_specification,
    validate_document,
)

SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml"


def minimal(version: str = "3.0.3", **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "openapi": version,
        "info": {"title": "Demo", "version": "1.0"},
        "paths": {"/items": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    doc.update(extra)
    return doc


def parse(doc: dict[str, Any]) -> dict[str, Any]:
    return parse_specification("api.json", json.dumps(doc).encode()).model


def endpoint(model: dict[str, Any], method: str, path: str) -> dict[str, Any]:
    return next(e for e in model["endpoints"] if e["method"] == method and e["path"] == path)


# ------------------------------------------------------------------ versions & required fields


@pytest.mark.parametrize("version", ["3.0.0", "3.0.3", "3.1.0", "3.1.1"])
def test_supported_versions(version: str) -> None:
    assert validate_document(minimal(version)) == version


def test_swagger_2_rejected() -> None:
    with pytest.raises(SpecValidationError, match="OpenAPI 2.0"):
        validate_document({"swagger": "2.0", "info": {"title": "x", "version": "1"}, "paths": {}})


@pytest.mark.parametrize("version", ["2.0", "3.2.0", "4.0.0", "3.0", "three", 3.0])
def test_unsupported_versions(version: Any) -> None:
    with pytest.raises(SpecValidationError, match="Unsupported OpenAPI version"):
        validate_document(minimal(version))


def test_missing_openapi_field() -> None:
    doc = minimal()
    del doc["openapi"]
    with pytest.raises(SpecValidationError, match="Missing required field 'openapi'"):
        validate_document(doc)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.pop("info"), "Missing required object 'info'"),
        (lambda d: d["info"].pop("title"), "info.title"),
        (lambda d: d["info"].pop("version"), "info.version"),
        (lambda d: d.pop("paths"), "Missing required object 'paths'"),
        (lambda d: d["paths"]["/items"]["get"].pop("responses"), "missing required 'responses'"),
        (lambda d: d.__setitem__("servers", [{"description": "no url"}]), "'servers' must be a list"),
        (lambda d: d["paths"].__setitem__("items", {}), "must start with '/'"),
    ],
)
def test_missing_or_invalid_fields(mutate, message: str) -> None:
    doc = minimal()
    mutate(doc)
    with pytest.raises(SpecValidationError, match=message):
        validate_document(doc)


def test_openapi_31_allows_components_only_document() -> None:
    doc = minimal("3.1.0", components={"schemas": {"A": {"type": "string"}}})
    del doc["paths"]
    assert validate_document(doc) == "3.1.0"
    doc.pop("components")
    with pytest.raises(SpecValidationError, match="at least one of"):
        validate_document(doc)


def test_invalid_status_code_and_request_body() -> None:
    doc = minimal()
    doc["paths"]["/items"]["get"]["responses"]["OK"] = {"description": "bad"}
    doc["paths"]["/items"]["post"] = {"requestBody": {"description": "no content"}, "responses": {"200": {"description": "x"}}}
    with pytest.raises(SpecValidationError) as exc:
        validate_document(doc)
    joined = " ".join(exc.value.errors)
    assert "invalid response status code 'OK'" in joined
    assert "'requestBody' must have a 'content' object" in joined


# ------------------------------------------------------------------ parameters


def test_path_parameters_must_be_declared_and_required() -> None:
    doc = minimal()
    doc["paths"]["/items/{id}"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    with pytest.raises(SpecValidationError, match="'id' is used in the path but not declared"):
        validate_document(doc)

    doc["paths"]["/items/{id}"]["parameters"] = [{"name": "id", "in": "path", "schema": {"type": "string"}}]
    with pytest.raises(SpecValidationError, match="must have 'required: true'"):
        validate_document(doc)


@pytest.mark.parametrize(
    ("param", "message"),
    [
        ({"in": "query"}, "missing 'name'"),
        ({"name": "x", "in": "body"}, "invalid 'in' value"),
    ],
)
def test_invalid_parameters(param: dict, message: str) -> None:
    doc = minimal()
    doc["paths"]["/items"]["get"]["parameters"] = [param]
    with pytest.raises(SpecValidationError, match=message):
        validate_document(doc)


def test_duplicate_parameters_rejected() -> None:
    doc = minimal()
    doc["paths"]["/items"]["get"]["parameters"] = [{"name": "q", "in": "query"}, {"name": "q", "in": "query"}]
    with pytest.raises(SpecValidationError, match="duplicate parameter 'q'"):
        validate_document(doc)


def test_parameter_merging_operation_overrides_path_level() -> None:
    doc = minimal()
    doc["paths"]["/items/{id}"] = {
        "parameters": [
            {"name": "id", "in": "path", "required": True, "description": "path-level", "schema": {"type": "string"}},
            {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
        ],
        "get": {
            "parameters": [
                {"name": "id", "in": "path", "required": True, "description": "operation-level", "schema": {"type": "integer"}},
                {"name": "verbose", "in": "query", "schema": {"type": "boolean"}},
                {"name": "session", "in": "cookie"},
            ],
            "responses": {"200": {"description": "ok"}},
        },
    }
    params = endpoint(parse(doc), "GET", "/items/{id}")["parameters"]
    assert [(p["name"], p["in"]) for p in params] == [
        ("id", "path"), ("verbose", "query"), ("X-Trace", "header"), ("session", "cookie"),
    ]
    assert params[0]["description"] == "operation-level"
    assert params[0]["schema"] == {"type": "integer"}
    assert params[0]["required"] is True


# ------------------------------------------------------------------ references


def test_refs_resolved_in_parameters_bodies_and_responses() -> None:
    model = parse_specification("petstore.yaml", SAMPLE.read_bytes()).model
    list_pets = endpoint(model, "GET", "/pets")
    assert list_pets["parameters"][0]["name"] == "limit"  # from #/components/parameters/Limit
    assert list_pets["parameters"][0]["schema"]["maximum"] == 100

    default = next(r for r in list_pets["responses"] if r["status"] == "default")
    error_schema = default["content"]["application/json"]["schema"]
    assert error_schema["x-ref"] == "#/components/schemas/Error"
    assert error_schema["required"] == ["code", "message"]

    create = endpoint(model, "POST", "/pets")
    body = create["request_body"]
    assert body["required"] is True
    assert body["content"]["application/json"]["schema"]["properties"]["name"]["maxLength"] == 100
    assert body["content"]["application/json"]["example"] == {"name": "Rex", "status": "available"}


def test_circular_refs_are_marked_not_expanded_forever() -> None:
    model = parse_specification("petstore.yaml", SAMPLE.read_bytes()).model
    order_schema = endpoint(model, "GET", "/pets/{petId}")["responses"][0]["content"]["application/json"]["schema"]
    category = order_schema["allOf"][0]["properties"]["category"]
    assert category["properties"]["parent"] == {"$ref": "#/components/schemas/Category", "x-circular": True}
    assert any("Circular references" in w for w in model["warnings"])


def test_mutually_recursive_refs() -> None:
    doc = minimal()
    doc["components"] = {
        "schemas": {
            "A": {"type": "object", "properties": {"b": {"$ref": "#/components/schemas/B"}}},
            "B": {"type": "object", "properties": {"a": {"$ref": "#/components/schemas/A"}}},
        }
    }
    doc["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"$ref": "#/components/schemas/A"}}
    }
    schema = parse(doc)["endpoints"][0]["responses"][0]["content"]["application/json"]["schema"]
    assert schema["properties"]["b"]["properties"]["a"] == {"$ref": "#/components/schemas/A", "x-circular": True}


def test_ref_to_ref_chain_and_self_referencing_parameter() -> None:
    doc = minimal()
    doc["components"] = {
        "parameters": {
            "Alias": {"$ref": "#/components/parameters/Real"},
            "Real": {"name": "page", "in": "query", "schema": {"type": "integer"}},
        }
    }
    doc["paths"]["/items"]["get"]["parameters"] = [{"$ref": "#/components/parameters/Alias"}]
    assert endpoint(parse(doc), "GET", "/items")["parameters"][0]["name"] == "page"


def test_exponential_ref_fanout_is_bounded() -> None:
    schemas = {"L0": {"type": "string"}}
    for i in range(1, 30):  # each level references the previous one twice: 2**29 nodes if fully inlined
        prev = f"#/components/schemas/L{i - 1}"
        schemas[f"L{i}"] = {"type": "object", "properties": {"a": {"$ref": prev}, "b": {"$ref": prev}}}
    doc = minimal(components={"schemas": schemas})
    doc["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"$ref": "#/components/schemas/L29"}}
    }
    model = parse(doc)
    assert any("truncated" in w for w in model["warnings"])
    json.dumps(model)  # still serializable


def test_external_refs_rejected() -> None:
    doc = minimal()
    doc["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"$ref": "https://evil.example.com/schema.json"}}
    }
    doc["paths"]["/other"] = {"$ref": "other-file.yaml#/paths/~1x"}
    with pytest.raises(SpecValidationError) as exc:
        validate_document(doc)
    joined = " ".join(exc.value.errors)
    assert "https://evil.example.com/schema.json" in joined and "other-file.yaml" in joined
    assert "only local references" in joined


def test_dangling_local_ref_rejected() -> None:
    doc = minimal()
    doc["paths"]["/items"]["get"]["parameters"] = [{"$ref": "#/components/parameters/Missing"}]
    with pytest.raises(SpecValidationError, match="does not point to anything"):
        validate_document(doc)


def test_json_pointer_escapes() -> None:
    doc = minimal(components={"schemas": {"a/b~c": {"type": "string", "format": "weird"}}})
    doc["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"$ref": "#/components/schemas/a~1b~0c"}}
    }
    schema = parse(doc)["endpoints"][0]["responses"][0]["content"]["application/json"]["schema"]
    assert schema["format"] == "weird"


def test_ref_siblings_kept_in_31() -> None:
    doc = minimal("3.1.0", components={"schemas": {"Id": {"type": "integer"}}})
    doc["paths"]["/items"]["get"]["parameters"] = [
        {"name": "id", "in": "query", "schema": {"$ref": "#/components/schemas/Id", "description": "Item id"}}
    ]
    schema = parse(doc)["endpoints"][0]["parameters"][0]["schema"]
    assert schema == {"type": "integer", "description": "Item id", "x-ref": "#/components/schemas/Id"}


# ------------------------------------------------------------------ security


def test_security_global_override_and_disable() -> None:
    model = parse_specification("petstore.yaml", SAMPLE.read_bytes()).model
    assert set(model["security_schemes"]) == {"apiKey", "bearerAuth"}
    assert model["security_schemes"]["apiKey"] == {"type": "apiKey", "in": "header", "name": "X-API-Key"}
    assert model["security_schemes"]["bearerAuth"]["scheme"] == "bearer"

    list_pets = endpoint(model, "GET", "/pets")
    assert list_pets["security_source"] == "global"
    assert list_pets["security"] == [{"optional": False, "schemes": [{"scheme": "apiKey", "scopes": []}]}]

    create = endpoint(model, "POST", "/pets")
    assert create["security_source"] == "operation"
    assert create["security"][0]["schemes"][0]["scheme"] == "bearerAuth"

    health = endpoint(model, "GET", "/health")
    assert health["security_source"] == "operation" and health["security"] == []


def test_oauth_scopes_optional_auth_and_unknown_scheme_warning() -> None:
    doc = minimal(
        components={
            "securitySchemes": {
                "oauth": {
                    "type": "oauth2",
                    "flows": {"clientCredentials": {"tokenUrl": "https://auth.example.com/token", "scopes": {"write": "", "read": ""}}},
                }
            }
        },
        security=[{"oauth": ["read"]}, {}],
    )
    doc["paths"]["/items"]["post"] = {"security": [{"ghost": []}], "responses": {"200": {"description": "ok"}}}
    model = parse(doc)
    assert model["security_schemes"]["oauth"]["flows"]["clientCredentials"]["scopes"] == ["read", "write"]
    get_items = endpoint(model, "GET", "/items")
    assert get_items["security"] == [
        {"optional": False, "schemes": [{"scheme": "oauth", "scopes": ["read"]}]},
        {"optional": True, "schemes": []},
    ]
    assert any("'ghost' is not defined" in w for w in model["warnings"])


def test_no_security_anywhere() -> None:
    model = parse(minimal())
    assert model["global_security"] == []
    assert model["endpoints"][0]["security_source"] == "none"


# ------------------------------------------------------------------ whole-document model


def test_sample_spec_model() -> None:
    parsed = parse_specification("petstore.yaml", SAMPLE.read_bytes())
    model = parsed.model
    assert parsed.version == "3.0.3" and parsed.content_format == "yaml"
    assert model["info"] == {
        "title": "Sample Pet Store",
        "version": "1.0.0",
        "description": "A small pet store API used to try out ApiForge.",
    }
    assert model["servers"] == [{"url": "http://127.0.0.1:8900", "description": "Local mock API"}]
    assert [t["name"] for t in model["tags"]] == ["pets", "store"]
    assert [(e["method"], e["path"]) for e in model["endpoints"]] == [
        ("GET", "/pets"), ("POST", "/pets"), ("GET", "/pets/{petId}"), ("DELETE", "/pets/{petId}"),
        ("POST", "/store/orders"), ("GET", "/health"),
    ]
    assert model["stats"] == {"endpoints": 6, "paths": 4, "schemas": 5, "security_schemes": 2}
    json.dumps(model)


def test_multiple_methods_and_paths_in_31_json() -> None:
    doc = minimal("3.1.0")
    for method in ("put", "patch", "delete", "head", "options", "trace"):
        doc["paths"]["/items"][method] = {"summary": method, "responses": {"204": {"description": "x"}}}
    doc["paths"]["/other"] = {"summary": "Path summary", "get": {"tags": ["misc"]}}  # 3.1: responses optional
    model = parse(doc)
    methods = [e["method"] for e in model["endpoints"] if e["path"] == "/items"]
    assert methods == ["GET", "PUT", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE"]
    other = endpoint(model, "GET", "/other")
    assert other["summary"] == "Path summary" and other["responses"] == []
    assert model["tags"] == [{"name": "misc", "description": ""}]


def test_errors_are_collected_and_capped() -> None:
    doc = minimal()
    doc["paths"] = {f"bad{i}": {} for i in range(40)}
    with pytest.raises(SpecValidationError) as exc:
        validate_document(doc)
    assert 1 < len(exc.value.errors) <= 25


def test_normalize_does_not_mutate_document() -> None:
    doc = minimal(components={"schemas": {"A": {"type": "string"}}})
    doc["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/json": {"schema": {"$ref": "#/components/schemas/A"}}
    }
    before = copy.deepcopy(doc)
    normalize(doc, "3.0.3")
    assert doc == before


def test_load_errors_propagate() -> None:
    with pytest.raises(SpecLoadError):
        parse_specification("x.json", b"{not json")
