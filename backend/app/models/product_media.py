from datetime import datetime
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class ProductMedia(Base):
    """
    URL-backed product and optional variant media record.

    Future storage migration path:
      Add nullable object-storage metadata columns (storage_provider, storage_key,
      content_type, byte_size, checksum) alongside image_url so presigned S3/GCS/CDN
      uploads can coexist seamlessly with existing URL-backed rows.
    """

    __tablename__ = "product_media"

    __table_args__ = (
        CheckConstraint(
            "position >= 0",
            name="ck_product_media_position_non_negative",
        ),
        CheckConstraint(
            "length(trim(image_url)) > 0",
            name="ck_product_media_url_non_empty",
        ),
        Index(
            "ix_product_media_product_pos",
            "product_id",
            "position",
            "created_at",
        ),
        Index("ix_product_media_variant_id", "variant_id"),
        Index(
            "uq_product_media_primary_product",
            "product_id",
            unique=True,
            postgresql_where=text("variant_id IS NULL AND is_primary = true"),
            sqlite_where=text("variant_id IS NULL AND is_primary = 1"),
        ),
        Index(
            "uq_product_media_primary_variant",
            "variant_id",
            unique=True,
            postgresql_where=text("variant_id IS NOT NULL AND is_primary = true"),
            sqlite_where=text("variant_id IS NOT NULL AND is_primary = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
    )

    variant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("product_variants.id", ondelete="CASCADE"),
        nullable=True,
    )

    image_url: Mapped[str] = mapped_column(
        String(1000),
        nullable=False,
    )

    alt_text: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    position: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    product = relationship("Product", back_populates="media")
    variant = relationship("ProductVariant", back_populates="media")
