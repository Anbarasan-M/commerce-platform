from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.services.reconciliation_runner import (
    get_stale_payment_candidates,
    get_stale_refund_candidates,
    run_reconciliation,
    run_reconciliation_scheduler_loop,
)


def _seed_order(
    client,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku=f"RUN-{uuid.uuid4().hex[:6]}", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=0)
    )
    db_session.commit()

    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]
    client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": 1},
        headers={"X-Cart-Session": session_id},
    )
    order_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Runner Test",
            "customer_email": "runner@example.com",
            "customer_phone": "+919876543210",
            "shipping_address": {
                "address_line_1": "123 Anna Salai",
                "city": "Chennai",
                "state": "Tamil Nadu",
                "postal_code": "600032",
                "country_code": "IN",
            },
        },
        headers={"X-Cart-Session": session_id},
    ).json()["id"]
    return db_session.get(Order, uuid.UUID(order_id)), business, store


def test_candidate_selectors_respect_stale_threshold_and_batch_size(
    client,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, business, store = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    now = datetime.now(timezone.utc)
    stale_pay_time = now - timedelta(minutes=20)
    fresh_pay_time = now - timedelta(minutes=5)
    stale_ref_time = now - timedelta(minutes=35)
    fresh_ref_time = now - timedelta(minutes=10)

    p_stale_1 = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-RUN-S1", provider="razorpay",
        provider_order_id="ord_s1", amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_pay_time - timedelta(minutes=5),
    )
    p_stale_2 = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-RUN-S2", provider="razorpay",
        provider_order_id="ord_s2", amount=Decimal("500.00"), currency="INR",
        status="initiated", updated_at=stale_pay_time,
    )
    p_fresh = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-RUN-F1", provider="razorpay",
        provider_order_id="ord_f1", amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=fresh_pay_time,
    )
    p_captured = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-RUN-CAP", provider="razorpay",
        provider_order_id="ord_cap", provider_payment_id="pay_cap",
        amount=Decimal("500.00"), currency="INR",
        status="captured", updated_at=stale_pay_time,
    )
    db_session.add_all([p_stale_1, p_stale_2, p_fresh, p_captured])
    db_session.flush()

    r_stale = Refund(
        payment_id=p_captured.id, order_id=order.id,
        refund_number="REF-RUN-S1", provider="razorpay",
        provider_refund_id="rfnd_s1", amount=Decimal("100.00"), currency="INR",
        status="processing", updated_at=stale_ref_time,
    )
    r_fresh = Refund(
        payment_id=p_captured.id, order_id=order.id,
        refund_number="REF-RUN-F1", provider="razorpay",
        provider_refund_id="rfnd_f1", amount=Decimal("100.00"), currency="INR",
        status="processing", updated_at=fresh_ref_time,
    )
    db_session.add_all([r_stale, r_fresh])
    db_session.commit()

    pay_candidates = get_stale_payment_candidates(db_session, stale_minutes=15, batch_size=1)
    assert [c[0] for c in pay_candidates] == [p_stale_1.id]

    all_pay = get_stale_payment_candidates(db_session, stale_minutes=15, batch_size=10)
    assert [c[0] for c in all_pay] == [p_stale_1.id, p_stale_2.id]

    ref_candidates = get_stale_refund_candidates(db_session, stale_minutes=30, batch_size=10)
    assert [c[0] for c in ref_candidates] == [r_stale.id]


