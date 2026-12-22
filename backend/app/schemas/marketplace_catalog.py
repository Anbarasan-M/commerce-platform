from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel

from app.schemas.pagination import PaginatedResponse


class MarketplaceStoreSummary(BaseModel):
    id: UUID
    business_id: UUID
    name: str
    slug: str
    description: str | None = None
    logo_url: str | None = None
    banner_url: str | None = None


class MarketplaceCategorySummary(BaseModel):
    id: UUID
    name: str
    slug: str
    parent_id: UUID | None = None


class MarketplaceMediaSummary(BaseModel):
    id: UUID
    variant_id: UUID | None = None
    image_url: str
    alt_text: str | None = None
    position: int
    is_primary: bool


class MarketplaceVariantSummary(BaseModel):
    id: UUID
    name: str
    sku: str
    price: Decimal
    compare_at_price: Decimal | None = None
    attributes: dict
    available_quantity: int
    media: list[MarketplaceMediaSummary] = []


class MarketplaceProductResponse(BaseModel):
    id: UUID
    business_id: UUID
    store_id: UUID
    store_name: str
    store_slug: str
    currency: str
    name: str
    slug: str
    description: str | None = None
    brand: str | None = None
    primary_image_url: str | None = None
    media: list[MarketplaceMediaSummary] = []
    categories: list[MarketplaceCategorySummary] = []
    variants: list[MarketplaceVariantSummary] = []


class MarketplaceProductListResponse(PaginatedResponse[MarketplaceProductResponse]):
    pass
