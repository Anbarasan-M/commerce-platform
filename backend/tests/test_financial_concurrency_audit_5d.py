from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
import threading
import time
import uuid

import pytest
from sqlalchemy import event, func, select

from app.models.admin_audit_outbox import AdminAuditOutbox
from app.models.business import Business
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.order import Order
from app.models.payment import Payment
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import ledger_service
from app.services.ledger_service import (
    get_seller_balance,
    post_compensating_entry,
    post_seller_adjustment,
)
from app.services.payment_service import finalize_captured_payment
from app.services.payment_webhook_service import process_razorpay_webhook_event
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.settlement_audit_worker import (
    process_pending_settlement_audit_outbox,
    recover_expired_settlement_audit_leases,
    sanitize_audit_payload,
)
from app.services.settlement_service import (
    SettlementStateError,
    SettlementValidationError,
    approve_seller_settlement,
    create_seller_settlement,
    fail_seller_settlement,
    mark_seller_settlement_paid,
    reverse_paid_settlement_via_adjustment,
)


def _shipping_addr() -> dict:
    return {
        "line1": "100 Audit Way",
        "city": "Bengaluru",
        "state": "KA",
        "postal_code": "560001",
        "country": "IN",
    }


def _seed_pg_marketplace_10k_scenario(
    db,
    *,
    commission_rate: Decimal = Decimal("0.0000"),
    post_initial_ledger: bool = True,
) -> dict:
    """
    Seed one active seller (initial ₹10,000 ledger balance across Order1 ₹8,000 + Order2 ₹2,000),
    an active MARKETPLACE_ADMIN, and processing Refund candidates for PG concurrency testing.
    """
    uid = uuid.uuid4().hex[:8]
    admin = User(
        first_name="AuditAdm",
        last_name="5D",
        email=f"audit-adm-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    seller = User(
        first_name="AuditSel",
        last_name="5D",
        email=f"audit-sel-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    db.add_all([admin, seller])
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))

    biz = Business(
        name=f"AuditBiz {uid}",
        slug=f"audit-biz-{uid}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.flush()
    store = Store(
        business_id=biz.id,
        name=f"AuditStore {uid}",
        slug=f"audit-store-{uid}",
        status="active",
    )
    db.add(store)
    db.flush()

    created_orders = []
    for idx, amt in enumerate((Decimal("8000.00"), Decimal("2000.00")), start=1):
        cart = Cart(
            session_id=uuid.uuid4(),
            currency="INR",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        db.add(cart)
        db.flush()

        order = Order(
            order_number=f"ORD5D-{uid}-{idx}",
            cart_id=cart.id,
            customer_name="Audit Buyer",
            customer_email="buyer5d@example.com",
            customer_phone="9999999999",
            shipping_address=_shipping_addr(),
            currency="INR",
            subtotal=amt,
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=amt,
            status="delivered",
            payment_status="paid",
            refund_status="none",
        )
        db.add(order)
        db.flush()

        comm_amt = (amt * commission_rate).quantize(Decimal("0.01"))
        so = SellerOrder(
            marketplace_order_id=order.id,
            business_id=biz.id,
            store_id=store.id,
            seller_order_number=f"SO5D-{uid}-{idx}",
            currency="INR",
            subtotal=amt,
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=amt,
            commission_rate=commission_rate,
            commission_amount=comm_amt,
            gateway_fee_amount=Decimal("0.00"),
            net_seller_amount=amt - comm_amt,
            status="delivered",
            refund_status="none",
        )
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY5D-{uid}-{idx}",
            provider="razorpay",
            provider_order_id=f"rzp_ord_{uid}_{idx}",
            provider_payment_id=f"rzp_pay_{uid}_{idx}",
            amount=amt,
            currency="INR",
            status="captured",
        )
        db.add_all([so, payment])
        db.flush()

        if post_initial_ledger:
            finalize_captured_payment(
                db,
                order=order,
                payment=payment,
                seller_orders=[so],
                gateway_payment_id=payment.provider_payment_id,
                gateway_payment={
                    "id": payment.provider_payment_id,
                    "status": "captured",
                    "amount": int(amt * 100),
                    "currency": "INR",
                    "method": "upi",
                    "fee": 0,
                },
            )

        created_orders.append({"order": order, "so": so, "payment": payment})

    db.commit()
    return {
        "uid": uid,
        "admin": admin,
        "seller": seller,
        "business": biz,
        "store": store,
        "orders": created_orders,
    }


def _create_processing_refund(
    db,
    *,
    order: Order,
    seller_order: SellerOrder,
    payment: Payment,
    admin: User,
    amount: Decimal,
    commissionable_amount: Decimal | None = None,
    refund_type: str = "cancellation",
    suffix: str = "",
) -> Refund:
    ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=seller_order.id,
        return_id=None,
        refund_number=f"REF5D-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        provider_payment_id=payment.provider_payment_id,
        provider_refund_id=f"rfnd_{uuid.uuid4().hex[:12]}{suffix}",
        amount=amount,
        commissionable_refund_amount=(
            commissionable_amount if commissionable_amount is not None else amount
        ),
        refund_type=refund_type,
        is_orphaned_capture_refund=False,
        currency="INR",
        status="processing",
        reason="Audit concurrency refund",
        speed_requested="normal",
        initiated_by_user_id=admin.id,
    )
    db.add(ref)
    db.commit()
    db.refresh(ref)
    return ref


