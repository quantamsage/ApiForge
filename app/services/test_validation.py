"""Validate a test definition against the project's active OpenAPI specification.

:class:`~app.schemas.test_case.TestDefinition` already guarantees a test is
well-formed on its own. This module adds the checks that need the specification
and the project: the endpoint and method must exist, every path parameter in the
template must be filled (and no others), credential parameters declared by the
API must not appear in test data, and schema expectations must have a schema to
check against.
"""

import re
from typing import Any

from app.models import Project
from app.schemas.test_case import TestDefinition

_PATH_TEMPLATE_RE = re.compile(r"\{([^{}/]+)\}")


def find_endpoint(model: dict[str, Any], method: str, path: str) -> dict[str, Any] | None:
    for endpoint in model.get("endpoints", []):
        if endpoint["method"] == method and endpoint["path"] == path:
            return endpoint
    return None


def path_template_names(path: str) -> list[str]:
    return _PATH_TEMPLATE_RE.findall(path)


def credential_parameter_names(model: dict[str, Any], project: Project | None) -> dict[str, set[str]]:
    """Header/query/cookie names that carry credentials for this API (lower-cased).

    Taken from the specification's apiKey security schemes and from the project's
    own API key configuration. Only the *names* are used, never any value.
    """
    names: dict[str, set[str]] = {"header": set(), "query": set(), "cookie": set()}
    for scheme in (model.get("security_schemes") or {}).values():
        if scheme.get("type") == "apiKey" and scheme.get("in") in names and scheme.get("name"):
            names[scheme["in"]].add(scheme["name"].lower())
    if project is not None and project.auth_type == "api_key":
        settings = project.auth_settings or {}
        location = "query" if settings.get("location") == "query" else "header"
        if settings.get("name"):
            names[location].add(str(settings["name"]).lower())
    return names


def _documented_json_schema(endpoint: dict[str, Any], status: int) -> bool:
    """True when the spec documents a JSON response schema that covers ``status``."""
    candidates = {str(status), f"{str(status)[0]}XX", "default"}
    for response in endpoint.get("responses", []):
        if response["status"].upper() not in {c.upper() for c in candidates}:
            continue
        for media_type, media in (response.get("content") or {}).items():
            if "json" in media_type.lower() and media.get("schema"):
                return True
    return False


def validate_against_spec(definition: TestDefinition, model: dict[str, Any], project: Project | None) -> list[str]:
    """Return user-facing problems (empty when the test is valid for this spec)."""
    endpoint = find_endpoint(model, definition.http_method, definition.endpoint_path)
    if endpoint is None:
        return [f"{definition.http_method} {definition.endpoint_path} is not an endpoint in the active specification."]

    errors: list[str] = []
    expected = path_template_names(definition.endpoint_path)
    provided = {p.name: p.value for p in definition.path_params}
    missing = [name for name in expected if name not in provided]
    unknown = [name for name in provided if name not in expected]
    if missing:
        errors.append(f"Missing value for path parameter(s): {', '.join(missing)}.")
    if unknown:
        errors.append(f"Unknown path parameter(s) for this endpoint: {', '.join(unknown)}.")
    empty = [name for name, value in provided.items() if name in expected and value == ""]
    if empty:
        errors.append(f"Path parameter(s) must not be empty: {', '.join(empty)}.")

    credential_names = credential_parameter_names(model, project)
    for header in definition.headers:
        if header.name.lower() in credential_names["header"]:
            errors.append(f"Header {header.name!r} carries the API's credentials and is set by the engine, not by tests.")
    for param in definition.query_params:
        if param.name.lower() in credential_names["query"]:
            errors.append(f"Query parameter {param.name!r} carries the API's credentials and is not allowed in tests.")

    if any(c.type == "matches_response_schema" for c in definition.expected_conditions):
        if not any(_documented_json_schema(endpoint, code) for code in definition.expected_status_codes):
            errors.append(
                "matches_response_schema needs a documented JSON response schema for one of the expected status codes."
            )
    return errors
