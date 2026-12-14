"""create worker job runs table

Revision ID: c4d9a1e2f301
Revises: b8b1a3056817
Create Date: 2026-12-14 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c4d9a1e2f301"
down_revision: Union[str, Sequence[str], None] = "b8b1a3056817"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "worker_job_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_name", sa.String(length=50), nullable=False),
        sa.Column("worker_id", sa.String(length=100), nullable=False),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_worker_job_runs_job_started",
        "worker_job_runs",
        ["job_name", "started_at"],
        unique=False,
    )
    op.create_index(
        "ix_worker_job_runs_job_status_started",
        "worker_job_runs",
        ["job_name", "status", "started_at"],
        unique=False,
    )
    op.create_index(
        "ix_worker_job_runs_status_lease",
        "worker_job_runs",
        ["status", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_worker_job_runs_status_lease", table_name="worker_job_runs")
    op.drop_index("ix_worker_job_runs_job_status_started", table_name="worker_job_runs")
    op.drop_index("ix_worker_job_runs_job_started", table_name="worker_job_runs")
    op.drop_table("worker_job_runs")
