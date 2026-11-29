"""Turn an approved, validated test definition into a concrete HTTP request.

Credentials are applied here, at send time, from the project's decrypted
secrets. Test data can never carry or override them: ``TestDefinition`` already
rejects credential headers and query parameters, and the builder additionally
drops any test header or parameter that collides with the one the
authentication scheme sets.
"""

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

from app.schemas.test_case import TestDefinition

USER_AGENT = "ApiForge-TestEngine/1.0"
_TEMPLATE_RE = re.compile(r"\{([^{}/]+)\}")


class RequestBuildError(Exception):
    """The test cannot be turned into a request (invalid configuration)."""


class MissingCredentialsError(Exception):
    """The test needs the project's credentials but none are available."""


@dataclass
class AuthConfig:
    """What the engine needs to authenticate requests for one project."""

    auth_type: str  # none | bearer | api_key | basic
    settings: dict[str, Any] = field(default_factory=dict)
    secret: str | None = None  # decrypted value; never stored or logged

    @property
    def requires_secret(self) -> bool:
        return self.auth_type != "none"


@dataclass
class PreparedRequest:
    method: str
    url: str
    headers: list[tuple[str, str]]
    body: bytes | None
    auth_applied: bool
    # Values that must never be persisted (credential material), and header /
    # query names that carry it. Used by the redaction step.
    secret_values: list[str] = field(default_factory=list)
    secret_header_names: set[str] = field(default_factory=set)
    secret_query_names: set[str] = field(default_factory=set)


def _encode_path_value(value: str) -> str:
    # Encode everything that is not unreserved, including "/" and "?", so a value
    # can never change the path structure. "." and ".." would still be collapsed
    # by URL normalisation, so those are encoded explicitly.
    if value in (".", ".."):
        return value.replace(".", "%2E")
    return quote(value, safe="")


def build_path(template: str, params: dict[str, str]) -> str:
    missing = [name for name in _TEMPLATE_RE.findall(template) if name not in params]
    if missing:
        raise RequestBuildError(f"Missing value for path parameter(s): {', '.join(missing)}.")
    return _TEMPLATE_RE.sub(lambda m: _encode_path_value(params[m.group(1)]), template)


def build_request(base_url: str, definition: TestDefinition, auth: AuthConfig) -> PreparedRequest:
    path = build_path(definition.endpoint_path, {p.name: p.value for p in definition.path_params})
    query: list[tuple[str, str]] = [(p.name, p.value) for p in definition.query_params]

    headers: list[tuple[str, str]] = [("User-Agent", USER_AGENT)]
    if not any(h.name.lower() == "accept" for h in definition.headers):
        headers.append(("Accept", "application/json, */*;q=0.5"))
    # Uncompressed responses keep MAX_RESPONSE_SIZE_BYTES meaningful: a small
    # compressed chunk can otherwise expand enormously in memory.
    if not any(h.name.lower() == "accept-encoding" for h in definition.headers):
        headers.append(("Accept-Encoding", "identity"))
    headers.extend((h.name, h.value) for h in definition.headers)

    body: bytes | None = None
    if definition.body is not None:
        if definition.body.kind == "json":
            body = json.dumps(definition.body.json_value, ensure_ascii=False).encode("utf-8")
        else:
            body = (definition.body.raw_text or "").encode("utf-8")
        headers = [(n, v) for n, v in headers if n.lower() != "content-type"]
        headers.append(("Content-Type", definition.body.content_type))

    prepared = PreparedRequest(method=definition.http_method, url="", headers=headers, body=body, auth_applied=False)
    if definition.use_auth and auth.requires_secret:
        if not auth.secret:
            raise MissingCredentialsError("This test uses the project's credentials, but none are stored.")
        _apply_auth(prepared, query, auth)

    url = base_url.rstrip("/") + path
    if query:
        url += "?" + urlencode(query, quote_via=quote)
    prepared.url = url
    return prepared


def _apply_auth(prepared: PreparedRequest, query: list[tuple[str, str]], auth: AuthConfig) -> None:
    secret = auth.secret or ""
    prepared.secret_values.append(secret)

    def set_header(name: str, value: str) -> None:
        prepared.headers = [(n, v) for n, v in prepared.headers if n.lower() != name.lower()]
        prepared.headers.append((name, value))
        prepared.secret_header_names.add(name.lower())

    if auth.auth_type == "bearer":
        set_header("Authorization", f"Bearer {secret}")
    elif auth.auth_type == "basic":
        username = str(auth.settings.get("username", ""))
        token = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
        prepared.secret_values.append(token)
        set_header("Authorization", f"Basic {token}")
    elif auth.auth_type == "api_key":
        name = str(auth.settings.get("name", ""))
        if not name:
            raise RequestBuildError("The project's API key configuration has no key name.")
        if auth.settings.get("location") == "query":
            query[:] = [(n, v) for n, v in query if n.lower() != name.lower()]
            query.append((name, secret))
            prepared.secret_query_names.add(name.lower())
        else:
            set_header(name, secret)
    else:
        raise RequestBuildError(f"Unsupported authentication type {auth.auth_type!r}.")
    prepared.auth_applied = True
