import uuid

from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.pagination import PaginatedResponse


# Shipment Items

class ShipmentItemCreate(BaseModel):
    order_item_id: uuid.UUID
    quantity: int = Field(gt=0)


class ShipmentItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_item_id: uuid.UUID
    quantity: int


# Shipment Creation

class ShipmentCreate(BaseModel):
    items: list[ShipmentItemCreate] = Field(min_length=1)

    carrier: str | None = Field(default=None, max_length=100)
    shipping_method: str | None = Field(default=None, max_length=50)

    tracking_number: str | None = Field(default=None, max_length=100)

    estimated_delivery_at: datetime | None = None


# Tracking Events

class ShipmentTrackingEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    description: str | None
    location: str | None
    event_time: datetime


# Shipment Response

class ShipmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    business_id: uuid.UUID
    order_id: uuid.UUID
    seller_order_id: uuid.UUID | None = None

    shipment_number: str
    tracking_number: str | None

    carrier: str | None
    shipping_method: str | None

    status: str

    shipping_address: dict

    estimated_delivery_at: datetime | None
    shipped_at: datetime | None
    delivered_at: datetime | None

    created_at: datetime
    updated_at: datetime

    items: list[ShipmentItemResponse]


class ShipmentDetailResponse(ShipmentResponse):
    tracking_events: list[ShipmentTrackingEventResponse]


# Shipment Status Update

class ShipmentStatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)
    description: str | None = None
    location: str | None = None


class ShipmentCancelRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class ShipmentListResponse(PaginatedResponse[ShipmentResponse]):
    pass