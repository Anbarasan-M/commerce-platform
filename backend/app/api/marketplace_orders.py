from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_optional_current_user, require_platform_role
from app.api.marketplace_carts import get_current_marketplace_cart
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.cart import Cart
from app.models.user import User
from app.schemas.order import (
    CheckoutRequest,
    GuestOrderLookupRequest,
    MarketplaceOrderListResponse,
    MarketplaceOrderResponse,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.marketplace_order_service import (
    cancel_customer_unpaid_order,
    checkout_marketplace_cart,
    get_customer_order_by_id,
    list_customer_orders,
    lookup_guest_order,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Orders"],
)


@router.post(
    "/carts/checkout",
    response_model=MarketplaceOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
def marketplace_checkout(
    payload: CheckoutRequest,
    cart: Cart = Depends(get_current_marketplace_cart),
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Checkout a multi-seller marketplace cart (guest or authenticated customer)."""
    if current_user is not None and cart.customer_id is None:
        customer = get_or_create_marketplace_customer(db, current_user)
        cart.customer_id = customer.id
        db.commit()
        db.refresh(cart)

    try:
        return checkout_marketplace_cart(
            db=db,
            cart=cart,
            customer_name=payload.customer_name,
            customer_email=str(payload.customer_email),
            customer_phone=payload.customer_phone,
            shipping_address=payload.shipping_address.model_dump(),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/orders", response_model=MarketplaceOrderListResponse)
def list_my_marketplace_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """List marketplace orders belonging to the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    return list_customer_orders(
        db,
        customer_id=customer.id,
        page=page,
        page_size=page_size,
    )


@router.get("/orders/{order_id}", response_model=MarketplaceOrderResponse)
def get_my_marketplace_order(
    order_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Get a specific marketplace order owned by the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return get_customer_order_by_id(
            db, customer_id=customer.id, order_id=order_id
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


@router.post("/orders/{order_id}/cancel", response_model=MarketplaceOrderResponse)
def cancel_my_unpaid_order(
    order_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Cancel an unpaid pending marketplace order and release its inventory reservations."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return cancel_customer_unpaid_order(
            db, customer_id=customer.id, order_id=order_id
        )
    except ValueError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.post(
    "/orders/guest-lookup",
    response_model=MarketplaceOrderResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def guest_order_lookup(
    payload: GuestOrderLookupRequest,
    db: Session = Depends(get_db),
):
    """Look up a guest order by order_number and customer_email."""
    try:
        return lookup_guest_order(
            db,
            order_number=payload.order_number,
            customer_email=str(payload.customer_email),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