def test_pg_refund_vs_payout_both_commit_orderings_on_10k_8k_3k_scenario(
    pg_isolated_session_factory,
):
    """
    Verify exact Section 1 financial accounting in PostgreSQL for both commit orderings:
      Initial ₹10,000 -> ₹8,000 settlement approved (available = ₹2,000) -> ₹3,000 refund debit:
      1) Refund commits BEFORE payout -> mark_paid MUST reject (available = -₹1,000); failing unlocks ₹7,000.
      2) Payout commits BEFORE refund -> mark_paid succeeds (₹8,000), refund commits -₹3,000 => -₹1,000 carries forward.
    """
    _, SessionLocal = pg_isolated_session_factory

    # --- Ordering A: Refund commits first, payout runs second ---
    db_a = SessionLocal()
    try:
        sc_a = _seed_pg_marketplace_10k_scenario(db_a)
        adm = sc_a["admin"]
        biz = sc_a["business"]
        ord1 = sc_a["orders"][0]

        bal0 = get_seller_balance(db_a, business_id=biz.id, currency="INR")
        assert bal0["total_balance"] == Decimal("10000.00")
        assert bal0["available_unsettled_balance"] == Decimal("10000.00")

        # Claim only Order 1 (+8,000), leaving Order 2 (+2,000) unsettled
        o1_gross = db_a.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == ord1["so"].id,
                SellerLedgerEntry.entry_type == "gross_earning",
            )
        ).scalar_one()
        s_a = create_seller_settlement(
            db_a,
            business_id=biz.id,
            actor_user=adm,
            idempotency_key=f"ord-a-8k-{sc_a['uid']}",
            ledger_entry_ids=[o1_gross.id],
        )
        s_a = approve_seller_settlement(db_a, settlement_id=s_a.id, actor_user=adm)

        ref_a = _create_processing_refund(
            db_a,
            order=ord1["order"],
            seller_order=ord1["so"],
            payment=ord1["payment"],
            admin=adm,
            amount=Decimal("3000.00"),
        )

        # Process refund.processed webhook -> -3,000.00 debit -> available becomes 2,000 - 3,000 = -1,000.00
        process_razorpay_webhook_event(
            db_a,
            event_id=f"evt-ref-a-{sc_a['uid']}",
            payload={
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": ref_a.provider_refund_id,
                            "payment_id": ord1["payment"].provider_payment_id,
                            "amount": 300000,
                            "currency": "INR",
                            "status": "processed",
                            "receipt": ref_a.refund_number,
                        }
                    }
                },
            },
        )
        db_a.commit()

        # Now payout MUST reject with SettlementStateError (available = -1,000 < 0)
        with pytest.raises(SettlementStateError, match="negative available unsettled balance"):
            mark_seller_settlement_paid(
                db_a,
                settlement_id=s_a.id,
                actor_user=adm,
                payout_method="neft",
                payout_reference=f"UTR-5DA-{sc_a['uid']}",
            )

        s_a_live = db_a.get(SellerSettlement, s_a.id)
        assert s_a_live.status == "approved"
        bal_mid = get_seller_balance(db_a, business_id=biz.id, currency="INR")
        assert bal_mid["total_balance"] == Decimal("7000.00")
        assert bal_mid["pending_settlement_balance"] == Decimal("8000.00")
        assert bal_mid["available_unsettled_balance"] == Decimal("-1000.00")
        assert bal_mid["settled_payout_total"] == Decimal("0.00")

        # Failing S1 releases 8,000 -> negative -3,000 carries in cleanly -> next batch pays 7,000
        fail_seller_settlement(
            db_a,
            settlement_id=s_a.id,
            actor_user=adm,
            reason="Post-approval refund reduced net balance",
        )
        s_a2 = create_seller_settlement(
            db_a,
            business_id=biz.id,
            actor_user=adm,
            idempotency_key=f"ord-a-7k-{sc_a['uid']}",
        )
        assert s_a2.net_payout_amount == Decimal("7000.00")
    finally:
        db_a.close()

    # --- Ordering B: Payout commits first, Refund commits second ---
    db_b = SessionLocal()
    try:
        sc_b = _seed_pg_marketplace_10k_scenario(db_b)
        adm_b = sc_b["admin"]
        biz_b = sc_b["business"]
        ord1_b = sc_b["orders"][0]

        o1_gross_b = db_b.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == ord1_b["so"].id,
                SellerLedgerEntry.entry_type == "gross_earning",
            )
        ).scalar_one()
        s_b = create_seller_settlement(
            db_b,
            business_id=biz_b.id,
            actor_user=adm_b,
            idempotency_key=f"ord-b-8k-{sc_b['uid']}",
            ledger_entry_ids=[o1_gross_b.id],
        )
        s_b = approve_seller_settlement(db_b, settlement_id=s_b.id, actor_user=adm_b)
        s_b = mark_seller_settlement_paid(
            db_b,
            settlement_id=s_b.id,
            actor_user=adm_b,
            payout_method="neft",
            payout_reference=f"UTR-5DB-{sc_b['uid']}",
        )
        assert s_b.status == "paid"

        ref_b = _create_processing_refund(
            db_b,
            order=ord1_b["order"],
            seller_order=ord1_b["so"],
            payment=ord1_b["payment"],
            admin=adm_b,
            amount=Decimal("3000.00"),
        )
        process_razorpay_webhook_event(
            db_b,
            event_id=f"evt-ref-b-{sc_b['uid']}",
            payload={
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": ref_b.provider_refund_id,
                            "payment_id": ord1_b["payment"].provider_payment_id,
                            "amount": 300000,
                            "currency": "INR",
                            "status": "processed",
                            "receipt": ref_b.refund_number,
                        }
                    }
                },
            },
        )
        db_b.commit()

        bal_after = get_seller_balance(db_b, business_id=biz_b.id, currency="INR")
        assert bal_after["total_balance"] == Decimal("-1000.00")
        assert bal_after["available_unsettled_balance"] == Decimal("-1000.00")
        assert bal_after["pending_settlement_balance"] == Decimal("0.00")
        assert bal_after["settled_payout_total"] == Decimal("-8000.00")

        with pytest.raises(SettlementValidationError, match="non-positive"):
            create_seller_settlement(
                db_b,
                business_id=biz_b.id,
                actor_user=adm_b,
                idempotency_key=f"ord-b-blocked-{sc_b['uid']}",
            )
    finally:
        db_b.close()


