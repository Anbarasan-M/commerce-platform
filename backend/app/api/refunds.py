import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.api.dependencies import (
    get_current_user,
    get_current_business_membership,
)

from app.models.user import User
from app.models.business_membership import BusinessMembership

from app.schemas.refund import (
    RefundCreate,
    RefundResponse,
)

from app.services.refund_service import (
    initiate_refund, 
    submit_refund_to_razorpay,
    sync_refund_status,
    )


router = APIRouter(
    prefix="/businesses",
    tags=["Refunds"],
)


@router.post(
    "/{business_id}/payments/{payment_id}/refunds",
    response_model=RefundResponse,
    status_code=201,
)
def create_refund(
    business_id: uuid.UUID,
    payment_id: uuid.UUID,
    refund_data: RefundCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
):

    if membership.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to initiate refunds",
        )

    try:
        return initiate_refund(
            db=db,
            business_id=business_id,
            payment_id=payment_id,
            user_id=current_user.id,
            refund_data=refund_data,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@router.post(
    "/{business_id}/refunds/{refund_id}/submit",
    response_model=RefundResponse,
)
def submit_refund(
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
):

    if membership.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to submit refunds",
        )

    try:
        return submit_refund_to_razorpay(
            db=db,
            business_id=business_id,
            refund_id=refund_id,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Unable to confirm refund submission. Check refund status before retrying.",
        )


@router.post(
    "/{business_id}/refunds/{refund_id}/sync",
    response_model=RefundResponse,
)
def synchronize_refund(
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
):

    if membership.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to synchronize refunds",
        )

    try:
        return sync_refund_status(
            db=db,
            business_id=business_id,
            refund_id=refund_id,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Unable to retrieve refund status from Razorpay",
        )