"""seed default commission rule and add product moderation audit fields

Revision ID: q4f5a6b7c8d9
Revises: p3e4f5a6b7c8
Create Date: 2026-12-22 19:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "q4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "p3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Deterministic UUID for the deployment-safe seeded default commission rule (10.00%).
DEFAULT_COMMISSION_RULE_SEED_ID = "00000000-0000-4000-8000-00000000c001"


def upgrade() -> None:
    """Seed a platform default commission rule if absent and add product moderation audit columns."""
    # Additive moderation audit columns on products (nullable; preserves all existing rows).
    op.add_column(
        "products",
        sa.Column(
            "moderated_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "products",
        sa.Column("moderated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "products",
        sa.Column("moderation_reason", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_products_status",
        "products",
        ["status"],
        unique=False,
    )

    # Deployment-safe idempotent default commission rule seed (10%).
    # Inserts only when no active platform default (business_id IS NULL AND is_active IS TRUE) exists.
    op.execute(
        sa.text(
            f"""
            INSERT INTO commission_rules (id, business_id, rate, is_active, created_by_user_id)
            SELECT '{DEFAULT_COMMISSION_RULE_SEED_ID}'::uuid, NULL, 0.1000, TRUE, NULL
            WHERE NOT EXISTS (
                SELECT 1
                FROM commission_rules
                WHERE business_id IS NULL AND is_active IS TRUE
            )
            """
        )
    )


def downgrade() -> None:
    """Remove only the seeded default commission rule (if present) and product moderation audit columns."""
    op.execute(
        sa.text(
            f"DELETE FROM commission_rules WHERE id = '{DEFAULT_COMMISSION_RULE_SEED_ID}'::uuid"
        )
    )
    op.drop_index("ix_products_status", table_name="products")
    op.drop_column("products", "moderation_reason")
    op.drop_column("products", "moderated_at")
    op.drop_column("products", "moderated_by_user_id")
