from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.api.dependencies import (
    get_current_user,
    get_current_business_membership,
    require_business_role
)

from app.models.user import User
from app.models.business_membership import BusinessMembership

from app.schemas.business import BusinessCreate, BusinessResponse, BusinessUpdate
from app.schemas.store import SellerStaffMemberResponse

from app.services.business_service import (
    BusinessSlugConflictError,
    create_business,
    get_user_businesses,
    get_business_by_id,
    update_business,
    deactivate_business
)
from app.services.store_service import list_business_staff

from uuid import UUID

router = APIRouter(
    prefix="/businesses",
    tags=["Businesses"]
)


@router.post(
    "/",
    response_model=BusinessResponse,
    status_code=status.HTTP_201_CREATED
)
def create_business_endpoint(
    business_data: BusinessCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    try:
        business = create_business(
            db=db,
            business_data=business_data,
            owner_id=current_user.id
        )
    except BusinessSlugConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    return business

@router.get("/", response_model=list[BusinessResponse])
def get_my_businesses(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    businesses = get_user_businesses(
        db=db,
        user_id=current_user.id
    )

    return businesses

@router.get("/{business_id}", response_model=BusinessResponse)
def get_business_endpoint(
    business_id: UUID,
    db: Session = Depends(get_db),
    membership: BusinessMembership = Depends(get_current_business_membership)
):
    business = get_business_by_id(
        db=db,
        business_id=membership.business_id
    )

    if business is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Business not found"
        )

    return business


@router.get("/{business_id}/staff", response_model=list[SellerStaffMemberResponse])
def list_business_staff_endpoint(
    business_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
    db: Session = Depends(get_db),
):
    """Read-only list of staff/members belonging strictly to this seller business."""
    return list_business_staff(db=db, business_id=membership.business_id)

@router.patch("/{business_id}", response_model=BusinessResponse)
def update_business_endpoint(
    business_id: UUID,
    business_data: BusinessUpdate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return update_business(
            db=db,
            business_id=membership.business_id,
            business_data=business_data
        )

    except BusinessSlugConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    except ValueError as e:
        error_status = (
            status.HTTP_404_NOT_FOUND
            if str(e) == "Business not found"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(
            status_code=error_status,
            detail=str(e)
        )
        
@router.delete("/{business_id}", response_model=BusinessResponse)
def deactivate_business_endpoint(
    business_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return deactivate_business(
            db=db,
            business_id=membership.business_id
        )

    except ValueError as e:
        error_status = (
            status.HTTP_404_NOT_FOUND
            if str(e) == "Business not found"
            else status.HTTP_409_CONFLICT
        )

        raise HTTPException(
            status_code=error_status,
            detail=str(e)
        )