def test_pg_concurrent_refund_vs_payout_serializes_in_read_committed(
    pg_isolated_session_factory,
    monkeypatch,
):
    """
    Prove real PostgreSQL READ COMMITTED serialization between concurrent Refund finalization
    and mark_seller_settlement_paid:
      1) Forced overlap: TX1 enters post_seller_order_refund_entries (acquires Business FOR UPDATE,
         inserts -₹3,000 refund_debit BEFORE committing), while TX2 invokes mark_seller_settlement_paid.
         Because TX1 holds Business FOR UPDATE, TX2 blocks until TX1 commits and THEN observes the
         committed -₹3,000 debit, rejecting payout instead of reading stale pre-commit +₹2,000!
      2) Uninstrumented threading.Barrier(2) concurrent race: both converge cleanly without deadlock.
    """
    _, SessionLocal = pg_isolated_session_factory

    # --- Part 1: Deterministic overlap proving READ COMMITTED cannot bypass guard ---
    setup = SessionLocal()
    try:
        sc = _seed_pg_marketplace_10k_scenario(setup)
        adm = sc["admin"]
        biz = sc["business"]
        ord1 = sc["orders"][0]

        o1_gross = setup.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == ord1["so"].id,
                SellerLedgerEntry.entry_type == "gross_earning",
            )
        ).scalar_one()
        s1 = create_seller_settlement(
            setup,
            business_id=biz.id,
            actor_user=adm,
            idempotency_key=f"overlap-8k-{sc['uid']}",
            ledger_entry_ids=[o1_gross.id],
        )
        approve_seller_settlement(setup, settlement_id=s1.id, actor_user=adm)
        ref = _create_processing_refund(
            setup,
            order=ord1["order"],
            seller_order=ord1["so"],
            payment=ord1["payment"],
            admin=adm,
            amount=Decimal("3000.00"),
        )
        sid = s1.id
        adm_id = adm.id
        biz_id = biz.id
        ord1_pay_id = ord1["payment"].provider_payment_id
        ref_gw_id = ref.provider_refund_id
        ref_num = ref.refund_number
    finally:
        setup.close()

    orig_post_refund = ledger_service.post_seller_order_refund_entries
    inserted_uncommitted = threading.Event()
    payout_started = threading.Event()

    def _wrapped_post_refund(db, *, refund, seller_order, payment):
        res = orig_post_refund(
            db, refund=refund, seller_order=seller_order, payment=payment
        )
        if refund.refund_number == ref_num:
            inserted_uncommitted.set()
            # Hold transaction open briefly AFTER inserting -3,000 refund_debit while TX2 attempts mark_paid
            payout_started.wait(timeout=3.0)
            time.sleep(0.15)
        return res

    monkeypatch.setattr(
        "app.services.refund_service.post_seller_order_refund_entries",
        _wrapped_post_refund,
    )

    def _tx_refund():
        db = SessionLocal()
        try:
            process_razorpay_webhook_event(
                db,
                event_id=f"evt-ovl-{sc['uid']}",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": ref_gw_id,
                                "payment_id": ord1_pay_id,
                                "amount": 300000,
                                "currency": "INR",
                                "status": "processed",
                                "receipt": ref_num,
                            }
                        }
                    },
                },
            )
            db.commit()
            return "refund_committed"
        finally:
            db.close()

    def _tx_payout():
        assert inserted_uncommitted.wait(timeout=5.0)
        db = SessionLocal()
        try:
            adm_row = db.get(User, adm_id)
            payout_started.set()
            mark_seller_settlement_paid(
                db,
                settlement_id=sid,
                actor_user=adm_row,
                payout_method="neft",
                payout_reference=f"UTR-OVL-{sc['uid']}",
            )
            return "paid"
        except SettlementStateError as exc:
            return f"blocked:{exc}"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ref = pool.submit(_tx_refund)
        f_pay = pool.submit(_tx_payout)
        r_ref = f_ref.result(timeout=15.0)
        r_pay = f_pay.result(timeout=15.0)

    assert r_ref == "refund_committed"
    assert r_pay.startswith("blocked:")

    monkeypatch.undo()

    # --- Part 2: Pure uninstrumented concurrent barrier race ---
    setup2 = SessionLocal()
    try:
        sc2 = _seed_pg_marketplace_10k_scenario(setup2)
        o1_gross2 = setup2.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == sc2["orders"][0]["so"].id,
                SellerLedgerEntry.entry_type == "gross_earning",
            )
        ).scalar_one()
        s2 = create_seller_settlement(
            setup2,
            business_id=sc2["business"].id,
            actor_user=sc2["admin"],
            idempotency_key=f"bar-8k-{sc2['uid']}",
            ledger_entry_ids=[o1_gross2.id],
        )
        approve_seller_settlement(setup2, settlement_id=s2.id, actor_user=sc2["admin"])
        ref2 = _create_processing_refund(
            setup2,
            order=sc2["orders"][0]["order"],
            seller_order=sc2["orders"][0]["so"],
            payment=sc2["orders"][0]["payment"],
            admin=sc2["admin"],
            amount=Decimal("3000.00"),
        )
        sid2, adm_id2, biz_id2 = s2.id, sc2["admin"].id, sc2["business"].id
        pay2_gw = sc2["orders"][0]["payment"].provider_payment_id
        ref2_gw, ref2_num = ref2.provider_refund_id, ref2.refund_number
    finally:
        setup2.close()

    barrier = threading.Barrier(2)

    def _bar_refund():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            process_razorpay_webhook_event(
                db,
                event_id=f"evt-bar-{sc2['uid']}",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": ref2_gw,
                                "payment_id": pay2_gw,
                                "amount": 300000,
                                "currency": "INR",
                                "status": "processed",
                                "receipt": ref2_num,
                            }
                        }
                    },
                },
            )
            db.commit()
            return "refunded"
        finally:
            db.close()

    def _bar_payout():
        db = SessionLocal()
        try:
            adm_row = db.get(User, adm_id2)
            barrier.wait(timeout=5.0)
            mark_seller_settlement_paid(
                db,
                settlement_id=sid2,
                actor_user=adm_row,
                payout_method="neft",
                payout_reference=f"UTR-BAR-{sc2['uid']}",
            )
            return "paid"
        except SettlementStateError:
            return "blocked"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr = pool.submit(_bar_refund)
        fp = pool.submit(_bar_payout)
        rr, rp = fr.result(timeout=15.0), fp.result(timeout=15.0)

    assert rr == "refunded"
    verify = SessionLocal()
    try:
        bal2 = get_seller_balance(verify, business_id=biz_id2, currency="INR")
        s2_live = verify.get(SellerSettlement, sid2)
        if rp == "blocked":
            assert s2_live.status == "approved"
            assert bal2["total_balance"] == Decimal("7000.00")
            assert bal2["available_unsettled_balance"] == Decimal("-1000.00")
            assert bal2["pending_settlement_balance"] == Decimal("8000.00")
        else:
            assert rp == "paid"
            assert s2_live.status == "paid"
            assert bal2["total_balance"] == Decimal("-1000.00")
            assert bal2["available_unsettled_balance"] == Decimal("-1000.00")
            assert bal2["settled_payout_total"] == Decimal("-8000.00")
    finally:
        verify.close()


