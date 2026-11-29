"""End-to-end execution over real sockets against the local mock API (scripts/mock_api.py).

The mock API runs in-process on 127.0.0.1 with an ephemeral port. Private
targets are allowed only for these tests; everything else uses the real
resolver, real HTTPX transport and real redirects.
"""

import json
import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn

from app.services.http_client import ClientLimits, SafeHttpClient
from app.services.network_guard import NetworkPolicy
from app.services.request_builder import AuthConfig
from app.services.test_executor import execute_test
from scripts import mock_api
from tests.engine_helpers import make_case

ANY = {"method": "GET", "path": "/any", "responses": []}


@pytest.fixture(scope="module")
def mock_server() -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(mock_api.app, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("mock API did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def client(timeout: float = 3.0, max_bytes: int = 1_000_000, allow_private: bool = True, hosts=("127.0.0.1:*",)) -> SafeHttpClient:
    return SafeHttpClient(NetworkPolicy(list(hosts), allow_private=allow_private), ClientLimits(timeout, max_bytes, 3))


def run(base: str, case, auth=AuthConfig("none"), endpoint=ANY, **kwargs):
    with client(**kwargs) as c:
        return execute_test(case, base_url=base, auth=auth, endpoint=endpoint, client=c)


def get(path: str, status=(200,), conditions=None, **extra):
    return make_case(
        endpoint_path=path, path_params=[], expected_status_codes=list(status),
        expected_conditions=conditions or [], **extra,
    )


def test_successful_request(mock_server: str) -> None:
    case = make_case(expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value": "Rex"},
                                          {"type": "json_path_type", "path": "$.tags", "value": "array"}])
    outcome = run(mock_server, case)
    assert outcome.status == "PASSED", outcome.assertions
    assert outcome.response_details["status_code"] == 200


def test_unexpected_status(mock_server: str) -> None:
    case = make_case(path_params=[{"name": "petId", "value": "999"}])
    outcome = run(mock_server, case)
    assert outcome.status == "FAILED" and outcome.response_details["status_code"] == 404


def test_invalid_json(mock_server: str) -> None:
    outcome = run(mock_server, get("/not-json", conditions=[{"type": "body_is_json"}]))
    assert outcome.status == "FAILED" and "not valid JSON" in outcome.assertions[1]["message"]


def test_timeout(mock_server: str) -> None:
    outcome = run(mock_server, get("/slow", query_params=[{"name": "seconds", "value": "2"}]), timeout=0.5)
    assert outcome.status == "ERROR" and "timed out" in outcome.error_message


def test_oversized_response(mock_server: str) -> None:
    outcome = run(mock_server, get("/big"), max_bytes=100_000)
    assert outcome.status == "ERROR" and "larger than" in outcome.error_message


def test_connection_refused() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    outcome = run(f"http://127.0.0.1:{port}", get("/health"))
    assert outcome.status == "ERROR" and "Could not connect" in outcome.error_message


@pytest.mark.parametrize(
    "target",
    ["http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/", "http://0.0.0.0:80/", "http://example.com/"],
)
def test_real_redirect_to_restricted_target_blocked(mock_server: str, target: str) -> None:
    case = get("/redirect", query_params=[{"name": "to", "value": target}])
    outcome = run(mock_server, case)
    assert outcome.status == "ERROR" and outcome.error_message.startswith("Blocked")
    assert len(outcome.request_details) and outcome.response_details == {}


def test_real_redirect_within_allowed_host_followed(mock_server: str) -> None:
    case = get("/redirect", conditions=[{"type": "json_path_equals", "path": "$.status", "value": "ok"}],
               query_params=[{"name": "to", "value": "/health"}])
    outcome = run(mock_server, case)
    assert outcome.status == "PASSED"
    assert [h["status_code"] for h in outcome.request_details["hops"]] == [302, 200]


def test_loopback_blocked_without_private_flag(mock_server: str) -> None:
    outcome = run(mock_server, get("/health"), allow_private=False)
    assert outcome.status == "ERROR" and "loopback" in outcome.error_message


def test_echoed_credentials_redacted(mock_server: str) -> None:
    secret = "mock-secret-token-123"
    outcome = run(mock_server, get("/echo"), auth=AuthConfig("bearer", {}, secret))
    assert outcome.status == "PASSED"
    stored = json.dumps([outcome.request_details, outcome.response_details, outcome.assertions])
    assert secret not in stored and "[REDACTED]" in stored


def test_auth_endpoint_with_bearer(mock_server: str) -> None:
    case = make_case(
        endpoint_path="/pets", http_method="POST", path_params=[],
        body={"kind": "json", "json_value": {"name": "Max"}}, expected_status_codes=[201],
        expected_conditions=[{"type": "json_path_equals", "path": "$.name", "value": "Max"}],
    )
    ok = run(mock_server, case, auth=AuthConfig("bearer", {}, mock_api.TOKEN))
    denied = run(mock_server, case, auth=AuthConfig("bearer", {}, "wrong-token"))
    assert ok.status == "PASSED" and denied.status == "FAILED"


def test_environment_proxies_are_ignored(mock_server: str, monkeypatch) -> None:
    """A proxy from the environment could forward requests past the IP checks; it must never be used."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")  # nothing listens there
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    outcome = run(mock_server, get("/health"))
    assert outcome.status == "PASSED"


@pytest.mark.parametrize("host", ["2130706433", "0x7f.0.0.1", "127.1"])
def test_numeric_host_tricks_are_blocked_on_redirect(mock_server: str, host: str) -> None:
    port = mock_server.rsplit(":", 1)[1]
    case = get("/redirect", query_params=[{"name": "to", "value": f"http://{host}:{port}/health"}])
    outcome = run(mock_server, case)
    assert outcome.status == "ERROR" and outcome.error_message.startswith("Blocked")
