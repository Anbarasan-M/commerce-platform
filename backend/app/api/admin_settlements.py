from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.settlement import (
    AdminLedgerEntryResponse,
    AdminSettlementApproveRequest,
    AdminSettlementAuditEventResponse,
    AdminSettlementCreateRequest,
    AdminSettlementDetailResponse,
    AdminSettlementFailRequest,
    AdminSettlementItemResponse,
    AdminSettlementListResponse,
    AdminSettlementPayRequest,
    AdminSettlementPreviewRequest,
    AdminSettlementPreviewResponse,
    AdminSettlementResponse,
    AdminSettlementReverseRequest,
    AdminSellerAdjustmentCreateRequest,
)
from app.services.pagination import build_paginated_response
from app.services.settlement_service import (
    DuplicatePayoutReferenceError,
    LedgerEntryAlreadyClaimedError,
    SettlementIdempotencyConflictError,
    SettlementNotFoundError,
    SettlementStateError,
    SettlementValidationError,
    approve_seller_settlement,
    create_seller_settlement_with_status,
    fail_seller_settlement,
    get_settlement_detail_for_admin,
    list_settlements_for_admin,
    mark_seller_settlement_paid,
    preview_seller_settlement,
    record_settlement_correction_adjustment_with_status,
    reverse_paid_settlement_via_adjustment,
)

router = APIRouter(
    prefix="/admin/settlements",
    tags=["Marketplace Admin - Settlements"],
)


