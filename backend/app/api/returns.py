from typing import Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import (
    get_current_business_membership,
    require_business_role,
)
from app.database.dependencies import get_db
from app.models.order import Order
from app.models.returns import Return
from app.models.seller_order import SellerOrder
from app.schemas.returns import (
    ReturnApproval,
    ReturnCreate,
    ReturnInspection,
    ReturnListResponse,
    ReturnResponse,
    ReturnStatusUpdate,
)
from app.services.refund_service import initiate_return_refund
from app.services.return_service import (
    approve_return,
    complete_return,
    create_return,
    get_business_returns,
    get_return_by_id,
    inspect_return,
    reject_return,
    update_return_status,
)

router = APIRouter(
    prefix="/businesses",
    tags=["Returns"],
)


def _http_error_for_business_return_error(error: ValueError) -> HTTPException:
    msg = str(error)
    code = (
        status.HTTP_404_NOT_FOUND
        if "not found" in msg.lower()
        else status.HTTP_400_BAD_REQUEST
    )
    return HTTPException(status_code=code, detail=msg)


# 1. Create return request (legacy single-business orders only)


@router.post(
    "/{business_id}/orders/{order_id}/returns",
    response_model=ReturnResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_order_return(
    business_id: UUID,
    order_id: UUID,
    payload: ReturnCreate,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    order_row = db.execute(
        select(Order.id, Order.business_id).where(Order.id == order_id)
    ).one_or_none()
    if order_row is not None and order_row.business_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Marketplace returns must be requested by the customer",
        )

    try:
        return create_return(
            db=db,
            business_id=membership.business_id,
            order_id=order_id,
            return_data=payload,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 1b. List returns belonging to a business (paginated)


@router.get(
    "/{business_id}/returns",
    response_model=ReturnListResponse,
)
def list_business_returns(
    business_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_business_returns(
            db=db,
            business_id=membership.business_id,
            page=page,
            page_size=page_size,
            status=status_filter,
            order_id=order_id,
            seller_order_id=seller_order_id,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 1c. List returns belonging to a specific SellerOrder of this business


@router.get(
    "/{business_id}/seller-orders/{seller_order_id}/returns",
    response_model=ReturnListResponse,
)
def list_seller_order_returns(
    business_id: UUID,
    seller_order_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    so_id = db.execute(
        select(SellerOrder.id).where(
            SellerOrder.id == seller_order_id,
            SellerOrder.business_id == membership.business_id,
        )
    ).scalar_one_or_none()
    if so_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Seller order not found",
        )

    return get_business_returns(
        db=db,
        business_id=membership.business_id,
        page=page,
        page_size=page_size,
        status=status_filter,
        seller_order_id=seller_order_id,
        sort_by=sort_by,
        sort_order=sort_order,
    )


# 2. Get return details


@router.get(
    "/{business_id}/returns/{return_id}",
    response_model=ReturnResponse,
)
def get_return(
    business_id: UUID,
    return_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_return_by_id(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error),
        )


# 3. Approve return


@router.patch(
    "/{business_id}/returns/{return_id}/approve",
    response_model=ReturnResponse,
)
def approve_return_request(
    business_id: UUID,
    return_id: UUID,
    payload: ReturnApproval | None = None,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    try:
        return approve_return(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
            approval_data=payload or ReturnApproval(),
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 3b. Reject return


@router.patch(
    "/{business_id}/returns/{return_id}/reject",
    response_model=ReturnResponse,
)
def reject_return_request(
    business_id: UUID,
    return_id: UUID,
    payload: ReturnApproval | None = None,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    try:
        return reject_return(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
            rejection_data=payload or ReturnApproval(),
        )
    except ValueError as error:
        raise _http_error_for_business_return_error(error)


# 4. Update return status


@router.patch(
    "/{business_id}/returns/{return_id}/status",
    response_model=ReturnResponse,
)
def change_return_status(
    business_id: UUID,
    return_id: UUID,
    payload: ReturnStatusUpdate,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    try:
        return update_return_status(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
            new_status=payload.status,
            description=payload.description,
            location=payload.location,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 5. Inspect returned products


@router.patch(
    "/{business_id}/returns/{return_id}/inspect",
    response_model=ReturnResponse,
)
def inspect_return_request(
    business_id: UUID,
    return_id: UUID,
    payload: ReturnInspection,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    try:
        return inspect_return(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
            inspection_data=payload,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 6. Complete return


@router.post(
    "/{business_id}/returns/{return_id}/complete",
    response_model=ReturnResponse,
)
def complete_return_request(
    business_id: UUID,
    return_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin", "staff"])),
):
    try:
        return complete_return(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 7. Initiate refund for completed return (legacy single-business only)


@router.post(
    "/{business_id}/returns/{return_id}/refund",
    status_code=status.HTTP_200_OK,
)
def initiate_return_refund_request(
    business_id: UUID,
    return_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(require_business_role(["owner", "admin"])),
):
    ret_order = db.execute(
        select(Return.id, Order.business_id)
        .join(Order, Order.id == Return.order_id)
        .where(
            Return.id == return_id,
            Return.business_id == membership.business_id,
        )
    ).one_or_none()
    if ret_order is not None and ret_order.business_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Marketplace return refunds must be initiated by MARKETPLACE_ADMIN",
        )

    try:
        refunds = initiate_return_refund(
            db=db,
            business_id=membership.business_id,
            return_id=return_id,
            user_id=membership.user_id,
        )

        return {
            "message": "Return refund initiation completed",
            "refunds": [
                {
                    "id": refund.id,
                    "refund_number": refund.refund_number,
                    "payment_id": refund.payment_id,
                    "return_id": refund.return_id,
                    "amount": refund.amount,
                    "currency": refund.currency,
                    "status": refund.status,
                    "provider_refund_id": refund.provider_refund_id,
                }
                for refund in refunds
            ],
        }
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )
