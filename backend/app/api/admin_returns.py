from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.returns import ReturnListResponse, ReturnResponse
from app.services.return_service import get_admin_return_by_id, list_admin_returns

router = APIRouter(
    prefix="/admin/returns",
    tags=["Marketplace Admin - Returns"],
)


@router.get("", response_model=ReturnListResponse)
def list_all_returns_for_admin(
    business_id: UUID | None = None,
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_at", "requested_at", "status"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Platform-wide read-only return oversight for MARKETPLACE_ADMIN."""
    return list_admin_returns(
        db,
        business_id=business_id,
        order_id=order_id,
        seller_order_id=seller_order_id,
        status=status_filter,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )


@router.get("/{return_id}", response_model=ReturnResponse)
def get_return_detail_for_admin(
    return_id: UUID,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Inspect any return record across the marketplace as MARKETPLACE_ADMIN."""
    try:
        return get_admin_return_by_id(db, return_id=return_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
