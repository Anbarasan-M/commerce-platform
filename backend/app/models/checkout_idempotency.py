from datetime import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class CheckoutIdempotencyKey(Base):
    """PostgreSQL-backed idempotency record mapping (scope_key, idempotency_key) -> parent Order."""

    __tablename__ = "checkout_idempotency_keys"

    __table_args__ = (
        UniqueConstraint(
            "scope_key",
            "idempotency_key",
            name="uq_checkout_idempotency_scope_key",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_checkout_idempotency_key_non_empty",
        ),
        Index("ix_checkout_idempotency_order_id", "order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    scope_key: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )

    request_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
