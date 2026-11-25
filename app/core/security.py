"""Encryption of stored credentials and CSRF token helpers."""

import hmac
import json
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class EncryptionNotConfiguredError(RuntimeError):
    """ENCRYPTION_KEY is missing or invalid, so credentials cannot be stored or read."""


class SecretDecryptionError(RuntimeError):
    """Stored ciphertext could not be decrypted (wrong key or corrupted data)."""


class SecretBox:
    """Encrypts/decrypts small JSON payloads with Fernet (AES-128-CBC + HMAC-SHA256)."""

    def __init__(self, key: str) -> None:
        if not key:
            raise EncryptionNotConfiguredError(
                "ENCRYPTION_KEY is not set. Generate one with: "
                'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            )
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise EncryptionNotConfiguredError("ENCRYPTION_KEY is not a valid Fernet key.") from exc

    def encrypt(self, payload: dict[str, Any]) -> bytes:
        return self._fernet.encrypt(json.dumps(payload).encode("utf-8"))

    def decrypt(self, token: bytes) -> dict[str, Any]:
        try:
            return json.loads(self._fernet.decrypt(token).decode("utf-8"))
        except InvalidToken as exc:
            raise SecretDecryptionError("Stored credentials could not be decrypted.") from exc


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_tokens_match(expected: str | None, provided: str | None) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected, provided)
