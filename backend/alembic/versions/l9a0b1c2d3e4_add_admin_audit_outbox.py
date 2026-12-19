"""add admin audit outbox table

Revision ID: l9a0b1c2d3e4
Revises: k8f9a0b1c2d3
Create Date: 2026-12-18 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "l9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "k8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create durable admin_audit_outbox table for crash-safe admin audit delivery."""
    op.create_table(
        "admin_audit_outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=180), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("conflict_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("refund_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "provider",
            sa.String(length=50),
            server_default="razorpay",
            nullable=False,
        ),
        sa.Column("action_type", sa.String(length=30), nullable=False),
        sa.Column("previous_status", sa.String(length=30), nullable=True),
        sa.Column("resulting_status", sa.String(length=30), nullable=True),
        sa.Column("outcome", sa.String(length=50), nullable=False),
        sa.Column("error_classification", sa.String(length=100), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_admin_audit_outbox_attempt_count_non_negative",
        ),
        sa.CheckConstraint(
            "action_type IN ('admin_recover', 'admin_refund', 'admin_refund_sync')",
            name="ck_admin_audit_outbox_action_type_valid",
        ),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["conflict_id"],
            ["payment_capture_conflicts.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["refund_id"],
            ["refunds.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_admin_audit_outbox_idempotency_key",
        ),
    )
    op.create_index(
        "ix_admin_audit_outbox_pending",
        "admin_audit_outbox",
        ["delivered_at", "occurred_at", "id"],
    )
    op.create_index(
        "ix_admin_audit_outbox_conflict_created",
        "admin_audit_outbox",
        ["conflict_id", "created_at"],
    )


def downgrade() -> None:
    """Drop admin_audit_outbox only if empty so durable audit history is not silently lost."""
    bind = op.get_bind()
    populated = bind.execute(
        sa.text("SELECT COUNT(*) FROM admin_audit_outbox")
    ).scalar_one()
    if populated > 0:
        raise RuntimeError(
            "Cannot downgrade l9a0b1c2d3e4 while admin_audit_outbox contains records"
        )

    op.drop_index(
        "ix_admin_audit_outbox_conflict_created",
        table_name="admin_audit_outbox",
    )
    op.drop_index(
        "ix_admin_audit_outbox_pending",
        table_name="admin_audit_outbox",
    )
    op.drop_table("admin_audit_outbox")
