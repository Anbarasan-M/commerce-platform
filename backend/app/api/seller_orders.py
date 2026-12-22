from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_business_membership, require_business_role
from app.database.dependencies import get_db
from app.models.business_membership import BusinessMembership
from app.schemas.order import (
    SellerOrderDetailListResponse,
    SellerOrderDetailResponse,
    SellerOrderStatusUpdate,
)
from app.schemas.refund import RefundListResponse
from app.services.marketplace_order_service import (
    get_seller_order_by_id,
    list_seller_orders,
    update_seller_order_status,
)
from app.services.refund_service import list_seller_order_refunds

router = APIRouter(
    prefix="/businesses",
    tags=["Seller Orders"],
)


@router.get(
    "/{business_id}/seller-orders",
    response_model=SellerOrderDetailListResponse,
)
def list_business_seller_orders(
    business_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """List SellerOrders isolated to the authenticated seller business."""
    return list_seller_orders(
        db,
        business_id=membership.business_id,
        status=status_filter,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{business_id}/seller-orders/{seller_order_id}",
    response_model=SellerOrderDetailResponse,
)
def get_business_seller_order(
    business_id: UUID,
    seller_order_id: UUID,
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """Get a single SellerOrder belonging to this seller business."""
    try:
        return get_seller_order_by_id(
            db,
            business_id=membership.business_id,
            seller_order_id=seller_order_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


@router.patch(
    "/{business_id}/seller-orders/{seller_order_id}/status",
    response_model=SellerOrderDetailResponse,
)
def change_seller_order_status(
    business_id: UUID,
    seller_order_id: UUID,
    payload: SellerOrderStatusUpdate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
    db: Session = Depends(get_db),
):
    """Transition a SellerOrder status (confirmed, processing, cancelled)."""
    try:
        return update_seller_order_status(
            db,
            business_id=membership.business_id,
            seller_order_id=seller_order_id,
            new_status=payload.status,
        )
    except ValueError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.get(
    "/{business_id}/seller-orders/{seller_order_id}/refunds",
    response_model=RefundListResponse,
)
def list_business_seller_order_refunds(
    business_id: UUID,
    seller_order_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_at", "updated_at", "amount", "status", "refund_type"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """Read-only refund history scoped to one SellerOrder owned by the seller business."""
    try:
        return list_seller_order_refunds(
            db,
            business_id=membership.business_id,
            seller_order_id=seller_order_id,
            status=status_filter,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
