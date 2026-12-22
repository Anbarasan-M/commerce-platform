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

from app.schemas.shipment import (
    ShipmentCancelRequest,
    ShipmentCreate,
    ShipmentListResponse,
    ShipmentResponse,
    ShipmentDetailResponse,
    ShipmentStatusUpdate,
    ShipmentTrackingEventResponse,
)

from app.services.shipment_service import (
    ShipmentStateConflictError,
    cancel_shipment,
    create_shipment,
    update_shipment_status,
    get_business_shipments,
    get_order_shipments,
    get_shipment_by_id,
    get_shipment_tracking,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Shipments"],
)


# 1. Create shipment

@router.post(
    "/{business_id}/orders/{order_id}/shipments",
    response_model=ShipmentResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_order_shipment(
    business_id: UUID,
    order_id: UUID,
    payload: ShipmentCreate,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return create_shipment(
            db=db,
            business_id=business_id,
            order_id=order_id,
            shipment_data=payload,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 1b. List shipments belonging to a business (paginated)

@router.get(
    "/{business_id}/shipments",
    response_model=ShipmentListResponse,
)
def list_business_shipments(
    business_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    order_id: UUID | None = None,
    sort_by: Literal["created_at", "status", "shipped_at"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_business_shipments(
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


# 2. List shipments belonging to an order

@router.get(
    "/{business_id}/orders/{order_id}/shipments",
    response_model=list[ShipmentResponse],
)
def list_order_shipments(
    business_id: UUID,
    order_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_order_shipments(
            db=db,
            business_id=business_id,
            order_id=order_id,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error),
        )


# 3. Get shipment details

@router.get(
    "/{business_id}/shipments/{shipment_id}",
    response_model=ShipmentDetailResponse,
)
def get_shipment(
    business_id: UUID,
    shipment_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_shipment_by_id(
            db=db,
            business_id=business_id,
            shipment_id=shipment_id,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error),
        )


# 4. Update shipment status

@router.patch(
    "/{business_id}/shipments/{shipment_id}/status",
    response_model=ShipmentResponse,
)
def change_shipment_status(
    business_id: UUID,
    shipment_id: UUID,
    payload: ShipmentStatusUpdate,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return update_shipment_status(
            db=db,
            business_id=business_id,
            shipment_id=shipment_id,
            new_status=payload.status,
            description=payload.description,
            location=payload.location,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )


# 5. Get shipment tracking history

@router.get(
    "/{business_id}/shipments/{shipment_id}/tracking",
    response_model=list[ShipmentTrackingEventResponse],
)
def get_tracking_history(
    business_id: UUID,
    shipment_id: UUID,
    db: Session = Depends(get_db),
    membership=Depends(get_current_business_membership),
):
    try:
        return get_shipment_tracking(
            db=db,
            business_id=business_id,
            shipment_id=shipment_id,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error),
        )


# 6. Cancel unshipped shipment (idempotent)

@router.post(
    "/{business_id}/shipments/{shipment_id}/cancel",
    response_model=ShipmentResponse,
)
def cancel_business_shipment(
    business_id: UUID,
    shipment_id: UUID,
    payload: ShipmentCancelRequest,
    db: Session = Depends(get_db),
    membership=Depends(
        require_business_role(["owner", "admin", "staff"])
    ),
):
    try:
        return cancel_shipment(
            db=db,
            business_id=membership.business_id,
            shipment_id=shipment_id,
            reason=payload.reason,
        )
    except ShipmentStateConflictError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(error),
        )
    except ValueError as error:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(error).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(error))