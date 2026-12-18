from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.refund import Refund
from app.models.returns import Return
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User


def _create_sqlite_order_graph(
    db_session: Session,
    *,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user(email=f"m5_owner_{uuid.uuid4().hex[:8]}@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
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
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
    )
    db_session.add(order)
    db_session.flush()

    seller_order = SellerOrder(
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
    db_session.add_all([seller_order, payment])
    db_session.flush()

    ret = Return(
        business_id=biz.id,
        order_id=order.id,
        seller_order_id=seller_order.id,
        requested_by_user_id=owner.id,
        return_number=f"RET-{uuid.uuid4().hex[:8].upper()}",
        reason="Damaged item",
    )
    db_session.add(ret)
    db_session.commit()
    return owner, biz, store, order, seller_order, payment, ret


def _create_isolated_pg_order_graph(pg_session: Session):
    """Create isolated fixture records inside an uncommitted outer PG transaction."""
    suffix = uuid.uuid4().hex[:10]
    owner = User(
        first_name="PG",
        last_name="Tester",
        email=f"pg_m5_{suffix}@example.com",
        password_hash="not-used-in-db-test",
        is_active=True,
    )
    biz = Business(
        name=f"PG Seller {suffix}",
        slug=f"pg-seller-{suffix}",
        business_type="retail",
        status="active",
    )
    pg_session.add_all([owner, biz])
    pg_session.flush()

    store = Store(
        business_id=biz.id,
        name=f"PG Store {suffix}",
        slug=f"pg-store-{suffix}",
        status="active",
    )
    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    pg_session.add_all([store, cart])
    pg_session.flush()

    order = Order(
        order_number=f"ORD-PG-{suffix.upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="PG Buyer",
        customer_email=f"pg_buyer_{suffix}@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
    )
    pg_session.add(order)
    pg_session.flush()

    seller_order = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-PG-{suffix.upper()}",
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
        payment_number=f"PAY-PG-{suffix.upper()}",
        provider="razorpay",
        amount=Decimal("500.00"),
        currency="INR",
        status="captured",
    )
    pg_session.add_all([seller_order, payment])
    pg_session.flush()

    ret = Return(
        business_id=biz.id,
        order_id=order.id,
        seller_order_id=seller_order.id,
        requested_by_user_id=owner.id,
        return_number=f"RET-PG-{suffix.upper()}",
        reason="Damaged item",
    )
    pg_session.add(ret)
    pg_session.flush()
    return owner, biz, store, order, seller_order, payment, ret


def test_migration_5_seller_order_and_refund_constraints_sqlite(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    _, _, _, order, seller_order, payment, ret = _create_sqlite_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
    )

    assert seller_order.refund_status == "none"

    # Invalid SellerOrder.refund_status rejected
    seller_order.refund_status = "bogus_status"
    with pytest.raises(IntegrityError) as exc_so:
        db_session.flush()
    assert "ck_seller_order_refund_status_valid" in str(exc_so.value)
    db_session.rollback()

    # Invalid Refund.refund_type rejected
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            refund_type="invalid_type",
        )
    )
    with pytest.raises(IntegrityError) as exc_rtype:
        db_session.flush()
    assert "ck_refunds_refund_type_valid" in str(exc_rtype.value)
    db_session.rollback()

    # Negative commissionable_refund_amount rejected
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            commissionable_refund_amount=Decimal("-0.01"),
            currency="INR",
            refund_type="return",
        )
    )
    with pytest.raises(IntegrityError) as exc_neg_comm:
        db_session.flush()
    assert "ck_refunds_commissionable_amount_bounds" in str(exc_neg_comm.value)
    db_session.rollback()

    # commissionable_refund_amount > amount rejected
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            commissionable_refund_amount=Decimal("120.00"),
            currency="INR",
            refund_type="return",
        )
    )
    with pytest.raises(IntegrityError) as exc_over_comm:
        db_session.flush()
    assert "ck_refunds_commissionable_amount_bounds" in str(exc_over_comm.value)
    db_session.rollback()

    # Orphaned capture refund cannot belong to a SellerOrder
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            return_id=None,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
        )
    )
    with pytest.raises(IntegrityError) as exc_orphan_so:
        db_session.flush()
    assert "ck_refunds_orphaned_capture_invariant" in str(exc_orphan_so.value)
    db_session.rollback()

    # Orphaned capture refund cannot belong to a Return
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=None,
            return_id=ret.id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
        )
    )
    with pytest.raises(IntegrityError) as exc_orphan_ret:
        db_session.flush()
    assert "ck_refunds_orphaned_capture_invariant" in str(exc_orphan_ret.value)
    db_session.rollback()

    # Reverse invariant 1: refund_type='orphaned_capture' cannot have flag=False
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=None,
            return_id=None,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=False,
        )
    )
    with pytest.raises(IntegrityError) as exc_rev_1:
        db_session.flush()
    assert "ck_refunds_orphaned_capture_invariant" in str(exc_rev_1.value)
    db_session.rollback()

    # Reverse invariant 2: is_orphaned_capture_refund=True cannot have refund_type='standard'
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=None,
            return_id=None,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            refund_type="standard",
            is_orphaned_capture_refund=True,
        )
    )
    with pytest.raises(IntegrityError) as exc_rev_2:
        db_session.flush()
    assert "ck_refunds_orphaned_capture_invariant" in str(exc_rev_2.value)
    db_session.rollback()

    # Valid orphaned capture refund and valid SellerOrder return refund succeed
    long_gateway_pid = "pay_" + ("x" * 240)
    orphan_refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=None,
        return_id=None,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_payment_id=long_gateway_pid,
        amount=Decimal("500.00"),
        currency="INR",
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
    )
    seller_refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=seller_order.id,
        return_id=ret.id,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("100.00"),
        commissionable_refund_amount=Decimal("0.00"),
        currency="INR",
        refund_type="return",
    )
    db_session.add_all([orphan_refund, seller_refund])
    db_session.commit()

    assert orphan_refund.is_orphaned_capture_refund is True
    assert orphan_refund.provider_payment_id == long_gateway_pid
    assert seller_refund.refund_type == "return"


