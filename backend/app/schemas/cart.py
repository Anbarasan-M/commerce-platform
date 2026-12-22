from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CartCreate(BaseModel):
    pass


class CartMergeRequest(BaseModel):
    guest_session_id: UUID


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
    product_id: UUID | None = None
    product_name: str | None = None
    variant_name: str | None = None
    sku: str | None = None
    business_name: str | None = None
    business_slug: str | None = None
    store_name: str | None = None
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    available_quantity: int | None = None
    is_available: bool = True
    unavailable_reason: str | None = None
    price_changed: bool = False
    current_unit_price: Decimal | None = None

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


class CartMergeWarning(BaseModel):
    variant_id: UUID
    reason: str
    requested_quantity: int
    applied_quantity: int = 0


class CartMergeResponse(CartResponse):
    merged_items: int = 0
    price_refreshed_items: int = 0
    skipped_items: list[CartMergeWarning] = []