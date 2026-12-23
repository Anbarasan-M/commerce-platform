from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_optional_current_user, require_platform_role
from app.database.dependencies import get_db
from app.models.cart import Cart
from app.models.user import User
from app.schemas.cart import (
    CartItemCreate,
    CartItemUpdate,
    CartMergeRequest,
    CartMergeResponse,
    CartPreviewRequest,
    CartPreviewResponse,
    CartResponse,
)
from app.services.cart_service import (
    add_marketplace_cart_item,
    create_marketplace_cart,
    get_active_marketplace_cart,
    get_cart_details,
    get_latest_customer_marketplace_cart,
    merge_guest_cart_into_customer_cart,
    preview_marketplace_cart,
    remove_cart_item,
    update_marketplace_cart_item,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer

router = APIRouter(
    prefix="/marketplace/carts",
    tags=["Marketplace Cart"],
)


def get_current_marketplace_cart(
    session_id: UUID = Header(alias="X-Cart-Session"),
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
) -> Cart:
    """Resolve active guest or authenticated marketplace cart from X-Cart-Session."""
    customer_id = None
    if current_user is not None:
        customer = get_or_create_marketplace_customer(db, current_user)
        customer_id = customer.id

    try:
        return get_active_marketplace_cart(
            db,
            session_id=session_id,
            customer_id=customer_id,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        status_code = 410 if "expired" in str(exc).lower() else 404
        raise HTTPException(status_code=status_code, detail=str(exc))


@router.post("/", response_model=CartResponse, status_code=status.HTTP_201_CREATED)
def create_cart_endpoint(
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Create a new guest or customer marketplace cart."""
    customer_id = None
    if current_user is not None:
        customer = get_or_create_marketplace_customer(db, current_user)
        customer_id = customer.id

    cart = create_marketplace_cart(db, customer_id=customer_id)
    return get_cart_details(db, cart)


@router.get("/current", response_model=CartResponse)
def get_cart_endpoint(
    session_id: UUID | None = Header(default=None, alias="X-Cart-Session"),
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Return the current marketplace cart by X-Cart-Session (or latest active cart for authenticated customer)."""
    customer_id = None
    if current_user is not None:
        customer = get_or_create_marketplace_customer(db, current_user)
        customer_id = customer.id

    try:
        if session_id is not None:
            cart = get_active_marketplace_cart(
                db,
                session_id=session_id,
                customer_id=customer_id,
            )
        elif customer_id is not None:
            cart = get_latest_customer_marketplace_cart(db, customer_id=customer_id)
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="X-Cart-Session header is required for guest cart retrieval",
            )
        return get_cart_details(db, cart)
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        status_code = 410 if "expired" in str(exc).lower() else 404
        raise HTTPException(status_code=status_code, detail=str(exc))


@router.post("/preview", response_model=CartPreviewResponse)
def preview_cart_endpoint(
    payload: CartPreviewRequest,
    cart: Cart = Depends(get_current_marketplace_cart),
    db: Session = Depends(get_db),
):
    """Estimate shipping, tax, and total for the active marketplace cart without modifying state."""
    try:
        return preview_marketplace_cart(
            db,
            cart=cart,
            country_code=payload.country_code,
            region=payload.state,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.post("/merge", response_model=CartMergeResponse)
def merge_guest_cart_endpoint(
    payload: CartMergeRequest,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Safely and idempotently merge a guest marketplace cart into the authenticated customer's cart."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return merge_guest_cart_into_customer_cart(
            db,
            guest_session_id=payload.guest_session_id,
            customer_id=customer.id,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        msg = str(exc).lower()
        code = (
            status.HTTP_410_GONE
            if "expired" in msg
            else (status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_400_BAD_REQUEST)
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.post("/items", response_model=CartResponse)
def add_item_endpoint(
    payload: CartItemCreate,
    cart: Cart = Depends(get_current_marketplace_cart),
    db: Session = Depends(get_db),
):
    """Add an approved seller's product variant to the marketplace cart."""
    try:
        return add_marketplace_cart_item(
            db,
            cart=cart,
            variant_id=payload.variant_id,
            quantity=payload.quantity,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.patch("/items/{item_id}", response_model=CartResponse)
def update_item_endpoint(
    item_id: UUID,
    payload: CartItemUpdate,
    cart: Cart = Depends(get_current_marketplace_cart),
    db: Session = Depends(get_db),
):
    """Update item quantity in the marketplace cart, revalidating availability and refreshing price."""
    try:
        return update_marketplace_cart_item(
            db,
            cart=cart,
            item_id=item_id,
            quantity=payload.quantity,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.delete("/items/{item_id}", response_model=CartResponse)
def delete_item_endpoint(
    item_id: UUID,
    cart: Cart = Depends(get_current_marketplace_cart),
    db: Session = Depends(get_db),
):
    """Remove an item from the marketplace cart."""
    try:
        return remove_cart_item(
            db,
            cart=cart,
            item_id=item_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