def test_pg_multiple_refunds_reconciliation_approval_create_and_dup_webhooks(
    pg_isolated_session_factory,
    monkeypatch,
):
    """
    Test:
      1) Multiple concurrent refunds (2 x ₹2,000) racing against payout & settlement creation.
      2) Refund reconciliation (reconcile_refund) racing against approve_seller_settlement.
      3) Duplicate refund.processed webhook + reconcile_refund + commission reversal convergence
         produce exactly one refund_debit and one proportional commission_reversal.
    """
    _, SessionLocal = pg_isolated_session_factory

    # 1. Multiple concurrent refunds (-₹2,000 + -₹2,000) racing with mark_paid and duplicate webhook
    setup = SessionLocal()
    try:
        sc = _seed_pg_marketplace_10k_scenario(
            setup, commission_rate=Decimal("0.1000")
        )
        # Initial gross: 8000+2000 = 10000, comm: -800-200 = -1000 => net = +9,000.00
        adm = sc["admin"]
        biz = sc["business"]
        ord1, ord2 = sc["orders"][0], sc["orders"][1]

        # Claim Order 1 entries (+8,000 gross, -800 comm) AND all other unsettled negative entries
        # (Order 2 -200 comm) => net settled = 7,000.00, leaving Order 2 gross (+2,000.00) available.
        selected_for_s1 = (
            setup.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.business_id == biz.id,
                    (SellerLedgerEntry.seller_order_id == ord1["so"].id)
                    | (SellerLedgerEntry.amount < Decimal("0.00")),
                )
            )
            .scalars()
            .all()
        )
        s1 = create_seller_settlement(
            setup,
            business_id=biz.id,
            actor_user=adm,
            idempotency_key=f"multi-s1-{sc['uid']}",
            ledger_entry_ids=[e.id for e in selected_for_s1],
        )
        approve_seller_settlement(setup, settlement_id=s1.id, actor_user=adm)

        ref1 = _create_processing_refund(
            setup,
            order=ord1["order"],
            seller_order=ord1["so"],
            payment=ord1["payment"],
            admin=adm,
            amount=Decimal("2000.00"),
            suffix="r1",
        )
        ref2 = _create_processing_refund(
            setup,
            order=ord2["order"],
            seller_order=ord2["so"],
            payment=ord2["payment"],
            admin=adm,
            amount=Decimal("2000.00"),
            suffix="r2",
        )
        sid, adm_id, biz_id = s1.id, adm.id, biz.id
        ref1_info = (ref1.id, ref1.provider_refund_id, ord1["payment"].provider_payment_id, ref1.refund_number)
        ref2_info = (ref2.id, ref2.provider_refund_id, ord2["payment"].provider_payment_id, ref2.refund_number)
    finally:
        setup.close()

    barrier = threading.Barrier(4)

    def _run_wh(ev_id: str, gw_ref: str, gw_pay: str, rec: str):
        db = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            process_razorpay_webhook_event(
                db,
                event_id=ev_id,
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": gw_ref,
                                "payment_id": gw_pay,
                                "amount": 200000,
                                "currency": "INR",
                                "status": "processed",
                                "receipt": rec,
                            }
                        }
                    },
                },
            )
            db.commit()
            return "wh_ok"
        finally:
            db.close()

    def _run_pay():
        db = SessionLocal()
        try:
            adm_row = db.get(User, adm_id)
            barrier.wait(timeout=5.0)
            mark_seller_settlement_paid(
                db,
                settlement_id=sid,
                actor_user=adm_row,
                payout_method="neft",
                payout_reference=f"UTR-MULTI-{sc['uid']}",
            )
            return "paid"
        except SettlementStateError:
            return "blocked"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        # Fire ref1 webhook TWICE concurrently (duplicate webhook!), ref2 webhook, and mark_paid!
        f1 = pool.submit(_run_wh, f"ev-1a-{sc['uid']}", ref1_info[1], ref1_info[2], ref1_info[3])
        f1_dup = pool.submit(_run_wh, f"ev-1b-{sc['uid']}", ref1_info[1], ref1_info[2], ref1_info[3])
        f2 = pool.submit(_run_wh, f"ev-2-{sc['uid']}", ref2_info[1], ref2_info[2], ref2_info[3])
        fp = pool.submit(_run_pay)
        assert f1.result(timeout=15.0) == "wh_ok"
        assert f1_dup.result(timeout=15.0) == "wh_ok"
        assert f2.result(timeout=15.0) == "wh_ok"
        pay_outcome = fp.result(timeout=15.0)

    verify = SessionLocal()
    try:
        # Each refund produces exactly ONE -2000 debit + ONE +200 commission_reversal = -1800 net per refund => -3600 total refunds
        debits = verify.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.business_id == biz_id,
                SellerLedgerEntry.entry_type == "refund_debit",
            )
        ).scalars().all()
        revs = verify.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.business_id == biz_id,
                SellerLedgerEntry.entry_type == "commission_reversal",
            )
        ).scalars().all()
        assert len(debits) == 2
        assert len(revs) == 2
        assert sum(d.amount for d in debits) == Decimal("-4000.00")
        assert sum(r.amount for r in revs) == Decimal("400.00")

        bal = get_seller_balance(verify, business_id=biz_id, currency="INR")
        # Initial 9000 - 3600 net refunds = 5400 net before payout; settled batch was 7,000.00
        if pay_outcome == "blocked":
            assert bal["total_balance"] == Decimal("5400.00")
            assert bal["pending_settlement_balance"] == Decimal("7000.00")
            assert bal["available_unsettled_balance"] == Decimal("-1600.00")
        else:
            assert bal["settled_payout_total"] == Decimal("-7000.00")
            assert bal["total_balance"] == Decimal("-1600.00")
            assert bal["available_unsettled_balance"] == Decimal("-1600.00")
    finally:
        verify.close()

    # 2. Reconcile refund racing against approve_seller_settlement AND create_seller_settlement
    setup2 = SessionLocal()
    try:
        sc2 = _seed_pg_marketplace_10k_scenario(setup2)
        ord1_2 = sc2["orders"][0]
        ord2_2 = sc2["orders"][1]
        o1_g2 = setup2.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == ord1_2["so"].id,
                SellerLedgerEntry.entry_type == "gross_earning",
            )
        ).scalar_one()
        s_pend = create_seller_settlement(
            setup2,
            business_id=sc2["business"].id,
            actor_user=sc2["admin"],
            idempotency_key=f"rec-app-{sc2['uid']}",
            ledger_entry_ids=[o1_g2.id],
        )
        ref_rec = _create_processing_refund(
            setup2,
            order=ord1_2["order"],
            seller_order=ord1_2["so"],
            payment=ord1_2["payment"],
            admin=sc2["admin"],
            amount=Decimal("3000.00"),
            suffix="rec",
        )
        ref_id2, s_pend_id = ref_rec.id, s_pend.id
        adm_id2, biz_id2 = sc2["admin"].id, sc2["business"].id
        fake_gw_payload = {
            "id": ref_rec.provider_refund_id,
            "payment_id": ord1_2["payment"].provider_payment_id,
            "amount": 300000,
            "currency": "INR",
            "status": "processed",
            "receipt": ref_rec.refund_number,
        }
    finally:
        setup2.close()

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda gw_id: fake_gw_payload,
    )

    b_ra = threading.Barrier(2)

    def _reconcile_task():
        db = SessionLocal()
        try:
            b_ra.wait(timeout=5.0)
            res = reconcile_refund(db, refund_id=ref_id2)
            db.commit()
            return res["result"]
        finally:
            db.close()

    def _approve_task():
        db = SessionLocal()
        try:
            adm_row = db.get(User, adm_id2)
            b_ra.wait(timeout=5.0)
            res = approve_seller_settlement(db, settlement_id=s_pend_id, actor_user=adm_row)
            return res.status
        except SettlementStateError:
            return "blocked"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr2 = pool.submit(_reconcile_task)
        fa2 = pool.submit(_approve_task)
        assert fr2.result(timeout=15.0) == "reconciled"
        app_out = fa2.result(timeout=15.0)

    assert app_out in {"approved", "blocked"}
    verify2 = SessionLocal()
    try:
        bal_ra = get_seller_balance(verify2, business_id=biz_id2, currency="INR")
        assert bal_ra["total_balance"] == Decimal("7000.00")
        assert bal_ra["available_unsettled_balance"] == Decimal("-1000.00")
        if app_out == "approved":
            # Subsequent pay MUST now block because available_unsettled_balance < 0
            with pytest.raises(SettlementStateError, match="negative available unsettled balance"):
                mark_seller_settlement_paid(
                    verify2,
                    settlement_id=s_pend_id,
                    actor_user=verify2.get(User, adm_id2),
                    payout_method="neft",
                    payout_reference=f"UTR-RA-BLK-{sc2['uid']}",
                )
    finally:
        verify2.close()


