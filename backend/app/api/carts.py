from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)

from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.api.dependencies import get_current_cart

from app.models.cart import Cart

from app.schemas.cart import (
    CartItemCreate,
    CartItemUpdate,
    CartResponse,
)

from app.services.cart_service import (
    create_cart,
    add_cart_item,
    update_cart_item,
    remove_cart_item,
    get_cart_details,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Shopping Cart"]
)


@router.post(
    "/{business_id}/stores/{store_id}/carts",
    response_model=CartResponse,
    status_code=status.HTTP_201_CREATED
)
def create(
    business_id: UUID,
    store_id: UUID,
    db: Session = Depends(get_db)
):

    try:

        cart = create_cart(
            db,
            business_id,
            store_id
        )

        return get_cart_details(
            db,
            cart
        )

    except LookupError as error:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )

    except PermissionError as error:

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(error)
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )


@router.get(
    "/{business_id}/stores/{store_id}/carts/current",
    response_model=CartResponse
)
def get_cart(
    cart: Cart = Depends(get_current_cart),
    db: Session = Depends(get_db)
):

    return get_cart_details(
        db,
        cart
    )


@router.post(
    "/{business_id}/stores/{store_id}/carts/items",
    response_model=CartResponse
)
def add_item(
    payload: CartItemCreate,
    cart: Cart = Depends(get_current_cart),
    db: Session = Depends(get_db)
):

    try:

        return add_cart_item(
            db,
            cart,
            payload.variant_id,
            payload.quantity
        )

    except PermissionError as error:

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(error)
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error)
        )


@router.patch(
    "/{business_id}/stores/{store_id}/carts/items/{item_id}",
    response_model=CartResponse
)
def update_item(
    item_id: UUID,
    payload: CartItemUpdate,
    cart: Cart = Depends(get_current_cart),
    db: Session = Depends(get_db)
):

    try:

        return update_cart_item(
            db,
            cart,
            item_id,
            payload.quantity
        )

    except PermissionError as error:

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(error)
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error)
        )


@router.delete(
    "/{business_id}/stores/{store_id}/carts/items/{item_id}",
    response_model=CartResponse
)
def delete_item(
    item_id: UUID,
    cart: Cart = Depends(get_current_cart),
    db: Session = Depends(get_db)
):

    try:

        return remove_cart_item(
            db,
            cart,
            item_id
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )