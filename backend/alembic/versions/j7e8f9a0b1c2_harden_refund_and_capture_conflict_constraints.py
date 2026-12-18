"""harden refund orphaned invariant and align provider id column lengths

Revision ID: j7e8f9a0b1c2
Revises: i6d7e8f9a0b1
Create Date: 2026-12-18 13:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "j7e8f9a0b1c2"
down_revision: Union[str, Sequence[str], None] = "i6d7e8f9a0b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Strengthen ck_refunds_orphaned_capture_invariant and align ID lengths to 255."""
    op.alter_column(
        "refunds",
        "provider_payment_id",
        existing_type=sa.String(length=120),
        type_=sa.String(length=255),
        existing_nullable=True,
    )

    op.drop_constraint(
        "ck_refunds_orphaned_capture_invariant",
        "refunds",
        type_="check",
    )
    op.create_check_constraint(
        "ck_refunds_orphaned_capture_invariant",
        "refunds",
        "(NOT is_orphaned_capture_refund AND refund_type != 'orphaned_capture') "
        "OR (is_orphaned_capture_refund AND refund_type = 'orphaned_capture' "
        "AND seller_order_id IS NULL AND return_id IS NULL)",
    )

    op.alter_column(
        "payment_capture_conflicts",
        "provider_order_id",
        existing_type=sa.String(length=120),
        type_=sa.String(length=255),
        existing_nullable=True,
    )
    op.alter_column(
        "payment_capture_conflicts",
        "gateway_payment_id",
        existing_type=sa.String(length=120),
        type_=sa.String(length=255),
        existing_nullable=False,
    )


def downgrade() -> None:
    """Revert j7e8f9a0b1c2 hardening changes back to i6d7e8f9a0b1 state."""
    op.alter_column(
        "payment_capture_conflicts",
        "gateway_payment_id",
        existing_type=sa.String(length=255),
        type_=sa.String(length=120),
        existing_nullable=False,
    )
    op.alter_column(
        "payment_capture_conflicts",
        "provider_order_id",
        existing_type=sa.String(length=255),
        type_=sa.String(length=120),
        existing_nullable=True,
    )

    op.drop_constraint(
        "ck_refunds_orphaned_capture_invariant",
        "refunds",
        type_="check",
    )
    op.create_check_constraint(
        "ck_refunds_orphaned_capture_invariant",
        "refunds",
        "(NOT is_orphaned_capture_refund AND refund_type != 'orphaned_capture') "
        "OR (is_orphaned_capture_refund AND refund_type = 'orphaned_capture' "
        "AND seller_order_id IS NULL)",
    )

    op.alter_column(
        "refunds",
        "provider_payment_id",
        existing_type=sa.String(length=255),
        type_=sa.String(length=120),
        existing_nullable=True,
    )