def test_payment_capture_conflict_constraints_and_defaults_sqlite(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    _, _, _, order, _, payment, _ = _create_sqlite_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
    )

    # Non-positive captured_amount rejected
    db_session.add(
        PaymentCaptureConflict(
            payment_id=payment.id,
            order_id=order.id,
            provider="razorpay",
            provider_order_id="order_rzp_1",
            gateway_payment_id="pay_rzp_1",
            captured_amount=Decimal("0.00"),
            currency="INR",
        )
    )
    with pytest.raises(IntegrityError) as exc_amt:
        db_session.flush()
    assert "ck_capture_conflict_amount_positive" in str(exc_amt.value)
    db_session.rollback()

    # Invalid status rejected
    db_session.add(
        PaymentCaptureConflict(
            payment_id=payment.id,
            order_id=order.id,
            provider="razorpay",
            provider_order_id="order_rzp_1",
            gateway_payment_id="pay_rzp_1",
            captured_amount=Decimal("500.00"),
            currency="INR",
            status="invalid",
        )
    )
    with pytest.raises(IntegrityError) as exc_stat:
        db_session.flush()
    assert "ck_capture_conflict_status_valid" in str(exc_stat.value)
    db_session.rollback()

    # Server defaults on ORM metadata work via raw SQL omitting provider, currency, status
    conflict_id = uuid.uuid4().hex
    row = db_session.execute(
        text(
            "INSERT INTO payment_capture_conflicts "
            "(id, payment_id, order_id, gateway_payment_id, captured_amount) "
            "VALUES (:id, :pid, :oid, :gpid, :amt) "
            "RETURNING provider, currency, status"
        ),
        {
            "id": conflict_id,
            "pid": payment.id.hex,
            "oid": order.id.hex,
            "gpid": "pay_rzp_unique",
            "amt": 500.00,
        },
    ).one()
    assert tuple(row) == ("razorpay", "INR", "open")
    db_session.commit()

    # Duplicate (payment_id, gateway_payment_id) rejected
    db_session.add(
        PaymentCaptureConflict(
            payment_id=payment.id,
            order_id=order.id,
            provider="razorpay",
            provider_order_id="order_rzp_1",
            gateway_payment_id="pay_rzp_unique",
            captured_amount=Decimal("500.00"),
            currency="INR",
        )
    )
    with pytest.raises(IntegrityError) as exc_dup:
        db_session.flush()
    err_msg = str(exc_dup.value)
    assert (
        "uq_capture_conflict_payment_gateway_pid" in err_msg
        or "payment_capture_conflicts.payment_id, payment_capture_conflicts.gateway_payment_id"
        in err_msg
    )
    db_session.rollback()


