from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.shipping_rule import ShippingRule
from app.models.tax_rule import TaxRule
from app.models.user import User
from app.services.commission_service import compute_commissionable_amount
from app.services.shipping_tax_service import (
    OrderLineInput,
    SellerOrderPricingInput,
    allocate_discount_deterministically,
    calculate_marketplace_totals,
    resolve_shipping_rule,
    resolve_tax_rule,
)


def _make_biz(db: Session, create_business_with_membership):
    user = User(
        first_name="Seller",
        last_name="Tax",
        email=f"st-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    biz, _ = create_business_with_membership(user=user)
    return biz


def test_shipping_rule_all_precedence_tiers_priority_inactive_and_dates(
    db_session: Session, create_business_with_membership
):
    biz = _make_biz(db_session, create_business_with_membership)
    other_biz = _make_biz(db_session, create_business_with_membership)
    now = datetime.now(timezone.utc)

    # Inactive & expired rules must NEVER be selected
    db_session.add_all(
        [
            ShippingRule(business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("1.00"), priority=999, is_active=False),
            ShippingRule(business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("2.00"), priority=999, is_active=True, effective_until=now - timedelta(seconds=1)),
            ShippingRule(business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("3.00"), priority=999, is_active=True, effective_from=now + timedelta(minutes=5)),
            # Rule belonging to another seller must not apply
            ShippingRule(business_id=other_biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("9.00"), priority=500, is_active=True),
        ]
    )
    db_session.commit()

    # Tier 7: fallback zero
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule is None and tier == 7

    # Tier 6: platform wildcard
    r6 = ShippingRule(business_id=None, country_code=None, region=None, currency="INR", flat_rate=Decimal("60.00"), priority=1)
    db_session.add(r6)
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r6.id and tier == 6

    # Tier 5: platform country wildcard region
    r5 = ShippingRule(business_id=None, country_code="IN", region=None, currency="INR", flat_rate=Decimal("50.00"), priority=1)
    db_session.add(r5)
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r5.id and tier == 5

    # Tier 4: platform exact country + region (case-insensitive)
    r4 = ShippingRule(business_id=None, country_code="IN", region="karnataka", currency="INR", flat_rate=Decimal("40.00"), priority=1)
    db_session.add(r4)
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r4.id and tier == 4

    # Tier 3: seller wildcard overrides platform exact region
    r3 = ShippingRule(business_id=biz.id, country_code=None, region=None, currency="INR", flat_rate=Decimal("30.00"), priority=1)
    db_session.add(r3)
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r3.id and tier == 3

    # Tier 2: seller exact country
    r2 = ShippingRule(business_id=biz.id, country_code="IN", region=None, currency="INR", flat_rate=Decimal("20.00"), priority=1)
    db_session.add(r2)
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r2.id and tier == 2

    # Tier 1: seller exact country + region + priority selection
    r1_low = ShippingRule(business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("15.00"), priority=5)
    r1_high = ShippingRule(business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("10.00"), priority=10)
    db_session.add_all([r1_low, r1_high])
    db_session.commit()
    rule, tier = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule.id == r1_high.id and tier == 1

    # Different currency falls back to zero
    rule_usd, tier_usd = resolve_shipping_rule(db_session, business_id=biz.id, country_code="IN", region="Karnataka", currency="USD", as_of=now)
    assert rule_usd is None and tier_usd == 7


def test_tax_rule_precedence_effective_dates_and_fallback(db_session: Session):
    now = datetime.now(timezone.utc)
    # Tier 4 fallback
    rule, tier = resolve_tax_rule(db_session, tax_class="standard", country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert rule is None and tier == 4

    t_wild = TaxRule(country_code=None, region=None, tax_class="standard", tax_name="Global", rate=Decimal("0.0500"), currency=None, priority=1)
    t_country = TaxRule(country_code="IN", region=None, tax_class="standard", tax_name="GST", rate=Decimal("0.1200"), currency="INR", priority=1)
    t_region_low = TaxRule(country_code="IN", region="Karnataka", tax_class="standard", tax_name="GST-KA-Old", rate=Decimal("0.1500"), currency="INR", priority=1)
    t_region_high = TaxRule(country_code="IN", region="Karnataka", tax_class="standard", tax_name="GST-KA", rate=Decimal("0.1800"), currency="INR", priority=10)
    t_inactive = TaxRule(country_code="IN", region="Karnataka", tax_class="standard", tax_name="Inactive", rate=Decimal("0.2800"), currency="INR", priority=99, is_active=False)
    t_expired = TaxRule(country_code="IN", region="Karnataka", tax_class="standard", tax_name="Expired", rate=Decimal("0.2800"), currency="INR", priority=99, effective_until=now)
    db_session.add_all([t_wild, t_country, t_region_low, t_region_high, t_inactive, t_expired])
    db_session.commit()

    # Exact region, highest priority, active & effective
    r, tier = resolve_tax_rule(db_session, tax_class="standard", country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert r.id == t_region_high.id and tier == 1

    # Different region falls back to country rule (tier 2)
    r2, tier2 = resolve_tax_rule(db_session, tax_class="standard", country_code="IN", region="Delhi", currency="INR", as_of=now)
    assert r2.id == t_country.id and tier2 == 2

    # Different country falls back to wildcard (tier 3)
    r3, tier3 = resolve_tax_rule(db_session, tax_class="standard", country_code="US", region="CA", currency="USD", as_of=now)
    assert r3.id == t_wild.id and tier3 == 3

    # Unknown tax class falls back to zero (tier 4)
    r4, tier4 = resolve_tax_rule(db_session, tax_class="exempt_unknown", country_code="IN", region="Karnataka", currency="INR", as_of=now)
    assert r4 is None and tier4 == 4


def test_discount_allocation_uneven_and_one_paisa_rounding():
    # Three equal lines of 100.00 splitting 10.00 -> 3.34, 3.33, 3.33 (exact sum 10.00)
    lines = [
        OrderLineInput(line_key="a", line_total=Decimal("100.00")),
        OrderLineInput(line_key="b", line_total=Decimal("100.00")),
        OrderLineInput(line_key="c", line_total=Decimal("100.00")),
    ]
    alloc = allocate_discount_deterministically(lines, Decimal("10.00"))
    assert alloc == {"a": Decimal("3.34"), "b": Decimal("3.33"), "c": Decimal("3.33")}
    assert sum(alloc.values()) == Decimal("10.00")

    # Discount larger than subtotal clamps cleanly so no line becomes negative
    clamped = allocate_discount_deterministically(lines, Decimal("999.00"))
    assert clamped == {"a": Decimal("100.00"), "b": Decimal("100.00"), "c": Decimal("100.00")}

    # Float rejection
    with pytest.raises(TypeError):
        allocate_discount_deterministically(lines, 10.0)  # type: ignore[arg-type]


def test_marketplace_totals_reconciliation_free_shipping_threshold_and_commission_invariance(
    db_session: Session, create_business_with_membership
):
    biz1 = _make_biz(db_session, create_business_with_membership)
    biz2 = _make_biz(db_session, create_business_with_membership)

    db_session.add_all(
        [
            ShippingRule(business_id=None, country_code="IN", region=None, currency="INR", flat_rate=Decimal("50.00"), free_shipping_threshold=Decimal("500.00")),
            TaxRule(country_code="IN", region=None, tax_class="standard", tax_name="GST-18", rate=Decimal("0.1800"), currency="INR"),
            TaxRule(country_code="IN", region=None, tax_class="reduced", tax_name="GST-5", rate=Decimal("0.0500"), currency="INR"),
        ]
    )
    db_session.commit()

    # Seller 1: subtotal 600.00 - discount 150.00 = net 450.00 (< 500 threshold -> shipping 50.00!)
    # Seller 2: subtotal 500.00 (no discount) = net 500.00 (>= 500 threshold -> free shipping 0.00!)
    res = calculate_marketplace_totals(
        db_session,
        seller_inputs=[
            SellerOrderPricingInput(
                business_id=biz1.id,
                currency="INR",
                discount_amount=Decimal("150.00"),
                lines=[
                    OrderLineInput(line_key="s1-a", line_total=Decimal("400.00"), tax_class="standard"),
                    OrderLineInput(line_key="s1-b", line_total=Decimal("200.00"), tax_class="reduced"),
                ],
            ),
            SellerOrderPricingInput(
                business_id=biz2.id,
                currency="INR",
                discount_amount=Decimal("0.00"),
                lines=[
                    OrderLineInput(line_key="s2-a", line_total=Decimal("500.00"), tax_class="no_rule_class"),
                ],
            ),
        ],
        expected_currency="INR",
        country_code="IN",
        region="Karnataka",
    )

    by_biz = {so.business_id: so for so in res.seller_orders}
    so1, so2 = by_biz[biz1.id], by_biz[biz2.id]

    # Free-shipping threshold evaluated on net merchandise AFTER discount (450 < 500 -> paid!)
    assert so1.shipping_fee == Decimal("50.00")
    assert so1.shipping_rule_snapshot["free_shipping_applied"] is False
    assert so2.shipping_fee == Decimal("0.00")
    assert so2.shipping_rule_snapshot["free_shipping_applied"] is True

    # Seller 1 tax: s1-a gets 100 discount -> taxable 300 * 0.18 = 54.00; s1-b gets 50 discount -> taxable 150 * 0.05 = 7.50
    assert so1.tax_amount == Decimal("61.50")
    assert sum(ln.tax_amount for ln in so1.lines) == so1.tax_amount

    # Seller 2 missing tax rule produces explicit fallback_zero snapshot
    assert so2.tax_amount == Decimal("0.00")
    assert so2.lines[0].tax_snapshot["source"] == "fallback_zero"
    assert so2.tax_snapshot["source"] == "fallback_zero"

    # Exact parent/child reconciliation
    assert res.shipping_fee == so1.shipping_fee + so2.shipping_fee == Decimal("50.00")
    assert res.tax_amount == so1.tax_amount + so2.tax_amount == Decimal("61.50")
    assert res.total_amount == so1.total_amount + so2.total_amount
    assert res.subtotal == Decimal("1100.00")
    assert res.discount_amount == Decimal("150.00")
    assert res.total_amount == Decimal("950.00") + Decimal("50.00") + Decimal("61.50")

    # Commissionable base invariance: strictly max(0, subtotal - discount), excluding shipping & tax
    assert so1.commissionable_base == compute_commissionable_amount(
        subtotal=so1.subtotal, discount_amount=so1.discount_amount
    ) == Decimal("450.00")
    assert so2.commissionable_base == Decimal("500.00")


def test_currency_mismatch_and_invalid_inputs_rejected(db_session: Session, create_business_with_membership):
    biz = _make_biz(db_session, create_business_with_membership)
    with pytest.raises(ValueError, match="Currency mismatch"):
        calculate_marketplace_totals(
            db_session,
            seller_inputs=[
                SellerOrderPricingInput(
                    business_id=biz.id,
                    currency="USD",
                    lines=[OrderLineInput(line_key="x", line_total=Decimal("10.00"))],
                )
            ],
            expected_currency="INR",
            country_code="IN",
            region=None,
        )

    with pytest.raises(ValueError, match="negative"):
        calculate_marketplace_totals(
            db_session,
            seller_inputs=[
                SellerOrderPricingInput(
                    business_id=biz.id,
                    currency="INR",
                    lines=[OrderLineInput(line_key="x", line_total=Decimal("-1.00"))],
                )
            ],
            expected_currency="INR",
            country_code="IN",
            region=None,
        )

    with pytest.raises(TypeError):
        calculate_marketplace_totals(
            db_session,
            seller_inputs=[
                SellerOrderPricingInput(
                    business_id=biz.id,
                    currency="INR",
                    lines=[OrderLineInput(line_key="x", line_total=10.5)],  # type: ignore[arg-type]
                )
            ],
            expected_currency="INR",
            country_code="IN",
            region=None,
        )
