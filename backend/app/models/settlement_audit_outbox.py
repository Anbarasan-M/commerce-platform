from datetime import datetime, timezone
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

SETTLEMENT_AUDIT_ACTION_TYPES = (
    "settlement_create",
    "settlement_approve",
    "settlement_pay",
    "settlement_fail",
    "settlement_reverse",
    "seller_adjustment",
)

SETTLEMENT_AUDIT_OUTBOX_STATUSES = (
    "pending",
    "processing",
    "delivered",
    "failed",
)


class SettlementAuditOutbox(Base):
    """
    Durable transactional outbox for future administrative settlement operations.

    Separated cleanly from AdminAuditOutbox (which tracks PaymentCaptureConflict actions)
    so each financial subsystem retains strict domain constraints and foreign-key integrity.
    """

    __tablename__ = "settlement_audit_outbox"

    __table_args__ = (
        UniqueConstraint(
            "idempotency_key",
            name="uq_settlement_audit_outbox_idempotency_key",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_settlement_audit_outbox_attempt_count_non_negative",
        ),
        CheckConstraint(
            "action_type IN ('settlement_create', 'settlement_approve', "
            "'settlement_pay', 'settlement_fail', 'settlement_reverse', 'seller_adjustment')",
            name="ck_settlement_audit_outbox_action_type_valid",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'delivered', 'failed')",
            name="ck_settlement_audit_outbox_status_valid",
        ),
        Index(
            "ix_settlement_audit_outbox_pending",
            "delivered_at",
            "occurred_at",
            "id",
        ),
        Index(
            "ix_settlement_audit_outbox_worker_due",
            "status",
            "next_retry_at",
            "locked_until",
            "occurred_at",
            "id",
        ),
        Index(
            "ix_settlement_audit_outbox_settlement_created",
            "settlement_id",
            "created_at",
        ),
        Index(
            "ix_settlement_audit_outbox_business_created",
            "business_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
    )

    settlement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_settlements.id", ondelete="RESTRICT"),
        nullable=True,
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="RESTRICT"),
        nullable=False,
    )

    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_ledger_entries.id", ondelete="RESTRICT"),
        nullable=True,
    )

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    action_type: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
    )

    previous_status: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    resulting_status: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    outcome: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    error_classification: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    sanitized_metadata: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
        server_default="pending",
    )

    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    lease_token: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )

    last_error: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )
