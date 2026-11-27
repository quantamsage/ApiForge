import base64
import json

import pytest

from app.schemas.test_case import TestDefinition
from app.services.redaction import REDACTED, redact_body, redact_headers, redact_text, redact_url
from app.services.request_builder import (
    AuthConfig,
    MissingCredentialsError,
    RequestBuildError,
    build_path,
    build_request,
)

BASE = "https://api.example.com/v1"
NO_AUTH = AuthConfig("none")


def definition(**overrides) -> TestDefinition:
    data = {
        "name": "t",
        "category": "positive",
        "endpoint_path": "/pets/{petId}",
        "http_method": "GET",
        "path_params": [{"name": "petId", "value": "1"}],
        "expected_status_codes": [200],
    }
    data.update(overrides)
    return TestDefinition(**data)


# ------------------------------------------------------------------ path / URL


@pytest.mark.parametrize(
    ("value", "encoded"),
    [
        ("1", "1"),
        ("a b", "a%20b"),
        ("../admin", "..%2Fadmin"),
        ("..", "%2E%2E"),
        (".", "%2E"),
        ("x?y=1#z", "x%3Fy%3D1%23z"),
        ("ü", "%C3%BC"),
        ("%2F", "%252F"),
    ],
)
def test_path_params_are_percent_encoded(value: str, encoded: str) -> None:
    assert build_path("/pets/{petId}", {"petId": value}) == f"/pets/{encoded}"


def test_missing_path_param() -> None:
    with pytest.raises(RequestBuildError, match="petId"):
        build_path("/pets/{petId}", {})


def test_url_query_headers_and_json_body() -> None:
    req = build_request(
        BASE + "/",
        definition(
            endpoint_path="/pets",
            http_method="POST",
            path_params=[],
            query_params=[{"name": "limit", "value": "10"}, {"name": "q", "value": "a&b"}],
            headers=[{"name": "X-Trace", "value": "abc"}],
            body={"kind": "json", "json_value": {"name": "Rex"}, "content_type": "application/json"},
            expected_status_codes=[201],
        ),
        NO_AUTH,
    )
    assert req.method == "POST"
    assert req.url == "https://api.example.com/v1/pets?limit=10&q=a%26b"
    headers = dict(req.headers)
    assert headers["X-Trace"] == "abc"
    assert headers["Content-Type"] == "application/json"
    assert json.loads(req.body) == {"name": "Rex"}
    assert not req.auth_applied


def test_raw_body() -> None:
    req = build_request(
        BASE,
        definition(
            endpoint_path="/pets", http_method="POST", path_params=[],
            body={"kind": "raw", "raw_text": "{not json", "content_type": "application/json"}, expected_status_codes=[400],
        ),
        NO_AUTH,
    )
    assert req.body == b"{not json"


# ------------------------------------------------------------------ credentials


def test_bearer_auth() -> None:
    req = build_request(BASE, definition(), AuthConfig("bearer", {}, "tok-123456"))
    assert ("Authorization", "Bearer tok-123456") in req.headers
    assert req.auth_applied and "tok-123456" in req.secret_values


def test_basic_auth() -> None:
    req = build_request(BASE, definition(), AuthConfig("basic", {"username": "alice"}, "pa55word"))
    token = base64.b64encode(b"alice:pa55word").decode()
    assert ("Authorization", f"Basic {token}") in req.headers
    assert token in req.secret_values


def test_api_key_header_and_query() -> None:
    header = build_request(BASE, definition(), AuthConfig("api_key", {"name": "X-Key", "location": "header"}, "k-secret"))
    assert ("X-Key", "k-secret") in header.headers
    query = build_request(BASE, definition(), AuthConfig("api_key", {"name": "key", "location": "query"}, "k-secret"))
    assert query.url.endswith("?key=k-secret")
    assert "key" in query.secret_query_names


def test_use_auth_false_sends_no_credentials() -> None:
    req = build_request(BASE, definition(use_auth=False), AuthConfig("bearer", {}, "tok-123456"))
    assert not any(n.lower() == "authorization" for n, _ in req.headers)
    assert not req.auth_applied


def test_missing_secret_raises() -> None:
    with pytest.raises(MissingCredentialsError):
        build_request(BASE, definition(), AuthConfig("bearer", {}, None))


def test_test_data_cannot_override_api_key_header() -> None:
    # TestDefinition blocks credential-looking names; a plain-looking name that the
    # project uses for its key is still replaced by the engine's value.
    d = definition(headers=[{"name": "X-Client", "value": "attacker-value"}])
    req = build_request(BASE, d, AuthConfig("api_key", {"name": "X-Client", "location": "header"}, "real-key"))
    values = [v for n, v in req.headers if n.lower() == "x-client"]
    assert values == ["real-key"]


# ------------------------------------------------------------------ redaction


def test_redact_headers() -> None:
    headers = [("Authorization", "Bearer abc"), ("Cookie", "s=1"), ("X-Key", "k"), ("Accept", "json"), ("X-Echo", "my tok-123456")]
    out = dict(redact_headers(headers, ["tok-123456"], {"x-key"}))
    assert out["Authorization"] == out["Cookie"] == out["X-Key"] == REDACTED
    assert out["Accept"] == "json"
    assert out["X-Echo"] == f"my {REDACTED}"


def test_redact_url() -> None:
    url = "https://api.example.com/v1/pets?key=k-secret&limit=5&access_token=zzz"
    out = redact_url(url, ["k-secret"], {"key"})
    assert "k-secret" not in out and "zzz" not in out
    assert "limit=5" in out


def test_redact_body_json_and_text() -> None:
    body = json.dumps({"user": "a", "password": "hunter22", "nested": {"api_key": "zz"}, "echo": "Bearer tok-123456"}).encode()
    stored = redact_body(body, ["tok-123456"])
    assert "hunter22" not in stored["text"] and "tok-123456" not in stored["text"] and '"zz"' not in stored["text"]
    assert '"user": "a"' in stored["text"]
    text = redact_body(b"Authorization: Bearer abcdefghijk\npassword=letmein", [])
    assert "abcdefghijk" not in text["text"] and "letmein" not in text["text"]


def test_redact_body_truncates() -> None:
    stored = redact_body(b"x" * 50_000, [])
    assert stored["truncated"] and len(stored["text"]) == 16 * 1024 and stored["size"] == 50_000


def test_redact_text_encoded_secret() -> None:
    assert "a b&c" not in redact_text("q=a%20b%26c", ["a b&c"])
