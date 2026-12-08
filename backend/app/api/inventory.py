from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.api.dependencies import (
    get_current_business_membership,
    get_active_store
)

from app.schemas.inventory import (
    InventoryAdjustmentCreate,
    InventoryResponse,
    InventoryMovementResponse
)

from app.services.inventory_service import (
    get_inventory,
    adjust_inventory,
    get_inventory_movements
)


router = APIRouter(
    prefix="/businesses",
    tags=["Inventory"]
)


def check_inventory_admin(membership):

    if membership.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to adjust inventory"
        )


@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}/inventory",
    response_model=InventoryResponse
)
def get_variant_inventory(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,

    membership=Depends(get_current_business_membership),
    store=Depends(get_active_store),
    db: Session = Depends(get_db)
):

    try:

        return get_inventory(
            db,
            business_id,
            store_id,
            product_id,
            variant_id
        )

    except ValueError as error:

        raise HTTPException(
            status_code=404,
            detail=str(error)
        )


@router.post(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}/inventory/adjustments",
    response_model=InventoryResponse
)
def create_inventory_adjustment(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,

    payload: InventoryAdjustmentCreate,

    membership=Depends(get_current_business_membership),
    store=Depends(get_active_store),
    db: Session = Depends(get_db)
):

    check_inventory_admin(membership)

    try:

        return adjust_inventory(
            db=db,
            business_id=business_id,
            store_id=store_id,
            product_id=product_id,
            variant_id=variant_id,
            quantity_change=payload.quantity_change,
            reason=payload.reason
        )

    except ValueError as error:

        raise HTTPException(
            status_code=400,
            detail=str(error)
        )


@router.get(
    "/{business_id}/stores/{store_id}/products/{product_id}/variants/{variant_id}/inventory/movements",
    response_model=list[InventoryMovementResponse]
)
def get_variant_inventory_movements(
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,

    membership=Depends(get_current_business_membership),
    store=Depends(get_active_store),
    db: Session = Depends(get_db)
):

    try:

        return get_inventory_movements(
            db,
            business_id,
            store_id,
            product_id,
            variant_id
        )

    except ValueError as error:

        raise HTTPException(
            status_code=404,
            detail=str(error)
        )