def test_pg_concurrent_settlement_creation_and_refund_processing(
    pg_isolated_session_factory,
):
    """Verify concurrent create_seller_settlement vs finalize_processed_refund maintains exact equity conservation."""
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        sc = _seed_pg_marketplace_10k_scenario(setup)
        ord1 = sc["orders"][0]
        ref = _create_processing_refund(
            setup,
            order=ord1["order"],
            seller_order=ord1["so"],
            payment=ord1["payment"],
            admin=sc["admin"],
            amount=Decimal("3000.00"),
            suffix="cr",
        )
        adm_id, biz_id = sc["admin"].id, sc["business"].id
        ref_gw, pay_gw, ref_num = ref.provider_refund_id, ord1["payment"].provider_payment_id, ref.refund_number
    finally:
        setup.close()

    b_cr = threading.Barrier(2)

    def _create_task():
        db = SessionLocal()
        try:
            adm_row = db.get(User, adm_id)
            b_cr.wait(timeout=5.0)
            s = create_seller_settlement(
                db,
                business_id=biz_id,
                actor_user=adm_row,
                idempotency_key=f"conc-cr-{sc['uid']}",
            )
            return s.net_payout_amount
        finally:
            db.close()

    def _ref_task():
        db = SessionLocal()
        try:
            b_cr.wait(timeout=5.0)
            process_razorpay_webhook_event(
                db,
                event_id=f"evt-cr-{sc['uid']}",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": ref_gw,
                                "payment_id": pay_gw,
                                "amount": 300000,
                                "currency": "INR",
                                "status": "processed",
                                "receipt": ref_num,
                            }
                        }
                    },
                },
            )
            db.commit()
            return "refunded"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fc = pool.submit(_create_task)
        fr = pool.submit(_ref_task)
        created_amt = fc.result(timeout=15.0)
        assert fr.result(timeout=15.0) == "refunded"

    verify = SessionLocal()
    try:
        bal = get_seller_balance(verify, business_id=biz_id, currency="INR")
        assert bal["total_balance"] == Decimal("7000.00")
        assert (
            bal["pending_settlement_balance"] + bal["available_unsettled_balance"]
            == Decimal("7000.00")
        )
        assert created_amt in {Decimal("7000.00"), Decimal("10000.00")}
    finally:
        verify.close()


