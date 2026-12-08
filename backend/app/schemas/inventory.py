from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class InventoryAdjustmentCreate(BaseModel):

    quantity_change: int = Field(
        ...,
        description="Positive number adds stock; negative number removes stock"
    )

    reason: str = Field(
        ...,
        min_length=3,
        max_length=255
    )

    @field_validator("quantity_change")
    @classmethod
    def validate_quantity_change_nonzero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("quantity_change cannot be 0")
        return value


class InventoryResponse(BaseModel):

    id: UUID | None
    variant_id: UUID

    quantity_on_hand: int
    reserved_quantity: int
    available_quantity: int


class InventoryMovementResponse(BaseModel):

    id: UUID
    inventory_id: UUID

    movement_type: str
    quantity_change: int
    quantity_after: int
    reason: str

    created_at: datetime

    model_config = ConfigDict(from_attributes=True)