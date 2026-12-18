from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import hmac
import json
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services.commission_service import (
    set_platform_default_commission_rate,
    set_seller_commission_override,
)
from app.services.ledger_service import get_seller_balance
from app.services.payment_reconciliation_service import reconcile_payment
from app.services.payment_service import verify_marketplace_payment
from app.services.payment_webhook_service import enqueue_razorpay_webhook
from app.services.payment_webhook_worker import process_pending_webhook_events


def _setup_approved_seller(
    client: TestClient,
    db_session,
    *,
    user: User,
    auth_headers,
    name: str,
    slug: str,
    price: str,
    stock: int = 10,
):
    headers = auth_headers(user)
    biz_id = client.post(
        "/businesses/",
        json={
            "name": f"{name} Biz",
            "slug": f"{slug}-biz-{uuid.uuid4().hex[:6]}",
            "business_type": "retail",
        },
        headers=headers,
    ).json()["id"]
    biz = db_session.query(Business).filter(Business.id == uuid.UUID(biz_id)).first()
    biz.approval_status = "approved"
    db_session.commit()

    store_id = client.post(
        f"/businesses/{biz_id}/stores",
        json={"name": f"{name} Store", "slug": f"{slug}-store-{uuid.uuid4().hex[:6]}"},
        headers=headers,
    ).json()["id"]

    prod_id = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products",
        json={"name": name, "slug": f"{slug}-{uuid.uuid4().hex[:6]}"},
        headers=headers,
    ).json()["id"]
    prod = db_session.query(Product).filter(Product.id == uuid.UUID(prod_id)).first()
    prod.status = "active"
    db_session.commit()

    var_id = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants",
        json={
            "name": "Default",
            "sku": f"SKU-{slug.upper()}-{uuid.uuid4().hex[:4]}",
            "price": price,
            "attributes": {},
        },
        headers=headers,
    ).json()["id"]

    client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants/{var_id}/inventory/adjustments",
        json={"quantity_change": stock, "reason": "Initial"},
        headers=headers,
    )
    return {
        "business_id": biz_id,
        "store_id": store_id,
        "variant_id": var_id,
    }


def _sign_webhook(raw_body: bytes, secret: str = "test_webhook_secret") -> str:
    return hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()


class _FakeRazorpayOrderAPI:
    def __init__(self, rzp_order_id: str = "order_mp_rzp_1"):
        self.rzp_order_id = rzp_order_id

    def create(self, data: dict):
        return {
            "id": self.rzp_order_id,
            "amount": data["amount"],
            "currency": data["currency"],
            "status": "created",
        }


class _FakeRazorpayClient:
    def __init__(self, rzp_order_id: str = "order_mp_rzp_1"):
        self.order = _FakeRazorpayOrderAPI(rzp_order_id)


def test_single_payment_for_multiple_seller_orders_with_commission_and_ledger(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    admin = create_marketplace_admin(email="mp_pay_admin@example.com")
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )

    seller_a = create_user(email="mp_pay_sa@example.com")
    seller_b = create_user(email="mp_pay_sb@example.com")
    seller_c = create_user(email="mp_pay_sc@example.com")

    pa = _setup_approved_seller(
        client, db_session, user=seller_a, auth_headers=auth_headers,
        name="Indoor Plant", slug="mp-plant", price="500.00",
    )
    pb = _setup_approved_seller(
        client, db_session, user=seller_b, auth_headers=auth_headers,
        name="Laptop", slug="mp-laptop", price="50000.00",
    )
    pc = _setup_approved_seller(
        client, db_session, user=seller_c, auth_headers=auth_headers,
        name="Shirt", slug="mp-shirt", price="1000.00",
    )
    # Seller B gets 5% override
    set_seller_commission_override(
        db_session,
        business_id=uuid.UUID(pb["business_id"]),
        rate=Decimal("0.0500"),
        actor_user=admin,
    )

    # Registered customer registers & checks out
    client.post(
        "/auth/register",
        json={
            "first_name": "Customer",
            "email": "mp.cust@example.com",
            "password": "StrongPassword123!",
        },
    )
    cust_token = client.post(
        "/auth/login",
        json={"email": "mp.cust@example.com", "password": "StrongPassword123!"},
    ).json()["access_token"]
    cust_headers = {"Authorization": f"Bearer {cust_token}"}

    cart_sess = client.post("/marketplace/carts/", headers=cust_headers).json()["session_id"]
    for vid in (pa["variant_id"], pb["variant_id"], pc["variant_id"]):
        client.post(
            "/marketplace/carts/items",
            json={"variant_id": vid, "quantity": 1},
            headers={**cust_headers, "X-Cart-Session": cart_sess},
        )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json={
            "customer_name": "Customer One",
            "customer_email": "mp.cust@example.com",
            "customer_phone": "+919876543210",
            "shipping_address": {
                "address_line_1": "123 MG Rd",
                "city": "BLR",
                "state": "KA",
                "postal_code": "560001",
                "country_code": "IN",
            },
        },
        headers={**cust_headers, "X-Cart-Session": cart_sess},
    ).json()
    order_id = order_data["id"]

    # Another customer cannot initiate or view payments on this order
    client.post(
        "/auth/register",
        json={
            "first_name": "Other",
            "email": "mp.other@example.com",
            "password": "StrongPassword123!",
        },
    )
    other_token = client.post(
        "/auth/login",
        json={"email": "mp.other@example.com", "password": "StrongPassword123!"},
    ).json()["access_token"]
    other_headers = {"Authorization": f"Bearer {other_token}"}
    assert (
        client.post(
            f"/marketplace/orders/{order_id}/payments",
            json={"provider": "razorpay"},
            headers=other_headers,
        ).status_code
        == 404
    )

    # Customer initiates payment -> Razorpay order -> verifies payment (with fee = ₹103.00 = 10300 paise)
    pay_resp = client.post(
        f"/marketplace/orders/{order_id}/payments",
        json={"provider": "razorpay"},
        headers=cust_headers,
    )
    assert pay_resp.status_code == 201
    pay_data = pay_resp.json()
    assert Decimal(pay_data["amount"]) == Decimal("51500.00")
    assert pay_data["business_id"] is None
    payment_id = pay_data["id"]

    monkeypatch.setattr(
        "app.services.payment_service.get_razorpay_client",
        lambda: _FakeRazorpayClient("order_mp_rzp_1"),
    )
    rzp_resp = client.post(
        f"/marketplace/payments/{payment_id}/razorpay-order",
        headers=cust_headers,
    )
    assert rzp_resp.status_code == 200
    assert rzp_resp.json()["amount"] == 5150000

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_mp_rzp_1",
            "amount": 5150000,
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
            "fee": 10300,  # ₹103.00 gateway fee
        },
    )

    verify_resp = client.post(
        f"/marketplace/payments/{payment_id}/verify",
        json={
            "razorpay_payment_id": "pay_mp_1",
            "razorpay_order_id": "order_mp_rzp_1",
            "razorpay_signature": "valid_sig",
        },
        headers=cust_headers,
    )
    assert verify_resp.status_code == 200
    assert verify_resp.json()["status"] == "captured"

    # Order payment_status == paid, while fulfillment status stays pending & refund_status == none
    order_detail = client.get(
        f"/marketplace/orders/{order_id}", headers=cust_headers
    ).json()
    assert order_detail["payment_status"] == "paid"
    assert order_detail["status"] == "pending"
    assert order_detail["refund_status"] == "none"

    # Verify Seller balances & gateway fee allocation sum == 103.00
    bal_a = get_seller_balance(db_session, business_id=uuid.UUID(pa["business_id"]))
    bal_b = get_seller_balance(db_session, business_id=uuid.UUID(pb["business_id"]))
    bal_c = get_seller_balance(db_session, business_id=uuid.UUID(pc["business_id"]))

    assert bal_a["breakdown"]["gross_earning"] == Decimal("500.00")
    assert bal_a["breakdown"]["marketplace_commission"] == Decimal("-50.00")  # 10%
    assert bal_b["breakdown"]["gross_earning"] == Decimal("50000.00")
    assert bal_b["breakdown"]["marketplace_commission"] == Decimal("-2500.00")  # 5% override
    assert bal_c["breakdown"]["gross_earning"] == Decimal("1000.00")
    assert bal_c["breakdown"]["marketplace_commission"] == Decimal("-100.00")  # 10%

    total_gw_allocated = (
        bal_a["breakdown"]["gateway_fee"]
        + bal_b["breakdown"]["gateway_fee"]
        + bal_c["breakdown"]["gateway_fee"]
    )
    assert total_gw_allocated == Decimal("-103.00")

    # Seller A cannot see marketplace payments in /businesses/{id}/payments
    sa_payments = client.get(
        f"/businesses/{pa['business_id']}/payments",
        headers=auth_headers(seller_a),
    ).json()
    assert sa_payments["total"] == 0

    # Duplicate webhook delivery posts zero duplicate ledger entries
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")
    wh_body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_mp_1",
                        "order_id": "order_mp_rzp_1",
                        "amount": 5150000,
                        "currency": "INR",
                        "status": "captured",
                        "method": "upi",
                        "fee": 10300,
                    }
                }
            },
        }
    ).encode("utf-8")
    for idx in range(2):
        wh_resp = client.post(
            "/webhooks/razorpay",
            content=wh_body,
            headers={
                "Content-Type": "application/json",
                "X-Razorpay-Signature": _sign_webhook(wh_body),
                "x-razorpay-event-id": "evt_mp_dup_1",  # duplicate event ID
            },
        )
        assert wh_resp.status_code == 200
    process_pending_webhook_events(db_session)

    ledger_count = (
        db_session.query(SellerLedgerEntry)
        .filter(SellerLedgerEntry.payment_id == uuid.UUID(payment_id))
        .count()
    )
    assert ledger_count == 9  # 3 entries (gross, comm, gw_fee) * 3 sellers


