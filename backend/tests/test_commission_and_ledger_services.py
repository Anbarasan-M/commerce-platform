from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.order import Order
from app.models.payment import Payment
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement, SellerSettlementItem
from app.models.store import Store
from app.services.commission_service import (
    allocate_gateway_fee_deterministically,
    calculate_commission_amounts,
    compute_commissionable_amount,
    deactivate_seller_commission_override,
    resolve_effective_commission_rate,
    set_platform_default_commission_rate,
    set_seller_commission_override,
    snapshot_seller_order_commission,
)
from app.services.ledger_service import (
    get_seller_balance,
    post_compensating_entry,
    post_ledger_entry,
    post_seller_adjustment,
    post_seller_order_capture_entries,
)


def _seed_seller_order(db_session, business: Business, store: Store, *, subtotal: Decimal, discount: Decimal = Decimal("0.00"), shipping: Decimal = Decimal("0.00")):
    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    total = subtotal - discount + shipping
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="Buyer",
        customer_email="buyer@example.com",
        customer_phone="+919999999999",
        shipping_address={"address_line_1": "MG Rd", "city": "BLR", "state": "KA", "postal_code": "560001", "country_code": "IN"},
        currency=business.currency,
        subtotal=subtotal,
        shipping_fee=shipping,
        discount_amount=discount,
        total_amount=total,
    )
    db_session.add(order)
    db_session.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=business.id,
        store_id=store.id,
        currency=business.currency,
        subtotal=subtotal,
        shipping_fee=shipping,
        discount_amount=discount,
        total_amount=total,
    )
    db_session.add(so)
    db_session.commit()
    db_session.refresh(so)
    return order, so


def test_commission_default_override_and_missing_rule_validation(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
):
    admin = create_marketplace_admin(email="comm_admin@example.com")
    seller_user = create_user(email="comm_seller@example.com")
    biz_a, _ = create_business_with_membership(user=seller_user, role="owner", name="Seller A")
    biz_b, _ = create_business_with_membership(user=seller_user, role="owner", name="Seller B")

    # Missing rule raises ValueError
    with pytest.raises(ValueError, match="No active commission rule"):
        resolve_effective_commission_rate(db_session, biz_a.id)

    # Non-admin cannot set rules
    with pytest.raises(PermissionError):
        set_platform_default_commission_rate(
            db_session, rate=Decimal("0.1000"), actor_user=seller_user
        )

    # Platform default 10%
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )
    assert resolve_effective_commission_rate(db_session, biz_a.id) == Decimal("0.1000")
    assert resolve_effective_commission_rate(db_session, biz_b.id) == Decimal("0.1000")

    # Seller A override 5.5%
    set_seller_commission_override(
        db_session, business_id=biz_a.id, rate=Decimal("0.0550"), actor_user=admin
    )
    assert resolve_effective_commission_rate(db_session, biz_a.id) == Decimal("0.0550")
    assert resolve_effective_commission_rate(db_session, biz_b.id) == Decimal("0.1000")

    # Deactivating override falls back to platform default
    deactivate_seller_commission_override(
        db_session, business_id=biz_a.id, actor_user=admin
    )
    assert resolve_effective_commission_rate(db_session, biz_a.id) == Decimal("0.1000")


def test_commission_decimal_rounding_base_and_historical_snapshot(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    create_store,
):
    admin = create_marketplace_admin(email="snap_admin@example.com")
    seller_user = create_user(email="snap_seller@example.com")
    biz, _ = create_business_with_membership(user=seller_user, role="owner")
    store = create_store(business=biz)

    # Float arithmetic rejected
    with pytest.raises(TypeError):
        compute_commissionable_amount(subtotal=100.0)  # type: ignore[arg-type]

    # ROUND_HALF_UP check: 100.05 * 0.10 = 10.005 -> 10.01
    rate, comm, net = calculate_commission_amounts(
        subtotal=Decimal("120.05"),
        discount_amount=Decimal("20.00"),
        shipping_fee=Decimal("50.00"),  # excluded from commission
        gateway_fee_amount=Decimal("0.00"),
        rate=Decimal("0.1000"),
    )
    assert rate == Decimal("0.1000")
    assert comm == Decimal("10.01")
    # Net = (120.05 - 20.00 + 50.00) - 10.01 = 139.99 + 0.05 = 140.04
    assert net == Decimal("140.04")

    # Snapshot retains historical rate even when platform default changes
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )
    _, so = _seed_seller_order(
        db_session, biz, store, subtotal=Decimal("500.00"), shipping=Decimal("40.00")
    )
    snapshot_seller_order_commission(db_session, so)
    db_session.commit()
    assert so.commission_rate == Decimal("0.1000")
    assert so.commission_amount == Decimal("50.00")
    assert so.net_seller_amount == Decimal("490.00")

    # Rule changes to 20%, existing SellerOrder keeps 10% snapshot
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.2000"), actor_user=admin
    )
    snapshot_seller_order_commission(db_session, so)
    db_session.commit()
    assert so.commission_rate == Decimal("0.1000")
    assert so.commission_amount == Decimal("50.00")


