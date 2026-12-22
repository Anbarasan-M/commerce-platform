from datetime import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

NOTIFICATION_STATUSES = (
    "pending",
    "processing",
    "sent",
    "retry_scheduled",
    "dead_lettered",
)

NOTIFICATION_CHANNELS = ("email",)


class NotificationOutbox(Base):
    """Transactional outbox for reliable asynchronous customer, seller, and admin notifications.

    Sensitive delivery material (such as raw password-reset or email-verification tokens)
    must ONLY be placed in `encrypted_secret_payload` (Fernet ciphertext) and is wiped to
    NULL immediately once the row transitions to a terminal state (`sent` or `dead_lettered`).
    """

    __tablename__ = "notification_outbox"

    __table_args__ = (
        UniqueConstraint(
            "idempotency_key",
            name="uq_notification_outbox_idempotency_key",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_notification_outbox_idempotency_non_empty",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'sent', 'retry_scheduled', 'dead_lettered')",
            name="ck_notification_outbox_status_valid",
        ),
        CheckConstraint(
            "channel IN ('email')",
            name="ck_notification_outbox_channel_valid",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_notification_outbox_attempt_non_negative",
        ),
        CheckConstraint(
            "max_attempts >= 1",
            name="ck_notification_outbox_max_attempts_positive",
        ),
        CheckConstraint(
            "status NOT IN ('sent', 'dead_lettered') OR encrypted_secret_payload IS NULL",
            name="ck_notification_outbox_secret_wiped_terminal",
        ),
        Index(
            "ix_notification_outbox_worker_due",
            "status",
            "next_retry_at",
            "locked_until",
            "created_at",
            "id",
        ),
        Index(
            "ix_notification_outbox_recipient_user_created",
            "recipient_user_id",
            "created_at",
        ),
        Index(
            "ix_notification_outbox_entity",
            "entity_type",
            "entity_id",
        ),
        Index(
            "ix_notification_outbox_event_status",
            "event_type",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
    )

    event_type: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
    )

    channel: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="email",
        server_default="email",
    )

    template_key: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
    )

    recipient_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    recipient_address: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    entity_type: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
    )

    payload: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )

    encrypted_secret_payload: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
        server_default="pending",
    )

    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default=text("5"),
    )

    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    lease_token: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )

    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    dead_lettered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_error: Mapped[str | None] = mapped_column(
        String(500),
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
