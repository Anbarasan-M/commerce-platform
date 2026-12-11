from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import uuid

from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.order import Order
from app.models.payment import Payment


def _sign_webhook(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_verify_payment_invalid_razorpay_signature_returns_400(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    auth_headers,
):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "rzp_test_secret")

    owner = create_user(email="paysig@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        business_id=biz.id,
        store_id=store.id,
        cart_id=cart.id,
        order_number="ORD-PAYSIG-1",
        customer_name="Alice",
        customer_email="alice@example.com",
        customer_phone="+919876543210",
        shipping_address={
            "address_line_1": "123 Street",
            "city": "Chennai",
            "state": "TN",
            "postal_code": "600001",
            "country_code": "IN",
        },
        subtotal=Decimal("500.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add(order)
    db_session.flush()

    payment = Payment(
        order_id=order.id,
        business_id=biz.id,
        store_id=store.id,
        payment_number="PAY-SIG-1",
        provider="razorpay",
        provider_order_id="order_sig_1",
        amount=Decimal("500.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()

    resp = client.post(
        f"/businesses/{biz.id}/payments/{payment.id}/verify",
        json={
            "razorpay_payment_id": "pay_sig_1",
            "razorpay_order_id": "order_sig_1",
            "razorpay_signature": "invalid_hmac_signature",
        },
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid payment signature"


def test_webhook_rejects_blank_event_id_and_non_dict_payload(
    client: TestClient,
    monkeypatch,
):
    secret = "test_webhook_secret"
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", secret)

    # Non-dict JSON payload (list)
    list_body = json.dumps(["not", "an", "object"]).encode("utf-8")
    resp_list = client.post(
        "/webhooks/razorpay",
        content=list_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(list_body, secret),
            "x-razorpay-event-id": "evt_list_payload",
        },
    )
    assert resp_list.status_code == 400
    assert resp_list.json()["detail"] == "Invalid webhook payload"

    # Whitespace-only event ID
    valid_body = json.dumps({"event": "order.paid"}).encode("utf-8")
    resp_blank = client.post(
        "/webhooks/razorpay",
        content=valid_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(valid_body, secret),
            "x-razorpay-event-id": "   ",
        },
    )
    assert resp_blank.status_code == 400
    assert resp_blank.json()["detail"] == "Invalid webhook event ID"


def test_webhook_replay_same_event_id_ignored(client: TestClient, monkeypatch):
    secret = "test_webhook_secret"
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", secret)

    body = json.dumps({"event": "order.paid"}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Razorpay-Signature": _sign_webhook(body, secret),
        "x-razorpay-event-id": "evt_replay_check_1",
    }

    first = client.post("/webhooks/razorpay", content=body, headers=headers)
    assert first.status_code == 200
    assert first.json()["message"] == "Webhook accepted for processing"

    replay = client.post("/webhooks/razorpay", content=body, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["message"] == "Duplicate webhook ignored"


def test_refund_authorization_blocks_staff_on_all_refund_endpoints(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    owner = create_user(email="ref_owner@example.com")
    staff = create_user(email="ref_staff@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    db_session.add(
        BusinessMembership(
            user_id=staff.id, business_id=biz.id, role="staff", status="active"
        )
    )
    db_session.commit()

    staff_headers = auth_headers(staff)
    dummy_id = uuid.uuid4()

    assert (
        client.post(
            f"/businesses/{biz.id}/payments/{dummy_id}/refunds",
            json={"reason": "test", "speed_requested": "normal"},
            headers=staff_headers,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/businesses/{biz.id}/refunds/{dummy_id}/submit",
            headers=staff_headers,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/businesses/{biz.id}/refunds/{dummy_id}/sync",
            headers=staff_headers,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/businesses/{biz.id}/returns/{dummy_id}/refund",
            headers=staff_headers,
        ).status_code
        == 403
    )
