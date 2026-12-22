from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from fastapi import Query

from app.database.dependencies import get_db
from app.api.dependencies import get_current_business_membership
from app.api.dependencies import (
    require_business_role,
    get_active_store
)

from app.models.business_membership import BusinessMembership
from app.models.store import Store
from app.schemas.product import ProductCreate, ProductResponse, ProductListResponse, ProductUpdate
from app.services.product_service import (
    ProductNotFoundError,
    ProductStateConflictError,
    create_product,
    get_business_products,
    get_product_by_id,
    publish_product,
    unpublish_product,
    update_product,
    delete_product,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Products"]
)


@router.post(
    "/{business_id}/stores/{store_id}/products",
    response_model=ProductResponse,
    status_code=status.HTTP_201_CREATED
)
def create_business_product(
    business_id: UUID,
    store_id: UUID,
    product_data: ProductCreate,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db)
):
    try:
        return create_product(
            db=db,
            product_data=product_data,
            business_id=membership.business_id,
            store_id=store.id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
        
@router.get(
    "/{business_id}/stores/{store_id}/products",
    response_model=ProductListResponse
)
def list_business_products(
    business_id: UUID,
    store_id: UUID,

    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),

    category_id: UUID | None = None,
    search: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    sort_by: Literal["name", "status", "brand"] = "name",
    sort_order: Literal["asc", "desc"] = "asc",

    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):
    try:
        return get_business_products(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            page=page,
            page_size=page_size,
            category_id=category_id,
            search=search,
            status=status_filter,
            sort_by=sort_by,
            sort_order=sort_order,
        )

    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )
        
@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}",
    response_model=ProductResponse,
    status_code=status.HTTP_200_OK
)
def get_product(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db)
):
    try:
        return get_product_by_id(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
        
        
@router.patch(
    "/{business_id}/stores/{store_id}/products/{product_id}",
    response_model=ProductResponse,
    status_code=status.HTTP_200_OK
)
def update_business_product(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    product_data: ProductUpdate,

    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):
    try:
        return update_product(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            product_data=product_data
        )

    except ValueError as e:
        message = str(e)

        if message == "Product not found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=message
            )

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
        
        
@router.delete(
    "/{business_id}/stores/{store_id}/products/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT
)
def delete_business_product(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,

    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):
    try:
        delete_product(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )


@router.post(
    "/{business_id}/stores/{store_id}/products/{product_id}/publish",
    response_model=ProductResponse,
    status_code=status.HTTP_200_OK,
)
def publish_business_product(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Publish a seller's draft product after validating seller approval and active variants."""
    try:
        return publish_product(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ProductNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except ProductStateConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.post(
    "/{business_id}/stores/{store_id}/products/{product_id}/unpublish",
    response_model=ProductResponse,
    status_code=status.HTTP_200_OK,
)
def unpublish_business_product(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),
    store: Store = Depends(get_active_store),
    db: Session = Depends(get_db),
):
    """Unpublish an active product back to draft without deleting it."""
    try:
        return unpublish_product(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ProductNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except ProductStateConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )