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

from app.api.dependencies import (
    get_current_business_membership,
    require_business_role,
)

from app.schemas.returns import (
    ReturnCreate,
    ReturnApproval,
    ReturnStatusUpdate,
    ReturnInspection,
    ReturnListResponse,
    ReturnResponse,
)

from app.services.return_service import (
    create_return,
    approve_return,
    update_return_status,
    inspect_return,
    complete_return,
    get_business_returns,
    get_return_by_id,
)

from app.services.refund_service import initiate_return_refund


router = APIRouter(
    prefix="/businesses",
    tags=["Returns"],
)


# 1. Create return request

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
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return create_return(
            db=db,
            business_id=business_id,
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
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_business_returns(
            db=db,
            business_id=business_id,
            page=page,
            page_size=page_size,
            status=status_filter,
            order_id=order_id,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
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
            business_id=business_id,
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
    payload: ReturnApproval,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return approve_return(
            db=db,
            business_id=business_id,
            return_id=return_id,
            approval_data=payload,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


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
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return update_return_status(
            db=db,
            business_id=business_id,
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
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return inspect_return(
            db=db,
            business_id=business_id,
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
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return complete_return(
            db=db,
            business_id=business_id,
            return_id=return_id,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )
        
        
# 7. Initiate refund for completed return

@router.post(
    "/{business_id}/returns/{return_id}/refund",
    status_code=status.HTTP_200_OK,
)
def initiate_return_refund_request(
    business_id: UUID,
    return_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin"])
    ),
):
    try:
        refunds = initiate_return_refund(
            db=db,
            business_id=business_id,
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