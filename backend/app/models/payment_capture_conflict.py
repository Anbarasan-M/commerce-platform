from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PaymentCaptureConflict(Base):
    """
    Auditable record of a gateway-confirmed payment capture discovered on a failed Payment.

    Prevents silent failed-to-captured overwrites while tracking admin resolution
    (safe inventory recovery vs. verified gateway refund).
    """

    __tablename__ = "payment_capture_conflicts"

    __table_args__ = (
        CheckConstraint(
            "captured_amount > 0",
            name="ck_capture_conflict_amount_positive",
        ),
        CheckConstraint(
            "status IN ('open', 'recovered', 'refunded')",
            name="ck_capture_conflict_status_valid",
        ),
        CheckConstraint(
            "detected_via IN ('webhook', 'reconciliation', 'verification')",
            name="ck_capture_conflict_detected_via_valid",
        ),
        CheckConstraint(
            "status NOT IN ('open', 'recovered', 'refunded') "
            "OR (status = 'open' AND resolved_at IS NULL) "
            "OR (status = 'recovered' AND resolved_at IS NOT NULL AND recovery_refund_id IS NULL) "
            "OR (status = 'refunded' AND resolved_at IS NOT NULL AND recovery_refund_id IS NOT NULL)",
            name="ck_capture_conflict_resolution_invariant",
        ),
        UniqueConstraint(
            "payment_id",
            "gateway_payment_id",
            name="uq_capture_conflict_payment_gateway_pid",
        ),
        UniqueConstraint(
            "recovery_refund_id",
            name="uq_capture_conflicts_recovery_refund_id",
        ),
        Index(
            "ix_capture_conflicts_status_created",
            "status",
            "created_at",
        ),
        Index(
            "ix_capture_conflicts_order_id",
            "order_id",
        ),
        Index(
            "ix_capture_conflicts_recovery_refund_id",
            "recovery_refund_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.id", ondelete="RESTRICT"),
        nullable=False,
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )

    provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="razorpay",
        server_default="razorpay",
    )

    provider_order_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    gateway_payment_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    captured_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )

    detected_via: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="webhook",
        server_default="webhook",
    )

    gateway_response: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="open",
        server_default="open",
    )

    resolution_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    recovery_refund_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("refunds.id", ondelete="SET NULL"),
        nullable=True,
    )

    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
