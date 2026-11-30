import json
import time

import httpx
import pytest

from app.services.request_builder import AuthConfig
from app.services.test_executor import execute_test
from tests.engine_helpers import (
    OTHER_PUBLIC,
    PET_ENDPOINT,
    PUBLIC,
    TOKEN,
    RecordingHandler,
    ScriptedResolver,
    json_response,
    make_case,
    make_client,
)

BASE = "https://api.example.com/v1"
NO_AUTH = AuthConfig("none")
BEARER = AuthConfig("bearer", {}, TOKEN)


def run(handler, case=None, auth=NO_AUTH, endpoint=PET_ENDPOINT, base=BASE, **client_kwargs):
    with make_client(handler, **client_kwargs) as client:
        return execute_test(case or make_case(), base_url=base, auth=auth, endpoint=endpoint, client=client)


def everything(outcome) -> str:
    return json.dumps([outcome.request_details, outcome.response_details, outcome.assertions, outcome.error_message])


# ------------------------------------------------------------------ classification


def test_passed_and_connection_pinned_to_validated_ip() -> None:
    handler = RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"}))
    outcome = run(handler)
    assert outcome.status == "PASSED", outcome.assertions
    [request] = handler.requests
    assert request.url.host == PUBLIC  # connects to the IP that was checked
    assert request.url.path == "/v1/pets/1"
    assert request.headers["host"] == "api.example.com"
    assert request.extensions["sni_hostname"] == "api.example.com"  # TLS verifies the real name
    assert outcome.response_details["status_code"] == 200
    assert outcome.request_details["hops"][0]["ip"] == PUBLIC
    assert outcome.duration >= 0


def test_unexpected_status_is_failed() -> None:
    outcome = run(RecordingHandler(lambda r: json_response({"error": "nope"}, 404)))
    assert outcome.status == "FAILED"
    status = outcome.assertions[0]
    assert status["name"] == "status_code" and status["actual"] == 404 and not status["passed"]
    assert "got 404" in outcome.error_message


def test_invalid_json_is_failed_not_error() -> None:
    outcome = run(RecordingHandler(lambda r: httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})))
    assert outcome.status == "FAILED"
    assert "not valid JSON" in outcome.assertions[1]["message"]


@pytest.mark.parametrize(
    ("exc", "fragment"),
    [
        (httpx.ReadTimeout("slow"), "timed out"),
        (httpx.ConnectTimeout("slow"), "timed out"),
        (httpx.ConnectError("refused"), "Could not connect"),
        (httpx.RemoteProtocolError("bad"), "RemoteProtocolError"),
    ],
)
def test_transport_errors_are_error(exc, fragment) -> None:
    def boom(request):
        raise exc

    outcome = run(RecordingHandler(boom))
    assert outcome.status == "ERROR" and fragment in outcome.error_message
    assert outcome.assertions == []


def test_oversized_response_is_error() -> None:
    big = b"x" * 5000
    outcome = run(RecordingHandler(lambda r: httpx.Response(200, content=big)), max_bytes=1000)
    assert outcome.status == "ERROR" and "larger than" in outcome.error_message


def test_oversized_declared_content_length_is_error() -> None:
    outcome = run(
        RecordingHandler(lambda r: httpx.Response(200, content=b"{}", headers={"Content-Length": "99999999"})),
        max_bytes=1000,
    )
    assert outcome.status == "ERROR" and "larger than" in outcome.error_message


def test_endpoint_missing_from_spec_is_skipped() -> None:
    handler = RecordingHandler(lambda r: json_response({}))
    outcome = run(handler, endpoint=None)
    assert outcome.status == "SKIPPED" and "not in the active specification" in outcome.error_message
    assert handler.requests == []


def test_missing_credentials_is_skipped() -> None:
    handler = RecordingHandler(lambda r: json_response({}))
    outcome = run(handler, auth=AuthConfig("bearer", {}, None))
    assert outcome.status == "SKIPPED" and handler.requests == []


def test_invalid_stored_test_is_error() -> None:
    case = make_case()
    case.http_method = "FETCH"
    outcome = run(RecordingHandler(lambda r: json_response({})), case=case)
    assert outcome.status == "ERROR" and "no longer valid" in outcome.error_message


# ------------------------------------------------------------------ network protections


def test_host_not_in_allowlist_is_blocked_without_sending() -> None:
    handler = RecordingHandler(lambda r: json_response({}))
    outcome = run(handler, base="https://other.example.org/v1")
    assert outcome.status == "ERROR" and "not in ALLOWED_TARGET_HOSTS" in outcome.error_message
    assert handler.requests == []


