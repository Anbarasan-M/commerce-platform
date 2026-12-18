import uuid

from sqlalchemy import (
    String,
    Text,
    ForeignKey,
    UniqueConstraint,
    Index,
    text,
)

from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class Category(Base):
    __tablename__ = "categories"

    __table_args__ = (
        UniqueConstraint(
            "business_id",
            "slug",
            name="uq_category_business_slug"
        ),
        Index("ix_categories_business_id", "business_id"),
        Index(
            "ix_categories_global_slug",
            "slug",
            unique=True,
            postgresql_where=text("business_id IS NULL"),
            sqlite_where=text("business_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    business_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=True
    )

    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("categories.id", ondelete="RESTRICT"),
        nullable=True
    )

    name: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    slug: Mapped[str] = mapped_column(
        String(170),
        nullable=False
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True
    )

    status: Mapped[str] = mapped_column(
        String(20),
        default="active",
        nullable=False
    )
    
    products: Mapped[list["Product"]] = relationship(
    secondary="product_categories",
    back_populates="categories"
    )

    parent: Mapped["Category | None"] = relationship(
        remote_side="Category.id",
        back_populates="children"
    )

    children: Mapped[list["Category"]] = relationship(
        back_populates="parent"
    )