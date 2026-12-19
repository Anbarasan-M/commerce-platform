from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
import threading
import uuid

from fastapi.testclient import TestClient
import pytest
import razorpay.errors
import requests
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.core.jwt import create_access_token
from app.core.rate_limit import reset_rate_limiters
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import (
    payment_service,
    reconciliation_runner,
    refund_reconciliation_service,
    refund_service,
)
from app.services.inventory_reservation_service import create_reservation_for_order_item
from app.services.payment_service import (
    CaptureConflictAlreadyResolvedError,
    CaptureConflictNotFoundError,
    DuplicateGatewayPaymentOwnershipError,
    RecoveryEligibilityError,
    recover_payment_capture_conflict,
)
from app.services.payment_webhook_service import process_refund_webhook
from app.services.reconciliation_runner import get_stale_refund_candidates
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.refund_service import (
    get_admin_marketplace_refund_by_id,
    initiate_marketplace_seller_order_refund,
    initiate_orphaned_capture_refund,
    list_admin_marketplace_refunds,
    list_customer_order_refunds,
    list_seller_order_refunds,
    submit_orphaned_capture_refund,
    sync_orphaned_capture_refund,
)


def _seed_orphaned_conflict_scenario(
    db: Session,
    *,
    with_customer: bool = True,
    orig_provider_payment_id: str | None = "DEFAULT",
    conflict_gateway_pid: str | None = "DEFAULT",
    conflict_status: str = "open",
) -> dict:
    uid = uuid.uuid4().hex[:6]
    admin = User(
        first_name="Orph",
        last_name="Admin",
        email=f"orph_adm_{uid}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    seller_user = User(
        first_name="Seller",
        last_name="User",
        email=f"orph_sel_{uid}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db.add_all([admin, seller_user])
    db.flush()
    db.add_all(
        [
            UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=seller_user.id, role="SELLER"),
        ]
    )
    db.flush()

    existing_default = db.execute(
        select(CommissionRule).where(
            CommissionRule.business_id.is_(None),
            CommissionRule.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if existing_default is None:
        db.add(
            CommissionRule(
                business_id=None,
                rate=Decimal("0.1000"),
                is_active=True,
                created_by_user_id=admin.id,
            )
        )
        db.flush()

    biz = Business(
        name=f"Orph Biz {uid}",
        slug=f"orph-biz-{uid}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.flush()
    db.add(
        BusinessMembership(
            business_id=biz.id,
            user_id=seller_user.id,
            role="owner",
            status="active",
        )
    )
    store = Store(
        business_id=biz.id,
        name=f"Orph Store {uid}",
        slug=f"orph-store-{uid}",
        status="active",
    )
    db.add(store)
    db.flush()
    prod = Product(
        business_id=biz.id,
        store_id=store.id,
        name=f"Orph Prod {uid}",
        slug=f"orph-prod-{uid}",
        status="active",
    )
    db.add(prod)
    db.flush()
    var = ProductVariant(
        product_id=prod.id,
        name="Default",
        sku=f"SKU-ORPH-{uid}".upper(),
        price=Decimal("500.00"),
        attributes={},
        status="active",
    )
    db.add(var)
    db.flush()
    inv = Inventory(variant_id=var.id, quantity_on_hand=10, reserved_quantity=0)
    db.add(inv)
    db.flush()

    cust = None
    cust_user = None
    if with_customer:
        cust_user = User(
            first_name="Buyer",
            last_name="Orph",
            email=f"orph_buyer_{uid}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(cust_user)
        db.flush()
        db.add(UserRole(user_id=cust_user.id, role="CUSTOMER"))
        cust = Customer(
            business_id=None,
            user_id=cust_user.id,
            first_name="Buyer",
            last_name="Orph",
            email=cust_user.email,
            phone="+919999999999",
            status="active",
        )
        db.add(cust)
        db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=cust.id if cust else None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(cart)
    db.flush()

    total_amount = Decimal("1500.00")
    order = Order(
        order_number=f"ORD-OB-{uid}".upper(),
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=cust.id if cust else None,
        customer_name="Buyer Orph",
        customer_email=cust.email if cust else f"guest.ob.{uid}@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=total_amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total_amount,
        status="pending",
        payment_status="unpaid",
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-OB-{uid}".upper(),
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=total_amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total_amount,
        status="pending",
        refund_status="none",
    )
    db.add(so)
    db.flush()

    oi = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=prod.id,
        variant_id=var.id,
        product_name=prod.name,
        variant_name=var.name,
        sku=var.sku,
        quantity=3,
        unit_price=Decimal("500.00"),
        line_total=total_amount,
    )
    db.add(oi)
    db.flush()

    res = create_reservation_for_order_item(
        db,
        inventory=inv,
        order_item=oi,
        marketplace_order_id=order.id,
        seller_order_id=so.id,
    )
    db.flush()
    inv.reserved_quantity = 0
    res.status = "released"
    res.released_at = datetime.now(timezone.utc)

    poid = f"order_ob_{uid}"
    orig_pid = (
        f"pay_fail_attempt1_{uid}"
        if orig_provider_payment_id == "DEFAULT"
        else orig_provider_payment_id
    )
    gpid = (
        f"pay_cap_sib2_{uid}"
        if conflict_gateway_pid == "DEFAULT"
        else conflict_gateway_pid
    )
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-OB-{uid}".upper(),
        provider="razorpay",
        provider_order_id=poid,
        provider_payment_id=orig_pid,
        amount=total_amount,
        currency="INR",
        status="failed",
        failure_reason="Gateway timeout",
        gateway_response={"error": "timeout"},
    )
    db.add(payment)
    db.flush()

    conflict = PaymentCaptureConflict(
        payment_id=payment.id,
        order_id=order.id,
        provider="razorpay",
        provider_order_id=poid,
        gateway_payment_id=gpid,
        captured_amount=total_amount,
        currency="INR",
        detected_via="webhook",
        gateway_response={
            "id": gpid,
            "order_id": poid,
            "amount": 150000,
            "currency": "INR",
            "status": "captured",
        },
        status=conflict_status,
        resolved_at=datetime.now(timezone.utc) if conflict_status != "open" else None,
    )
    db.add(conflict)
    db.commit()

    return {
        "uid": uid,
        "admin": admin,
        "admin_id": admin.id,
        "seller_user": seller_user,
        "seller_user_id": seller_user.id,
        "cust_user": cust_user,
        "cust_user_id": cust_user.id if cust_user else None,
        "customer": cust,
        "customer_id": cust.id if cust else None,
        "business_id": biz.id,
        "order_id": order.id,
        "order_number": order.order_number,
        "so_id": so.id,
        "inv_id": inv.id,
        "res_id": res.id,
        "payment_id": payment.id,
        "provider_order_id": poid,
        "orig_provider_payment_id": orig_pid,
        "gateway_payment_id": gpid,
        "conflict_id": conflict.id,
        "amount": total_amount,
        "amount_paise": 150000,
    }


def _gw_captured(
    *,
    gpid: str,
    poid: str,
    amount: int = 150000,
    amount_refunded: int = 0,
    status: str = "captured",
    currency: str = "INR",
) -> dict:
    return {
        "id": gpid,
        "order_id": poid,
        "amount": amount,
        "amount_refunded": amount_refunded,
        "currency": currency,
        "status": status,
        "captured": status == "captured",
    }


# =====================================================================
# 1. CREATION, ATTRIBUTION, PROCESSED LIFECYCLE, LOCK ORDER & VISIBILITY
# =====================================================================


def test_pg_orphaned_refund_creation_attribution_processed_lock_order_and_boundary(
    pg_isolated_session_factory, monkeypatch
):
    """Covers 1, 2, 3, 10, 13, 16, 24, 25, 29, 30 and ledger/order/inventory isolation."""
    pg_engine, PgSession = pg_isolated_session_factory
    reset_rate_limiters()
    setup_db = PgSession()
    try:
        sd = _seed_orphaned_conflict_scenario(setup_db)
        cid = sd["conflict_id"]
        pid = sd["payment_id"]
        oid = sd["order_id"]
        so_id = sd["so_id"]
        biz_id = sd["business_id"]
        gpid = sd["gateway_payment_id"]
        orig_pid = sd["orig_provider_payment_id"]
        poid = sd["provider_order_id"]
        admin_id = sd["admin_id"]
        cust_uid = sd["cust_user_id"]
        cust_id = sd["customer_id"]
        sel_uid = sd["seller_user_id"]

        inact_adm = User(
            first_name="Inact",
            last_name="Admin",
            email=f"inact_ob_{sd['uid']}@example.com",
            password_hash="h",
            is_active=False,
            is_verified=True,
        )
        setup_db.add(inact_adm)
        setup_db.flush()
        setup_db.add(UserRole(user_id=inact_adm.id, role="MARKETPLACE_ADMIN"))
        setup_db.commit()
        inact_id = inact_adm.id
    finally:
        setup_db.close()

    # 24. Non-admin & inactive admin rejected before any gateway/DB work
    auth_s = PgSession()
    try:
        for actor in (
            None,
            auth_s.get(User, cust_uid),
            auth_s.get(User, sel_uid),
            auth_s.get(User, inact_id),
        ):
            with pytest.raises(PermissionError):
                initiate_orphaned_capture_refund(auth_s, conflict_id=cid, actor_user=actor)
    finally:
        auth_s.close()

    rank_map = {
        "orders": 1,
        "seller_orders": 2,
        "returns": 3,
        "payments": 4,
        "payment_capture_conflicts": 5,
        "refunds": 6,
    }
    lock_events: list[tuple[str, str]] = []

    @event.listens_for(pg_engine, "before_cursor_execute")
    def _track_locks(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" not in statement.upper():
            return
        m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
        if m and m.group(1).lower() in rank_map:
            lock_events.append((m.group(1).lower(), statement))

    def _assert_no_pg_locks_held():
        probe = PgSession()
        try:
            active = probe.execute(
                text(
                    """
                    SELECT l.locktype, l.mode, COALESCE(c.relname, '')
                    FROM pg_locks l
                    LEFT JOIN pg_class c ON c.oid = l.relation
                    WHERE l.pid != pg_backend_pid()
                      AND (
                        l.locktype = 'transactionid'
                        OR (
                          c.relname IN (
                            'orders', 'seller_orders', 'returns',
                            'payments', 'payment_capture_conflicts', 'refunds'
                          )
                          AND l.mode IN ('RowShareLock', 'RowExclusiveLock', 'ExclusiveLock')
                        )
                      )
                    """
                )
            ).all()
            assert active == [], f"DB locks held across external gateway call: {active}"
        finally:
            probe.close()

    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda req_gpid: (
            _assert_no_pg_locks_held(),
            assert_eq(req_gpid, gpid),
            _gw_captured(gpid=gpid, poid=poid),
        )[-1],
    )

    rfnd_id_gw = f"rfnd_ob_ok_{sd['uid']}"
    create_calls: list[dict] = []

    def _fake_create_refund(*, payment_id: str, amount: int, refund_number: str, speed: str):
        # 30 & 10: no locks held during Razorpay refund POST + uses exact pay_cap_2 (NEVER pay_fail_1)
        _assert_no_pg_locks_held()
        assert payment_id == gpid
        assert payment_id != orig_pid
        assert amount == 150000
        create_calls.append(
            {"payment_id": payment_id, "amount": amount, "receipt": refund_number, "speed": speed}
        )
        return {
            "id": rfnd_id_gw,
            "payment_id": gpid,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
            "speed_requested": speed,
            "speed_processed": "normal",
        }

    monkeypatch.setattr(refund_service, "create_razorpay_refund", _fake_create_refund)

    s_init = PgSession()
    try:
        adm = s_init.get(User, admin_id)
        refund = initiate_orphaned_capture_refund(
            s_init,
            conflict_id=cid,
            actor_user=adm,
            reason="Order expired / customer requested refund",
            resolution_notes="Admin Option B refund",
            expected_payment_id=pid,
            expected_order_id=oid,
        )
        refund_id = refund.id
        refund_number = refund.refund_number
    finally:
        s_init.close()
        event.remove(pg_engine, "before_cursor_execute", _track_locks)

    # 29: Both TX1 (create 'processing') and TX2 (converge 'refunded') followed canonical rank order
    ranks = [rank_map[t] for t, _ in lock_events]
    assert len(create_calls) == 1
    assert 5 in ranks and 6 in ranks
    # Two phases concatenated; each contiguous phase must be non-decreasing with 5 before 6
    split_idx = ranks.index(6) + 1
    phase1_ranks = ranks[:split_idx]
    phase2_ranks = ranks[split_idx:]
    assert phase1_ranks == sorted(phase1_ranks)
    assert phase2_ranks == sorted(phase2_ranks)
    assert phase1_ranks.index(5) < phase1_ranks.index(6)
    assert phase2_ranks.index(5) < phase2_ranks.index(6)

    # Verify DB state from independent PG session
    ver = PgSession()
    try:
        r_db = ver.get(Refund, refund_id)
        p_db = ver.get(Payment, pid)
        o_db = ver.get(Order, oid)
        so_db = ver.get(SellerOrder, so_id)
        c_db = ver.get(PaymentCaptureConflict, cid)
        inv_db = ver.get(Inventory, sd["inv_id"])
        res_db = ver.get(InventoryReservation, sd["res_id"])

        assert r_db.refund_type == "orphaned_capture"
        assert r_db.is_orphaned_capture_refund is True
        assert r_db.provider_payment_id == gpid
        assert r_db.provider_refund_id == rfnd_id_gw
        assert r_db.status == "processed"
        assert r_db.seller_order_id is None
        assert r_db.return_id is None
        assert r_db.commissionable_refund_amount == Decimal("0.00")

        # 13 & Audit trail
        assert c_db.status == "refunded"
        assert c_db.recovery_refund_id == refund_id
        assert c_db.resolved_at is not None
        assert c_db.resolved_by_user_id == admin_id
        assert c_db.resolution_notes == "Admin Option B refund"

        # 3 & ledger/inventory/order isolation
        assert p_db.status == "failed"
        assert p_db.provider_payment_id == orig_pid
        assert o_db.payment_status == "unpaid"
        assert o_db.refund_status == "none"
        assert o_db.status == "pending"
        assert so_db.status == "pending"
        assert so_db.refund_status == "none"
        assert inv_db.reserved_quantity == 0
        assert res_db.status == "released"
        assert (
            ver.execute(
                select(SellerLedgerEntry).where(SellerLedgerEntry.business_id == biz_id)
            )
            .scalars()
            .all()
            == []
        )
        assert (
            ver.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == cid,
                    ReconciliationLog.outcome == "reconciled",
                )
            )
            .scalars()
            .all()
        )

        # 16. Duplicate processed webhook does not duplicate state or reopen conflict
        wh_out = process_refund_webhook(
            ver,
            event_type="refund.processed",
            payload={
                "payload": {
                    "refund": {
                        "entity": {
                            "id": rfnd_id_gw,
                            "payment_id": gpid,
                            "amount": 150000,
                            "currency": "INR",
                            "receipt": refund_number,
                            "status": "processed",
                        }
                    }
                }
            },
        )
        ver.commit()
        assert wh_out["status"] == "processed"
        assert ver.get(PaymentCaptureConflict, cid).status == "refunded"

        # 25. Orphaned refunds hidden from customer, seller, and ordinary admin histories
        adm_v = ver.get(User, admin_id)
        cust_hist = list_customer_order_refunds(ver, customer_id=cust_id, order_id=oid)
        sel_hist = list_seller_order_refunds(ver, business_id=biz_id, seller_order_id=so_id)
        adm_hist = list_admin_marketplace_refunds(ver, actor_user=adm_v, order_id=oid)
        assert cust_hist["total"] == 0
        assert sel_hist["total"] == 0
        assert adm_hist["total"] == 0
        with pytest.raises(ValueError, match="Only marketplace refunds"):
            get_admin_marketplace_refund_by_id(ver, refund_id=refund_id, actor_user=adm_v)
    finally:
        ver.close()

    # HTTP boundary verification on customer & seller history API endpoints
    def _override_pg():
        with PgSession() as s:
            yield s

    fastapi_app.dependency_overrides[get_db] = _override_pg
    try:
        with TestClient(fastapi_app) as pg_client:
            cust_tok = create_access_token(str(cust_uid))
            sel_tok = create_access_token(str(sel_uid))
            r_cust = pg_client.get(
                f"/marketplace/orders/{oid}/refunds",
                headers={"Authorization": f"Bearer {cust_tok}"},
            )
            r_sel = pg_client.get(
                f"/businesses/{biz_id}/seller-orders/{so_id}/refunds",
                headers={"Authorization": f"Bearer {sel_tok}"},
            )
            assert r_cust.status_code == 200
            assert r_cust.json()["items"] == []
            assert r_sel.status_code == 200
            assert r_sel.json()["items"] == []
    finally:
        fastapi_app.dependency_overrides.clear()


def assert_eq(a, b):
    assert a == b
    return True


# =====================================================================
# 2. ELIGIBILITY & BALANCE REJECTIONS + ORDINARY REFUND COMPATIBILITY
# =====================================================================


def test_orphaned_refund_eligibility_and_balance_rejections(
    db_session: Session, monkeypatch
):
    """Covers 4, 5, 6, 7, 8, 9, 17."""
    sd = _seed_orphaned_conflict_scenario(db_session)
    admin = sd["admin"]

    # 4. Not found / wrong payment or order association
    with pytest.raises(CaptureConflictNotFoundError):
        initiate_orphaned_capture_refund(
            db_session, conflict_id=uuid.uuid4(), actor_user=admin
        )
    with pytest.raises(RecoveryEligibilityError):
        initiate_orphaned_capture_refund(
            db_session,
            conflict_id=sd["conflict_id"],
            actor_user=admin,
            expected_payment_id=uuid.uuid4(),
        )
    with pytest.raises(RecoveryEligibilityError):
        initiate_orphaned_capture_refund(
            db_session,
            conflict_id=sd["conflict_id"],
            actor_user=admin,
            expected_order_id=uuid.uuid4(),
        )

    # 5 & 6. Recovered & refunded conflicts rejected
    sd_rec = _seed_orphaned_conflict_scenario(db_session, conflict_status="recovered")
    with pytest.raises(CaptureConflictAlreadyResolvedError):
        initiate_orphaned_capture_refund(
            db_session, conflict_id=sd_rec["conflict_id"], actor_user=sd_rec["admin"]
        )

    sd_rfd = _seed_orphaned_conflict_scenario(db_session, conflict_status="open")
    pre_ref = Refund(
        payment_id=sd_rfd["payment_id"],
        order_id=sd_rfd["order_id"],
        refund_number=f"REF-PRE-RFD-{sd_rfd['uid']}",
        provider="razorpay",
        provider_payment_id=sd_rfd["gateway_payment_id"],
        provider_refund_id=f"rfnd_pre_{sd_rfd['uid']}",
        amount=sd_rfd["amount"],
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processed",
    )
    db_session.add(pre_ref)
    db_session.flush()
    c_pre = db_session.get(PaymentCaptureConflict, sd_rfd["conflict_id"])
    c_pre.status = "refunded"
    c_pre.recovery_refund_id = pre_ref.id
    c_pre.resolved_at = datetime.now(timezone.utc)
    db_session.commit()
    with pytest.raises(CaptureConflictAlreadyResolvedError):
        initiate_orphaned_capture_refund(
            db_session, conflict_id=sd_rfd["conflict_id"], actor_user=sd_rfd["admin"]
        )

    # 7. Duplicate initiation when a pending or processing orphaned refund already exists
    db_session.add(
        Refund(
            payment_id=sd["payment_id"],
            order_id=sd["order_id"],
            refund_number=f"REF-DUP-{sd['uid']}",
            provider="razorpay",
            provider_payment_id=sd["gateway_payment_id"],
            amount=sd["amount"],
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
    )
    db_session.commit()
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda _: _gw_captured(
            gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"]
        ),
    )
    with pytest.raises(ValueError, match="already been initiated"):
        initiate_orphaned_capture_refund(
            db_session, conflict_id=sd["conflict_id"], actor_user=admin
        )

    # 8. Refund amount above remaining refundable balance rejected (partial gateway refund already done)
    sd_bal = _seed_orphaned_conflict_scenario(db_session)
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda _: _gw_captured(
            gpid=sd_bal["gateway_payment_id"],
            poid=sd_bal["provider_order_id"],
            amount=150000,
            amount_refunded=50000,  # Rs 500 already refunded -> Rs 1000 left
        ),
    )
    with pytest.raises(ValueError, match="exceeds"):
        initiate_orphaned_capture_refund(
            db_session,
            conflict_id=sd_bal["conflict_id"],
            actor_user=sd_bal["admin"],
            amount=Decimal("1200.00"),
        )
    with pytest.raises(ValueError, match="positive"):
        initiate_orphaned_capture_refund(
            db_session,
            conflict_id=sd_bal["conflict_id"],
            actor_user=sd_bal["admin"],
            amount=Decimal("0.00"),
        )

    # 9. Gateway payment ID belonging to another local Payment rejected
    sd_own = _seed_orphaned_conflict_scenario(db_session)
    _seed_orphaned_conflict_scenario(
        db_session,
        orig_provider_payment_id=sd_own["gateway_payment_id"],
        conflict_gateway_pid=f"pay_extra_{sd_own['uid']}",
    )
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda _: _gw_captured(
            gpid=sd_own["gateway_payment_id"], poid=sd_own["provider_order_id"]
        ),
    )
    with pytest.raises(DuplicateGatewayPaymentOwnershipError):
        initiate_orphaned_capture_refund(
            db_session, conflict_id=sd_own["conflict_id"], actor_user=sd_own["admin"]
        )

    # 17. Ordinary non-orphaned cancellation refund behavior remains unchanged
    sd_ord = _seed_orphaned_conflict_scenario(db_session)
    ord_pay = db_session.get(Payment, sd_ord["payment_id"])
    ord_o = db_session.get(Order, sd_ord["order_id"])
    ord_so = db_session.get(SellerOrder, sd_ord["so_id"])
    ord_pay.status = "captured"
    ord_pay.provider_payment_id = f"pay_ord_cap_{sd_ord['uid']}"
    ord_o.payment_status = "paid"
    ord_so.status = "cancelled"
    ord_o.status = "cancelled"
    db_session.commit()
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda *, payment_id, amount, refund_number, speed: {
            "id": f"rfnd_ord_{sd_ord['uid']}",
            "payment_id": ord_pay.provider_payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
        },
    )
    normal_ref = initiate_marketplace_seller_order_refund(
        db_session,
        seller_order_id=ord_so.id,
        actor_user=sd_ord["admin"],
        reason="Cancelled seller order",
    )
    assert normal_ref.is_orphaned_capture_refund is False
    assert normal_ref.status == "processed"
    assert db_session.get(SellerOrder, ord_so.id).refund_status == "refunded"
    assert db_session.get(Order, ord_o.id).refund_status == "refunded"
    assert (
        list_customer_order_refunds(
            db_session, customer_id=sd_ord["customer_id"], order_id=ord_o.id
        )["total"]
        == 1
    )


# =====================================================================
# 3. SUBMISSION FAILURES, TIMEOUTS, RETRIES & WEBHOOK STATUS RULES
# =====================================================================


def test_orphaned_refund_submission_failures_timeout_retry_and_webhooks(
    db_session: Session, monkeypatch
):
    """Covers 11, 12, 14, 15 plus draft submit and retry after definitive failure."""
    # 11a. Definitive gateway 400 rejection -> Refund failed, Conflict stays open
    sd_bad = _seed_orphaned_conflict_scenario(db_session)
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda _: _gw_captured(
            gpid=sd_bad["gateway_payment_id"], poid=sd_bad["provider_order_id"]
        ),
    )

    def _bad_req(**_):
        raise razorpay.errors.BadRequestError("Refund disabled")

    monkeypatch.setattr(refund_service, "create_razorpay_refund", _bad_req)
    r_failed = initiate_orphaned_capture_refund(
        db_session, conflict_id=sd_bad["conflict_id"], actor_user=sd_bad["admin"]
    )
    assert r_failed.status == "failed"
    assert r_failed.provider_payment_id == sd_bad["gateway_payment_id"]
    c_bad = db_session.get(PaymentCaptureConflict, sd_bad["conflict_id"])
    assert c_bad.status == "open"
    assert c_bad.resolved_at is None
    assert c_bad.recovery_refund_id is None

    # Safe retry succeeds cleanly after definitive prior failure
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda *, payment_id, amount, refund_number, speed: {
            "id": f"rfnd_retry_{sd_bad['uid']}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "status": "pending",  # 15. Intermediate status -> Refund processing, Conflict open
        },
    )
    r_pending = initiate_orphaned_capture_refund(
        db_session, conflict_id=sd_bad["conflict_id"], actor_user=sd_bad["admin"]
    )
    assert r_pending.status == "processing"
    assert r_pending.provider_payment_id == sd_bad["gateway_payment_id"]
    c_bad = db_session.get(PaymentCaptureConflict, sd_bad["conflict_id"])
    assert c_bad.status == "open"
    assert c_bad.resolved_at is None
    assert c_bad.recovery_refund_id is None

    # 15b. Intermediate webhook refund.created keeps conflict open
    process_refund_webhook(
        db_session,
        event_type="refund.created",
        payload={
            "payload": {
                "refund": {
                    "entity": {
                        "id": r_pending.provider_refund_id,
                        "payment_id": sd_bad["gateway_payment_id"],
                        "amount": 150000,
                        "currency": "INR",
                        "status": "pending",
                    }
                }
            }
        },
    )
    db_session.commit()
    assert db_session.get(PaymentCaptureConflict, sd_bad["conflict_id"]).status == "open"

    # 14. Asynchronous refund.failed webhook -> Refund failed, Conflict remains open
    process_refund_webhook(
        db_session,
        event_type="refund.failed",
        payload={
            "payload": {
                "refund": {
                    "entity": {
                        "id": r_pending.provider_refund_id,
                        "payment_id": sd_bad["gateway_payment_id"],
                        "amount": 150000,
                        "currency": "INR",
                        "status": "failed",
                    }
                }
            }
        },
    )
    db_session.commit()
    assert db_session.get(Refund, r_pending.id).status == "failed"
    assert db_session.get(PaymentCaptureConflict, sd_bad["conflict_id"]).status == "open"
    assert db_session.get(PaymentCaptureConflict, sd_bad["conflict_id"]).recovery_refund_id is None

    # 12. Ambiguous timeout preserves 'processing', leaves Conflict 'open', blocks duplicate resubmit
    sd_to = _seed_orphaned_conflict_scenario(db_session)
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment",
        lambda _: _gw_captured(
            gpid=sd_to["gateway_payment_id"], poid=sd_to["provider_order_id"]
        ),
    )

    def _timeout_req(**_):
        raise requests.exceptions.ReadTimeout("Gateway timeout")

    monkeypatch.setattr(refund_service, "create_razorpay_refund", _timeout_req)
    r_to = initiate_orphaned_capture_refund(
        db_session, conflict_id=sd_to["conflict_id"], actor_user=sd_to["admin"]
    )
    assert r_to.status == "processing"
    assert r_to.provider_refund_id is None
    assert r_to.provider_payment_id == sd_to["gateway_payment_id"]
    c_to = db_session.get(PaymentCaptureConflict, sd_to["conflict_id"])
    assert c_to.status == "open"
    assert c_to.resolved_at is None
    assert c_to.recovery_refund_id is None

    with pytest.raises(ValueError, match="Only pending refunds"):
        submit_orphaned_capture_refund(
            db_session, refund_id=r_to.id, actor_user=sd_to["admin"]
        )

    # sync_orphaned_capture_refund recovers missing ID & transitions conflict -> 'refunded'
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_payment_refunds",
        lambda req_gpid: (
            assert_eq(req_gpid, sd_to["gateway_payment_id"]),
            [
                {
                    "id": f"rfnd_sync_{sd_to['uid']}",
                    "payment_id": sd_to["gateway_payment_id"],
                    "amount": 150000,
                    "currency": "INR",
                    "receipt": r_to.refund_number,
                    "status": "processed",
                }
            ],
        )[-1],
    )
    synced = sync_orphaned_capture_refund(
        db_session, refund_id=r_to.id, actor_user=sd_to["admin"]
    )
    assert synced.status == "processed"
    assert synced.provider_refund_id == f"rfnd_sync_{sd_to['uid']}"
    assert db_session.get(PaymentCaptureConflict, sd_to["conflict_id"]).status == "refunded"
    assert (
        db_session.get(PaymentCaptureConflict, sd_to["conflict_id"]).recovery_refund_id
        == synced.id
    )

    # Draft 'pending' orphaned refund submitted via submit_orphaned_capture_refund uses exact gpid
    sd_sub = _seed_orphaned_conflict_scenario(db_session)
    draft_orph = Refund(
        payment_id=sd_sub["payment_id"],
        order_id=sd_sub["order_id"],
        refund_number=f"REF-DRF-{sd_sub['uid']}",
        provider="razorpay",
        provider_payment_id=sd_sub["gateway_payment_id"],
        amount=sd_sub["amount"],
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="pending",
    )
    db_session.add(draft_orph)
    db_session.commit()
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda *, payment_id, amount, refund_number, speed: (
            assert_eq(payment_id, sd_sub["gateway_payment_id"]),
            {
                "id": f"rfnd_drf_{sd_sub['uid']}",
                "payment_id": payment_id,
                "amount": amount,
                "currency": "INR",
                "status": "processed",
            },
        )[-1],
    )
    sub_done = submit_orphaned_capture_refund(
        db_session, refund_id=draft_orph.id, actor_user=sd_sub["admin"]
    )
    assert sub_done.status == "processed"
    assert db_session.get(PaymentCaptureConflict, sd_sub["conflict_id"]).status == "refunded"


# =====================================================================
# 4. STALE CANDIDATE SELECTION & RECONCILIATION CONVERGENCE
# =====================================================================


def test_orphaned_refund_reconciliation_and_missing_id_recovery(
    db_session: Session, monkeypatch
):
    """Covers 18, 19, 20, 21, 22, 23."""
    # Payment has NULL provider_payment_id while orphaned Refund carries exact pay_cap_2
    sd = _seed_orphaned_conflict_scenario(
        db_session, orig_provider_payment_id=None
    )
    old_ts = datetime.now(timezone.utc) - timedelta(hours=2)
    r_stuck = Refund(
        payment_id=sd["payment_id"],
        order_id=sd["order_id"],
        refund_number=f"REF-STUCK-{sd['uid']}",
        provider="razorpay",
        provider_payment_id=sd["gateway_payment_id"],
        provider_refund_id=None,
        amount=sd["amount"],
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processing",
        updated_at=old_ts,
    )
    db_session.add(r_stuck)
    db_session.commit()

    # 18. Stale selector picks up processing orphaned refund even when Payment.provider_payment_id is None
    stale_ids = {r[0] for r in get_stale_refund_candidates(db_session, stale_minutes=30)}
    assert r_stuck.id in stale_ids

    # 23. Ensure create_razorpay_refund is NEVER called during reconciliation
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda **_: (_ for _ in ()).throw(AssertionError("Must never resubmit!")),
    )

    # 22. No matching receipt (even with matching amount) -> unchanged, stays processing & open
    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        lambda _: [
            {
                "id": "rfnd_wrong_receipt",
                "payment_id": sd["gateway_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": "REF-OTHER",
                "status": "processed",
            }
        ],
    )
    res_none = reconcile_refund(db_session, r_stuck.id)
    db_session.commit()
    assert res_none["result"] == "unchanged"
    assert db_session.get(Refund, r_stuck.id).status == "processing"
    assert db_session.get(PaymentCaptureConflict, sd["conflict_id"]).status == "open"

    # 21. Multiple gateway matches sharing receipt -> mismatch log, no arbitrary choice
    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        lambda _: [
            {
                "id": "rfnd_dup_1",
                "payment_id": sd["gateway_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": r_stuck.refund_number,
                "status": "processed",
            },
            {
                "id": "rfnd_dup_2",
                "payment_id": sd["gateway_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": r_stuck.refund_number,
                "status": "processed",
            },
        ],
    )
    res_multi = reconcile_refund(db_session, r_stuck.id)
    db_session.commit()
    assert res_multi["result"] == "mismatch"
    assert db_session.get(Refund, r_stuck.id).status == "processing"
    assert db_session.get(PaymentCaptureConflict, sd["conflict_id"]).status == "open"

    # 19 & 20. Exact payment + exact receipt single match -> recovered ID & conflict refunded
    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        lambda req_gpid: (
            assert_eq(req_gpid, sd["gateway_payment_id"]),
            [
                {
                    "id": f"rfnd_exact_{sd['uid']}",
                    "payment_id": sd["gateway_payment_id"],
                    "amount": 150000,
                    "currency": "INR",
                    "receipt": r_stuck.refund_number,
                    "status": "processed",
                }
            ],
        )[-1],
    )
    res_ok = reconcile_refund(db_session, r_stuck.id)
    db_session.commit()
    assert res_ok["result"] == "reconciled"
    assert res_ok["provider_refund_id"] == f"rfnd_exact_{sd['uid']}"
    c_done = db_session.get(PaymentCaptureConflict, sd["conflict_id"])
    assert c_done.status == "refunded"
    assert c_done.recovery_refund_id == r_stuck.id
    assert db_session.get(Payment, sd["payment_id"]).status == "failed"
    assert db_session.get(Order, sd["order_id"]).payment_status == "unpaid"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.business_id == sd["business_id"]
            )
        )
        .scalars()
        .all()
        == []
    )


# =====================================================================
# 5. POSTGRESQL CONCURRENCY, RACES & ATOMIC ROLLBACK
# =====================================================================


