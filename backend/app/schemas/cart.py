from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CartCreate(BaseModel):
    pass


class CartItemCreate(BaseModel):

    variant_id: UUID

    quantity: int = Field(
        ge=1,
        le=1000
    )


class CartItemUpdate(BaseModel):

    quantity: int = Field(
        ge=1,
        le=1000
    )


class CartItemResponse(BaseModel):

    id: UUID
    variant_id: UUID
    business_id: UUID | None = None
    store_id: UUID | None = None
    quantity: int
    unit_price: Decimal
    line_total: Decimal

    model_config = ConfigDict(from_attributes=True)


class CartResponse(BaseModel):

    id: UUID

    business_id: UUID | None = None
    store_id: UUID | None = None

    customer_id: UUID | None
    session_id: UUID

    status: str
    currency: str = "INR"
    expires_at: datetime

    items: list[CartItemResponse]

    subtotal: Decimal

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)