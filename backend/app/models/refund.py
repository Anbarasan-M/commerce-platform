import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    String,
    DateTime,
    ForeignKey,
    Numeric,
    JSON,
    Text,
    CheckConstraint,
    UniqueConstraint,
    Index,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class Refund(Base):
    __tablename__ = "refunds"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("payments.id", ondelete="RESTRICT"),
        nullable=False,
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )

    seller_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("seller_orders.id", ondelete="RESTRICT"),
        nullable=True,
    )

    return_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("returns.id", ondelete="RESTRICT"),
        nullable=True,
    )

    refund_number: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        nullable=False,
    )

    provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    provider_refund_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        default="pending",
        nullable=False,
    )

    reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    speed_requested: Mapped[str] = mapped_column(
        String(30),
        default="normal",
        nullable=False,
    )

    speed_processed: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    gateway_response: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    initiated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    refund_type: Mapped[str] = mapped_column(
        String(30),
        default="standard",
        server_default="standard",
        nullable=False,
    )

    commissionable_refund_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    tax_refund_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default="0.00",
    )

    provider_payment_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    is_orphaned_capture_refund: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint(
            "amount > 0",
            name="ck_refunds_amount_positive",
        ),
        CheckConstraint(
            "refund_type IN ('standard', 'return', 'cancellation', 'orphaned_capture')",
            name="ck_refunds_refund_type_valid",
        ),
        CheckConstraint(
            "commissionable_refund_amount IS NULL OR "
            "(commissionable_refund_amount >= 0 AND commissionable_refund_amount <= amount)",
            name="ck_refunds_commissionable_amount_bounds",
        ),
        CheckConstraint(
            "(NOT is_orphaned_capture_refund AND refund_type != 'orphaned_capture') "
            "OR (is_orphaned_capture_refund AND refund_type = 'orphaned_capture' "
            "AND seller_order_id IS NULL AND return_id IS NULL)",
            name="ck_refunds_orphaned_capture_invariant",
        ),
        CheckConstraint(
            "tax_refund_amount >= 0 AND tax_refund_amount <= amount",
            name="ck_refund_tax_refund_amount_range",
        ),
        UniqueConstraint(
            "provider",
            "provider_refund_id",
            name="uq_refunds_provider_refund_id",
        ),
        Index(
            "ix_refunds_payment_id",
            "payment_id",
        ),
        Index(
            "ix_refunds_order_id",
            "order_id",
        ),
        Index(
            "ix_refunds_seller_order_id",
            "seller_order_id",
        ),
        Index(
            "ix_refunds_return_id",
            "return_id",
        ),
        Index(
            "ix_refunds_status",
            "status",
        ),
        Index(
            "ix_refunds_reconciliation_candidates",
            "provider",
            "status",
            "updated_at",
        ),
        Index(
            "ix_refunds_provider_payment_id",
            "provider_payment_id",
        ),
        Index(
            "ix_refunds_orphaned_capture",
            "payment_id",
            "is_orphaned_capture_refund",
        ),
    )