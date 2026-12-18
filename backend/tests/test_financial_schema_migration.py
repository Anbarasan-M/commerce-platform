from decimal import Decimal
import uuid

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.commission_rule import CommissionRule
from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement, SellerSettlementItem


def test_commission_rule_constraints_and_partial_uniqueness(
    db_session,
    create_user,
    create_business_with_membership,
):
    owner = create_user(email="cr_owner@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")

    # Rate outside [0, 1] rejected
    db_session.add(CommissionRule(business_id=None, rate=Decimal("1.5000")))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Only one active default rule allowed
    db_session.add(
        CommissionRule(business_id=None, rate=Decimal("0.1000"), is_active=True)
    )
    db_session.commit()

    db_session.add(
        CommissionRule(business_id=None, rate=Decimal("0.1500"), is_active=True)
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Inactive historical default rule is allowed alongside active one
    db_session.add(
        CommissionRule(business_id=None, rate=Decimal("0.0800"), is_active=False)
    )
    db_session.commit()

    # Only one active override per seller allowed
    db_session.add(
        CommissionRule(business_id=biz.id, rate=Decimal("0.0500"), is_active=True)
    )
    db_session.commit()

    db_session.add(
        CommissionRule(business_id=biz.id, rate=Decimal("0.0600"), is_active=True)
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_seller_ledger_sign_convention_and_idempotency_constraints(
    db_session,
    create_user,
    create_business_with_membership,
):
    owner = create_user(email="led_owner@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    src_id = uuid.uuid4()

    # Zero amount rejected
    db_session.add(
        SellerLedgerEntry(
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("0.00"),
            currency="INR",
            source_type="seller_order",
            source_id=src_id,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Wrong sign rejected (negative gross_earning)
    db_session.add(
        SellerLedgerEntry(
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("-100.00"),
            currency="INR",
            source_type="seller_order",
            source_id=src_id,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Wrong sign rejected (positive marketplace_commission)
    db_session.add(
        SellerLedgerEntry(
            business_id=biz.id,
            entry_type="marketplace_commission",
            amount=Decimal("10.00"),
            currency="INR",
            source_type="seller_order",
            source_id=src_id,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Valid entries + idempotency duplicate rejection
    valid_gross = SellerLedgerEntry(
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("500.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_id,
    )
    db_session.add(valid_gross)
    db_session.commit()

    dup_gross = SellerLedgerEntry(
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("500.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_id,
    )
    db_session.add(dup_gross)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Negative commission + signed seller_adjustment allowed
    db_session.add_all(
        [
            SellerLedgerEntry(
                business_id=biz.id,
                entry_type="marketplace_commission",
                amount=Decimal("-50.00"),
                currency="INR",
                source_type="seller_order",
                source_id=src_id,
            ),
            SellerLedgerEntry(
                business_id=biz.id,
                entry_type="seller_adjustment",
                amount=Decimal("-25.00"),
                currency="INR",
                source_type="adjustment",
                source_id=uuid.uuid4(),
            ),
        ]
    )
    db_session.commit()


def test_settlement_constraints_and_nullable_marketplace_payment_refund_links(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    from datetime import datetime, timedelta, timezone
    from app.models.cart import Cart

    owner = create_user(email="set_owner@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)

    # Zero/negative settlement payout rejected
    db_session.add(
        SellerSettlement(
            business_id=biz.id,
            settlement_number="SET-NEG-1",
            currency="INR",
            net_payout_amount=Decimal("0.00"),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Single ledger entry cannot belong to two settlement batches
    entry = SellerLedgerEntry(
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("500.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    s1 = SellerSettlement(
        business_id=biz.id,
        settlement_number="SET-OK-1",
        currency="INR",
        gross_amount=Decimal("500.00"),
        net_payout_amount=Decimal("500.00"),
    )
    s2 = SellerSettlement(
        business_id=biz.id,
        settlement_number="SET-OK-2",
        currency="INR",
        gross_amount=Decimal("500.00"),
        net_payout_amount=Decimal("500.00"),
    )
    db_session.add_all([entry, s1, s2])
    db_session.commit()

    db_session.add(SellerSettlementItem(settlement_id=s1.id, ledger_entry_id=entry.id))
    db_session.commit()

    db_session.add(SellerSettlementItem(settlement_id=s2.id, ledger_entry_id=entry.id))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Marketplace payment (business_id=None, store_id=None) and seller-attributed refund work
    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="Buyer",
        customer_email="buyer@example.com",
        customer_phone="+919999999999",
        shipping_address={"address_line_1": "MG Rd", "city": "BLR", "state": "KA", "postal_code": "560001", "country_code": "IN"},
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
    )
    db_session.add(order)
    db_session.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        commission_rate=Decimal("0.1000"),
        commission_amount=Decimal("50.00"),
        net_seller_amount=Decimal("450.00"),
    )
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        amount=Decimal("500.00"),
        currency="INR",
        status="captured",
    )
    db_session.add_all([so, payment])
    db_session.flush()

    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number=f"REF-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        amount=Decimal("100.00"),
        currency="INR",
    )
    db_session.add(refund)
    db_session.commit()
    assert refund.seller_order_id == so.id


def test_postgres_migration_4_tables_and_columns_present():
    from sqlalchemy import create_engine

    pg_engine = create_engine(settings.DATABASE_URL)
    insp = inspect(pg_engine)
    tables = set(insp.get_table_names())
    assert {
        "commission_rules",
        "seller_ledger_entries",
        "seller_settlements",
        "seller_settlement_items",
    }.issubset(tables)

    payment_cols = {c["name"]: c for c in insp.get_columns("payments")}
    assert payment_cols["business_id"]["nullable"] is True
    assert payment_cols["store_id"]["nullable"] is True

    refund_cols = {c["name"]: c for c in insp.get_columns("refunds")}
    assert "seller_order_id" in refund_cols

    so_cols = {c["name"]: c for c in insp.get_columns("seller_orders")}
    assert {
        "commission_rate",
        "commission_amount",
        "gateway_fee_amount",
        "net_seller_amount",
    }.issubset(so_cols.keys())
    pg_engine.dispose()