def test_gateway_fee_deterministic_allocation(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    u = create_user(email="gw_alloc@example.com")
    b1, _ = create_business_with_membership(user=u, role="owner", name="GW1")
    b2, _ = create_business_with_membership(user=u, role="owner", name="GW2")
    s1 = create_store(business=b1)
    s2 = create_store(business=b2)

    so1 = SellerOrder(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        marketplace_order_id=uuid.uuid4(),
        seller_order_number="SO-GW-1",
        business_id=b1.id,
        store_id=s1.id,
        currency="INR",
        subtotal=Decimal("100.00"),
        total_amount=Decimal("100.00"),
    )
    so2 = SellerOrder(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        marketplace_order_id=uuid.uuid4(),
        seller_order_number="SO-GW-2",
        business_id=b2.id,
        store_id=s2.id,
        currency="INR",
        subtotal=Decimal("200.00"),
        total_amount=Decimal("200.00"),
    )
    alloc = allocate_gateway_fee_deterministically([so1, so2], Decimal("10.00"))
    assert sum(alloc.values()) == Decimal("10.00")
    assert alloc[so1.id] == Decimal("3.33")
    assert alloc[so2.id] == Decimal("6.67")


def test_ledger_idempotency_immutability_currency_and_balances(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    create_store,
):
    admin = create_marketplace_admin(email="led_admin@example.com")
    seller_user = create_user(email="led_seller@example.com")
    biz, _ = create_business_with_membership(user=seller_user, role="owner")
    store = create_store(business=biz)

    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )
    order, so = _seed_seller_order(
        db_session, biz, store, subtotal=Decimal("500.00"), shipping=Decimal("50.00")
    )
    snapshot_seller_order_commission(db_session, so)
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        amount=order.total_amount,
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.commit()

    # Capture posting (run twice -> completely idempotent)
    first_entries = post_seller_order_capture_entries(
        db_session, seller_order=so, payment=payment, gateway_fee=Decimal("11.00")
    )
    db_session.commit()
    second_entries = post_seller_order_capture_entries(
        db_session, seller_order=so, payment=payment, gateway_fee=Decimal("11.00")
    )
    db_session.commit()
    assert len(first_entries) == 4
    assert [e.id for e in first_entries] == [e.id for e in second_entries]

    # Conflicting duplicate amount rejected
    with pytest.raises(ValueError, match="Conflicting duplicate ledger entry"):
        post_ledger_entry(
            db_session,
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("999.00"),
            currency="INR",
            source_type="seller_order",
            source_id=so.id,
        )
    db_session.rollback()

    # Currency mismatch rejected
    with pytest.raises(ValueError, match="Currency mismatch"):
        post_ledger_entry(
            db_session,
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("100.00"),
            currency="USD",
            source_type="seller_order",
            source_id=uuid.uuid4(),
        )
    db_session.rollback()

    with pytest.raises(ValueError, match="Currency mismatch"):
        get_seller_balance(db_session, business_id=biz.id, currency="USD")

    # Balance: +500 + 50 - 50 - 11 = 489.00
    bal = get_seller_balance(db_session, business_id=biz.id)
    assert bal["total_balance"] == Decimal("489.00")
    assert bal["unsettled_balance"] == Decimal("489.00")

    # Immutability: ORM update and delete blocked
    gross_entry = next(e for e in first_entries if e.entry_type == "gross_earning")
    gross_entry.amount = Decimal("999.00")
    with pytest.raises(ValueError, match="immutable"):
        db_session.flush()
    db_session.rollback()

    gross_entry = db_session.get(SellerLedgerEntry, gross_entry.id)
    db_session.delete(gross_entry)
    with pytest.raises(ValueError, match="immutable"):
        db_session.flush()
    db_session.rollback()

    # Unauthorized adjustment rejected
    with pytest.raises(PermissionError):
        post_seller_adjustment(
            db_session,
            business_id=biz.id,
            amount=Decimal("-10.00"),
            currency="INR",
            description="Unauthorized",
            actor_user=seller_user,
        )

    # Admin compensating entry + admin adjustment
    comp_entry, created = post_compensating_entry(
        db_session,
        original_entry_id=next(e.id for e in first_entries if e.entry_type == "gateway_fee"),
        reason="Fee waived by marketplace",
        actor_user=admin,
    )
    assert created is True
    assert comp_entry.amount == Decimal("11.00")  # negates -11.00

    adj_entry, _ = post_seller_adjustment(
        db_session,
        business_id=biz.id,
        amount=Decimal("-9.00"),
        currency="INR",
        description="Packaging penalty",
        actor_user=admin,
    )
    assert adj_entry.created_by_user_id == admin.id

    bal_after = get_seller_balance(db_session, business_id=biz.id)
    assert bal_after["total_balance"] == Decimal("491.00")  # 489 + 11 - 9

    # Mark 1 entry as settled and post settlement_payout (-500.00) -> excluded from unsettled_balance
    settled_ts = datetime.now(timezone.utc)
    settlement = SellerSettlement(
        business_id=biz.id,
        settlement_number="SET-LED-1",
        currency="INR",
        gross_amount=Decimal("500.00"),
        net_payout_amount=Decimal("500.00"),
        status="paid",
        created_by_user_id=admin.id,
        approved_by_user_id=admin.id,
        approved_at=settled_ts,
        paid_by_user_id=admin.id,
        paid_at=settled_ts,
        payout_method="bank_transfer",
        payout_reference="UTR-LED-1",
    )
    db_session.add(settlement)
    db_session.flush()
    db_session.add(
        SellerSettlementItem(settlement_id=settlement.id, ledger_entry_id=gross_entry.id)
    )
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="settlement_payout",
        amount=Decimal("-500.00"),
        currency="INR",
        source_type="settlement",
        source_id=settlement.id,
    )
    db_session.commit()

    bal_settled = get_seller_balance(db_session, business_id=biz.id)
    assert bal_settled["total_balance"] == Decimal("-9.00")
    assert bal_settled["available_unsettled_balance"] == Decimal("-9.00")
    assert bal_settled["pending_settlement_balance"] == Decimal("0.00")
    assert bal_settled["unsettled_balance"] == Decimal("-9.00")
    assert bal_settled["settled_payout_total"] == Decimal("-500.00")


