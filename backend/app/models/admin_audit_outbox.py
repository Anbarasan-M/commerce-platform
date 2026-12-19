from datetime import datetime, timezone
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class AdminAuditOutbox(Base):
    """
    Durable transactional outbox capturing administrative capture-conflict actions
    for crash-safe, idempotent delivery into ReconciliationLog.
    """

    __tablename__ = "admin_audit_outbox"

    __table_args__ = (
        UniqueConstraint(
            "idempotency_key",
            name="uq_admin_audit_outbox_idempotency_key",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_admin_audit_outbox_attempt_count_non_negative",
        ),
        CheckConstraint(
            "action_type IN ('admin_recover', 'admin_refund', 'admin_refund_sync')",
            name="ck_admin_audit_outbox_action_type_valid",
        ),
        Index(
            "ix_admin_audit_outbox_pending",
            "delivered_at",
            "occurred_at",
            "id",
        ),
        Index(
            "ix_admin_audit_outbox_conflict_created",
            "conflict_id",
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

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    conflict_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payment_capture_conflicts.id", ondelete="RESTRICT"),
        nullable=False,
    )

    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("refunds.id", ondelete="SET NULL"),
        nullable=True,
    )

    provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="razorpay",
        server_default="razorpay",
    )

    action_type: Mapped[str] = mapped_column(
        String(30),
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

    resolution_notes: Mapped[str | None] = mapped_column(
        Text,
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

    last_error: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )
