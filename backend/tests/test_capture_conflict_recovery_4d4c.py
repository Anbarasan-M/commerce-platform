from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
import threading
import uuid

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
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
from app.services import payment_service
from app.services.inventory_reservation_service import (
    create_reservation_for_order_item,
    expire_stale_reservations,
)
from app.services.marketplace_order_service import update_seller_order_status
from app.services.payment_service import (
    CaptureConflictAlreadyResolvedError,
    CaptureConflictNotFoundError,
    CompetingPaymentError,
    DuplicateGatewayPaymentOwnershipError,
    GatewayPaymentMismatchError,
    GatewayPaymentNotCapturedError,
    InsufficientRecoveryInventoryError,
    InvalidRecoveryOrderStateError,
    RecoveryEligibilityError,
    ReservationRecoveryError,
    initiate_marketplace_payment,
    record_payment_capture_conflict,
    recover_payment_capture_conflict,
)
from app.services.payment_webhook_service import enqueue_razorpay_webhook
from app.services.payment_webhook_worker import process_pending_webhook_events


def _seed_two_seller_conflict_scenario(
    db: Session,
    *,
    payment_status: str = "failed",
    order_payment_status: str = "unpaid",
    order_status: str = "pending",
    provider_payment_id: str | None = "DEFAULT",
    conflict_gateway_pid: str | None = "DEFAULT",
    reservation_status: str = "released",
    expires_at: datetime | None = None,
    seller_b_override_rate: Decimal = Decimal("0.0500"),
    seller_a_stock: int = 10,
    seller_b_stock: int = 10,
    seed_conflict: bool = True,
) -> dict:
    uid = uuid.uuid4().hex[:6]
    admin = User(
        first_name="Recovery",
        last_name="Admin",
        email=f"rec_adm_{uid}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db.add(admin)
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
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

    def _create_seller(name_suffix: str, price: Decimal, stock: int):
        u = User(
            first_name="Seller",
            last_name=name_suffix,
            email=f"seller_{name_suffix}_{uid}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(u)
        db.flush()
        db.add(UserRole(user_id=u.id, role="SELLER"))
        biz = Business(
            name=f"Biz {name_suffix} {uid}",
            slug=f"biz-{name_suffix}-{uid}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()
        store = Store(
            business_id=biz.id,
            name=f"Store {name_suffix}",
            slug=f"store-{name_suffix}-{uid}",
            status="active",
        )
        db.add(store)
        db.flush()
        prod = Product(
            business_id=biz.id,
            store_id=store.id,
            name=f"Product {name_suffix}",
            slug=f"prod-{name_suffix}-{uid}",
            status="active",
        )
        db.add(prod)
        db.flush()
        var = ProductVariant(
            product_id=prod.id,
            name="Standard",
            sku=f"SKU-{name_suffix}-{uid}".upper(),
            price=price,
            attributes={},
            status="active",
        )
        db.add(var)
        db.flush()
        inv = Inventory(
            variant_id=var.id,
            quantity_on_hand=stock,
            reserved_quantity=0,
        )
        db.add(inv)
        db.flush()
        return u, biz, store, prod, var, inv

    seller_a_u, biz_a, store_a, prod_a, var_a, inv_a = _create_seller(
        "a", Decimal("500.00"), seller_a_stock
    )
    seller_b_u, biz_b, store_b, prod_b, var_b, inv_b = _create_seller(
        "b", Decimal("1000.00"), seller_b_stock
    )
    db.add(
        CommissionRule(
            business_id=biz_b.id,
            rate=seller_b_override_rate,
            is_active=True,
            created_by_user_id=admin.id,
        )
    )
    db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(cart)
    db.flush()

    total_amount = Decimal("1500.00")
    order = Order(
        order_number=f"ORD-REC-{uid}".upper(),
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="Guest Recovery Buyer",
        customer_email=f"guest.rec.{uid}@example.com",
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
        status=order_status,
        payment_status=order_payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    res_exp = expires_at or (datetime.now(timezone.utc) + timedelta(minutes=30))
    sos = []
    ois = []
    ress = []
    for biz, store, prod, var, inv, price, suffix in (
        (biz_a, store_a, prod_a, var_a, inv_a, Decimal("500.00"), "A"),
        (biz_b, store_b, prod_b, var_b, inv_b, Decimal("1000.00"), "B"),
    ):
        so = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-REC-{suffix}-{uid}".upper(),
            business_id=biz.id,
            store_id=store.id,
            currency="INR",
            subtotal=price,
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=price,
            status=order_status,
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
            quantity=1,
            unit_price=price,
            line_total=price,
        )
        db.add(oi)
        db.flush()
        res = create_reservation_for_order_item(
            db,
            inventory=inv,
            order_item=oi,
            marketplace_order_id=order.id,
            seller_order_id=so.id,
            expires_at=res_exp,
        )
        db.flush()
        if reservation_status == "released":
            inv.reserved_quantity -= 1
            res.status = "released"
            res.released_at = datetime.now(timezone.utc)
        elif reservation_status == "expired":
            inv.reserved_quantity -= 1
            res.status = "expired"
            res.released_at = datetime.now(timezone.utc)
        elif reservation_status == "consumed":
            inv.reserved_quantity -= 1
            inv.quantity_on_hand -= 1
            res.consumed_quantity = 1
            res.status = "consumed"
            res.consumed_at = datetime.now(timezone.utc)
        elif reservation_status == "partially_consumed":
            # Make item qty 2 -> 1 consumed
            inv.reserved_quantity -= 1
            inv.quantity_on_hand -= 1
            oi.quantity = 2
            res.quantity = 2
            res.consumed_quantity = 1
            res.status = "partially_consumed"
        sos.append(so)
        ois.append(oi)
        ress.append(res)

    provider_order_id = f"order_rec_{uid}"
    orig_pid = (
        f"pay_orig_fail_{uid}"
        if provider_payment_id == "DEFAULT"
        else provider_payment_id
    )
    gw_pid = (
        f"pay_cap_sib_{uid}"
        if conflict_gateway_pid == "DEFAULT"
        else conflict_gateway_pid
    )
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-REC-{uid}".upper(),
        provider="razorpay",
        provider_order_id=provider_order_id,
        provider_payment_id=orig_pid,
        amount=total_amount,
        currency="INR",
        status=payment_status,
        failure_reason="Gateway timeout" if payment_status == "failed" else None,
        gateway_response={"error": "timeout"} if payment_status == "failed" else None,
    )
    db.add(payment)
    db.flush()

    conflict = None
    if seed_conflict and gw_pid is not None:
        conflict = PaymentCaptureConflict(
            payment_id=payment.id,
            order_id=order.id,
            provider="razorpay",
            provider_order_id=provider_order_id,
            gateway_payment_id=gw_pid,
            captured_amount=total_amount,
            currency="INR",
            detected_via="webhook",
            gateway_response={
                "id": gw_pid,
                "order_id": provider_order_id,
                "amount": 150000,
                "currency": "INR",
                "status": "captured",
                "fee": 3000,
            },
            status="open",
        )
        db.add(conflict)

    db.commit()
    return {
        "uid": uid,
        "admin": admin,
        "admin_id": admin.id,
        "seller_a_user": seller_a_u,
        "business_a_id": biz_a.id,
        "business_b_id": biz_b.id,
        "variant_a_id": var_a.id,
        "variant_b_id": var_b.id,
        "inv_a_id": inv_a.id,
        "inv_b_id": inv_b.id,
        "order_id": order.id,
        "order_number": order.order_number,
        "so_a_id": sos[0].id,
        "so_b_id": sos[1].id,
        "oi_a_id": ois[0].id,
        "oi_b_id": ois[1].id,
        "res_a_id": ress[0].id,
        "res_b_id": ress[1].id,
        "payment_id": payment.id,
        "provider_order_id": provider_order_id,
        "orig_provider_payment_id": orig_pid,
        "gateway_payment_id": gw_pid,
        "conflict_id": conflict.id if conflict else None,
        "amount": total_amount,
        "amount_paise": 150000,
    }


def _gw_payload(
    *,
    gpid: str,
    poid: str,
    amount: int = 150000,
    currency: str = "INR",
    status: str = "captured",
    captured: bool = True,
    amount_refunded: int = 0,
    refund_status: str | None = None,
    fee: int = 3000,
) -> dict:
    payload = {
        "id": gpid,
        "entity": "payment",
        "order_id": poid,
        "amount": amount,
        "currency": currency,
        "status": status,
        "method": "upi",
        "captured": captured,
        "amount_refunded": amount_refunded,
        "fee": fee,
        "key_secret": "TOP_SECRET_MUST_NOT_PERSIST",
        "authorization": "Bearer DO_NOT_STORE",
    }
    if refund_status is not None:
        payload["refund_status"] = refund_status
    return payload


# =====================================================================
# 1. SUCCESSFUL OPTION A RECOVERY, LOCK ORDER, GATEWAY BOUNDARY & AUTH
# =====================================================================


def test_pg_option_a_successful_multi_seller_recovery_sanitization_and_lock_order(
    pg_isolated_session_factory, monkeypatch
):
    pg_engine, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        seeded = _seed_two_seller_conflict_scenario(setup_db)
        cid = seeded["conflict_id"]
        pid = seeded["payment_id"]
        oid = seeded["order_id"]
        gpid = seeded["gateway_payment_id"]
        poid = seeded["provider_order_id"]
        admin_id = seeded["admin_id"]

        customer_user = User(
            first_name="Cust",
            last_name="Buyer",
            email=f"cust_noauth_{seeded['uid']}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        inactive_admin = User(
            first_name="Inactive",
            last_name="Admin",
            email=f"inact_adm_{seeded['uid']}@example.com",
            password_hash="h",
            is_active=False,
            is_verified=True,
        )
        setup_db.add_all([customer_user, inactive_admin])
        setup_db.flush()
        setup_db.add_all(
            [
                UserRole(user_id=customer_user.id, role="CUSTOMER"),
                UserRole(user_id=inactive_admin.id, role="MARKETPLACE_ADMIN"),
            ]
        )
        setup_db.commit()
        cust_uid = customer_user.id
        seller_uid = seeded["seller_a_user"].id
        inact_uid = inactive_admin.id
    finally:
        setup_db.close()

    # Authorization checks: only active MARKETPLACE_ADMIN allowed
    auth_db = PgSession()
    try:
        for actor in (
            None,
            auth_db.get(User, cust_uid),
            auth_db.get(User, seller_uid),
            auth_db.get(User, inact_uid),
        ):
            with pytest.raises(PermissionError):
                recover_payment_capture_conflict(
                    auth_db,
                    conflict_id=cid,
                    actor_user=actor,
                )
    finally:
        auth_db.close()

    rank_map = {
        "orders": 1,
        "seller_orders": 2,
        "payments": 3,
        "payment_capture_conflicts": 4,
        "inventories": 5,
        "inventory_reservations": 6,
    }
    lock_events: list[tuple[str, str]] = []
    gateway_phase_calls = {"count": 0}

    @event.listens_for(pg_engine, "before_cursor_execute")
    def _track_locks(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" not in statement.upper():
            return
        m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
        if m and m.group(1).lower() in rank_map:
            lock_events.append((m.group(1).lower(), statement))

    def _fake_fetch_payment(req_gpid: str):
        gateway_phase_calls["count"] += 1
        assert req_gpid == gpid
        # Verify ZERO DB locks are held during external Razorpay API call!
        assert lock_events == []
        probe = PgSession()
        try:
            active_locks = probe.execute(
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
                            'orders', 'seller_orders', 'payments',
                            'payment_capture_conflicts', 'inventories', 'inventory_reservations'
                          )
                          AND l.mode IN ('RowShareLock', 'RowExclusiveLock', 'ExclusiveLock')
                        )
                      )
                    """
                )
            ).all()
            assert active_locks == [], f"Locks held during gateway fetch: {active_locks}"
        finally:
            probe.close()
        return _gw_payload(gpid=gpid, poid=poid, amount=150000, fee=3000)

    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _fake_fetch_payment)

    s_rec = PgSession()
    try:
        admin = s_rec.get(User, admin_id)
        outcome = recover_payment_capture_conflict(
            s_rec,
            conflict_id=cid,
            actor_user=admin,
            resolution_notes="Admin verified capture on Razorpay dashboard",
            expected_payment_id=pid,
            expected_order_id=oid,
        )
    finally:
        s_rec.close()
        event.remove(pg_engine, "before_cursor_execute", _track_locks)

    # Assert external gateway fetch ran outside locks and Phase 3 lock order was canonical
    assert gateway_phase_calls["count"] == 1
    ranks = [rank_map[tbl] for tbl, _ in lock_events]
    assert ranks == [1, 2, 3, 4, 5, 6]
    inv_stmt = next(stmt for tbl, stmt in lock_events if tbl == "inventories")
    assert "inventories.variant_id ASC" in inv_stmt
    res_stmt = next(stmt for tbl, stmt in lock_events if tbl == "inventory_reservations")
    assert "inventory_reservations.id ASC" in res_stmt

    assert outcome["result"] == "recovered"
    assert outcome["already_recovered"] is False
    assert outcome["conflict_status"] == "recovered"
    assert outcome["payment_status"] == "captured"
    assert outcome["order_payment_status"] == "paid"
    assert outcome["order_status"] == "pending"
    assert outcome["gateway_payment_id"] == gpid
    assert outcome["reactivated_reservations"] == 2
    assert outcome["ledger_entries_posted"] == 6

    # Independent PG verification of all atomic side effects
    ver = PgSession()
    try:
        payment = ver.get(Payment, pid)
        order = ver.get(Order, oid)
        conflict = ver.get(PaymentCaptureConflict, cid)
        so_a = ver.get(SellerOrder, seeded["so_a_id"])
        so_b = ver.get(SellerOrder, seeded["so_b_id"])
        inv_a = ver.get(Inventory, seeded["inv_a_id"])
        inv_b = ver.get(Inventory, seeded["inv_b_id"])
        res_a = ver.get(InventoryReservation, seeded["res_a_id"])
        res_b = ver.get(InventoryReservation, seeded["res_b_id"])

        assert payment.status == "captured"
        assert payment.provider_payment_id == gpid
        assert payment.provider_order_id == poid
        assert payment.failure_reason is None
        assert "key_secret" not in payment.gateway_response
        assert "authorization" not in payment.gateway_response

        assert order.payment_status == "paid"
        assert order.status == "pending"
        assert so_a.status == "pending"
        assert so_b.status == "pending"

        # Inventory & reservations reactivated cleanly
        assert inv_a.reserved_quantity == 1
        assert inv_b.reserved_quantity == 1
        assert res_a.status == "reserved"
        assert res_a.released_at is None
        assert res_b.status == "reserved"
        assert res_b.released_at is None

        # Commissions (A: 10% of 500 = 50, B: 5% of 1000 = 50) and gateway fees (30.00 -> 10.00 + 20.00)
        assert so_a.commission_rate == Decimal("0.1000")
        assert so_a.commission_amount == Decimal("50.00")
        assert so_a.gateway_fee_amount == Decimal("10.00")
        assert so_a.net_seller_amount == Decimal("440.00")
        assert so_b.commission_rate == Decimal("0.0500")
        assert so_b.commission_amount == Decimal("50.00")
        assert so_b.gateway_fee_amount == Decimal("20.00")
        assert so_b.net_seller_amount == Decimal("930.00")

        entries = (
            ver.execute(
                select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == pid)
            )
            .scalars()
            .all()
        )
        assert len(entries) == 6
        assert conflict.status == "recovered"
        assert conflict.resolved_by_user_id == admin_id
        assert conflict.resolved_at is not None
        assert conflict.recovery_refund_id is None
        assert conflict.resolution_notes == "Admin verified capture on Razorpay dashboard"
        assert "key_secret" not in conflict.gateway_response

        rec_log = ver.execute(
            select(ReconciliationLog).where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == pid,
                ReconciliationLog.outcome == "reconciled",
            )
        ).scalar_one()
        assert rec_log.local_status_before == "failed"
        assert rec_log.local_status_after == "captured"

        # Seller A can now confirm their recovered pending SellerOrder cleanly!
        updated_so = update_seller_order_status(
            ver,
            business_id=seeded["business_a_id"],
            seller_order_id=seeded["so_a_id"],
            new_status="confirmed",
        )
        assert updated_so["status"] == "confirmed"

        # Duplicate sequential recovery replay returns idempotent no-op without duplicates
        first_resolved_at = conflict.resolved_at
        admin2 = ver.get(User, admin_id)
        gateway_phase_calls["count"] = 0
        replay = recover_payment_capture_conflict(
            ver,
            conflict_id=cid,
            actor_user=admin2,
            resolution_notes="Attempt overwrite",
        )
        assert replay["result"] == "already_recovered"
        assert replay["already_recovered"] is True
        assert replay["reactivated_reservations"] == 0
        assert replay["ledger_entries_posted"] == 0
        assert gateway_phase_calls["count"] == 0

        ver.expire_all()
        assert ver.get(PaymentCaptureConflict, cid).resolved_at == first_resolved_at
        assert (
            ver.get(PaymentCaptureConflict, cid).resolution_notes
            == "Admin verified capture on Razorpay dashboard"
        )
        assert ver.get(Inventory, seeded["inv_a_id"]).reserved_quantity == 1
        assert (
            len(
                ver.execute(
                    select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == pid)
                )
                .scalars()
                .all()
            )
            == 6
        )
    finally:
        ver.close()


# =====================================================================
# 2. REJECTION CASES: CONFLICT, ORDER, PAYMENT, GATEWAY, EXTERNAL ERROR
# =====================================================================


def test_recovery_rejection_conflict_order_payment_and_gateway_rules(
    db_session: Session, monkeypatch
):
    seeded_ref = _seed_two_seller_conflict_scenario(db_session)
    admin = seeded_ref["admin"]

    # 9/not-found
    with pytest.raises(CaptureConflictNotFoundError):
        recover_payment_capture_conflict(
            db_session, conflict_id=uuid.uuid4(), actor_user=admin
        )

    # Wrong payment / order association
    with pytest.raises(RecoveryEligibilityError):
        recover_payment_capture_conflict(
            db_session,
            conflict_id=seeded_ref["conflict_id"],
            actor_user=admin,
            expected_payment_id=uuid.uuid4(),
        )
    with pytest.raises(RecoveryEligibilityError):
        recover_payment_capture_conflict(
            db_session,
            conflict_id=seeded_ref["conflict_id"],
            actor_user=admin,
            expected_order_id=uuid.uuid4(),
        )

    # 10. Conflict already refunded -> CaptureConflictAlreadyResolvedError
    orph_refund = Refund(
        payment_id=seeded_ref["payment_id"],
        order_id=seeded_ref["order_id"],
        refund_number=f"REF-REC-REJ-{seeded_ref['uid']}",
        provider="razorpay",
        provider_payment_id=seeded_ref["gateway_payment_id"],
        amount=seeded_ref["amount"],
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processed",
    )
    db_session.add(orph_refund)
    db_session.flush()
    c_ref = db_session.get(PaymentCaptureConflict, seeded_ref["conflict_id"])
    c_ref.status = "refunded"
    c_ref.recovery_refund_id = orph_refund.id
    c_ref.resolved_at = datetime.now(timezone.utc)
    db_session.commit()
    with pytest.raises(CaptureConflictAlreadyResolvedError):
        recover_payment_capture_conflict(
            db_session, conflict_id=c_ref.id, actor_user=admin
        )

    # Helper to test gateway/state rejections cleanly with untouched-DB assertions
    def _assert_rejected(seed_kw, gw_payload_fn, exc_cls):
        sd = _seed_two_seller_conflict_scenario(db_session, **seed_kw)
        adm = sd["admin"]
        monkeypatch.setattr(payment_service, "fetch_razorpay_payment", gw_payload_fn(sd))
        with pytest.raises(exc_cls):
            recover_payment_capture_conflict(
                db_session, conflict_id=sd["conflict_id"], actor_user=adm
            )
        assert db_session.get(PaymentCaptureConflict, sd["conflict_id"]).status == "open"
        assert db_session.get(Order, sd["order_id"]).payment_status == seed_kw.get(
            "order_payment_status", "unpaid"
        )
        assert db_session.get(Payment, sd["payment_id"]).status == seed_kw.get(
            "payment_status", "failed"
        )
        assert (
            db_session.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id.in_([sd["so_a_id"], sd["so_b_id"]])
                )
            )
            .scalars()
            .all()
            == []
        )

    def _valid_gw(sd):
        return lambda _: _gw_payload(
            gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"]
        )

    # 11. Payment not failed (e.g., initiated)
    _assert_rejected({"payment_status": "initiated"}, _valid_gw, RecoveryEligibilityError)

    # 12. Order already paid
    _assert_rejected(
        {"order_payment_status": "paid"},
        _valid_gw,
        InvalidRecoveryOrderStateError,
    )

    # 12b. Parent Order already cancelled
    _assert_rejected(
        {"order_status": "cancelled"},
        _valid_gw,
        InvalidRecoveryOrderStateError,
    )

    # 13. SellerOrder no longer pending
    sd_so = _seed_two_seller_conflict_scenario(db_session)
    db_session.get(SellerOrder, sd_so["so_a_id"]).status = "confirmed"
    db_session.commit()
    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _valid_gw(sd_so))
    with pytest.raises(InvalidRecoveryOrderStateError):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_so["conflict_id"], actor_user=sd_so["admin"]
        )
    assert db_session.get(PaymentCaptureConflict, sd_so["conflict_id"]).status == "open"

    # 14. Another payment already captured
    sd_comp_cap = _seed_two_seller_conflict_scenario(db_session)
    db_session.add(
        Payment(
            order_id=sd_comp_cap["order_id"],
            payment_number=f"PAY-COMP-CAP-{sd_comp_cap['uid']}",
            provider="razorpay",
            provider_order_id=f"ord_comp_{sd_comp_cap['uid']}",
            provider_payment_id=f"pay_comp_cap_{sd_comp_cap['uid']}",
            amount=sd_comp_cap["amount"],
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()
    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _valid_gw(sd_comp_cap))
    with pytest.raises(CompetingPaymentError):
        recover_payment_capture_conflict(
            db_session,
            conflict_id=sd_comp_cap["conflict_id"],
            actor_user=sd_comp_cap["admin"],
        )

    # 15. Another competing active valid payment exists (pending / initiated / authorized)
    for comp_status in ("pending", "initiated", "authorized"):
        sd_comp = _seed_two_seller_conflict_scenario(db_session)
        db_session.add(
            Payment(
                order_id=sd_comp["order_id"],
                payment_number=f"PAY-COMP-{comp_status}-{sd_comp['uid']}",
                provider="razorpay",
                provider_order_id=f"ord_act_{sd_comp['uid']}",
                amount=sd_comp["amount"],
                currency="INR",
                status=comp_status,
            )
        )
        db_session.commit()
        monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _valid_gw(sd_comp))
        with pytest.raises(CompetingPaymentError):
            recover_payment_capture_conflict(
                db_session,
                conflict_id=sd_comp["conflict_id"],
                actor_user=sd_comp["admin"],
            )

    # 16. Gateway payment not captured (failed, authorized, captured=False)
    for gw_st, gw_cap in (("failed", False), ("authorized", False), ("captured", False)):
        _assert_rejected(
            {},
            lambda sd, s=gw_st, c=gw_cap: (
                lambda _: _gw_payload(
                    gpid=sd["gateway_payment_id"],
                    poid=sd["provider_order_id"],
                    status=s,
                    captured=c,
                )
            ),
            GatewayPaymentNotCapturedError,
        )

    # 17. Gateway order ID mismatch
    _assert_rejected(
        {},
        lambda sd: lambda _: _gw_payload(
            gpid=sd["gateway_payment_id"], poid="order_wrong_xyz"
        ),
        GatewayPaymentMismatchError,
    )

    # 18. Amount mismatch
    _assert_rejected(
        {},
        lambda sd: lambda _: _gw_payload(
            gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"], amount=149900
        ),
        GatewayPaymentMismatchError,
    )

    # 19. Currency mismatch
    _assert_rejected(
        {},
        lambda sd: lambda _: _gw_payload(
            gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"], currency="USD"
        ),
        GatewayPaymentMismatchError,
    )

    # 20. Gateway payment already refunded
    for r_kwargs in (
        {"status": "refunded", "amount_refunded": 150000, "refund_status": "full"},
        {"status": "captured", "amount_refunded": 50000, "refund_status": "partial"},
    ):
        _assert_rejected(
            {},
            lambda sd, kw=r_kwargs: lambda _: _gw_payload(
                gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"], **kw
            ),
            GatewayPaymentNotCapturedError,
        )

    # 21. Gateway payment ID belongs to another local Payment
    sd_other_pay = _seed_two_seller_conflict_scenario(db_session)
    shared_gpid = sd_other_pay["gateway_payment_id"]
    sd_owner = _seed_two_seller_conflict_scenario(
        db_session,
        payment_status="captured",
        order_payment_status="paid",
        provider_payment_id=shared_gpid,
        seed_conflict=False,
    )
    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _valid_gw(sd_other_pay))
    with pytest.raises(DuplicateGatewayPaymentOwnershipError):
        recover_payment_capture_conflict(
            db_session,
            conflict_id=sd_other_pay["conflict_id"],
            actor_user=sd_other_pay["admin"],
        )
    assert db_session.get(Payment, sd_other_pay["payment_id"]).status == "failed"

    # 27. External gateway failure leaves local financial & inventory state untouched
    sd_gw_err = _seed_two_seller_conflict_scenario(db_session)

    def _gw_down(_):
        raise RuntimeError("Razorpay 503 outage")

    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _gw_down)
    with pytest.raises(RuntimeError, match="Razorpay 503 outage"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_gw_err["conflict_id"], actor_user=sd_gw_err["admin"]
        )
    assert db_session.get(Payment, sd_gw_err["payment_id"]).status == "failed"
    assert db_session.get(Order, sd_gw_err["order_id"]).payment_status == "unpaid"
    assert db_session.get(Inventory, sd_gw_err["inv_a_id"]).reserved_quantity == 0
    assert db_session.get(InventoryReservation, sd_gw_err["res_a_id"]).status == "released"
    assert db_session.get(PaymentCaptureConflict, sd_gw_err["conflict_id"]).status == "open"


# =====================================================================
# 3. REJECTION CASES: RESERVATION & INVENTORY VALIDATION + ROLLBACK
# =====================================================================


def test_recovery_rejection_reservation_and_inventory_rules(
    db_session: Session, monkeypatch
):
    def _setup_gw(sd):
        monkeypatch.setattr(
            payment_service,
            "fetch_razorpay_payment",
            lambda _: _gw_payload(
                gpid=sd["gateway_payment_id"], poid=sd["provider_order_id"]
            ),
        )

    # 22a. Reservation explicitly marked expired
    sd_exp = _seed_two_seller_conflict_scenario(db_session, reservation_status="expired")
    _setup_gw(sd_exp)
    with pytest.raises(ReservationRecoveryError, match="expired"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_exp["conflict_id"], actor_user=sd_exp["admin"]
        )
    assert db_session.get(Payment, sd_exp["payment_id"]).status == "failed"
    assert db_session.get(Inventory, sd_exp["inv_a_id"]).reserved_quantity == 0
    assert db_session.get(InventoryReservation, sd_exp["res_a_id"]).status == "expired"

    # 22b. Active 'reserved' reservation past TTL expires_at <= now
    sd_ttl = _seed_two_seller_conflict_scenario(
        db_session,
        reservation_status="reserved",
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    _setup_gw(sd_ttl)
    with pytest.raises(ReservationRecoveryError, match="expired"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_ttl["conflict_id"], actor_user=sd_ttl["admin"]
        )
    assert db_session.get(PaymentCaptureConflict, sd_ttl["conflict_id"]).status == "open"

    # 23. Reservation partially consumed
    sd_part = _seed_two_seller_conflict_scenario(
        db_session, reservation_status="partially_consumed"
    )
    _setup_gw(sd_part)
    with pytest.raises(ReservationRecoveryError, match="consumed"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_part["conflict_id"], actor_user=sd_part["admin"]
        )
    assert db_session.get(PaymentCaptureConflict, sd_part["conflict_id"]).status == "open"

    # 24. Reservation already consumed
    sd_cons = _seed_two_seller_conflict_scenario(db_session, reservation_status="consumed")
    _setup_gw(sd_cons)
    with pytest.raises(ReservationRecoveryError, match="consumed"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_cons["conflict_id"], actor_user=sd_cons["admin"]
        )
    assert db_session.get(PaymentCaptureConflict, sd_cons["conflict_id"]).status == "open"

    # 25. Insufficient inventory (Seller B has 0 available after release while Seller A has stock -> full rollback!)
    sd_oos = _seed_two_seller_conflict_scenario(
        db_session, reservation_status="released", seller_a_stock=10, seller_b_stock=1
    )
    db_session.get(Inventory, sd_oos["inv_b_id"]).quantity_on_hand = 0
    db_session.commit()
    _setup_gw(sd_oos)
    with pytest.raises(InsufficientRecoveryInventoryError):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_oos["conflict_id"], actor_user=sd_oos["admin"]
        )
    assert db_session.get(Inventory, sd_oos["inv_a_id"]).reserved_quantity == 0
    assert db_session.get(InventoryReservation, sd_oos["res_a_id"]).status == "released"
    assert db_session.get(Payment, sd_oos["payment_id"]).status == "failed"
    assert db_session.get(Order, sd_oos["order_id"]).payment_status == "unpaid"

    # 26a. Missing reservation for one of the order items
    sd_miss = _seed_two_seller_conflict_scenario(db_session, reservation_status="released")
    db_session.delete(db_session.get(InventoryReservation, sd_miss["res_b_id"]))
    db_session.commit()
    _setup_gw(sd_miss)
    with pytest.raises(ReservationRecoveryError):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_miss["conflict_id"], actor_user=sd_miss["admin"]
        )
    assert db_session.get(Inventory, sd_miss["inv_a_id"]).reserved_quantity == 0
    assert db_session.get(InventoryReservation, sd_miss["res_a_id"]).status == "released"

    # 26b. Mismatched reservation quantity
    sd_qty = _seed_two_seller_conflict_scenario(db_session, reservation_status="released")
    db_session.get(InventoryReservation, sd_qty["res_a_id"]).quantity = 5
    db_session.commit()
    _setup_gw(sd_qty)
    with pytest.raises(ReservationRecoveryError, match="quantity"):
        recover_payment_capture_conflict(
            db_session, conflict_id=sd_qty["conflict_id"], actor_user=sd_qty["admin"]
        )


# =====================================================================
# 4. POSTGRESQL CONCURRENCY, RACES & ROLLBACK ATOMICITY
# =====================================================================


def test_pg_concurrent_option_a_recoveries_idempotent(
    pg_isolated_session_factory, monkeypatch
):
    """28 & 32: Two concurrent Option A recoveries never double-capture, double-reserve, or double-post."""
    _, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        seeded = _seed_two_seller_conflict_scenario(setup_db)
        cid = seeded["conflict_id"]
        pid = seeded["payment_id"]
        poid = seeded["provider_order_id"]
        gpid = seeded["gateway_payment_id"]
        adm_id = seeded["admin_id"]
    finally:
        setup_db.close()

    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda _: _gw_payload(gpid=gpid, poid=poid, amount=150000, fee=3000),
    )

    barrier = threading.Barrier(2, timeout=10)

    def _run():
        s = PgSession()
        try:
            adm = s.get(User, adm_id)
            barrier.wait()
            return recover_payment_capture_conflict(
                s, conflict_id=cid, actor_user=adm, resolution_notes="Concurrent recover"
            )
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run)
        f2 = pool.submit(_run)
        r1 = f1.result(timeout=20)
        r2 = f2.result(timeout=20)

    results = {r1["result"], r2["result"]}
    assert results == {"recovered", "already_recovered"}

    ver = PgSession()
    try:
        assert ver.get(Payment, pid).status == "captured"
        assert ver.get(PaymentCaptureConflict, cid).status == "recovered"
        assert ver.get(Inventory, seeded["inv_a_id"]).reserved_quantity == 1
        assert ver.get(Inventory, seeded["inv_b_id"]).reserved_quantity == 1
        assert (
            len(
                ver.execute(
                    select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == pid)
                )
                .scalars()
                .all()
            )
            == 6
        )
    finally:
        ver.close()


def test_pg_option_a_recovery_racing_with_webhook(
    pg_isolated_session_factory, monkeypatch
):
    """29: Recovery racing against delayed payment.captured webhook yields clean single capture & ledger."""
    _, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        seeded = _seed_two_seller_conflict_scenario(setup_db)
        cid = seeded["conflict_id"]
        pid = seeded["payment_id"]
        poid = seeded["provider_order_id"]
        gpid = seeded["gateway_payment_id"]
        adm_id = seeded["admin_id"]
        enqueue_razorpay_webhook(
            setup_db,
            event_id=f"evt_race_rec_{seeded['uid']}",
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": _gw_payload(
                            gpid=gpid, poid=poid, amount=150000, fee=3000
                        )
                    }
                },
            },
        )
    finally:
        setup_db.close()

    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda _: _gw_payload(gpid=gpid, poid=poid, amount=150000, fee=3000),
    )

    barrier = threading.Barrier(2, timeout=10)

    def _run_recovery():
        s = PgSession()
        try:
            adm = s.get(User, adm_id)
            barrier.wait()
            return recover_payment_capture_conflict(
                s, conflict_id=cid, actor_user=adm
            )
        finally:
            s.close()

    def _run_webhook():
        s = PgSession()
        try:
            barrier.wait()
            return process_pending_webhook_events(s, batch_size=10)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rec = pool.submit(_run_recovery)
        f_wh = pool.submit(_run_webhook)
        rec_out = f_rec.result(timeout=20)
        f_wh.result(timeout=20)

    assert rec_out["result"] in {"recovered", "already_recovered"}

    ver = PgSession()
    try:
        assert ver.get(Payment, pid).status == "captured"
        assert ver.get(Payment, pid).provider_payment_id == gpid
        assert ver.get(Order, seeded["order_id"]).payment_status == "paid"
        assert ver.get(PaymentCaptureConflict, cid).status == "recovered"
        assert ver.get(Inventory, seeded["inv_a_id"]).reserved_quantity == 1
        assert ver.get(Inventory, seeded["inv_b_id"]).reserved_quantity == 1
        assert (
            len(
                ver.execute(
                    select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == pid)
                )
                .scalars()
                .all()
            )
            == 6
        )
    finally:
        ver.close()


def test_pg_option_a_recovery_racing_with_reservation_expiry(
    pg_isolated_session_factory, monkeypatch
):
    """
    30: Recovery racing with reservation expiry:
      - If expire_stale_reservations wins before Phase 3 locks, recovery rejects cancelled/expired order.
      - If recovery captures first while expiry runs right behind, expiry sees order paid & skips safely.
    """
    _, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        # Case A: expiry wins during external Phase 2 fetch
        past_exp = datetime.now(timezone.utc) - timedelta(minutes=5)
        sd_exp_wins = _seed_two_seller_conflict_scenario(
            setup_db, reservation_status="reserved", expires_at=past_exp
        )
        # Case B: order paid by recovery BEFORE expiry worker runs -> expiry skips paid order
        future_exp = datetime.now(timezone.utc) + timedelta(minutes=10)
        sd_rec_wins = _seed_two_seller_conflict_scenario(
            setup_db, reservation_status="reserved", expires_at=future_exp
        )
    finally:
        setup_db.close()

    # Case A: simulate expiry worker winning Order lock while gateway fetch runs outside DB locks
    fired_exp = {"done": False}

    def _fetch_during_expiry(_):
        if not fired_exp["done"]:
            fired_exp["done"] = True
            s_w = PgSession()
            try:
                out = expire_stale_reservations(s_w, now=datetime.now(timezone.utc), limit=50)
                assert out["expired_orders"] >= 1
            finally:
                s_w.close()
        return _gw_payload(
            gpid=sd_exp_wins["gateway_payment_id"],
            poid=sd_exp_wins["provider_order_id"],
        )

    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _fetch_during_expiry)
    s_rec_a = PgSession()
    try:
        adm_a = s_rec_a.get(User, sd_exp_wins["admin_id"])
        with pytest.raises((InvalidRecoveryOrderStateError, ReservationRecoveryError)):
            recover_payment_capture_conflict(
                s_rec_a, conflict_id=sd_exp_wins["conflict_id"], actor_user=adm_a
            )
    finally:
        s_rec_a.close()

    ver_a = PgSession()
    try:
        assert ver_a.get(Order, sd_exp_wins["order_id"]).status == "cancelled"
        assert ver_a.get(Order, sd_exp_wins["order_id"]).payment_status == "unpaid"
        assert ver_a.get(Payment, sd_exp_wins["payment_id"]).status == "failed"
        assert ver_a.get(PaymentCaptureConflict, sd_exp_wins["conflict_id"]).status == "open"
        assert ver_a.get(InventoryReservation, sd_exp_wins["res_a_id"]).status == "expired"
        assert ver_a.get(Inventory, sd_exp_wins["inv_a_id"]).reserved_quantity == 0
    finally:
        ver_a.close()

    # Case B: recovery wins first, then expiry worker runs with later cutoff -> paid order untouched
    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda _: _gw_payload(
            gpid=sd_rec_wins["gateway_payment_id"],
            poid=sd_rec_wins["provider_order_id"],
        ),
    )
    s_rec_b = PgSession()
    try:
        adm_b = s_rec_b.get(User, sd_rec_wins["admin_id"])
        out_b = recover_payment_capture_conflict(
            s_rec_b, conflict_id=sd_rec_wins["conflict_id"], actor_user=adm_b
        )
        assert out_b["result"] == "recovered"
    finally:
        s_rec_b.close()

    s_exp_after = PgSession()
    try:
        expire_stale_reservations(
            s_exp_after,
            now=datetime.now(timezone.utc) + timedelta(hours=2),
            limit=50,
        )
    finally:
        s_exp_after.close()

    ver_b = PgSession()
    try:
        assert ver_b.get(Order, sd_rec_wins["order_id"]).payment_status == "paid"
        assert ver_b.get(InventoryReservation, sd_rec_wins["res_a_id"]).status == "reserved"
        assert ver_b.get(Inventory, sd_rec_wins["inv_a_id"]).reserved_quantity == 1
    finally:
        ver_b.close()


def test_pg_option_a_recovery_racing_with_competing_payment_and_atomic_rollback(
    pg_isolated_session_factory, monkeypatch
):
    """
    31 & 33:
      - Recovery racing with initiate_marketplace_payment (competing attempt wins -> recovery rejects).
      - Atomic Phase 3 rollback when audit logging fails after reservation reactivation & capture.
    """
    _, PgSession = pg_isolated_session_factory
    setup_db = PgSession()
    try:
        sd_comp = _seed_two_seller_conflict_scenario(setup_db, reservation_status="released")
        sd_rb = _seed_two_seller_conflict_scenario(setup_db, reservation_status="released")
    finally:
        setup_db.close()

    # 31. Concurrent new payment attempt commits during Phase 2 gateway fetch
    retry_fired = {"done": False}

    def _fetch_during_retry(_):
        if not retry_fired["done"]:
            retry_fired["done"] = True
            s_init = PgSession()
            try:
                p2 = initiate_marketplace_payment(
                    s_init,
                    guest_order_number=sd_comp["order_number"],
                    guest_email=f"guest.rec.{sd_comp['uid']}@example.com",
                    provider="razorpay",
                )
                assert p2.status == "pending"
            finally:
                s_init.close()
        return _gw_payload(
            gpid=sd_comp["gateway_payment_id"], poid=sd_comp["provider_order_id"]
        )

    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", _fetch_during_retry)
    s_rec = PgSession()
    try:
        adm = s_rec.get(User, sd_comp["admin_id"])
        with pytest.raises(CompetingPaymentError):
            recover_payment_capture_conflict(
                s_rec, conflict_id=sd_comp["conflict_id"], actor_user=adm
            )
    finally:
        s_rec.close()

    ver1 = PgSession()
    try:
        # Stock reserved ONLY ONCE by p2, not twice; conflict stays open, ledger empty
        assert ver1.get(Payment, sd_comp["payment_id"]).status == "failed"
        assert ver1.get(Order, sd_comp["order_id"]).payment_status == "unpaid"
        assert ver1.get(PaymentCaptureConflict, sd_comp["conflict_id"]).status == "open"
        assert ver1.get(Inventory, sd_comp["inv_a_id"]).reserved_quantity == 1
        assert ver1.get(Inventory, sd_comp["inv_b_id"]).reserved_quantity == 1
        assert (
            ver1.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id.in_(
                        [sd_comp["so_a_id"], sd_comp["so_b_id"]]
                    )
                )
            )
            .scalars()
            .all()
            == []
        )
    finally:
        ver1.close()

    # 33. Atomic Phase 3 rollback: simulated failure AFTER reservation + capture + ledger flush
    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda _: _gw_payload(
            gpid=sd_rb["gateway_payment_id"], poid=sd_rb["provider_order_id"]
        ),
    )
    orig_create_log = payment_service.create_reconciliation_log

    def _boom_log(*args, **kwargs):
        raise RuntimeError("Simulated DB error at end of recovery tx")

    monkeypatch.setattr(payment_service, "create_reconciliation_log", _boom_log)
    s_rb = PgSession()
    try:
        adm_rb = s_rb.get(User, sd_rb["admin_id"])
        with pytest.raises(RuntimeError, match="Simulated DB error"):
            recover_payment_capture_conflict(
                s_rb, conflict_id=sd_rb["conflict_id"], actor_user=adm_rb
            )
    finally:
        s_rb.close()
        monkeypatch.setattr(payment_service, "create_reconciliation_log", orig_create_log)

    ver_rb = PgSession()
    try:
        # Zero partial changes persisted across all 6 tables!
        assert ver_rb.get(Payment, sd_rb["payment_id"]).status == "failed"
        assert (
            ver_rb.get(Payment, sd_rb["payment_id"]).provider_payment_id
            == sd_rb["orig_provider_payment_id"]
        )
        assert ver_rb.get(Order, sd_rb["order_id"]).payment_status == "unpaid"
        assert ver_rb.get(PaymentCaptureConflict, sd_rb["conflict_id"]).status == "open"
        assert ver_rb.get(Inventory, sd_rb["inv_a_id"]).reserved_quantity == 0
        assert ver_rb.get(Inventory, sd_rb["inv_b_id"]).reserved_quantity == 0
        assert ver_rb.get(InventoryReservation, sd_rb["res_a_id"]).status == "released"
        assert ver_rb.get(InventoryReservation, sd_rb["res_b_id"]).status == "released"
        assert (
            ver_rb.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id.in_(
                        [sd_rb["so_a_id"], sd_rb["so_b_id"]]
                    )
                )
            )
            .scalars()
            .all()
            == []
        )
        assert (
            ver_rb.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_id == sd_rb["payment_id"]
                )
            )
            .scalars()
            .all()
            == []
        )
    finally:
        ver_rb.close()
