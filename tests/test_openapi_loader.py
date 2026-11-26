import json

import pytest

from app.services.openapi_loader import MAX_DEPTH, SpecLoadError, detect_format, load_document


def test_load_json_and_yaml() -> None:
    doc, fmt, _ = load_document("api.json", json.dumps({"openapi": "3.0.3"}).encode())
    assert fmt == "json" and doc == {"openapi": "3.0.3"}
    doc, fmt, _ = load_document("api.yaml", b"openapi: 3.1.0\ninfo:\n  title: X\n")
    assert fmt == "yaml" and doc["info"]["title"] == "X"


def test_format_detected_from_content_without_extension() -> None:
    assert detect_format("spec", '  {"a": 1}') == "json"
    assert detect_format("spec", "a: 1") == "yaml"
    assert detect_format("SPEC.YML", "{}") == "yaml"


def test_yaml_values_made_json_safe() -> None:
    doc, _, _ = load_document("a.yaml", b"responses:\n  200:\n    description: ok\nwhen: 2024-01-31\nyes: true\n")
    assert "200" in doc["responses"]  # integer key became string
    assert doc["when"] == "2024-01-31"  # date became ISO string
    assert "true" in doc  # YAML 1.1 boolean key became string
    json.dumps(doc)


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("a.json", b"", "empty"),
        ("a.json", b"   \n", "empty"),
        ("a.json", b'{"openapi": ', "Invalid JSON"),
        ("a.yaml", b"openapi: [unclosed", "Invalid YAML"),
        ("a.yaml", b"- just\n- a list\n", "object at the top level"),
        ("a.json", b"\xff\xfe\x00bad", "UTF-8"),
    ],
)
def test_invalid_documents(filename: str, content: bytes, message: str) -> None:
    with pytest.raises(SpecLoadError, match=message):
        load_document(filename, content)


def test_yaml_aliases_rejected_to_prevent_expansion_bombs() -> None:
    bomb = b"""
a: &a ["lol","lol","lol","lol","lol","lol","lol","lol","lol"]
b: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]
c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]
d: [*c,*c,*c,*c,*c,*c,*c,*c,*c]
"""
    with pytest.raises(SpecLoadError, match="aliases"):
        load_document("bomb.yaml", bomb)


def test_python_specific_yaml_tags_rejected() -> None:
    with pytest.raises(SpecLoadError, match="Invalid YAML"):
        load_document("evil.yaml", b"x: !!python/object/apply:os.system ['echo hi']\n")


def test_excessive_nesting_rejected() -> None:
    deep = "[" * (MAX_DEPTH + 5) + "]" * (MAX_DEPTH + 5)
    with pytest.raises(SpecLoadError, match="nested"):
        load_document("deep.json", ('{"a": ' + deep + "}").encode())


def test_extremely_deep_json_does_not_crash() -> None:
    deep = "[" * 100_000 + "]" * 100_000
    with pytest.raises(SpecLoadError):
        load_document("deep.json", deep.encode())


def test_too_many_values_rejected() -> None:
    big = json.dumps({"x": list(range(250_000))}).encode()
    with pytest.raises(SpecLoadError, match="too large"):
        load_document("big.json", big)
