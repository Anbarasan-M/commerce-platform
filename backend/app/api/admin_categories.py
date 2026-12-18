from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.category import CategoryCreate, CategoryResponse, CategoryUpdate
from app.services.category_service import (
    create_category,
    deactivate_category,
    get_business_categories,
    update_category,
)

router = APIRouter(
    prefix="/admin/categories",
    tags=["Marketplace Admin - Categories"],
)


@router.post("/", response_model=CategoryResponse, status_code=status.HTTP_201_CREATED)
def create_global_category(
    category_data: CategoryCreate,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Create a platform-wide marketplace category."""
    try:
        return create_category(
            db=db,
            category_data=category_data,
            business_id=None,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/", response_model=list[CategoryResponse])
def list_global_categories(
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List global marketplace categories as a hierarchy."""
    return get_business_categories(db=db, business_id=None)


@router.patch("/{category_id}", response_model=CategoryResponse)
def update_global_category(
    category_id: UUID,
    category_data: CategoryUpdate,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Update a global marketplace category."""
    try:
        return update_category(
            db=db,
            business_id=None,
            category_id=category_id,
            category_data=category_data,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_global_category(
    category_id: UUID,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Deactivate a global marketplace category."""
    try:
        deactivate_category(
            db=db,
            business_id=None,
            category_id=category_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
