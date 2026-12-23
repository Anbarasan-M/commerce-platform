from datetime import datetime
from decimal import Decimal
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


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


class CartPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: str = Field(min_length=2, max_length=2)
    state: str | None = Field(default=None, max_length=100)

    @field_validator("country_code")
    @classmethod
    def _normalize_country(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _COUNTRY_RE.fullmatch(cleaned):
            raise ValueError("country_code must be a 2-letter ISO country code")
        return cleaned

    @field_validator("state")
    @classmethod
    def _clean_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class CartPreviewLineResponse(BaseModel):
    variant_id: UUID
    product_id: UUID
    product_name: str
    sku: str
    tax_class: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    allocated_discount: Decimal
    taxable_amount: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    tax_name: str | None = None
    tax_source: str
    fallback_used: bool


class CartPreviewSellerOrderResponse(BaseModel):
    business_id: UUID
    business_name: str
    store_id: UUID
    store_name: str
    currency: str
    subtotal: Decimal
    discount_amount: Decimal
    shipping_fee: Decimal
    tax_amount: Decimal
    estimated_total: Decimal
    shipping_source: str
    shipping_fallback_used: bool
    free_shipping_applied: bool
    free_shipping_threshold: Decimal | None = None
    tax_source: str
    tax_fallback_used: bool
    items: list[CartPreviewLineResponse] = []


class CartPreviewResponse(BaseModel):
    is_preview: bool = True
    currency: str
    country_code: str | None = None
    region: str | None = None
    subtotal: Decimal
    discount_amount: Decimal
    shipping_fee: Decimal
    tax_amount: Decimal
    estimated_total: Decimal
    shipping_fallback_used: bool
    tax_fallback_used: bool
    seller_orders: list[CartPreviewSellerOrderResponse] = []