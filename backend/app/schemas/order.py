from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
)

from typing import Literal

from app.schemas.pagination import PaginatedResponse


class ShippingAddress(BaseModel):

    address_line_1: str = Field(min_length=3, max_length=200)

    address_line_2: str | None = Field(
        default=None,
        max_length=200
    )

    city: str = Field(min_length=2, max_length=100)

    state: str = Field(min_length=2, max_length=100)

    postal_code: str = Field(min_length=3, max_length=20)

    country_code: str = Field(min_length=2, max_length=2)


class CheckoutRequest(BaseModel):

    customer_name: str = Field(
        min_length=2,
        max_length=150
    )

    customer_email: EmailStr

    customer_phone: str = Field(
        min_length=7,
        max_length=30
    )

    shipping_address: ShippingAddress


class OrderItemResponse(BaseModel):

    id: UUID

    product_id: UUID | None
    variant_id: UUID | None

    product_name: str
    variant_name: str
    sku: str

    quantity: int

    unit_price: Decimal
    line_total: Decimal

    model_config = ConfigDict(from_attributes=True)


class OrderResponse(BaseModel):

    id: UUID
    order_number: str

    business_id: UUID
    store_id: UUID

    customer_id: UUID | None

    customer_name: str
    customer_email: str
    customer_phone: str

    shipping_address: dict

    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    total_amount: Decimal

    status: str
    payment_status: str

    items: list[OrderItemResponse]

    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
    

class OrderStatusUpdate(BaseModel):
    status: Literal[
        "confirmed",
        "processing",
        "shipped",
        "delivered",
        "cancelled",
    ]


class OrderListResponse(PaginatedResponse[OrderResponse]):
    pass