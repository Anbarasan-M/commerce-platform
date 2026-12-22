"""add payment recovery windows table for expiry closure reconciliation

Revision ID: m0b1c2d3e4f5
Revises: l9a0b1c2d3e4
Create Date: 2026-12-21 14:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "m0b1c2d3e4f5"
down_revision: Union[str, Sequence[str], None] = "l9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create additive payment_recovery_windows table without altering existing payments schema."""
    op.create_table(
        "payment_recovery_windows",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("payment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("order_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("closure_source", sa.String(length=30), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "closure_source IN ('order_expired', 'order_cancelled')",
            name="ck_payment_recovery_windows_closure_source_valid",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payments.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "payment_id",
            name="uq_payment_recovery_windows_payment_id",
        ),
    )
    op.create_index(
        "ix_payment_recovery_windows_source_closed_at",
        "payment_recovery_windows",
        ["closure_source", "closed_at"],
    )
    op.create_index(
        "ix_payment_recovery_windows_order_id",
        "payment_recovery_windows",
        ["order_id"],
    )


def downgrade() -> None:
    """Drop payment_recovery_windows only if empty so closure recovery metadata is not silently lost."""
    bind = op.get_bind()
    existing = bind.execute(
        sa.text("SELECT COUNT(*) FROM payment_recovery_windows")
    ).scalar_one()
    if existing > 0:
        raise RuntimeError(
            "Cannot downgrade m0b1c2d3e4f5 without discarding persisted "
            "records in payment_recovery_windows"
        )

    op.drop_index(
        "ix_payment_recovery_windows_order_id",
        table_name="payment_recovery_windows",
    )
    op.drop_index(
        "ix_payment_recovery_windows_source_closed_at",
        table_name="payment_recovery_windows",
    )
    op.drop_table("payment_recovery_windows")
