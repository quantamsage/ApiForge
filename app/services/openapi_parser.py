"""Validate OpenAPI 3.0 / 3.1 documents and convert them into a normalized model.

The normalized model (stored in ``APISpecification.parsed_content``) is what the
rest of the application uses: the endpoint explorer now, and test generation and
execution in later phases. Its shape::

    {
      "openapi": "3.0.3",
      "info": {"title", "version", "description"},
      "servers": [{"url", "description"}],
      "tags": [{"name", "description"}],
      "security_schemes": {name: {...}},
      "global_security": [requirement, ...],
      "endpoints": [{"path", "method", "operation_id", "summary", "description",
                     "tags", "deprecated", "parameters", "request_body",
                     "responses", "security", "security_source"}],
      "stats": {...},
      "warnings": [str, ...]
    }

Only local references (``#/...``) are resolved. External references are rejected:
the parser never reads files or fetches URLs.
"""

import copy
import re
from typing import Any

from app.services.openapi_loader import SpecLoadError, load_document

SUPPORTED_VERSION_RE = re.compile(r"^3\.[01]\.\d+$")
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
PARAMETER_LOCATIONS = ("path", "query", "header", "cookie")
_STATUS_CODE_RE = re.compile(r"^([1-5][0-9]{2}|[1-5]XX|default)$")
_PATH_TEMPLATE_RE = re.compile(r"\{([^{}/]+)\}")

MAX_ERRORS = 25
MAX_REF_DEPTH = 15  # nested $ref expansions along one branch
MAX_RESOLVED_NODES = 300_000  # total nodes produced while inlining $refs

__all__ = ["SpecLoadError", "SpecValidationError", "ParsedSpec", "parse_specification", "validate_document"]


class SpecValidationError(Exception):
    """The document is not a valid, supported OpenAPI 3.x description."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors[:MAX_ERRORS]
        super().__init__("; ".join(self.errors))


class ParsedSpec:
    def __init__(self, version: str, content_format: str, raw_text: str, model: dict[str, Any]) -> None:
        self.version = version
        self.content_format = content_format
        self.raw_text = raw_text
        self.model = model


# --------------------------------------------------------------------------- references


def _unescape(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _lookup(doc: dict[str, Any], ref: str) -> Any:
    """Resolve a local JSON pointer such as ``#/components/schemas/Pet``."""
    if not ref.startswith("#"):
        raise KeyError(ref)
    node: Any = doc
    pointer = ref[1:]
    if pointer == "":
        return doc
    if not pointer.startswith("/"):
        raise KeyError(ref)
    for raw in pointer[1:].split("/"):
        token = _unescape(raw)
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise KeyError(ref)
    return node


