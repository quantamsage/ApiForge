import json
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.models import APISpecification, Project
from app.services.specification_service import (
    SpecificationImportError,
    get_active_specification,
    get_specification,
    import_specification,
    list_specifications,
)

SAMPLE = (Path(__file__).resolve().parent.parent / "samples" / "petstore.yaml").read_bytes()
LIMIT = 1024 * 1024


def _project(db: Session, name: str = "Pets") -> Project:
    project = Project(name=name, base_url="https://api.example.com")
    db.add(project)
    db.commit()
    return project


def _doc(title: str = "Demo") -> bytes:
    return json.dumps(
        {
            "openapi": "3.1.0",
            "info": {"title": title, "version": "2.0"},
            "paths": {"/a": {"get": {"responses": {"200": {"description": "ok"}}}}},
        }
    ).encode()


def test_import_stores_raw_parsed_and_metadata(db: Session) -> None:
    project = _project(db)
    spec = import_specification(db, project, "petstore.yaml", SAMPLE, LIMIT)
    assert spec.revision == 1
    assert spec.version == "3.0.3"
    assert spec.content_format == "yaml"
    assert spec.title == "Sample Pet Store" and spec.api_version == "1.0.0"
    assert spec.endpoint_count == 6
    assert spec.raw_content == SAMPLE.decode()
    assert len(spec.content_sha256) == 64
    assert spec.parsed_content["stats"]["endpoints"] == 6

    db.expire_all()
    stored = db.get(APISpecification, spec.id)
    assert stored.parsed_content["endpoints"][0]["path"] == "/pets"


def test_reupload_creates_new_active_revision(db: Session) -> None:
    project = _project(db)
    first = import_specification(db, project, "petstore.yaml", SAMPLE, LIMIT)
    second = import_specification(db, project, "v2.json", _doc("Pets v2"), LIMIT)
    assert second.revision == 2
    assert get_active_specification(db, project.id).id == second.id
    assert [s.revision for s in list_specifications(db, project.id)] == [2, 1]
    assert get_specification(db, project.id, first.id) is not None


def test_identical_reupload_rejected(db: Session) -> None:
    project = _project(db)
    import_specification(db, project, "petstore.yaml", SAMPLE, LIMIT)
    with pytest.raises(SpecificationImportError, match="identical to the active specification"):
        import_specification(db, project, "copy.yaml", SAMPLE, LIMIT)
    # Re-uploading an older version after a newer one is allowed (it becomes active again).
    import_specification(db, project, "v2.json", _doc(), LIMIT)
    assert import_specification(db, project, "petstore.yaml", SAMPLE, LIMIT).revision == 3


def test_revisions_are_per_project(db: Session) -> None:
    a, b = _project(db, "A"), _project(db, "B")
    import_specification(db, a, "a.json", _doc("A1"), LIMIT)
    import_specification(db, a, "a.json", _doc("A2"), LIMIT)
    assert import_specification(db, b, "b.json", _doc("B1"), LIMIT).revision == 1


def test_specification_lookup_is_scoped_to_project(db: Session) -> None:
    a, b = _project(db, "A"), _project(db, "B")
    spec = import_specification(db, a, "a.json", _doc(), LIMIT)
    assert get_specification(db, b.id, spec.id) is None


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("", b"{}", "Choose a file"),
        ("spec.txt", b"{}", ".json, .yaml or .yml"),
        ("spec.exe", b"MZ", ".json, .yaml or .yml"),
        ("spec.json", b"{bad", "Invalid JSON"),
        ("spec.json", b'{"swagger": "2.0"}', "OpenAPI 2.0"),
    ],
)
def test_import_rejections(db: Session, filename: str, content: bytes, message: str) -> None:
    project = _project(db)
    with pytest.raises(SpecificationImportError, match=message):
        import_specification(db, project, filename, content, LIMIT)
    assert list_specifications(db, project.id) == []


def test_size_limit(db: Session) -> None:
    project = _project(db)
    with pytest.raises(SpecificationImportError, match="larger than the 1 MB limit"):
        import_specification(db, project, "big.json", b" " * (LIMIT + 1), LIMIT)


def test_validation_errors_listed(db: Session) -> None:
    project = _project(db)
    doc = {"openapi": "3.0.3", "info": {"version": "1"}, "paths": {"/x/{id}": {"get": {}}}}
    with pytest.raises(SpecificationImportError) as exc:
        import_specification(db, project, "bad.json", json.dumps(doc).encode(), LIMIT)
    assert any("info.title" in e for e in exc.value.errors)


def test_path_in_filename_is_stripped(db: Session) -> None:
    project = _project(db)
    spec = import_specification(db, project, "C:\\Users\\me\\specs\\api.json", _doc(), LIMIT)
    assert spec.original_filename == "api.json"