def test_postgres_migration_5_and_hardening_schema_metadata(
    pg_isolated_session_factory,
):
    pg_engine, _ = pg_isolated_session_factory
    try:
        insp = inspect(pg_engine)
        tables = set(insp.get_table_names())
        assert "payment_capture_conflicts" in tables

        so_cols = {c["name"]: c for c in insp.get_columns("seller_orders")}
        assert "refund_status" in so_cols
        assert so_cols["refund_status"]["nullable"] is False
        so_checks = {c["name"] for c in insp.get_check_constraints("seller_orders")}
        assert "ck_seller_order_refund_status_valid" in so_checks

        return_cols = {c["name"]: c for c in insp.get_columns("returns")}
        assert "requested_by_user_id" in return_cols
        return_indexes = {i["name"] for i in insp.get_indexes("returns")}
        assert "ix_returns_seller_order_id" in return_indexes

        refund_cols = {c["name"]: c for c in insp.get_columns("refunds")}
        assert {
            "refund_type",
            "commissionable_refund_amount",
            "provider_payment_id",
            "is_orphaned_capture_refund",
        }.issubset(refund_cols.keys())
        assert refund_cols["provider_payment_id"]["type"].length == 255
        refund_checks = {c["name"]: c for c in insp.get_check_constraints("refunds")}
        assert {
            "ck_refunds_refund_type_valid",
            "ck_refunds_commissionable_amount_bounds",
            "ck_refunds_orphaned_capture_invariant",
        }.issubset(refund_checks.keys())
        assert "return_id IS NULL" in refund_checks["ck_refunds_orphaned_capture_invariant"]["sqltext"]
        refund_indexes = {i["name"] for i in insp.get_indexes("refunds")}
        assert {
            "ix_refunds_provider_payment_id",
            "ix_refunds_orphaned_capture",
        }.issubset(refund_indexes)

        conflict_cols = {c["name"]: c for c in insp.get_columns("payment_capture_conflicts")}
        assert conflict_cols["provider_order_id"]["type"].length == 255
        assert conflict_cols["gateway_payment_id"]["type"].length == 255
        assert conflict_cols["provider"]["default"] is not None
        assert conflict_cols["currency"]["default"] is not None
        conflict_uniques = {
            u["name"] for u in insp.get_unique_constraints("payment_capture_conflicts")
        }
        assert "uq_capture_conflict_payment_gateway_pid" in conflict_uniques
    finally:
        pass


