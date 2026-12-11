from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.payment_webhook_worker import (
    calculate_retry_delay_seconds,
    process_pending_webhook_events,
    recover_expired_webhook_leases,
    renew_webhook_lease,
    run_webhook_worker_loop,
)


def test_invalid_webhook_signature(client: TestClient):

    payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_test123",
                    "order_id": "order_test123",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }

    response = client.post(
        "/webhooks/razorpay",
        content=json.dumps(payload),
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": "invalid-signature",
            "x-razorpay-event-id": "evt_test123",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid webhook signature"


def test_valid_signature_reaches_webhook_handler(
    client: TestClient,
    db_session,
    monkeypatch,
):

    monkeypatch.setattr(
        settings,
        "RAZORPAY_WEBHOOK_SECRET",
        "test_webhook_secret",
    )

    payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_test123",
                    "order_id": "order_test123",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }

    raw_body = json.dumps(payload).encode("utf-8")

    signature = hmac.new(
        b"test_webhook_secret",
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    response = client.post(
        "/webhooks/razorpay",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
            "x-razorpay-event-id": "evt_test456",
        },
    )

    # Valid signature enqueues event for asynchronous processing
    assert response.status_code == 200
    assert response.json()["message"] == "Webhook accepted for processing"
    assert response.json()["status"] == "pending"

    # Worker fails gracefully when referenced payment does not exist
    counts = process_pending_webhook_events(db_session)
    assert counts["claimed"] == 1
    assert counts["failed"] == 1
    evt = (
        db_session.query(PaymentWebhookEvent)
        .filter(PaymentWebhookEvent.event_id == "evt_test456")
        .one()
    )
    assert evt.status == "failed"
    assert evt.attempt_count == 1
    assert evt.processing_error == "Payment record not found"
    assert evt.next_retry_at is not None



def _sign_webhook(raw_body: bytes, secret: str = "test_webhook_secret") -> str:
    return hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()


def test_webhook_payment_captured_updates_payment_and_order_and_ignores_duplicate(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-CAP-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]
    client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": 2},
        headers={"X-Cart-Session": session_id},
    )
    order_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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

    order = db_session.query(Order).filter(Order.id == __import__("uuid").UUID(order_id)).first()
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-001",
        provider="razorpay",
        provider_order_id="order_wh_cap_1",
        amount=Decimal("1198.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()

    payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_wh_cap_1",
                    "order_id": "order_wh_cap_1",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                    "method": "upi",
                }
            }
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Razorpay-Signature": _sign_webhook(raw_body),
        "x-razorpay-event-id": "evt_wh_cap_1",
    }

    resp = client.post("/webhooks/razorpay", content=raw_body, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["message"] == "Webhook accepted for processing"
    assert resp.json()["status"] == "pending"

    # Duplicate event_id is ignored idempotently before or after processing
    dup = client.post("/webhooks/razorpay", content=raw_body, headers=headers)
    assert dup.status_code == 200
    assert dup.json()["message"] == "Duplicate webhook ignored"

    counts = process_pending_webhook_events(db_session)
    assert counts["processed"] == 1

    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "captured"
    assert payment.provider_payment_id == "pay_wh_cap_1"
    assert payment.payment_method == "upi"
    assert order.payment_status == "paid"

    evt = (
        db_session.query(PaymentWebhookEvent)
        .filter(PaymentWebhookEvent.event_id == "evt_wh_cap_1")
        .one()
    )
    assert evt.status == "processed"
    assert evt.processed_at is not None


def test_webhook_payment_failed_and_amount_mismatch(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-FAIL-1", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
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
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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

    order = db_session.query(Order).filter(Order.id == __import__("uuid").UUID(order_id)).first()
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-002",
        provider="razorpay",
        provider_order_id="order_wh_fail_1",
        amount=Decimal("500.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()

    # Amount mismatch -> 400
    bad_amount_body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_bad_amt",
                        "order_id": "order_wh_fail_1",
                        "amount": 99999,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
    ).encode("utf-8")
    bad_resp = client.post(
        "/webhooks/razorpay",
        content=bad_amount_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(bad_amount_body),
            "x-razorpay-event-id": "evt_bad_amt",
        },
    )
    assert bad_resp.status_code == 200
    assert bad_resp.json()["status"] == "pending"
    counts = process_pending_webhook_events(db_session)
    assert counts["failed"] == 1
    bad_evt = (
        db_session.query(PaymentWebhookEvent)
        .filter(PaymentWebhookEvent.event_id == "evt_bad_amt")
        .one()
    )
    assert bad_evt.status == "failed"
    assert bad_evt.processing_error == "Payment amount mismatch"

    # payment.failed -> enqueues 200, worker marks payment failed
    fail_body = json.dumps(
        {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh_fail_1",
                        "order_id": "order_wh_fail_1",
                        "amount": 50000,
                        "currency": "INR",
                        "status": "failed",
                        "error_description": "Bank declined",
                    }
                }
            },
        }
    ).encode("utf-8")
    fail_resp = client.post(
        "/webhooks/razorpay",
        content=fail_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(fail_body),
            "x-razorpay-event-id": "evt_wh_fail_1",
        },
    )
    assert fail_resp.status_code == 200
    counts = process_pending_webhook_events(db_session, max_attempts=1)
    assert counts["processed"] == 1
    db_session.refresh(payment)
    assert payment.status == "failed"
    assert payment.failure_reason == "Bank declined"



