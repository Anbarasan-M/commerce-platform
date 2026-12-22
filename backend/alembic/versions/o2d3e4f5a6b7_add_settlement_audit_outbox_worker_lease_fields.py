"""add worker lease and retry fields to settlement_audit_outbox

Revision ID: o2d3e4f5a6b7
Revises: n1c2d3e4f5a6
Create Date: 2026-12-22 09:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "o2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "n1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """
    Add delivery status, exponential backoff retry timestamp, and lease columns
    to settlement_audit_outbox so multi-worker SKIP LOCKED processing and stale-lease
    crash recovery operate safely without altering AdminAuditOutbox or ledger tables.
    """
    op.add_column(
        "settlement_audit_outbox",
        sa.Column(
            "status",
            sa.String(length=30),
            server_default="pending",
            nullable=False,
        ),
    )
    op.add_column(
        "settlement_audit_outbox",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "settlement_audit_outbox",
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "settlement_audit_outbox",
        sa.Column("lease_token", sa.String(length=120), nullable=True),
    )

    op.get_bind().execute(
        sa.text(
            "UPDATE settlement_audit_outbox SET status = 'delivered' WHERE delivered_at IS NOT NULL"
        )
    )

    op.create_check_constraint(
        "ck_settlement_audit_outbox_status_valid",
        "settlement_audit_outbox",
        "status IN ('pending', 'processing', 'delivered', 'failed')",
    )
    op.create_index(
        "ix_settlement_audit_outbox_worker_due",
        "settlement_audit_outbox",
        ["status", "next_retry_at", "locked_until", "occurred_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert worker lease/retry fields only if no worker lease or failed delivery state exists."""
    bind = op.get_bind()
    active_or_failed = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM settlement_audit_outbox
            WHERE status IN ('processing', 'failed')
               OR next_retry_at IS NOT NULL
               OR locked_until IS NOT NULL
               OR lease_token IS NOT NULL
            """
        )
    ).scalar_one()
    if active_or_failed > 0:
        raise RuntimeError(
            "Cannot downgrade o2d3e4f5a6b7 while settlement_audit_outbox contains active leases, retries, or terminal failures"
        )

    op.drop_index(
        "ix_settlement_audit_outbox_worker_due",
        table_name="settlement_audit_outbox",
    )
    op.drop_constraint(
        "ck_settlement_audit_outbox_status_valid",
        "settlement_audit_outbox",
        type_="check",
    )
    op.drop_column("settlement_audit_outbox", "lease_token")
    op.drop_column("settlement_audit_outbox", "locked_until")
    op.drop_column("settlement_audit_outbox", "next_retry_at")
    op.drop_column("settlement_audit_outbox", "status")
