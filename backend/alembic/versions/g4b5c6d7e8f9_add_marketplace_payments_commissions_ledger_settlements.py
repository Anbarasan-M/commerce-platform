"""add marketplace payments, commissions, ledger, and settlements

Revision ID: g4b5c6d7e8f9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-18 12:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "g4b5c6d7e8f9"
down_revision: Union[str, Sequence[str], None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add marketplace financial schema while preserving existing payment/refund history."""
    # 1. Payments: allow platform-wide marketplace payments (business_id/store_id nullable)
    op.alter_column(
        "payments",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "payments",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )

    # 2. Refunds: optional attribution to a specific SellerOrder
    op.add_column(
        "refunds",
        sa.Column(
            "seller_order_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_refunds_seller_order_id",
        "refunds",
        "seller_orders",
        ["seller_order_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_refunds_seller_order_id",
        "refunds",
        ["seller_order_id"],
        unique=False,
    )

    # 3. SellerOrders: financial breakdown columns
    op.add_column(
        "seller_orders",
        sa.Column(
            "commission_rate",
            sa.Numeric(precision=5, scale=4),
            server_default="0.0000",
            nullable=False,
        ),
    )
    op.add_column(
        "seller_orders",
        sa.Column(
            "commission_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.add_column(
        "seller_orders",
        sa.Column(
            "gateway_fee_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.add_column(
        "seller_orders",
        sa.Column(
            "net_seller_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_seller_order_commission_rate_range",
        "seller_orders",
        "commission_rate >= 0 AND commission_rate <= 1",
    )
    op.create_check_constraint(
        "ck_seller_order_commission_non_negative",
        "seller_orders",
        "commission_amount >= 0",
    )
    op.create_check_constraint(
        "ck_seller_order_gateway_fee_non_negative",
        "seller_orders",
        "gateway_fee_amount >= 0",
    )

    # 4. CommissionRules
    op.create_table(
        "commission_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rate", sa.Numeric(precision=5, scale=4), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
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
            "rate >= 0 AND rate <= 1", name="ck_commission_rule_rate_range"
        ),
        sa.ForeignKeyConstraint(
            ["business_id"], ["businesses.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_commission_rules_business_id",
        "commission_rules",
        ["business_id"],
        unique=False,
    )
    op.create_index(
        "ix_commission_rules_active_default",
        "commission_rules",
        ["is_active"],
        unique=True,
        postgresql_where=sa.text("business_id IS NULL AND is_active IS TRUE"),
    )
    op.create_index(
        "ix_commission_rules_active_business",
        "commission_rules",
        ["business_id"],
        unique=True,
        postgresql_where=sa.text("business_id IS NOT NULL AND is_active IS TRUE"),
    )

    # 5. SellerLedgerEntries (immutable append-only)
    op.create_table(
        "seller_ledger_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seller_order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("payment_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("refund_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("entry_type", sa.String(length=40), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column(
            "currency", sa.String(length=3), server_default="INR", nullable=False
        ),
        sa.Column("source_type", sa.String(length=50), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount != 0", name="ck_seller_ledger_amount_nonzero"),
        sa.CheckConstraint(
            "entry_type IN ('gross_earning', 'shipping_earning', "
            "'marketplace_commission', 'gateway_fee', 'refund_debit', "
            "'commission_reversal', 'seller_adjustment', 'settlement_payout')",
            name="ck_seller_ledger_entry_type_valid",
        ),
        sa.CheckConstraint(
            "(entry_type IN ('gross_earning', 'shipping_earning', 'commission_reversal') AND amount > 0) "
            "OR (entry_type IN ('marketplace_commission', 'gateway_fee', 'refund_debit', 'settlement_payout') AND amount < 0) "
            "OR (entry_type = 'seller_adjustment')",
            name="ck_seller_ledger_sign_convention",
        ),
        sa.ForeignKeyConstraint(
            ["business_id"], ["businesses.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["seller_order_id"], ["seller_orders.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"], ["payments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["refund_id"], ["refunds.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "business_id",
            "source_type",
            "source_id",
            "entry_type",
            name="uq_seller_ledger_idempotency",
        ),
    )
    op.create_index(
        "ix_seller_ledger_business_currency_created",
        "seller_ledger_entries",
        ["business_id", "currency", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_seller_ledger_seller_order_id",
        "seller_ledger_entries",
        ["seller_order_id"],
        unique=False,
    )
    op.create_index(
        "ix_seller_ledger_payment_id",
        "seller_ledger_entries",
        ["payment_id"],
        unique=False,
    )
    op.create_index(
        "ix_seller_ledger_refund_id",
        "seller_ledger_entries",
        ["refund_id"],
        unique=False,
    )

    # 6. SellerSettlements & SellerSettlementItems
    op.create_table(
        "seller_settlements",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("settlement_number", sa.String(length=50), nullable=False),
        sa.Column(
            "currency", sa.String(length=3), server_default="INR", nullable=False
        ),
        sa.Column(
            "gross_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "commission_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "refund_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "adjustment_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "gateway_fee_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "net_payout_amount",
            sa.Numeric(precision=12, scale=2),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=30),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("payout_method", sa.String(length=50), nullable=True),
        sa.Column("payout_reference", sa.String(length=150), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "approved_by_user_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "paid_by_user_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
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
            "net_payout_amount > 0",
            name="ck_seller_settlement_positive_payout",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'paid', 'failed')",
            name="ck_seller_settlement_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["business_id"], ["businesses.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["paid_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("settlement_number"),
    )
    op.create_index(
        "ix_seller_settlements_business_status_created",
        "seller_settlements",
        ["business_id", "status", "created_at"],
        unique=False,
    )

    op.create_table(
        "seller_settlement_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("settlement_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("ledger_entry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"], ["seller_settlements.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["ledger_entry_id"], ["seller_ledger_entries.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ledger_entry_id"),
    )
    op.create_index(
        "ix_seller_settlement_items_settlement_id",
        "seller_settlement_items",
        ["settlement_id"],
        unique=False,
    )


def downgrade() -> None:
    """
    Revert marketplace financial tables and payment/refund/seller_order changes.

    LIMITATION: Restoring NOT NULL on payments.business_id and payments.store_id
    will fail if platform-wide marketplace payments (with NULL business_id/store_id)
    already exist in the database.
    """
    op.drop_index(
        "ix_seller_settlement_items_settlement_id",
        table_name="seller_settlement_items",
    )
    op.drop_table("seller_settlement_items")

    op.drop_index(
        "ix_seller_settlements_business_status_created",
        table_name="seller_settlements",
    )
    op.drop_table("seller_settlements")

    op.drop_index(
        "ix_seller_ledger_refund_id", table_name="seller_ledger_entries"
    )
    op.drop_index(
        "ix_seller_ledger_payment_id", table_name="seller_ledger_entries"
    )
    op.drop_index(
        "ix_seller_ledger_seller_order_id", table_name="seller_ledger_entries"
    )
    op.drop_index(
        "ix_seller_ledger_business_currency_created",
        table_name="seller_ledger_entries",
    )
    op.drop_table("seller_ledger_entries")

    op.drop_index(
        "ix_commission_rules_active_business", table_name="commission_rules"
    )
    op.drop_index(
        "ix_commission_rules_active_default", table_name="commission_rules"
    )
    op.drop_index("ix_commission_rules_business_id", table_name="commission_rules")
    op.drop_table("commission_rules")

    op.drop_constraint(
        "ck_seller_order_gateway_fee_non_negative",
        "seller_orders",
        type_="check",
    )
    op.drop_constraint(
        "ck_seller_order_commission_non_negative",
        "seller_orders",
        type_="check",
    )
    op.drop_constraint(
        "ck_seller_order_commission_rate_range",
        "seller_orders",
        type_="check",
    )
    op.drop_column("seller_orders", "net_seller_amount")
    op.drop_column("seller_orders", "gateway_fee_amount")
    op.drop_column("seller_orders", "commission_amount")
    op.drop_column("seller_orders", "commission_rate")

    op.drop_index("ix_refunds_seller_order_id", table_name="refunds")
    op.drop_constraint("fk_refunds_seller_order_id", "refunds", type_="foreignkey")
    op.drop_column("refunds", "seller_order_id")

    op.alter_column(
        "payments",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.alter_column(
        "payments",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
