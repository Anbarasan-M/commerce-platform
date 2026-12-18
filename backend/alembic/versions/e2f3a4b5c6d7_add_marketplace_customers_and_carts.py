"""add marketplace customers and multi-seller carts

Revision ID: e2f3a4b5c6d7
Revises: d1a2b3c4d5e6
Create Date: 2026-12-18 12:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "e2f3a4b5c6d7"
down_revision: Union[str, Sequence[str], None] = "d1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Support marketplace-wide customers and multi-seller carts."""
    # Customers: allow marketplace-wide (business_id IS NULL) and user-linked customers
    op.alter_column(
        "customers",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "customers",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_customers_user_id",
        "customers",
        "users",
        ["user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_customers_user_id",
        "customers",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_customers_marketplace_email",
        "customers",
        ["email"],
        unique=True,
        postgresql_where=sa.text("business_id IS NULL AND user_id IS NOT NULL"),
    )

    # Carts: allow marketplace-wide carts without a single business_id/store_id
    op.alter_column(
        "carts",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "carts",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "carts",
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default="INR",
            nullable=False,
        ),
    )
    op.create_index(
        "ix_carts_customer_status",
        "carts",
        ["customer_id", "status"],
        unique=False,
    )

    # Cart items: track seller business_id and store_id per item
    op.add_column(
        "cart_items",
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "cart_items",
        sa.Column("store_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_cart_items_business_id",
        "cart_items",
        "businesses",
        ["business_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_cart_items_store_id",
        "cart_items",
        "stores",
        ["store_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Revert marketplace customer and multi-seller cart schema changes."""
    op.drop_constraint("fk_cart_items_store_id", "cart_items", type_="foreignkey")
    op.drop_constraint("fk_cart_items_business_id", "cart_items", type_="foreignkey")
    op.drop_column("cart_items", "store_id")
    op.drop_column("cart_items", "business_id")

    op.drop_index("ix_carts_customer_status", table_name="carts")
    op.drop_column("carts", "currency")
    op.alter_column(
        "carts",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.alter_column(
        "carts",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

    op.drop_index("ix_customers_marketplace_email", table_name="customers")
    op.drop_index("ix_customers_user_id", table_name="customers")
    op.drop_constraint("fk_customers_user_id", "customers", type_="foreignkey")
    op.drop_column("customers", "user_id")
    op.alter_column(
        "customers",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
