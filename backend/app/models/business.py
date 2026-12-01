import uuid

from sqlalchemy import String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    name: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    slug: Mapped[str] = mapped_column(
        String(150),
        unique=True,
        nullable=False,
        index=True
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True
    )

    business_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False
    )

    country_code: Mapped[str] = mapped_column(
        String(2),
        nullable=False,
        default="IN"
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR"
    )

    timezone: Mapped[str] = mapped_column(
        String(50),
    nullable=False,
        default="Asia/Kolkata"
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="active"
    )