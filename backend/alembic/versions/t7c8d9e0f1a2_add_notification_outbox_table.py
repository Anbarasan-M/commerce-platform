"""add notification_outbox table for R6 transactional notifications

Revision ID: t7c8d9e0f1a2
Revises: s6b7c8d9e0f1
Create Date: 2026-12-22 20:15:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "t7c8d9e0f1a2"
down_revision: Union[str, Sequence[str], None] = "s6b7c8d9e0f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create notification_outbox table with lease/retry/dead-letter and terminal secret-wipe constraints."""
    op.create_table(
        "notification_outbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column(
            "channel",
            sa.String(length=30),
            nullable=False,
            server_default="email",
        ),
        sa.Column("template_key", sa.String(length=80), nullable=False),
        sa.Column(
            "recipient_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("recipient_address", sa.String(length=255), nullable=False),
        sa.Column("entity_type", sa.String(length=50), nullable=True),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("encrypted_secret_payload", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=30),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", sa.String(length=120), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dead_lettered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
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
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_notification_outbox_idempotency_key",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_notification_outbox_idempotency_non_empty",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'sent', 'retry_scheduled', 'dead_lettered')",
            name="ck_notification_outbox_status_valid",
        ),
        sa.CheckConstraint(
            "channel IN ('email')",
            name="ck_notification_outbox_channel_valid",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_notification_outbox_attempt_non_negative",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="ck_notification_outbox_max_attempts_positive",
        ),
        sa.CheckConstraint(
            "status NOT IN ('sent', 'dead_lettered') OR encrypted_secret_payload IS NULL",
            name="ck_notification_outbox_secret_wiped_terminal",
        ),
    )
    op.create_index(
        "ix_notification_outbox_worker_due",
        "notification_outbox",
        ["status", "next_retry_at", "locked_until", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_notification_outbox_recipient_user_created",
        "notification_outbox",
        ["recipient_user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_notification_outbox_entity",
        "notification_outbox",
        ["entity_type", "entity_id"],
        unique=False,
    )
    op.create_index(
        "ix_notification_outbox_event_status",
        "notification_outbox",
        ["event_type", "status"],
        unique=False,
    )


def downgrade() -> None:
    """Drop notification_outbox table.

    Warning: Downgrading discards any queued, retry_scheduled, or dead_lettered
    notification outbox rows. Ensure pending notifications are drained before downgrade.
    """
    op.drop_index("ix_notification_outbox_event_status", table_name="notification_outbox")
    op.drop_index("ix_notification_outbox_entity", table_name="notification_outbox")
    op.drop_index("ix_notification_outbox_recipient_user_created", table_name="notification_outbox")
    op.drop_index("ix_notification_outbox_worker_due", table_name="notification_outbox")
    op.drop_table("notification_outbox")
