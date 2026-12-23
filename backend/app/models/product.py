from datetime import datetime
import uuid

from sqlalchemy import (
    DateTime,
    String,
    Text,
    ForeignKey,
    UniqueConstraint,
    Index
)

from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class Product(Base):
    __tablename__ = "products"

    __table_args__ = (
        UniqueConstraint(
            "store_id",
            "slug",
            name="uq_product_store_slug"
        ),
        Index("ix_products_business_id", "business_id"),
        Index("ix_products_store_id", "store_id"),
        Index("ix_products_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False
    )

    store_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=False
    )

    name: Mapped[str] = mapped_column(
        String(200),
        nullable=False
    )

    slug: Mapped[str] = mapped_column(
        String(220),
        nullable=False
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True
    )

    brand: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True
    )

    status: Mapped[str] = mapped_column(
        String(20),
        default="draft",
        nullable=False
    )

    moderated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    moderated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    moderation_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    tax_class: Mapped[str] = mapped_column(
        String(50),
        default="standard",
        server_default="standard",
        nullable=False,
    )
    
    categories: Mapped[list["Category"]] = relationship(
    secondary="product_categories",
    back_populates="products"
    )

    media: Mapped[list["ProductMedia"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductMedia.position, ProductMedia.created_at, ProductMedia.id",
    )