def test_postgres_concurrent_duplicate_ledger_posting(
    create_user,
    create_business_with_membership,
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup_db = SessionLocal()
    src_id = uuid.uuid4()
    biz_id = None
    user_id = None

    try:
        from app.models.user import User

        user = User(
            first_name="PG",
            last_name="Ledger",
            email=f"pg-ledger-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="hashed",
            is_active=True,
        )
        setup_db.add(user)
        setup_db.flush()
        user_id = user.id

        biz = Business(
            name="PG Ledger Biz",
            slug=f"pg-led-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        setup_db.add(biz)
        setup_db.flush()
        biz_id = biz.id
        setup_db.commit()

        def _worker(_):
            s = SessionLocal()
            try:
                entry, created = post_ledger_entry(
                    s,
                    business_id=biz_id,
                    entry_type="gross_earning",
                    amount=Decimal("250.00"),
                    currency="INR",
                    source_type="seller_order",
                    source_id=src_id,
                    description="Concurrent test",
                )
                s.commit()
                return (entry.id, created)
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(4)))

        assert len({r[0] for r in results}) == 1
        assert sum(1 for _, created in results if created) == 1

        count = (
            setup_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.business_id == biz_id,
                    SellerLedgerEntry.source_type == "seller_order",
                    SellerLedgerEntry.source_id == src_id,
                )
            )
            .scalars()
            .all()
        )
        assert len(count) == 1
    finally:
        setup_db.close()