def test_webhook_refund_created_via_receipt_and_processed_updates_payment(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    import uuid
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment
    from app.models.refund import Refund

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-REF-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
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
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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

    order = db_session.query(Order).filter(Order.id == uuid.UUID(order_id)).first()
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-REF-1",
        provider="razorpay",
        provider_order_id="order_wh_ref_1",
        provider_payment_id="pay_wh_ref_1",
        amount=Decimal("599.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.flush()

    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number="REF-WH-REC-1",
        provider="razorpay",
        amount=Decimal("399.00"),
        currency="INR",
        status="processing",
    )
    db_session.add(refund)
    db_session.commit()

    # refund.created arrives with receipt fallback before provider_refund_id is stored
    created_body = json.dumps(
        {
            "event": "refund.created",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_wh_1",
                        "payment_id": "pay_wh_ref_1",
                        "receipt": "REF-WH-REC-1",
                        "amount": 39900,
                        "currency": "INR",
                        "status": "pending",
                    }
                }
            },
        }
    ).encode("utf-8")
    created_resp = client.post(
        "/webhooks/razorpay",
        content=created_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(created_body),
            "x-razorpay-event-id": "evt_ref_created_1",
        },
    )
    assert created_resp.status_code == 200
    assert process_pending_webhook_events(db_session)["processed"] == 1
    db_session.refresh(refund)
    assert refund.provider_refund_id == "rfnd_wh_1"
    assert refund.status == "processing"

    # refund.processed settles refund and sets payment to partially_refunded
    processed_body = json.dumps(
        {
            "event": "refund.processed",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_wh_1",
                        "payment_id": "pay_wh_ref_1",
                        "amount": 39900,
                        "currency": "INR",
                        "status": "processed",
                        "speed_processed": "normal",
                    }
                }
            },
        }
    ).encode("utf-8")
    proc_resp = client.post(
        "/webhooks/razorpay",
        content=processed_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(processed_body),
            "x-razorpay-event-id": "evt_ref_proc_1",
        },
    )
    assert proc_resp.status_code == 200
    assert process_pending_webhook_events(db_session)["processed"] == 1

    db_session.refresh(refund)
    db_session.refresh(payment)
    assert refund.status == "processed"
    assert payment.status == "partially_refunded"

    # Same refund.processed event with a different event ID.
    duplicate_processed_resp = client.post(
        "/webhooks/razorpay",
        content=processed_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(processed_body),
            "x-razorpay-event-id": "evt_ref_proc_1_duplicate",
        },
    )
    assert duplicate_processed_resp.status_code == 200
    duplicate_counts = process_pending_webhook_events(db_session)
    assert duplicate_counts["processed"] == 1
    db_session.refresh(refund)
    db_session.refresh(payment)
    assert refund.status == "processed"
    assert payment.status == "partially_refunded"

    # Conflicting terminal event (refund.failed after processed) is ignored safely
    conflict_body = json.dumps(
        {
            "event": "refund.failed",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_wh_1",
                        "payment_id": "pay_wh_ref_1",
                        "amount": 39900,
                        "currency": "INR",
                        "status": "failed",
                    }
                }
            },
        }
    ).encode("utf-8")
    conflict_resp = client.post(
        "/webhooks/razorpay",
        content=conflict_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(conflict_body),
            "x-razorpay-event-id": "evt_ref_fail_conflict",
        },
    )
    assert conflict_resp.status_code == 200
    assert process_pending_webhook_events(db_session)["processed"] == 1
    db_session.refresh(refund)
    assert refund.status == "processed"