def test_pg_orphaned_refund_concurrency_races_and_atomic_rollback(
    pg_isolated_session_factory, monkeypatch
):
    """Covers 26, 27, 28, 31 on real PostgreSQL."""
    _, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        sd_conc = _seed_orphaned_conflict_scenario(setup_db)
        sd_race_wh = _seed_orphaned_conflict_scenario(setup_db)
        sd_race_opt = _seed_orphaned_conflict_scenario(setup_db)
        sd_rb = _seed_orphaned_conflict_scenario(setup_db)

        stuck_wh_ref = Refund(
            payment_id=sd_race_wh["payment_id"],
            order_id=sd_race_wh["order_id"],
            refund_number=f"REF-RACEWH-{sd_race_wh['uid']}",
            provider="razorpay",
            provider_payment_id=sd_race_wh["gateway_payment_id"],
            provider_refund_id=None,
            amount=sd_race_wh["amount"],
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
        setup_db.add(stuck_wh_ref)
        setup_db.commit()
        stuck_wh_id = stuck_wh_ref.id
        stuck_wh_num = stuck_wh_ref.refund_number
    finally:
        setup_db.close()

    # 26. Two concurrent initiate_orphaned_capture_refund calls create at most 1 Refund
    payments_map = {
        sd_conc["gateway_payment_id"]: _gw_captured(
            gpid=sd_conc["gateway_payment_id"], poid=sd_conc["provider_order_id"]
        ),
        sd_race_opt["gateway_payment_id"]: _gw_captured(
            gpid=sd_race_opt["gateway_payment_id"], poid=sd_race_opt["provider_order_id"]
        ),
    }
    monkeypatch.setattr(
        refund_service, "fetch_razorpay_payment", lambda gpid: payments_map[gpid]
    )
    monkeypatch.setattr(
        payment_service, "fetch_razorpay_payment", lambda gpid: payments_map[gpid]
    )

    submit_lock = threading.Lock()
    submitted_gpids: list[str] = []

    def _race_create(*, payment_id: str, amount: int, refund_number: str, speed: str):
        with submit_lock:
            submitted_gpids.append(payment_id)
        return {
            "id": f"rfnd_conc_{uuid.uuid4().hex[:8]}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
        }

    monkeypatch.setattr(refund_service, "create_razorpay_refund", _race_create)

    b26 = threading.Barrier(2, timeout=10)

    def _conc_init():
        s = PgSession()
        try:
            adm = s.get(User, sd_conc["admin_id"])
            b26.wait()
            try:
                ref = initiate_orphaned_capture_refund(
                    s, conflict_id=sd_conc["conflict_id"], actor_user=adm
                )
                return ("ok", ref.id)
            except ValueError as exc:
                return ("rejected", str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_conc_init)
        f2 = pool.submit(_conc_init)
        outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

    assert [o[0] for o in outcomes].count("ok") == 1
    assert [o[0] for o in outcomes].count("rejected") == 1
    assert submitted_gpids == [sd_conc["gateway_payment_id"]]

    # 27. Refund webhook racing with reconcile_refund on stuck orphaned refund
    rfnd_race_wh_id = f"rfnd_racewh_{sd_race_wh['uid']}"
    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        lambda _: [
            {
                "id": rfnd_race_wh_id,
                "payment_id": sd_race_wh["gateway_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": stuck_wh_num,
                "status": "processed",
            }
        ],
    )
    b27 = threading.Barrier(2, timeout=10)

    def _run_reconcile_race():
        s = PgSession()
        try:
            b27.wait()
            r = reconcile_refund(s, stuck_wh_id)
            s.commit()
            return r["result"]
        finally:
            s.close()

    def _run_webhook_race():
        s = PgSession()
        try:
            b27.wait()
            r = process_refund_webhook(
                s,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": rfnd_race_wh_id,
                                "payment_id": sd_race_wh["gateway_payment_id"],
                                "amount": 150000,
                                "currency": "INR",
                                "receipt": stuck_wh_num,
                                "status": "processed",
                            }
                        }
                    }
                },
            )
            s.commit()
            return r["status"]
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_r = pool.submit(_run_reconcile_race)
        f_w = pool.submit(_run_webhook_race)
        f_r.result(timeout=20)
        f_w.result(timeout=20)

    # 28. Option B refund initiation racing Option A order recovery
    b28 = threading.Barrier(2, timeout=10)

    def _race_opt_a():
        s = PgSession()
        try:
            adm = s.get(User, sd_race_opt["admin_id"])
            b28.wait()
            try:
                recover_payment_capture_conflict(
                    s, conflict_id=sd_race_opt["conflict_id"], actor_user=adm
                )
                return "recovered"
            except Exception as exc:
                return f"rejected:{type(exc).__name__}"
        finally:
            s.close()

    def _race_opt_b():
        s = PgSession()
        try:
            adm = s.get(User, sd_race_opt["admin_id"])
            b28.wait()
            try:
                initiate_orphaned_capture_refund(
                    s, conflict_id=sd_race_opt["conflict_id"], actor_user=adm
                )
                return "refunded"
            except Exception as exc:
                return f"rejected:{type(exc).__name__}"
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_race_opt_a)
        fb = pool.submit(_race_opt_b)
        ra = fa.result(timeout=20)
        rb = fb.result(timeout=20)

    assert (ra == "recovered") ^ (rb == "refunded"), f"Expected XOR, got ra={ra}, rb={rb}"

    # Verify strict consistency across all 3 scenarios + check 31 atomic rollback
    ver = PgSession()
    try:
        # Check 26
        refs_26 = ver.execute(
            select(Refund).where(Refund.payment_id == sd_conc["payment_id"])
        ).scalars().all()
        assert len(refs_26) == 1
        assert ver.get(PaymentCaptureConflict, sd_conc["conflict_id"]).status == "refunded"

        # Check 27
        r_wh_db = ver.get(Refund, stuck_wh_id)
        c_wh_db = ver.get(PaymentCaptureConflict, sd_race_wh["conflict_id"])
        assert r_wh_db.status == "processed"
        assert r_wh_db.provider_refund_id == rfnd_race_wh_id
        assert c_wh_db.status == "refunded"
        assert c_wh_db.recovery_refund_id == stuck_wh_id

        # Check 28
        c_opt_db = ver.get(PaymentCaptureConflict, sd_race_opt["conflict_id"])
        p_opt_db = ver.get(Payment, sd_race_opt["payment_id"])
        o_opt_db = ver.get(Order, sd_race_opt["order_id"])
        if ra == "recovered":
            assert c_opt_db.status == "recovered"
            assert c_opt_db.recovery_refund_id is None
            assert p_opt_db.status == "captured"
            assert o_opt_db.payment_status == "paid"
        else:
            assert c_opt_db.status == "refunded"
            assert c_opt_db.recovery_refund_id is not None
            assert p_opt_db.status == "failed"
            assert o_opt_db.payment_status == "unpaid"
    finally:
        ver.close()

    # 31. Forced failure inside finalize_processed_refund rolls back Refund & Conflict atomically
    s_rb_seed = PgSession()
    try:
        r_rb = Refund(
            payment_id=sd_rb["payment_id"],
            order_id=sd_rb["order_id"],
            refund_number=f"REF-RB-{sd_rb['uid']}",
            provider="razorpay",
            provider_payment_id=sd_rb["gateway_payment_id"],
            provider_refund_id=f"rfnd_rb_{sd_rb['uid']}",
            amount=sd_rb["amount"],
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
        s_rb_seed.add(r_rb)
        s_rb_seed.commit()
        r_rb_id = r_rb.id
        r_rb_gw_id = r_rb.provider_refund_id
    finally:
        s_rb_seed.close()

    orig_log = refund_service.create_reconciliation_log
    monkeypatch.setattr(
        refund_service,
        "fetch_razorpay_refund",
        lambda _: {
            "id": r_rb_gw_id,
            "payment_id": sd_rb["gateway_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "status": "processed",
        },
    )
    monkeypatch.setattr(
        refund_service,
        "create_reconciliation_log",
        lambda **_: (_ for _ in ()).throw(RuntimeError("Simulated audit DB failure")),
    )

    s_rb_run = PgSession()
    try:
        adm_rb = s_rb_run.get(User, sd_rb["admin_id"])
        with pytest.raises(RuntimeError, match="Simulated audit DB failure"):
            sync_orphaned_capture_refund(
                s_rb_run, refund_id=r_rb_id, actor_user=adm_rb
            )
    finally:
        s_rb_run.close()
        monkeypatch.setattr(refund_service, "create_reconciliation_log", orig_log)

    ver_rb = PgSession()
    try:
        r_after = ver_rb.get(Refund, r_rb_id)
        c_after = ver_rb.get(PaymentCaptureConflict, sd_rb["conflict_id"])
        assert r_after.status == "processing"
        assert c_after.status == "open"
        assert c_after.resolved_at is None
        assert c_after.recovery_refund_id is None
    finally:
        ver_rb.close()


# =====================================================================
# 6. EXACT GATEWAY REFUND MATCHING MATRIX (4D-4d AUDIT)
# =====================================================================


def test_pg_orphaned_refund_exact_gateway_matching_matrix(
    pg_isolated_session_factory, monkeypatch
):
    """
    PostgreSQL verification of exact gateway attribution across missing-ID
    reconciliation, synchronous sync, and webhook processing:
      - missing match
      - same amount, different payment ID
      - same payment ID, different receipt
      - same receipt, different amount
      - same receipt, different currency
      - multiple gateway refund matches
      - exact valid match
      - set provider_refund_id strict mismatch checks
    """
    _, PgSession = pg_isolated_session_factory
    s_seed = PgSession()
    try:
        sd = _seed_orphaned_conflict_scenario(s_seed, orig_provider_payment_id="DEFAULT")
        r_miss = Refund(
            payment_id=sd["payment_id"],
            order_id=sd["order_id"],
            refund_number=f"REF-MTX-{sd['uid']}",
            provider="razorpay",
            provider_payment_id=sd["gateway_payment_id"],
            provider_refund_id=None,
            amount=Decimal("1500.00"),
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
        sd_set = _seed_orphaned_conflict_scenario(s_seed, orig_provider_payment_id="DEFAULT")
        r_set = Refund(
            payment_id=sd_set["payment_id"],
            order_id=sd_set["order_id"],
            refund_number=f"REF-SET-{sd_set['uid']}",
            provider="razorpay",
            provider_payment_id=sd_set["gateway_payment_id"],
            provider_refund_id=f"rfnd_set_{sd_set['uid']}",
            amount=Decimal("1500.00"),
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
        s_seed.add_all([r_miss, r_set])
        s_seed.commit()
        r_miss_id = r_miss.id
        r_miss_num = r_miss.refund_number
        r_set_id = r_set.id
        r_set_num = r_set.refund_number
        r_set_gw = r_set.provider_refund_id
    finally:
        s_seed.close()

    # Ensure ambiguous/stuck refunds are NEVER resubmitted via create_razorpay_refund
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda **_: (_ for _ in ()).throw(AssertionError("Must never resubmit!")),
    )

    def _assert_still_processing(ref_uuid, conflict_uuid):
        s_chk = PgSession()
        try:
            ref_db = s_chk.get(Refund, ref_uuid)
            conf_db = s_chk.get(PaymentCaptureConflict, conflict_uuid)
            assert ref_db.status == "processing"
            assert conf_db.status == "open"
            assert conf_db.recovery_refund_id is None
            assert conf_db.resolved_at is None
        finally:
            s_chk.close()

    # 1. Missing match -> preserves processing & open
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: [])
    s1 = PgSession()
    try:
        assert reconcile_refund(s1, r_miss_id)["result"] == "unchanged"
        s1.commit()
        adm1 = s1.get(User, sd["admin_id"])
        assert sync_orphaned_capture_refund(s1, refund_id=r_miss_id, actor_user=adm1).status == "processing"
    finally:
        s1.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # 2. Same amount, different payment ID (including Payment.provider_payment_id!)
    wrong_pid_items = [
        {
            "id": f"rfnd_wp_{sd['uid']}",
            "payment_id": sd["orig_provider_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "receipt": r_miss_num,
            "status": "processed",
        }
    ]
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: wrong_pid_items)
    s2 = PgSession()
    try:
        assert reconcile_refund(s2, r_miss_id)["result"] == "unchanged"
        s2.commit()
        adm2 = s2.get(User, sd["admin_id"])
        assert sync_orphaned_capture_refund(s2, refund_id=r_miss_id, actor_user=adm2).status == "processing"
        with pytest.raises(ValueError, match="Refund payment ID mismatch"):
            process_refund_webhook(
                s2,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": f"rfnd_wh_wp_{sd['uid']}",
                                "payment_id": sd["orig_provider_payment_id"],
                                "amount": 150000,
                                "currency": "INR",
                                "receipt": r_miss_num,
                                "status": "processed",
                            }
                        }
                    }
                },
            )
        s2.rollback()
    finally:
        s2.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # 3. Same payment ID, different receipt
    wrong_rec_items = [
        {
            "id": f"rfnd_wr_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "receipt": "REF-WRONG-RECEIPT",
            "status": "processed",
        }
    ]
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: wrong_rec_items)
    s3 = PgSession()
    try:
        assert reconcile_refund(s3, r_miss_id)["result"] == "unchanged"
        s3.commit()
        adm3 = s3.get(User, sd["admin_id"])
        assert sync_orphaned_capture_refund(s3, refund_id=r_miss_id, actor_user=adm3).status == "processing"
        with pytest.raises(ValueError, match="Refund record not found"):
            process_refund_webhook(
                s3,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": f"rfnd_wh_wr_{sd['uid']}",
                                "payment_id": sd["gateway_payment_id"],
                                "amount": 150000,
                                "currency": "INR",
                                "receipt": "REF-WRONG-RECEIPT",
                                "status": "processed",
                            }
                        }
                    }
                },
            )
        s3.rollback()
    finally:
        s3.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # 4. Same receipt & payment ID, different amount
    wrong_amt_items = [
        {
            "id": f"rfnd_wa_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 120000,
            "currency": "INR",
            "receipt": r_miss_num,
            "status": "processed",
        }
    ]
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: wrong_amt_items)
    s4 = PgSession()
    try:
        with pytest.raises(ValueError, match="Refund amount mismatch"):
            reconcile_refund(s4, r_miss_id)
        s4.rollback()
        adm4 = s4.get(User, sd["admin_id"])
        with pytest.raises(ValueError, match="Refund amount mismatch"):
            sync_orphaned_capture_refund(s4, refund_id=r_miss_id, actor_user=adm4)
        with pytest.raises(ValueError, match="Refund amount mismatch"):
            process_refund_webhook(
                s4,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": f"rfnd_wh_wa_{sd['uid']}",
                                "payment_id": sd["gateway_payment_id"],
                                "amount": 120000,
                                "currency": "INR",
                                "receipt": r_miss_num,
                                "status": "processed",
                            }
                        }
                    }
                },
            )
        s4.rollback()
    finally:
        s4.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # 5. Same receipt & payment ID & amount, different currency
    wrong_cur_items = [
        {
            "id": f"rfnd_wc_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 150000,
            "currency": "USD",
            "receipt": r_miss_num,
            "status": "processed",
        }
    ]
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: wrong_cur_items)
    s5 = PgSession()
    try:
        with pytest.raises(ValueError, match="Refund currency mismatch"):
            reconcile_refund(s5, r_miss_id)
        s5.rollback()
        adm5 = s5.get(User, sd["admin_id"])
        with pytest.raises(ValueError, match="Refund currency mismatch"):
            sync_orphaned_capture_refund(s5, refund_id=r_miss_id, actor_user=adm5)
        with pytest.raises(ValueError, match="Refund currency mismatch"):
            process_refund_webhook(
                s5,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": f"rfnd_wh_wc_{sd['uid']}",
                                "payment_id": sd["gateway_payment_id"],
                                "amount": 150000,
                                "currency": "USD",
                                "receipt": r_miss_num,
                                "status": "processed",
                            }
                        }
                    }
                },
            )
        s5.rollback()
    finally:
        s5.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # 6. Multiple gateway refund matches -> reconciliation mismatch & sync rejects
    multi_items = [
        {
            "id": f"rfnd_dupA_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "receipt": r_miss_num,
            "status": "processed",
        },
        {
            "id": f"rfnd_dupB_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "receipt": r_miss_num,
            "status": "processed",
        },
    ]
    for fn_mod in (refund_reconciliation_service, refund_service):
        monkeypatch.setattr(fn_mod, "fetch_razorpay_payment_refunds", lambda _: multi_items)
    s6 = PgSession()
    try:
        m_res = reconcile_refund(s6, r_miss_id)
        s6.commit()
        assert m_res["result"] == "mismatch"
        assert m_res["reconciliation_required"] is True
        adm6 = s6.get(User, sd["admin_id"])
        with pytest.raises(ValueError, match="Multiple gateway refunds matched receipt"):
            sync_orphaned_capture_refund(s6, refund_id=r_miss_id, actor_user=adm6)
    finally:
        s6.close()
    _assert_still_processing(r_miss_id, sd["conflict_id"])

    # Verify ReconciliationLog captured mismatch
    s6_log = PgSession()
    try:
        mlog = s6_log.execute(
            select(ReconciliationLog).where(
                ReconciliationLog.entity_type == "refund",
                ReconciliationLog.entity_id == r_miss_id,
                ReconciliationLog.outcome == "mismatch",
            )
        ).scalars().all()
        assert len(mlog) >= 1
    finally:
        s6_log.close()

    # 7. Exact valid match -> resolves refund & conflict cleanly
    exact_items = [
        {
            "id": f"rfnd_ok_{sd['uid']}",
            "payment_id": sd["gateway_payment_id"],
            "amount": 150000,
            "currency": "INR",
            "receipt": r_miss_num,
            "status": "processed",
        }
    ]
    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        lambda gpid: (assert_eq(gpid, sd["gateway_payment_id"]), exact_items)[-1],
    )
    s7 = PgSession()
    try:
        ok_res = reconcile_refund(s7, r_miss_id)
        s7.commit()
        assert ok_res["result"] == "reconciled"
        assert ok_res["provider_refund_id"] == f"rfnd_ok_{sd['uid']}"
    finally:
        s7.close()

    s7_ver = PgSession()
    try:
        r_done = s7_ver.get(Refund, r_miss_id)
        c_done = s7_ver.get(PaymentCaptureConflict, sd["conflict_id"])
        assert r_done.status == "processed"
        assert r_done.provider_refund_id == f"rfnd_ok_{sd['uid']}"
        assert c_done.status == "refunded"
        assert c_done.recovery_refund_id == r_miss_id
        assert c_done.resolved_at is not None
    finally:
        s7_ver.close()

    # 8. With provider_refund_id ALREADY set, reconcile / sync / webhook still reject
    #    payment_id mismatch, receipt mismatch, amount mismatch, and currency mismatch
    bad_set_payloads = [
        (
            {
                "id": r_set_gw,
                "payment_id": sd_set["orig_provider_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": r_set_num,
                "status": "processed",
            },
            "Gateway payment does not match internal payment",
            "Refund payment ID mismatch",
        ),
        (
            {
                "id": r_set_gw,
                "payment_id": sd_set["gateway_payment_id"],
                "amount": 150000,
                "currency": "INR",
                "receipt": "REF-TAMPERED",
                "status": "processed",
            },
            "Gateway refund receipt mismatch",
            "Gateway refund receipt mismatch",
        ),
        (
            {
                "id": r_set_gw,
                "payment_id": sd_set["gateway_payment_id"],
                "amount": 149900,
                "currency": "INR",
                "receipt": r_set_num,
                "status": "processed",
            },
            "Refund amount mismatch",
            "Refund amount mismatch",
        ),
        (
            {
                "id": r_set_gw,
                "payment_id": sd_set["gateway_payment_id"],
                "amount": 150000,
                "currency": "USD",
                "receipt": r_set_num,
                "status": "processed",
            },
            "Refund currency mismatch",
            "Refund currency mismatch",
        ),
    ]
    s8 = PgSession()
    try:
        adm8 = s8.get(User, sd_set["admin_id"])
        for gw_payload, sync_err, wh_err in bad_set_payloads:
            for fn_mod in (refund_reconciliation_service, refund_service):
                monkeypatch.setattr(
                    fn_mod, "fetch_razorpay_refund", lambda _, p=gw_payload: dict(p)
                )
            with pytest.raises(ValueError, match=sync_err):
                reconcile_refund(s8, r_set_id)
            s8.rollback()
            with pytest.raises(ValueError, match=sync_err):
                sync_orphaned_capture_refund(s8, refund_id=r_set_id, actor_user=adm8)
            with pytest.raises(ValueError, match=wh_err):
                process_refund_webhook(
                    s8,
                    event_type="refund.processed",
                    payload={"payload": {"refund": {"entity": dict(gw_payload)}}},
                )
            s8.rollback()
    finally:
        s8.close()
    _assert_still_processing(r_set_id, sd_set["conflict_id"])


# =====================================================================
# 7. OPTION A VS OPTION B MUTUAL EXCLUSION & LOCK HIERARCHY (PG)
# =====================================================================


def test_pg_option_a_vs_option_b_mutual_exclusion_cases_a_through_e(
    pg_isolated_session_factory, monkeypatch
):
    """
    Deterministic PostgreSQL concurrency & lock-order verification covering:
      - Case A: Option A recovery wins -> concurrent Option B refund rejected
      - Case B: Option B TX1 commits processing -> concurrent Option A rejected safely
      - Case C: Option B completes 'refunded' -> concurrent/late Option A rejected
      - Case D: Option B definitively failed -> Option A safe recovery succeeds
                (but still blocked if another processing orphaned refund remains)
      - Case E: Concurrent duplicate Option A recoveries produce at most 1 recovery
      - Canonical lock order verified across all operations
    """
    pg_engine, PgSession = pg_isolated_session_factory
    setup = PgSession()
    try:
        sd_a = _seed_orphaned_conflict_scenario(setup)
        sd_b = _seed_orphaned_conflict_scenario(setup)
        sd_d = _seed_orphaned_conflict_scenario(setup)
        sd_d_wh = _seed_orphaned_conflict_scenario(setup)
        sd_e = _seed_orphaned_conflict_scenario(setup)
    finally:
        setup.close()

    gw_lookup = {
        sd["gateway_payment_id"]: _gw_captured(
            gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"]
        )
        for sd in (sd_a, sd_b, sd_d, sd_d_wh, sd_e)
    }

    rank_map = {
        "orders": 1,
        "seller_orders": 2,
        "returns": 3,
        "payments": 4,
        "payment_capture_conflicts": 5,
        "refunds": 6,
        "inventories": 7,
        "inventory_reservations": 8,
    }
    lock_events: dict[int, list[tuple[int, str, str]]] = {}
    lock_guard = threading.Lock()

    @event.listens_for(pg_engine, "before_cursor_execute")
    def _track_all_locks(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" not in statement.upper():
            return
        m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
        if m and m.group(1).lower() in rank_map:
            tbl = m.group(1).lower()
            tid = threading.get_ident()
            with lock_guard:
                lock_events.setdefault(tid, []).append((rank_map[tbl], tbl, statement))

    try:
        # ------------------------------------------------------------------
        # CASE A: Recovery wins Phase 3 -> Refund initiation rejects resolved
        # ------------------------------------------------------------------
        a_opt_b_ready = threading.Event()
        a_opt_a_done = threading.Event()

        def _fetch_case_a_refund(gpid: str):
            a_opt_b_ready.set()
            assert a_opt_a_done.wait(timeout=10)
            return gw_lookup[gpid]

        monkeypatch.setattr(payment_service, "fetch_razorpay_payment", lambda gpid: gw_lookup[gpid])
        monkeypatch.setattr(refund_service, "fetch_razorpay_payment", _fetch_case_a_refund)
        monkeypatch.setattr(
            refund_service,
            "create_razorpay_refund",
            lambda **_: (_ for _ in ()).throw(AssertionError("Case A must never refund!")),
        )

        def _run_a_recovery():
            assert a_opt_b_ready.wait(timeout=10)
            s = PgSession()
            try:
                adm = s.get(User, sd_a["admin_id"])
                res = recover_payment_capture_conflict(
                    s, conflict_id=sd_a["conflict_id"], actor_user=adm
                )
                return ("ok", res["result"])
            finally:
                a_opt_a_done.set()
                s.close()

        def _run_a_refund():
            s = PgSession()
            try:
                adm = s.get(User, sd_a["admin_id"])
                initiate_orphaned_capture_refund(
                    s, conflict_id=sd_a["conflict_id"], actor_user=adm
                )
                return ("unexpected_ok", None)
            except CaptureConflictAlreadyResolvedError as exc:
                return ("rejected", str(exc))
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_run_a_recovery)
            fb = pool.submit(_run_a_refund)
            assert fa.result(timeout=20) == ("ok", "recovered")
            b_status, b_msg = fb.result(timeout=20)
            assert b_status == "rejected" and "recovered" in b_msg

        s_ver_a = PgSession()
        try:
            assert s_ver_a.get(PaymentCaptureConflict, sd_a["conflict_id"]).status == "recovered"
            assert s_ver_a.get(Payment, sd_a["payment_id"]).status == "captured"
            assert s_ver_a.get(Order, sd_a["order_id"]).payment_status == "paid"
            assert (
                s_ver_a.execute(
                    select(Refund).where(Refund.payment_id == sd_a["payment_id"])
                )
                .scalars()
                .all()
                == []
            )
            assert (
                s_ver_a.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.payment_id == sd_a["payment_id"]
                    )
                )
                .scalars()
                .all()
            )
        finally:
            s_ver_a.close()

        # Verify Recovery acquired Order -> SellerOrder -> Payment -> Conflict -> Refund -> Inventory -> Reservation
        with lock_guard:
            thread_rank_lists = [[r for r, _, _ in evs] for evs in lock_events.values() if evs]
        assert thread_rank_lists
        for ranks in thread_rank_lists:
            assert ranks == sorted(ranks), f"Non-canonical lock order detected: {ranks}"
        assert any(
            [1, 2, 4, 5, 6, 7, 8] == r_list
            or (5 in r_list and 6 in r_list and 7 in r_list and 8 in r_list and r_list == sorted(r_list))
            for r_list in thread_rank_lists
        )
        lock_events.clear()

        # ------------------------------------------------------------------
        # CASE B & C: Refund TX1 commits 'processing' -> concurrent Recovery rejects,
        #             then Refund settles -> 'refunded' -> late Recovery rejects
        # ------------------------------------------------------------------
        b_refund_committed_tx1 = threading.Event()
        b_allow_gateway_finish = threading.Event()

        monkeypatch.setattr(refund_service, "fetch_razorpay_payment", lambda gpid: gw_lookup[gpid])
        monkeypatch.setattr(payment_service, "fetch_razorpay_payment", lambda gpid: gw_lookup[gpid])

        def _slow_case_b_refund(*, payment_id: str, amount: int, refund_number: str, speed: str):
            b_refund_committed_tx1.set()
            assert b_allow_gateway_finish.wait(timeout=10)
            return {
                "id": f"rfnd_case_bc_{sd_b['uid']}",
                "payment_id": payment_id,
                "amount": amount,
                "currency": "INR",
                "receipt": refund_number,
                "status": "processed",
            }

        monkeypatch.setattr(refund_service, "create_razorpay_refund", _slow_case_b_refund)

        def _run_b_refund():
            s = PgSession()
            try:
                adm = s.get(User, sd_b["admin_id"])
                ref = initiate_orphaned_capture_refund(
                    s, conflict_id=sd_b["conflict_id"], actor_user=adm
                )
                return ref.id
            finally:
                s.close()

        def _run_b_recovery():
            # Wait until Option B TX1 has committed the 'processing' Refund
            assert b_refund_committed_tx1.wait(timeout=10)
            s = PgSession()
            try:
                adm = s.get(User, sd_b["admin_id"])
                with pytest.raises(payment_service.InvalidRecoveryOrderStateError):
                    recover_payment_capture_conflict(
                        s, conflict_id=sd_b["conflict_id"], actor_user=adm
                    )
            finally:
                b_allow_gateway_finish.set()
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fb_ref = pool.submit(_run_b_refund)
            fb_rec = pool.submit(_run_b_recovery)
            fb_rec.result(timeout=20)
            ref_bc_id = fb_ref.result(timeout=20)

        # Case C: now Refund is processed and Conflict is 'refunded' -> Recovery rejects cleanly
        s_case_c = PgSession()
        try:
            adm_c = s_case_c.get(User, sd_b["admin_id"])
            with pytest.raises(CaptureConflictAlreadyResolvedError):
                recover_payment_capture_conflict(
                    s_case_c, conflict_id=sd_b["conflict_id"], actor_user=adm_c
                )
            assert s_case_c.get(Refund, ref_bc_id).status == "processed"
            c_bc = s_case_c.get(PaymentCaptureConflict, sd_b["conflict_id"])
            assert c_bc.status == "refunded"
            assert c_bc.recovery_refund_id == ref_bc_id
            assert s_case_c.get(Payment, sd_b["payment_id"]).status == "failed"
            assert s_case_c.get(Order, sd_b["order_id"]).payment_status == "unpaid"
            assert s_case_c.get(Inventory, sd_b["inv_id"]).reserved_quantity == 0
            assert s_case_c.get(InventoryReservation, sd_b["res_id"]).status == "released"
            assert (
                s_case_c.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.payment_id == sd_b["payment_id"]
                    )
                )
                .scalars()
                .all()
                == []
            )
        finally:
            s_case_c.close()

        # ------------------------------------------------------------------
        # CASE D: Failed orphaned refund -> Conflict stays open -> Safe Recovery
        # ------------------------------------------------------------------
        # D1: Synchronous BadRequestError leaves Refund failed & Conflict open -> Recovery succeeds
        monkeypatch.setattr(
            refund_service,
            "create_razorpay_refund",
            lambda **_: (_ for _ in ()).throw(
                razorpay.errors.BadRequestError("Gateway declined")
            ),
        )
        sd_d_s = PgSession()
        try:
            adm_d = sd_d_s.get(User, sd_d["admin_id"])
            r_d_fail = initiate_orphaned_capture_refund(
                sd_d_s, conflict_id=sd_d["conflict_id"], actor_user=adm_d
            )
            r_d_fail_id = r_d_fail.id
            assert r_d_fail.status == "failed"
            assert sd_d_s.get(PaymentCaptureConflict, sd_d["conflict_id"]).status == "open"
            assert (
                sd_d_s.get(PaymentCaptureConflict, sd_d["conflict_id"]).recovery_refund_id
                is None
            )

            rec_d = recover_payment_capture_conflict(
                sd_d_s, conflict_id=sd_d["conflict_id"], actor_user=adm_d
            )
            assert rec_d["result"] == "recovered"
        finally:
            sd_d_s.close()

        ver_d = PgSession()
        try:
            assert ver_d.get(Refund, r_d_fail_id).status == "failed"
            assert ver_d.get(PaymentCaptureConflict, sd_d["conflict_id"]).status == "recovered"
            assert ver_d.get(PaymentCaptureConflict, sd_d["conflict_id"]).recovery_refund_id is None
            assert ver_d.get(Payment, sd_d["payment_id"]).status == "captured"
            assert ver_d.get(Order, sd_d["order_id"]).payment_status == "paid"
            assert ver_d.get(Inventory, sd_d["inv_id"]).reserved_quantity == 3
            assert ver_d.get(InventoryReservation, sd_d["res_id"]).status == "reserved"
            d_entries = (
                ver_d.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.payment_id == sd_d["payment_id"]
                    )
                )
                .scalars()
                .all()
            )
            assert len(d_entries) == 2
            assert {ent.entry_type for ent in d_entries} == {
                "gross_earning",
                "marketplace_commission",
            }
        finally:
            ver_d.close()

        # D2: Prior failed refund + active 'processing' retry still blocks Recovery until failed too
        sd_d_wh_s = PgSession()
        try:
            r_prev_fail = Refund(
                payment_id=sd_d_wh["payment_id"],
                order_id=sd_d_wh["order_id"],
                refund_number=f"REF-DFAIL-{sd_d_wh['uid']}",
                provider="razorpay",
                provider_payment_id=sd_d_wh["gateway_payment_id"],
                provider_refund_id=f"rfnd_df1_{sd_d_wh['uid']}",
                amount=Decimal("1500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="failed",
            )
            r_active_proc = Refund(
                payment_id=sd_d_wh["payment_id"],
                order_id=sd_d_wh["order_id"],
                refund_number=f"REF-DPROC-{sd_d_wh['uid']}",
                provider="razorpay",
                provider_payment_id=sd_d_wh["gateway_payment_id"],
                provider_refund_id=f"rfnd_dp2_{sd_d_wh['uid']}",
                amount=Decimal("1500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="processing",
            )
            sd_d_wh_s.add_all([r_prev_fail, r_active_proc])
            sd_d_wh_s.commit()

            adm_d2 = sd_d_wh_s.get(User, sd_d_wh["admin_id"])
            with pytest.raises(payment_service.InvalidRecoveryOrderStateError):
                recover_payment_capture_conflict(
                    sd_d_wh_s, conflict_id=sd_d_wh["conflict_id"], actor_user=adm_d2
                )

            # Once refund.failed webhook settles active refund cleanly, recovery is safe
            process_refund_webhook(
                sd_d_wh_s,
                event_type="refund.failed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": r_active_proc.provider_refund_id,
                                "payment_id": sd_d_wh["gateway_payment_id"],
                                "amount": 150000,
                                "currency": "INR",
                                "receipt": r_active_proc.refund_number,
                                "status": "failed",
                            }
                        }
                    }
                },
            )
            sd_d_wh_s.commit()
            assert (
                recover_payment_capture_conflict(
                    sd_d_wh_s, conflict_id=sd_d_wh["conflict_id"], actor_user=adm_d2
                )["result"]
                == "recovered"
            )
        finally:
            sd_d_wh_s.close()

        # ------------------------------------------------------------------
        # CASE E: Concurrent duplicate Option A recoveries -> exactly one recovery + idempotent replay
        # ------------------------------------------------------------------
        b_case_e = threading.Barrier(2, timeout=10)

        def _conc_recovery():
            s = PgSession()
            try:
                adm = s.get(User, sd_e["admin_id"])
                b_case_e.wait()
                return recover_payment_capture_conflict(
                    s, conflict_id=sd_e["conflict_id"], actor_user=adm
                )["result"]
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fe1 = pool.submit(_conc_recovery)
            fe2 = pool.submit(_conc_recovery)
            e_results = sorted([fe1.result(timeout=20), fe2.result(timeout=20)])

        assert e_results == ["already_recovered", "recovered"]

        ver_e = PgSession()
        try:
            assert ver_e.get(PaymentCaptureConflict, sd_e["conflict_id"]).status == "recovered"
            assert ver_e.get(Payment, sd_e["payment_id"]).status == "captured"
            assert ver_e.get(Order, sd_e["order_id"]).payment_status == "paid"
            assert ver_e.get(Inventory, sd_e["inv_id"]).reserved_quantity == 3
            e_entries = (
                ver_e.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.payment_id == sd_e["payment_id"]
                    )
                )
                .scalars()
                .all()
            )
            assert len(e_entries) == 2
            assert {ent.entry_type for ent in e_entries} == {
                "gross_earning",
                "marketplace_commission",
            }
        finally:
            ver_e.close()

        # Verify every transaction across Cases B..E acquired FOR UPDATE locks in canonical ascending order
        with lock_guard:
            remaining = dict(lock_events)
        assert remaining
        for tid, evs in remaining.items():
            # Split per-transaction whenever a new Order lock (rank 1) begins
            tx_chunks: list[list[int]] = []
            for rank, _, _ in evs:
                if rank == 1 or not tx_chunks:
                    tx_chunks.append([])
                tx_chunks[-1].append(rank)
            for chunk in tx_chunks:
                assert chunk[0] == 1, f"Transaction on thread {tid} did not lock Order first: {chunk}"
                assert chunk == sorted(chunk), f"Non-canonical lock order on thread {tid}: {chunk}"
    finally:
        event.remove(pg_engine, "before_cursor_execute", _track_all_locks)