def test_postgres_direct_sql_update_and_delete_on_ledger_rejected(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()

    try:
        biz = Business(
            name="PG Trigger Biz",
            slug=f"pg-trig-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()

        # Normal INSERT works with trigger active
        entry, created = post_ledger_entry(
            db,
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("125.00"),
            currency="INR",
            source_type="seller_order",
            source_id=uuid.uuid4(),
            description="PostgreSQL trigger test",
        )
        assert created is True
        db.flush()

        # Direct SQL UPDATE must be rejected by PostgreSQL trigger
        with pytest.raises(DBAPIError, match="immutable"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_ledger_entries SET amount = 999.00 WHERE id = :id"
                    ),
                    {"id": entry.id},
                )

        # Direct SQL DELETE must be rejected by PostgreSQL trigger
        with pytest.raises(DBAPIError, match="immutable"):
            with db.begin_nested():
                db.execute(
                    text("DELETE FROM seller_ledger_entries WHERE id = :id"),
                    {"id": entry.id},
                )

        # Row remains intact and unmodified
        persisted = db.execute(
            text("SELECT amount FROM seller_ledger_entries WHERE id = :id"),
            {"id": entry.id},
        ).scalar_one()
        assert Decimal(str(persisted)) == Decimal("125.00")
    finally:
        db.rollback()
        db.close()


def _mk_in_memory_seller_order(
    so_id: uuid.UUID,
    total_amount: Decimal,
    *,
    currency: str = "INR",
) -> SellerOrder:
    return SellerOrder(
        id=so_id,
        marketplace_order_id=uuid.uuid4(),
        seller_order_number=f"SO-{str(so_id)[-4:].upper()}",
        business_id=uuid.uuid4(),
        store_id=uuid.uuid4(),
        currency=currency,
        subtotal=total_amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total_amount,
    )


def test_gateway_fee_allocation_largest_remainder_edge_cases():
    """Covers Increment 4D-6A Tests A through J."""
    u1 = uuid.UUID("00000000-0000-0000-0000-000000000001")
    u2 = uuid.UUID("00000000-0000-0000-0000-000000000002")
    u3 = uuid.UUID("00000000-0000-0000-0000-000000000003")
    u4 = uuid.UUID("00000000-0000-0000-0000-000000000004")
    u5 = uuid.UUID("00000000-0000-0000-0000-000000000005")

    # Test A: 4 equal SellerOrders of 100.00 with total_gateway_fee = 0.02
    # Must assign +0.01 to smallest two IDs and 0.00 to largest two IDs (never negative).
    sos_4 = [_mk_in_memory_seller_order(uid, Decimal("100.00")) for uid in (u4, u2, u3, u1)]
    alloc_a = allocate_gateway_fee_deterministically(sos_4, Decimal("0.02"))
    assert alloc_a == {
        u1: Decimal("0.01"),
        u2: Decimal("0.01"),
        u3: Decimal("0.00"),
        u4: Decimal("0.00"),
    }
    assert sum(alloc_a.values()) == Decimal("0.02")
    assert all(v >= Decimal("0.00") for v in alloc_a.values())

    # Test B: Unequal totals producing distinct fractional remainders
    # Weights: 100, 201, 302 (sum=603), fee=0.05 (5 paise):
    # exact paise: 500/603=0 rem 500; 1005/603=1 rem 402; 1510/603=2 rem 304 -> sum base=3, rem=2 -> +1 to u1, u2
    b1 = _mk_in_memory_seller_order(u1, Decimal("100.00"))
    b2 = _mk_in_memory_seller_order(u2, Decimal("201.00"))
    b3 = _mk_in_memory_seller_order(u3, Decimal("302.00"))
    alloc_b = allocate_gateway_fee_deterministically([b3, b1, b2], Decimal("0.05"))
    assert alloc_b == {
        u1: Decimal("0.01"),
        u2: Decimal("0.02"),
        u3: Decimal("0.02"),
    }
    assert sum(alloc_b.values()) == Decimal("0.05")

    # Test C: Fee smaller than seller count (5 SellerOrders of 100.00, fee = 0.02)
    sos_5 = [_mk_in_memory_seller_order(uid, Decimal("100.00")) for uid in (u5, u3, u1, u4, u2)]
    alloc_c = allocate_gateway_fee_deterministically(sos_5, Decimal("0.02"))
    assert alloc_c == {
        u1: Decimal("0.01"),
        u2: Decimal("0.01"),
        u3: Decimal("0.00"),
        u4: Decimal("0.00"),
        u5: Decimal("0.00"),
    }
    assert sum(alloc_c.values()) == Decimal("0.02")

    # Test D: Zero fee
    alloc_d = allocate_gateway_fee_deterministically(sos_4, Decimal("0.00"))
    assert all(v == Decimal("0.00") for v in alloc_d.values())
    assert sum(alloc_d.values()) == Decimal("0.00")

    # Test E: Single SellerOrder receives 100%
    alloc_e = allocate_gateway_fee_deterministically(
        [_mk_in_memory_seller_order(u1, Decimal("250.00"))], Decimal("5.73")
    )
    assert alloc_e == {u1: Decimal("5.73")}

    # Test F: Negative fee, float fee, sub-minor fee, negative weight, mixed/non-2-decimal currency rejected
    with pytest.raises(ValueError, match="negative"):
        allocate_gateway_fee_deterministically(sos_4, Decimal("-0.01"))
    with pytest.raises(TypeError, match="Decimal"):
        allocate_gateway_fee_deterministically(sos_4, 0.02)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="two-decimal"):
        allocate_gateway_fee_deterministically(sos_4, Decimal("0.025"))
    with pytest.raises(ValueError, match="negative"):
        allocate_gateway_fee_deterministically(
            [_mk_in_memory_seller_order(u1, Decimal("-10.00"))], Decimal("0.00")
        )
    with pytest.raises(ValueError, match="mixed currencies"):
        allocate_gateway_fee_deterministically(
            [
                _mk_in_memory_seller_order(u1, Decimal("100.00"), currency="INR"),
                _mk_in_memory_seller_order(u2, Decimal("100.00"), currency="USD"),
            ],
            Decimal("1.00"),
        )
    with pytest.raises(ValueError, match="non-two-decimal"):
        allocate_gateway_fee_deterministically(
            [_mk_in_memory_seller_order(u1, Decimal("100.00"), currency="JPY")],
            Decimal("1.00"),
        )

    # Test G: Empty list & Zero weights
    # - Empty sellers + zero fee -> {}
    assert allocate_gateway_fee_deterministically([], Decimal("0.00")) == {}
    # - Empty sellers + positive fee -> explicit ValueError
    with pytest.raises(ValueError, match="empty SellerOrder list"):
        allocate_gateway_fee_deterministically([], Decimal("0.05"))

    # - All-zero weights + zero fee -> zero allocations
    zero_sos = [_mk_in_memory_seller_order(uid, Decimal("0.00")) for uid in (u3, u1, u2)]
    assert allocate_gateway_fee_deterministically(zero_sos, Decimal("0.00")) == {
        u1: Decimal("0.00"),
        u2: Decimal("0.00"),
        u3: Decimal("0.00"),
    }
    # - All-zero weights + positive fee (multi-seller and single-seller) -> explicit ValueError
    with pytest.raises(ValueError, match="all SellerOrder totals are zero"):
        allocate_gateway_fee_deterministically(zero_sos, Decimal("0.05"))
    with pytest.raises(ValueError, match="all SellerOrder totals are zero"):
        allocate_gateway_fee_deterministically(
            [_mk_in_memory_seller_order(u1, Decimal("0.00"))], Decimal("0.01")
        )

    # - Mixed zero + positive weights -> preserves largest-remainder, zero-weight stays 0.00
    mixed_zero = [
        _mk_in_memory_seller_order(u1, Decimal("0.00")),
        _mk_in_memory_seller_order(u2, Decimal("100.00")),
        _mk_in_memory_seller_order(u3, Decimal("100.00")),
    ]
    alloc_g_mixed = allocate_gateway_fee_deterministically(mixed_zero, Decimal("0.03"))
    assert alloc_g_mixed == {
        u1: Decimal("0.00"),
        u2: Decimal("0.02"),
        u3: Decimal("0.01"),
    }
    mixed_zero_tail = [
        _mk_in_memory_seller_order(u1, Decimal("0.00")),
        _mk_in_memory_seller_order(u2, Decimal("0.00")),
        _mk_in_memory_seller_order(u3, Decimal("100.00")),
    ]
    assert allocate_gateway_fee_deterministically(mixed_zero_tail, Decimal("0.05")) == {
        u1: Decimal("0.00"),
        u2: Decimal("0.00"),
        u3: Decimal("0.05"),
    }

    # Test H: Order-independent determinism across reversed / shuffled orderings
    import itertools

    ref = allocate_gateway_fee_deterministically([b1, b2, b3], Decimal("1.01"))
    for perm in itertools.permutations([b1, b2, b3]):
        assert allocate_gateway_fee_deterministically(list(perm), Decimal("1.01")) == ref

    # Test I: Numeric(12, 2) extreme large values without float precision drift
    big_1 = _mk_in_memory_seller_order(u1, Decimal("9999999999.99"))
    big_2 = _mk_in_memory_seller_order(u2, Decimal("9999999999.99"))
    big_3 = _mk_in_memory_seller_order(u3, Decimal("0.01"))
    alloc_big = allocate_gateway_fee_deterministically(
        [big_1, big_2, big_3], Decimal("9999999999.99")
    )
    assert sum(alloc_big.values()) == Decimal("9999999999.99")
    assert all(v >= Decimal("0.00") for v in alloc_big.values())

    # Test J: Systematic invariants across varied counts, skewed weights, and fees
    ids = [uuid.UUID(f"00000000-0000-0000-0000-0000000000{i:02d}") for i in range(1, 8)]
    test_fees = [Decimal("0.00"), Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.07"), Decimal("1.99"), Decimal("103.00")]
    weight_sets = [
        [Decimal("100.00")] * 4,
        [Decimal("100.00")] * 7,
        [Decimal("0.01"), Decimal("0.01"), Decimal("99.98"), Decimal("500.00")],
        [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")],
        [Decimal("0.00"), Decimal("19.99"), Decimal("0.01"), Decimal("80.00")],
    ]
    for weights in weight_sets:
        sos = [_mk_in_memory_seller_order(ids[idx], w) for idx, w in enumerate(weights)]
        for fee in test_fees:
            alloc = allocate_gateway_fee_deterministically(sos, fee)
            assert sum(alloc.values()) == fee
            assert all(amount >= Decimal("0.00") for amount in alloc.values())


def test_postgres_gateway_fee_largest_remainder_payment_capture_integration(
    monkeypatch, pg_isolated_session_factory
):
    """
    Covers Test K on isolated PostgreSQL with ck_seller_order_gateway_fee_non_negative
    and trg_seller_ledger_entries_immutable active:
      - 4 equal ₹100.00 SellerOrders under one parent marketplace Order (₹400.00).
      - Captures payment with razorpay fee = 2 paise (₹0.02).
      - Before 4D-6A this failed with negative fee allocation (-0.01); after 4D-6A it succeeds,
        allocating 0.01 to the two smallest SellerOrder IDs and 0.00 to the other two,
        and posts exact immutable gateway_fee ledger entries summing to -0.02.
    """
    from app.models.commission_rule import CommissionRule
    from app.models.user import User
    from app.models.user_role import UserRole
    from app.services.payment_service import verify_marketplace_payment

    _, SessionLocal = pg_isolated_session_factory
    setup_db = SessionLocal()

    try:
        uid = uuid.uuid4().hex[:8]
        admin = User(
            first_name="PG",
            last_name="AdminFee",
            email=f"pg-adm-fee-{uid}@example.com",
            password_hash="h",
            is_active=True,
        )
        setup_db.add(admin)
        setup_db.flush()
        setup_db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
        setup_db.flush()

        if (
            setup_db.execute(
                select(CommissionRule).where(
                    CommissionRule.business_id.is_(None),
                    CommissionRule.is_active.is_(True),
                )
            ).scalar_one_or_none()
            is None
        ):
            setup_db.add(
                CommissionRule(
                    business_id=None,
                    rate=Decimal("0.1000"),
                    is_active=True,
                    created_by_user_id=admin.id,
                )
            )
            setup_db.flush()

        cart = Cart(
            business_id=None,
            store_id=None,
            session_id=uuid.uuid4(),
            status="converted",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        setup_db.add(cart)
        setup_db.flush()

        order = Order(
            order_number=f"ORD-FEE-{uid}".upper(),
            business_id=None,
            store_id=None,
            cart_id=cart.id,
            customer_name="Fee Buyer",
            customer_email=f"fee.buyer.{uid}@example.com",
            customer_phone="+919999999998",
            shipping_address={
                "address_line_1": "MG Rd",
                "city": "BLR",
                "state": "KA",
                "postal_code": "560001",
                "country_code": "IN",
            },
            currency="INR",
            subtotal=Decimal("400.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("400.00"),
            status="pending",
            payment_status="unpaid",
            refund_status="none",
        )
        setup_db.add(order)
        setup_db.flush()

        so_ids: list[uuid.UUID] = []
        biz_ids: list[uuid.UUID] = []
        for idx in range(4):
            biz = Business(
                name=f"FeeBiz{idx} {uid}",
                slug=f"feebiz-{idx}-{uid}",
                business_type="retail",
                currency="INR",
                status="active",
                approval_status="approved",
            )
            setup_db.add(biz)
            setup_db.flush()
            st = Store(
                business_id=biz.id,
                name=f"FeeStore{idx} {uid}",
                slug=f"feestore-{idx}-{uid}",
                status="active",
            )
            setup_db.add(st)
            setup_db.flush()
            so = SellerOrder(
                marketplace_order_id=order.id,
                seller_order_number=f"SO-FEE-{idx}-{uid}".upper(),
                business_id=biz.id,
                store_id=st.id,
                currency="INR",
                subtotal=Decimal("100.00"),
                shipping_fee=Decimal("0.00"),
                discount_amount=Decimal("0.00"),
                total_amount=Decimal("100.00"),
                status="pending",
            )
            setup_db.add(so)
            setup_db.flush()
            so_ids.append(so.id)
            biz_ids.append(biz.id)

        rzp_order_id = f"order_fee_{uid}"
        rzp_pay_id = f"pay_fee_{uid}"
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-FEE-{uid}".upper(),
            provider="razorpay",
            provider_order_id=rzp_order_id,
            amount=Decimal("400.00"),
            currency="INR",
            status="initiated",
        )
        setup_db.add(payment)
        setup_db.commit()

        payment_id = payment.id
        order_number = order.order_number
        guest_email = order.customer_email
    finally:
        setup_db.close()

    gw_payload = {
        "id": rzp_pay_id,
        "order_id": rzp_order_id,
        "amount": 40000,
        "currency": "INR",
        "status": "captured",
        "method": "upi",
        "captured": True,
        "fee": 2,  # ₹0.02 total fee across 4 equal ₹100.00 SellerOrders
    }
    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: gw_payload,
    )

    cap_db = SessionLocal()
    try:
        verified = verify_marketplace_payment(
            cap_db,
            payment_id=payment_id,
            razorpay_payment_id=rzp_pay_id,
            razorpay_order_id=rzp_order_id,
            razorpay_signature="valid_sig",
            guest_order_number=order_number,
            guest_email=guest_email,
        )
        assert verified.status == "captured"
        # Idempotent replay preserves snapshots and does not alter fees/ledger
        replayed = verify_marketplace_payment(
            cap_db,
            payment_id=payment_id,
            razorpay_payment_id=rzp_pay_id,
            razorpay_order_id=rzp_order_id,
            razorpay_signature="valid_sig",
            guest_order_number=order_number,
            guest_email=guest_email,
        )
        assert replayed.status == "captured"
    finally:
        cap_db.close()

    ver_db = SessionLocal()
    try:
        sorted_sos = (
            ver_db.execute(
                select(SellerOrder)
                .where(SellerOrder.id.in_(so_ids))
                .order_by(SellerOrder.id.asc())
            )
            .scalars()
            .all()
        )
        assert [so.gateway_fee_amount for so in sorted_sos] == [
            Decimal("0.01"),
            Decimal("0.01"),
            Decimal("0.00"),
            Decimal("0.00"),
        ]
        assert sum(so.gateway_fee_amount for so in sorted_sos) == Decimal("0.02")
        assert [so.net_seller_amount for so in sorted_sos] == [
            Decimal("89.99"),
            Decimal("89.99"),
            Decimal("90.00"),
            Decimal("90.00"),
        ]

        gw_entries = (
            ver_db.execute(
                select(SellerLedgerEntry)
                .where(
                    SellerLedgerEntry.payment_id == payment_id,
                    SellerLedgerEntry.entry_type == "gateway_fee",
                )
                .order_by(SellerLedgerEntry.seller_order_id.asc())
            )
            .scalars()
            .all()
        )
        assert len(gw_entries) == 2
        assert all(e.amount == Decimal("-0.01") for e in gw_entries)
        assert sum(e.amount for e in gw_entries) == Decimal("-0.02")
        assert [e.seller_order_id for e in gw_entries] == [
            sorted_sos[0].id,
            sorted_sos[1].id,
        ]
    finally:
        ver_db.close()