def test_worker_ignores_unsupported_event_and_skips_locked_and_exhausted_events(
    db_session,
):
    now = datetime.now(timezone.utc)
    unsupported = PaymentWebhookEvent(
        event_id="evt_worker_ignored",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
        received_at=now,
    )
    locked = PaymentWebhookEvent(
        event_id="evt_worker_locked",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
        locked_until=now + timedelta(minutes=5),
        received_at=now,
    )
    exhausted = PaymentWebhookEvent(
        event_id="evt_worker_exhausted",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="failed",
        attempt_count=5,
        next_retry_at=now - timedelta(minutes=1),
        received_at=now,
    )
    db_session.add_all([unsupported, locked, exhausted])
    db_session.commit()

    counts = process_pending_webhook_events(db_session, max_attempts=5)
    assert counts == {"claimed": 1, "processed": 0, "ignored": 1, "failed": 0}

    db_session.refresh(unsupported)
    db_session.refresh(locked)
    db_session.refresh(exhausted)
    assert unsupported.status == "ignored"
    assert unsupported.processed_at is not None
    assert unsupported.locked_until is None
    assert locked.status == "pending"
    assert exhausted.status == "failed"
    assert exhausted.attempt_count == 5


def test_worker_retries_due_failed_event_and_respects_backoff(
    db_session,
):
    now = datetime.now(timezone.utc)
    due_event = PaymentWebhookEvent(
        event_id="evt_worker_retry_due",
        event_type="payment.captured",
        payload={
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_missing", "order_id": "ord_missing"}}},
        },
        status="failed",
        attempt_count=1,
        next_retry_at=now - timedelta(seconds=10),
        received_at=now,
    )
    future_event = PaymentWebhookEvent(
        event_id="evt_worker_retry_future",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="failed",
        attempt_count=1,
        next_retry_at=now + timedelta(minutes=10),
        received_at=now,
    )
    db_session.add_all([due_event, future_event])
    db_session.commit()

    counts = process_pending_webhook_events(
        db_session, max_attempts=3, base_backoff_seconds=30
    )
    assert counts == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 1}

    db_session.refresh(due_event)
    db_session.refresh(future_event)
    assert due_event.attempt_count == 2
    assert due_event.status == "failed"
    assert due_event.next_retry_at is not None
    assert future_event.attempt_count == 1


def test_webhook_refund_processed_transient_failure_retries_and_succeeds(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment
    from app.models.refund import Refund
    from app.services import payment_webhook_service

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-RETRY-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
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
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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

    order = db_session.query(Order).filter(Order.id == __import__("uuid").UUID(order_id)).first()
    order.payment_status = "paid"
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-RETRY-1",
        provider="razorpay",
        provider_order_id="order_wh_retry_1",
        provider_payment_id="pay_wh_retry_1",
        amount=Decimal("599.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.flush()

    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number="REF-WH-RETRY-1",
        provider="razorpay",
        provider_refund_id="rfnd_wh_retry_1",
        amount=Decimal("399.00"),
        currency="INR",
        status="processing",
    )
    db_session.add(refund)
    db_session.commit()

    # 1. refund.processed webhook arrives and is enqueued
    body = json.dumps(
        {
            "event": "refund.processed",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_wh_retry_1",
                        "payment_id": "pay_wh_retry_1",
                        "amount": 39900,
                        "currency": "INR",
                        "status": "processed",
                        "speed_processed": "normal",
                    }
                }
            },
        }
    ).encode("utf-8")
    resp = client.post(
        "/webhooks/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(body),
            "x-razorpay-event-id": "evt_ref_retry_1",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"

    # 2. First attempt fails transiently mid-transaction (after refund/payment updates)
    real_recalc = payment_webhook_service.recalculate_order_payment_status
    calls = {"count": 0}

    def _flaky_recalc(db, ord_obj):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("Temporary DB connection blip")
        return real_recalc(db, ord_obj)

    monkeypatch.setattr(
        payment_webhook_service,
        "recalculate_order_payment_status",
        _flaky_recalc,
    )

    first_counts = process_pending_webhook_events(
        db_session, max_attempts=3, base_backoff_seconds=60
    )
    assert first_counts == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 1}

    # 3. Business transaction rolled back cleanly; event is failed with retry scheduled
    db_session.refresh(refund)
    db_session.refresh(payment)
    db_session.refresh(order)
    assert refund.status == "processing"
    assert payment.status == "captured"
    assert order.payment_status == "paid"

    evt = (
        db_session.query(PaymentWebhookEvent)
        .filter(PaymentWebhookEvent.event_id == "evt_ref_retry_1")
        .one()
    )
    assert evt.status == "failed"
    assert evt.attempt_count == 1
    assert evt.next_retry_at is not None
    assert "Temporary DB connection blip" in evt.processing_error

    # Not yet due -> skipped
    assert process_pending_webhook_events(db_session)["claimed"] == 0

    # 4-5. Retry becomes eligible and succeeds
    evt.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    retry_counts = process_pending_webhook_events(db_session, max_attempts=3)
    assert retry_counts == {"claimed": 1, "processed": 1, "ignored": 0, "failed": 0}

    # 6. Verify final states
    db_session.refresh(evt)
    db_session.refresh(refund)
    db_session.refresh(payment)
    db_session.refresh(order)
    assert evt.status == "processed"
    assert evt.processed_at is not None
    assert evt.processing_error is None
    assert evt.next_retry_at is None
    assert refund.status == "processed"
    assert payment.status == "partially_refunded"
    assert order.payment_status == "partially_refunded"

    # 7. Re-running worker does not reprocess or duplicate
    assert process_pending_webhook_events(db_session)["claimed"] == 0


