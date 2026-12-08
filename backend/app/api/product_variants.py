from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.api.dependencies import (
    get_current_business_membership,
    require_business_role,
    get_active_store
)

from app.models.business_membership import BusinessMembership
from app.models.store import Store

from app.schemas.product_variant import (
    ProductVariantCreate,
    ProductVariantUpdate,
    ProductVariantResponse
)

from app.services.product_variant_service import (
    create_product_variant,
    get_product_variants,
    get_product_variant_by_id,
    update_product_variant,
    delete_product_variant
)


router = APIRouter(
    prefix="/businesses",
    tags=["Product Variants"]
)


@router.post(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants",
    response_model=ProductVariantResponse,
    status_code=status.HTTP_201_CREATED
)
def create_variant(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_data: ProductVariantCreate,

    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):

    try:
        return create_product_variant(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            variant_data=variant_data
        )

    except ValueError as e:
        message = str(e)

        code = (
            status.HTTP_404_NOT_FOUND
            if message == "Product not found"
            else status.HTTP_400_BAD_REQUEST
        )

        raise HTTPException(
            status_code=code,
            detail=message
        )


@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants",
    response_model=list[ProductVariantResponse]
)
def list_variants(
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
        return get_product_variants(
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


@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}",
    response_model=ProductVariantResponse
)
def get_variant(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,

    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):

    try:
        return get_product_variant_by_id(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            variant_id=variant_id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )


@router.patch(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}",
    response_model=ProductVariantResponse
)
def update_variant(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,
    variant_data: ProductVariantUpdate,

    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):

    try:
        return update_product_variant(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            variant_id=variant_id,
            variant_data=variant_data
        )

    except ValueError as e:
        message = str(e)

        code = (
            status.HTTP_404_NOT_FOUND
            if message == "Product variant not found"
            else status.HTTP_400_BAD_REQUEST
        )

        raise HTTPException(
            status_code=code,
            detail=message
        )


@router.delete(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}",
    status_code=status.HTTP_204_NO_CONTENT
)
def delete_variant(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,

    membership: BusinessMembership = Depends(
        require_business_role(["owner", "admin"])
    ),

    store: Store = Depends(get_active_store),

    db: Session = Depends(get_db)
):

    try:
        delete_product_variant(
            db=db,
            business_id=membership.business_id,
            store_id=store.id,
            product_id=product_id,
            variant_id=variant_id
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )