from datetime import datetime
import uuid
from typing import Literal
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.schemas.pagination import PaginatedResponse


class ReturnItemCreate(BaseModel):
    shipment_item_id: uuid.UUID
    quantity: int = Field(gt=0)


class ReturnCreate(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)
    items: list[ReturnItemCreate] = Field(min_length=1)


class GuestReturnCreate(ReturnCreate):
    customer_email: EmailStr


class GuestReturnListLookupRequest(BaseModel):
    order_number: str = Field(min_length=3, max_length=50)
    customer_email: EmailStr
    seller_order_id: uuid.UUID | None = None
    status: str | None = Field(default=None, max_length=30)


class GuestReturnLookupByOrderRequest(BaseModel):
    customer_email: EmailStr
    order_number: str | None = Field(default=None, min_length=3, max_length=50)
    seller_order_id: uuid.UUID | None = None
    status: str | None = Field(default=None, max_length=30)


class ReturnCancelRequest(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class GuestReturnCancelRequest(BaseModel):
    customer_email: EmailStr
    order_number: str | None = Field(default=None, min_length=3, max_length=50)
    note: str | None = Field(default=None, max_length=1000)


class ReturnApproval(BaseModel):
    decision_notes: str | None = Field(
        default=None,
        max_length=1000,
    )


class ReturnTrackingEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    description: str | None
    location: str | None
    event_time: datetime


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
    seller_order_id: uuid.UUID | None = None
    requested_by_user_id: uuid.UUID | None = None
    return_number: str
    status: str
    reason: str
    decision_notes: str | None
    requested_at: object
    approved_at: object | None
    received_at: object | None = None
    completed_at: object | None = None
    items: list[ReturnItemResponse]
    tracking_events: list[ReturnTrackingEventResponse] = []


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
