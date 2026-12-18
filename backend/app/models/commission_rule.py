from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class CommissionRule(Base):
    """
    Configurable marketplace commission rate.

    business_id IS NULL defines the platform default rate;
    business_id IS NOT NULL defines a seller-specific override.
    Commissionable base = max(0.00, SellerOrder.subtotal - SellerOrder.discount_amount)
    calculated with Decimal ROUND_HALF_UP.
    """

    __tablename__ = "commission_rules"

    __table_args__ = (
        CheckConstraint(
            "rate >= 0 AND rate <= 1",
            name="ck_commission_rule_rate_range",
        ),
        Index(
            "ix_commission_rules_active_default",
            "is_active",
            unique=True,
            postgresql_where=text("business_id IS NULL AND is_active IS TRUE"),
            sqlite_where=text("business_id IS NULL AND is_active = 1"),
        ),
        Index(
            "ix_commission_rules_active_business",
            "business_id",
            unique=True,
            postgresql_where=text("business_id IS NOT NULL AND is_active IS TRUE"),
            sqlite_where=text("business_id IS NOT NULL AND is_active = 1"),
        ),
        Index("ix_commission_rules_business_id", "business_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    business_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=True,
    )

    rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 4),
        nullable=False,
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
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

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
