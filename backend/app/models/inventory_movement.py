import uuid

from sqlalchemy import (
    Uuid,
    Integer,
    String,
    ForeignKey,
    DateTime,
    CheckConstraint,
    Index,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class InventoryMovement(Base):

    __tablename__ = "inventory_movements"

    __table_args__ = (
        CheckConstraint(
            "quantity_change != 0",
            name="ck_inventory_movement_nonzero"
        ),
        CheckConstraint(
            "quantity_after >= 0",
            name="ck_inventory_movement_quantity_after"
        ),
        Index(
            "ix_inventory_movements_inventory_created",
            "inventory_id",
            "created_at"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    inventory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("inventories.id", ondelete="CASCADE"),
        nullable=False
    )

    movement_type: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="adjustment"
    )

    quantity_change: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )

    quantity_after: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )

    reason: Mapped[str] = mapped_column(
        String(255),
        nullable=False
    )

    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )