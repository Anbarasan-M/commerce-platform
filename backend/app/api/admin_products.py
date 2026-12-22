from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.admin_product import (
    AdminProductDelistRequest,
    AdminProductDetailResponse,
    AdminProductListResponse,
    AdminProductRestoreRequest,
)
from app.services.admin_product_service import (
    AdminProductNotFoundError,
    AdminProductStateConflictError,
    delist_product_for_admin,
    get_product_detail_for_admin,
    list_products_for_admin,
    restore_product_for_admin,
)

router = APIRouter(
    prefix="/admin/products",
    tags=["Marketplace Admin - Products"],
)


def _http_error_for_moderation_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    if isinstance(exc, AdminProductNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    if isinstance(exc, AdminProductStateConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.get("", response_model=AdminProductListResponse)
def list_admin_products(
    business_id: UUID | None = Query(default=None),
    store_id: UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    sort_by: Literal["name", "status", "brand", "slug"] = "name",
    sort_order: Literal["asc", "desc"] = "asc",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List products across all sellers for marketplace moderation."""
    try:
        return list_products_for_admin(
            db,
            business_id=business_id,
            store_id=store_id,
            status=status_filter,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise _http_error_for_moderation_exc(exc)


@router.get("/{product_id}", response_model=AdminProductDetailResponse)
def get_admin_product_detail(
    product_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Inspect a product's details, seller metadata, variants, media, and moderation history."""
    try:
        return get_product_detail_for_admin(db, product_id)
    except AdminProductNotFoundError as exc:
        raise _http_error_for_moderation_exc(exc)


@router.post("/{product_id}/delist", response_model=AdminProductDetailResponse)
def delist_admin_product(
    product_id: UUID,
    payload: AdminProductDelistRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Delist an active or draft product from public discovery and purchasing."""
    try:
        return delist_product_for_admin(
            db,
            product_id=product_id,
            reason=payload.reason,
            actor_user=current_user,
        )
    except (
        AdminProductNotFoundError,
        AdminProductStateConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_moderation_exc(exc)


@router.post("/{product_id}/restore", response_model=AdminProductDetailResponse)
def restore_admin_product(
    product_id: UUID,
    payload: AdminProductRestoreRequest | None = None,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Restore a delisted product to draft or eligible active status."""
    req = payload or AdminProductRestoreRequest()
    try:
        return restore_product_for_admin(
            db,
            product_id=product_id,
            target_status=req.target_status,
            reason=req.reason,
            actor_user=current_user,
        )
    except (
        PermissionError,
        AdminProductNotFoundError,
        AdminProductStateConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_moderation_exc(exc)