def test_empty_allowlist_blocks() -> None:
    handler = RecordingHandler(lambda r: json_response({}))
    outcome = run(handler, hosts=[])
    assert outcome.status == "ERROR" and handler.requests == []


def test_host_resolving_to_private_ip_is_blocked() -> None:
    handler = RecordingHandler(lambda r: json_response({}))
    resolver = ScriptedResolver({"api.example.com": [["10.0.0.8"]]})
    outcome = run(handler, resolver=resolver)
    assert outcome.status == "ERROR" and "blocked address" in outcome.error_message
    assert handler.requests == []


@pytest.mark.parametrize(
    "location",
    [
        "http://169.254.169.254/latest/meta-data/iam/",
        "http://127.0.0.1:8080/admin",
        "http://[::ffff:169.254.169.254]/",
        "http://localhost/",
        "file:///etc/passwd",
    ],
)
def test_redirect_to_restricted_destination_is_blocked(location: str) -> None:
    handler = RecordingHandler(lambda r: httpx.Response(302, headers={"Location": location}))
    outcome = run(handler)
    assert outcome.status == "ERROR" and outcome.error_message.startswith("Blocked")
    assert len(handler.requests) == 1  # the forbidden hop was never sent


def test_dns_rebinding_cannot_switch_the_connection() -> None:
    # First lookup returns a public address, any later lookup a private one.
    resolver = ScriptedResolver({"api.example.com": [[PUBLIC], ["127.0.0.1"]]})

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pets/1":
            return httpx.Response(302, headers={"Location": "/v1/pets/2"})
        return json_response({"id": 2, "name": "Rex"})

    handler = RecordingHandler(reply)
    outcome = run(handler, resolver=resolver)
    # The first hop went to the validated public IP; the redirect re-resolved,
    # got the rebound private answer and was refused instead of connecting.
    assert handler.requests[0].url.host == PUBLIC
    assert len(handler.requests) == 1
    assert outcome.status == "ERROR" and "blocked address" in outcome.error_message