def test_run_reconciliation_isolates_failures_logs_errors_and_summarizes(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order_1, business, store = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    order_2, _, _ = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    stale_pay = datetime.now(timezone.utc) - timedelta(minutes=20)
    stale_ref = datetime.now(timezone.utc) - timedelta(minutes=40)

    # 3 stale payments: 1 reconciled, 1 unchanged (created at gateway), 1 failing (amount mismatch)
    p_rec = Payment(
        order_id=order_1.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-B-REC", provider="razorpay",
        provider_order_id="ord_b_rec", provider_payment_id="pay_b_rec",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_pay - timedelta(minutes=3),
    )
    p_fail = Payment(
        order_id=order_2.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-B-FAIL", provider="razorpay",
        provider_order_id="ord_b_fail", provider_payment_id="pay_b_fail",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_pay - timedelta(minutes=2),
    )
    p_unch = Payment(
        order_id=order_2.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-B-UNCH", provider="razorpay",
        provider_order_id="ord_b_unch", provider_payment_id="pay_b_unch",
        amount=Decimal("500.00"), currency="INR",
        status="initiated", updated_at=stale_pay - timedelta(minutes=1),
    )
    p_cap = Payment(
        order_id=order_1.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-B-CAP", provider="razorpay",
        provider_order_id="ord_b_cap", provider_payment_id="pay_b_cap",
        amount=Decimal("500.00"), currency="INR",
        status="captured", updated_at=stale_pay,
    )
    db_session.add_all([p_rec, p_fail, p_unch, p_cap])
    db_session.flush()

    # 3 stale refunds: 1 reconciled, 1 unchanged (still pending), 1 failing (amount mismatch)
    r_rec = Refund(
        payment_id=p_cap.id, order_id=order_1.id,
        refund_number="REF-B-REC", provider="razorpay",
        provider_refund_id="rfnd_b_rec", amount=Decimal("100.00"), currency="INR",
        status="processing", updated_at=stale_ref - timedelta(minutes=3),
    )
    r_fail = Refund(
        payment_id=p_cap.id, order_id=order_1.id,
        refund_number="REF-B-FAIL", provider="razorpay",
        provider_refund_id="rfnd_b_fail", amount=Decimal("100.00"), currency="INR",
        status="processing", updated_at=stale_ref - timedelta(minutes=2),
    )
    r_unch = Refund(
        payment_id=p_cap.id, order_id=order_1.id,
        refund_number="REF-B-UNCH", provider="razorpay",
        provider_refund_id="rfnd_b_unch", amount=Decimal("100.00"), currency="INR",
        status="processing", updated_at=stale_ref - timedelta(minutes=1),
    )
    db_session.add_all([r_rec, r_fail, r_unch])
    db_session.commit()

    def _fake_fetch_payment(pid):
        if pid == "pay_b_rec":
            return {"id": pid, "order_id": "ord_b_rec", "amount": 50000, "currency": "INR", "status": "captured"}
        if pid == "pay_b_fail":
            return {"id": pid, "order_id": "ord_b_fail", "amount": 99999, "currency": "INR", "status": "captured"}
        return {"id": pid, "order_id": "ord_b_unch", "amount": 50000, "currency": "INR", "status": "created"}

    def _fake_fetch_refund(rid):
        if rid == "rfnd_b_rec":
            return {"id": rid, "payment_id": "pay_b_cap", "amount": 10000, "currency": "INR", "status": "processed"}
        if rid == "rfnd_b_fail":
            return {"id": rid, "payment_id": "pay_b_cap", "amount": 99999, "currency": "INR", "status": "processed"}
        return {"id": rid, "payment_id": "pay_b_cap", "amount": 10000, "currency": "INR", "status": "pending"}

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        _fake_fetch_payment,
    )
    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        _fake_fetch_refund,
    )

    summary = run_reconciliation(db_session)

    assert summary == {
        "payments": {"checked": 3, "reconciled": 1, "unchanged": 1, "mismatch": 0, "failed": 1},
        "refunds": {"checked": 3, "reconciled": 1, "unchanged": 1, "mismatch": 0, "failed": 1},
    }

    db_session.refresh(p_rec)
    db_session.refresh(p_fail)
    db_session.refresh(r_rec)
    db_session.refresh(r_fail)
    assert p_rec.status == "captured"
    assert p_fail.status == "pending"
    assert r_rec.status == "processed"
    assert r_fail.status == "processing"

    p_fail_log = (
        db_session.query(ReconciliationLog)
        .filter(
            ReconciliationLog.entity_type == "payment",
            ReconciliationLog.entity_id == p_fail.id,
        )
        .one()
    )
    assert p_fail_log.outcome == "failed"
    assert "Payment amount mismatch" in p_fail_log.error_message

    r_fail_log = (
        db_session.query(ReconciliationLog)
        .filter(
            ReconciliationLog.entity_type == "refund",
            ReconciliationLog.entity_id == r_fail.id,
        )
        .one()
    )
    assert r_fail_log.outcome == "failed"
    assert "Refund amount mismatch" in r_fail_log.error_message


def test_run_reconciliation_empty_candidates_returns_zero_counts(db_session):
    summary = run_reconciliation(db_session)
    assert summary == {
        "payments": {"checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0},
        "refunds": {"checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0},
    }


def test_run_reconciliation_gateway_timeout_records_failure_and_continues(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, business, store = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    stale_time = datetime.now(timezone.utc) - timedelta(minutes=25)

    p_timeout = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-TO-1", provider="razorpay",
        provider_order_id="ord_to_1", provider_payment_id="pay_to_1",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_time - timedelta(minutes=2),
    )
    p_ok = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-TO-2", provider="razorpay",
        provider_order_id="ord_to_2", provider_payment_id="pay_to_2",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_time,
    )
    db_session.add_all([p_timeout, p_ok])
    db_session.commit()

    def _fake_fetch(pid):
        if pid == "pay_to_1":
            raise TimeoutError("Razorpay gateway read timed out")
        return {"id": pid, "order_id": "ord_to_2", "amount": 50000, "currency": "INR", "status": "captured"}

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        _fake_fetch,
    )

    summary = run_reconciliation(db_session)
    assert summary["payments"] == {
        "checked": 2, "reconciled": 1, "unchanged": 0, "mismatch": 0, "failed": 1
    }

    db_session.refresh(p_timeout)
    db_session.refresh(p_ok)
    assert p_timeout.status == "pending"
    assert p_ok.status == "captured"

    fail_log = (
        db_session.query(ReconciliationLog)
        .filter(ReconciliationLog.entity_id == p_timeout.id)
        .one()
    )
    assert fail_log.outcome == "failed"
    assert "timed out" in fail_log.error_message


