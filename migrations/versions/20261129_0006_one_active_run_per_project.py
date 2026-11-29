"""one active run per project

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29 14:00:00

A partial unique index guarantees at most one pending/running run per project,
closing the race where two concurrent "start run" requests both passed the
application-level check. Existing duplicates (which a Phase 5 database could
contain after such a race) are resolved first by failing all but the newest.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0006'
down_revision: str | None = '0005'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE test_runs
        SET status = 'failed',
            error_message = 'Stopped: another run of this project was active at the same time.',
            completed_at = CURRENT_TIMESTAMP
        WHERE status IN ('pending', 'running')
          AND id NOT IN (
            SELECT MAX(id) FROM test_runs WHERE status IN ('pending', 'running') GROUP BY project_id
          )
        """
    )
    with op.batch_alter_table('test_runs', schema=None) as batch_op:
        batch_op.create_index(
            'ux_test_runs_one_active_per_project',
            ['project_id'],
            unique=True,
            sqlite_where=sa.text("status IN ('pending', 'running')"),
        )


def downgrade() -> None:
    with op.batch_alter_table('test_runs', schema=None) as batch_op:
        batch_op.drop_index('ux_test_runs_one_active_per_project')
