from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.commission_rule import (
    CommissionRuleCreateRequest,
    CommissionRuleListResponse,
    CommissionRuleResponse,
    CommissionRuleUpdateRequest,
)
from app.services.commission_service import (
    CommissionRuleConflictError,
    CommissionRuleNotFoundError,
    create_commission_rule,
    get_commission_rule_by_id,
    get_effective_default_commission_rule,
    list_commission_rules,
    update_commission_rule,
)

router = APIRouter(
    prefix="/admin/commission-rules",
    tags=["Marketplace Admin - Commission Rules"],
)


def _http_error_for_commission_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    if isinstance(exc, CommissionRuleNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    if isinstance(exc, CommissionRuleConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.get("", response_model=CommissionRuleListResponse)
def list_admin_commission_rules(
    business_id: UUID | None = Query(default=None),
    scope: Literal["default", "seller_override"] | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """List platform default and seller-override commission rules."""
    try:
        return list_commission_rules(
            db,
            business_id=business_id,
            scope=scope,
            is_active=is_active,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise _http_error_for_commission_exc(exc)


@router.get("/default", response_model=CommissionRuleResponse)
def get_admin_default_commission_rule(
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Retrieve the current active platform-default commission rule."""
    try:
        return get_effective_default_commission_rule(db)
    except (CommissionRuleNotFoundError, CommissionRuleConflictError) as exc:
        raise _http_error_for_commission_exc(exc)


@router.get("/{rule_id}", response_model=CommissionRuleResponse)
def get_admin_commission_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Retrieve a single commission rule by ID."""
    try:
        return get_commission_rule_by_id(db, rule_id)
    except CommissionRuleNotFoundError as exc:
        raise _http_error_for_commission_exc(exc)


@router.post(
    "",
    response_model=CommissionRuleResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_admin_commission_rule(
    payload: CommissionRuleCreateRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Create a platform-default or seller-override commission rule."""
    try:
        return create_commission_rule(
            db,
            business_id=payload.business_id,
            rate=payload.rate,
            is_active=payload.is_active,
            actor_user=current_user,
        )
    except (
        PermissionError,
        CommissionRuleNotFoundError,
        CommissionRuleConflictError,
        ValueError,
        TypeError,
    ) as exc:
        raise _http_error_for_commission_exc(exc)


@router.patch("/{rule_id}", response_model=CommissionRuleResponse)
def update_admin_commission_rule(
    rule_id: UUID,
    payload: CommissionRuleUpdateRequest,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Update a commission rule's rate and/or active state without altering historical orders."""
    try:
        return update_commission_rule(
            db,
            rule_id=rule_id,
            rate=payload.rate,
            is_active=payload.is_active,
            actor_user=current_user,
        )
    except (
        PermissionError,
        CommissionRuleNotFoundError,
        CommissionRuleConflictError,
        ValueError,
        TypeError,
    ) as exc:
        raise _http_error_for_commission_exc(exc)


@router.post("/{rule_id}/activate", response_model=CommissionRuleResponse)
def activate_admin_commission_rule(
    rule_id: UUID,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Activate a commission rule, atomically superseding any active rule in the same scope."""
    try:
        return update_commission_rule(
            db,
            rule_id=rule_id,
            is_active=True,
            actor_user=current_user,
        )
    except (
        PermissionError,
        CommissionRuleNotFoundError,
        CommissionRuleConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_commission_exc(exc)


@router.post("/{rule_id}/deactivate", response_model=CommissionRuleResponse)
def deactivate_admin_commission_rule(
    rule_id: UUID,
    current_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    """Deactivate a seller-override commission rule so the seller falls back to default."""
    try:
        return update_commission_rule(
            db,
            rule_id=rule_id,
            is_active=False,
            actor_user=current_user,
        )
    except (
        PermissionError,
        CommissionRuleNotFoundError,
        CommissionRuleConflictError,
        ValueError,
    ) as exc:
        raise _http_error_for_commission_exc(exc)