def test_worker_recovers_webhook_with_expired_processing_lease(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    import uuid
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-LEASE-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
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
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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

    order = db_session.get(Order, uuid.UUID(order_id))
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-LEASE-1",
        provider="razorpay",
        provider_order_id="order_wh_lease_1",
        amount=Decimal("599.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.flush()

    now = datetime.now(timezone.utc)
    expired_event = PaymentWebhookEvent(
        event_id="evt_lease_expired_1",
        event_type="payment.captured",
        payload={
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh_lease_1",
                        "order_id": "order_wh_lease_1",
                        "amount": 59900,
                        "currency": "INR",
                        "status": "captured",
                        "method": "upi",
                    }
                }
            },
        },
        status="processing",
        attempt_count=0,
        locked_until=now - timedelta(minutes=1),
        received_at=now - timedelta(minutes=6),
    )
    active_lease_event = PaymentWebhookEvent(
        event_id="evt_lease_active_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processing",
        attempt_count=0,
        locked_until=now + timedelta(minutes=5),
        received_at=now - timedelta(minutes=1),
    )
    db_session.add_all([expired_event, active_lease_event])
    db_session.commit()

    counts = process_pending_webhook_events(db_session)
    assert counts == {"claimed": 1, "processed": 1, "ignored": 0, "failed": 0}

    db_session.refresh(expired_event)
    db_session.refresh(active_lease_event)
    db_session.refresh(payment)
    db_session.refresh(order)

    assert expired_event.status == "processed"
    assert expired_event.locked_until is None
    assert expired_event.attempt_count == 0
    assert expired_event.processed_at is not None
    assert active_lease_event.status == "processing"
    assert payment.status == "captured"
    assert order.payment_status == "paid"

    # Re-running worker does not reprocess
    assert process_pending_webhook_events(db_session)["claimed"] == 0


def test_worker_marks_expired_processing_lease_exhausted(
    db_session,
):
    now = datetime.now(timezone.utc)
    exhausted_lease_event = PaymentWebhookEvent(
        event_id="evt_lease_exhausted_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processing",
        attempt_count=5,
        locked_until=now - timedelta(minutes=1),
        received_at=now - timedelta(minutes=10),
    )
    db_session.add(exhausted_lease_event)
    db_session.commit()

    counts = process_pending_webhook_events(db_session, max_attempts=5)
    assert counts == {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}

    db_session.refresh(exhausted_lease_event)
    assert exhausted_lease_event.status == "failed"
    assert exhausted_lease_event.locked_until is None
    assert exhausted_lease_event.next_retry_at is None
    assert exhausted_lease_event.attempt_count == 5
    assert (
        exhausted_lease_event.processing_error
        == "Processing lease expired after maximum attempts"
    )

    # Cannot be retried again on subsequent runs
    assert process_pending_webhook_events(db_session, max_attempts=5)["claimed"] == 0


