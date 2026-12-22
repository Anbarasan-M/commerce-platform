from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)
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
    OrderListResponse,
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


@router.get(
    "/{business_id}/orders",
    response_model=OrderListResponse
)
def list_orders(
    business_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    payment_status: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    sort_by: Literal["created_at", "total_amount", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    try:
        return get_business_orders(
            db=db,
            business_id=business_id,
            page=page,
            page_size=page_size,
            status=status_filter,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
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