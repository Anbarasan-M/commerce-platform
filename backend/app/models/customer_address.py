from datetime import datetime
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class CustomerAddress(Base):
    """Saved customer shipping/billing address book (independent of historical order snapshots)."""

    __tablename__ = "customer_addresses"

    __table_args__ = (
        CheckConstraint(
            "length(country_code) = 2 AND country_code = upper(country_code)",
            name="ck_customer_addresses_country_code_iso",
        ),
        Index("ix_customer_addresses_customer_id", "customer_id"),
        Index(
            "uq_customer_address_default_shipping",
            "customer_id",
            unique=True,
            postgresql_where=text("is_default_shipping IS TRUE"),
            sqlite_where=text("is_default_shipping = 1"),
        ),
        Index(
            "uq_customer_address_default_billing",
            "customer_id",
            unique=True,
            postgresql_where=text("is_default_billing IS TRUE"),
            sqlite_where=text("is_default_billing = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=False,
    )

    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    phone_number: Mapped[str] = mapped_column(String(30), nullable=False)
    address_line_1: Mapped[str] = mapped_column(String(200), nullable=False)
    address_line_2: Mapped[str | None] = mapped_column(String(200), nullable=True)
    landmark: Mapped[str | None] = mapped_column(String(200), nullable=True)
    city: Mapped[str] = mapped_column(String(100), nullable=False)
    state_province: Mapped[str] = mapped_column(String(100), nullable=False)
    postal_code: Mapped[str] = mapped_column(String(20), nullable=False)
    country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    address_label: Mapped[str | None] = mapped_column(String(50), nullable=True)

    is_default_shipping: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    is_default_billing: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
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
