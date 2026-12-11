from decimal import Decimal
import hashlib
import hmac
import json
import uuid

from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.payment_webhook_worker import process_pending_webhook_events


_SHIPPING_ADDRESS = {
    "address_line_1": "123 Anna Salai",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postal_code": "600032",
    "country_code": "IN",
}


def _create_eligible_order(
    client: TestClient,
    db_session,
    business,
    store,
    variant,
    quantity: int = 2,
) -> Order:
    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]

    add_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": quantity},
        headers={"X-Cart-Session": session_id},
    )
    assert add_resp.status_code == 200

    checkout_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
            "customer_phone": "+919876543210",
            "shipping_address": _SHIPPING_ADDRESS,
        },
        headers={"X-Cart-Session": session_id},
    )
    assert checkout_resp.status_code == 201
    order_id = uuid.UUID(checkout_resp.json()["id"])
    return db_session.query(Order).filter(Order.id == order_id).first()


def test_initiate_payment_success_and_duplicate_guard(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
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
        product=product, sku="PAY-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order = _create_eligible_order(client, db_session, business, store, variant, quantity=2)
    url = f"/businesses/{business.id}/orders/{order.id}/payments"

    resp = client.post(url, json={"provider": "razorpay"}, headers=auth_headers(owner))
    assert resp.status_code == 200
    data = resp.json()
    assert data["order_id"] == str(order.id)
    assert data["provider"] == "razorpay"
    assert Decimal(data["amount"]) == Decimal("1198.00")
    assert data["currency"] == "INR"
    assert data["status"] == "pending"

    dup = client.post(url, json={"provider": "razorpay"}, headers=auth_headers(owner))
    assert dup.status_code == 400
    assert dup.json()["detail"] == "An active payment attempt already exists"


def test_initiate_payment_ineligible_orders_return_400(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, sku="PAY-INELIG", status="active")
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=0)
    )
    db_session.commit()

    # Cancelled order
    cancelled_order = _create_eligible_order(client, db_session, business, store, variant)
    cancelled_order.status = "cancelled"
    db_session.commit()
    resp_cancelled = client.post(
        f"/businesses/{business.id}/orders/{cancelled_order.id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    )
    assert resp_cancelled.status_code == 400
    assert resp_cancelled.json()["detail"] == "Cannot pay for a cancelled order"

    # Shipped order
    shipped_order = _create_eligible_order(client, db_session, business, store, variant)
    shipped_order.status = "shipped"
    db_session.commit()
    resp_shipped = client.post(
        f"/businesses/{business.id}/orders/{shipped_order.id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    )
    assert resp_shipped.status_code == 400
    assert (
        resp_shipped.json()["detail"]
        == "Cannot initiate payment for an already shipped order"
    )

    # Already paid order
    paid_order = _create_eligible_order(client, db_session, business, store, variant)
    paid_order.payment_status = "paid"
    db_session.commit()
    resp_paid = client.post(
        f"/businesses/{business.id}/orders/{paid_order.id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    )
    assert resp_paid.status_code == 400
    assert resp_paid.json()["detail"] == "Order has already been paid"


def test_create_razorpay_order_success_and_status_guard(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    auth_headers,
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
        product=product, sku="RZP-ORD", price=Decimal("250.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order = _create_eligible_order(client, db_session, business, store, variant, quantity=2)
    payment_id = client.post(
        f"/businesses/{business.id}/orders/{order.id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    ).json()["id"]

    class _FakeOrderApi:
        def create(self, data):
            assert data["amount"] == 50000
            assert data["currency"] == "INR"
            return {"id": "order_rzp_mock_123", "amount": 50000, "currency": "INR", "status": "created"}

    class _FakeClient:
        order = _FakeOrderApi()

    monkeypatch.setattr("app.services.payment_service.get_razorpay_client", lambda: _FakeClient())
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_mock_key")

    gw_url = f"/businesses/{business.id}/payments/{payment_id}/razorpay-order"
    resp = client.post(gw_url, headers=auth_headers(owner))
    assert resp.status_code == 200
    body = resp.json()
    assert body["razorpay_key_id"] == "rzp_test_mock_key"
    assert body["razorpay_order_id"] == "order_rzp_mock_123"
    assert body["amount"] == 50000
    assert body["currency"] == "INR"

    # Calling again when status is already "initiated" returns 400
    repeat = client.post(gw_url, headers=auth_headers(owner))
    assert repeat.status_code == 400
    assert repeat.json()["detail"] == "Only pending payments can be initiated"


def test_verify_payment_captured_updates_payment_and_order(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="VER-1", price=Decimal("400.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order = _create_eligible_order(client, db_session, business, store, variant, quantity=1)
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-TEST-001",
        provider="razorpay",
        provider_order_id="order_rzp_ver_1",
        amount=Decimal("400.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_rzp_ver_1",
            "amount": 40000,
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        },
    )

    verify_url = f"/businesses/{business.id}/payments/{payment.id}/verify"
    payload = {
        "razorpay_payment_id": "pay_rzp_ver_1",
        "razorpay_order_id": "order_rzp_ver_1",
        "razorpay_signature": "valid_sig",
    }

    resp = client.post(verify_url, json=payload, headers=auth_headers(staff))
    assert resp.status_code == 200
    assert resp.json()["status"] == "captured"

    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "captured"
    assert payment.provider_payment_id == "pay_rzp_ver_1"
    assert payment.payment_method == "upi"
    assert order.payment_status == "paid"

    # Idempotent repeat with same razorpay_payment_id succeeds
    repeat = client.post(verify_url, json=payload, headers=auth_headers(staff))
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "captured"

    # Repeat with a different razorpay_payment_id fails
    conflict = client.post(
        verify_url,
        json={**payload, "razorpay_payment_id": "pay_other"},
        headers=auth_headers(staff),
    )
    assert conflict.status_code == 400
    assert conflict.json()["detail"] == "Another payment has already been captured"


def test_verify_payment_mismatch_and_failed_gateway_status(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    auth_headers,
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
        product=product, sku="VER-ERR", price=Decimal("300.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order = _create_eligible_order(client, db_session, business, store, variant, quantity=1)
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-TEST-002",
        provider="razorpay",
        provider_order_id="order_rzp_err_1",
        amount=Decimal("300.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)

    verify_url = f"/businesses/{business.id}/payments/{payment.id}/verify"

    # Order ID mismatch
    mismatch = client.post(
        verify_url,
        json={
            "razorpay_payment_id": "pay_1",
            "razorpay_order_id": "wrong_order",
            "razorpay_signature": "sig",
        },
        headers=auth_headers(owner),
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["detail"] == "Razorpay order ID mismatch"

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_rzp_err_1",
            "amount": 30000,
            "currency": "INR",
            "status": "failed",
            "error_description": "Insufficient funds",
        },
    )

    failed_resp = client.post(
        verify_url,
        json={
            "razorpay_payment_id": "pay_fail_1",
            "razorpay_order_id": "order_rzp_err_1",
            "razorpay_signature": "sig",
        },
        headers=auth_headers(owner),
    )
    assert failed_resp.status_code == 200
    assert failed_resp.json()["status"] == "failed"

    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.failure_reason == "Insufficient funds"
    assert order.payment_status == "unpaid"


def test_payment_auth_guards(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    url = f"/businesses/{business.id}/orders/{uuid.uuid4()}/payments"

    assert client.post(url, json={"provider": "razorpay"}).status_code == 401
    assert (
        client.post(
            url, json={"provider": "razorpay"}, headers=auth_headers(outsider)
        ).status_code
        == 403
    )


def test_checkout_to_payment_capture_webhook_lifecycle(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # 1. Create business, store, product, variant, and inventory.
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="LIFE-1", price=Decimal("599.00"), status="active"
    )
    inventory = Inventory(
        variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0
    )
    db_session.add(inventory)
    db_session.commit()

    # 2. Create a cart and add a product.
    cart_resp = client.post(f"/businesses/{business.id}/stores/{store.id}/carts")
    assert cart_resp.status_code == 201
    session_id = cart_resp.json()["session_id"]

    add_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": 2},
        headers={"X-Cart-Session": session_id},
    )
    assert add_resp.status_code == 200

    # 3. Checkout and create an order.
    checkout_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
            "customer_phone": "+919876543210",
            "shipping_address": _SHIPPING_ADDRESS,
        },
        headers={"X-Cart-Session": session_id},
    )
    assert checkout_resp.status_code == 201
    order_id = uuid.UUID(checkout_resp.json()["id"])

    # 4. Initiate a Razorpay payment through the API.
    init_resp = client.post(
        f"/businesses/{business.id}/orders/{order_id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    )
    assert init_resp.status_code == 200
    payment_id = uuid.UUID(init_resp.json()["id"])
    assert init_resp.json()["status"] == "pending"

    # 5. Create a Razorpay order using a mocked gateway.
    class _FakeOrderApi:
        def create(self, data):
            assert data["amount"] == 119800
            assert data["currency"] == "INR"
            return {
                "id": "order_rzp_lifecycle_123",
                "amount": 119800,
                "currency": "INR",
                "status": "created",
            }

    class _FakeClient:
        order = _FakeOrderApi()

    monkeypatch.setattr(
        "app.services.payment_service.get_razorpay_client", lambda: _FakeClient()
    )
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_lifecycle_key")

    gw_resp = client.post(
        f"/businesses/{business.id}/payments/{payment_id}/razorpay-order",
        headers=auth_headers(owner),
    )
    assert gw_resp.status_code == 200
    assert gw_resp.json()["razorpay_order_id"] == "order_rzp_lifecycle_123"

    # 6. Send a correctly signed payment.captured webhook.
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "lifecycle_secret")
    webhook_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_rzp_lifecycle_123",
                    "order_id": "order_rzp_lifecycle_123",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                    "method": "upi",
                }
            }
        },
    }
    raw_body = json.dumps(webhook_payload, separators=(",", ":"))
    signature = hmac.new(
        b"lifecycle_secret",
        raw_body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    wh_resp = client.post(
        "/webhooks/razorpay",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
            "x-razorpay-event-id": "evt_lifecycle_capture_001",
        },
    )
    assert wh_resp.status_code == 200
    assert wh_resp.json()["message"] == "Webhook accepted for processing"
    assert wh_resp.json()["status"] == "pending"

    counts = process_pending_webhook_events(db_session)
    assert counts["processed"] == 1

    # 7. Verify the final database state.
    db_session.expire_all()
    order = db_session.get(Order, order_id)
    payment = db_session.get(Payment, payment_id)
    cart = db_session.query(Cart).filter(Cart.session_id == uuid.UUID(session_id)).one()
    webhook_event = (
        db_session.query(PaymentWebhookEvent)
        .filter(PaymentWebhookEvent.event_id == "evt_lifecycle_capture_001")
        .one()
    )
    db_session.refresh(inventory)

    assert payment.status == "captured"
    assert payment.provider_order_id == "order_rzp_lifecycle_123"
    assert payment.provider_payment_id == "pay_rzp_lifecycle_123"
    assert payment.payment_method == "upi"
    assert payment.failure_reason is None
    assert order.payment_status == "paid"
    assert order.status == "pending"
    assert cart.status == "converted"
    assert inventory.quantity_on_hand == 10
    assert inventory.reserved_quantity == 2
    assert webhook_event.status == "processed"
    assert webhook_event.event_type == "payment.captured"


def test_list_business_payments_pagination_filtering_and_sorting(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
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
        product=product, sku="PAY-PAG-1", price=Decimal("100.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=0)
    )
    db_session.commit()

    order_1 = _create_eligible_order(client, db_session, business, store, variant, quantity=1)
    order_2 = _create_eligible_order(client, db_session, business, store, variant, quantity=3)

    p1 = Payment(
        order_id=order_1.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-LIST-1",
        provider="razorpay",
        amount=Decimal("100.00"),
        currency="INR",
        status="captured",
    )
    p2 = Payment(
        order_id=order_2.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-LIST-2",
        provider="razorpay",
        amount=Decimal("300.00"),
        currency="INR",
        status="failed",
    )
    p3 = Payment(
        order_id=order_2.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-LIST-3",
        provider="cod",
        amount=Decimal("200.00"),
        currency="INR",
        status="captured",
    )
    db_session.add_all([p1, p2, p3])
    db_session.commit()

    # Pagination
    resp = client.get(
        f"/businesses/{business.id}/payments?page=1&page_size=2",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert resp.json()["total"] == 3
    assert resp.json()["total_pages"] == 2
    assert len(resp.json()["items"]) == 2

    # Filter by status=captured & provider=razorpay
    filt = client.get(
        f"/businesses/{business.id}/payments?status=captured&provider=razorpay",
        headers=auth_headers(owner),
    )
    assert filt.status_code == 200
    assert filt.json()["total"] == 1
    assert filt.json()["items"][0]["payment_number"] == "PAY-LIST-1"

    # Sort by amount desc
    sorted_resp = client.get(
        f"/businesses/{business.id}/payments?sort_by=amount&sort_order=desc",
        headers=auth_headers(owner),
    )
    assert sorted_resp.status_code == 200
    assert [Decimal(i["amount"]) for i in sorted_resp.json()["items"]] == [
        Decimal("300.00"),
        Decimal("200.00"),
        Decimal("100.00"),
    ]
