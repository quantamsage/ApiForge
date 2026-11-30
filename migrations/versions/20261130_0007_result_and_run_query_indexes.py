"""result and run query indexes

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-30 09:00:00

Indexes for the dashboard (per-status totals, recent runs across projects) and
for filtering a run's results by status.
"""

from collections.abc import Sequence

from alembic import op


revision: str = '0007'
down_revision: str | None = '0006'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('test_results', schema=None) as batch_op:
        batch_op.create_index('ix_test_results_status', ['status'], unique=False)
        batch_op.create_index('ix_test_results_run_status', ['test_run_id', 'status'], unique=False)
    with op.batch_alter_table('test_runs', schema=None) as batch_op:
        batch_op.create_index('ix_test_runs_started', ['started_at'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('test_runs', schema=None) as batch_op:
        batch_op.drop_index('ix_test_runs_started')
    with op.batch_alter_table('test_results', schema=None) as batch_op:
        batch_op.drop_index('ix_test_results_run_status')
        batch_op.drop_index('ix_test_results_status')
