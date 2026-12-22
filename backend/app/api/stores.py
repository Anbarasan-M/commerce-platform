from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.api.dependencies import require_business_role

from app.models.business_membership import BusinessMembership

from app.schemas.store import (
    StoreCreate,
    StoreResponse,
    StoreUpdate
)

from app.services.store_service import (
    create_store,
    get_business_store,
    update_business_store,
    get_business_stores,
    deactivate_store
)


router = APIRouter(
    prefix="/businesses",
    tags=["Stores"]
)


# CREATE STORE
@router.post(
    "/{business_id}/stores",
    response_model=StoreResponse,
    status_code=status.HTTP_201_CREATED
)
def create_store_endpoint(
    business_id: UUID,
    store_data: StoreCreate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return create_store(
            db=db,
            store_data=store_data,
            business_id=membership.business_id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )


# GET STORE
@router.get(
    "/{business_id}/stores/{store_id}",
    response_model=StoreResponse
)
def get_store_endpoint(
    business_id: UUID,
    store_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
    db: Session = Depends(get_db)
):
    store = get_business_store(
        db=db,
        business_id=membership.business_id,
        store_id=store_id
    )

    if store is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Store not found for this business"
        )

    return store


# UPDATE STORE
@router.patch(
    "/{business_id}/stores/{store_id}",
    response_model=StoreResponse
)
def update_store_endpoint(
    business_id: UUID,
    store_id: UUID,
    store_data: StoreUpdate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return update_business_store(
            db=db,
            business_id=membership.business_id,
            store_id=store_id,
            store_data=store_data
        )

    except ValueError as e:
        error_status = (
            status.HTTP_404_NOT_FOUND
            if str(e) == "Store not found"
            else status.HTTP_409_CONFLICT
        )

        raise HTTPException(
            status_code=error_status,
            detail=str(e)
        )
        
@router.get("/{business_id}/stores", response_model=list[StoreResponse])
def get_business_stores_endpoint(
    business_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
    db: Session = Depends(get_db)
):
    stores = get_business_stores(
        db=db,
        business_id=membership.business_id
    )

    return stores

@router.delete(
    "/{business_id}/stores/{store_id}",
    response_model=StoreResponse
)
def deactivate_store_endpoint(
    business_id: UUID,
    store_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    db: Session = Depends(get_db)
):
    try:
        return deactivate_store(
            db=db,
            business_id=membership.business_id,
            store_id=store_id
        )

    except ValueError as e:
        error_status = (
            status.HTTP_404_NOT_FOUND
            if str(e) == "Store not found"
            else status.HTTP_409_CONFLICT
        )

        raise HTTPException(
            status_code=error_status,
            detail=str(e)
        )