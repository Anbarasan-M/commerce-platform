from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.commission_rule import CommissionRule
from app.models.seller_order import SellerOrder
from app.models.user import User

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
