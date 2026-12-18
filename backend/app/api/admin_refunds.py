from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
import requests
from sqlalchemy.orm import Session

from app.api.dependencies import require_marketplace_admin
from app.database.dependencies import get_db
from app.models.refund import Refund
from app.models.user import User
from app.schemas.refund import (
    AdminCancellationRefundRequest,
    RefundListResponse,
    RefundResponse,
)
from app.services.refund_service import (
    get_admin_marketplace_refund_by_id,
    initiate_marketplace_seller_order_refund,
    list_admin_marketplace_refunds,
    submit_marketplace_refund,
    sync_marketplace_refund,
)

router = APIRouter(
    prefix="/admin",
    tags=["Marketplace Admin - Refunds"],
)


def http_error_for_refund_value_error(exc: ValueError) -> HTTPException:
    """Map service ValueError messages cleanly to HTTP 404 or 400."""
    msg = str(exc)
    code = (
        status.HTTP_404_NOT_FOUND
        if "not found" in msg.lower()
        else status.HTTP_400_BAD_REQUEST
    )
    return HTTPException(status_code=code, detail=msg)


def apply_refund_dispatch_http_status(response: Response, refund: Refund) -> None:
    """
    Set HTTP status code for marketplace refund creation/submission:
      - 200 OK when gateway immediately confirmed processed completion
      - 202 Accepted when accepted/processing or preserved processing after timeout
      - 502 Bad Gateway when gateway definitively rejected (status='failed') while still returning RefundResponse
    """
    if refund.status == "processing":
        response.status_code = status.HTTP_202_ACCEPTED
    elif refund.status == "failed":
        response.status_code = status.HTTP_502_BAD_GATEWAY
    else:
        response.status_code = status.HTTP_200_OK


@router.post(
    "/seller-orders/{seller_order_id}/refund",
    response_model=RefundResponse,
    responses={
        202: {"model": RefundResponse},
        502: {"model": RefundResponse},
    },
)
def initiate_admin_seller_order_refund(
    seller_order_id: UUID,
    response: Response,
    payload: AdminCancellationRefundRequest = Body(
        default_factory=AdminCancellationRefundRequest
    ),
    current_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Initiate an admin-only cancellation refund for a cancelled marketplace SellerOrder."""
    try:
        refund = initiate_marketplace_seller_order_refund(
            db,
            seller_order_id=seller_order_id,
            actor_user=current_user,
            amount=payload.amount,
            include_shipping=payload.include_shipping,
            reason=payload.reason,
            speed_requested=payload.speed_requested,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise http_error_for_refund_value_error(exc)

    apply_refund_dispatch_http_status(response, refund)
    return refund


@router.get("/refunds", response_model=RefundListResponse)
def list_all_refunds_for_admin(
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    return_id: UUID | None = None,
    business_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    refund_type: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_at", "updated_at", "amount", "status", "refund_type"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    current_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Platform-wide paginated listing of marketplace refunds for MARKETPLACE_ADMIN."""
    return list_admin_marketplace_refunds(
        db,
        actor_user=current_user,
        order_id=order_id,
        seller_order_id=seller_order_id,
        return_id=return_id,
        business_id=business_id,
        status=status_filter,
        refund_type=refund_type,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )


@router.get("/refunds/{refund_id}", response_model=RefundResponse)
def get_refund_detail_for_admin(
    refund_id: UUID,
    current_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Inspect a marketplace refund record as MARKETPLACE_ADMIN; rejects legacy refunds."""
    try:
        return get_admin_marketplace_refund_by_id(
            db, refund_id=refund_id, actor_user=current_user
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise http_error_for_refund_value_error(exc)


@router.post(
    "/refunds/{refund_id}/submit",
    response_model=RefundResponse,
    responses={
        202: {"model": RefundResponse},
        502: {"model": RefundResponse},
    },
)
def submit_admin_marketplace_refund(
    refund_id: UUID,
    response: Response,
    current_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Submit a pending marketplace refund draft; rejects processing/processed refunds."""
    try:
        refund = submit_marketplace_refund(
            db, refund_id=refund_id, actor_user=current_user
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise http_error_for_refund_value_error(exc)

    apply_refund_dispatch_http_status(response, refund)
    return refund


@router.post("/refunds/{refund_id}/sync", response_model=RefundResponse)
def sync_admin_marketplace_refund(
    refund_id: UUID,
    current_user: User = Depends(require_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Safely synchronize or recover a marketplace refund against Razorpay without resubmitting."""
    try:
        return sync_marketplace_refund(
            db, refund_id=refund_id, actor_user=current_user
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise http_error_for_refund_value_error(exc)
    except (TimeoutError, ConnectionError, OSError, requests.exceptions.RequestException):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to retrieve refund status from Razorpay",
        )
