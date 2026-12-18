"""add seller orders and inventory reservations

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-18 12:25:00.000000

"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "f3a4b5c6d7e8"
down_revision: Union[str, Sequence[str], None] = "e2f3a4b5c6d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create seller_orders and inventory_reservations; link order_items, shipments, returns."""
    op.create_table(
        "seller_orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "marketplace_order_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("seller_order_number", sa.String(length=50), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("store_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default="INR",
            nullable=False,
        ),
        sa.Column("subtotal", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column(
            "shipping_fee",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column(
            "discount_amount",
            sa.Numeric(precision=12, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column("total_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column(
            "status",
            sa.String(length=30),
            server_default="pending",
            nullable=False,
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
            "subtotal >= 0", name="ck_seller_order_subtotal_non_negative"
        ),
        sa.CheckConstraint(
            "shipping_fee >= 0", name="ck_seller_order_shipping_fee_non_negative"
        ),
        sa.CheckConstraint(
            "discount_amount >= 0", name="ck_seller_order_discount_non_negative"
        ),
        sa.CheckConstraint(
            "total_amount >= 0", name="ck_seller_order_total_non_negative"
        ),
        sa.ForeignKeyConstraint(
            ["marketplace_order_id"], ["orders.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["business_id"], ["businesses.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("seller_order_number"),
        sa.UniqueConstraint(
            "marketplace_order_id",
            "business_id",
            name="uq_seller_order_marketplace_business",
        ),
    )
    op.create_index(
        "ix_seller_orders_business_status_created",
        "seller_orders",
        ["business_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_seller_orders_marketplace_order_id",
        "seller_orders",
        ["marketplace_order_id"],
        unique=False,
    )

    op.create_table(
        "inventory_reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("inventory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("variant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "marketplace_order_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "seller_order_id", postgresql.UUID(as_uuid=True), nullable=False
        ),
        sa.Column("order_item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column(
            "consumed_quantity", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default="reserved",
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.CheckConstraint("quantity > 0", name="ck_inv_res_quantity_positive"),
        sa.CheckConstraint(
            "consumed_quantity >= 0", name="ck_inv_res_consumed_nonnegative"
        ),
        sa.CheckConstraint(
            "consumed_quantity <= quantity",
            name="ck_inv_res_consumed_lte_quantity",
        ),
        sa.CheckConstraint(
            "status IN ('reserved', 'partially_consumed', 'consumed', 'released', 'expired')",
            name="ck_inv_res_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["inventory_id"], ["inventories.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["variant_id"], ["product_variants.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["marketplace_order_id"], ["orders.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["seller_order_id"], ["seller_orders.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["order_item_id"], ["order_items.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_item_id"),
    )
    op.create_index(
        "ix_inv_res_status_expires",
        "inventory_reservations",
        ["status", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_inv_res_marketplace_order_id",
        "inventory_reservations",
        ["marketplace_order_id"],
        unique=False,
    )
    op.create_index(
        "ix_inv_res_seller_order_id",
        "inventory_reservations",
        ["seller_order_id"],
        unique=False,
    )

    # Orders: nullable business_id/store_id + currency & refund_status
    op.alter_column(
        "orders",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "orders",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "orders",
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default="INR",
            nullable=False,
        ),
    )
    op.add_column(
        "orders",
        sa.Column(
            "refund_status",
            sa.String(length=30),
            server_default="none",
            nullable=False,
        ),
    )

    # Order items, shipments, returns: link to seller_orders
    op.add_column(
        "order_items",
        sa.Column(
            "seller_order_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
    )
    op.create_foreign_key(
        "fk_order_items_seller_order_id",
        "order_items",
        "seller_orders",
        ["seller_order_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_order_items_seller_order_id",
        "order_items",
        ["seller_order_id"],
        unique=False,
    )

    op.add_column(
        "shipments",
        sa.Column(
            "seller_order_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
    )
    op.add_column(
        "shipments",
        sa.Column(
            "inventory_consumed",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_foreign_key(
        "fk_shipments_seller_order_id",
        "shipments",
        "seller_orders",
        ["seller_order_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.add_column(
        "returns",
        sa.Column(
            "seller_order_id", postgresql.UUID(as_uuid=True), nullable=True
        ),
    )
    op.create_foreign_key(
        "fk_returns_seller_order_id",
        "returns",
        "seller_orders",
        ["seller_order_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Backfill 1:1 seller_orders for any existing legacy orders
    conn = op.get_bind()
    legacy_orders = conn.execute(
        sa.text(
            "SELECT id, order_number, business_id, store_id, currency, subtotal, "
            "shipping_fee, discount_amount, total_amount, status, created_at, updated_at "
            "FROM orders WHERE business_id IS NOT NULL AND store_id IS NOT NULL"
        )
    ).fetchall()

    for row in legacy_orders:
        so_id = uuid.uuid4()
        so_number = f"SO-{row.order_number}"[:50]
        conn.execute(
            sa.text(
                "INSERT INTO seller_orders (id, marketplace_order_id, seller_order_number, "
                "business_id, store_id, currency, subtotal, shipping_fee, discount_amount, "
                "total_amount, status, created_at, updated_at) "
                "VALUES (:id, :mo_id, :so_num, :biz_id, :store_id, :curr, :sub, :ship, :disc, :tot, :st, :ca, :ua)"
            ),
            {
                "id": so_id,
                "mo_id": row.id,
                "so_num": so_number,
                "biz_id": row.business_id,
                "store_id": row.store_id,
                "curr": row.currency,
                "sub": row.subtotal,
                "ship": row.shipping_fee,
                "disc": row.discount_amount,
                "tot": row.total_amount,
                "st": row.status,
                "ca": row.created_at,
                "ua": row.updated_at,
            },
        )
        conn.execute(
            sa.text(
                "UPDATE order_items SET seller_order_id = :so_id WHERE order_id = :mo_id"
            ),
            {"so_id": so_id, "mo_id": row.id},
        )
        conn.execute(
            sa.text(
                "UPDATE shipments SET seller_order_id = :so_id WHERE order_id = :mo_id"
            ),
            {"so_id": so_id, "mo_id": row.id},
        )
        conn.execute(
            sa.text(
                "UPDATE returns SET seller_order_id = :so_id WHERE order_id = :mo_id"
            ),
            {"so_id": so_id, "mo_id": row.id},
        )


def downgrade() -> None:
    """
    Revert seller_orders and inventory_reservations schema changes.

    LIMITATION: Restoring NOT NULL on orders.business_id and orders.store_id
    will fail if multi-seller marketplace orders (where business_id IS NULL
    and store_id IS NULL) already exist in the database.
    """
    op.drop_constraint("fk_returns_seller_order_id", "returns", type_="foreignkey")
    op.drop_column("returns", "seller_order_id")

    op.drop_constraint("fk_shipments_seller_order_id", "shipments", type_="foreignkey")
    op.drop_column("shipments", "inventory_consumed")
    op.drop_column("shipments", "seller_order_id")

    op.drop_index("ix_order_items_seller_order_id", table_name="order_items")
    op.drop_constraint(
        "fk_order_items_seller_order_id", "order_items", type_="foreignkey"
    )
    op.drop_column("order_items", "seller_order_id")

    op.drop_column("orders", "refund_status")
    op.drop_column("orders", "currency")
    op.alter_column(
        "orders",
        "store_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.alter_column(
        "orders",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

    op.drop_index("ix_inv_res_seller_order_id", table_name="inventory_reservations")
    op.drop_index(
        "ix_inv_res_marketplace_order_id", table_name="inventory_reservations"
    )
    op.drop_index("ix_inv_res_status_expires", table_name="inventory_reservations")
    op.drop_table("inventory_reservations")

    op.drop_index(
        "ix_seller_orders_marketplace_order_id", table_name="seller_orders"
    )
    op.drop_index(
        "ix_seller_orders_business_status_created", table_name="seller_orders"
    )
    op.drop_table("seller_orders")
