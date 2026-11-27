"""Test doubles for the AI provider (no network, no API key)."""

import json
from collections.abc import Callable
from typing import Any

Reply = dict[str, Any] | Exception | Callable[[str], dict[str, Any]]


class ScriptedProvider:
    """Returns scripted replies in order and records every prompt it receives.

    A reply may be a dict (returned), an exception (raised) or a function of the
    user prompt (called). When the script runs out, the last reply is reused.
    """

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def complete_json(self, system: str, user_message: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.calls.append({"system": system, "user": user_message, "schema": schema})
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(user_message)
        return json.loads(json.dumps(reply))  # fresh copy per call

    @property
    def all_prompts(self) -> str:
        return "\n".join(c["system"] + "\n" + c["user"] for c in self.calls)


def ai_test(**overrides: Any) -> dict[str, Any]:
    """A valid AI-generated test for the sample petstore spec (GET /pets/{petId})."""
    base: dict[str, Any] = {
        "name": "Get an existing pet",
        "description": "Fetch pet 1 and check its shape",
        "category": "positive",
        "reason": "Covers the main read path",
        "endpoint_path": "/pets/{petId}",
        "http_method": "GET",
        "use_auth": True,
        "path_params": [{"name": "petId", "value": "1"}],
        "query_params": [],
        "headers": [],
        "body_kind": "none",
        "body_text": None,
        "content_type": None,
        "expected_status_codes": [200],
        "expected_conditions": [{"type": "json_path_exists", "path": "$.id", "value_json": None}],
    }
    base.update(overrides)
    return base


def reply(*tests: dict[str, Any], notes: str = "") -> dict[str, Any]:
    return {"tests": list(tests), "notes": notes}


def reply_per_endpoint(user_message: str) -> dict[str, Any]:
    """Reply with one valid positive test for every endpoint named in the batch."""
    start = user_message.index("<generation_request>") + len("<generation_request>")
    request = json.loads(user_message[start : user_message.index("</generation_request>")])
    tests = []
    for key in request["endpoints_in_this_batch"]:
        method, path = key.split(" ", 1)
        params = [{"name": n, "value": "1"} for n in _template_names(path)]
        body = ("json", '{"name": "Rex"}') if method in ("POST", "PUT", "PATCH") else ("none", None)
        tests.append(
            ai_test(
                name=f"Smoke {key}",
                endpoint_path=path,
                http_method=method,
                path_params=params,
                body_kind=body[0],
                body_text=body[1],
                expected_status_codes=[200, 201, 204],
                expected_conditions=[],
            )
        )
    return reply(*tests)


def _template_names(path: str) -> list[str]:
    import re

    return re.findall(r"\{([^{}/]+)\}", path)
