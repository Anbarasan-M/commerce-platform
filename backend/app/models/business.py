from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class Business(Base):
    __tablename__ = "businesses"

    __table_args__ = (
        CheckConstraint(
            "approval_status IN ('pending', 'approved', 'suspended', 'rejected')",
            name="ck_business_approval_status_valid",
        ),
        CheckConstraint(
            "default_commission_rate IS NULL OR (default_commission_rate >= 0 AND default_commission_rate <= 1)",
            name="ck_business_commission_rate_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    name: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    slug: Mapped[str] = mapped_column(
        String(150),
        unique=True,
        nullable=False,
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True
    )

    business_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False
    )

    country_code: Mapped[str] = mapped_column(
        String(2),
        nullable=False,
        default="IN"
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR"
    )

    timezone: Mapped[str] = mapped_column(
        String(50),
    nullable=False,
        default="Asia/Kolkata"
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="active"
    )

    approval_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
    )

    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    rejection_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    default_commission_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(5, 4),
        nullable=True,
    )