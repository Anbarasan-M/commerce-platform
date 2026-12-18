from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.schemas.payment import (
    PaymentCreate,
    PaymentListResponse,
    PaymentResponse,
    PaymentVerificationRequest,
)
from app.services.payment_service import (
    PaymentCaptureConflictError,
    initiate_payment,
    create_razorpay_order,
    verify_payment,
    get_business_payments,
)

from app.api.dependencies import (
    get_current_business_membership,
    require_business_role,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Payments"],
)


@router.get(
    "/{business_id}/payments",
    response_model=PaymentListResponse,
)
def list_business_payments(
    business_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    provider: str | None = None,
    order_id: UUID | None = None,
    sort_by: Literal["created_at", "amount", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_business_payments(
            db=db,
            business_id=business_id,
            page=page,
            page_size=page_size,
            status=status_filter,
            provider=provider,
            order_id=order_id,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )


@router.post(
    "/{business_id}/orders/{order_id}/payments",
    response_model=PaymentResponse,
)
def create_payment(
    business_id: UUID,
    order_id: UUID,
    payload: PaymentCreate,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return initiate_payment(
            db=db,
            business_id=business_id,
            order_id=order_id,
            provider=payload.provider,
        )

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )
        

@router.post(
    "/{business_id}/payments/{payment_id}/razorpay-order"
)
def create_gateway_order(
    business_id: UUID,
    payment_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return create_razorpay_order(
            db=db,
            payment_id=payment_id,
            business_id=business_id,
        )

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )
        
        
@router.post(
    "/{business_id}/payments/{payment_id}/verify"
)
def verify_payment_endpoint(
    business_id: UUID,
    payment_id: UUID,
    payload: PaymentVerificationRequest,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        payment = verify_payment(
            db=db,
            business_id=business_id,
            payment_id=payment_id,
            razorpay_payment_id=payload.razorpay_payment_id,
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_signature=payload.razorpay_signature,
        )

        return {
            "message": "Payment verification completed",
            "payment_id": payment.id,
            "payment_number": payment.payment_number,
            "status": payment.status,
        }

    except PaymentCaptureConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )