from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from app.schemas.marketplace_catalog import MarketplaceMediaSummary
from app.schemas.pagination import PaginatedResponse
from app.schemas.product import CategoryResponse


def _ensure_utc_datetime(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


UtcDateTime = Annotated[datetime, BeforeValidator(_ensure_utc_datetime)]


class AdminProductDelistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 3:
            raise ValueError("reason must be at least 3 non-whitespace characters")
        return cleaned


class AdminProductRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_status: Literal["draft", "active"] = "draft"
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class AdminProductVariantSummary(BaseModel):
    id: UUID
    name: str
    sku: str
    price: Decimal
    compare_at_price: Decimal | None = None
    status: str
    quantity_on_hand: int = 0
    reserved_quantity: int = 0
    available_quantity: int = 0
    media: list[MarketplaceMediaSummary] = []


class AdminProductSummaryResponse(BaseModel):
    id: UUID
    business_id: UUID
    business_name: str
    business_slug: str
    business_status: str
    business_approval_status: str
    store_id: UUID
    store_name: str
    store_slug: str
    store_status: str
    name: str
    slug: str
    brand: str | None = None
    status: str
    primary_image_url: str | None = None
    media_count: int = 0
    variant_count: int = 0
    moderated_by_user_id: UUID | None = None
    moderated_at: UtcDateTime | None = None
    moderation_reason: str | None = None


class AdminProductListResponse(PaginatedResponse[AdminProductSummaryResponse]):
    pass


class AdminProductDetailResponse(AdminProductSummaryResponse):
    description: str | None = None
    categories: list[CategoryResponse] = []
    media: list[MarketplaceMediaSummary] = []
    variants: list[AdminProductVariantSummary] = []
