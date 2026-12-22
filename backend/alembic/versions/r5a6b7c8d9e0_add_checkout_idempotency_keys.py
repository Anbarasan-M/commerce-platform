"""add checkout_idempotency_keys table for marketplace checkout idempotency

Revision ID: r5a6b7c8d9e0
Revises: q4f5a6b7c8d9
Create Date: 2026-12-22 19:50:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "r5a6b7c8d9e0"
down_revision: Union[str, Sequence[str], None] = "q4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create checkout_idempotency_keys table for multi-container checkout deduplication."""
    op.create_table(
        "checkout_idempotency_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("scope_key", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "order_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "scope_key",
            "idempotency_key",
            name="uq_checkout_idempotency_scope_key",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_checkout_idempotency_key_non_empty",
        ),
    )
    op.create_index(
        "ix_checkout_idempotency_order_id",
        "checkout_idempotency_keys",
        ["order_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop checkout_idempotency_keys table."""
    op.drop_index("ix_checkout_idempotency_order_id", table_name="checkout_idempotency_keys")
    op.drop_table("checkout_idempotency_keys")
