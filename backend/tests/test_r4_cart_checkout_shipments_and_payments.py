from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import threading
from types import SimpleNamespace
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.rate_limit import reset_rate_limiters
from app.models.business import Business
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.checkout_idempotency import CheckoutIdempotencyKey
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem, ShipmentTrackingEvent
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services.marketplace_order_service import checkout_marketplace_cart
from app.services.payment_service import resume_or_initiate_marketplace_payment
from tests.pg_isolation import ephemeral_pg_session_factory

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _make_customer_user(db_session, create_user):
    user = create_user()
    db_session.add(UserRole(user_id=user.id, role="CUSTOMER"))
    db_session.commit()
    db_session.refresh(user)
    return user


def _shipping_payload(email: str = "buyer@example.com", name: str = "Ada Buyer") -> dict:
    return {
        "customer_name": name,
        "customer_email": email,
        "customer_phone": "+919876543210",
        "shipping_address": {
            "address_line_1": "42 Market Road",
            "address_line_2": "Floor 2",
            "city": "Bengaluru",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
    }


def _set_inventory(db, variant: ProductVariant, qty: int, reserved: int = 0) -> Inventory:
    inv = Inventory(
        variant_id=variant.id,
        quantity_on_hand=qty,
        reserved_quantity=reserved,
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv


def _create_checkout_order(client, headers, session_id, email="buyer@example.com", idem_key=None):
    hdrs = {"X-Cart-Session": session_id, **headers}
    if idem_key is not None:
        hdrs["Idempotency-Key"] = idem_key
    return client.post(
        "/marketplace/carts/checkout",
        json=_shipping_payload(email=email),
        headers=hdrs,
    )


def _setup_two_sellers(db_session, create_user, create_business_with_membership, create_store, create_product, create_variant):
    seller_a = create_user()
    seller_b = create_user()
    biz_a, _ = create_business_with_membership(
        user=seller_a, role="owner", approval_status="approved", name="Seller A"
    )
    biz_b, _ = create_business_with_membership(
        user=seller_b, role="owner", approval_status="approved", name="Seller B"
    )
    store_a = create_store(business=biz_a, name="Store A")
    store_b = create_store(business=biz_b, name="Store B")
    prod_a = create_product(business=biz_a, store=store_a, status="active", name="Lamp A")
    prod_b = create_product(business=biz_b, store=store_b, status="active", name="Book B")
    var_a = create_variant(product=prod_a, price=Decimal("500.00"), status="active")
    var_b = create_variant(product=prod_b, price=Decimal("300.00"), status="active")
    inv_a = _set_inventory(db_session, var_a, 10)
    inv_b = _set_inventory(db_session, var_b, 10)
    return {
        "seller_a": seller_a,
        "seller_b": seller_b,
        "biz_a": biz_a,
        "biz_b": biz_b,
        "store_a": store_a,
        "store_b": store_b,
        "prod_a": prod_a,
        "prod_b": prod_b,
        "var_a": var_a,
        "var_b": var_b,
        "inv_a": inv_a,
        "inv_b": inv_b,
    }


# ---------------------------------------------------------------------------
# 1. Payment Retry & Razorpay Order Resumption
# ---------------------------------------------------------------------------


def test_payment_resume_key_id_no_duplicate_razorpay_order_and_expiry_guard(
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
    env = _setup_two_sellers(
        db_session, create_user, create_business_with_membership, create_store, create_product, create_variant
    )
    buyer = _make_customer_user(db_session, create_user)
    other_buyer = _make_customer_user(db_session, create_user)

    create_calls = {"count": 0}

    def fake_create(data):
        create_calls["count"] += 1
        return {
            "id": f"order_rzp_{create_calls['count']}",
            "amount": data["amount"],
            "currency": data["currency"],
            "status": "created",
        }

    fake_client = SimpleNamespace(order=SimpleNamespace(create=fake_create))
    monkeypatch.setattr("app.services.payment_service.get_razorpay_client", lambda: fake_client)

    # Create cart & checkout
    cart_resp = client.post("/marketplace/carts/", headers=auth_headers(buyer))
    sid = cart_resp.json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 1},
        headers={"X-Cart-Session": sid, **auth_headers(buyer)},
    )
    order_resp = _create_checkout_order(client, auth_headers(buyer), sid)
    assert order_resp.status_code == 201
    order_id = order_resp.json()["id"]

    # Initiate payment -> includes razorpay_key_id and never leaks secret
    p1 = client.post(
        f"/marketplace/orders/{order_id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(buyer),
    )
    assert p1.status_code == 201
    p1_data = p1.json()
    p1_id = p1_data["id"]
    assert p1_data["razorpay_key_id"] == settings.RAZORPAY_KEY_ID
    assert settings.RAZORPAY_KEY_SECRET not in p1.text

    # Create Razorpay order
    rzp_1 = client.post(
        f"/marketplace/payments/{p1_id}/razorpay-order",
        headers=auth_headers(buyer),
    )
    assert rzp_1.status_code == 200
    assert rzp_1.json()["razorpay_order_id"] == "order_rzp_1"
    assert rzp_1.json()["razorpay_key_id"] == settings.RAZORPAY_KEY_ID
    assert rzp_1.json()["resumed"] is False
    assert create_calls["count"] == 1

    # Repeat razorpay-order safely resumes WITHOUT creating a duplicate Razorpay order
    rzp_2 = client.post(
        f"/marketplace/payments/{p1_id}/razorpay-order",
        headers=auth_headers(buyer),
    )
    assert rzp_2.status_code == 200
    assert rzp_2.json()["razorpay_order_id"] == "order_rzp_1"
    assert rzp_2.json()["resumed"] is True
    assert create_calls["count"] == 1

    # Resume endpoint returns existing initiated payment (200)
    resumed = client.post(
        f"/marketplace/orders/{order_id}/payments/resume",
        json={"provider": "razorpay"},
        headers=auth_headers(buyer),
    )
    assert resumed.status_code == 200
    assert resumed.json()["id"] == p1_id
    assert resumed.json()["razorpay_key_id"] == settings.RAZORPAY_KEY_ID

    # Cross-customer payment access blocked
    assert (
        client.post(
            f"/marketplace/orders/{order_id}/payments/resume",
            json={"provider": "razorpay"},
            headers=auth_headers(other_buyer),
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/marketplace/payments/{p1_id}/razorpay-order",
            headers=auth_headers(other_buyer),
        ).status_code
        == 404
    )

    # Expired reservation blocks resumption (409)
    res_row = db_session.query(InventoryReservation).filter(
        InventoryReservation.marketplace_order_id == uuid.UUID(order_id)
    ).first()
    res_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()
    assert (
        client.post(
            f"/marketplace/orders/{order_id}/payments/resume",
            json={"provider": "razorpay"},
            headers=auth_headers(buyer),
        ).status_code
        == 409
    )

    # Restore valid reservation and mark p1 failed -> resume creates new attempt (201)
    res_row.expires_at = datetime.now(timezone.utc) + timedelta(minutes=25)
    p_row = db_session.get(Payment, uuid.UUID(p1_id))
    p_row.status = "failed"
    db_session.commit()
    retry = client.post(
        f"/marketplace/orders/{order_id}/payments/resume",
        json={"provider": "razorpay"},
        headers=auth_headers(buyer),
    )
    assert retry.status_code == 201
    assert retry.json()["id"] != p1_id


def test_postgres_concurrent_payment_resume_creates_single_attempt():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        seed = SessionFactory()
        try:
            u = User(
                email=f"pr-{uuid.uuid4().hex[:8]}@example.com",
                password_hash="h",
                first_name="Pay",
                last_name="Retry",
            )
            seed.add(u)
            seed.flush()
            cust = Customer(
                business_id=None,
                user_id=u.id,
                first_name="Pay",
                last_name="Retry",
                email=u.email,
                status="active",
            )
            biz = Business(
                name="PR Biz",
                slug=f"pr-biz-{uuid.uuid4().hex[:8]}",
                business_type="retail",
                currency="INR",
                status="active",
                approval_status="approved",
            )
            seed.add_all([cust, biz])
            seed.flush()
            store = Store(business_id=biz.id, name="S", slug=f"pr-s-{uuid.uuid4().hex[:8]}", status="active")
            seed.add(store)
            seed.flush()
            prod = Product(business_id=biz.id, store_id=store.id, name="P", slug=f"pr-p-{uuid.uuid4().hex[:8]}", status="active")
            seed.add(prod)
            seed.flush()
            var = ProductVariant(product_id=prod.id, name="Std", sku=f"SKU-{uuid.uuid4().hex[:6]}", price=Decimal("400.00"), status="active")
            seed.add(var)
            seed.flush()
            inv = Inventory(variant_id=var.id, quantity_on_hand=5, reserved_quantity=0)
            cart = Cart(
                business_id=None,
                store_id=None,
                customer_id=cust.id,
                session_id=uuid.uuid4(),
                status="active",
                currency="INR",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
            seed.add_all([inv, cart])
            seed.flush()
            seed.add(
                CartItem(
                    cart_id=cart.id,
                    variant_id=var.id,
                    business_id=biz.id,
                    store_id=store.id,
                    quantity=1,
                    unit_price=Decimal("400.00"),
                )
            )
            seed.commit()
            order_dict = checkout_marketplace_cart(
                seed,
                cart=cart,
                customer_name="Pay Retry",
                customer_email=u.email,
                customer_phone="+919876543210",
                shipping_address=_shipping_payload()["shipping_address"],
            )
            order_id = order_dict["id"]
            cust_id = cust.id
        finally:
            seed.close()

        barrier = threading.Barrier(2)

        def worker(_):
            db = SessionFactory()
            try:
                barrier.wait(timeout=10)
                p, _ = resume_or_initiate_marketplace_payment(
                    db, order_id=order_id, customer_id=cust_id
                )
                return str(p.id)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(worker, [1, 2]))

        assert len(set(ids)) == 1


# ---------------------------------------------------------------------------
# 2. Checkout Idempotency
# ---------------------------------------------------------------------------


def test_checkout_idempotency_customer_guest_and_payload_conflict(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    env = _setup_two_sellers(
        db_session, create_user, create_business_with_membership, create_store, create_product, create_variant
    )
    buyer_a = _make_customer_user(db_session, create_user)
    buyer_b = _make_customer_user(db_session, create_user)

    # Buyer A cart
    sid_a = client.post("/marketplace/carts/", headers=auth_headers(buyer_a)).json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 1},
        headers={"X-Cart-Session": sid_a, **auth_headers(buyer_a)},
    )

    # First checkout with key -> 201
    o1 = _create_checkout_order(client, auth_headers(buyer_a), sid_a, idem_key="idem-key-1")
    assert o1.status_code == 201
    order_1_id = o1.json()["id"]

    # Repeated checkout with same key & same payload -> 200 same order (even though cart is converted!)
    o1_retry = _create_checkout_order(client, auth_headers(buyer_a), sid_a, idem_key="idem-key-1")
    assert o1_retry.status_code == 200
    assert o1_retry.json()["id"] == order_1_id

    # Same key with materially different payload -> 409 Conflict
    diff_payload = _shipping_payload(name="Different Name")
    o1_conflict = client.post(
        "/marketplace/carts/checkout",
        json=diff_payload,
        headers={
            "X-Cart-Session": sid_a,
            "Idempotency-Key": "idem-key-1",
            **auth_headers(buyer_a),
        },
    )
    assert o1_conflict.status_code == 409

    # Different customer can use the same idempotency key independently
    sid_b = client.post("/marketplace/carts/", headers=auth_headers(buyer_b)).json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_b"].id), "quantity": 1},
        headers={"X-Cart-Session": sid_b, **auth_headers(buyer_b)},
    )
    o2 = _create_checkout_order(client, auth_headers(buyer_b), sid_b, idem_key="idem-key-1")
    assert o2.status_code == 201
    assert o2.json()["id"] != order_1_id

    # Guest checkout idempotency
    sid_g = client.post("/marketplace/carts/").json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 1},
        headers={"X-Cart-Session": sid_g},
    )
    og1 = _create_checkout_order(client, {}, sid_g, email="g@example.com", idem_key="guest-idem-1")
    assert og1.status_code == 201
    og2 = _create_checkout_order(client, {}, sid_g, email="g@example.com", idem_key="guest-idem-1")
    assert og2.status_code == 200
    assert og2.json()["id"] == og1.json()["id"]


