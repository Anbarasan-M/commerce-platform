from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import (
    get_active_store,
    get_current_business_membership,
    require_business_role,
)
from app.database.dependencies import get_db
from app.models.business_membership import BusinessMembership
from app.models.store import Store
from app.schemas.product_media import (
    ProductMediaCreate,
    ProductMediaReorderRequest,
    ProductMediaResponse,
    ProductMediaUpdate,
)
from app.services.product_media_service import (
    ProductMediaConflictError,
    ProductMediaNotFoundError,
    add_product_media,
    delete_product_media,
    list_product_media,
    reorder_product_media,
    update_product_media,
)

router = APIRouter(
    prefix="/businesses",
    tags=["Product Media"],
)


def _http_error_for_media_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, ProductMediaNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    if isinstance(exc, ProductMediaConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.post(
    "/{business_id}/stores/{store_id}/products/{product_id}/media",
    response_model=ProductMediaResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_media(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    payload: ProductMediaCreate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Add a URL-based image to a seller's product or optional variant."""
    try:
        return add_product_media(
            db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            payload=payload,
        )
    except (
        ProductMediaNotFoundError,
        ProductMediaConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_media_exc(exc)


@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}/media",
    response_model=list[ProductMediaResponse],
)
def list_media(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID | None = Query(default=None),
    membership: BusinessMembership = Depends(get_current_business_membership),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """List media items for a seller's product in deterministic display order."""
    try:
        return list_product_media(
            db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            variant_id=variant_id,
        )
    except (ProductMediaNotFoundError, ValueError) as exc:
        raise _http_error_for_media_exc(exc)


@router.put(
    "/{business_id}/stores/{store_id}/products/{product_id}/media/reorder",
    response_model=list[ProductMediaResponse],
)
def reorder_media(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    payload: ProductMediaReorderRequest,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Atomically reorder display positions for a product's media items."""
    try:
        return reorder_product_media(
            db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            ordered_ids=payload.ordered_ids,
        )
    except (ProductMediaNotFoundError, ValueError) as exc:
        raise _http_error_for_media_exc(exc)


@router.patch(
    "/{business_id}/stores/{store_id}/products/{product_id}/media/{media_id}",
    response_model=ProductMediaResponse,
)
def patch_media(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    media_id: UUID,
    payload: ProductMediaUpdate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Update a media item's URL, alt text, position, variant association, or primary flag."""
    try:
        return update_product_media(
            db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            media_id=media_id,
            payload=payload,
        )
    except (
        ProductMediaNotFoundError,
        ProductMediaConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_media_exc(exc)


@router.delete(
    "/{business_id}/stores/{store_id}/products/{product_id}/media/{media_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def remove_media(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    media_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Delete a media item owned by the seller's product."""
    try:
        delete_product_media(
            db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            media_id=media_id,
        )
    except (ProductMediaNotFoundError, ValueError) as exc:
        raise _http_error_for_media_exc(exc)
