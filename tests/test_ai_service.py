"""AnthropicProvider behaviour with a stand-in SDK client (no network, no API key)."""

from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from app.core.config import Settings
from app.services.ai_service import (
    AIProviderError,
    AIResponseError,
    AnthropicProvider,
    build_provider,
    parse_json_object,
)


class FakeStream:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self._response, self._error = response, error

    def __enter__(self) -> "FakeStream":
        if self._error:
            raise self._error
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get_final_message(self) -> Any:
        return self._response


class FakeClient:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        outer = self

        class _Messages:
            def stream(self, **kwargs: Any) -> FakeStream:
                outer.calls.append(kwargs)
                return FakeStream(response, error)

        self.beta = SimpleNamespace(messages=_Messages())


def _message(text: str | None, stop_reason: str = "end_turn") -> Any:
    content = [] if text is None else [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(stop_reason=stop_reason, content=content)


def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, anthropic_api_key="sk-test", **kw)


def _status_error(cls: type, status: int) -> Exception:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("boom", response=httpx.Response(status, request=request), body=None)


def test_returns_parsed_json_and_sends_structured_output_request() -> None:
    client = FakeClient(_message('{"tests": []}'))
    provider = AnthropicProvider(_settings(ai_effort="medium"), client=client)
    schema = {"type": "object"}

    assert provider.complete_json("sys", "user", schema) == {"tests": []}
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["system"] == "sys"
    assert call["messages"] == [{"role": "user", "content": "user"}]
    assert call["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": schema}}
    assert call["fallbacks"] == "default"


@pytest.mark.parametrize(
    ("message", "error", "text"),
    [
        (_message(None, "refusal"), AIProviderError, "declined"),
        (_message('{"a"', "max_tokens"), AIResponseError, "cut off"),
        (_message(None), AIResponseError, "no text"),
        (_message("not json"), AIResponseError, "not valid JSON"),
        (_message("[1, 2]"), AIResponseError, "not a JSON object"),
    ],
)
def test_bad_responses(message: Any, error: type, text: str) -> None:
    provider = AnthropicProvider(_settings(), client=FakeClient(message))
    with pytest.raises(error, match=text):
        provider.complete_json("s", "u", {})


@pytest.mark.parametrize(
    ("exc", "text"),
    [
        (_status_error(anthropic.AuthenticationError, 401), "API key"),
        (_status_error(anthropic.RateLimitError, 429), "rate-limiting"),
        (_status_error(anthropic.InternalServerError, 500), "HTTP 500"),
        (anthropic.APITimeoutError(request=httpx.Request("POST", "https://x")), "in time"),
        (anthropic.APIConnectionError(request=httpx.Request("POST", "https://x")), "connect"),
    ],
)
def test_api_errors_become_provider_errors(exc: Exception, text: str) -> None:
    provider = AnthropicProvider(_settings(), client=FakeClient(error=exc))
    with pytest.raises(AIProviderError, match=text):
        provider.complete_json("s", "u", {})


def test_build_provider_requires_key() -> None:
    assert build_provider(Settings(_env_file=None, anthropic_api_key="")) is None
    assert build_provider(Settings(_env_file=None, anthropic_api_key="   ")) is None
    assert isinstance(build_provider(_settings()), AnthropicProvider)


def test_api_key_not_in_settings_repr() -> None:
    assert "sk-test" not in repr(_settings())


def test_parse_json_object() -> None:
    assert parse_json_object('{"x": 1}') == {"x": 1}
    with pytest.raises(AIResponseError):
        parse_json_object("")
