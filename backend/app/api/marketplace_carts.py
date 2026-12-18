from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_optional_current_user
from app.database.dependencies import get_db
from app.models.cart import Cart
from app.models.user import User
from app.schemas.cart import CartItemCreate, CartItemUpdate, CartResponse
from app.services.cart_service import (
    add_marketplace_cart_item,
    create_marketplace_cart,
    get_active_marketplace_cart,
    get_cart_details,
    remove_cart_item,
    update_cart_item,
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
    cart: Cart = Depends(get_current_marketplace_cart),
    db: Session = Depends(get_db),
):
    """Return the current marketplace cart with multi-seller items."""
    return get_cart_details(db, cart)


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
    """Update item quantity in the marketplace cart."""
    try:
        return update_cart_item(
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
