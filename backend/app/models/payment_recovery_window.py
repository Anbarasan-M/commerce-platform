from datetime import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PaymentRecoveryWindow(Base):
    """
    Durable, immutable tracking window for unpaid Payments closed locally by order
    expiry or cancellation so reconciliation can run bounded repeated capture checks
    independently of mutable Payment.updated_at or delayed webhook arrivals.
    """

    __tablename__ = "payment_recovery_windows"

    __table_args__ = (
        CheckConstraint(
            "closure_source IN ('order_expired', 'order_cancelled')",
            name="ck_payment_recovery_windows_closure_source_valid",
        ),
        UniqueConstraint(
            "payment_id",
            name="uq_payment_recovery_windows_payment_id",
        ),
        Index(
            "ix_payment_recovery_windows_source_closed_at",
            "closure_source",
            "closed_at",
        ),
        Index(
            "ix_payment_recovery_windows_order_id",
            "order_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.id", ondelete="CASCADE"),
        nullable=False,
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )

    closure_source: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    closed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
