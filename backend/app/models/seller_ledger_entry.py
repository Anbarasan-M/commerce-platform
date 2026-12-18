from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

LEDGER_ENTRY_TYPES = (
    "gross_earning",
    "shipping_earning",
    "marketplace_commission",
    "gateway_fee",
    "refund_debit",
    "commission_reversal",
    "seller_adjustment",
    "settlement_payout",
)


class SellerLedgerEntry(Base):
    """
    Immutable append-only financial ledger entry for a seller.

    Sign convention:
      - positive (+): gross_earning, shipping_earning, commission_reversal
      - negative (-): marketplace_commission, gateway_fee, refund_debit, settlement_payout
      - signed (+/-): seller_adjustment
    """

    __tablename__ = "seller_ledger_entries"

    __table_args__ = (
        UniqueConstraint(
            "business_id",
            "source_type",
            "source_id",
            "entry_type",
            name="uq_seller_ledger_idempotency",
        ),
        CheckConstraint(
            "amount != 0",
            name="ck_seller_ledger_amount_nonzero",
        ),
        CheckConstraint(
            "entry_type IN ('gross_earning', 'shipping_earning', "
            "'marketplace_commission', 'gateway_fee', 'refund_debit', "
            "'commission_reversal', 'seller_adjustment', 'settlement_payout')",
            name="ck_seller_ledger_entry_type_valid",
        ),
        CheckConstraint(
            "(entry_type IN ('gross_earning', 'shipping_earning', 'commission_reversal') AND amount > 0) "
            "OR (entry_type IN ('marketplace_commission', 'gateway_fee', 'refund_debit', 'settlement_payout') AND amount < 0) "
            "OR (entry_type = 'seller_adjustment')",
            name="ck_seller_ledger_sign_convention",
        ),
        Index(
            "ix_seller_ledger_business_currency_created",
            "business_id",
            "currency",
            "created_at",
        ),
        Index("ix_seller_ledger_seller_order_id", "seller_order_id"),
        Index("ix_seller_ledger_payment_id", "payment_id"),
        Index("ix_seller_ledger_refund_id", "refund_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="RESTRICT"),
        nullable=False,
    )

    seller_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_orders.id", ondelete="RESTRICT"),
        nullable=True,
    )

    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.id", ondelete="RESTRICT"),
        nullable=True,
    )

    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("refunds.id", ondelete="RESTRICT"),
        nullable=True,
    )

    entry_type: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
    )

    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
    )

    source_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


@event.listens_for(SellerLedgerEntry, "before_update")
def _prevent_ledger_entry_update(mapper, connection, target) -> None:
    raise ValueError(
        "SellerLedgerEntry is immutable and cannot be modified; post a compensating entry instead"
    )


@event.listens_for(SellerLedgerEntry, "before_delete")
def _prevent_ledger_entry_delete(mapper, connection, target) -> None:
    raise ValueError(
        "SellerLedgerEntry is immutable and cannot be deleted; post a compensating entry instead"
    )