def test_guest_payment_amount_currency_mismatch_and_gateway_timeout_retry(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    admin = create_marketplace_admin(email="gt_admin@example.com")
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )
    seller = create_user(email="gt_seller@example.com")
    item = _setup_approved_seller(
        client, db_session, user=seller, auth_headers=auth_headers,
        name="Guest Item", slug="guest-pay-item", price="750.00",
    )

    cart_sess = client.post("/marketplace/carts/").json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": item["variant_id"], "quantity": 1},
        headers={"X-Cart-Session": cart_sess},
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json={
            "customer_name": "Guest Buyer",
            "customer_email": "guest.pay@example.com",
            "customer_phone": "+919999999999",
            "shipping_address": {
                "address_line_1": "123 St",
                "city": "Chennai",
                "state": "TN",
                "postal_code": "600001",
                "country_code": "IN",
            },
        },
        headers={"X-Cart-Session": cart_sess},
    ).json()
    order_num = order_data["order_number"]

    # Wrong guest email rejected (404)
    assert (
        client.post(
            f"/marketplace/orders/guest/{order_num}/payments",
            json={"provider": "razorpay", "customer_email": "wrong@example.com"},
        ).status_code
        == 404
    )

    pay = client.post(
        f"/marketplace/orders/guest/{order_num}/payments",
        json={"provider": "razorpay", "customer_email": "guest.pay@example.com"},
    )
    assert pay.status_code == 201
    payment_id = pay.json()["id"]

    # Simulate gateway timeout during razorpay-order -> payment stays pending, retry succeeds
    def _timeout_client():
        raise TimeoutError("Razorpay timeout")

    monkeypatch.setattr("app.services.payment_service.get_razorpay_client", _timeout_client)
    with pytest.raises(TimeoutError):
        client.post(
            f"/marketplace/payments/{payment_id}/guest-razorpay-order",
            json={"order_number": order_num, "customer_email": "guest.pay@example.com"},
        )

    payment_obj = db_session.query(Payment).filter(Payment.id == uuid.UUID(payment_id)).first()
    assert payment_obj.status == "pending"

    monkeypatch.setattr(
        "app.services.payment_service.get_razorpay_client",
        lambda: _FakeRazorpayClient("order_guest_rzp_1"),
    )
    assert (
        client.post(
            f"/marketplace/payments/{payment_id}/guest-razorpay-order",
            json={"order_number": order_num, "customer_email": "guest.pay@example.com"},
        ).status_code
        == 200
    )

    # Incorrect amount rejected without marking order paid or posting ledger
    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: {
            "id": pid,
            "order_id": "order_guest_rzp_1",
            "amount": 100,  # tampered amount
            "currency": "INR",
            "status": "captured",
        },
    )
    bad_amt = client.post(
        f"/marketplace/payments/{payment_id}/guest-verify",
        json={
            "order_number": order_num,
            "customer_email": "guest.pay@example.com",
            "razorpay_payment_id": "pay_guest_bad",
            "razorpay_order_id": "order_guest_rzp_1",
            "razorpay_signature": "sig",
        },
    )
    assert bad_amt.status_code == 400
    assert "amount mismatch" in bad_amt.json()["detail"].lower()

    # Incorrect currency rejected
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: {
            "id": pid,
            "order_id": "order_guest_rzp_1",
            "amount": 75000,
            "currency": "USD",
            "status": "captured",
        },
    )
    bad_curr = client.post(
        f"/marketplace/payments/{payment_id}/guest-verify",
        json={
            "order_number": order_num,
            "customer_email": "guest.pay@example.com",
            "razorpay_payment_id": "pay_guest_bad2",
            "razorpay_order_id": "order_guest_rzp_1",
            "razorpay_signature": "sig",
        },
    )
    assert bad_curr.status_code == 400
    assert "currency mismatch" in bad_curr.json()["detail"].lower()

    # Valid verification succeeds
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: {
            "id": pid,
            "order_id": "order_guest_rzp_1",
            "amount": 75000,
            "currency": "INR",
            "status": "captured",
            "method": "card",
            "captured": True,
        },
    )
    ok = client.post(
        f"/marketplace/payments/{payment_id}/guest-verify",
        json={
            "order_number": order_num,
            "customer_email": "guest.pay@example.com",
            "razorpay_payment_id": "pay_guest_ok",
            "razorpay_order_id": "order_guest_rzp_1",
            "razorpay_signature": "sig",
        },
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "captured"


def test_payment_failure_with_multiple_attempts_and_sequential_retry(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    admin = create_marketplace_admin(email="pf_admin@example.com")
    set_platform_default_commission_rate(
        db_session, rate=Decimal("0.1000"), actor_user=admin
    )
    seller = create_user(email="pf_seller@example.com")
    item = _setup_approved_seller(
        client, db_session, user=seller, auth_headers=auth_headers,
        name="Retry Item", slug="retry-item", price="400.00", stock=5,
    )

    cart_sess = client.post("/marketplace/carts/").json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": item["variant_id"], "quantity": 2},
        headers={"X-Cart-Session": cart_sess},
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json={
            "customer_name": "Guest Retry",
            "customer_email": "retry.guest@example.com",
            "customer_phone": "+919999999999",
            "shipping_address": {
                "address_line_1": "123 St",
                "city": "Chennai",
                "state": "TN",
                "postal_code": "600001",
                "country_code": "IN",
            },
        },
        headers={"X-Cart-Session": cart_sess},
    ).json()
    order_num = order_data["order_number"]
    order_uuid = uuid.UUID(order_data["id"])

    # Attempt 1 initiated
    p1_id = client.post(
        f"/marketplace/orders/guest/{order_num}/payments",
        json={"provider": "razorpay", "customer_email": "retry.guest@example.com"},
    ).json()["id"]
    monkeypatch.setattr(
        "app.services.payment_service.get_razorpay_client",
        lambda: _FakeRazorpayClient("order_retry_1"),
    )
    client.post(
        f"/marketplace/payments/{p1_id}/guest-razorpay-order",
        json={"order_number": order_num, "customer_email": "retry.guest@example.com"},
    )

    # Case A: Attempt 2 already exists/initiated alongside Attempt 1 -> Attempt 1 fails via webhook -> reservation NOT released!
    p2_extra = Payment(
        order_id=order_uuid,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-EX-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id="order_retry_2",
        amount=Decimal("800.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(p2_extra)
    db_session.commit()

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")
    fail_body = json.dumps(
        {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_retry_fail_1",
                        "order_id": "order_retry_1",
                        "amount": 80000,
                        "currency": "INR",
                        "status": "failed",
                        "error_description": "Bank declined",
                    }
                }
            },
        }
    ).encode("utf-8")
    client.post(
        "/webhooks/razorpay",
        content=fail_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(fail_body),
            "x-razorpay-event-id": "evt_retry_fail_1",
        },
    )
    process_pending_webhook_events(db_session)

    inv = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(item["variant_id"]))
        .first()
    )
    assert inv.reserved_quantity == 2  # NOT released because p2_extra exists!

    # Case B: Now p2_extra also fails (no other valid payment left) -> reservation IS released!
    fail_body_2 = json.dumps(
        {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_retry_fail_2",
                        "order_id": "order_retry_2",
                        "amount": 80000,
                        "currency": "INR",
                        "status": "failed",
                        "error_description": "Timeout",
                    }
                }
            },
        }
    ).encode("utf-8")
    client.post(
        "/webhooks/razorpay",
        content=fail_body_2,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign_webhook(fail_body_2),
            "x-razorpay-event-id": "evt_retry_fail_2",
        },
    )
    process_pending_webhook_events(db_session)

    db_session.expire_all()
    inv = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(item["variant_id"]))
        .first()
    )
    assert inv.reserved_quantity == 0

    # Sequential retry: customer initiates Attempt 3 -> reservation re-acquired!
    p3 = client.post(
        f"/marketplace/orders/guest/{order_num}/payments",
        json={"provider": "razorpay", "customer_email": "retry.guest@example.com"},
    )
    assert p3.status_code == 201
    inv = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(item["variant_id"]))
        .first()
    )
    assert inv.reserved_quantity == 2


