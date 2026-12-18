import uuid
from datetime import datetime

from sqlalchemy import (
    Uuid,
    String,
    Integer,
    Text,
    ForeignKey,
    DateTime,
    CheckConstraint,
    UniqueConstraint,
    Index,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class Return(Base):
    __tablename__ = "returns"

    __table_args__ = (
        UniqueConstraint(
            "business_id",
            "return_number",
            name="uq_return_business_number",
        ),
        Index(
            "ix_returns_order_id",
            "order_id",
        ),
        Index(
            "ix_returns_seller_order_id",
            "seller_order_id",
        ),
        Index(
            "ix_returns_business_status",
            "business_id",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )

    seller_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_orders.id", ondelete="RESTRICT"),
        nullable=True,
    )

    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    return_number: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="requested",
    )

    reason: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    decision_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    completed_at: Mapped[datetime | None] = mapped_column(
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

    order = relationship("Order", back_populates="returns")
    seller_order = relationship("SellerOrder", back_populates="returns")

    items = relationship(
        "ReturnItem",
        back_populates="return_request",
        cascade="all, delete-orphan",
    )

    tracking_events = relationship(
        "ReturnTrackingEvent",
        back_populates="return_request",
        cascade="all, delete-orphan",
        order_by="ReturnTrackingEvent.event_time",
    )


class ReturnItem(Base):
    __tablename__ = "return_items"

    __table_args__ = (
        UniqueConstraint(
            "return_id",
            "shipment_item_id",
            name="uq_return_shipment_item",
        ),
        CheckConstraint(
            "quantity > 0",
            name="ck_return_item_quantity_positive",
        ),
        CheckConstraint(
            "restock_quantity >= 0",
            name="ck_return_item_restock_nonnegative",
        ),
        CheckConstraint(
            "restock_quantity <= quantity",
            name="ck_return_item_restock_lte_quantity",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    return_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("returns.id", ondelete="CASCADE"),
        nullable=False,
    )

    shipment_item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("shipment_items.id", ondelete="RESTRICT"),
        nullable=False,
    )

    quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    restock_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )

    item_condition: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    inspection_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    return_request = relationship("Return", back_populates="items")
    shipment_item = relationship("ShipmentItem")


class ReturnTrackingEvent(Base):
    __tablename__ = "return_tracking_events"

    __table_args__ = (
        Index(
            "ix_return_tracking_events_return_id",
            "return_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    return_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("returns.id", ondelete="CASCADE"),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    location: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    event_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    return_request = relationship(
        "Return",
        back_populates="tracking_events",
    )
