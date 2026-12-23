import uuid

from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import relationship

from sqlalchemy import (
    CheckConstraint,
    Uuid,
    String,
    ForeignKey,
    DateTime,
    Numeric,
    JSON,
    func,
    UniqueConstraint,
    Index,
)

from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class Order(Base):

    __tablename__ = "orders"

    __table_args__ = (
        CheckConstraint(
            "subtotal >= 0",
            name="ck_order_subtotal_non_negative",
        ),
        CheckConstraint(
            "shipping_fee >= 0",
            name="ck_order_shipping_fee_non_negative",
        ),
        CheckConstraint(
            "discount_amount >= 0",
            name="ck_order_discount_amount_non_negative",
        ),
        CheckConstraint(
            "total_amount >= 0",
            name="ck_order_total_amount_non_negative",
        ),
        CheckConstraint(
            "tax_amount >= 0",
            name="ck_order_tax_amount_non_negative",
        ),
        UniqueConstraint(
            "cart_id",
            name="uq_order_cart"
        ),
        Index(
            "ix_orders_business_store",
            "business_id",
            "store_id"
        ),
        Index(
            "ix_orders_business_created_at",
            "business_id",
            "created_at",
        ),
        Index(
            "ix_orders_business_status_created_at",
            "business_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_orders_customer",
            "customer_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    order_number: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        nullable=False
    )

    business_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=True
    )

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=True
    )

    cart_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("carts.id", ondelete="RESTRICT"),
        nullable=False
    )

    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("customers.id", ondelete="SET NULL"),
        nullable=True
    )

    customer_name: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    customer_email: Mapped[str] = mapped_column(
        String(255),
        nullable=False
    )

    customer_phone: Mapped[str] = mapped_column(
        String(30),
        nullable=False
    )

    shipping_address: Mapped[dict] = mapped_column(
        JSON,
        nullable=False
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
    )

    subtotal: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False
    )

    shipping_fee: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00")
    )

    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00")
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

    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending"
    )

    payment_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="unpaid"
    )

    refund_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="none",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False
    )
    
    shipments = relationship(
    "Shipment",
    back_populates="order",
    )

    returns = relationship(
        "Return",
        back_populates="order",
    )

    seller_orders = relationship(
        "SellerOrder",
        back_populates="marketplace_order",
    )