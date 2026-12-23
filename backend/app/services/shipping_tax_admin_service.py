"""Admin CRUD services for ShippingRule and TaxRule configuration (R6-4.5).

Updates or deactivations NEVER mutate historical Order, SellerOrder, or OrderItem
snapshots or totals.
"""

from datetime import datetime, timezone
from math import ceil
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.shipping_rule import ShippingRule
from app.models.tax_rule import TaxRule
from app.schemas.shipping_tax import (
    ShippingRuleCreateRequest,
    ShippingRuleUpdateRequest,
    TaxRuleCreateRequest,
    TaxRuleUpdateRequest,
)


class RuleNotFoundError(ValueError):
    """Raised when a shipping or tax rule (or referenced seller) does not exist."""


class RuleConflictError(ValueError):
    """Raised when an active shipping or tax rule overlaps an existing active rule at equal specificity and priority."""


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _windows_overlap(
    start_a: datetime | None,
    end_a: datetime | None,
    start_b: datetime | None,
    end_b: datetime | None,
) -> bool:
    sa = _ensure_utc(start_a)
    ea = _ensure_utc(end_a)
    sb = _ensure_utc(start_b)
    eb = _ensure_utc(end_b)
    # Half-open intervals [start, end) overlap unless one ends <= the other starts.
    if ea is not None and sb is not None and ea <= sb:
        return False
    if eb is not None and sa is not None and eb <= sa:
        return False
    return True


def _region_key(region: str | None) -> str | None:
    return region.strip().lower() if region else None


