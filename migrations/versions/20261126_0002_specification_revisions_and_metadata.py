"""specification revisions and metadata

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-26 22:00:49.982079
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


NEW_COLUMNS = [
    ("revision", sa.Integer(), "1"),
    ("content_format", sa.String(length=10), "json"),
    ("content_sha256", sa.String(length=64), ""),
    ("title", sa.String(length=255), ""),
    ("api_version", sa.String(length=100), ""),
    ("endpoint_count", sa.Integer(), "0"),
]


def upgrade() -> None:
    # Temporary server defaults let existing rows satisfy NOT NULL.
    with op.batch_alter_table("api_specifications", schema=None) as batch_op:
        for name, type_, default in NEW_COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=False, server_default=default))

    # Number existing uploads 1, 2, 3... per project in upload order.
    op.execute(
        """
        UPDATE api_specifications SET revision = (
            SELECT COUNT(*) FROM api_specifications AS earlier
            WHERE earlier.project_id = api_specifications.project_id
              AND (earlier.created_at < api_specifications.created_at
                   OR (earlier.created_at = api_specifications.created_at AND earlier.id <= api_specifications.id))
        )
        """
    )

    with op.batch_alter_table("api_specifications", schema=None) as batch_op:
        for name, type_, _default in NEW_COLUMNS:
            batch_op.alter_column(name, existing_type=type_, existing_nullable=False, server_default=None)
        batch_op.create_unique_constraint("uq_api_specifications_project_revision", ["project_id", "revision"])


def downgrade() -> None:
    with op.batch_alter_table("api_specifications", schema=None) as batch_op:
        batch_op.drop_constraint("uq_api_specifications_project_revision", type_="unique")
        for name, _type, _default in reversed(NEW_COLUMNS):
            batch_op.drop_column(name)
