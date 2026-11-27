"""Helpers for execution-engine tests: fake test cases, resolvers and mock transports."""

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx

from app.schemas.test_case import TestDefinition
from app.services.http_client import ClientLimits, SafeHttpClient
from app.services.network_guard import NetworkPolicy

PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"
TOKEN = "tok_live_SECRET_9f8e7d6c"

PET_ENDPOINT: dict[str, Any] = {
    "method": "GET",
    "path": "/pets/{petId}",
    "responses": [
        {
            "status": "200",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["id", "name"],
                        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                    }
                }
            },
        }
    ],
}


def make_case(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "name": "Get pet",
        "category": "positive",
        "endpoint_path": "/pets/{petId}",
        "http_method": "GET",
        "path_params": [{"name": "petId", "value": "1"}],
        "expected_status_codes": [200],
        "expected_conditions": [{"type": "json_path_equals", "path": "$.name", "value": "Rex"}],
    }
    data.update(overrides)
    definition = TestDefinition(**data)
    return SimpleNamespace(
        id=1,
        name=definition.name,
        description=definition.description,
        category=definition.category,
        generation_reason=definition.reason,
        endpoint_path=definition.endpoint_path,
        http_method=definition.http_method,
        request_configuration=definition.request_configuration(),
        expected_results=definition.expected_results(),
    )


class ScriptedResolver:
    """Returns successive answers per host (the last answer repeats) and counts lookups."""

    def __init__(self, answers: dict[str, list[list[str]]]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        options = self.answers.get(host)
        if not options:
            raise OSError("unknown host")
        n = sum(1 for h in self.calls if h == host)
        return options[min(n, len(options)) - 1]


class RecordingHandler:
    """MockTransport handler: records requests and replies via a function."""

    def __init__(self, reply: Callable[[httpx.Request], httpx.Response]) -> None:
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return self.reply(request)


def json_response(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(data).encode(), headers={"Content-Type": "application/json", **(headers or {})})


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
    hosts: list[str] | None = None,
    resolver: Callable[[str, int], list[str]] | None = None,
    allow_private: bool = False,
    timeout: float = 5.0,
    max_bytes: int = 1024 * 1024,
    max_redirects: int = 5,
) -> SafeHttpClient:
    policy = NetworkPolicy(
        hosts if hosts is not None else ["api.example.com"],
        allow_private=allow_private,
        resolver=resolver or ScriptedResolver({"api.example.com": [[PUBLIC]]}),
    )
    return SafeHttpClient(policy, ClientLimits(timeout, max_bytes, max_redirects), transport=httpx.MockTransport(handler))
