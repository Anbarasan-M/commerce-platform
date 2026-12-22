import uuid

from sqlalchemy import (
    CheckConstraint,
    String,
    ForeignKey,
    Numeric,
    JSON,
    UniqueConstraint,
    Index
)

from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

from decimal import Decimal


class ProductVariant(Base):

    __tablename__ = "product_variants"

    __table_args__ = (
        CheckConstraint(
            "price >= 0",
            name="ck_product_variant_price_non_negative",
        ),
        UniqueConstraint(
            "product_id",
            "sku",
            name="uq_product_variant_sku"
        ),
        Index(
            "ix_product_variants_product_id",
            "product_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False
    )

    name: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    sku: Mapped[str] = mapped_column(
        String(100),
        nullable=False
    )

    price: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False
    )

    compare_at_price: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True
    )

    attributes: Mapped[dict] = mapped_column(
        JSON,
        default=dict,
        nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(20),
        default="active",
        nullable=False
    )

    media: Mapped[list["ProductMedia"]] = relationship(
        back_populates="variant",
        cascade="all, delete-orphan",
        order_by="ProductMedia.position, ProductMedia.created_at, ProductMedia.id",
    )