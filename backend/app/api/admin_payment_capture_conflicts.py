from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
import razorpay.errors
import requests
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.core.error_handling import ExternalServiceError
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.payment_capture_conflict import (
    AdminConflictRecoverRequest,
    AdminConflictRecoverResponse,
    AdminConflictRefundRequest,
    AdminConflictRefundResponse,
    ConflictDetectionSource,
    ConflictStatus,
    PaymentCaptureConflictDetailResponse,
    PaymentCaptureConflictListResponse,
)
from app.services.capture_conflict_service import (
    get_orphaned_refund_for_conflict,
    get_payment_capture_conflict_detail_for_admin,
    list_payment_capture_conflicts_for_admin,
    recover_conflict_via_admin_api,
    refund_conflict_via_admin_api,
    sync_conflict_refund_via_admin_api,
    to_admin_conflict_refund_response,
)
from app.services.payment_service import (
    CaptureConflictAlreadyResolvedError,
    CaptureConflictNotFoundError,
    RecoveryEligibilityError,
)

router = APIRouter(
    prefix="/admin/payment-capture-conflicts",
    tags=["Marketplace Admin - Payment Capture Conflicts"],
)


def _http_error_for_conflict_value_error(exc: ValueError) -> HTTPException:
    msg = str(exc)
    lowered = msg.lower()
    if "not found" in lowered:
        code = status.HTTP_404_NOT_FOUND
    elif any(
        token in lowered
        for token in (
            "exceeds",
            "must be positive",
            "invalid refund speed",
            "created_from cannot be after",
            "must not be empty",
        )
    ):
        code = status.HTTP_422_UNPROCESSABLE_CONTENT
    else:
        code = status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=msg)


def _apply_conflict_refund_http_status(
    response: Response,
    refund_status: str,
) -> None:
    if refund_status in {"pending", "processing"}:
        response.status_code = status.HTTP_202_ACCEPTED
    elif refund_status == "failed":
        response.status_code = status.HTTP_502_BAD_GATEWAY
    else:
        response.status_code = status.HTTP_200_OK


@router.get(
    "",
    response_model=PaymentCaptureConflictListResponse,
    summary="List payment capture conflicts",
)
def list_payment_capture_conflicts(
    status_filter: ConflictStatus | None = Query(default=None, alias="status"),
    payment_id: UUID | None = None,
    order_id: UUID | None = None,
    gateway_payment_id: str | None = Query(default=None, max_length=255),
    detected_via: ConflictDetectionSource | None = None,
    created_from: datetime | date | None = None,
    created_to: datetime | date | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal[
        "created_at", "resolved_at", "status", "captured_amount"
    ] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List orphaned payment capture conflicts for active MARKETPLACE_ADMIN review."""
    try:
        return list_payment_capture_conflicts_for_admin(
            db,
            status=status_filter,
            payment_id=payment_id,
            order_id=order_id,
            gateway_payment_id=gateway_payment_id,
            detected_via=detected_via,
            created_from=created_from,
            created_to=created_to,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)


@router.get(
    "/{conflict_id}",
    response_model=PaymentCaptureConflictDetailResponse,
    summary="Get payment capture conflict detail",
    responses={404: {"description": "Conflict not found"}},
)
def get_payment_capture_conflict_detail(
    conflict_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Inspect a payment capture conflict along with payment, order, seller orders, and audit history."""
    try:
        return get_payment_capture_conflict_detail_for_admin(
            db, conflict_id=conflict_id
        )
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)