def test_worker_skips_active_lease_and_processes_other_events(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    import uuid
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-ACT-1", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=0)
    )
    db_session.commit()

    def _create_order_and_payment(order_ref: str):
        session_id = client.post(
            f"/businesses/{business.id}/stores/{store.id}/carts"
        ).json()["session_id"]
        client.post(
            f"/businesses/{business.id}/stores/{store.id}/carts/items",
            json={"variant_id": str(variant.id), "quantity": 1},
            headers={"X-Cart-Session": session_id},
        )
        oid = client.post(
            f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
            json={
                "customer_name": "Anbarasan",
                "customer_email": "anbu@gmail.com",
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
        ord_row = db_session.get(Order, uuid.UUID(oid))
        pay_row = Payment(
            order_id=ord_row.id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=order_ref,
            amount=Decimal("500.00"),
            currency="INR",
            status="initiated",
        )
        db_session.add(pay_row)
        db_session.commit()
        return ord_row, pay_row

    order_1, payment_1 = _create_order_and_payment("order_act_1")
    order_2, payment_2 = _create_order_and_payment("order_act_2")

    now = datetime.now(timezone.utc)
    # Worker A holds an active lease on evt_1
    evt_1 = PaymentWebhookEvent(
        event_id="evt_active_lease_1",
        event_type="payment.captured",
        payload={
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_act_1",
                        "order_id": "order_act_1",
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                        "method": "upi",
                    }
                }
            },
        },
        status="processing",
        attempt_count=0,
        locked_until=now + timedelta(minutes=5),
        received_at=now - timedelta(seconds=30),
    )
    evt_2 = PaymentWebhookEvent(
        event_id="evt_pending_other_2",
        event_type="payment.captured",
        payload={
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_act_2",
                        "order_id": "order_act_2",
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                        "method": "upi",
                    }
                }
            },
        },
        status="pending",
        attempt_count=0,
        received_at=now - timedelta(seconds=10),
    )
    db_session.add_all([evt_1, evt_2])
    db_session.commit()

    # Worker B skips evt_1 and processes evt_2
    counts = process_pending_webhook_events(db_session)
    assert counts == {"claimed": 1, "processed": 1, "ignored": 0, "failed": 0}

    db_session.refresh(evt_1)
    db_session.refresh(evt_2)
    db_session.refresh(payment_1)
    db_session.refresh(payment_2)
    db_session.refresh(order_1)
    db_session.refresh(order_2)

    assert evt_1.status == "processing"
    assert payment_1.status == "initiated"
    assert order_1.payment_status == "unpaid"

    assert evt_2.status == "processed"
    assert evt_2.locked_until is None
    assert payment_2.status == "captured"
    assert order_2.payment_status == "paid"


def test_worker_does_not_reclaim_completed_event(db_session):
    now = datetime.now(timezone.utc)
    completed_event = PaymentWebhookEvent(
        event_id="evt_already_processed_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processed",
        attempt_count=0,
        received_at=now - timedelta(minutes=5),
        processed_at=now - timedelta(minutes=4),
    )
    db_session.add(completed_event)
    db_session.commit()

    counts = process_pending_webhook_events(db_session)
    assert counts == {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}

    db_session.refresh(completed_event)
    assert completed_event.status == "processed"


def test_renew_webhook_lease_extends_only_processing_events(db_session):
    now = datetime.now(timezone.utc)
    initial_expiry = now + timedelta(seconds=10)

    processing_evt = PaymentWebhookEvent(
        event_id="evt_renew_proc",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processing",
        attempt_count=0,
        locked_until=initial_expiry,
        received_at=now,
    )
    pending_evt = PaymentWebhookEvent(
        event_id="evt_renew_pend",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="pending",
        attempt_count=0,
        locked_until=None,
        received_at=now,
    )
    db_session.add_all([processing_evt, pending_evt])
    db_session.commit()

    extended = renew_webhook_lease(db_session, processing_evt.id, lock_ttl_seconds=300)
    assert extended is not None
    db_session.refresh(processing_evt)
    assert processing_evt.locked_until.replace(tzinfo=None) > initial_expiry.replace(tzinfo=None)

    assert renew_webhook_lease(db_session, pending_evt.id, lock_ttl_seconds=300) is None
    db_session.refresh(pending_evt)
    assert pending_evt.locked_until is None


