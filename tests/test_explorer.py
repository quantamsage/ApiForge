import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.explorer import UNTAGGED, filter_endpoints, group_endpoints, schema_label
from app.services.openapi_parser import parse_specification
from tests.conftest import create_project, project_id_from
from tests.test_specification_pages import spec_id_from, upload

SAMPLE = (Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml").read_bytes()
MODEL = parse_specification("petstore.yaml", SAMPLE).model


# ------------------------------------------------------------------ helpers


def test_group_endpoints_by_first_tag_in_declared_order() -> None:
    groups = group_endpoints(MODEL)
    assert [g["name"] for g in groups] == ["pets", "store", UNTAGGED]
    assert groups[0]["description"] == "Manage pets"
    assert [e["path"] for e in groups[2]["endpoints"]] == ["/health"]
    assert groups[2]["endpoints"][0]["index"] == 5  # index in the full list, for stable anchors


def test_filter_endpoints() -> None:
    endpoints = MODEL["endpoints"]
    assert {e["path"] for e in filter_endpoints(endpoints, "PET")} == {"/pets", "/pets/{petId}"}
    assert [e["operation_id"] for e in filter_endpoints(endpoints, "", "delete")] == ["deletePet"]
    assert [e["path"] for e in filter_endpoints(endpoints, "store")] == ["/store/orders"]  # tag/path match
    assert filter_endpoints(endpoints, "nothing-matches") == []
    filtered = filter_endpoints(endpoints, "health")
    assert group_endpoints(MODEL, filtered)[0]["endpoints"][0]["index"] == 5


@pytest.mark.parametrize(
    ("schema", "label"),
    [
        (None, "—"),
        ({"type": "string", "format": "date-time"}, "string (date-time)"),
        ({"type": "array", "items": {"type": "object", "x-ref": "#/components/schemas/Pet"}}, "array<Pet>"),
        ({"$ref": "#/components/schemas/Node", "x-circular": True}, "Node (circular)"),
        ({"oneOf": [{"type": "string"}, {"type": "integer"}]}, "string | integer"),
        ({"type": ["string", "null"]}, "string | null"),
        ({"type": "string", "enum": ["a", "b"]}, "string enum"),
        ({"properties": {"a": {}}}, "object"),
        ({}, "any"),
    ],
)
def test_schema_label(schema, label: str) -> None:
    assert schema_label(schema) == label


# ------------------------------------------------------------------ page


def _project_with_spec(client: TestClient) -> tuple[int, int]:
    project_id = project_id_from(create_project(client))
    return project_id, spec_id_from(upload(client, project_id, "petstore.yaml", SAMPLE))


def test_explorer_empty_state(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    page = client.get(f"/projects/{project_id}/endpoints")
    assert page.status_code == 200
    assert "Upload an OpenAPI specification to explore" in page.text


def test_explorer_shows_endpoint_details(client: TestClient) -> None:
    project_id, _ = _project_with_spec(client)
    html = client.get(f"/projects/{project_id}/endpoints").text

    assert "6 of 6 endpoints" in html
    for anchor in ("ep-0", "ep-1", "ep-2", "ep-3", "ep-4", "ep-5"):
        assert f'id="{anchor}"' in html
    assert "Manage pets" in html  # tag group description
    # Parameters: merged path parameter, ref'd query parameter, enum values.
    assert "Identifier of the pet to delete" in html
    assert "Maximum number of results" in html
    assert "available, pending, sold" in html
    # Request body + example and response schemas.
    assert "application/json" in html
    assert "&#34;name&#34;: &#34;Rex&#34;" in html  # request example, escaped in <pre>
    assert "array&lt;Pet&gt;" in html
    assert "<strong>Pet</strong>" in html  # $ref labelled by its component name
    # Security per endpoint.
    assert "Set on this operation." in html and "Inherited from the document" in html
    assert "No authentication" in html  # /health has security: []
    assert "API key in header" in html and "HTTP bearer JWT" in html


def test_explorer_filters(client: TestClient) -> None:
    project_id, _ = _project_with_spec(client)
    html = client.get(f"/projects/{project_id}/endpoints?q=orders").text
    assert "1 of 6 endpoints" in html and "/store/orders" in html and 'id="ep-0"' not in html

    html = client.get(f"/projects/{project_id}/endpoints?method=delete").text
    assert "1 of 6 endpoints" in html and 'id="ep-3"' in html

    html = client.get(f"/projects/{project_id}/endpoints?q=zzz").text
    assert "No endpoints match your filter" in html


def test_explorer_older_revision(client: TestClient) -> None:
    project_id, first_id = _project_with_spec(client)
    doc = {
        "openapi": "3.1.0",
        "info": {"title": "Replacement", "version": "2"},
        "paths": {"/only": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    upload(client, project_id, "v2.json", json.dumps(doc).encode())

    active = client.get(f"/projects/{project_id}/endpoints").text
    assert "/only" in active and "/store/orders" not in active

    old = client.get(f"/projects/{project_id}/endpoints?spec={first_id}").text
    assert "/store/orders" in old and "superseded" in old
    assert f'name="spec" value="{first_id}"' in old  # filter form keeps the revision


def test_explorer_scoped_to_project(client: TestClient) -> None:
    project_id, spec_id = _project_with_spec(client)
    other = project_id_from(create_project(client, name="Other"))
    assert client.get(f"/projects/{other}/endpoints?spec={spec_id}").status_code == 404
    assert client.get("/projects/999/endpoints").status_code == 404
    assert client.get(f"/projects/{project_id}/endpoints?spec=abc").status_code == 400


def test_explorer_escapes_spec_content(client: TestClient) -> None:
    project_id = project_id_from(create_project(client))
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {
            "/x": {
                "get": {
                    "description": "<script>alert(1)</script>",
                    "parameters": [{"name": "<img onerror=alert(1)>", "in": "query", "description": "<b>x</b>"}],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": {"type": "string", "example": "</pre><script>x</script>"}}},
                        }
                    },
                }
            }
        },
    }
    upload(client, project_id, "xss.json", json.dumps(doc).encode())
    html = client.get(f"/projects/{project_id}/endpoints").text
    assert "<script>alert(1)</script>" not in html
    assert "<img onerror" not in html and "<b>x</b>" not in html
    assert "</pre><script>" not in html