def test_postgres_concurrent_checkout_with_same_idempotency_key():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        seed = SessionFactory()
        try:
            biz = Business(
                name="CI Biz",
                slug=f"ci-biz-{uuid.uuid4().hex[:8]}",
                business_type="retail",
                currency="INR",
                status="active",
                approval_status="approved",
            )
            seed.add(biz)
            seed.flush()
            store = Store(business_id=biz.id, name="S", slug=f"ci-s-{uuid.uuid4().hex[:8]}", status="active")
            seed.add(store)
            seed.flush()
            prod = Product(business_id=biz.id, store_id=store.id, name="P", slug=f"ci-p-{uuid.uuid4().hex[:8]}", status="active")
            seed.add(prod)
            seed.flush()
            var = ProductVariant(product_id=prod.id, name="Std", sku=f"SKU-{uuid.uuid4().hex[:6]}", price=Decimal("250.00"), status="active")
            seed.add(var)
            seed.flush()
            seed.add(Inventory(variant_id=var.id, quantity_on_hand=10, reserved_quantity=0))
            cart = Cart(
                business_id=None,
                store_id=None,
                session_id=uuid.uuid4(),
                status="active",
                currency="INR",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
            seed.add(cart)
            seed.flush()
            seed.add(
                CartItem(
                    cart_id=cart.id,
                    variant_id=var.id,
                    business_id=biz.id,
                    store_id=store.id,
                    quantity=2,
                    unit_price=Decimal("250.00"),
                )
            )
            seed.commit()
            cart_id = cart.id
        finally:
            seed.close()

        barrier = threading.Barrier(2)

        def worker(_):
            db = SessionFactory()
            try:
                c = db.get(Cart, cart_id)
                barrier.wait(timeout=10)
                order = checkout_marketplace_cart(
                    db,
                    cart=c,
                    customer_name="Guest Race",
                    customer_email="race@example.com",
                    customer_phone="+919876543210",
                    shipping_address=_shipping_payload()["shipping_address"],
                    idempotency_key="race-checkout-key",
                )
                return str(order["id"])
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            order_ids = list(pool.map(worker, [1, 2]))

        assert len(set(order_ids)) == 1
        check = SessionFactory()
        try:
            assert check.query(Order).count() == 1
            assert check.query(SellerOrder).count() == 1
        finally:
            check.close()


# ---------------------------------------------------------------------------
# 3. Cart Retrieval, Login Merge, Price Refresh & Seller Validation
# ---------------------------------------------------------------------------


def test_cart_retrieval_enrichment_price_refresh_and_guest_merge(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    env = _setup_two_sellers(
        db_session, create_user, create_business_with_membership, create_store, create_product, create_variant
    )
    buyer = _make_customer_user(db_session, create_user)
    other_buyer = _make_customer_user(db_session, create_user)

    # Guest cart with items from Seller A (qty 2) and Seller B (qty 1)
    guest_sid = client.post("/marketplace/carts/").json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 2},
        headers={"X-Cart-Session": guest_sid},
    )
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_b"].id), "quantity": 1},
        headers={"X-Cart-Session": guest_sid},
    )

    # Guest retrieval includes rich seller/product/variant details in deterministic order
    guest_cart = client.get("/marketplace/carts/current", headers={"X-Cart-Session": guest_sid})
    assert guest_cart.status_code == 200
    items = guest_cart.json()["items"]
    assert len(items) == 2
    by_name = {i["product_name"]: i for i in items}
    assert by_name["Lamp A"]["business_name"] == "Seller A"
    assert by_name["Book B"]["business_name"] == "Seller B"
    guest_cart_again = client.get("/marketplace/carts/current", headers={"X-Cart-Session": guest_sid})
    assert [i["id"] for i in guest_cart_again.json()["items"]] == [i["id"] for i in items]

    # Price change on var_a flagged without silently deleting; update refreshes price authoritatively
    env["var_a"].price = Decimal("550.00")
    db_session.commit()
    stale_view = client.get("/marketplace/carts/current", headers={"X-Cart-Session": guest_sid}).json()
    item_a = next(i for i in stale_view["items"] if i["variant_id"] == str(env["var_a"].id))
    assert item_a["price_changed"] is True
    assert Decimal(item_a["current_unit_price"]) == Decimal("550.00")

    updated = client.patch(
        f"/marketplace/carts/items/{item_a['id']}",
        json={"quantity": 3},
        headers={"X-Cart-Session": guest_sid},
    )
    assert updated.status_code == 200
    upd_a = next(i for i in updated.json()["items"] if i["variant_id"] == str(env["var_a"].id))
    assert Decimal(upd_a["unit_price"]) == Decimal("550.00")
    assert upd_a["price_changed"] is False

    # Authenticated buyer already has an active cart with var_a (qty 1)
    cust_sid = client.post("/marketplace/carts/", headers=auth_headers(buyer)).json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 1},
        headers={"X-Cart-Session": cust_sid, **auth_headers(buyer)},
    )

    # Authenticated customer can retrieve latest cart WITHOUT X-Cart-Session header
    latest = client.get("/marketplace/carts/current", headers=auth_headers(buyer))
    assert latest.status_code == 200
    assert latest.json()["session_id"] == cust_sid

    # Delist Seller B product before merge -> merge skips unavailable item with warning
    env["prod_b"].status = "delisted"
    db_session.commit()

    merged = client.post(
        "/marketplace/carts/merge",
        json={"guest_session_id": guest_sid},
        headers=auth_headers(buyer),
    )
    assert merged.status_code == 200
    mb = merged.json()
    assert len(mb["items"]) == 1
    assert mb["items"][0]["quantity"] == 4  # 1 + 3
    assert Decimal(mb["items"][0]["unit_price"]) == Decimal("550.00")
    assert len(mb["skipped_items"]) == 1
    assert mb["skipped_items"][0]["variant_id"] == str(env["var_b"].id)

    # Repeated merge is idempotent
    merged_again = client.post(
        "/marketplace/carts/merge",
        json={"guest_session_id": guest_sid},
        headers=auth_headers(buyer),
    )
    assert merged_again.status_code == 200
    assert merged_again.json()["merged_items"] == 0
    assert merged_again.json()["items"][0]["quantity"] == 4

    # Cross-customer merge / access blocked
    assert (
        client.post(
            "/marketplace/carts/merge",
            json={"guest_session_id": cust_sid},
            headers=auth_headers(other_buyer),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/marketplace/carts/current",
            headers={"X-Cart-Session": cust_sid, **auth_headers(other_buyer)},
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# 4. Marketplace Shipment Retrieval & Idempotent Cancellation
# ---------------------------------------------------------------------------


def test_marketplace_shipment_retrieval_and_cancellation(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    env = _setup_two_sellers(
        db_session, create_user, create_business_with_membership, create_store, create_product, create_variant
    )
    buyer = _make_customer_user(db_session, create_user)

    sid = client.post("/marketplace/carts/", headers=auth_headers(buyer)).json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 2},
        headers={"X-Cart-Session": sid, **auth_headers(buyer)},
    )
    order_json = _create_checkout_order(client, auth_headers(buyer), sid).json()
    order_id = uuid.UUID(order_json["id"])
    so_a_id = uuid.UUID(order_json["seller_orders"][0]["id"])
    oi_a_id = uuid.UUID(order_json["seller_orders"][0]["items"][0]["id"])

    # Move SellerOrder to processing
    so_a = db_session.get(SellerOrder, so_a_id)
    so_a.status = "processing"
    db_session.commit()

    # Create shipment for Seller A
    shp_resp = client.post(
        f"/businesses/{env['biz_a'].id}/orders/{order_id}/shipments",
        json={"items": [{"order_item_id": str(oi_a_id), "quantity": 2}], "carrier": "BlueDart"},
        headers=auth_headers(env["seller_a"]),
    )
    assert shp_resp.status_code == 201
    shp_id = shp_resp.json()["id"]

    # Retrieve by parent marketplace Order.id AND by child SellerOrder.id
    by_order = client.get(
        f"/businesses/{env['biz_a'].id}/orders/{order_id}/shipments",
        headers=auth_headers(env["seller_a"]),
    )
    assert by_order.status_code == 200
    assert [s["id"] for s in by_order.json()] == [shp_id]

    by_so = client.get(
        f"/businesses/{env['biz_a'].id}/orders/{so_a_id}/shipments",
        headers=auth_headers(env["seller_a"]),
    )
    assert by_so.status_code == 200
    assert [s["id"] for s in by_so.json()] == [shp_id]

    # Seller B cannot view Seller A's shipment
    assert (
        client.get(
            f"/businesses/{env['biz_b'].id}/orders/{order_id}/shipments",
            headers=auth_headers(env["seller_b"]),
        ).status_code
        == 404
    )

    # Customer-facing MarketplaceOrderResponse includes safe shipment summary
    cust_order = client.get(f"/marketplace/orders/{order_id}", headers=auth_headers(buyer)).json()
    assert cust_order["seller_orders"][0]["shipments"][0]["id"] == shp_id
    assert cust_order["seller_orders"][0]["shipments"][0]["carrier"] == "BlueDart"

    # Cancel shipment -> 200; repeat cancellation is idempotent (no duplicate tracking events)
    cancel_1 = client.post(
        f"/businesses/{env['biz_a'].id}/shipments/{shp_id}/cancel",
        json={"reason": "Customer requested delay"},
        headers=auth_headers(env["seller_a"]),
    )
    assert cancel_1.status_code == 200
    assert cancel_1.json()["status"] == "cancelled"

    cancel_2 = client.post(
        f"/businesses/{env['biz_a'].id}/shipments/{shp_id}/cancel",
        json={"reason": "Duplicate retry"},
        headers=auth_headers(env["seller_a"]),
    )
    assert cancel_2.status_code == 200
    assert cancel_2.json()["status"] == "cancelled"

    cancel_events = db_session.query(ShipmentTrackingEvent).filter(
        ShipmentTrackingEvent.shipment_id == uuid.UUID(shp_id),
        ShipmentTrackingEvent.status == "cancelled",
    ).all()
    assert len(cancel_events) == 1

    # Shipped / inventory-consumed shipment cannot be cancelled (409)
    shp_2 = Shipment(
        business_id=env["biz_a"].id,
        order_id=order_id,
        seller_order_id=so_a_id,
        shipment_number=f"SHP-{uuid.uuid4().hex[:8].upper()}",
        status="shipped",
        inventory_consumed=True,
        shipping_address=_shipping_payload()["shipping_address"],
    )
    db_session.add(shp_2)
    db_session.commit()
    assert (
        client.post(
            f"/businesses/{env['biz_a'].id}/shipments/{shp_2.id}/cancel",
            json={"reason": "Too late"},
            headers=auth_headers(env["seller_a"]),
        ).status_code
        == 409
    )


# ---------------------------------------------------------------------------
# 5. Guest Payment & Refund Lookup
# ---------------------------------------------------------------------------


def test_guest_payment_and_refund_lookup_security_and_rate_limit(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    reset_rate_limiters()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 6)

    env = _setup_two_sellers(
        db_session, create_user, create_business_with_membership, create_store, create_product, create_variant
    )
    sid = client.post("/marketplace/carts/").json()["session_id"]
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(env["var_a"].id), "quantity": 1},
        headers={"X-Cart-Session": sid},
    )
    guest_order = _create_checkout_order(client, {}, sid, email="guest@example.com").json()
    guest_order_num = guest_order["order_number"]
    guest_order_id = uuid.UUID(guest_order["id"])

    payment = Payment(
        order_id=guest_order_id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("500.00"),
        currency="INR",
        status="captured",
        gateway_response={"secret_internal": "never-expose"},
    )
    db_session.add(payment)
    db_session.flush()
    normal_ref = Refund(
        payment_id=payment.id,
        order_id=guest_order_id,
        seller_order_id=uuid.UUID(guest_order["seller_orders"][0]["id"]),
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("100.00"),
        currency="INR",
        status="processed",
        refund_type="cancellation",
        is_orphaned_capture_refund=False,
    )
    orphan_ref = Refund(
        payment_id=payment.id,
        order_id=guest_order_id,
        seller_order_id=None,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("50.00"),
        currency="INR",
        status="processed",
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
    )
    db_session.add_all([normal_ref, orphan_ref])
    db_session.commit()

    # Valid guest payment lookup
    p_resp = client.post(
        f"/marketplace/orders/guest/{guest_order_num}/payments/lookup",
        json={"customer_email": " GUEST@EXAMPLE.COM "},
    )
    assert p_resp.status_code == 200
    assert len(p_resp.json()) == 1
    assert p_resp.json()[0]["razorpay_key_id"] == settings.RAZORPAY_KEY_ID
    assert "secret_internal" not in p_resp.text

    # Valid guest refund lookup excludes orphaned capture refunds
    r_resp = client.post(
        f"/marketplace/orders/guest/{guest_order_num}/refunds/lookup",
        json={"customer_email": "guest@example.com"},
    )
    assert r_resp.status_code == 200
    assert r_resp.json()["total"] == 1
    assert r_resp.json()["items"][0]["id"] == str(normal_ref.id)

    # Wrong email -> generic 404
    assert (
        client.post(
            f"/marketplace/orders/guest/{guest_order_num}/payments/lookup",
            json={"customer_email": "wrong@example.com"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/marketplace/orders/guest/{guest_order_num}/refunds/lookup",
            json={"customer_email": "wrong@example.com"},
        ).status_code
        == 404
    )

    # Rate limit returns 429 with Retry-After
    last = None
    for _ in range(settings.AUTH_RATE_LIMIT_REQUESTS + 2):
        last = client.post(
            f"/marketplace/orders/guest/{guest_order_num}/payments/lookup",
            json={"customer_email": "guest@example.com"},
        )
        if last.status_code == 429:
            break
    assert last is not None and last.status_code == 429
    assert "retry-after" in {k.lower() for k in last.headers.keys()}
    reset_rate_limiters()


# ---------------------------------------------------------------------------
# 6. Isolated PostgreSQL Migration Test for r5a6b7c8d9e0
# ---------------------------------------------------------------------------


def test_postgres_checkout_idempotency_migration_constraints_and_downgrade():
    with ephemeral_pg_session_factory() as (pg_engine, SessionFactory):
        assert "checkout_idempotency_keys" in inspect(pg_engine).get_table_names()

        db = SessionFactory()
        try:
            cart = Cart(
                business_id=None,
                store_id=None,
                session_id=uuid.uuid4(),
                status="converted",
                currency="INR",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
            db.add(cart)
            db.flush()
            order = Order(
                order_number=f"ORD-MIG-{uuid.uuid4().hex[:8].upper()}",
                business_id=None,
                store_id=None,
                cart_id=cart.id,
                customer_name="Mig",
                customer_email="mig@example.com",
                customer_phone="+919876543210",
                shipping_address={"city": "BLR", "state": "KA", "country_code": "IN"},
                currency="INR",
                subtotal=Decimal("100.00"),
                total_amount=Decimal("100.00"),
                status="pending",
                payment_status="unpaid",
            )
            db.add(order)
            db.flush()

            db.add(
                CheckoutIdempotencyKey(
                    scope_key="guest:mig@example.com",
                    idempotency_key="k-1",
                    request_hash="a" * 64,
                    order_id=order.id,
                )
            )
            db.commit()

            # Duplicate (scope_key, idempotency_key) rejected
            db.add(
                CheckoutIdempotencyKey(
                    scope_key="guest:mig@example.com",
                    idempotency_key="k-1",
                    request_hash="b" * 64,
                    order_id=order.id,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()

            # Blank idempotency_key rejected by CHECK constraint
            db.add(
                CheckoutIdempotencyKey(
                    scope_key="guest:mig@example.com",
                    idempotency_key="   ",
                    request_hash="c" * 64,
                    order_id=order.id,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()
        finally:
            db.close()

        ephemeral_url_str = pg_engine.url.render_as_string(hide_password=False)
        pg_engine.dispose()
        orig_url = settings.DATABASE_URL
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
        alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
        try:
            settings.DATABASE_URL = ephemeral_url_str
            command.downgrade(alembic_cfg, "q4f5a6b7c8d9")
            assert "checkout_idempotency_keys" not in inspect(pg_engine).get_table_names()

            command.upgrade(alembic_cfg, "head")
            assert "checkout_idempotency_keys" in inspect(pg_engine).get_table_names()
        finally:
            settings.DATABASE_URL = orig_url
