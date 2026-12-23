from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.shipping_tax import (
    ShippingRuleCreateRequest,
    ShippingRuleListResponse,
    ShippingRuleResponse,
    ShippingRuleUpdateRequest,
)
from app.services.shipping_tax_admin_service import (
    RuleConflictError,
    RuleNotFoundError,
    create_shipping_rule,
    get_shipping_rule,
    list_shipping_rules,
    set_shipping_rule_active,
    update_shipping_rule,
)

router = APIRouter(
    prefix="/admin/shipping-rules",
    tags=["Marketplace Admin - Shipping Rules"],
)


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, RuleNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, RuleConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("", response_model=ShippingRuleResponse, status_code=status.HTTP_201_CREATED)
def create_admin_shipping_rule(
    payload: ShippingRuleCreateRequest,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return create_shipping_rule(db, payload)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.get("", response_model=ShippingRuleListResponse)
def list_admin_shipping_rules(
    business_id: UUID | None = Query(default=None),
    scope: Literal["platform_default", "seller"] | None = Query(default=None),
    country_code: str | None = Query(default=None, min_length=2, max_length=2),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    return list_shipping_rules(
        db,
        business_id=business_id,
        scope=scope,
        country_code=country_code,
        currency=currency,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@router.get("/{rule_id}", response_model=ShippingRuleResponse)
def get_admin_shipping_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return get_shipping_rule(db, rule_id)
    except RuleNotFoundError as exc:
        raise _http_err(exc)


@router.patch("/{rule_id}", response_model=ShippingRuleResponse)
def update_admin_shipping_rule(
    rule_id: UUID,
    payload: ShippingRuleUpdateRequest,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return update_shipping_rule(db, rule_id, payload)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{rule_id}/activate", response_model=ShippingRuleResponse)
def activate_admin_shipping_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_shipping_rule_active(db, rule_id, is_active=True)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{rule_id}/deactivate", response_model=ShippingRuleResponse)
def deactivate_admin_shipping_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_shipping_rule_active(db, rule_id, is_active=False)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)
