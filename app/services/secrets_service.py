"""The only module allowed to read or write project credentials.

Credentials are stored as Fernet ciphertext in ``project_secrets``, separate from
ordinary project data. Plaintext only exists transiently in memory: when the user
submits it, and (from Phase 4) when the execution engine applies authentication.
"""

from typing import Any

from sqlalchemy.orm import Session

from app.core.security import SecretBox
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