def test_pg_lock_order_instrumentation_verifies_acyclic_hierarchy(
    pg_isolated_session_factory,
):
    """
    Instrument actual PostgreSQL SQL statements executed with FOR UPDATE across:
      1) Multi-seller capture (even when SellerOrder.id order opposes Business.id order)
      2) Refund finalization webhook (Order -> SellerOrder -> Payment -> Refund -> Business)
      3) Settlement lifecycle (create, approve, pay, reverse)
      4) Adjustments & compensating entries
    Verify no transaction ever locks Order/SellerOrder/Payment/Refund AFTER locking Business.
    """
    pg_engine, SessionLocal = pg_isolated_session_factory
    captured_sequences: dict[str, list[tuple[str, str]]] = {}
    current_label: list[str] = [""]

    for_update_table_re = re.compile(r"\bFROM\s+([a-z_]+)\b", re.IGNORECASE)

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        label = current_label[0]
        if not label:
            return
        if "FOR UPDATE" in statement.upper():
            m = for_update_table_re.search(statement)
            tbl = m.group(1) if m else "unknown"
            captured_sequences.setdefault(label, []).append((tbl, statement))

    event.listen(pg_engine, "before_cursor_execute", _before_cursor_execute)
    db = SessionLocal()
    try:
        # Construct TWO sellers explicitly ordered in memory so SellerOrder.id ASC != Business.id ASC
        uid = uuid.uuid4().hex[:8]
        adm = User(
            first_name="LockAdm",
            last_name="5D",
            email=f"lockadm-{uid}@example.com",
            password_hash="h",
            is_active=True,
        )
        db.add(adm)
        db.flush()
        db.add(UserRole(user_id=adm.id, role="MARKETPLACE_ADMIN"))

        b1_id, b2_id = sorted([uuid.uuid4(), uuid.uuid4()])
        # Intentionally assign b2 (larger Business.id) to SellerOrder with smaller SellerOrder.id
        so1_id, so2_id = sorted([uuid.uuid4(), uuid.uuid4()])
        biz_low = Business(
            id=b1_id,
            name=f"BizLow-{uid}",
            slug=f"bizlow-{uid}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        biz_high = Business(
            id=b2_id,
            name=f"BizHigh-{uid}",
            slug=f"bizhigh-{uid}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add_all([biz_low, biz_high])
        db.flush()
        db.add_all(
            [
                CommissionRule(
                    business_id=biz_low.id,
                    rate=Decimal("0.1000"),
                    is_active=True,
                    created_by_user_id=adm.id,
                ),
                CommissionRule(
                    business_id=biz_high.id,
                    rate=Decimal("0.1000"),
                    is_active=True,
                    created_by_user_id=adm.id,
                ),
            ]
        )
        st_low = Store(
            business_id=biz_low.id,
            name="StLow",
            slug=f"stlow-{uid}",
            status="active",
        )
        st_high = Store(
            business_id=biz_high.id,
            name="StHigh",
            slug=f"sthigh-{uid}",
            status="active",
        )
        cart = Cart(
            session_id=uuid.uuid4(),
            currency="INR",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        db.add_all([st_low, st_high, cart])
        db.flush()

        order = Order(
            order_number=f"ORDLCK-{uid}",
            cart_id=cart.id,
            customer_name="Lock Buyer",
            customer_email="lock@example.com",
            customer_phone="9999999999",
            shipping_address=_shipping_addr(),
            currency="INR",
            subtotal=Decimal("2000.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("2000.00"),
            status="pending",
            payment_status="unpaid",
            refund_status="none",
        )
        db.add(order)
        db.flush()

        # so1 (smaller ID) belongs to biz_high (larger Business ID)
        so1 = SellerOrder(
            id=so1_id,
            marketplace_order_id=order.id,
            business_id=biz_high.id,
            store_id=st_high.id,
            seller_order_number=f"SOLCK1-{uid}",
            currency="INR",
            subtotal=Decimal("1000.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("1000.00"),
            commission_rate=Decimal("0.1000"),
            commission_amount=Decimal("100.00"),
            gateway_fee_amount=Decimal("0.00"),
            net_seller_amount=Decimal("900.00"),
            status="pending",
            refund_status="none",
        )
        # so2 (larger ID) belongs to biz_low (smaller Business ID)
        so2 = SellerOrder(
            id=so2_id,
            marketplace_order_id=order.id,
            business_id=biz_low.id,
            store_id=st_low.id,
            seller_order_number=f"SOLCK2-{uid}",
            currency="INR",
            subtotal=Decimal("1000.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("1000.00"),
            commission_rate=Decimal("0.1000"),
            commission_amount=Decimal("100.00"),
            gateway_fee_amount=Decimal("0.00"),
            net_seller_amount=Decimal("900.00"),
            status="pending",
            refund_status="none",
        )
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAYLCK-{uid}",
            provider="razorpay",
            provider_order_id=f"rzp_lck_ord_{uid}",
            amount=Decimal("2000.00"),
            currency="INR",
            status="initiated",
        )
        db.add_all([so1, so2, payment])
        db.commit()

        # 1) Instrument payment.captured webhook lock order
        current_label[0] = "capture_webhook"
        process_razorpay_webhook_event(
            db,
            event_id=f"evt-lck-cap-{uid}",
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": f"rzp_lck_pay_{uid}",
                            "order_id": payment.provider_order_id,
                            "amount": 200000,
                            "currency": "INR",
                            "status": "captured",
                            "method": "card",
                            "fee": 0,
                        }
                    }
                },
            },
        )
        db.commit()
        current_label[0] = ""

        # Verify batch Business lock used ORDER BY businesses.id ASC BEFORE individual inserts
        cap_tables = [t for t, _ in captured_sequences["capture_webhook"]]
        assert cap_tables[:3] == ["orders", "seller_orders", "payments"]
        assert "businesses" in cap_tables[3:]
        batch_biz_sql = next(
            stmt for tbl, stmt in captured_sequences["capture_webhook"] if tbl == "businesses"
        )
        assert "ORDER BY businesses.id ASC" in batch_biz_sql

        # 2) Instrument refund.processed webhook lock order
        ref = _create_processing_refund(
            db,
            order=order,
            seller_order=so1,
            payment=payment,
            admin=adm,
            amount=Decimal("500.00"),
            suffix="lck",
        )
        current_label[0] = "refund_webhook"
        process_razorpay_webhook_event(
            db,
            event_id=f"evt-lck-ref-{uid}",
            payload={
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": ref.provider_refund_id,
                            "payment_id": f"rzp_lck_pay_{uid}",
                            "amount": 50000,
                            "currency": "INR",
                            "status": "processed",
                            "receipt": ref.refund_number,
                        }
                    }
                },
            },
        )
        db.commit()
        current_label[0] = ""
        ref_tables = [t for t, _ in captured_sequences["refund_webhook"]]
        assert ref_tables == ["orders", "seller_orders", "payments", "refunds", "businesses"]

        # 3) Instrument settlement lifecycle lock order
        current_label[0] = "settlement_create"
        sett = create_seller_settlement(
            db,
            business_id=biz_low.id,
            actor_user=adm,
            idempotency_key=f"lck-sett-{uid}",
        )
        current_label[0] = "settlement_approve"
        sett = approve_seller_settlement(db, settlement_id=sett.id, actor_user=adm)
        current_label[0] = "settlement_pay"
        sett = mark_seller_settlement_paid(
            db,
            settlement_id=sett.id,
            actor_user=adm,
            payout_method="neft",
            payout_reference=f"UTR-LCK-{uid}",
        )
        current_label[0] = "settlement_reverse"
        comp = reverse_paid_settlement_via_adjustment(
            db,
            settlement_id=sett.id,
            reason="Lock test reversal",
            actor_user=adm,
        )
        current_label[0] = "ledger_adjustment"
        adj_entry, _ = post_seller_adjustment(
            db,
            business_id=biz_low.id,
            amount=Decimal("25.00"),
            currency="INR",
            description="Lock order test credit",
            actor_user=adm,
        )
        current_label[0] = "ledger_compensating"
        post_compensating_entry(
            db,
            original_entry_id=adj_entry.id,
            reason="Lock order compensating test",
            actor_user=adm,
        )
        current_label[0] = ""

        assert [t for t, _ in captured_sequences["settlement_create"]] == [
            "businesses",
            "seller_settlements",
            "seller_ledger_entries",
        ]
        expected_sett_hier = [
            "businesses",
            "seller_settlements",
            "seller_ledger_entries",
            "seller_settlement_items",
        ]
        assert [t for t, _ in captured_sequences["settlement_approve"]] == expected_sett_hier
        assert [t for t, _ in captured_sequences["settlement_pay"]] == expected_sett_hier
        assert [t for t, _ in captured_sequences["settlement_reverse"]] == expected_sett_hier
        assert [t for t, _ in captured_sequences["ledger_adjustment"]] == ["businesses"]
        assert [t for t, _ in captured_sequences["ledger_compensating"]] == [
            "businesses",
            "seller_ledger_entries",
        ]

        # Global invariant: NO transaction in settlements/adjustments ever locks Order/SellerOrder/Payment/Refund
        order_domain_tables = {"orders", "seller_orders", "payments", "refunds", "returns"}
        for op_key in (
            "settlement_create",
            "settlement_approve",
            "settlement_pay",
            "settlement_reverse",
            "ledger_adjustment",
            "ledger_compensating",
        ):
            assert order_domain_tables.isdisjoint(t for t, _ in captured_sequences[op_key])
    finally:
        current_label[0] = ""
        event.remove(pg_engine, "before_cursor_execute", _before_cursor_execute)
        db.close()


