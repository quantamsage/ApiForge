"""test generation jobs and test case provenance

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-27 19:00:34.734433
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('test_generation_jobs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('project_id', sa.Integer(), nullable=False),
    sa.Column('specification_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('endpoints', sa.JSON(), nullable=False),
    sa.Column('categories', sa.JSON(), nullable=False),
    sa.Column('max_tests_per_endpoint', sa.Integer(), nullable=False),
    sa.Column('batches_total', sa.Integer(), nullable=False),
    sa.Column('batches_done', sa.Integer(), nullable=False),
    sa.Column('tests_created', sa.Integer(), nullable=False),
    sa.Column('tests_rejected', sa.Integer(), nullable=False),
    sa.Column('tests_duplicate', sa.Integer(), nullable=False),
    sa.Column('report', sa.JSON(), nullable=False),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('pending', 'running', 'completed', 'failed')", name=op.f('ck_test_generation_jobs_status_valid')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('fk_test_generation_jobs_project_id_projects'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['specification_id'], ['api_specifications.id'], name=op.f('fk_test_generation_jobs_specification_id_api_specifications'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_test_generation_jobs'))
    )
    with op.batch_alter_table('test_generation_jobs', schema=None) as batch_op:
        batch_op.create_index('ix_test_generation_jobs_project_created', ['project_id', 'created_at'], unique=False)

    with op.batch_alter_table('test_cases', schema=None) as batch_op:
        batch_op.add_column(sa.Column('signature', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('specification_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('generation_job_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_test_cases_generation_job_id'), ['generation_job_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_test_cases_specification_id'), ['specification_id'], unique=False)
        batch_op.create_unique_constraint('uq_test_cases_project_signature', ['project_id', 'signature'])
        batch_op.create_foreign_key(batch_op.f('fk_test_cases_specification_id_api_specifications'), 'api_specifications', ['specification_id'], ['id'], ondelete='SET NULL')
        batch_op.create_foreign_key(batch_op.f('fk_test_cases_generation_job_id_test_generation_jobs'), 'test_generation_jobs', ['generation_job_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    with op.batch_alter_table('test_cases', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_test_cases_generation_job_id_test_generation_jobs'), type_='foreignkey')
        batch_op.drop_constraint(batch_op.f('fk_test_cases_specification_id_api_specifications'), type_='foreignkey')
        batch_op.drop_constraint('uq_test_cases_project_signature', type_='unique')
        batch_op.drop_index(batch_op.f('ix_test_cases_specification_id'))
        batch_op.drop_index(batch_op.f('ix_test_cases_generation_job_id'))
        batch_op.drop_column('generation_job_id')
        batch_op.drop_column('specification_id')
        batch_op.drop_column('signature')

    with op.batch_alter_table('test_generation_jobs', schema=None) as batch_op:
        batch_op.drop_index('ix_test_generation_jobs_project_created')

    op.drop_table('test_generation_jobs')
