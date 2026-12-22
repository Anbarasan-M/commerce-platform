"""add product_media table for url-based product and variant images

Revision ID: p3e4f5a6b7c8
Revises: o2d3e4f5a6b7
Create Date: 2026-12-22 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "p3e4f5a6b7c8"
down_revision: Union[str, Sequence[str], None] = "o2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create additive product_media table with single-primary-per-scope partial unique indexes."""
    op.create_table(
        "product_media",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("variant_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("image_url", sa.String(length=1000), nullable=False),
        sa.Column("alt_text", sa.String(length=255), nullable=True),
        sa.Column(
            "position",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "is_primary",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "position >= 0",
            name="ck_product_media_position_non_negative",
        ),
        sa.CheckConstraint(
            "length(trim(image_url)) > 0",
            name="ck_product_media_url_non_empty",
        ),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["variant_id"],
            ["product_variants.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_product_media_product_pos",
        "product_media",
        ["product_id", "position", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_product_media_variant_id",
        "product_media",
        ["variant_id"],
        unique=False,
    )
    op.create_index(
        "uq_product_media_primary_product",
        "product_media",
        ["product_id"],
        unique=True,
        postgresql_where=sa.text("variant_id IS NULL AND is_primary = true"),
        sqlite_where=sa.text("variant_id IS NULL AND is_primary = 1"),
    )
    op.create_index(
        "uq_product_media_primary_variant",
        "product_media",
        ["variant_id"],
        unique=True,
        postgresql_where=sa.text("variant_id IS NOT NULL AND is_primary = true"),
        sqlite_where=sa.text("variant_id IS NOT NULL AND is_primary = 1"),
    )


def downgrade() -> None:
    """Drop product_media table and its indexes."""
    op.drop_index("uq_product_media_primary_variant", table_name="product_media")
    op.drop_index("uq_product_media_primary_product", table_name="product_media")
    op.drop_index("ix_product_media_variant_id", table_name="product_media")
    op.drop_index("ix_product_media_product_pos", table_name="product_media")
    op.drop_table("product_media")
