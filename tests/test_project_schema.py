import pytest
from pydantic import ValidationError

from app.schemas.project import ProjectForm, normalize_base_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.example.com", "https://api.example.com"),
        ("https://API.Example.com/v1/", "https://api.example.com/v1"),
        ("  http://example.com:8080/api  ", "http://example.com:8080/api"),
        ("HTTPS://example.com", "https://example.com"),
        ("http://[2001:db8::1]:8443/x", "http://[2001:db8::1]:8443/x"),
    ],
)
def test_normalize_base_url(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "required"),
        ("ftp://example.com", "http:// or https://"),
        ("javascript:alert(1)", "http:// or https://"),
        ("example.com", "http:// or https://"),
        ("https://", "host"),
        ("https://user:pass@example.com", "credentials"),
        ("https://example.com/?token=abc", "query string"),
        ("https://example.com/#frag", "fragment"),
        ("https://example.com:99999", "port"),
        ("https://exa mple.com", "whitespace"),
        ("https://example.com/" + "a" * 2100, "at most"),
    ],
)
def test_rejects_invalid_base_urls(raw: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        normalize_base_url(raw)


def _form(**overrides: str) -> ProjectForm:
    data = {"name": "Demo", "base_url": "https://api.example.com", **overrides}
    return ProjectForm(**data)


def test_name_is_stripped_and_required() -> None:
    assert _form(name="  Demo  ").name == "Demo"
    with pytest.raises(ValidationError):
        _form(name="   ")
    with pytest.raises(ValidationError):
        _form(name="x" * 101)


def test_auth_type_must_be_known() -> None:
    with pytest.raises(ValidationError):
        _form(auth_type="oauth-magic")


def test_api_key_settings() -> None:
    form = _form(auth_type="api_key", api_key_name="X-API-Key", api_key_location="query", api_key_value="k")
    assert form.auth_settings() == {"name": "X-API-Key", "location": "query"}
    assert form.secret_payload() == {"value": "k"}
    with pytest.raises(ValidationError, match="API key name"):
        _form(auth_type="api_key", api_key_name="Bad Header\r\nInjected: 1")


def test_basic_auth_requires_valid_username() -> None:
    with pytest.raises(ValidationError, match="Username is required"):
        _form(auth_type="basic", password="p")
    with pytest.raises(ValidationError, match="must not contain"):
        _form(auth_type="basic", username="a:b", password="p")
    assert _form(auth_type="basic", username="alice", password="p").auth_settings() == {"username": "alice"}


def test_secret_payload_only_for_selected_type() -> None:
    # A bearer token typed in while "none" is selected is ignored.
    assert _form(auth_type="none", bearer_token="t").secret_payload() is None
    assert _form(auth_type="bearer", bearer_token="").secret_payload() is None
    assert _form(auth_type="bearer", bearer_token="t").secret_payload() == {"value": "t"}


def test_secrets_are_masked_in_repr() -> None:
    form = _form(auth_type="bearer", bearer_token="super-secret-token")
    assert "super-secret-token" not in repr(form)
    assert "super-secret-token" not in str(form.model_dump())