def test_worker_renews_lease_during_long_running_processing(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from decimal import Decimal
    import time
    import uuid
    from app.models.inventory import Inventory
    from app.models.order import Order
    from app.models.payment import Payment
    from app.services import payment_webhook_worker
    from tests.conftest import TestingSessionLocal

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="WH-HB-1", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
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
    oid = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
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
    order = db_session.get(Order, uuid.UUID(oid))
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-WH-HB-1",
        provider="razorpay",
        provider_order_id="order_wh_hb_1",
        amount=Decimal("500.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.flush()

    evt = PaymentWebhookEvent(
        event_id="evt_hb_long_1",
        event_type="payment.captured",
        payload={
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh_hb_1",
                        "order_id": "order_wh_hb_1",
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                        "method": "upi",
                    }
                }
            },
        },
        status="pending",
        attempt_count=0,
        received_at=datetime.now(timezone.utc),
    )
    db_session.add(evt)
    db_session.commit()

    renew_calls = {"count": 0}
    real_renew = payment_webhook_worker.renew_webhook_lease

    def _tracked_renew(db, event_pk, *, lock_ttl_seconds=300, lease_token=None):
        renew_calls["count"] += 1
        return real_renew(
            db,
            event_pk,
            lock_ttl_seconds=lock_ttl_seconds,
            lease_token=lease_token,
        )

    real_process = payment_webhook_worker.process_razorpay_webhook_event

    def _slow_process(db, event_id, payload):
        time.sleep(0.08)
        return real_process(db=db, event_id=event_id, payload=payload)

    monkeypatch.setattr(payment_webhook_worker, "renew_webhook_lease", _tracked_renew)
    monkeypatch.setattr(
        payment_webhook_worker, "process_razorpay_webhook_event", _slow_process
    )

    counts = process_pending_webhook_events(
        db_session,
        lock_ttl_seconds=60,
        lease_renew_interval_seconds=0.02,
        session_factory=TestingSessionLocal,
    )
    assert counts == {"claimed": 1, "processed": 1, "ignored": 0, "failed": 0}
    # At least 1 pre-event renewal + >=1 heartbeat renewal during the 80ms sleep
    assert renew_calls["count"] >= 2

    db_session.refresh(evt)
    db_session.refresh(payment)
    assert evt.status == "processed"
    assert evt.locked_until is None
    assert payment.status == "captured"


def test_renew_webhook_lease_requires_matching_lease_token(db_session):
    now = datetime.now(timezone.utc)
    initial_expiry = now + timedelta(seconds=10)
    evt = PaymentWebhookEvent(
        event_id="evt_token_renew_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processing",
        attempt_count=0,
        locked_until=initial_expiry,
        lease_token="worker-a",
        received_at=now,
    )
    db_session.add(evt)
    db_session.commit()

    # Wrong token cannot renew
    assert (
        renew_webhook_lease(
            db_session, evt.id, lock_ttl_seconds=300, lease_token="worker-b"
        )
        is None
    )
    db_session.refresh(evt)
    assert evt.locked_until.replace(tzinfo=None) == initial_expiry.replace(tzinfo=None)

    # Matching token renews
    extended = renew_webhook_lease(
        db_session, evt.id, lock_ttl_seconds=300, lease_token="worker-a"
    )
    assert extended is not None
    db_session.refresh(evt)
    assert evt.locked_until.replace(tzinfo=None) > initial_expiry.replace(tzinfo=None)


