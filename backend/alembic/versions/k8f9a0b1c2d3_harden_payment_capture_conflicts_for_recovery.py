"""harden payment capture conflicts for recovery

Revision ID: k8f9a0b1c2d3
Revises: j7e8f9a0b1c2
Create Date: 2026-12-18 19:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "k8f9a0b1c2d3"
down_revision: Union[str, Sequence[str], None] = "j7e8f9a0b1c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add capture conflict metadata, resolution invariants, and unique refund linkage."""
    op.add_column(
        "payment_capture_conflicts",
        sa.Column("gateway_response", sa.JSON(), nullable=True),
    )
    op.add_column(
        "payment_capture_conflicts",
        sa.Column(
            "detected_via",
            sa.String(length=30),
            server_default="webhook",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_capture_conflict_detected_via_valid",
        "payment_capture_conflicts",
        "detected_via IN ('webhook', 'reconciliation', 'verification')",
    )
    op.create_check_constraint(
        "ck_capture_conflict_resolution_invariant",
        "payment_capture_conflicts",
        "status NOT IN ('open', 'recovered', 'refunded') "
        "OR (status = 'open' AND resolved_at IS NULL) "
        "OR (status = 'recovered' AND resolved_at IS NOT NULL AND recovery_refund_id IS NULL) "
        "OR (status = 'refunded' AND resolved_at IS NOT NULL AND recovery_refund_id IS NOT NULL)",
    )
    op.create_unique_constraint(
        "uq_capture_conflicts_recovery_refund_id",
        "payment_capture_conflicts",
        ["recovery_refund_id"],
    )


def downgrade() -> None:
    """Revert k8f9a0b1c2d3 without silently discarding persisted conflict metadata."""
    bind = op.get_bind()
    populated = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM payment_capture_conflicts "
            "WHERE gateway_response IS NOT NULL OR detected_via != 'webhook'"
        )
    ).scalar_one()
    if populated > 0:
        raise RuntimeError(
            "Cannot downgrade k8f9a0b1c2d3 without discarding persisted "
            "gateway_response or non-default detected_via values in "
            "payment_capture_conflicts"
        )

    op.drop_constraint(
        "uq_capture_conflicts_recovery_refund_id",
        "payment_capture_conflicts",
        type_="unique",
    )
    op.drop_constraint(
        "ck_capture_conflict_resolution_invariant",
        "payment_capture_conflicts",
        type_="check",
    )
    op.drop_constraint(
        "ck_capture_conflict_detected_via_valid",
        "payment_capture_conflicts",
        type_="check",
    )
    op.drop_column("payment_capture_conflicts", "detected_via")
    op.drop_column("payment_capture_conflicts", "gateway_response")
