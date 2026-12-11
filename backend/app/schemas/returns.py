import uuid
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.pagination import PaginatedResponse


class ReturnItemCreate(BaseModel):
    shipment_item_id: uuid.UUID
    quantity: int = Field(gt=0)


class ReturnCreate(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)
    items: list[ReturnItemCreate] = Field(min_length=1)


class ReturnApproval(BaseModel):
    decision_notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class ReturnItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_item_id: uuid.UUID
    quantity: int
    item_condition: str | None
    restock_quantity: int
    inspection_notes: str | None


class ReturnResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    business_id: uuid.UUID
    order_id: uuid.UUID
    return_number: str
    status: str
    reason: str
    decision_notes: str | None
    requested_at: object
    approved_at: object | None
    items: list[ReturnItemResponse]


class ReturnItemInspection(BaseModel):
    return_item_id: uuid.UUID
    item_condition: Literal[
        "good",
        "damaged",
        "defective",
        "unusable",
    ]
    restock_quantity: int = Field(ge=0)
    inspection_notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class ReturnInspection(BaseModel):
    items: list[ReturnItemInspection] = Field(min_length=1)
    notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class ReturnStatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)
    description: str | None = Field(
        default=None,
        max_length=1000,
    )
    location: str | None = Field(
        default=None,
        max_length=255,
    )


class ReturnListResponse(PaginatedResponse[ReturnResponse]):
    pass
