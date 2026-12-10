import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.core.config import settings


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

    # This test assumes the payment referenced by the payload
    # does not exist in the test database.
    assert response.status_code == 400
    assert response.json()["detail"] == "Payment record not found"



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
    assert resp.json()["message"] == "Webhook processed successfully"

    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "captured"
    assert payment.provider_payment_id == "pay_wh_cap_1"
    assert payment.payment_method == "upi"
    assert order.payment_status == "paid"

    # Duplicate event_id is ignored idempotently
    dup = client.post("/webhooks/razorpay", content=raw_body, headers=headers)
    assert dup.status_code == 200
    assert dup.json()["message"] == "Duplicate webhook ignored"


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
    assert bad_resp.status_code == 400
    assert bad_resp.json()["detail"] == "Payment amount mismatch"

    # payment.failed -> 200 and marks payment failed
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
    assert proc_resp.json()["payment_status"] == "partially_refunded"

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
    assert conflict_resp.json()["message"] == "Conflicting terminal refund event ignored"
    assert conflict_resp.json()["reconciliation_required"] is True