def _check_shipping_conflict(
    db: Session,
    *,
    business_id: UUID | None,
    country_code: str | None,
    region: str | None,
    currency: str,
    priority: int,
    effective_from: datetime | None,
    effective_until: datetime | None,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(ShippingRule).where(
        ShippingRule.is_active.is_(True),
        ShippingRule.currency == currency,
        ShippingRule.priority == priority,
        (ShippingRule.business_id == business_id)
        if business_id is not None
        else ShippingRule.business_id.is_(None),
        (ShippingRule.country_code == country_code)
        if country_code is not None
        else ShippingRule.country_code.is_(None),
    )
    if exclude_id is not None:
        stmt = stmt.where(ShippingRule.id != exclude_id)

    target_region = _region_key(region)
    for existing in db.execute(stmt).scalars().all():
        if _region_key(existing.region) == target_region and _windows_overlap(
            existing.effective_from,
            existing.effective_until,
            effective_from,
            effective_until,
        ):
            raise RuleConflictError(
                "An overlapping active shipping rule already exists with the same scope, destination, currency, and priority"
            )


def _check_tax_conflict(
    db: Session,
    *,
    country_code: str | None,
    region: str | None,
    tax_class: str,
    currency: str | None,
    priority: int,
    effective_from: datetime | None,
    effective_until: datetime | None,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(TaxRule).where(
        TaxRule.is_active.is_(True),
        TaxRule.tax_class == tax_class,
        TaxRule.priority == priority,
        (TaxRule.country_code == country_code)
        if country_code is not None
        else TaxRule.country_code.is_(None),
        (TaxRule.currency == currency)
        if currency is not None
        else TaxRule.currency.is_(None),
    )
    if exclude_id is not None:
        stmt = stmt.where(TaxRule.id != exclude_id)

    target_region = _region_key(region)
    for existing in db.execute(stmt).scalars().all():
        if _region_key(existing.region) == target_region and _windows_overlap(
            existing.effective_from,
            existing.effective_until,
            effective_from,
            effective_until,
        ):
            raise RuleConflictError(
                "An overlapping active tax rule already exists with the same class, destination, currency, and priority"
            )


# ---------------------------------------------------------------------------
# Shipping Rules
# ---------------------------------------------------------------------------


def create_shipping_rule(db: Session, data: ShippingRuleCreateRequest) -> ShippingRule:
    if data.business_id is not None:
        biz = db.execute(
            select(Business.id).where(Business.id == data.business_id)
        ).scalar_one_or_none()
        if biz is None:
            raise RuleNotFoundError("Seller business not found")

    if data.is_active:
        _check_shipping_conflict(
            db,
            business_id=data.business_id,
            country_code=data.country_code,
            region=data.region,
            currency=data.currency,
            priority=data.priority,
            effective_from=data.effective_from,
            effective_until=data.effective_until,
        )

    rule = ShippingRule(
        business_id=data.business_id,
        country_code=data.country_code,
        region=data.region,
        currency=data.currency,
        flat_rate=data.flat_rate,
        free_shipping_threshold=data.free_shipping_threshold,
        priority=data.priority,
        is_active=data.is_active,
        effective_from=_ensure_utc(data.effective_from),
        effective_until=_ensure_utc(data.effective_until),
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


def list_shipping_rules(
    db: Session,
    *,
    business_id: UUID | None = None,
    scope: str | None = None,
    country_code: str | None = None,
    currency: str | None = None,
    is_active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    stmt = select(ShippingRule)
    if scope == "platform_default":
        stmt = stmt.where(ShippingRule.business_id.is_(None))
    elif scope == "seller":
        stmt = stmt.where(ShippingRule.business_id.is_not(None))
    if business_id is not None:
        stmt = stmt.where(ShippingRule.business_id == business_id)
    if country_code:
        stmt = stmt.where(ShippingRule.country_code == country_code.strip().upper())
    if currency:
        stmt = stmt.where(ShippingRule.currency == currency.strip().upper())
    if is_active is not None:
        stmt = stmt.where(ShippingRule.is_active.is_(is_active))

    total = int(
        db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    )
    total_pages = ceil(total / page_size) if total else 0
    items = (
        db.execute(
            stmt.order_by(
                ShippingRule.is_active.desc(),
                ShippingRule.priority.desc(),
                ShippingRule.created_at.desc(),
                ShippingRule.id.asc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_shipping_rule(db: Session, rule_id: UUID) -> ShippingRule:
    rule = db.get(ShippingRule, rule_id)
    if rule is None:
        raise RuleNotFoundError("Shipping rule not found")
    return rule


def update_shipping_rule(
    db: Session,
    rule_id: UUID,
    data: ShippingRuleUpdateRequest,
) -> ShippingRule:
    rule = db.execute(
        select(ShippingRule)
        .where(ShippingRule.id == rule_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if rule is None:
        raise RuleNotFoundError("Shipping rule not found")

    patch = data.model_dump(exclude_unset=True)
    new_country = patch.get("country_code", rule.country_code)
    new_region = patch.get("region", rule.region)
    new_currency = patch.get("currency", rule.currency)
    new_priority = patch.get("priority", rule.priority)
    new_active = patch.get("is_active", rule.is_active)
    new_from = _ensure_utc(patch["effective_from"]) if "effective_from" in patch else _ensure_utc(rule.effective_from)
    new_until = _ensure_utc(patch["effective_until"]) if "effective_until" in patch else _ensure_utc(rule.effective_until)

    if new_currency is None:
        raise ValueError("currency cannot be null")
    if new_country is None and new_region is not None:
        raise ValueError("region cannot be set when country_code is wildcard (null)")
    if new_from is not None and new_until is not None and new_until <= new_from:
        raise ValueError("effective_until must be after effective_from")

    if new_active:
        _check_shipping_conflict(
            db,
            business_id=rule.business_id,
            country_code=new_country,
            region=new_region,
            currency=new_currency,
            priority=new_priority,
            effective_from=new_from,
            effective_until=new_until,
            exclude_id=rule.id,
        )

    for field, value in patch.items():
        if field in {"effective_from", "effective_until"}:
            setattr(rule, field, _ensure_utc(value))
        else:
            setattr(rule, field, value)

    db.commit()
    db.refresh(rule)
    return rule


def set_shipping_rule_active(
    db: Session,
    rule_id: UUID,
    *,
    is_active: bool,
) -> ShippingRule:
    return update_shipping_rule(
        db, rule_id, ShippingRuleUpdateRequest(is_active=is_active)
    )


# ---------------------------------------------------------------------------
# Tax Rules
# ---------------------------------------------------------------------------


def create_tax_rule(db: Session, data: TaxRuleCreateRequest) -> TaxRule:
    if data.is_active:
        _check_tax_conflict(
            db,
            country_code=data.country_code,
            region=data.region,
            tax_class=data.tax_class,
            currency=data.currency,
            priority=data.priority,
            effective_from=data.effective_from,
            effective_until=data.effective_until,
        )

    rule = TaxRule(
        country_code=data.country_code,
        region=data.region,
        tax_class=data.tax_class,
        tax_name=data.tax_name,
        rate=data.rate,
        currency=data.currency,
        priority=data.priority,
        is_active=data.is_active,
        effective_from=_ensure_utc(data.effective_from),
        effective_until=_ensure_utc(data.effective_until),
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


def list_tax_rules(
    db: Session,
    *,
    tax_class: str | None = None,
    country_code: str | None = None,
    currency: str | None = None,
    is_active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    stmt = select(TaxRule)
    if tax_class:
        stmt = stmt.where(TaxRule.tax_class == tax_class.strip().lower())
    if country_code:
        stmt = stmt.where(TaxRule.country_code == country_code.strip().upper())
    if currency:
        stmt = stmt.where(TaxRule.currency == currency.strip().upper())
    if is_active is not None:
        stmt = stmt.where(TaxRule.is_active.is_(is_active))

    total = int(
        db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    )
    total_pages = ceil(total / page_size) if total else 0
    items = (
        db.execute(
            stmt.order_by(
                TaxRule.is_active.desc(),
                TaxRule.priority.desc(),
                TaxRule.created_at.desc(),
                TaxRule.id.asc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_tax_rule(db: Session, rule_id: UUID) -> TaxRule:
    rule = db.get(TaxRule, rule_id)
    if rule is None:
        raise RuleNotFoundError("Tax rule not found")
    return rule


def update_tax_rule(
    db: Session,
    rule_id: UUID,
    data: TaxRuleUpdateRequest,
) -> TaxRule:
    rule = db.execute(
        select(TaxRule)
        .where(TaxRule.id == rule_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if rule is None:
        raise RuleNotFoundError("Tax rule not found")

    patch = data.model_dump(exclude_unset=True)
    new_country = patch.get("country_code", rule.country_code)
    new_region = patch.get("region", rule.region)
    new_class = patch.get("tax_class", rule.tax_class)
    new_currency = patch.get("currency", rule.currency)
    new_priority = patch.get("priority", rule.priority)
    new_active = patch.get("is_active", rule.is_active)
    new_from = _ensure_utc(patch["effective_from"]) if "effective_from" in patch else _ensure_utc(rule.effective_from)
    new_until = _ensure_utc(patch["effective_until"]) if "effective_until" in patch else _ensure_utc(rule.effective_until)

    if new_class is None:
        raise ValueError("tax_class cannot be null")
    if new_country is None and new_region is not None:
        raise ValueError("region cannot be set when country_code is wildcard (null)")
    if new_from is not None and new_until is not None and new_until <= new_from:
        raise ValueError("effective_until must be after effective_from")

    if new_active:
        _check_tax_conflict(
            db,
            country_code=new_country,
            region=new_region,
            tax_class=new_class,
            currency=new_currency,
            priority=new_priority,
            effective_from=new_from,
            effective_until=new_until,
            exclude_id=rule.id,
        )

    for field, value in patch.items():
        if field in {"effective_from", "effective_until"}:
            setattr(rule, field, _ensure_utc(value))
        else:
            setattr(rule, field, value)

    db.commit()
    db.refresh(rule)
    return rule


def set_tax_rule_active(
    db: Session,
    rule_id: UUID,
    *,
    is_active: bool,
) -> TaxRule:
    return update_tax_rule(db, rule_id, TaxRuleUpdateRequest(is_active=is_active))
