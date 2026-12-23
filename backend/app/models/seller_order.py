import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class SellerOrder(Base):
    """Seller-specific child order belonging to a parent Marketplace Order."""

    __tablename__ = "seller_orders"

    __table_args__ = (
        CheckConstraint("subtotal >= 0", name="ck_seller_order_subtotal_non_negative"),
        CheckConstraint(
            "shipping_fee >= 0", name="ck_seller_order_shipping_fee_non_negative"
        ),
        CheckConstraint(
            "discount_amount >= 0", name="ck_seller_order_discount_non_negative"
        ),
        CheckConstraint(
            "total_amount >= 0", name="ck_seller_order_total_non_negative"
        ),
        CheckConstraint(
            "tax_amount >= 0", name="ck_seller_order_tax_amount_non_negative"
        ),
        CheckConstraint(
            "commission_rate >= 0 AND commission_rate <= 1",
            name="ck_seller_order_commission_rate_range",
        ),
        CheckConstraint(
            "commission_amount >= 0",
            name="ck_seller_order_commission_non_negative",
        ),
        CheckConstraint(
            "gateway_fee_amount >= 0",
            name="ck_seller_order_gateway_fee_non_negative",
        ),
        CheckConstraint(
            "refund_status IN ('none', 'partially_refunded', 'refunded')",
            name="ck_seller_order_refund_status_valid",
        ),
        UniqueConstraint(
            "marketplace_order_id",
            "business_id",
            name="uq_seller_order_marketplace_business",
        ),
        Index(
            "ix_seller_orders_business_status_created",
            "business_id",
            "status",
            "created_at",
        ),
        Index("ix_seller_orders_marketplace_order_id", "marketplace_order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    marketplace_order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )

    seller_order_number: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        nullable=False,
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="RESTRICT"),
        nullable=False,
    )

    store_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stores.id", ondelete="RESTRICT"),
        nullable=False,
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
    )

    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    shipping_fee: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default="0.00",
    )
    tax_snapshot: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )
    shipping_rule_snapshot: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    commission_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 4), nullable=False, default=Decimal("0.0000")
    )
    commission_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    gateway_fee_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    net_seller_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
    )

    refund_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="none",
        server_default="none",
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

    marketplace_order = relationship("Order", back_populates="seller_orders")
    items = relationship("OrderItem", back_populates="seller_order")
    shipments = relationship("Shipment", back_populates="seller_order")
    returns = relationship("Return", back_populates="seller_order")
