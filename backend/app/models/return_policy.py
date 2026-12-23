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
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

RETURN_POLICY_SCOPES = ("product", "category", "seller", "platform")


class ReturnPolicy(Base):
    """Configurable return-window policy with strict scope precedence:
    product -> category -> seller -> platform.
    """

    __tablename__ = "return_policies"

    __table_args__ = (
        CheckConstraint(
            "scope IN ('product', 'category', 'seller', 'platform')",
            name="ck_return_policies_scope_valid",
        ),
        CheckConstraint(
            "return_window_days >= 0",
            name="ck_return_policies_window_non_negative",
        ),
        CheckConstraint(
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
            name="ck_return_policies_effective_range",
        ),
        CheckConstraint(
            "(scope = 'product' AND product_id IS NOT NULL AND category_id IS NULL AND business_id IS NULL) OR "
            "(scope = 'category' AND category_id IS NOT NULL AND product_id IS NULL AND business_id IS NULL) OR "
            "(scope = 'seller' AND business_id IS NOT NULL AND product_id IS NULL AND category_id IS NULL) OR "
            "(scope = 'platform' AND business_id IS NULL AND category_id IS NULL AND product_id IS NULL)",
            name="ck_return_policies_scope_fk_invariant",
        ),
        Index(
            "ix_return_policies_lookup",
            "scope",
            "is_active",
            "product_id",
            "category_id",
            "business_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    scope: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    business_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=True,
    )

    category_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("categories.id", ondelete="CASCADE"),
        nullable=True,
    )

    product_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=True,
    )

    return_window_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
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

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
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
