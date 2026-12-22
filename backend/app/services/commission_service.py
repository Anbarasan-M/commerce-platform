from decimal import Decimal, ROUND_HALF_UP
from math import ceil
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, MultipleResultsFound
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.commission_rule import CommissionRule
from app.models.seller_order import SellerOrder
from app.models.user import User


class CommissionRuleNotFoundError(ValueError):
    """Raised when a requested commission rule does not exist."""


class CommissionRuleConflictError(ValueError):
    """Raised when a commission rule operation would violate uniqueness or leave no default."""

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.0001")
TWO_DECIMAL_SCALE = 2

# All financial columns use Numeric(12, 2) and RAZORPAY minor units of 100 per major unit;
# reject known ISO-4217 zero- or three-decimal currencies so minor-unit math cannot mis-scale.
_NON_TWO_DECIMAL_CURRENCIES = frozenset(
    {
        "BHD",
        "BIF",
        "CLF",
        "CLP",
        "DJF",
        "GNF",
        "IQD",
        "ISK",
        "JOD",
        "JPY",
        "KMF",
        "KRW",
        "KWD",
        "LYD",
        "OMR",
        "PYG",
        "RWF",
        "TND",
        "UGX",
        "UYI",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)


def _require_decimal(value: Decimal, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal, never float")
    return value


def _require_marketplace_admin(actor_user: User) -> None:
    if actor_user is None or "MARKETPLACE_ADMIN" not in actor_user.role_names:
        raise PermissionError(
            "Only MARKETPLACE_ADMIN can manage marketplace commission rules"
        )


def _validate_rate(rate: Decimal) -> Decimal:
    rate = _require_decimal(rate, "rate").quantize(
        RATE_QUANT, rounding=ROUND_HALF_UP
    )
    if rate < Decimal("0.0000") or rate > Decimal("1.0000"):
        raise ValueError("Commission rate must be between 0 and 1")
    return rate


def compute_commissionable_amount(
    *,
    subtotal: Decimal,
    discount_amount: Decimal = Decimal("0.00"),
) -> Decimal:
    """
    Compute the commissionable merchandise base using Decimal ROUND_HALF_UP.

    Commissionable base = max(0.00, subtotal - discount_amount).
    Shipping fees and taxes are excluded from marketplace commission.
    """
    sub = _require_decimal(subtotal, "subtotal")
    disc = _require_decimal(discount_amount, "discount_amount")
    if sub < Decimal("0.00") or disc < Decimal("0.00"):
        raise ValueError("Subtotal and discount_amount must be non-negative")
    base = max(Decimal("0.00"), sub - disc)
    return base.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def set_platform_default_commission_rate(
    db: Session,
    *,
    rate: Decimal,
    actor_user: User,
) -> CommissionRule:
    """Create a new active platform-default commission rule, deactivating the previous one."""
    _require_marketplace_admin(actor_user)
    normalized_rate = _validate_rate(rate)

    try:
        active_rules = (
            db.execute(
                select(CommissionRule).where(
                    CommissionRule.business_id.is_(None),
                    CommissionRule.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for rule in active_rules:
            rule.is_active = False
        db.flush()

        new_rule = CommissionRule(
            business_id=None,
            rate=normalized_rate,
            is_active=True,
            created_by_user_id=actor_user.id,
        )
        db.add(new_rule)
        db.commit()
        db.refresh(new_rule)
        return new_rule
    except Exception:
        db.rollback()
        raise


def set_seller_commission_override(
    db: Session,
    *,
    business_id: UUID,
    rate: Decimal,
    actor_user: User,
) -> CommissionRule:
    """Create an active seller-specific commission override, deactivating any prior override."""
    _require_marketplace_admin(actor_user)
    normalized_rate = _validate_rate(rate)

    business = db.get(Business, business_id)
    if business is None:
        raise ValueError("Seller business not found")

    try:
        active_rules = (
            db.execute(
                select(CommissionRule).where(
                    CommissionRule.business_id == business_id,
                    CommissionRule.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for rule in active_rules:
            rule.is_active = False
        db.flush()

        new_rule = CommissionRule(
            business_id=business_id,
            rate=normalized_rate,
            is_active=True,
            created_by_user_id=actor_user.id,
        )
        db.add(new_rule)
        db.commit()
        db.refresh(new_rule)
        return new_rule
    except Exception:
        db.rollback()
        raise


def deactivate_seller_commission_override(
    db: Session,
    *,
    business_id: UUID,
    actor_user: User,
) -> int:
    """Deactivate seller-specific commission override so the seller uses platform default."""
    _require_marketplace_admin(actor_user)
    try:
        active_rules = (
            db.execute(
                select(CommissionRule).where(
                    CommissionRule.business_id == business_id,
                    CommissionRule.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for rule in active_rules:
            rule.is_active = False
        db.commit()
        return len(active_rules)
    except Exception:
        db.rollback()
        raise


def resolve_effective_commission_rate(
    db: Session,
    business_id: UUID,
) -> Decimal:
    """
    Resolve effective Decimal commission rate for a seller:
      1. Active seller-specific CommissionRule override
      2. Business.default_commission_rate (if explicitly set during approval)
      3. Active platform-default CommissionRule (business_id IS NULL)

    Raises ValueError if no active valid commission rule is configured.
    """
    seller_rule = db.execute(
        select(CommissionRule).where(
            CommissionRule.business_id == business_id,
            CommissionRule.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if seller_rule is not None:
        return _validate_rate(Decimal(str(seller_rule.rate)))

    business = db.get(Business, business_id)
    if business is not None and business.default_commission_rate is not None:
        return _validate_rate(Decimal(str(business.default_commission_rate)))

    default_rule = db.execute(
        select(CommissionRule).where(
            CommissionRule.business_id.is_(None),
            CommissionRule.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if default_rule is not None:
        return _validate_rate(Decimal(str(default_rule.rate)))

    raise ValueError(
        "No active commission rule configured for seller or marketplace default"
    )


def calculate_commission_amounts(
    *,
    subtotal: Decimal,
    discount_amount: Decimal,
    shipping_fee: Decimal,
    gateway_fee_amount: Decimal,
    rate: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """
    Compute (commission_rate, commission_amount, net_seller_amount) using Decimal ROUND_HALF_UP.

    net_seller_amount = (commissionable + shipping_fee) - commission_amount - gateway_fee_amount.
    """
    normalized_rate = _validate_rate(rate)
    ship = _require_decimal(shipping_fee, "shipping_fee").quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    gw_fee = _require_decimal(gateway_fee_amount, "gateway_fee_amount").quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if ship < Decimal("0.00") or gw_fee < Decimal("0.00"):
        raise ValueError("shipping_fee and gateway_fee_amount must be non-negative")

    commissionable = compute_commissionable_amount(
        subtotal=subtotal,
        discount_amount=discount_amount,
    )
    commission_amount = (commissionable * normalized_rate).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    net_seller_amount = (
        commissionable + ship - commission_amount - gw_fee
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return normalized_rate, commission_amount, net_seller_amount


def snapshot_seller_order_commission(
    db: Session,
    seller_order: SellerOrder,
    *,
    force_recalculate: bool = False,
) -> SellerOrder:
    """
    Record effective commission_rate, commission_amount, and net_seller_amount
    onto a SellerOrder without committing.

    Once recorded, existing SellerOrders retain their historical snapshot even if
    commission rules subsequently change (unless force_recalculate=True explicitly).
    """
    if (
        not force_recalculate
        and (
            seller_order.commission_amount != Decimal("0.00")
            or seller_order.net_seller_amount != Decimal("0.00")
        )
    ):
        return seller_order

    rate = resolve_effective_commission_rate(db, seller_order.business_id)
    normalized_rate, commission_amount, net_seller_amount = (
        calculate_commission_amounts(
            subtotal=Decimal(str(seller_order.subtotal)),
            discount_amount=Decimal(str(seller_order.discount_amount)),
            shipping_fee=Decimal(str(seller_order.shipping_fee)),
            gateway_fee_amount=Decimal(str(seller_order.gateway_fee_amount)),
            rate=rate,
        )
    )
    seller_order.commission_rate = normalized_rate
    seller_order.commission_amount = commission_amount
    seller_order.net_seller_amount = net_seller_amount
    return seller_order


def _extract_weight_decimal(raw_weight: object) -> Decimal:
    if raw_weight is None or isinstance(raw_weight, (bool, float)):
        raise TypeError("SellerOrder total_amount must be a Decimal, never float")
    weight = raw_weight if isinstance(raw_weight, Decimal) else Decimal(str(raw_weight))
    if not weight.is_finite():
        raise ValueError("SellerOrder allocation weight must be finite")
    if weight < Decimal("0.00"):
        raise ValueError("SellerOrder allocation weight cannot be negative")
    return weight


def _decimal_to_scaled_int(value: Decimal, target_scale: int) -> int:
    """Convert a finite Decimal exactly into integer units at 10**(-target_scale)."""
    tup = value.as_tuple()
    digits_int = int("".join(str(d) for d in tup.digits)) if tup.digits else 0
    if tup.sign:
        digits_int = -digits_int
    exp = tup.exponent
    if not isinstance(exp, int):
        raise ValueError("Decimal value must be finite")
    shift = exp + target_scale
    if shift < 0:
        raise ValueError(f"Decimal precision exceeds scale {target_scale}")
    return digits_int * (10**shift)


def allocate_gateway_fee_deterministically(
    seller_orders: list[SellerOrder],
    total_gateway_fee: Decimal,
) -> dict[UUID, Decimal]:
    """
    Deterministically allocate an actual captured gateway fee across SellerOrders
    proportionally by total_amount using the two-decimal minor-unit largest-remainder method.

    Currency invariant:
      All platform monetary fields use Numeric(12, 2) / MONEY_QUANT = Decimal("0.01")
      (100 minor units per major currency unit, e.g., paise for INR). Known non-two-decimal
      ISO currencies and sub-minor-unit fees are rejected explicitly.

    Algorithm:
      1. Validate finite non-negative fee aligned to 0.01 and non-negative SellerOrder weights.
      2. Compute each SellerOrder's base share rounded down (ROUND_DOWN via exact integer
         floor division in minor units) so sum(base_shares) <= total_gateway_fee.
      3. Distribute the exact remaining minor units (+0.01 each) in descending order of exact
         fractional remainder, resolving equal remainders deterministically by SellerOrder.id ASC.

    Guarantees non-negative allocations summing strictly to total_gateway_fee under all valid
    inputs (including tiny fees across many equal SellerOrders and Numeric(12, 2) extremes).
    """
    raw_fee = _require_decimal(total_gateway_fee, "total_gateway_fee")
    if not raw_fee.is_finite():
        raise ValueError("total_gateway_fee must be finite")
    if raw_fee < Decimal("0.00"):
        raise ValueError("total_gateway_fee cannot be negative")

    fee = raw_fee.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if fee != raw_fee:
        raise ValueError(
            "total_gateway_fee must conform to two-decimal minor currency units (0.01)"
        )

    if not seller_orders:
        if fee > Decimal("0.00"):
            raise ValueError(
                "Cannot allocate a positive gateway fee across an empty SellerOrder list"
            )
        return {}

    ordered = sorted(seller_orders, key=lambda so: so.id)
    if len({so.id for so in ordered}) != len(ordered):
        raise ValueError("Duplicate SellerOrder ID in fee allocation")

    currencies: set[str] = set()
    for so in ordered:
        cur = (so.currency or "").strip().upper()
        if len(cur) != 3:
            raise ValueError("SellerOrder currency must be a 3-letter ISO code")
        if cur in _NON_TWO_DECIMAL_CURRENCIES:
            raise ValueError(
                f"Unsupported non-two-decimal currency '{cur}' for Numeric(12, 2) fee allocation"
            )
        currencies.add(cur)
    if len(currencies) > 1:
        raise ValueError("Cannot allocate gateway fee across mixed currencies")

    weights = [(so, _extract_weight_decimal(so.total_amount)) for so in ordered]

    if fee == Decimal("0.00"):
        return {so.id: Decimal("0.00") for so in ordered}

    total_weight = sum((w for _, w in weights), Decimal("0.00"))
    if total_weight <= Decimal("0.00"):
        raise ValueError(
            "Cannot allocate a positive gateway fee when all SellerOrder totals are zero"
        )

    if len(ordered) == 1:
        return {ordered[0].id: fee}

    fee_minor = _decimal_to_scaled_int(fee, TWO_DECIMAL_SCALE)
    max_weight_scale = max(
        max(0, -w.as_tuple().exponent) for _, w in weights
    )
    scaled_weights = [
        (so, _decimal_to_scaled_int(w, max_weight_scale))
        for so, w in weights
    ]
    total_weight_scaled = sum(w_int for _, w_int in scaled_weights)

    alloc_minor: dict[UUID, int] = {}
    rem_entries: list[tuple[int, UUID]] = []
    allocated_minor_sum = 0

    for so, w_int in scaled_weights:
        if w_int == 0:
            alloc_minor[so.id] = 0
            continue
        base_minor, rem_num = divmod(fee_minor * w_int, total_weight_scaled)
        alloc_minor[so.id] = base_minor
        allocated_minor_sum += base_minor
        rem_entries.append((rem_num, so.id))

    remaining_minor = fee_minor - allocated_minor_sum
    rem_entries.sort(key=lambda item: (-item[0], item[1]))
    for _, target_id in rem_entries[:remaining_minor]:
        alloc_minor[target_id] += 1

    return {
        so.id: Decimal(alloc_minor[so.id]).scaleb(-TWO_DECIMAL_SCALE).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        for so in ordered
    }


def _serialize_commission_rule(
    rule: CommissionRule,
    business: Business | None = None,
) -> dict:
    return {
        "id": rule.id,
        "business_id": rule.business_id,
        "business_name": business.name if business is not None else None,
        "business_slug": business.slug if business is not None else None,
        "scope": "default" if rule.business_id is None else "seller_override",
        "rate": Decimal(str(rule.rate)).quantize(RATE_QUANT, rounding=ROUND_HALF_UP),
        "is_active": rule.is_active,
        "created_by_user_id": rule.created_by_user_id,
        "created_at": rule.created_at,
        "updated_at": rule.updated_at,
    }


def list_commission_rules(
    db: Session,
    *,
    business_id: UUID | None = None,
    scope: str | None = None,
    is_active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List platform default and seller-override commission rules with pagination."""
    stmt = select(CommissionRule)
    if scope == "default":
        stmt = stmt.where(CommissionRule.business_id.is_(None))
    elif scope == "seller_override":
        stmt = stmt.where(CommissionRule.business_id.is_not(None))
    elif scope is not None:
        raise ValueError("scope must be 'default' or 'seller_override'")

    if business_id is not None:
        stmt = stmt.where(CommissionRule.business_id == business_id)
    if is_active is not None:
        stmt = stmt.where(CommissionRule.is_active.is_(is_active))

    total = db.execute(
        select(func.count()).select_from(stmt.subquery())
    ).scalar_one()
    total_pages = ceil(total / page_size) if total else 0
    skip = (page - 1) * page_size
    if total == 0 or skip >= total:
        return {
            "items": [],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    scope_rank = case((CommissionRule.business_id.is_(None), 0), else_=1)
    rules = list(
        db.execute(
            stmt.order_by(
                CommissionRule.is_active.desc(),
                scope_rank.asc(),
                CommissionRule.created_at.desc(),
                CommissionRule.id.desc(),
            )
            .offset(skip)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    biz_ids = {r.business_id for r in rules if r.business_id is not None}
    biz_map: dict[UUID, Business] = {}
    if biz_ids:
        biz_rows = (
            db.execute(select(Business).where(Business.id.in_(biz_ids)))
            .scalars()
            .all()
        )
        biz_map = {b.id: b for b in biz_rows}

    return {
        "items": [
            _serialize_commission_rule(r, biz_map.get(r.business_id) if r.business_id else None)
            for r in rules
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_commission_rule_by_id(db: Session, rule_id: UUID) -> dict:
    """Fetch a single commission rule by ID with optional seller metadata."""
    rule = db.get(CommissionRule, rule_id)
    if rule is None:
        raise CommissionRuleNotFoundError("Commission rule not found")
    business = db.get(Business, rule.business_id) if rule.business_id else None
    return _serialize_commission_rule(rule, business)


def get_effective_default_commission_rule(db: Session) -> dict:
    """Return the single active platform-default commission rule."""
    try:
        rule = db.execute(
            select(CommissionRule).where(
                CommissionRule.business_id.is_(None),
                CommissionRule.is_active.is_(True),
            )
        ).scalar_one_or_none()
    except MultipleResultsFound as exc:
        raise CommissionRuleConflictError(
            "Multiple active default commission rules detected"
        ) from exc

    if rule is None:
        raise CommissionRuleNotFoundError(
            "No active platform default commission rule is configured"
        )
    return _serialize_commission_rule(rule, None)


def create_commission_rule(
    db: Session,
    *,
    business_id: UUID | None,
    rate: Decimal,
    is_active: bool = True,
    actor_user: User,
) -> dict:
    """Create a platform-default or seller-override commission rule safely."""
    _require_marketplace_admin(actor_user)
    normalized_rate = _validate_rate(rate)

    if is_active:
        try:
            if business_id is None:
                rule = set_platform_default_commission_rate(
                    db, rate=normalized_rate, actor_user=actor_user
                )
                return _serialize_commission_rule(rule, None)
            rule = set_seller_commission_override(
                db, business_id=business_id, rate=normalized_rate, actor_user=actor_user
            )
            business = db.get(Business, business_id)
            return _serialize_commission_rule(rule, business)
        except IntegrityError as exc:
            db.rollback()
            raise CommissionRuleConflictError(
                "An active commission rule already exists for this scope"
            ) from exc

    business = None
    if business_id is not None:
        business = db.get(Business, business_id)
        if business is None:
            raise CommissionRuleNotFoundError("Seller business not found")

    try:
        rule = CommissionRule(
            business_id=business_id,
            rate=normalized_rate,
            is_active=False,
            created_by_user_id=actor_user.id,
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)
        return _serialize_commission_rule(rule, business)
    except IntegrityError as exc:
        db.rollback()
        raise CommissionRuleConflictError(
            "Commission rule conflicts with an existing rule"
        ) from exc
    except Exception:
        db.rollback()
        raise


def update_commission_rule(
    db: Session,
    *,
    rule_id: UUID,
    rate: Decimal | None = None,
    is_active: bool | None = None,
    actor_user: User,
) -> dict:
    """
    Update a commission rule's rate and/or active state without affecting historical SellerOrders.

    Activating a rule atomically deactivates any competing active rule in the same scope.
    Deactivating the sole active platform default rule is rejected with CommissionRuleConflictError.
    """
    _require_marketplace_admin(actor_user)
    if rate is None and is_active is None:
        raise ValueError("At least one of rate or is_active must be provided")

    normalized_rate = _validate_rate(rate) if rate is not None else None

    try:
        rule = db.execute(
            select(CommissionRule)
            .where(CommissionRule.id == rule_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if rule is None:
            raise CommissionRuleNotFoundError("Commission rule not found")

        if is_active is False and rule.business_id is None and rule.is_active:
            raise CommissionRuleConflictError(
                "Cannot deactivate the active platform default commission rule without setting a replacement"
            )

        if is_active is True and not rule.is_active:
            competing_stmt = select(CommissionRule).where(
                CommissionRule.id != rule.id,
                CommissionRule.is_active.is_(True),
            )
            if rule.business_id is None:
                competing_stmt = competing_stmt.where(CommissionRule.business_id.is_(None))
            else:
                competing_stmt = competing_stmt.where(
                    CommissionRule.business_id == rule.business_id
                )
            competing_rules = (
                db.execute(competing_stmt.with_for_update()).scalars().all()
            )
            for other in competing_rules:
                other.is_active = False
            db.flush()

        if normalized_rate is not None:
            rule.rate = normalized_rate
        if is_active is not None:
            rule.is_active = is_active

        db.commit()
        db.refresh(rule)
        business = db.get(Business, rule.business_id) if rule.business_id else None
        return _serialize_commission_rule(rule, business)
    except IntegrityError as exc:
        db.rollback()
        raise CommissionRuleConflictError(
            "An active commission rule already exists for this scope"
        ) from exc
    except Exception:
        db.rollback()
        raise