def test_postgres_runtime_constraints_updates_and_server_defaults(
    pg_isolated_session_factory,
):
    """
    Execute real PostgreSQL INSERT and UPDATE statements against all Migration 5 + j7e8f9a0b1c2
    constraints and server defaults inside an isolated transaction rolled back on exit.
    """
    pg_engine, _ = pg_isolated_session_factory
    try:
        with pg_engine.connect() as conn:
            outer_tx = conn.begin()
            try:
                pg_session = Session(bind=conn)
                owner, biz, store, order, seller_order, payment, ret = (
                    _create_isolated_pg_order_graph(pg_session)
                )

                # 1. Verify PostgreSQL server defaults via raw SQL INSERT omitting defaulted columns
                so_default_cart = Cart(
                    business_id=None,
                    store_id=None,
                    session_id=uuid.uuid4(),
                    status="converted",
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                )
                pg_session.add(so_default_cart)
                pg_session.flush()

                so_default_order = Order(
                    order_number=f"ORD-DEF-{uuid.uuid4().hex[:8].upper()}",
                    business_id=None,
                    store_id=None,
                    cart_id=so_default_cart.id,
                    customer_name="PG Default Buyer",
                    customer_email="pg_def_buyer@example.com",
                    customer_phone="+919999999999",
                    shipping_address=order.shipping_address,
                    currency="INR",
                    subtotal=Decimal("100.00"),
                    total_amount=Decimal("100.00"),
                )
                pg_session.add(so_default_order)
                pg_session.flush()

                so_default_row = conn.execute(
                    text(
                        "INSERT INTO seller_orders "
                        "(id, marketplace_order_id, seller_order_number, business_id, store_id, "
                        "currency, subtotal, shipping_fee, discount_amount, total_amount, "
                        "commission_rate, commission_amount, gateway_fee_amount, net_seller_amount, status) "
                        "VALUES (:id, :mo_id, :num, :biz_id, :store_id, "
                        "'INR', 100.00, 0.00, 0.00, 100.00, 0.1000, 10.00, 0.00, 90.00, 'pending') "
                        "RETURNING refund_status"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "mo_id": so_default_order.id,
                        "num": f"SO-DEF-{uuid.uuid4().hex[:8].upper()}",
                        "biz_id": biz.id,
                        "store_id": store.id,
                    },
                ).one()
                assert so_default_row[0] == "none"

                refund_default_row = conn.execute(
                    text(
                        "INSERT INTO refunds "
                        "(id, payment_id, order_id, seller_order_id, refund_number, provider, "
                        "amount, currency, status, speed_requested, created_at, updated_at) "
                        "VALUES (:id, :pid, :oid, :so_id, :rnum, 'razorpay', "
                        "50.00, 'INR', 'pending', 'normal', NOW(), NOW()) "
                        "RETURNING id, refund_type, is_orphaned_capture_refund"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "pid": payment.id,
                        "oid": order.id,
                        "so_id": seller_order.id,
                        "rnum": f"REF-DEF-{uuid.uuid4().hex[:8].upper()}",
                    },
                ).one()
                valid_refund_id = refund_default_row[0]
                assert refund_default_row[1] == "standard"
                assert refund_default_row[2] is False

                long_order_id = "order_" + ("o" * 249)  # 255 chars
                long_gateway_pid = "pay_" + ("p" * 251)  # 255 chars
                assert len(long_order_id) == 255
                assert len(long_gateway_pid) == 255

                conflict_default_row = conn.execute(
                    text(
                        "INSERT INTO payment_capture_conflicts "
                        "(id, payment_id, order_id, provider_order_id, gateway_payment_id, captured_amount) "
                        "VALUES (:id, :pid, :oid, :poid, :gpid, 500.00) "
                        "RETURNING id, provider, currency, status"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "pid": payment.id,
                        "oid": order.id,
                        "poid": long_order_id,
                        "gpid": long_gateway_pid,
                    },
                ).one()
                conflict_id = conflict_default_row[0]
                assert (conflict_default_row[1], conflict_default_row[2], conflict_default_row[3]) == (
                    "razorpay",
                    "INR",
                    "open",
                )

                # Valid 255-char provider_payment_id orphaned refund for UPDATE tests below
                valid_orphan_id = uuid.uuid4()
                conn.execute(
                    text(
                        "INSERT INTO refunds "
                        "(id, payment_id, order_id, seller_order_id, return_id, refund_number, "
                        "provider, provider_payment_id, amount, currency, status, speed_requested, "
                        "refund_type, is_orphaned_capture_refund, created_at, updated_at) "
                        "VALUES (:id, :pid, :oid, NULL, NULL, :rnum, 'razorpay', :ppid, "
                        "500.00, 'INR', 'pending', 'normal', 'orphaned_capture', TRUE, NOW(), NOW())"
                    ),
                    {
                        "id": valid_orphan_id,
                        "pid": payment.id,
                        "oid": order.id,
                        "rnum": f"REF-ORP-{uuid.uuid4().hex[:8].upper()}",
                        "ppid": long_gateway_pid,
                    },
                )

                def _assert_pg_violation(stmt: str, params: dict, expected_constraint: str):
                    sp = conn.begin_nested()
                    try:
                        with pytest.raises(IntegrityError) as exc_info:
                            conn.execute(text(stmt), params)
                        assert expected_constraint in str(exc_info.value)
                    finally:
                        if sp.is_active:
                            sp.rollback()

                # 2a. Invalid Refund constraints (INSERT & UPDATE)
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, refund_number, provider, "
                    "amount, currency, status, speed_requested, refund_type, created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, :so_id, :rnum, 'razorpay', 50.00, 'INR', "
                    "'pending', 'normal', 'bad_type', NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "so_id": seller_order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_refund_type_valid",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, refund_number, provider, "
                    "amount, commissionable_refund_amount, currency, status, speed_requested, "
                    "refund_type, created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, :so_id, :rnum, 'razorpay', 50.00, -0.01, 'INR', "
                    "'pending', 'normal', 'return', NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "so_id": seller_order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_commissionable_amount_bounds",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, refund_number, provider, "
                    "amount, commissionable_refund_amount, currency, status, speed_requested, "
                    "refund_type, created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, :so_id, :rnum, 'razorpay', 50.00, 60.00, 'INR', "
                    "'pending', 'normal', 'return', NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "so_id": seller_order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_commissionable_amount_bounds",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, return_id, refund_number, provider, "
                    "amount, currency, status, speed_requested, refund_type, is_orphaned_capture_refund, "
                    "created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, :so_id, NULL, :rnum, 'razorpay', 50.00, 'INR', "
                    "'pending', 'normal', 'orphaned_capture', TRUE, NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "so_id": seller_order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, return_id, refund_number, provider, "
                    "amount, currency, status, speed_requested, refund_type, is_orphaned_capture_refund, "
                    "created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, NULL, :ret_id, :rnum, 'razorpay', 50.00, 'INR', "
                    "'pending', 'normal', 'orphaned_capture', TRUE, NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "ret_id": ret.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, return_id, refund_number, provider, "
                    "amount, currency, status, speed_requested, refund_type, is_orphaned_capture_refund, "
                    "created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, NULL, NULL, :rnum, 'razorpay', 50.00, 'INR', "
                    "'pending', 'normal', 'orphaned_capture', FALSE, NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "INSERT INTO refunds "
                    "(id, payment_id, order_id, seller_order_id, return_id, refund_number, provider, "
                    "amount, currency, status, speed_requested, refund_type, is_orphaned_capture_refund, "
                    "created_at, updated_at) "
                    "VALUES (:id, :pid, :oid, NULL, NULL, :rnum, 'razorpay', 50.00, 'INR', "
                    "'pending', 'normal', 'standard', TRUE, NOW(), NOW())",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "rnum": f"REF-{uuid.uuid4().hex[:8]}"},
                    "ck_refunds_orphaned_capture_invariant",
                )
                # UPDATE violations on existing rows
                _assert_pg_violation(
                    "UPDATE refunds SET commissionable_refund_amount = -1.00 WHERE id = :id",
                    {"id": valid_refund_id},
                    "ck_refunds_commissionable_amount_bounds",
                )
                _assert_pg_violation(
                    "UPDATE refunds SET refund_type = 'orphaned_capture' WHERE id = :id",
                    {"id": valid_refund_id},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "UPDATE refunds SET return_id = :ret_id WHERE id = :id",
                    {"id": valid_orphan_id, "ret_id": ret.id},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "UPDATE refunds SET is_orphaned_capture_refund = FALSE WHERE id = :id",
                    {"id": valid_orphan_id},
                    "ck_refunds_orphaned_capture_invariant",
                )
                _assert_pg_violation(
                    "UPDATE seller_orders SET refund_status = 'bogus' WHERE id = :id",
                    {"id": seller_order.id},
                    "ck_seller_order_refund_status_valid",
                )

                # 2b. Invalid PaymentCaptureConflict constraints (INSERT & UPDATE)
                _assert_pg_violation(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount) "
                    "VALUES (:id, :pid, :oid, :gpid, 0.00)",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "gpid": "pay_zero"},
                    "ck_capture_conflict_amount_positive",
                )
                _assert_pg_violation(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount, status) "
                    "VALUES (:id, :pid, :oid, :gpid, 100.00, 'bogus')",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "gpid": "pay_bad_status"},
                    "ck_capture_conflict_status_valid",
                )
                _assert_pg_violation(
                    "UPDATE payment_capture_conflicts SET status = 'invalid_state' WHERE id = :id",
                    {"id": conflict_id},
                    "ck_capture_conflict_status_valid",
                )
                _assert_pg_violation(
                    "UPDATE payment_capture_conflicts SET captured_amount = -10.00 WHERE id = :id",
                    {"id": conflict_id},
                    "ck_capture_conflict_amount_positive",
                )

                # 2c. Duplicate (payment_id, gateway_payment_id) rejected with exact constraint name
                _assert_pg_violation(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount) "
                    "VALUES (:id, :pid, :oid, :gpid, 500.00)",
                    {"id": uuid.uuid4(), "pid": payment.id, "oid": order.id, "gpid": long_gateway_pid},
                    "uq_capture_conflict_payment_gateway_pid",
                )

                # 2d. Valid status updates succeed cleanly inside PG transaction
                conn.execute(
                    text(
                        "UPDATE seller_orders SET refund_status = 'partially_refunded' WHERE id = :id"
                    ),
                    {"id": seller_order.id},
                )
                conn.execute(
                    text(
                        "UPDATE payment_capture_conflicts SET status = 'refunded', "
                        "recovery_refund_id = :ref_id, resolved_at = NOW() WHERE id = :cid"
                    ),
                    {"ref_id": valid_orphan_id, "cid": conflict_id},
                )
            finally:
                if outer_tx.is_active:
                    outer_tx.rollback()
    finally:
        pass
