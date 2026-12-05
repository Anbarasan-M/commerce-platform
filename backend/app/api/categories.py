from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.api.dependencies import (
    get_current_business_membership,
    require_business_role
)
from app.models.business_membership import BusinessMembership
from app.schemas.category import CategoryCreate, CategoryResponse
from app.schemas.category import CategoryUpdate

from app.services.category_service import (
    create_category,
    get_business_categories,
    update_category,
    deactivate_category
)

router = APIRouter(
    prefix="/businesses",
    tags=["Categories"]
)


# Create category
@router.post(
    "/{business_id}/categories",
    response_model=CategoryResponse,
    status_code=status.HTTP_201_CREATED
)
def create_business_category(
    business_id: UUID,
    category_data: CategoryCreate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return create_category(
            db=db,
            category_data=category_data,
            business_id=membership.business_id
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )


# List business categories
@router.get(
    "/{business_id}/categories",
    response_model=list[CategoryResponse]
)
def list_business_categories(
    business_id: UUID,
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
    db: Session = Depends(get_db)
):
    return get_business_categories(
        db=db,
        business_id=membership.business_id
    )
    
@router.patch(
    "/{business_id}/categories/{category_id}",
    response_model=CategoryResponse
)
def update_business_category(
    business_id: UUID,
    category_id: UUID,
    category_data: CategoryUpdate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return update_category(
            db=db,
            business_id=membership.business_id,
            category_id=category_id,
            category_data=category_data
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    
@router.delete(
    "/{business_id}/categories/{category_id}",
    response_model=CategoryResponse
)
def delete_business_category(
    business_id: UUID,
    category_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return deactivate_category(
            db=db,
            business_id=membership.business_id,
            category_id=category_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))