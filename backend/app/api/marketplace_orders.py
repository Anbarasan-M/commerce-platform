from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_optional_current_user, require_platform_role
from app.api.marketplace_carts import get_current_marketplace_cart
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.cart import Cart
from app.models.user import User
from app.schemas.order import (
    CheckoutRequest,
    GuestOrderClaimRequest,
    GuestOrderClaimResponse,
    GuestOrderLookupRequest,
    MarketplaceOrderListResponse,
    MarketplaceOrderResponse,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.marketplace_order_service import (
    CheckoutIdempotencyConflictError,
    build_checkout_scope_key,
    cancel_customer_unpaid_order,
    checkout_marketplace_cart,
    claim_guest_orders,
    compute_checkout_request_hash,
    get_customer_order_by_id,
    list_customer_orders,
    lookup_checkout_idempotency_result,
    lookup_guest_order,
    normalize_checkout_idempotency_key,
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
    response: Response,
    session_id: UUID = Header(alias="X-Cart-Session"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Checkout a multi-seller marketplace cart (guest or authenticated customer) with optional Idempotency-Key."""
    customer_id = None
    if current_user is not None:
        customer = get_or_create_marketplace_customer(db, current_user)
        customer_id = customer.id

    try:
        clean_idem_key = normalize_checkout_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    shipping_dict = payload.shipping_address.model_dump()
    scope_key = None
    req_hash = None
    if clean_idem_key is not None:
        # Look up the cart id (even if already converted) so hash matches the original checkout request.
        cart_row = (
            db.query(Cart.id, Cart.customer_id)
            .filter(
                Cart.business_id.is_(None),
                Cart.store_id.is_(None),
                Cart.session_id == session_id,
            )
            .first()
        )
        if cart_row is not None:
            if cart_row.customer_id is not None and customer_id is not None and cart_row.customer_id != customer_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cart belongs to another customer",
                )
            scope_key = build_checkout_scope_key(
                customer_id=customer_id if customer_id is not None else cart_row.customer_id,
                customer_email=str(payload.customer_email),
            )
            req_hash = compute_checkout_request_hash(
                cart_id=cart_row.id,
                customer_name=payload.customer_name,
                customer_email=str(payload.customer_email),
                customer_phone=payload.customer_phone,
                shipping_address=shipping_dict,
            )
            try:
                existing = lookup_checkout_idempotency_result(
                    db,
                    scope_key=scope_key,
                    idempotency_key=clean_idem_key,
                    request_hash=req_hash,
                )
                if existing is not None:
                    response.status_code = status.HTTP_200_OK
                    return existing
            except CheckoutIdempotencyConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                )

    cart = get_current_marketplace_cart(
        session_id=session_id,
        current_user=current_user,
        db=db,
    )

    if customer_id is not None and cart.customer_id is None:
        cart.customer_id = customer_id
        db.commit()
        db.refresh(cart)

    try:
        return checkout_marketplace_cart(
            db=db,
            cart=cart,
            customer_name=payload.customer_name,
            customer_email=str(payload.customer_email),
            customer_phone=payload.customer_phone,
            shipping_address=shipping_dict,
            idempotency_key=clean_idem_key,
            scope_key=scope_key,
            request_hash=req_hash,
        )
    except CheckoutIdempotencyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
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


@router.post(
    "/orders/guest/claim",
    response_model=GuestOrderClaimResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def claim_my_guest_orders(
    payload: GuestOrderClaimRequest,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Claim one or more guest marketplace orders matching the authenticated user's verified email."""
    requested: list[str] = []
    if payload.order_number:
        requested.append(payload.order_number)
    if payload.order_numbers:
        requested.extend(payload.order_numbers)

    if not requested:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide order_number or order_numbers to claim",
        )

    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return claim_guest_orders(
            db,
            user=current_user,
            customer_id=customer.id,
            order_numbers=requested,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
