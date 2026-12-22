from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin, require_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.business import (
    BusinessResponse,
    SellerApproveRequest,
    SellerListResponse,
    SellerRejectOrSuspendRequest,
)
from app.schemas.store import SellerStaffMemberResponse
from app.services.business_service import (
    approve_seller,
    get_business_by_id,
    list_sellers_for_admin,
    reject_seller,
    suspend_seller,
)
from app.services.store_service import list_business_staff

router = APIRouter(
    prefix="/admin/sellers",
    tags=["Marketplace Admin - Sellers"],
)


@router.get("/", response_model=SellerListResponse)
def list_sellers(
    approval_status: str | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List seller businesses for marketplace administration."""
    return list_sellers_for_admin(
        db,
        approval_status=approval_status,
        page=page,
        page_size=page_size,
    )


@router.get("/{business_id}", response_model=BusinessResponse)
def get_seller_detail(
    business_id: UUID,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Fetch a single seller business by ID."""
    business = get_business_by_id(db, business_id)
    if not business:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Seller business not found",
        )
    return business


@router.get("/{business_id}/staff", response_model=list[SellerStaffMemberResponse])
def list_seller_staff_for_admin(
    business_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Read-only list of staff/members for any seller business (marketplace admin only)."""
    business = get_business_by_id(db, business_id)
    if not business:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Seller business not found",
        )
    return list_business_staff(db=db, business_id=business_id)


@router.post("/{business_id}/approve", response_model=BusinessResponse)
def approve_seller_endpoint(
    business_id: UUID,
    payload: SellerApproveRequest | None = None,
    admin_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Approve a seller to list and sell on the marketplace."""
    try:
        return approve_seller(
            db,
            business_id=business_id,
            admin_user_id=admin_user.id,
            default_commission_rate=(
                payload.default_commission_rate if payload else None
            ),
        )
    except ValueError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.post("/{business_id}/reject", response_model=BusinessResponse)
def reject_seller_endpoint(
    business_id: UUID,
    payload: SellerRejectOrSuspendRequest,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Reject a pending seller application."""
    try:
        return reject_seller(db, business_id=business_id, reason=payload.reason)
    except ValueError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.post("/{business_id}/suspend", response_model=BusinessResponse)
def suspend_seller_endpoint(
    business_id: UUID,
    payload: SellerRejectOrSuspendRequest,
    _: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Suspend a seller from marketplace discovery and checkout."""
    try:
        return suspend_seller(db, business_id=business_id, reason=payload.reason)
    except ValueError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))