def test_pg_audit_outbox_crash_modes_poison_pill_exhaustion_and_nested_sanitization(
    pg_isolated_session_factory,
):
    """
    Verify every Section 4 worker crash & safety guarantee on real PostgreSQL:
      1) Crash after downstream ReconciliationLog commit before outbox mark-delivered -> idempotent dedup without resending sink.
      2) Repeated hard-crash / lease-expiry poison-pill exhausts max_attempts into terminal 'failed' instead of infinite loop.
      3) Deeply nested sensitive metadata scrubbed across dicts, lists, and Bearer tokens.
      4) AdminAuditOutbox, SellerSettlement, and SellerLedgerEntry remain untouched.
    """
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        sc = _seed_pg_marketplace_10k_scenario(db)
        adm = sc["admin"]
        biz = sc["business"]
        admin_outbox_before = db.execute(select(func.count(AdminAuditOutbox.id))).scalar_one()

        sett = create_seller_settlement(
            db,
            business_id=biz.id,
            actor_user=adm,
            idempotency_key=f"wrk5d-{sc['uid']}",
        )
        ledger_before = db.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.business_id == biz.id
            )
        ).scalar_one()

        # Case 1: Simulated crash AFTER downstream persistence before outbox marked delivered
        crash_key = f"crash-after-downstream-{sc['uid']}"
        ev_downstream = SettlementAuditOutbox(
            id=uuid.uuid4(),
            idempotency_key=crash_key,
            settlement_id=sett.id,
            business_id=biz.id,
            admin_user_id=adm.id,
            action_type="settlement_approve",
            previous_status="pending",
            resulting_status="approved",
            outcome="approved",
            notes="Downstream persisted before crash",
            sanitized_metadata={
                "nested": [
                    {
                        "bank_account_number": "9876543210",
                        "ifsc": "HDFC0001234",
                        "inner": {"api_key": "rzp_live_999"},
                    }
                ],
                "auth_hint": "Bearer eyJ_secret_token",
            },
            status="processing",
            attempt_count=1,
            locked_until=datetime.now(timezone.utc) - timedelta(minutes=2),
            lease_token="crashed-worker",
            occurred_at=datetime.now(timezone.utc),
        )
        db.add(ev_downstream)
        # Pre-seed the already-persisted downstream ReconciliationLog row
        create_reconciliation_log(
            db=db,
            entity_type="settlement",
            entity_id=sett.id,
            provider="settlement_audit",
            previous_status="pending",
            gateway_status="settlement_approve",
            resulting_status="approved",
            result="audit_approved",
            error=f"already_persisted | audit_key=[{crash_key}]",
        )
        db.commit()

        sink_calls: list[str] = []
        summary_ds = process_pending_settlement_audit_outbox(
            db,
            max_attempts=5,
            lease_renew_interval_seconds=None,
            delivery_sink=lambda ev, payload: sink_calls.append(ev.idempotency_key),
        )
        # crash_key must be deduplicated cleanly WITHOUT invoking downstream sink twice!
        assert crash_key not in sink_calls
        assert summary_ds["deduplicated"] == 1
        db.refresh(ev_downstream)
        assert ev_downstream.status == "delivered"
        assert (
            db.execute(
                select(func.count(ReconciliationLog.id)).where(
                    ReconciliationLog.provider == "settlement_audit",
                    ReconciliationLog.error_message.contains(crash_key),
                )
            ).scalar_one()
            == 1
        )

        # Case 2: Poison-pill hard-crash loop (lease expires 3 times) cleanly exhausts into terminal 'failed'
        poison_key = f"poison-crash-{sc['uid']}"
        ev_poison = SettlementAuditOutbox(
            id=uuid.uuid4(),
            idempotency_key=poison_key,
            settlement_id=sett.id,
            business_id=biz.id,
            admin_user_id=adm.id,
            action_type="settlement_pay",
            previous_status="approved",
            resulting_status="paid",
            outcome="paid",
            status="processing",
            attempt_count=0,
            locked_until=datetime.now(timezone.utc) - timedelta(minutes=1),
            lease_token="crash-1",
            occurred_at=datetime.now(timezone.utc),
        )
        db.add(ev_poison)
        db.commit()

        r1 = recover_expired_settlement_audit_leases(db, max_attempts=3)
        assert r1 == {"requeued": 1, "failed": 0}
        db.refresh(ev_poison)
        assert ev_poison.status == "pending" and ev_poison.attempt_count == 1

        # Crash 2
        ev_poison.status = "processing"
        ev_poison.locked_until = datetime.now(timezone.utc) - timedelta(minutes=1)
        ev_poison.lease_token = "crash-2"
        db.commit()
        r2 = recover_expired_settlement_audit_leases(db, max_attempts=3)
        assert r2 == {"requeued": 1, "failed": 0}
        db.refresh(ev_poison)
        assert ev_poison.status == "pending" and ev_poison.attempt_count == 2

        # Crash 3 -> hits max_attempts=3 -> moves permanently to terminal 'failed'!
        ev_poison.status = "processing"
        ev_poison.locked_until = datetime.now(timezone.utc) - timedelta(minutes=1)
        ev_poison.lease_token = "crash-3"
        db.commit()
        r3 = recover_expired_settlement_audit_leases(db, max_attempts=3)
        assert r3 == {"requeued": 0, "failed": 1}
        db.refresh(ev_poison)
        assert ev_poison.status == "failed"
        assert ev_poison.attempt_count == 3
        assert ev_poison.next_retry_at is None

        # Case 3: Deeply nested metadata sanitization check
        cleaned = sanitize_audit_payload(ev_downstream.sanitized_metadata)
        assert cleaned["nested"][0]["bank_account_number"] == "[REDACTED]"
        assert cleaned["nested"][0]["ifsc"] == "[REDACTED]"
        assert cleaned["nested"][0]["inner"]["api_key"] == "[REDACTED]"
        assert "eyJ_secret_token" not in cleaned["auth_hint"]

        # Case 4: Zero mutation on AdminAuditOutbox, SellerSettlement, or SellerLedgerEntry
        assert (
            db.execute(select(func.count(AdminAuditOutbox.id))).scalar_one()
            == admin_outbox_before
        )
        assert (
            db.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.business_id == biz.id
                )
            ).scalar_one()
            == ledger_before
        )
        db.refresh(sett)
        assert sett.status == "pending"
        assert sett.version == 1
    finally:
        db.close()
