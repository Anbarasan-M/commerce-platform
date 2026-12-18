from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.schemas.category import CategoryResponse
from app.schemas.marketplace_catalog import (
    MarketplaceProductListResponse,
    MarketplaceProductResponse,
    MarketplaceStoreSummary,
)
from app.services.category_service import get_business_categories
from app.services.marketplace_catalog_service import (
    get_marketplace_product,
    get_marketplace_store_by_slug,
    list_marketplace_products,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Catalog"],
)


@router.get("/categories", response_model=list[CategoryResponse])
def list_marketplace_categories(db: Session = Depends(get_db)):
    """Publicly list global marketplace categories."""
    return get_business_categories(db=db, business_id=None)


@router.get("/products", response_model=MarketplaceProductListResponse)
def discover_marketplace_products(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = None,
    category_id: UUID | None = None,
    business_id: UUID | None = None,
    store_slug: str | None = None,
    min_price: Decimal | None = Query(default=None, ge=0),
    max_price: Decimal | None = Query(default=None, ge=0),
    sort_by: Literal["name", "brand"] = "name",
    sort_order: Literal["asc", "desc"] = "asc",
    db: Session = Depends(get_db),
):
    """Discover active products across all approved marketplace sellers."""
    try:
        return list_marketplace_products(
            db,
            page=page,
            page_size=page_size,
            search=search,
            category_id=category_id,
            business_id=business_id,
            store_slug=store_slug,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/products/{product_id}", response_model=MarketplaceProductResponse)
def get_public_product(
    product_id: UUID,
    db: Session = Depends(get_db),
):
    """Get public product details for an approved seller's active product."""
    try:
        return get_marketplace_product(db, product_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


@router.get("/stores/{slug}", response_model=MarketplaceStoreSummary)
def get_public_store(
    slug: str,
    db: Session = Depends(get_db),
):
    """Get public storefront metadata for an approved seller."""
    try:
        return get_marketplace_store_by_slug(db, slug)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
