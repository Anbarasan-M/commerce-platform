from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.refund import GuestRefundLookupRequest, RefundListResponse
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.refund_service import (
    list_customer_order_refunds,
    lookup_guest_order_refunds,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Refunds"],
)


@router.get("/orders/{order_id}/refunds", response_model=RefundListResponse)
def list_my_marketplace_order_refunds(
    order_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_at", "updated_at", "amount", "status", "refund_type"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Read-only refund history for a marketplace order owned by the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return list_customer_order_refunds(
            db,
            customer_id=customer.id,
            order_id=order_id,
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


@router.post(
    "/orders/guest/{order_number}/refunds/lookup",
    response_model=RefundListResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def guest_order_refunds_lookup(
    order_number: str,
    payload: GuestRefundLookupRequest,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_at", "updated_at", "amount", "status", "refund_type"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
):
    """Read-only guest refund lookup verified by order_number + normalized email."""
    try:
        return lookup_guest_order_refunds(
            db,
            order_number=order_number,
            customer_email=str(payload.customer_email),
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