def test_run_reconciliation_mismatch_response_increments_mismatch_count(
    db_session,
    monkeypatch,
):
    fake_payment_id = uuid.uuid4()
    monkeypatch.setattr(
        "app.services.reconciliation_runner.get_stale_payment_candidates",
        lambda db, **kwargs: [(fake_payment_id, "failed")],
    )
    monkeypatch.setattr(
        "app.services.reconciliation_runner.get_stale_refund_candidates",
        lambda db, **kwargs: [],
    )
    monkeypatch.setattr(
        "app.services.reconciliation_runner.reconcile_payment",
        lambda db, pid: {
            "result": "mismatch",
            "message": "Terminal payment status preserved",
            "payment_id": str(pid),
            "reconciliation_required": True,
        },
    )

    summary = run_reconciliation(db_session)
    assert summary["payments"] == {
        "checked": 1, "reconciled": 0, "unchanged": 0, "mismatch": 1, "failed": 0
    }


def test_run_reconciliation_repeated_run_produces_no_duplicate_updates(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, business, store = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    stale_time = datetime.now(timezone.utc) - timedelta(minutes=25)
    payment = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-REP-1", provider="razorpay",
        provider_order_id="ord_rep_1", provider_payment_id="pay_rep_1",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_time,
    )
    db_session.add(payment)
    db_session.commit()

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda pid: {"id": pid, "order_id": "ord_rep_1", "amount": 50000, "currency": "INR", "status": "captured"},
    )

    first = run_reconciliation(db_session)
    assert first["payments"]["reconciled"] == 1

    second = run_reconciliation(db_session)
    assert second["payments"] == {
        "checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0
    }

    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "captured"
    assert order.payment_status == "paid"
    assert (
        db_session.query(ReconciliationLog)
        .filter(ReconciliationLog.entity_id == payment.id)
        .count()
        == 1
    )


def test_run_reconciliation_failure_log_persists_after_business_rollback(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, business, store = _seed_order(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
    )
    stale_time = datetime.now(timezone.utc) - timedelta(minutes=25)
    payment = Payment(
        order_id=order.id, business_id=business.id, store_id=store.id,
        payment_number="PAY-RB-1", provider="razorpay",
        provider_order_id="ord_rb_1", provider_payment_id="pay_rb_1",
        amount=Decimal("500.00"), currency="INR",
        status="pending", updated_at=stale_time,
    )
    db_session.add(payment)
    db_session.commit()

    def _mutate_then_crash(db, pid):
        p = db.get(Payment, pid)
        p.status = "captured"
        db.flush()
        raise RuntimeError("Simulated DB error mid-reconciliation")

    monkeypatch.setattr(
        "app.services.reconciliation_runner.reconcile_payment",
        _mutate_then_crash,
    )

    summary = run_reconciliation(db_session)
    assert summary["payments"]["failed"] == 1

    db_session.refresh(payment)
    assert payment.status == "pending"

    log = (
        db_session.query(ReconciliationLog)
        .filter(ReconciliationLog.entity_id == payment.id)
        .one()
    )
    assert log.outcome == "failed"
    assert log.local_status_before == "pending"
    assert log.local_status_after == "pending"
    assert "Simulated DB error mid-reconciliation" in log.error_message


def test_run_reconciliation_invalid_batch_size_raises_value_error(db_session):
    for bad_size in (0, -1, -50):
        with pytest.raises(ValueError, match="payment_batch_size must be greater than 0"):
            run_reconciliation(db_session, payment_batch_size=bad_size)

        with pytest.raises(ValueError, match="refund_batch_size must be greater than 0"):
            run_reconciliation(db_session, refund_batch_size=bad_size)


def test_fastapi_app_does_not_start_reconciliation_scheduler(monkeypatch):
    import app.main as main_module
    import app.services.reconciliation_runner as runner_module

    assert not hasattr(main_module, "_reconciliation_scheduler")
    assert not hasattr(main_module, "lifespan")

    called = 0

    def spy_job():
        nonlocal called
        called += 1
        return {}

    monkeypatch.setattr(runner_module, "run_reconciliation_job", spy_job)

    with TestClient(main_module.app) as test_client:
        resp = test_client.get("/health")
        assert resp.status_code == 200

    assert called == 0


def test_run_reconciliation_scheduler_loop_runs_isolates_errors_and_stops():
    with pytest.raises(ValueError, match="interval_seconds"):
        run_reconciliation_scheduler_loop(
            stop_event=threading.Event(),
            interval_seconds=0,
        )

    stop_event = threading.Event()
    calls = 0

    def flaky_job():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient error")
        stop_event.set()
        return {"payments": {}, "refunds": {}}

    run_reconciliation_scheduler_loop(
        stop_event=stop_event,
        interval_seconds=0.01,
        job_fn=flaky_job,
        run_immediately=True,
    )

    assert calls == 2
