"""add shipping_rules, tax_rules, product tax_class, order/seller_order/item snapshots, and refund tax_refund_amount

Revision ID: v9e0f1a2b3c4
Revises: u8d9e0f1a2b3
Create Date: 2026-12-23 09:10:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "v9e0f1a2b3c4"
down_revision: Union[str, Sequence[str], None] = "u8d9e0f1a2b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add R6-4 shipping/tax rule tables and additive snapshot columns."""
    op.create_table(
        "shipping_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "business_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("businesses.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("country_code", sa.String(length=2), nullable=True),
        sa.Column("region", sa.String(length=100), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("flat_rate", sa.Numeric(12, 2), nullable=False),
        sa.Column("free_shipping_threshold", sa.Numeric(12, 2), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("flat_rate >= 0", name="ck_shipping_rules_flat_rate_non_negative"),
        sa.CheckConstraint(
            "free_shipping_threshold IS NULL OR free_shipping_threshold >= 0",
            name="ck_shipping_rules_threshold_non_negative",
        ),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="ck_shipping_rules_currency_iso",
        ),
        sa.CheckConstraint(
            "country_code IS NULL OR (length(country_code) = 2 AND country_code = upper(country_code))",
            name="ck_shipping_rules_country_code_iso",
        ),
        sa.CheckConstraint(
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
            name="ck_shipping_rules_effective_range",
        ),
    )
    op.create_index(
        "ix_shipping_rules_lookup",
        "shipping_rules",
        ["business_id", "currency", "country_code", "region", "is_active"],
        unique=False,
    )

    op.create_table(
        "tax_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("country_code", sa.String(length=2), nullable=True),
        sa.Column("region", sa.String(length=100), nullable=True),
        sa.Column(
            "tax_class",
            sa.String(length=50),
            nullable=False,
            server_default="standard",
        ),
        sa.Column("tax_name", sa.String(length=50), nullable=False),
        sa.Column("rate", sa.Numeric(6, 4), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("rate >= 0 AND rate <= 1", name="ck_tax_rules_rate_range"),
        sa.CheckConstraint(
            "length(trim(tax_class)) > 0",
            name="ck_tax_rules_tax_class_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(tax_name)) > 0",
            name="ck_tax_rules_tax_name_non_empty",
        ),
        sa.CheckConstraint(
            "country_code IS NULL OR (length(country_code) = 2 AND country_code = upper(country_code))",
            name="ck_tax_rules_country_code_iso",
        ),
        sa.CheckConstraint(
            "currency IS NULL OR (length(currency) = 3 AND currency = upper(currency))",
            name="ck_tax_rules_currency_iso",
        ),
        sa.CheckConstraint(
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
            name="ck_tax_rules_effective_range",
        ),
    )
    op.create_index(
        "ix_tax_rules_lookup",
        "tax_rules",
        ["tax_class", "country_code", "region", "currency", "is_active"],
        unique=False,
    )

    op.add_column(
        "products",
        sa.Column(
            "tax_class",
            sa.String(length=50),
            nullable=False,
            server_default="standard",
        ),
    )

    op.add_column(
        "orders",
        sa.Column(
            "tax_amount",
            sa.Numeric(12, 2),
            nullable=False,
            server_default="0.00",
        ),
    )
    op.add_column("orders", sa.Column("tax_snapshot", sa.JSON(), nullable=True))
    op.create_check_constraint(
        "ck_order_tax_amount_non_negative",
        "orders",
        "tax_amount >= 0",
    )

    op.add_column(
        "seller_orders",
        sa.Column(
            "tax_amount",
            sa.Numeric(12, 2),
            nullable=False,
            server_default="0.00",
        ),
    )
    op.add_column("seller_orders", sa.Column("tax_snapshot", sa.JSON(), nullable=True))
    op.add_column(
        "seller_orders",
        sa.Column("shipping_rule_snapshot", sa.JSON(), nullable=True),
    )
    op.create_check_constraint(
        "ck_seller_order_tax_amount_non_negative",
        "seller_orders",
        "tax_amount >= 0",
    )

    op.add_column(
        "order_items",
        sa.Column(
            "tax_amount",
            sa.Numeric(12, 2),
            nullable=False,
            server_default="0.00",
        ),
    )
    op.add_column("order_items", sa.Column("tax_snapshot", sa.JSON(), nullable=True))
    op.create_check_constraint(
        "ck_order_item_tax_amount_non_negative",
        "order_items",
        "tax_amount >= 0",
    )

    op.add_column(
        "refunds",
        sa.Column(
            "tax_refund_amount",
            sa.Numeric(12, 2),
            nullable=False,
            server_default="0.00",
        ),
    )
    op.create_check_constraint(
        "ck_refund_tax_refund_amount_range",
        "refunds",
        "tax_refund_amount >= 0 AND tax_refund_amount <= amount",
    )


def downgrade() -> None:
    """Remove R6-4 tables and additive snapshot columns.

    Warning: Downgrading discards shipping_rules, tax_rules, and persisted tax/shipping
    snapshot columns. Historical order totals are preserved.
    """
    op.drop_constraint("ck_refund_tax_refund_amount_range", "refunds", type_="check")
    op.drop_column("refunds", "tax_refund_amount")

    op.drop_constraint("ck_order_item_tax_amount_non_negative", "order_items", type_="check")
    op.drop_column("order_items", "tax_snapshot")
    op.drop_column("order_items", "tax_amount")

    op.drop_constraint("ck_seller_order_tax_amount_non_negative", "seller_orders", type_="check")
    op.drop_column("seller_orders", "shipping_rule_snapshot")
    op.drop_column("seller_orders", "tax_snapshot")
    op.drop_column("seller_orders", "tax_amount")

    op.drop_constraint("ck_order_tax_amount_non_negative", "orders", type_="check")
    op.drop_column("orders", "tax_snapshot")
    op.drop_column("orders", "tax_amount")

    op.drop_column("products", "tax_class")

    op.drop_index("ix_tax_rules_lookup", table_name="tax_rules")
    op.drop_table("tax_rules")

    op.drop_index("ix_shipping_rules_lookup", table_name="shipping_rules")
    op.drop_table("shipping_rules")
