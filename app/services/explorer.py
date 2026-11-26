"""Helpers that shape the normalized specification model for the endpoint explorer."""

from typing import Any

UNTAGGED = "Other endpoints"


def filter_endpoints(endpoints: list[dict[str, Any]], query: str = "", method: str = "") -> list[dict[str, Any]]:
    """Case-insensitive match on path, summary, operation id and tags, plus optional method."""
    needle = query.strip().lower()
    method = method.strip().upper()
    result = []
    for endpoint in endpoints:
        if method and endpoint["method"] != method:
            continue
        if needle:
            haystack = " ".join(
                [endpoint["path"], endpoint["summary"], endpoint["operation_id"], " ".join(endpoint["tags"])]
            ).lower()
            if needle not in haystack:
                continue
        result.append(endpoint)
    return result


def group_endpoints(
    model: dict[str, Any], endpoints: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Group endpoints by their first tag, in the order tags are declared; untagged ones last.

    Each endpoint keeps its index in the full endpoint list as ``index`` so links
    and anchors stay stable when the list is filtered.
    """
    all_endpoints = model["endpoints"]
    selected = all_endpoints if endpoints is None else endpoints
    index_of = {id(e): i for i, e in enumerate(all_endpoints)}

    descriptions = {t["name"]: t["description"] for t in model.get("tags", [])}
    order = [t["name"] for t in model.get("tags", [])]
    groups: dict[str, list[dict[str, Any]]] = {}
    for endpoint in selected:
        tag = endpoint["tags"][0] if endpoint["tags"] else UNTAGGED
        groups.setdefault(tag, []).append({**endpoint, "index": index_of.get(id(endpoint), 0)})

    ordered = [t for t in order if t in groups] + [t for t in groups if t not in order and t != UNTAGGED]
    if UNTAGGED in groups:
        ordered.append(UNTAGGED)
    return [{"name": t, "description": descriptions.get(t, ""), "endpoints": groups[t]} for t in ordered]


def schema_label(schema: Any) -> str:
    """Short human-readable type for a (resolved) schema, e.g. ``Pet``, ``array<Pet>``, ``string (date-time)``."""
    if not isinstance(schema, dict):
        return "—"
    ref = schema.get("x-ref") or schema.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        return f"{name} (circular)" if schema.get("x-circular") else name
    for combinator in ("oneOf", "anyOf", "allOf"):
        if isinstance(schema.get(combinator), list):
            joiner = " & " if combinator == "allOf" else " | "
            return joiner.join(schema_label(s) for s in schema[combinator][:4])
    kind = schema.get("type")
    if isinstance(kind, list):  # OpenAPI 3.1 type arrays, e.g. ["string", "null"]
        kind = " | ".join(str(k) for k in kind)
    if kind == "array":
        return f"array<{schema_label(schema.get('items'))}>"
    label = str(kind) if kind else ("object" if "properties" in schema else "any")
    if isinstance(schema.get("format"), str):
        label += f" ({schema['format']})"
    if isinstance(schema.get("enum"), list):
        label += " enum"
    return label