def _http_error_for_settlement_exc(
    exc: Exception,
    *,
    validation_status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT,
) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    if isinstance(exc, SettlementNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    if isinstance(
        exc,
        (
            SettlementIdempotencyConflictError,
            DuplicatePayoutReferenceError,
            LedgerEntryAlreadyClaimedError,
            SettlementStateError,
        ),
    ):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    if isinstance(exc, SettlementValidationError):
        return HTTPException(
            status_code=validation_status_code,
            detail=str(exc),
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.post("/preview", response_model=AdminSettlementPreviewResponse)
def preview_admin_settlement(
    payload: AdminSettlementPreviewRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Preview eligible/ineligible ledger entries and proposed net payout for a seller."""
    try:
        preview = preview_seller_settlement(
            db,
            business_id=payload.business_id,
            currency=payload.currency,
            ledger_entry_ids=payload.ledger_entry_ids,
            actor_user=current_user,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)
    return AdminSettlementPreviewResponse(**preview)


@router.get("", response_model=AdminSettlementListResponse)
def list_admin_settlements(
    business_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    settlement_number: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List marketplace seller settlements with admin filters and deterministic pagination."""
    try:
        items, total = list_settlements_for_admin(
            db,
            business_id=business_id,
            status=status_filter,
            currency=currency,
            settlement_number=settlement_number,
            created_from=created_from,
            created_to=created_to,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except SettlementValidationError as exc:
        raise _http_error_for_settlement_exc(
            exc, validation_status_code=status.HTTP_400_BAD_REQUEST
        )
    return build_paginated_response(
        [AdminSettlementResponse.model_validate(item) for item in items],
        total,
        page,
        page_size,
    )


@router.post(
    "",
    response_model=AdminSettlementResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": AdminSettlementResponse},
        201: {"model": AdminSettlementResponse},
    },
)
def create_admin_settlement(
    payload: AdminSettlementCreateRequest,
    response: Response,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Create (or idempotently replay) a pending settlement batch claiming unsettled ledger entries."""
    try:
        settlement, created = create_seller_settlement_with_status(
            db,
            business_id=payload.business_id,
            actor_user=current_user,
            idempotency_key=payload.idempotency_key,
            currency=payload.currency,
            ledger_entry_ids=payload.ledger_entry_ids,
            notes=payload.notes,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    response.status_code = (
        status.HTTP_201_CREATED if created else status.HTTP_200_OK
    )
    return AdminSettlementResponse.model_validate(settlement)


@router.post(
    "/businesses/{business_id}/adjustments",
    response_model=AdminLedgerEntryResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": AdminLedgerEntryResponse},
        201: {"model": AdminLedgerEntryResponse},
    },
)
def create_admin_seller_adjustment(
    business_id: UUID,
    payload: AdminSellerAdjustmentCreateRequest,
    response: Response,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Post an admin-authorized credit or debit corrective seller_adjustment ledger entry."""
    try:
        entry, created = record_settlement_correction_adjustment_with_status(
            db,
            business_id=business_id,
            amount=payload.amount,
            currency=payload.currency,
            description=payload.description,
            actor_user=current_user,
            settlement_id=payload.settlement_id,
            seller_order_id=payload.seller_order_id,
            reference_id=payload.reference_id,
            idempotency_key=payload.idempotency_key,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    response.status_code = (
        status.HTTP_201_CREATED if created else status.HTTP_200_OK
    )
    return AdminLedgerEntryResponse.model_validate(entry)


@router.get("/{settlement_id}", response_model=AdminSettlementDetailResponse)
def get_admin_settlement_detail(
    settlement_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Inspect full admin settlement detail, claimed ledger entries, and audit outbox events."""
    try:
        detail = get_settlement_detail_for_admin(db, settlement_id=settlement_id)
    except SettlementNotFoundError as exc:
        raise _http_error_for_settlement_exc(exc)

    return AdminSettlementDetailResponse(
        settlement=AdminSettlementResponse.model_validate(detail["settlement"]),
        items=[
            AdminSettlementItemResponse(**item) for item in detail["items"]
        ],
        audit_events=[
            AdminSettlementAuditEventResponse.model_validate(ev)
            for ev in detail["audit_events"]
        ],
    )


@router.post("/{settlement_id}/approve", response_model=AdminSettlementResponse)
def approve_admin_settlement(
    settlement_id: UUID,
    payload: AdminSettlementApproveRequest = Body(
        default_factory=AdminSettlementApproveRequest
    ),
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Approve a pending settlement batch after re-verifying balance and ledger integrity."""
    try:
        settlement = approve_seller_settlement(
            db,
            settlement_id=settlement_id,
            actor_user=current_user,
            expected_version=payload.expected_version,
            idempotency_key=payload.idempotency_key,
            notes=payload.notes,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    return AdminSettlementResponse.model_validate(settlement)


@router.post("/{settlement_id}/fail", response_model=AdminSettlementResponse)
def fail_admin_settlement(
    settlement_id: UUID,
    payload: AdminSettlementFailRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Fail a pending or approved settlement and release its claimed ledger entries."""
    try:
        settlement = fail_seller_settlement(
            db,
            settlement_id=settlement_id,
            actor_user=current_user,
            reason=payload.reason,
            expected_version=payload.expected_version,
            idempotency_key=payload.idempotency_key,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    return AdminSettlementResponse.model_validate(settlement)


@router.post("/{settlement_id}/pay", response_model=AdminSettlementResponse)
def mark_admin_settlement_paid(
    settlement_id: UUID,
    payload: AdminSettlementPayRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Record confirmed manual/bank payout details and post the immutable settlement_payout entry."""
    try:
        settlement = mark_seller_settlement_paid(
            db,
            settlement_id=settlement_id,
            actor_user=current_user,
            payout_method=payload.payout_method,
            payout_reference=payload.payout_reference,
            paid_at=payload.paid_at,
            expected_version=payload.expected_version,
            idempotency_key=payload.idempotency_key,
            notes=payload.notes,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    return AdminSettlementResponse.model_validate(settlement)


@router.post("/{settlement_id}/reverse", response_model=AdminLedgerEntryResponse)
def reverse_admin_paid_settlement(
    settlement_id: UUID,
    payload: AdminSettlementReverseRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Compensate an incorrectly paid settlement via an immutable positive seller_adjustment."""
    try:
        entry = reverse_paid_settlement_via_adjustment(
            db,
            settlement_id=settlement_id,
            reason=payload.reason,
            actor_user=current_user,
            idempotency_key=payload.idempotency_key,
        )
    except (
        PermissionError,
        SettlementNotFoundError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        raise _http_error_for_settlement_exc(exc)

    return AdminLedgerEntryResponse.model_validate(entry)
