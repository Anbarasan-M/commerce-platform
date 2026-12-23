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
    tax_amount: Decimal = Decimal("0.00")
    return_window_days: int | None = None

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


class CustomerShipmentItemSummary(BaseModel):
    id: UUID
    order_item_id: UUID
    quantity: int

    model_config = ConfigDict(from_attributes=True)


class CustomerShipmentSummary(BaseModel):
    """Customer-safe shipment projection without seller-private metadata."""

    id: UUID
    shipment_number: str
    status: str
    carrier: str | None = None
    shipping_method: str | None = None
    tracking_number: str | None = None
    estimated_delivery_at: datetime | None = None
    shipped_at: datetime | None = None
    delivered_at: datetime | None = None
    items: list[CustomerShipmentItemSummary] = []

    model_config = ConfigDict(from_attributes=True)


class SellerOrderResponse(BaseModel):
    id: UUID
    marketplace_order_id: UUID
    seller_order_number: str
    business_id: UUID
    store_id: UUID
    currency: str
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal
    status: str
    refund_status: str = "none"
    items: list[OrderItemResponse] = []
    shipments: list[CustomerShipmentSummary] = []
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SellerOrderDetailResponse(SellerOrderResponse):
    """Seller- and admin-only SellerOrder view including financial breakdown."""

    commission_rate: Decimal
    commission_amount: Decimal
    gateway_fee_amount: Decimal
    net_seller_amount: Decimal


class SellerOrderListResponse(PaginatedResponse[SellerOrderResponse]):
    pass


class SellerOrderDetailListResponse(PaginatedResponse[SellerOrderDetailResponse]):
    pass


class AdminPaymentSummary(BaseModel):
    id: UUID
    payment_number: str
    provider: str
    status: str
    amount: Decimal
    currency: str
    payment_method: str | None = None
    provider_order_id: str | None = None
    provider_payment_id: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminRefundSummary(BaseModel):
    id: UUID
    refund_number: str
    payment_id: UUID
    seller_order_id: UUID | None = None
    amount: Decimal
    currency: str
    status: str
    refund_type: str
    is_orphaned_capture_refund: bool
    commissionable_refund_amount: Decimal | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminSellerOrderResponse(SellerOrderDetailResponse):
    business_name: str | None = None
    business_slug: str | None = None


class AdminMarketplaceOrderSummary(BaseModel):
    id: UUID
    order_number: str
    is_guest: bool
    customer_id: UUID | None = None
    customer_name: str
    currency: str
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal
    status: str
    payment_status: str
    refund_status: str
    seller_order_count: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminMarketplaceOrderListResponse(PaginatedResponse[AdminMarketplaceOrderSummary]):
    pass


class AdminMarketplaceOrderDetailResponse(BaseModel):
    id: UUID
    order_number: str
    is_guest: bool
    customer_id: UUID | None = None
    customer_name: str
    shipping_city: str | None = None
    shipping_state: str | None = None
    shipping_country_code: str | None = None
    currency: str
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal
    status: str
    payment_status: str
    refund_status: str
    seller_orders: list[AdminSellerOrderResponse] = []
    payments: list[AdminPaymentSummary] = []
    refunds: list[AdminRefundSummary] = []
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SellerOrderStatusUpdate(BaseModel):
    status: Literal["confirmed", "processing", "cancelled"]


class MarketplaceOrderResponse(BaseModel):
    id: UUID
    order_number: str
    customer_id: UUID | None = None
    customer_name: str
    customer_email: str
    customer_phone: str
    shipping_address: dict
    currency: str
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal
    status: str
    payment_status: str
    refund_status: str
    seller_orders: list[SellerOrderResponse] = []
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MarketplaceOrderListResponse(PaginatedResponse[MarketplaceOrderResponse]):
    pass


class GuestOrderLookupRequest(BaseModel):
    order_number: str = Field(min_length=3, max_length=50)
    customer_email: EmailStr


class GuestOrderClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_number: str | None = Field(default=None, min_length=3, max_length=50)
    order_numbers: list[str] | None = Field(default=None, max_length=50)


class GuestOrderClaimRejectedItem(BaseModel):
    order_number: str
    reason: str


class GuestOrderClaimResponse(BaseModel):
    claimed: list[MarketplaceOrderResponse] = []
    already_claimed: list[MarketplaceOrderResponse] = []
    rejected: list[GuestOrderClaimRejectedItem] = []