from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_business_membership
from app.database.dependencies import get_db
from app.models.business_membership import BusinessMembership
from app.schemas.settlement import (
    SellerBalanceSummaryResponse,
    SellerLedgerEntryResponse,
    SellerLedgerListResponse,
    SellerSettlementDetailResponse,
    SellerSettlementItemResponse,
    SellerSettlementListResponse,
    SellerSettlementResponse,
)
from app.services.pagination import build_paginated_response
from app.services.settlement_service import (
    SettlementNotFoundError,
    SettlementValidationError,
    get_settlement_detail_for_seller,
    list_seller_ledger_for_business,
    list_settlements_for_seller,
)

router = APIRouter(
    prefix="/businesses/{business_id}",
    tags=["Seller Settlements & Ledger"],
)


def _http_error_for_seller_settlement_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, SettlementNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    if isinstance(exc, SettlementValidationError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.get("/settlements", response_model=SellerSettlementListResponse)
def list_seller_own_settlements(
    status_filter: str | None = Query(default=None, alias="status"),
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """Read-only list of settlements scoped strictly to the seller's authenticated business."""
    try:
        items, total = list_settlements_for_seller(
            db,
            business_id=membership.business_id,
            status=status_filter,
            created_from=created_from,
            created_to=created_to,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except (SettlementNotFoundError, SettlementValidationError) as exc:
        raise _http_error_for_seller_settlement_exc(exc)

    return build_paginated_response(
        [SellerSettlementResponse.model_validate(item) for item in items],
        total,
        page,
        page_size,
    )


@router.get(
    "/settlements/{settlement_id}",
    response_model=SellerSettlementDetailResponse,
)
def get_seller_own_settlement_detail(
    settlement_id: UUID,
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """Read-only seller view of a single settlement belonging to their business."""
    try:
        detail = get_settlement_detail_for_seller(
            db,
            business_id=membership.business_id,
            settlement_id=settlement_id,
        )
    except SettlementNotFoundError as exc:
        raise _http_error_for_seller_settlement_exc(exc)

    return SellerSettlementDetailResponse(
        settlement=SellerSettlementResponse.model_validate(detail["settlement"]),
        items=[
            SellerSettlementItemResponse(**item) for item in detail["items"]
        ],
    )


@router.get("/ledger", response_model=SellerLedgerListResponse)
def list_seller_own_ledger(
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    entry_type: str | None = None,
    seller_order_id: UUID | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    """Read-only seller view of immutable ledger entries and live available/reserved balances."""
    try:
        result = list_seller_ledger_for_business(
            db,
            business_id=membership.business_id,
            currency=currency,
            entry_type=entry_type,
            seller_order_id=seller_order_id,
            created_from=created_from,
            created_to=created_to,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except (SettlementNotFoundError, SettlementValidationError) as exc:
        raise _http_error_for_seller_settlement_exc(exc)

    total = result["total"]
    paginated = build_paginated_response(
        [SellerLedgerEntryResponse.model_validate(e) for e in result["items"]],
        total,
        page,
        page_size,
    )
    balance_dict = result["balance"]
    return SellerLedgerListResponse(
        balance=SellerBalanceSummaryResponse(
            business_id=result["business_id"],
            currency=result["currency"],
            total_balance=balance_dict["total_balance"],
            available_unsettled_balance=balance_dict["available_unsettled_balance"],
            pending_settlement_balance=balance_dict["pending_settlement_balance"],
            settled_payout_total=balance_dict["settled_payout_total"],
        ),
        **paginated,
    )
