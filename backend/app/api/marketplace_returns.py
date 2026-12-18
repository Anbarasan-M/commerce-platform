from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.order import Order
from app.models.user import User
from app.schemas.order import GuestOrderLookupRequest
from app.schemas.returns import (
    GuestReturnCancelRequest,
    GuestReturnCreate,
    GuestReturnLookupByOrderRequest,
    ReturnCancelRequest,
    ReturnCreate,
    ReturnListResponse,
    ReturnResponse,
)
from app.schemas.shipment import ShipmentDetailResponse
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.return_service import (
    cancel_customer_return,
    cancel_guest_marketplace_return,
    create_guest_marketplace_return,
    create_marketplace_return,
    get_customer_return_by_id,
    get_guest_return_by_id,
    list_customer_order_shipments,
    list_customer_returns,
    list_guest_order_shipments,
    list_guest_returns,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Returns"],
)


def _http_error_for_value_error(exc: ValueError) -> HTTPException:
    msg = str(exc)
    lower = msg.lower()
    if "not found" in lower:
        code = status.HTTP_404_NOT_FOUND
    elif "registered customer orders" in lower:
        code = status.HTTP_403_FORBIDDEN
    else:
        code = status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=msg)


def _ensure_matching_order_number(path_order_number: str, body_order_number: str | None) -> None:
    if (
        body_order_number is not None
        and body_order_number.strip().upper() != path_order_number.strip().upper()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order number mismatch",
        )


# ---------------------------------------------------------
# Authenticated Customer Return APIs
# ---------------------------------------------------------


@router.get(
    "/orders/{order_id}/shipments",
    response_model=list[ShipmentDetailResponse],
)
def get_my_marketplace_order_shipments(
    order_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """List shipments and delivered shipment items for the authenticated customer's order."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return list_customer_order_shipments(
            db,
            customer_id=customer.id,
            order_id=order_id,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/{order_id}/seller-orders/{seller_order_id}/returns",
    response_model=ReturnResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_my_marketplace_return(
    order_id: UUID,
    seller_order_id: UUID,
    payload: ReturnCreate,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Request a return for delivered items within a single SellerOrder owned by the customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return create_marketplace_return(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            customer_id=customer.id,
            requested_by_user_id=current_user.id,
            return_data=payload,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.get(
    "/orders/{order_id}/returns",
    response_model=ReturnListResponse,
)
def list_my_order_returns(
    order_id: UUID,
    seller_order_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """List returns belonging to one marketplace order owned by the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    owned_order = db.execute(
        select(Order.id).where(
            Order.id == order_id,
            Order.customer_id == customer.id,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if owned_order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )
    try:
        return list_customer_returns(
            db,
            customer_id=customer.id,
            order_id=order_id,
            seller_order_id=seller_order_id,
            status=status_filter,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.get("/returns", response_model=ReturnListResponse)
def list_my_returns(
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """List all marketplace returns owned by the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return list_customer_returns(
            db,
            customer_id=customer.id,
            order_id=order_id,
            seller_order_id=seller_order_id,
            status=status_filter,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.get("/returns/{return_id}", response_model=ReturnResponse)
def get_my_return(
    return_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Retrieve a single marketplace return owned by the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return get_customer_return_by_id(
            db,
            customer_id=customer.id,
            return_id=return_id,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post("/returns/{return_id}/cancel", response_model=ReturnResponse)
def cancel_my_return(
    return_id: UUID,
    payload: ReturnCancelRequest | None = None,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Cancel a marketplace return while still in requested status."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return cancel_customer_return(
            db,
            return_id=return_id,
            customer_id=customer.id,
            note=payload.note if payload else None,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


# ---------------------------------------------------------
# Guest Marketplace Return APIs (rate-limited)
# ---------------------------------------------------------


@router.post(
    "/orders/guest-shipments",
    response_model=list[ShipmentDetailResponse],
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def guest_order_shipments_lookup(
    payload: GuestOrderLookupRequest,
    db: Session = Depends(get_db),
):
    """Look up shipments for an unauthenticated guest order by order_number and customer_email."""
    try:
        return list_guest_order_shipments(
            db,
            order_number=payload.order_number,
            customer_email=str(payload.customer_email),
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/seller-orders/{seller_order_id}/returns",
    response_model=ReturnResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def create_guest_return(
    order_number: str,
    seller_order_id: UUID,
    payload: GuestReturnCreate,
    db: Session = Depends(get_db),
):
    """Create a return for a verified unauthenticated guest order."""
    try:
        return create_guest_marketplace_return(
            db,
            order_number=order_number,
            customer_email=str(payload.customer_email),
            seller_order_id=seller_order_id,
            return_data=payload,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/returns/lookup",
    response_model=ReturnListResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def lookup_guest_order_returns(
    order_number: str,
    payload: GuestReturnLookupByOrderRequest,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
):
    """List returns belonging to a verified guest order."""
    _ensure_matching_order_number(order_number, payload.order_number)
    try:
        return list_guest_returns(
            db,
            order_number=order_number,
            customer_email=str(payload.customer_email),
            seller_order_id=payload.seller_order_id,
            status=payload.status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/returns/{return_id}/guest-lookup",
    response_model=ReturnResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def lookup_guest_single_return(
    return_id: UUID,
    payload: GuestOrderLookupRequest,
    db: Session = Depends(get_db),
):
    """Fetch a single guest return verified by normalized (order_number, customer_email)."""
    try:
        return get_guest_return_by_id(
            db,
            order_number=payload.order_number,
            customer_email=str(payload.customer_email),
            return_id=return_id,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/returns/{return_id}/cancel",
    response_model=ReturnResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def cancel_guest_return(
    order_number: str,
    return_id: UUID,
    payload: GuestReturnCancelRequest,
    db: Session = Depends(get_db),
):
    """Cancel a guest return while in requested status using normalized (order_number, customer_email)."""
    _ensure_matching_order_number(order_number, payload.order_number)
    try:
        return cancel_guest_marketplace_return(
            db,
            return_id=return_id,
            order_number=order_number,
            customer_email=str(payload.customer_email),
            note=payload.note,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)
