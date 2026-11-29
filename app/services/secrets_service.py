"""The only module allowed to read or write project credentials.

Credentials are stored as Fernet ciphertext in ``project_secrets``, separate from
ordinary project data. Plaintext only exists transiently in memory: when the user
submits it, and (from Phase 4) when the execution engine applies authentication.
"""

import base64
from typing import Any

from sqlalchemy.orm import Session

from app.core.security import EncryptionNotConfiguredError, SecretBox, SecretDecryptionError
from app.models import Project, ProjectSecret


def store_credentials(db: Session, box: SecretBox, project: Project, payload: dict[str, Any]) -> None:
    """Encrypt and attach credentials to the project (caller commits)."""
    ciphertext = box.encrypt(payload)
    if project.secret is None:
        project.secret = ProjectSecret(ciphertext=ciphertext)
    else:
        project.secret.ciphertext = ciphertext
    db.add(project)


def clear_credentials(db: Session, project: Project) -> None:
    """Remove stored credentials (caller commits)."""
    if project.secret is not None:
        db.delete(project.secret)
        project.secret = None


def has_credentials(project: Project) -> bool:
    return project.secret is not None


def load_credentials(box: SecretBox, project: Project) -> dict[str, Any] | None:
    """Decrypt credentials for use by the execution engine. Never log or render the result."""
    if project.secret is None:
        return None
    return box.decrypt(project.secret.ciphertext)


def values_to_redact(project: Project, encryption_key: str) -> list[str]:
    """Plaintext credential values (and derived forms) to *remove* from displayed or AI-bound text.

    Used only as a scrub list: callers replace these values with a placeholder
    and must never render, log or send the list itself. Returns an empty list
    when nothing is stored or the key cannot decrypt it.
    """
    if project.secret is None:
        return []
    try:
        payload = load_credentials(SecretBox(encryption_key), project)
    except (EncryptionNotConfiguredError, SecretDecryptionError):
        return []
    value = (payload or {}).get("value")
    if not isinstance(value, str) or not value:
        return []
    values = [value]
    if project.auth_type == "basic":
        username = (project.auth_settings or {}).get("username", "")
        values.append(base64.b64encode(f"{username}:{value}".encode()).decode("ascii"))
    return values