@router.post(
    "/{conflict_id}/recover",
    response_model=AdminConflictRecoverResponse,
    summary="Recover order for payment capture conflict (Option A)",
    responses={
        404: {"description": "Conflict not found"},
        409: {"description": "Conflict resolved or ineligible for recovery"},
        502: {"description": "Payment gateway communication failure"},
    },
)
def recover_payment_capture_conflict_endpoint(
    conflict_id: UUID,
    payload: AdminConflictRecoverRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Execute Option A orphaned capture recovery via the canonical recovery service."""
    try:
        result = recover_conflict_via_admin_api(
            db,
            conflict_id=conflict_id,
            actor_user=current_user,
            resolution_notes=payload.resolution_notes,
        )
        return AdminConflictRecoverResponse(**result)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except CaptureConflictNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except (CaptureConflictAlreadyResolvedError, RecoveryEligibilityError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)
    except (
        ExternalServiceError,
        razorpay.errors.BadRequestError,
        razorpay.errors.GatewayError,
        razorpay.errors.ServerError,
        TimeoutError,
        ConnectionError,
        OSError,
        requests.exceptions.RequestException,
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to verify captured payment status with Razorpay",
        )


@router.post(
    "/{conflict_id}/refund",
    response_model=AdminConflictRefundResponse,
    summary="Initiate orphaned capture refund for conflict (Option B)",
    responses={
        200: {"model": AdminConflictRefundResponse},
        202: {"model": AdminConflictRefundResponse},
        404: {"description": "Conflict not found"},
        409: {"description": "Conflict resolved or ineligible for orphaned refund"},
        502: {"model": AdminConflictRefundResponse},
    },
)
def refund_payment_capture_conflict_endpoint(
    conflict_id: UUID,
    response: Response,
    payload: AdminConflictRefundRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Execute Option B orphaned capture refund using the conflict's exact gateway payment ID."""
    try:
        res_payload = refund_conflict_via_admin_api(
            db,
            conflict_id=conflict_id,
            actor_user=current_user,
            amount=payload.amount,
            resolution_notes=payload.resolution_notes,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except CaptureConflictNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except (CaptureConflictAlreadyResolvedError, RecoveryEligibilityError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)
    except (
        ExternalServiceError,
        razorpay.errors.BadRequestError,
        razorpay.errors.GatewayError,
        razorpay.errors.ServerError,
        TimeoutError,
        ConnectionError,
        OSError,
        requests.exceptions.RequestException,
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to communicate with payment gateway",
        )

    _apply_conflict_refund_http_status(response, res_payload.refund_status)
    return res_payload


@router.get(
    "/{conflict_id}/refund",
    response_model=AdminConflictRefundResponse,
    summary="Get orphaned refund associated with conflict",
    responses={404: {"description": "Conflict or associated refund not found"}},
)
def get_payment_capture_conflict_refund_endpoint(
    conflict_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Retrieve the orphaned capture refund scoped strictly to this conflict."""
    try:
        conflict, refund = get_orphaned_refund_for_conflict(
            db, conflict_id=conflict_id
        )
        return to_admin_conflict_refund_response(conflict, refund)
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)


@router.post(
    "/{conflict_id}/refund/sync",
    response_model=AdminConflictRefundResponse,
    summary="Synchronize orphaned refund status for conflict",
    responses={
        200: {"model": AdminConflictRefundResponse},
        202: {"model": AdminConflictRefundResponse},
        404: {"description": "Conflict or associated refund not found"},
        409: {"description": "Refund sync validation or state conflict"},
        502: {"model": AdminConflictRefundResponse},
    },
)
def sync_payment_capture_conflict_refund_endpoint(
    conflict_id: UUID,
    response: Response,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Synchronize the conflict's associated orphaned capture refund with Razorpay."""
    try:
        res_payload = sync_conflict_refund_via_admin_api(
            db,
            conflict_id=conflict_id,
            actor_user=current_user,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise _http_error_for_conflict_value_error(exc)
    except (
        ExternalServiceError,
        razorpay.errors.BadRequestError,
        razorpay.errors.GatewayError,
        razorpay.errors.ServerError,
        TimeoutError,
        ConnectionError,
        OSError,
        requests.exceptions.RequestException,
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to retrieve refund status from Razorpay",
        )

    _apply_conflict_refund_http_status(response, res_payload.refund_status)
    return res_payload
