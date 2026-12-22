from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.order import (
    AdminMarketplaceOrderDetailResponse,
    AdminMarketplaceOrderListResponse,
)
from app.services.admin_order_service import (
    AdminOrderNotFoundError,
    get_marketplace_order_for_admin,
    list_marketplace_orders_for_admin,
)

router = APIRouter(
    prefix="/admin/orders",
    tags=["Marketplace Admin - Orders"],
)


@router.get("", response_model=AdminMarketplaceOrderListResponse)
def list_admin_marketplace_orders(
    status_filter: str | None = Query(default=None, alias="status"),
    payment_status: str | None = Query(default=None),
    refund_status: str | None = Query(default=None),
    order_number: str | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    sort_by: Literal[
        "created_at",
        "updated_at",
        "total_amount",
        "status",
        "payment_status",
        "order_number",
    ] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Read-only list of parent marketplace orders for marketplace administration."""
    try:
        return list_marketplace_orders_for_admin(
            db,
            status=status_filter,
            payment_status=payment_status,
            refund_status=refund_status,
            order_number=order_number,
            date_from=date_from,
            date_to=date_to,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/{order_id}", response_model=AdminMarketplaceOrderDetailResponse)
def get_admin_marketplace_order(
    order_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Read-only detail view of a parent marketplace order with SellerOrder financial breakdowns."""
    try:
        return get_marketplace_order_for_admin(db, order_id)
    except AdminOrderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
