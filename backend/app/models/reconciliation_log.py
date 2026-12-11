import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    String,
    DateTime,
    Text,
    Index,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class ReconciliationLog(Base):
    __tablename__ = "reconciliation_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    entity_type: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )

    provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    local_status_before: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    local_status_after: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    gateway_status: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )

    outcome: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        Index(
            "ix_reconciliation_logs_entity",
            "entity_type",
            "entity_id",
        ),
        Index(
            "ix_reconciliation_logs_outcome",
            "outcome",
        ),
        Index(
            "ix_reconciliation_logs_created_at",
            "created_at",
        ),
    )
