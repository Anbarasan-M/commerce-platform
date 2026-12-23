from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.shipping_tax import (
    TaxRuleCreateRequest,
    TaxRuleListResponse,
    TaxRuleResponse,
    TaxRuleUpdateRequest,
)
from app.services.shipping_tax_admin_service import (
    RuleConflictError,
    RuleNotFoundError,
    create_tax_rule,
    get_tax_rule,
    list_tax_rules,
    set_tax_rule_active,
    update_tax_rule,
)

router = APIRouter(
    prefix="/admin/tax-rules",
    tags=["Marketplace Admin - Tax Rules"],
)


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, RuleNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, RuleConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("", response_model=TaxRuleResponse, status_code=status.HTTP_201_CREATED)
def create_admin_tax_rule(
    payload: TaxRuleCreateRequest,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return create_tax_rule(db, payload)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.get("", response_model=TaxRuleListResponse)
def list_admin_tax_rules(
    tax_class: str | None = Query(default=None, min_length=1, max_length=50),
    country_code: str | None = Query(default=None, min_length=2, max_length=2),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    return list_tax_rules(
        db,
        tax_class=tax_class,
        country_code=country_code,
        currency=currency,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@router.get("/{rule_id}", response_model=TaxRuleResponse)
def get_admin_tax_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return get_tax_rule(db, rule_id)
    except RuleNotFoundError as exc:
        raise _http_err(exc)


@router.patch("/{rule_id}", response_model=TaxRuleResponse)
def update_admin_tax_rule(
    rule_id: UUID,
    payload: TaxRuleUpdateRequest,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return update_tax_rule(db, rule_id, payload)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{rule_id}/activate", response_model=TaxRuleResponse)
def activate_admin_tax_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_tax_rule_active(db, rule_id, is_active=True)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{rule_id}/deactivate", response_model=TaxRuleResponse)
def deactivate_admin_tax_rule(
    rule_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_tax_rule_active(db, rule_id, is_active=False)
    except (RuleNotFoundError, RuleConflictError, ValueError) as exc:
        raise _http_err(exc)