def test_postgres_concurrent_verification_webhook_and_reconciliation_idempotency(
    monkeypatch,
):
    pg_engine = create_engine(settings.DATABASE_URL)
    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    setup_db = SessionLocal()

    try:
        admin = User(
            first_name="PG",
            last_name="Admin",
            email=f"pg-adm-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="h",
            is_active=True,
        )
        seller_u = User(
            first_name="PG",
            last_name="Seller",
            email=f"pg-sel-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="h",
            is_active=True,
        )
        setup_db.add_all([admin, seller_u])
        setup_db.flush()
        setup_db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
        setup_db.flush()

        # Ensure an active platform default commission rule exists on PostgreSQL
        existing_default = setup_db.execute(
            select(CommissionRule).where(
                CommissionRule.business_id.is_(None),
                CommissionRule.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if existing_default is None:
            setup_db.add(
                CommissionRule(
                    business_id=None,
                    rate=Decimal("0.1000"),
                    is_active=True,
                    created_by_user_id=admin.id,
                )
            )
            setup_db.flush()

        biz1 = Business(
            name="PG Biz 1",
            slug=f"pg-b1-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        biz2 = Business(
            name="PG Biz 2",
            slug=f"pg-b2-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        setup_db.add_all([biz1, biz2])
        setup_db.flush()

        s1 = Store(
            business_id=biz1.id,
            name="S1",
            slug=f"pg-s1-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        s2 = Store(
            business_id=biz2.id,
            name="S2",
            slug=f"pg-s2-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        cart = Cart(
            business_id=None,
            store_id=None,
            session_id=uuid.uuid4(),
            status="converted",
            expires_at=pytest.importorskip("datetime").datetime.now(
                pytest.importorskip("datetime").timezone.utc
            ),
        )
        setup_db.add_all([s1, s2, cart])
        setup_db.flush()

        order = Order(
            order_number=f"ORD-PG-{uuid.uuid4().hex[:8].upper()}",
            business_id=None,
            store_id=None,
            cart_id=cart.id,
            customer_name="PG Buyer",
            customer_email="pg.buyer@example.com",
            customer_phone="+919999999999",
            shipping_address={"address_line_1": "MG Rd", "city": "BLR", "state": "KA", "postal_code": "560001", "country_code": "IN"},
            currency="INR",
            subtotal=Decimal("1500.00"),
            total_amount=Decimal("1500.00"),
            status="pending",
            payment_status="unpaid",
            refund_status="none",
        )
        setup_db.add(order)
        setup_db.flush()

        so1 = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-PG1-{uuid.uuid4().hex[:6].upper()}",
            business_id=biz1.id,
            store_id=s1.id,
            currency="INR",
            subtotal=Decimal("500.00"),
            total_amount=Decimal("500.00"),
        )
        so2 = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-PG2-{uuid.uuid4().hex[:6].upper()}",
            business_id=biz2.id,
            store_id=s2.id,
            currency="INR",
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
        )
        rzp_order_id = f"order_pg_race_{uuid.uuid4().hex[:8]}"
        rzp_pay_id = f"pay_pg_race_{uuid.uuid4().hex[:8]}"
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-PG-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=rzp_order_id,
            amount=Decimal("1500.00"),
            currency="INR",
            status="initiated",
        )
        setup_db.add_all([so1, so2, payment])
        setup_db.flush()

        wh_event_id = f"evt_pg_race_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            setup_db,
            event_id=wh_event_id,
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": rzp_pay_id,
                            "order_id": rzp_order_id,
                            "amount": 150000,
                            "currency": "INR",
                            "status": "captured",
                            "method": "upi",
                            "fee": 3000,
                        }
                    }
                },
            },
        )
        payment_id = payment.id
        order_id = order.id
    finally:
        setup_db.close()

    gw_payload = {
        "id": rzp_pay_id,
        "order_id": rzp_order_id,
        "amount": 150000,
        "currency": "INR",
        "status": "captured",
        "method": "upi",
        "captured": True,
        "fee": 3000,
    }
    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: gw_payload,
    )
    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda pid: gw_payload,
    )
    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        lambda oid: {"items": [gw_payload]},
    )

    def _run_verify():
        s = SessionLocal()
        try:
            verify_marketplace_payment(
                s,
                payment_id=payment_id,
                razorpay_payment_id=rzp_pay_id,
                razorpay_order_id=rzp_order_id,
                razorpay_signature="sig",
                guest_order_number=order.order_number,
                guest_email="pg.buyer@example.com",
            )
            return "verify_ok"
        finally:
            s.close()

    def _run_webhook():
        s = SessionLocal()
        try:
            process_pending_webhook_events(s, batch_size=10)
            return "webhook_ok"
        finally:
            s.close()

    def _run_reconcile():
        s = SessionLocal()
        try:
            reconcile_payment(s, payment_id)
            s.commit()
            return "reconcile_ok"
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_run_verify)
        f2 = pool.submit(_run_webhook)
        f3 = pool.submit(_run_reconcile)
        assert f1.result() == "verify_ok"
        assert f2.result() == "webhook_ok"
        assert f3.result() == "reconcile_ok"

    verify_db = SessionLocal()
    try:
        pay_final = verify_db.get(Payment, payment_id)
        order_final = verify_db.get(Order, order_id)
        wh_final = (
            verify_db.execute(
                select(PaymentWebhookEvent).where(
                    PaymentWebhookEvent.event_id == wh_event_id
                )
            )
            .scalar_one()
        )
        assert pay_final.status == "captured"
        assert order_final.payment_status == "paid"
        assert wh_final.status == "processed"

        entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == payment_id
                )
            )
            .scalars()
            .all()
        )
        # Exactly 3 entries per SellerOrder (gross, commission, gateway_fee) * 2 = 6 entries total
        assert len(entries) == 6
    finally:
        verify_db.close()
        pg_engine.dispose()