def _iter_refs(node: Any, path: str = "#") -> Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            yield path, ref
        for key, value in node.items():
            yield from _iter_refs(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _iter_refs(value, f"{path}/{index}")


class _Resolver:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        self.budget = MAX_RESOLVED_NODES
        self.truncated = False
        self.circular: set[str] = set()

    def shallow(self, obj: Any) -> Any:
        """Follow a chain of $refs (for parameters, responses...) without expanding children."""
        seen: set[str] = set()
        while isinstance(obj, dict) and isinstance(obj.get("$ref"), str):
            ref = obj["$ref"]
            if ref in seen:
                self.circular.add(ref)
                return {}
            seen.add(ref)
            obj = _lookup(self.doc, ref)
        return obj

    def expand(self, obj: Any, stack: tuple[str, ...] = ()) -> Any:
        """Deep-copy ``obj`` with local $refs inlined; cycles and very deep chains are marked."""
        self.budget -= 1
        if self.budget < 0:
            self.truncated = True
            return {"x-truncated": True}

        if isinstance(obj, list):
            return [self.expand(v, stack) for v in obj]
        if not isinstance(obj, dict):
            return obj

        ref = obj.get("$ref")
        if isinstance(ref, str):
            if ref in stack:
                self.circular.add(ref)
                return {"$ref": ref, "x-circular": True}
            if len(stack) >= MAX_REF_DEPTH:
                self.truncated = True
                return {"$ref": ref, "x-truncated": True}
            target = self.expand(_lookup(self.doc, ref), stack + (ref,))
            siblings = {k: v for k, v in obj.items() if k != "$ref"}
            result = dict(target) if isinstance(target, dict) else {"value": target}
            result.update(self.expand(siblings, stack))  # OpenAPI 3.1 allows siblings next to $ref
            result["x-ref"] = ref
            return result

        return {k: self.expand(v, stack) for k, v in obj.items()}


# --------------------------------------------------------------------------- validation


def _is_str(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def validate_document(doc: dict[str, Any]) -> str:
    """Check the document structure; return the OpenAPI version or raise SpecValidationError."""
    errors: list[str] = []

    if "swagger" in doc:
        raise SpecValidationError(
            [
                f"Swagger {doc.get('swagger')} (OpenAPI 2.0) documents are not supported. "
                "Convert the document to OpenAPI 3.0 or 3.1 first."
            ]
        )
    version = doc.get("openapi")
    if version is None:
        raise SpecValidationError(["Missing required field 'openapi' (for example: openapi: 3.0.3)."])
    if not isinstance(version, str) or not SUPPORTED_VERSION_RE.fullmatch(version.strip()):
        raise SpecValidationError(
            [f"Unsupported OpenAPI version {version!r}. Supported versions are 3.0.x and 3.1.x."]
        )
    version = version.strip()
    is_31 = version.startswith("3.1")

    info = doc.get("info")
    if not isinstance(info, dict):
        errors.append("Missing required object 'info'.")
    else:
        if not _is_str(info.get("title")):
            errors.append("Missing required field 'info.title'.")
        if info.get("version") is None or isinstance(info.get("version"), (dict, list)):
            errors.append("Missing required field 'info.version'.")

    servers = doc.get("servers", [])
    if not isinstance(servers, list) or any(not isinstance(s, dict) or not _is_str(s.get("url")) for s in servers):
        errors.append("'servers' must be a list of objects that each have a 'url'.")

    # External references would require reading files or fetching URLs; never do either.
    external = sorted({ref for _, ref in _iter_refs(doc) if not ref.startswith("#")})
    for ref in external[:5]:
        errors.append(f"External reference {ref!r} is not supported; only local references (#/...) are allowed.")
    for location, ref in _iter_refs(doc):
        if ref.startswith("#"):
            try:
                _lookup(doc, ref)
            except KeyError:
                errors.append(f"Reference {ref!r} at {location} does not point to anything in the document.")

    paths = doc.get("paths")
    if paths is None:
        if not is_31:
            errors.append("Missing required object 'paths'.")
        elif not (isinstance(doc.get("components"), dict) or isinstance(doc.get("webhooks"), dict)):
            errors.append("An OpenAPI 3.1 document needs at least one of 'paths', 'components' or 'webhooks'.")
    elif not isinstance(paths, dict):
        errors.append("'paths' must be an object.")
    elif not errors:  # paths can only be checked once references are known to be resolvable
        resolver = _Resolver(doc)
        for path, item in paths.items():
            errors.extend(_validate_path_item(resolver, path, item, is_31))
            if len(errors) >= MAX_ERRORS:
                break

    if errors:
        raise SpecValidationError(errors)
    return version


def _validate_parameters(resolver: _Resolver, raw: Any, where: str) -> tuple[list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    params: list[dict[str, Any]] = []
    if raw is None:
        return errors, params
    if not isinstance(raw, list):
        return [f"{where}: 'parameters' must be a list."], params
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(raw):
        param = resolver.shallow(entry)
        label = f"{where}: parameter #{index + 1}"
        if not isinstance(param, dict):
            errors.append(f"{label} must be an object.")
            continue
        name, location = param.get("name"), param.get("in")
        if not _is_str(name):
            errors.append(f"{label} is missing 'name'.")
            continue
        if location not in PARAMETER_LOCATIONS:
            errors.append(f"{label} ('{name}') has invalid 'in' value {location!r}.")
            continue
        if location == "path" and param.get("required") is not True:
            errors.append(f"{label}: path parameter '{name}' must have 'required: true'.")
        if (name, location) in seen:
            errors.append(f"{label}: duplicate parameter '{name}' in {location}.")
        seen.add((name, location))
        params.append(param)
    return errors, params


def _validate_path_item(resolver: _Resolver, path: str, item: Any, is_31: bool) -> list[str]:
    errors: list[str] = []
    if not path.startswith("/"):
        errors.append(f"Path {path!r} must start with '/'.")
    item = resolver.shallow(item)
    if not isinstance(item, dict):
        return errors + [f"Path {path!r} must be an object."]

    path_errors, path_params = _validate_parameters(resolver, item.get("parameters"), f"Path {path}")
    errors.extend(path_errors)
    template_names = set(_PATH_TEMPLATE_RE.findall(path))

    for method in HTTP_METHODS:
        if method not in item:
            continue
        where = f"{method.upper()} {path}"
        operation = item[method]
        if not isinstance(operation, dict):
            errors.append(f"{where}: operation must be an object.")
            continue
        op_errors, op_params = _validate_parameters(resolver, operation.get("parameters"), where)
        errors.extend(op_errors)

        declared = {p["name"] for p in path_params + op_params if p.get("in") == "path"}
        for missing in sorted(template_names - declared):
            errors.append(f"{where}: path parameter '{missing}' is used in the path but not declared.")

        responses = operation.get("responses")
        if responses is None:
            if not is_31:
                errors.append(f"{where}: missing required 'responses'.")
        elif not isinstance(responses, dict) or (not responses and not is_31):
            errors.append(f"{where}: 'responses' must be a non-empty object.")
        else:
            for code in responses:
                if not _STATUS_CODE_RE.fullmatch(code):
                    errors.append(f"{where}: invalid response status code {code!r}.")

        body = operation.get("requestBody")
        if body is not None:
            body = resolver.shallow(body)
            if not isinstance(body, dict) or not isinstance(body.get("content"), dict):
                errors.append(f"{where}: 'requestBody' must have a 'content' object.")
    return errors


# --------------------------------------------------------------------------- normalization


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _normalize_content(resolver: _Resolver, content: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if not isinstance(content, dict):
        return result
    for media_type, media in content.items():
        media = resolver.shallow(media) if isinstance(media, dict) else {}
        entry: dict[str, Any] = {"schema": resolver.expand(media.get("schema")) if "schema" in media else None}
        if "example" in media:
            entry["example"] = resolver.expand(media["example"])
        elif isinstance(media.get("examples"), dict) and media["examples"]:
            first = resolver.shallow(next(iter(media["examples"].values())))
            if isinstance(first, dict) and "value" in first:
                entry["example"] = resolver.expand(first["value"])
        result[media_type] = entry
    return result


def _normalize_parameter(resolver: _Resolver, param: dict[str, Any]) -> dict[str, Any]:
    schema = param.get("schema")
    if schema is None and isinstance(param.get("content"), dict) and param["content"]:
        first = next(iter(param["content"].values()))
        schema = first.get("schema") if isinstance(first, dict) else None
    return {
        "name": param["name"],
        "in": param["in"],
        "required": bool(param.get("required", False)),
        "description": _text(param.get("description")),
        "deprecated": bool(param.get("deprecated", False)),
        "schema": resolver.expand(schema) if schema is not None else None,
        "example": resolver.expand(param.get("example")) if "example" in param else None,
    }


def _merge_parameters(resolver: _Resolver, path_level: Any, op_level: Any) -> list[dict[str, Any]]:
    """Operation parameters override path parameters with the same name and location."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in (path_level or []) + (op_level or []):
        param = resolver.shallow(raw)
        merged[(param["name"], param["in"])] = param
    order = {loc: i for i, loc in enumerate(PARAMETER_LOCATIONS)}
    params = [_normalize_parameter(resolver, p) for p in merged.values()]
    return sorted(params, key=lambda p: order[p["in"]])  # stable: keeps document order within a location


def _normalize_security(requirements: Any, schemes: dict[str, Any], warnings: list[str], where: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(requirements, list):
        return result
    for requirement in requirements:
        if not isinstance(requirement, dict):
            continue
        if not requirement:
            result.append({"optional": True, "schemes": []})
            continue
        entry = []
        for name, scopes in requirement.items():
            if name not in schemes:
                warnings.append(f"{where}: security scheme '{name}' is not defined in components.securitySchemes.")
            scope_list = scopes if isinstance(scopes, list) else []
            entry.append({"scheme": name, "scopes": [s for s in scope_list if isinstance(s, str)]})
        result.append({"optional": False, "schemes": entry})
    return result


def _normalize_scheme(scheme: dict[str, Any]) -> dict[str, Any]:
    result = {
        key: scheme[key]
        for key in ("type", "description", "scheme", "bearerFormat", "in", "name", "openIdConnectUrl")
        if isinstance(scheme.get(key), str)
    }
    flows = scheme.get("flows")
    if isinstance(flows, dict):
        result["flows"] = {
            flow: {
                "scopes": sorted((details.get("scopes") or {}).keys()),
                **{k: details[k] for k in ("authorizationUrl", "tokenUrl", "refreshUrl") if isinstance(details.get(k), str)},
            }
            for flow, details in flows.items()
            if isinstance(details, dict)
        }
    return result


def normalize(doc: dict[str, Any], version: str) -> dict[str, Any]:
    resolver = _Resolver(doc)
    warnings: list[str] = []

    info = doc.get("info", {})
    components = doc.get("components") if isinstance(doc.get("components"), dict) else {}
    raw_schemes = components.get("securitySchemes") if isinstance(components.get("securitySchemes"), dict) else {}
    schemes = {
        name: _normalize_scheme(resolver.shallow(s))
        for name, s in raw_schemes.items()
        if isinstance(resolver.shallow(s), dict)
    }
    global_security = _normalize_security(doc.get("security"), schemes, warnings, "Global security")

    endpoints: list[dict[str, Any]] = []
    tag_names: list[str] = []
    for path, item in (doc.get("paths") or {}).items():
        item = resolver.shallow(item)
        for method in HTTP_METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            where = f"{method.upper()} {path}"
            if "security" in operation:
                security = _normalize_security(operation["security"], schemes, warnings, where)
                source = "operation"
            else:
                security = copy.deepcopy(global_security)
                source = "global" if global_security else "none"

            body = operation.get("requestBody")
            request_body = None
            if body is not None:
                body = resolver.shallow(body)
                request_body = {
                    "required": bool(body.get("required", False)),
                    "description": _text(body.get("description")),
                    "content": _normalize_content(resolver, body.get("content")),
                }

            responses = []
            for status, response in (operation.get("responses") or {}).items():
                response = resolver.shallow(response)
                if not isinstance(response, dict):
                    continue
                headers = response.get("headers") if isinstance(response.get("headers"), dict) else {}
                responses.append(
                    {
                        "status": status,
                        "description": _text(response.get("description")),
                        "content": _normalize_content(resolver, response.get("content")),
                        "headers": sorted(headers.keys()),
                    }
                )

            tags = [t for t in operation.get("tags", []) if isinstance(t, str)]
            tag_names.extend(t for t in tags if t not in tag_names)
            endpoints.append(
                {
                    "path": path,
                    "method": method.upper(),
                    "operation_id": _text(operation.get("operationId")),
                    "summary": _text(operation.get("summary")) or _text(item.get("summary")),
                    "description": _text(operation.get("description")) or _text(item.get("description")),
                    "tags": tags,
                    "deprecated": bool(operation.get("deprecated", False)),
                    "parameters": _merge_parameters(resolver, item.get("parameters"), operation.get("parameters")),
                    "request_body": request_body,
                    "responses": responses,
                    "security": security,
                    "security_source": source,
                }
            )

    declared_tags = {t["name"]: _text(t.get("description")) for t in doc.get("tags", []) if isinstance(t, dict) and _is_str(t.get("name"))}
    tags = [{"name": name, "description": declared_tags.get(name, "")} for name in list(declared_tags) + [t for t in tag_names if t not in declared_tags]]

    if resolver.circular:
        warnings.append(
            "Circular references were found and shown as links: " + ", ".join(sorted(resolver.circular)) + "."
        )
    if resolver.truncated:
        warnings.append("Some schemas were too large or too deeply nested to expand fully and were truncated.")

    schemas = components.get("schemas") if isinstance(components.get("schemas"), dict) else {}
    return {
        "openapi": version,
        "info": {
            "title": _text(info.get("title")),
            "version": str(info.get("version", "")).strip(),
            "description": _text(info.get("description")),
        },
        "servers": [
            {"url": s["url"].strip(), "description": _text(s.get("description"))}
            for s in doc.get("servers", [])
            if isinstance(s, dict) and _is_str(s.get("url"))
        ],
        "tags": tags,
        "security_schemes": schemes,
        "global_security": global_security,
        "endpoints": endpoints,
        "stats": {
            "endpoints": len(endpoints),
            "paths": len(doc.get("paths") or {}),
            "schemas": len(schemas),
            "security_schemes": len(schemes),
        },
        "warnings": list(dict.fromkeys(warnings)),
    }


def parse_specification(filename: str, content: bytes) -> ParsedSpec:
    """Load, validate and normalize an uploaded document. Raises SpecLoadError / SpecValidationError."""
    doc, content_format, text = load_document(filename, content)
    version = validate_document(doc)
    return ParsedSpec(version=version, content_format=content_format, raw_text=text, model=normalize(doc, version))
