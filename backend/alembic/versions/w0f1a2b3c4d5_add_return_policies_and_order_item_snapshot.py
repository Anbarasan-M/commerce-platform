"""add return_policies table and order_item return policy snapshot columns (R6-5)

Revision ID: w0f1a2b3c4d5
Revises: v9e0f1a2b3c4
Create Date: 2026-12-23 11:32:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "w0f1a2b3c4d5"
down_revision: Union[str, Sequence[str], None] = "v9e0f1a2b3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create return_policies table and add immutable return-policy snapshot columns on order_items."""
    op.create_table(
        "return_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("scope", sa.String(length=20), nullable=False),
        sa.Column(
            "business_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("businesses.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "category_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("categories.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("return_window_days", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
        sa.CheckConstraint(
            "scope IN ('product', 'category', 'seller', 'platform')",
            name="ck_return_policies_scope_valid",
        ),
        sa.CheckConstraint(
            "return_window_days >= 0",
            name="ck_return_policies_window_non_negative",
        ),
        sa.CheckConstraint(
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
            name="ck_return_policies_effective_range",
        ),
        sa.CheckConstraint(
            "(scope = 'product' AND product_id IS NOT NULL AND category_id IS NULL AND business_id IS NULL) OR "
            "(scope = 'category' AND category_id IS NOT NULL AND product_id IS NULL AND business_id IS NULL) OR "
            "(scope = 'seller' AND business_id IS NOT NULL AND product_id IS NULL AND category_id IS NULL) OR "
            "(scope = 'platform' AND business_id IS NULL AND category_id IS NULL AND product_id IS NULL)",
            name="ck_return_policies_scope_fk_invariant",
        ),
    )
    op.create_index(
        "ix_return_policies_lookup",
        "return_policies",
        ["scope", "is_active", "product_id", "category_id", "business_id"],
        unique=False,
    )

    op.add_column("order_items", sa.Column("return_window_days", sa.Integer(), nullable=True))
    op.add_column("order_items", sa.Column("return_policy_snapshot", sa.JSON(), nullable=True))
    op.create_check_constraint(
        "ck_order_item_return_window_non_negative",
        "order_items",
        "return_window_days IS NULL OR return_window_days >= 0",
    )


def downgrade() -> None:
    """Drop return_policies table and order_items return-policy snapshot columns.

    Warning: Downgrading discards configured return policies and historical order-item snapshots.
    """
    op.drop_constraint("ck_order_item_return_window_non_negative", "order_items", type_="check")
    op.drop_column("order_items", "return_policy_snapshot")
    op.drop_column("order_items", "return_window_days")

    op.drop_index("ix_return_policies_lookup", table_name="return_policies")
    op.drop_table("return_policies")