def test_resolution_happens_once_per_hop() -> None:
    resolver = ScriptedResolver({"api.example.com": [[PUBLIC]]})
    run(RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"})), resolver=resolver)
    assert resolver.calls == ["api.example.com"]


def test_same_origin_redirect_is_followed_with_auth() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pets/1":
            return httpx.Response(301, headers={"Location": "https://api.example.com/v1/pets/1/"})
        return json_response({"id": 1, "name": "Rex"})

    handler = RecordingHandler(reply)
    outcome = run(handler, auth=BEARER)
    assert outcome.status == "PASSED"
    assert [h["status_code"] for h in outcome.request_details["hops"]] == [301, 200]
    assert handler.requests[1].headers["authorization"] == f"Bearer {TOKEN}"


def test_cross_origin_redirect_drops_credentials() -> None:
    resolver = ScriptedResolver({"api.example.com": [[PUBLIC]], "cdn.example.com": [[OTHER_PUBLIC]]})

    def reply(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "api.example.com":
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/pets/1"})
        return json_response({"id": 1, "name": "Rex"})

    handler = RecordingHandler(reply)
    outcome = run(handler, auth=BEARER, hosts=["api.example.com", "cdn.example.com"], resolver=resolver)
    assert outcome.status == "PASSED"
    assert "authorization" not in handler.requests[1].headers
    assert handler.requests[1].url.host == OTHER_PUBLIC


def test_too_many_redirects() -> None:
    outcome = run(RecordingHandler(lambda r: httpx.Response(302, headers={"Location": "/again"})), max_redirects=3)
    assert outcome.status == "ERROR" and "More than 3 redirects" in outcome.error_message


def test_expected_redirect_is_not_followed() -> None:
    handler = RecordingHandler(lambda r: httpx.Response(302, headers={"Location": "http://169.254.169.254/"}))
    outcome = run(handler, case=make_case(expected_status_codes=[302], expected_conditions=[{"type": "header_exists", "path": "Location"}]))
    assert outcome.status == "PASSED" and len(handler.requests) == 1


def test_post_303_becomes_get_without_body() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(303, headers={"Location": "/v1/pets/9"})
        return json_response({"id": 9, "name": "Rex"}, 200)

    handler = RecordingHandler(reply)
    case = make_case(
        endpoint_path="/pets", http_method="POST", path_params=[],
        body={"kind": "json", "json_value": {"name": "Rex"}}, expected_status_codes=[200],
    )
    outcome = run(handler, case=case, endpoint={"method": "POST", "path": "/pets", "responses": []})
    assert outcome.status == "PASSED"
    assert handler.requests[1].method == "GET" and handler.requests[1].content == b""


# ------------------------------------------------------------------ credentials and redaction


def test_credentials_applied_but_never_returned() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        return json_response(
            {"id": 1, "name": "Rex", "echo": auth, "token": TOKEN},
            headers={"X-Echo": auth, "Set-Cookie": f"s={TOKEN}"},
        )

    handler = RecordingHandler(echo)
    case = make_case(expected_conditions=[{"type": "json_path_equals", "path": "$.echo", "value": "x"}])
    outcome = run(handler, case=case, auth=BEARER)
    assert handler.requests[0].headers["authorization"] == f"Bearer {TOKEN}"  # really sent
    assert TOKEN not in everything(outcome)  # never stored
    assert outcome.request_details["auth_applied"] is True


def test_api_key_query_redacted_in_stored_url() -> None:
    handler = RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"}))
    outcome = run(handler, auth=AuthConfig("api_key", {"name": "key", "location": "query"}, "k_SECRET_123"))
    assert handler.requests[0].url.params["key"] == "k_SECRET_123"
    assert "k_SECRET_123" not in everything(outcome)
    assert "key=%5BREDACTED%5D" in outcome.request_details["url"] or "[REDACTED]" in outcome.request_details["url"]


def test_error_message_never_contains_secret() -> None:
    def boom(request):
        raise httpx.ConnectError(f"failed for {request.url}")

    outcome = run(RecordingHandler(boom), auth=AuthConfig("api_key", {"name": "key", "location": "query"}, "k_SECRET_123"))
    assert "k_SECRET_123" not in everything(outcome)


def test_schema_condition_uses_spec() -> None:
    case = make_case(expected_conditions=[{"type": "matches_response_schema"}])
    assert run(RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"})), case=case).status == "PASSED"
    assert run(RecordingHandler(lambda r: json_response({"id": "1"})), case=case).status == "FAILED"


# ------------------------------------------------------------------ security review regressions


def test_api_key_never_logged(caplog) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    handler = RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"}))
    run(handler, auth=AuthConfig("api_key", {"name": "key", "location": "query"}, "k_SECRET_LOGGED"))
    assert handler.requests  # the key was sent...
    assert "k_SECRET_LOGGED" not in caplog.text  # ...but never logged


def test_identity_encoding_requested() -> None:
    handler = RecordingHandler(lambda r: json_response({"id": 1, "name": "Rex"}))
    run(handler)
    assert handler.requests[0].headers["accept-encoding"] == "identity"


def test_redaction_is_fast_on_adversarial_bodies() -> None:
    import time

    from app.services.redaction import redact_body

    started = time.monotonic()
    redact_body(b"a" * 1_000_000, ["tok"])
    redact_body(("token" + "-" * 999_990).encode(), [])
    assert time.monotonic() - started < 2.0


def test_dangerous_regex_patterns_rejected() -> None:
    from pydantic import ValidationError

    from app.schemas.test_case import ResponseCondition

    for pattern in ("(a+)+$", "(a|aa)*$", r"(\w+)\1"):
        with pytest.raises(ValidationError):
            ResponseCondition(type="json_path_matches", path="$.name", value=pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        "a*a*a*b",  # polynomial backtracking without nesting
        ".*.*.*x",
        "a{0,1000}a{0,1000}a{0,1000}b",
        "a?" * 10 + "a" * 10,  # exponential: many optional items
        "a*a?a?a?a*b",
        "[ax]*[ax]*x[ax]*[ax]*b",  # the separator is matched by the quantified atoms
    ],
)
def test_backtracking_heavy_patterns_rejected(pattern: str) -> None:
    from app.schemas.test_case import regex_problem

    assert regex_problem(pattern) is not None


@pytest.mark.parametrize(
    "pattern",
    [r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?$", r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$", r"^[A-Z]{2}\d+$",
     r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", r"[*+?{]"],
)
def test_ordinary_patterns_still_allowed(pattern: str) -> None:
    from app.schemas.test_case import regex_problem

    assert regex_problem(pattern) is None


def test_worst_allowed_pattern_on_hostile_value_is_bounded() -> None:
    """The slowest patterns that pass the rules, on a long adversarial value, finish quickly."""
    from app.schemas.test_case import ResponseCondition
    from app.services.response_validator import CapturedResponse, evaluate

    body = json.dumps({"v": "a" * 50_000}).encode()
    response = CapturedResponse(200, [("Content-Type", "application/json")], body)
    started = time.monotonic()
    for pattern in ("a*a*b", "a*a?a*b", "a*a*xa*a*b", "a*a?a?a?a?a?b"):
        condition = ResponseCondition(type="json_path_matches", path="$.v", value=pattern)
        evaluate([200], [condition], response, None)
    assert time.monotonic() - started < 6.0