def test_worker_lease_ownership_prevents_expired_worker_from_overwriting_new_owner(
    db_session,
    monkeypatch,
):
    from sqlalchemy import update as sa_update
    from app.services import payment_webhook_worker

    now = datetime.now(timezone.utc)
    evt = PaymentWebhookEvent(
        event_id="evt_lease_ownership_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
        received_at=now,
    )
    db_session.add(evt)
    db_session.commit()

    real_process = payment_webhook_worker.process_razorpay_webhook_event

    def _slow_worker_a_overtaken_by_worker_b(db, event_id, payload):
        # Simulate Worker A stalling past its TTL and Worker B taking over
        # and completing the event with its own lease_token.
        db.execute(
            sa_update(PaymentWebhookEvent)
            .where(PaymentWebhookEvent.id == evt.id)
            .values(
                status="processed",
                lease_token=None,
                locked_until=None,
                processed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        return real_process(db=db, event_id=event_id, payload=payload)

    monkeypatch.setattr(
        payment_webhook_worker,
        "process_razorpay_webhook_event",
        _slow_worker_a_overtaken_by_worker_b,
    )

    # Worker A finishes with "ignored" for order.paid, but must NOT overwrite
    # Worker B's "processed" result because Worker A lost lease ownership.
    counts = process_pending_webhook_events(db_session, worker_id="worker-a")
    assert counts == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 0}

    db_session.refresh(evt)
    assert evt.status == "processed"
    assert evt.lease_token is None
    assert evt.locked_until is None


def test_worker_lease_ownership_prevents_expired_worker_failure_from_overwriting_active_owner(
    db_session,
    monkeypatch,
):
    from sqlalchemy import update as sa_update
    from app.services import payment_webhook_worker

    now = datetime.now(timezone.utc)
    worker_b_expiry = now + timedelta(seconds=300)
    evt = PaymentWebhookEvent(
        event_id="evt_lease_ownership_fail_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="pending",
        attempt_count=0,
        received_at=now,
    )
    db_session.add(evt)
    db_session.commit()

    def _slow_worker_a_fails_after_worker_b_takes_over(db, event_id, payload):
        db.execute(
            sa_update(PaymentWebhookEvent)
            .where(PaymentWebhookEvent.id == evt.id)
            .values(
                status="processing",
                lease_token="worker-b",
                locked_until=worker_b_expiry,
            )
        )
        db.commit()
        raise RuntimeError("Worker A timed out after losing lease")

    monkeypatch.setattr(
        payment_webhook_worker,
        "process_razorpay_webhook_event",
        _slow_worker_a_fails_after_worker_b_takes_over,
    )

    process_pending_webhook_events(db_session, worker_id="worker-a")

    db_session.refresh(evt)
    assert evt.status == "processing"
    assert evt.lease_token == "worker-b"
    assert evt.attempt_count == 0
    assert evt.processing_error is None
    assert evt.next_retry_at is None
    assert evt.locked_until.replace(tzinfo=None) == worker_b_expiry.replace(tzinfo=None)


def test_worker_graceful_shutdown_finishes_in_progress_and_releases_unstarted(
    db_session,
    monkeypatch,
):
    import threading
    from app.services import payment_webhook_worker

    now = datetime.now(timezone.utc)
    evt_1 = PaymentWebhookEvent(
        event_id="evt_gs_in_prog_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
        received_at=now - timedelta(seconds=20),
    )
    evt_2 = PaymentWebhookEvent(
        event_id="evt_gs_unstarted_2",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
        received_at=now - timedelta(seconds=10),
    )
    db_session.add_all([evt_1, evt_2])
    db_session.commit()

    stop_event = threading.Event()
    real_process = payment_webhook_worker.process_razorpay_webhook_event

    def _signal_shutdown_mid_processing(db, event_id, payload):
        # Shutdown signal arrives while evt_1 is already in progress.
        stop_event.set()
        return real_process(db=db, event_id=event_id, payload=payload)

    monkeypatch.setattr(
        payment_webhook_worker,
        "process_razorpay_webhook_event",
        _signal_shutdown_mid_processing,
    )

    counts = process_pending_webhook_events(db_session, stop_event=stop_event)
    assert counts == {"claimed": 2, "processed": 0, "ignored": 1, "failed": 0}

    db_session.refresh(evt_1)
    db_session.refresh(evt_2)
    assert evt_1.status == "ignored"
    assert evt_1.lease_token is None
    assert evt_2.status == "pending"
    assert evt_2.lease_token is None
    assert evt_2.locked_until is None

    # Pre-set stop_event prevents claiming any new events
    assert process_pending_webhook_events(db_session, stop_event=stop_event) == {
        "claimed": 0,
        "processed": 0,
        "ignored": 0,
        "failed": 0,
    }


def test_worker_loop_stops_claiming_on_stop_event():
    import threading
    from tests.conftest import TestingSessionLocal

    stop_event = threading.Event()
    t = threading.Thread(
        target=run_webhook_worker_loop,
        kwargs={
            "stop_event": stop_event,
            "poll_interval_seconds": 0.02,
            "lease_renew_interval_seconds": None,
            "session_factory": TestingSessionLocal,
        },
        daemon=True,
    )
    t.start()
    stop_event.set()
    t.join(timeout=1.0)
    assert not t.is_alive()


def test_recover_expired_webhook_leases_requeues_or_exhausts_stuck_events(db_session):
    now = datetime.now(timezone.utc)
    crashed_recoverable = PaymentWebhookEvent(
        event_id="evt_crash_rec_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="processing",
        attempt_count=2,
        locked_until=now - timedelta(minutes=2),
        lease_token="dead-worker-1",
        received_at=now - timedelta(minutes=10),
    )
    crashed_exhausted = PaymentWebhookEvent(
        event_id="evt_crash_exh_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="processing",
        attempt_count=5,
        locked_until=now - timedelta(minutes=2),
        lease_token="dead-worker-2",
        received_at=now - timedelta(minutes=20),
    )
    active_other = PaymentWebhookEvent(
        event_id="evt_crash_active_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="processing",
        attempt_count=0,
        locked_until=now + timedelta(minutes=5),
        lease_token="live-worker-1",
        received_at=now - timedelta(minutes=1),
    )
    db_session.add_all([crashed_recoverable, crashed_exhausted, active_other])
    db_session.commit()

    res = recover_expired_webhook_leases(db_session, max_attempts=5)
    assert res == {"recovered": 1, "exhausted": 1}

    db_session.refresh(crashed_recoverable)
    db_session.refresh(crashed_exhausted)
    db_session.refresh(active_other)

    assert crashed_recoverable.status == "pending"
    assert crashed_recoverable.locked_until is None
    assert crashed_recoverable.lease_token is None

    assert crashed_exhausted.status == "failed"
    assert crashed_exhausted.locked_until is None
    assert crashed_exhausted.lease_token is None
    assert crashed_exhausted.next_retry_at is None

    assert active_other.status == "processing"
    assert active_other.lease_token == "live-worker-1"


def test_worker_exponential_backoff_max_attempts_and_terminal_failure(
    db_session,
    monkeypatch,
):
    assert (
        calculate_retry_delay_seconds(
            1, base_backoff_seconds=30, max_backoff_seconds=100
        )
        == 30
    )
    assert (
        calculate_retry_delay_seconds(
            2, base_backoff_seconds=30, max_backoff_seconds=100
        )
        == 60
    )
    assert (
        calculate_retry_delay_seconds(
            3, base_backoff_seconds=30, max_backoff_seconds=100
        )
        == 100
    )

    event = PaymentWebhookEvent(
        event_id="evt_retry_hardening_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="pending",
        attempt_count=0,
    )
    db_session.add(event)
    db_session.commit()

    def always_fail(db, event_id, payload):
        raise RuntimeError("Simulated gateway outage")

    monkeypatch.setattr(
        "app.services.payment_webhook_worker.process_razorpay_webhook_event",
        always_fail,
    )

    # Attempt 1 -> fails, schedules retry in 30s
    before_1 = datetime.now(timezone.utc)
    counts_1 = process_pending_webhook_events(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=100,
    )
    assert counts_1 == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 1}

    db_session.refresh(event)
    assert event.status == "failed"
    assert event.attempt_count == 1
    assert event.locked_until is None
    assert event.lease_token is None
    assert event.next_retry_at is not None
    delay_1 = (event.next_retry_at.replace(tzinfo=timezone.utc) - before_1).total_seconds()
    assert 25 <= delay_1 <= 35

    # Not due yet -> worker claims nothing
    early_counts = process_pending_webhook_events(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=100,
    )
    assert early_counts["claimed"] == 0

    # Make attempt 2 due -> fails, schedules retry in 60s
    event.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    before_2 = datetime.now(timezone.utc)
    counts_2 = process_pending_webhook_events(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=100,
    )
    assert counts_2 == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 1}

    db_session.refresh(event)
    assert event.status == "failed"
    assert event.attempt_count == 2
    assert event.next_retry_at is not None
    delay_2 = (event.next_retry_at.replace(tzinfo=timezone.utc) - before_2).total_seconds()
    assert 55 <= delay_2 <= 65

    # Make attempt 3 (final) due -> fails terminally, no further retry scheduled
    event.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    counts_3 = process_pending_webhook_events(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=100,
    )
    assert counts_3 == {"claimed": 1, "processed": 0, "ignored": 0, "failed": 1}

    db_session.refresh(event)
    assert event.status == "failed"
    assert event.attempt_count == 3
    assert event.next_retry_at is None
    assert event.locked_until is None
    assert event.lease_token is None
    assert "Simulated gateway outage" in (event.processing_error or "")

    # Subsequent worker run must never reclaim terminally failed event
    counts_4 = process_pending_webhook_events(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=100,
    )
    assert counts_4 == {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}


def test_worker_rejects_invalid_retry_and_batch_parameters(db_session):
    with pytest.raises(ValueError, match="attempt_number"):
        calculate_retry_delay_seconds(0)
    with pytest.raises(ValueError, match="base_backoff_seconds"):
        calculate_retry_delay_seconds(1, base_backoff_seconds=0)
    with pytest.raises(ValueError, match="max_backoff_seconds"):
        calculate_retry_delay_seconds(1, max_backoff_seconds=0)

    with pytest.raises(ValueError, match="batch_size"):
        process_pending_webhook_events(db_session, batch_size=0)
    with pytest.raises(ValueError, match="max_attempts"):
        process_pending_webhook_events(db_session, max_attempts=0)
    with pytest.raises(ValueError, match="lock_ttl_seconds"):
        process_pending_webhook_events(db_session, lock_ttl_seconds=0)
    with pytest.raises(ValueError, match="base_backoff_seconds"):
        process_pending_webhook_events(db_session, base_backoff_seconds=0)
    with pytest.raises(ValueError, match="max_backoff_seconds"):
        process_pending_webhook_events(db_session, max_backoff_seconds=0)
