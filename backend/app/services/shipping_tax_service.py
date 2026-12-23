"""Shared shipping & tax rule resolution and Decimal-only calculation service (R6-4.2).

Design notes:
- Rule lookups are pure read-only SELECTs (no FOR UPDATE locks; zero lock-order impact).
- All monetary arithmetic uses Python `Decimal` with `ROUND_HALF_UP` (never `float`).
- Commission invariance: `commissionable_base = max(0.00, subtotal - discount_amount)`
  strictly excludes shipping and tax. Tax remains outside `SellerLedgerEntry`.
- Refund relationship (verified against Refund model and refund_service):
    `Refund.amount` represents the total gateway refund sent to the customer via Razorpay:
        `Refund.amount = merchandise_refund + tax_refund_amount` (+ shipping if cancellation)
    `Refund.commissionable_refund_amount` holds ONLY the merchandise portion used by
    `ledger_service.calculate_commission_reversal`, ensuring tax refunds never inflate
    commission reversals.
- Tax calculation here is a configurable calculation foundation and does not claim
  automated GST/international legal filing compliance.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.shipping_rule import ShippingRule
from app.models.tax_rule import TaxRule

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.0001")
ZERO_MONEY = Decimal("0.00")
ZERO_RATE = Decimal("0.0000")


def _require_decimal(value: Decimal, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal, never float")
    return value


def _quantize_money(value: Decimal, field_name: str) -> Decimal:
    dec = _require_decimal(value, field_name)
    if dec < ZERO_MONEY:
        raise ValueError(f"{field_name} cannot be negative")
    return dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def _quantize_rate(value: Decimal, field_name: str = "rate") -> Decimal:
    dec = _require_decimal(value, field_name)
    if dec < ZERO_RATE or dec > Decimal("1.0000"):
        raise ValueError(f"{field_name} must be between 0 and 1")
    return dec.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


def _normalize_country_code(country_code: str | None) -> str | None:
    if country_code is None:
        return None
    cleaned = country_code.strip().upper()
    if not cleaned:
        return None
    if len(cleaned) != 2 or not cleaned.isalpha():
        raise ValueError("country_code must be a 2-letter ISO country code")
    return cleaned


def _normalize_region(region: str | None) -> str | None:
    if region is None:
        return None
    cleaned = region.strip()
    return cleaned if cleaned else None


def _normalize_currency(currency: str) -> str:
    cleaned = (currency or "").strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise ValueError("currency must be a 3-letter ISO currency code")
    return cleaned


def _normalize_tax_class(tax_class: str | None) -> str:
    cleaned = (tax_class or "standard").strip().lower()
    return cleaned if cleaned else "standard"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _effective_window_filters(model, as_of: datetime):
    return (
        or_(model.effective_from.is_(None), model.effective_from <= as_of),
        or_(model.effective_until.is_(None), model.effective_until > as_of),
    )


def _region_matches(rule_region: str | None, dest_region: str | None) -> bool:
    if rule_region is None:
        return True
    if dest_region is None:
        return False
    return rule_region.strip().lower() == dest_region.strip().lower()


def resolve_shipping_rule(
    db: Session,
    *,
    business_id: UUID,
    country_code: str | None,
    region: str | None,
    currency: str,
    as_of: datetime | None = None,
) -> tuple[ShippingRule | None, int]:
    """Resolve the highest-precedence active ShippingRule matching destination and currency.

    Precedence tiers (lower tier number wins; within a tier highest `priority` wins):
      1. Seller-specific exact country + exact region
      2. Seller-specific exact country + wildcard region
      3. Seller-specific wildcard country + wildcard region
      4. Platform-default exact country + exact region
      5. Platform-default exact country + wildcard region
      6. Platform-default wildcard country + wildcard region
      7. None (caller uses explicit fallback_zero snapshot)
    """
    eff_country = _normalize_country_code(country_code)
    eff_region = _normalize_region(region)
    eff_currency = _normalize_currency(currency)
    eff_as_of = _ensure_utc(as_of or datetime.now(timezone.utc))

    # Fetch candidate active rules matching business/default scope, currency, and effective window.
    country_clauses = [ShippingRule.country_code.is_(None)]
    if eff_country is not None:
        country_clauses.append(ShippingRule.country_code == eff_country)

    candidates = db.execute(
        select(ShippingRule).where(
            ShippingRule.is_active.is_(True),
            ShippingRule.currency == eff_currency,
            or_(ShippingRule.business_id == business_id, ShippingRule.business_id.is_(None)),
            or_(*country_clauses),
            and_(*_effective_window_filters(ShippingRule, eff_as_of)),
        )
    ).scalars().all()

    best_rule: ShippingRule | None = None
    best_rank: tuple[int, int, str] | None = None
    best_tier = 7

    for rule in candidates:
        if not _region_matches(rule.region, eff_region):
            continue
        is_seller = rule.business_id == business_id
        if rule.country_code is not None and rule.region is not None:
            tier = 1 if is_seller else 4
        elif rule.country_code is not None and rule.region is None:
            tier = 2 if is_seller else 5
        elif rule.country_code is None and rule.region is None:
            tier = 3 if is_seller else 6
        else:
            # Wildcard country with specific region is ignored as ambiguous.
            continue

        # Lower tier, higher priority, deterministic UUID tie-break fallback.
        rank = (tier, -int(rule.priority or 0), str(rule.id))
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_rule = rule
            best_tier = tier

    return best_rule, best_tier


def resolve_tax_rule(
    db: Session,
    *,
    tax_class: str | None,
    country_code: str | None,
    region: str | None,
    currency: str | None,
    as_of: datetime | None = None,
) -> tuple[TaxRule | None, int]:
    """Resolve the highest-precedence active TaxRule matching class, destination, and currency.

    Precedence tiers (lower tier wins; within a tier highest `priority` wins):
      1. Exact country + exact region
      2. Exact country + wildcard region
      3. Wildcard country + wildcard region
      4. None (caller uses explicit fallback_zero snapshot)
    """
    eff_class = _normalize_tax_class(tax_class)
    eff_country = _normalize_country_code(country_code)
    eff_region = _normalize_region(region)
    eff_currency = _normalize_currency(currency) if currency else None
    eff_as_of = _ensure_utc(as_of or datetime.now(timezone.utc))

    country_clauses = [TaxRule.country_code.is_(None)]
    if eff_country is not None:
        country_clauses.append(TaxRule.country_code == eff_country)

    currency_clauses = [TaxRule.currency.is_(None)]
    if eff_currency is not None:
        currency_clauses.append(TaxRule.currency == eff_currency)

    candidates = db.execute(
        select(TaxRule).where(
            TaxRule.is_active.is_(True),
            TaxRule.tax_class == eff_class,
            or_(*country_clauses),
            or_(*currency_clauses),
            and_(*_effective_window_filters(TaxRule, eff_as_of)),
        )
    ).scalars().all()

    best_rule: TaxRule | None = None
    best_rank: tuple[int, int, int, str] | None = None
    best_tier = 4

    for rule in candidates:
        if not _region_matches(rule.region, eff_region):
            continue
        if rule.country_code is not None and rule.region is not None:
            tier = 1
        elif rule.country_code is not None and rule.region is None:
            tier = 2
        elif rule.country_code is None and rule.region is None:
            tier = 3
        else:
            continue

        # Prefer exact currency match over currency-agnostic rule within same tier & priority.
        currency_pref = 0 if (eff_currency is not None and rule.currency == eff_currency) else 1
        rank = (tier, -int(rule.priority or 0), currency_pref, str(rule.id))
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_rule = rule
            best_tier = tier

    return best_rule, best_tier


@dataclass(frozen=True)
class OrderLineInput:
    line_key: str
    line_total: Decimal
    tax_class: str = "standard"


@dataclass(frozen=True)
class LineTaxResult:
    line_key: str
    line_total: Decimal
    allocated_discount: Decimal
    taxable_amount: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    tax_snapshot: dict


@dataclass(frozen=True)
class SellerOrderPricingInput:
    business_id: UUID
    currency: str
    lines: list[OrderLineInput]
    discount_amount: Decimal = ZERO_MONEY


@dataclass(frozen=True)
class SellerOrderPricingResult:
    business_id: UUID
    currency: str
    subtotal: Decimal
    discount_amount: Decimal
    commissionable_base: Decimal
    shipping_fee: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    shipping_rule_snapshot: dict
    tax_snapshot: dict
    lines: list[LineTaxResult] = field(default_factory=list)


@dataclass(frozen=True)
class MarketplacePricingResult:
    currency: str
    subtotal: Decimal
    discount_amount: Decimal
    shipping_fee: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    tax_snapshot: dict
    seller_orders: list[SellerOrderPricingResult] = field(default_factory=list)


def allocate_discount_deterministically(
    lines: list[OrderLineInput],
    seller_discount: Decimal,
) -> dict[str, Decimal]:
    """Allocate a seller-level discount across lines using largest-remainder Decimal math.

    Guarantees:
    - Returns Decimal amounts quantized to 0.01 (ROUND_HALF_UP).
    - Sum of allocated discounts equals `min(seller_discount, sum(line_total))` exactly.
    - No line receives a discount larger than its `line_total` (no negative taxable base).
    - Deterministic tie-breaking by `line_key` ascending.
    """
    discount = _quantize_money(seller_discount, "seller_discount")
    if not lines:
        if discount > ZERO_MONEY:
            raise ValueError("Cannot allocate positive discount across empty line list")
        return {}

    ordered = sorted(lines, key=lambda ln: ln.line_key)
    totals: dict[str, Decimal] = {}
    seen_keys: set[str] = set()
    gross_subtotal = ZERO_MONEY
    for ln in ordered:
        if ln.line_key in seen_keys:
            raise ValueError(f"Duplicate line_key in discount allocation: {ln.line_key}")
        seen_keys.add(ln.line_key)
        lt = _quantize_money(ln.line_total, f"line_total[{ln.line_key}]")
        totals[ln.line_key] = lt
        gross_subtotal += lt

    if discount == ZERO_MONEY or gross_subtotal == ZERO_MONEY:
        return {ln.line_key: ZERO_MONEY for ln in ordered}

    effective_discount = min(discount, gross_subtotal)
    total_cents = int((effective_discount * 100).to_integral_exact())

    alloc_cents: dict[str, int] = {}
    remainders: list[tuple[Decimal, str]] = []
    allocated_sum = 0

    for ln in ordered:
        lt = totals[ln.line_key]
        if lt == ZERO_MONEY:
            alloc_cents[ln.line_key] = 0
            continue
        exact_cents = (effective_discount * lt / gross_subtotal) * Decimal("100")
        floor_cents = int(exact_cents)
        max_cents = int((lt * 100).to_integral_exact())
        clamped = min(floor_cents, max_cents)
        alloc_cents[ln.line_key] = clamped
        allocated_sum += clamped
        remainders.append((exact_cents - Decimal(clamped), ln.line_key))

    leftover = total_cents - allocated_sum
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))
    while leftover > 0:
        progressed = False
        for _, key in remainders:
            if leftover == 0:
                break
            max_cents = int((totals[key] * 100).to_integral_exact())
            if alloc_cents[key] < max_cents:
                alloc_cents[key] += 1
                leftover -= 1
                progressed = True
        if not progressed:
            break

    return {
        ln.line_key: (Decimal(alloc_cents[ln.line_key]) / Decimal("100")).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        for ln in ordered
    }


def calculate_shipping_for_seller(
    *,
    rule: ShippingRule | None,
    precedence_tier: int,
    net_merchandise: Decimal,
    currency: str,
    country_code: str | None,
    region: str | None,
    as_of: datetime,
) -> tuple[Decimal, dict]:
    """Compute shipping fee and immutable audit snapshot from a resolved rule (or fallback_zero).

    Free-shipping threshold is evaluated strictly against seller net merchandise after discounts.
    """
    eff_net = _quantize_money(net_merchandise, "net_merchandise")
    eff_currency = _normalize_currency(currency)
    eff_as_of = _ensure_utc(as_of)

    if rule is None:
        return ZERO_MONEY, {
            "source": "fallback_zero",
            "rule_id": None,
            "scope": None,
            "precedence_tier": 7,
            "country_code": _normalize_country_code(country_code),
            "region": _normalize_region(region),
            "currency": eff_currency,
            "flat_rate": str(ZERO_MONEY),
            "free_shipping_threshold": None,
            "free_shipping_applied": False,
            "net_merchandise": str(eff_net),
            "applied_shipping_fee": str(ZERO_MONEY),
            "as_of": eff_as_of.isoformat(),
        }

    flat_rate = _quantize_money(Decimal(str(rule.flat_rate)), "flat_rate")
    threshold = (
        _quantize_money(Decimal(str(rule.free_shipping_threshold)), "free_shipping_threshold")
        if rule.free_shipping_threshold is not None
        else None
    )
    free_applied = threshold is not None and eff_net >= threshold
    applied_fee = ZERO_MONEY if free_applied else flat_rate

    return applied_fee, {
        "source": "rule",
        "rule_id": str(rule.id),
        "scope": "seller" if rule.business_id is not None else "platform_default",
        "precedence_tier": precedence_tier,
        "priority": int(rule.priority or 0),
        "country_code": rule.country_code,
        "region": rule.region,
        "currency": eff_currency,
        "flat_rate": str(flat_rate),
        "free_shipping_threshold": str(threshold) if threshold is not None else None,
        "free_shipping_applied": free_applied,
        "net_merchandise": str(eff_net),
        "applied_shipping_fee": str(applied_fee),
        "as_of": eff_as_of.isoformat(),
    }


def calculate_line_tax(
    *,
    line_key: str,
    line_total: Decimal,
    allocated_discount: Decimal,
    tax_class: str,
    rule: TaxRule | None,
    precedence_tier: int,
    currency: str,
    country_code: str | None,
    region: str | None,
    as_of: datetime,
) -> LineTaxResult:
    """Compute item-level tax from taxable_amount = max(0, line_total - allocated_discount)."""
    lt = _quantize_money(line_total, f"line_total[{line_key}]")
    disc = _quantize_money(allocated_discount, f"allocated_discount[{line_key}]")
    taxable = max(ZERO_MONEY, lt - disc).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    eff_currency = _normalize_currency(currency)
    eff_class = _normalize_tax_class(tax_class)
    eff_as_of = _ensure_utc(as_of)

    if rule is None:
        return LineTaxResult(
            line_key=line_key,
            line_total=lt,
            allocated_discount=disc,
            taxable_amount=taxable,
            tax_rate=ZERO_RATE,
            tax_amount=ZERO_MONEY,
            tax_snapshot={
                "source": "fallback_zero",
                "rule_id": None,
                "precedence_tier": 4,
                "tax_class": eff_class,
                "tax_name": None,
                "rate": str(ZERO_RATE),
                "country_code": _normalize_country_code(country_code),
                "region": _normalize_region(region),
                "currency": eff_currency,
                "allocated_discount": str(disc),
                "taxable_amount": str(taxable),
                "tax_amount": str(ZERO_MONEY),
                "as_of": eff_as_of.isoformat(),
            },
        )

    rate = _quantize_rate(Decimal(str(rule.rate)), "tax_rate")
    tax_amount = (taxable * rate).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return LineTaxResult(
        line_key=line_key,
        line_total=lt,
        allocated_discount=disc,
        taxable_amount=taxable,
        tax_rate=rate,
        tax_amount=tax_amount,
        tax_snapshot={
            "source": "rule",
            "rule_id": str(rule.id),
            "precedence_tier": precedence_tier,
            "priority": int(rule.priority or 0),
            "tax_class": rule.tax_class,
            "tax_name": rule.tax_name,
            "rate": str(rate),
            "country_code": rule.country_code,
            "region": rule.region,
            "currency": eff_currency,
            "allocated_discount": str(disc),
            "taxable_amount": str(taxable),
            "tax_amount": str(tax_amount),
            "as_of": eff_as_of.isoformat(),
        },
    )


def calculate_marketplace_totals(
    db: Session,
    *,
    seller_inputs: list[SellerOrderPricingInput],
    expected_currency: str,
    country_code: str | None,
    region: str | None,
    as_of: datetime | None = None,
) -> MarketplacePricingResult:
    """Resolve rules and compute exact reconciled item, SellerOrder, and parent Order totals."""
    eff_currency = _normalize_currency(expected_currency)
    eff_country = _normalize_country_code(country_code)
    eff_region = _normalize_region(region)
    eff_as_of = _ensure_utc(as_of or datetime.now(timezone.utc))

    # Cache tax rule lookups by normalized tax_class within a single calculation pass.
    tax_rule_cache: dict[str, tuple[TaxRule | None, int]] = {}
    so_results: list[SellerOrderPricingResult] = []

    parent_subtotal = ZERO_MONEY
    parent_discount = ZERO_MONEY
    parent_shipping = ZERO_MONEY
    parent_tax = ZERO_MONEY
    parent_total = ZERO_MONEY

    for so_in in sorted(seller_inputs, key=lambda s: str(s.business_id)):
        so_curr = _normalize_currency(so_in.currency)
        if so_curr != eff_currency:
            raise ValueError(
                f"Currency mismatch for seller {so_in.business_id}: expected {eff_currency}, got {so_curr}"
            )

        so_subtotal = sum(
            (_quantize_money(ln.line_total, f"line_total[{ln.line_key}]") for ln in so_in.lines),
            ZERO_MONEY,
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        so_discount = _quantize_money(so_in.discount_amount, "discount_amount")
        if so_discount > so_subtotal:
            raise ValueError("discount_amount cannot exceed seller order subtotal")
        commissionable_base = max(ZERO_MONEY, so_subtotal - so_discount).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )

        # Shipping resolved once per SellerOrder using net merchandise after discounts.
        ship_rule, ship_tier = resolve_shipping_rule(
            db,
            business_id=so_in.business_id,
            country_code=eff_country,
            region=eff_region,
            currency=eff_currency,
            as_of=eff_as_of,
        )
        so_shipping, ship_snapshot = calculate_shipping_for_seller(
            rule=ship_rule,
            precedence_tier=ship_tier,
            net_merchandise=commissionable_base,
            currency=eff_currency,
            country_code=eff_country,
            region=eff_region,
            as_of=eff_as_of,
        )

        # Deterministic largest-remainder discount allocation before computing item tax.
        alloc_discounts = allocate_discount_deterministically(so_in.lines, so_discount)
        line_results: list[LineTaxResult] = []
        so_tax = ZERO_MONEY
        used_tax_fallback = False
        tax_rules_summary: list[dict] = []

        for ln in sorted(so_in.lines, key=lambda item: item.line_key):
            t_class = _normalize_tax_class(ln.tax_class)
            if t_class not in tax_rule_cache:
                tax_rule_cache[t_class] = resolve_tax_rule(
                    db,
                    tax_class=t_class,
                    country_code=eff_country,
                    region=eff_region,
                    currency=eff_currency,
                    as_of=eff_as_of,
                )
            t_rule, t_tier = tax_rule_cache[t_class]
            line_res = calculate_line_tax(
                line_key=ln.line_key,
                line_total=ln.line_total,
                allocated_discount=alloc_discounts[ln.line_key],
                tax_class=t_class,
                rule=t_rule,
                precedence_tier=t_tier,
                currency=eff_currency,
                country_code=eff_country,
                region=eff_region,
                as_of=eff_as_of,
            )
            line_results.append(line_res)
            so_tax += line_res.tax_amount
            if line_res.tax_snapshot["source"] == "fallback_zero":
                used_tax_fallback = True
            tax_rules_summary.append(
                {
                    "line_key": line_res.line_key,
                    "tax_class": t_class,
                    "rule_id": line_res.tax_snapshot["rule_id"],
                    "tax_name": line_res.tax_snapshot["tax_name"],
                    "rate": str(line_res.tax_rate),
                    "taxable_amount": str(line_res.taxable_amount),
                    "tax_amount": str(line_res.tax_amount),
                    "source": line_res.tax_snapshot["source"],
                }
            )

        so_tax = so_tax.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        so_total = (commissionable_base + so_shipping + so_tax).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )

        so_tax_snapshot = {
            "source": "fallback_zero" if used_tax_fallback and so_tax == ZERO_MONEY else ("mixed" if used_tax_fallback else "rule"),
            "currency": eff_currency,
            "country_code": eff_country,
            "region": eff_region,
            "tax_amount": str(so_tax),
            "as_of": eff_as_of.isoformat(),
            "lines": tax_rules_summary,
        }

        so_results.append(
            SellerOrderPricingResult(
                business_id=so_in.business_id,
                currency=eff_currency,
                subtotal=so_subtotal,
                discount_amount=so_discount,
                commissionable_base=commissionable_base,
                shipping_fee=so_shipping,
                tax_amount=so_tax,
                total_amount=so_total,
                shipping_rule_snapshot=ship_snapshot,
                tax_snapshot=so_tax_snapshot,
                lines=line_results,
            )
        )

        parent_subtotal += so_subtotal
        parent_discount += so_discount
        parent_shipping += so_shipping
        parent_tax += so_tax
        parent_total += so_total

    parent_tax_snapshot = {
        "source": (
            "fallback_zero"
            if so_results and all(s.tax_snapshot["source"] == "fallback_zero" for s in so_results)
            else ("mixed" if any(s.tax_snapshot["source"] in {"fallback_zero", "mixed"} for s in so_results) else "rule")
        ),
        "currency": eff_currency,
        "country_code": eff_country,
        "region": eff_region,
        "tax_amount": str(parent_tax),
        "as_of": eff_as_of.isoformat(),
        "seller_order_count": len(so_results),
    }

    return MarketplacePricingResult(
        currency=eff_currency,
        subtotal=parent_subtotal.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        discount_amount=parent_discount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        shipping_fee=parent_shipping.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        tax_amount=parent_tax.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        total_amount=parent_total.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        tax_snapshot=parent_tax_snapshot,
        seller_orders=so_results,
    )
