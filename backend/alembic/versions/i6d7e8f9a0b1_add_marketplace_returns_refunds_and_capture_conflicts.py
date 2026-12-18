"""add marketplace returns, refund attribution, and payment capture conflicts

Revision ID: i6d7e8f9a0b1
Revises: h5c6d7e8f9a0
Create Date: 2026-12-18 13:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "i6d7e8f9a0b1"
down_revision: Union[str, Sequence[str], None] = "h5c6d7e8f9a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Extend seller_orders, returns, and refunds; add payment_capture_conflicts."""
    # 1. SellerOrder refund_status tracking (independent of fulfilment/payment status)
    op.add_column(
        "seller_orders",
        sa.Column(
            "refund_status",
            sa.String(length=30),
            server_default="none",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_seller_order_refund_status_valid",
        "seller_orders",
        "refund_status IN ('none', 'partially_refunded', 'refunded')",
    )

    # 2. Returns audit attribution & seller_order index
    op.add_column(
        "returns",
        sa.Column(
            "requested_by_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_returns_requested_by_user_id",
        "returns",
        "users",
        ["requested_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_returns_seller_order_id",
        "returns",
        ["seller_order_id"],
        unique=False,
    )

    # 3. Refunds attribution, commissionable tracking & orphaned-capture separation
    op.add_column(
        "refunds",
        sa.Column(
            "refund_type",
            sa.String(length=30),
            server_default="standard",
            nullable=False,
        ),
    )
    op.add_column(
        "refunds",
        sa.Column(
            "commissionable_refund_amount",
            sa.Numeric(precision=12, scale=2),
            nullable=True,
        ),
    )
    op.add_column(
        "refunds",
        sa.Column(
            "provider_payment_id",
            sa.String(length=120),
            nullable=True,
        ),
    )
    op.add_column(
        "refunds",
        sa.Column(
            "is_orphaned_capture_refund",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE refunds SET refund_type = 'return' WHERE return_id IS NOT NULL"
    )
    op.create_check_constraint(
        "ck_refunds_refund_type_valid",
        "refunds",
        "refund_type IN ('standard', 'return', 'cancellation', 'orphaned_capture')",
    )
    op.create_check_constraint(
        "ck_refunds_commissionable_amount_bounds",
        "refunds",
        "commissionable_refund_amount IS NULL OR "
        "(commissionable_refund_amount >= 0 AND commissionable_refund_amount <= amount)",
    )
    op.create_check_constraint(
        "ck_refunds_orphaned_capture_invariant",
        "refunds",
        "(NOT is_orphaned_capture_refund AND refund_type != 'orphaned_capture') "
        "OR (is_orphaned_capture_refund AND refund_type = 'orphaned_capture' AND seller_order_id IS NULL)",
    )
    op.create_index(
        "ix_refunds_provider_payment_id",
        "refunds",
        ["provider_payment_id"],
        unique=False,
    )
    op.create_index(
        "ix_refunds_orphaned_capture",
        "refunds",
        ["payment_id", "is_orphaned_capture_refund"],
        unique=False,
    )

    # 4. PaymentCaptureConflict audit & recovery queue
    op.create_table(
        "payment_capture_conflicts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "provider",
            sa.String(length=50),
            server_default="razorpay",
            nullable=False,
        ),
        sa.Column("provider_order_id", sa.String(length=120), nullable=True),
        sa.Column("gateway_payment_id", sa.String(length=120), nullable=False),
        sa.Column(
            "captured_amount", sa.Numeric(precision=12, scale=2), nullable=False
        ),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default="INR",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=30),
            server_default="open",
            nullable=False,
        ),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column(
            "resolved_by_user_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column(
            "recovery_refund_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "captured_amount > 0",
            name="ck_capture_conflict_amount_positive",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'recovered', 'refunded')",
            name="ck_capture_conflict_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"], ["payments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["order_id"], ["orders.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["recovery_refund_id"], ["refunds.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "payment_id",
            "gateway_payment_id",
            name="uq_capture_conflict_payment_gateway_pid",
        ),
    )
    op.create_index(
        "ix_capture_conflicts_status_created",
        "payment_capture_conflicts",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_capture_conflicts_order_id",
        "payment_capture_conflicts",
        ["order_id"],
        unique=False,
    )
    op.create_index(
        "ix_capture_conflicts_recovery_refund_id",
        "payment_capture_conflicts",
        ["recovery_refund_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert Migration 5 additive schema changes."""
    op.drop_index(
        "ix_capture_conflicts_recovery_refund_id",
        table_name="payment_capture_conflicts",
    )
    op.drop_index(
        "ix_capture_conflicts_order_id",
        table_name="payment_capture_conflicts",
    )
    op.drop_index(
        "ix_capture_conflicts_status_created",
        table_name="payment_capture_conflicts",
    )
    op.drop_table("payment_capture_conflicts")

    op.drop_index("ix_refunds_orphaned_capture", table_name="refunds")
    op.drop_index("ix_refunds_provider_payment_id", table_name="refunds")
    op.drop_constraint(
        "ck_refunds_orphaned_capture_invariant", "refunds", type_="check"
    )
    op.drop_constraint(
        "ck_refunds_commissionable_amount_bounds", "refunds", type_="check"
    )
    op.drop_constraint("ck_refunds_refund_type_valid", "refunds", type_="check")
    op.drop_column("refunds", "is_orphaned_capture_refund")
    op.drop_column("refunds", "provider_payment_id")
    op.drop_column("refunds", "commissionable_refund_amount")
    op.drop_column("refunds", "refund_type")

    op.drop_index("ix_returns_seller_order_id", table_name="returns")
    op.drop_constraint(
        "fk_returns_requested_by_user_id", "returns", type_="foreignkey"
    )
    op.drop_column("returns", "requested_by_user_id")

    op.drop_constraint(
        "ck_seller_order_refund_status_valid", "seller_orders", type_="check"
    )
    op.drop_column("seller_orders", "refund_status")
