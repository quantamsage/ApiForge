"""AI provider abstraction.

The application depends only on :class:`AIProvider`: give it a system prompt, a
user message and a JSON Schema, get back a JSON object. Swapping in another LLM
vendor means writing one more implementation of ``complete_json``.

The AI never executes anything and never sees credentials. Everything it
returns is treated as untrusted input and validated by the caller before use.
"""

import json
from typing import Any, Protocol

import anthropic

from app.core.config import Settings


class AIProviderError(Exception):
    """The AI service failed, timed out or declined the request. Message is user-facing."""


class AIResponseError(Exception):
    """The AI answered, but not with a usable JSON object. Message is user-facing."""


class AIProvider(Protocol):
    def complete_json(self, system: str, user_message: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Return a JSON object for ``schema``.

        Raises AIProviderError for transport/service failures and refusals, and
        AIResponseError when the reply is not a JSON object.
        """
        ...


def parse_json_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise AIResponseError("The AI response was not valid JSON.") from exc
    if not isinstance(value, dict):
        raise AIResponseError("The AI response was not a JSON object.")
    return value


class AnthropicProvider:
    """Claude through the official Anthropic SDK, using structured outputs for JSON replies."""

    # If a safety classifier declines, the API re-runs the request on the
    # recommended fallback model inside the same call instead of failing.
    _FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._model = settings.anthropic_model
        self._max_tokens = settings.ai_max_tokens
        self._effort = settings.ai_effort
        self._client = client or anthropic.Anthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout=settings.ai_timeout_seconds,
            max_retries=2,
        )

    @property
    def model_name(self) -> str:
        return self._model

    def complete_json(self, system: str, user_message: str, schema: dict[str, Any]) -> dict[str, Any]:
        try:
            # Streaming avoids HTTP timeouts on long generations; we only need the final message.
            with self._client.beta.messages.stream(
                model=self._model,
                max_tokens=self._max_tokens,
                system=system,
                messages=[{"role": "user", "content": user_message}],
                output_config={
                    "effort": self._effort,
                    "format": {"type": "json_schema", "schema": schema},
                },
                betas=[self._FALLBACK_BETA],
                fallbacks="default",
            ) as stream:
                response = stream.get_final_message()
        except anthropic.AuthenticationError as exc:
            raise AIProviderError("The AI service rejected the API key.") from exc
        except anthropic.RateLimitError as exc:
            raise AIProviderError("The AI service is rate-limiting requests. Try again shortly.") from exc
        except anthropic.APITimeoutError as exc:
            raise AIProviderError("The AI service did not respond in time.") from exc
        except anthropic.APIStatusError as exc:
            raise AIProviderError(f"The AI service returned an error (HTTP {exc.status_code}).") from exc
        except anthropic.APIConnectionError as exc:
            raise AIProviderError("Could not connect to the AI service.") from exc

        if response.stop_reason == "refusal":
            raise AIProviderError("The AI declined this request.")
        if response.stop_reason == "max_tokens":
            raise AIResponseError("The AI response was cut off before it was complete.")

        text = next((block.text for block in response.content if block.type == "text"), None)
        if text is None:
            raise AIResponseError("The AI response contained no text.")
        return parse_json_object(text)


def build_provider(settings: Settings) -> AIProvider | None:
    """Return the configured provider, or None when no API key is set."""
    if not settings.ai_configured:
        return None
    return AnthropicProvider(settings)
