from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.schemas.order import OrderStatusUpdate
from app.services.order_service import update_order_status

from app.api.dependencies import (
    get_current_business_membership,
    get_current_cart,
    require_business_role,
)

from app.models.cart import Cart

from app.schemas.order import (
    CheckoutRequest,
    OrderResponse,
)

from app.services.order_service import (
    checkout_cart,
    get_order_by_id,
    get_business_orders,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Orders"]
)


@router.post(
    "/{business_id}/stores/{store_id}/carts/checkout",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED
)
def checkout(
    business_id: UUID,
    store_id: UUID,
    payload: CheckoutRequest,

    cart: Cart = Depends(get_current_cart),

    db: Session = Depends(get_db)
):

    try:

        return checkout_cart(
            db=db,
            cart=cart,
            customer_name=payload.customer_name,
            customer_email=payload.customer_email,
            customer_phone=payload.customer_phone,
            shipping_address=payload.shipping_address.model_dump()
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error)
        )


@router.get(
    "/{business_id}/orders",
    response_model=list[OrderResponse]
)
def list_orders(
    business_id: UUID,
    skip: int = 0,
    limit: int = 20,

    membership=Depends(get_current_business_membership),

    db: Session = Depends(get_db)
):

    return get_business_orders(
        db,
        business_id,
        skip,
        limit
    )


@router.get(
    "/{business_id}/orders/{order_id}",
    response_model=OrderResponse
)
def get_order(
    business_id: UUID,
    order_id: UUID,

    membership=Depends(get_current_business_membership),

    db: Session = Depends(get_db)
):

    try:

        return get_order_by_id(
            db,
            business_id,
            order_id
        )

    except ValueError as error:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )
        

@router.patch("/{business_id}/orders/{order_id}/status")
def change_order_status(
    business_id: UUID,
    order_id: UUID,
    payload: OrderStatusUpdate,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        order = update_order_status(
            db=db,
            business_id=business_id,
            order_id=order_id,
            new_status=payload.status,
        )

        return order

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )