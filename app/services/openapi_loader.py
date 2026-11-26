"""Safely load an uploaded OpenAPI document (JSON or YAML) into plain Python data.

Defences against hostile documents:
* size is limited by the caller before decoding;
* YAML is parsed with a SafeLoader subclass that refuses aliases, which blocks
  "billion laughs" style expansion bombs (anchors without aliases are harmless);
* nesting depth and total node count are bounded;
* YAML-specific values (dates, non-string keys) are converted so the result is
  JSON-serializable and can be stored as JSON.
"""

import datetime as dt
import json
from typing import Any

import yaml

MAX_DEPTH = 64
MAX_NODES = 200_000


class SpecLoadError(Exception):
    """The file could not be read as a JSON/YAML document. Message is user-facing."""


class _NoAliasSafeLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):  # type: ignore[no-untyped-def]
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise SpecLoadError(
                f"YAML aliases (*{event.anchor}) are not supported (line {event.start_mark.line + 1})."
            )
        return super().compose_node(parent, index)


def detect_format(filename: str, text: str) -> str:
    lower = filename.lower()
    if lower.endswith(".json"):
        return "json"
    if lower.endswith((".yaml", ".yml")):
        return "yaml"
    return "json" if text.lstrip().startswith("{") else "yaml"


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SpecLoadError("The file must be UTF-8 encoded text.") from exc


def _normalize(value: Any, depth: int, budget: list[int]) -> Any:
    """Make the document JSON-compatible and enforce depth / size limits."""
    if depth > MAX_DEPTH:
        raise SpecLoadError(f"The document is nested more than {MAX_DEPTH} levels deep.")
    budget[0] -= 1
    if budget[0] < 0:
        raise SpecLoadError(f"The document is too large (more than {MAX_NODES:,} values).")

    if isinstance(value, dict):
        return {_key(k): _normalize(v, depth + 1, budget) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v, depth + 1, budget) for v in value]
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, float) and value != value:  # NaN is not valid JSON
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _key(key: Any) -> str:
    # YAML turns unquoted response codes (200) and booleans into non-strings.
    if isinstance(key, bool):
        return "true" if key else "false"
    if key is None:
        return "null"
    return str(key)


def load_document(filename: str, content: bytes) -> tuple[dict[str, Any], str, str]:
    """Return (document, format, decoded_text)."""
    if not content.strip():
        raise SpecLoadError("The uploaded file is empty.")
    text = _decode(content)
    fmt = detect_format(filename, text)

    try:
        if fmt == "json":
            data = json.loads(text)
        else:
            data = yaml.load(text, Loader=_NoAliasSafeLoader)  # noqa: S506 - safe loader subclass
    except SpecLoadError:
        raise
    except json.JSONDecodeError as exc:
        raise SpecLoadError(f"Invalid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno}).") from exc
    except yaml.MarkedYAMLError as exc:
        line = f" (line {exc.problem_mark.line + 1})" if exc.problem_mark else ""
        raise SpecLoadError(f"Invalid YAML: {exc.problem or exc}{line}.") from exc
    except yaml.YAMLError as exc:
        raise SpecLoadError(f"Invalid YAML: {exc}") from exc
    except RecursionError as exc:
        raise SpecLoadError("The document is nested too deeply.") from exc

    if not isinstance(data, dict):
        raise SpecLoadError("The document must be a JSON/YAML object at the top level.")
    try:
        normalized = _normalize(data, 0, [MAX_NODES])
    except RecursionError as exc:
        raise SpecLoadError("The document is nested too deeply.") from exc
    return normalized, fmt, text
