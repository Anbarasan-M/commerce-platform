from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class TaxRule(Base):
    """Configurable tax-rate rule foundation (not claimed full legal/GST filing compliance)."""

    __tablename__ = "tax_rules"

    __table_args__ = (
        CheckConstraint(
            "rate >= 0 AND rate <= 1",
            name="ck_tax_rules_rate_range",
        ),
        CheckConstraint(
            "length(trim(tax_class)) > 0",
            name="ck_tax_rules_tax_class_non_empty",
        ),
        CheckConstraint(
            "length(trim(tax_name)) > 0",
            name="ck_tax_rules_tax_name_non_empty",
        ),
        CheckConstraint(
            "country_code IS NULL OR (length(country_code) = 2 AND country_code = upper(country_code))",
            name="ck_tax_rules_country_code_iso",
        ),
        CheckConstraint(
            "currency IS NULL OR (length(currency) = 3 AND currency = upper(currency))",
            name="ck_tax_rules_currency_iso",
        ),
        CheckConstraint(
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
            name="ck_tax_rules_effective_range",
        ),
        Index(
            "ix_tax_rules_lookup",
            "tax_class",
            "country_code",
            "region",
            "currency",
            "is_active",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    country_code: Mapped[str | None] = mapped_column(
        String(2),
        nullable=True,
    )

    region: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    tax_class: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="standard",
        server_default="standard",
    )

    tax_name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    rate: Mapped[Decimal] = mapped_column(
        Numeric(6, 4),
        nullable=False,
    )

    currency: Mapped[str | None] = mapped_column(
        String(3),
        nullable=True,
    )

    priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    effective_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    effective_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
