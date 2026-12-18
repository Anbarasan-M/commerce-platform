from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import event

from app.core.config import settings
from app.models.business import Business
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.payment import Payment
from app.models.product import Product
from app.models.seller_order import SellerOrder
from app.services.inventory_reservation_service import (
    expire_stale_reservations,
    release_reservations_for_marketplace_order,
)


def _create_approved_seller_item(
    client: TestClient,
    db_session,
    *,
    user,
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
        json={"quantity_change": stock, "reason": "Initial stock"},
        headers=headers,
    )
    return {
        "business_id": biz_id,
        "store_id": store_id,
        "product_id": prod_id,
        "variant_id": var_id,
    }


def _checkout_payload(email: str = "buyer@example.com"):
    return {
        "customer_name": "Anbarasan",
        "customer_email": email,
        "customer_phone": "+919999999999",
        "shipping_address": {
            "address_line_1": "123 MG Road",
            "city": "Bengaluru",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
    }


def test_multi_seller_checkout_splits_orders_and_isolates_sellers(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller_a = create_user(email="mo_sa@example.com")
    seller_b = create_user(email="mo_sb@example.com")
    seller_c = create_user(email="mo_sc@example.com")

    pa = _create_approved_seller_item(
        client, db_session, user=seller_a, auth_headers=auth_headers,
        name="Indoor Plant", slug="mo-plant", price="500.00", stock=5,
    )
    pb = _create_approved_seller_item(
        client, db_session, user=seller_b, auth_headers=auth_headers,
        name="Laptop", slug="mo-laptop", price="50000.00", stock=5,
    )
    pc = _create_approved_seller_item(
        client, db_session, user=seller_c, auth_headers=auth_headers,
        name="Shirt", slug="mo-shirt", price="1000.00", stock=5,
    )

    # Guest cart + multi-seller items
    cart_resp = client.post("/marketplace/carts/")
    session_id = cart_resp.json()["session_id"]
    cart_headers = {"X-Cart-Session": session_id}

    for vid in (pa["variant_id"], pb["variant_id"], pc["variant_id"]):
        assert (
            client.post(
                "/marketplace/carts/items",
                json={"variant_id": vid, "quantity": 1},
                headers=cart_headers,
            ).status_code
            == 200
        )

    co = client.post(
        "/marketplace/carts/checkout",
        json=_checkout_payload("guest.buyer@example.com"),
        headers=cart_headers,
    )
    assert co.status_code == 201
    order_data = co.json()
    assert Decimal(order_data["total_amount"]) == Decimal("51500.00")
    assert order_data["currency"] == "INR"
    assert order_data["status"] == "pending"
    assert order_data["payment_status"] == "unpaid"
    assert order_data["refund_status"] == "none"
    assert len(order_data["seller_orders"]) == 3

    # Guest lookup works
    lookup = client.post(
        "/marketplace/orders/guest-lookup",
        json={
            "order_number": order_data["order_number"],
            "customer_email": "guest.buyer@example.com",
        },
    )
    assert lookup.status_code == 200
    assert lookup.json()["id"] == order_data["id"]

    # Seller A sees only Seller A's SellerOrder; cannot access Seller B's
    sa_list = client.get(
        f"/businesses/{pa['business_id']}/seller-orders",
        headers=auth_headers(seller_a),
    )
    assert sa_list.status_code == 200
    assert sa_list.json()["total"] == 1
    assert Decimal(sa_list.json()["items"][0]["total_amount"]) == Decimal("500.00")

    sb_so_id = next(
        so["id"]
        for so in order_data["seller_orders"]
        if so["business_id"] == pb["business_id"]
    )
    assert (
        client.get(
            f"/businesses/{pa['business_id']}/seller-orders/{sb_so_id}",
            headers=auth_headers(seller_a),
        ).status_code
        == 404
    )


def test_partial_shipment_consumes_only_shipped_qty_and_partial_cancellation_isolated(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller_a = create_user(email="ps_sa@example.com")
    seller_b = create_user(email="ps_sb@example.com")

    pa = _create_approved_seller_item(
        client, db_session, user=seller_a, auth_headers=auth_headers,
        name="Widget A", slug="ps-wa", price="100.00", stock=5,
    )
    pb = _create_approved_seller_item(
        client, db_session, user=seller_b, auth_headers=auth_headers,
        name="Widget B", slug="ps-wb", price="200.00", stock=5,
    )

    cart_resp = client.post("/marketplace/carts/")
    cart_headers = {"X-Cart-Session": cart_resp.json()["session_id"]}
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": pa["variant_id"], "quantity": 1},
        headers=cart_headers,
    )
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": pb["variant_id"], "quantity": 3},
        headers=cart_headers,
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json=_checkout_payload("ps.buyer@example.com"),
        headers=cart_headers,
    ).json()

    # Mark parent order as paid (simulating capture before Increment 4)
    order_obj = (
        db_session.query(Order)
        .filter(Order.id == uuid.UUID(order_data["id"]))
        .first()
    )
    db_session.add(
        Payment(
            order_id=order_obj.id,
            business_id=uuid.UUID(pa["business_id"]),
            store_id=uuid.UUID(pa["store_id"]),
            payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
            provider="razorpay",
            amount=order_obj.total_amount,
            currency="INR",
            status="captured",
        )
    )
    order_obj.payment_status = "paid"
    db_session.commit()

    so_a = next(
        so for so in order_data["seller_orders"] if so["business_id"] == pa["business_id"]
    )
    so_b = next(
        so for so in order_data["seller_orders"] if so["business_id"] == pb["business_id"]
    )

    # Seller A cancels their SellerOrder -> only A's reservation released
    cancel_a = client.patch(
        f"/businesses/{pa['business_id']}/seller-orders/{so_a['id']}/status",
        json={"status": "cancelled"},
        headers=auth_headers(seller_a),
    )
    assert cancel_a.status_code == 200
    assert cancel_a.json()["status"] == "cancelled"

    inv_a = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(pa["variant_id"]))
        .first()
    )
    inv_b = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(pb["variant_id"]))
        .first()
    )
    assert inv_a.reserved_quantity == 0
    assert inv_b.reserved_quantity == 3

    # Seller B confirms -> processing -> ships 2 of 3 units
    for next_st in ("confirmed", "processing"):
        resp = client.patch(
            f"/businesses/{pb['business_id']}/seller-orders/{so_b['id']}/status",
            json={"status": next_st},
            headers=auth_headers(seller_b),
        )
        assert resp.status_code == 200

    b_item_id = so_b["items"][0]["id"]
    shp1 = client.post(
        f"/businesses/{pb['business_id']}/orders/{so_b['id']}/shipments",
        json={
            "carrier": "BlueDart",
            "items": [{"order_item_id": b_item_id, "quantity": 2}],
        },
        headers=auth_headers(seller_b),
    )
    assert shp1.status_code == 201
    shp1_id = shp1.json()["id"]

    client.patch(
        f"/businesses/{pb['business_id']}/shipments/{shp1_id}/status",
        json={"status": "ready_to_ship"},
        headers=auth_headers(seller_b),
    )
    ship_resp = client.patch(
        f"/businesses/{pb['business_id']}/shipments/{shp1_id}/status",
        json={"status": "shipped"},
        headers=auth_headers(seller_b),
    )
    assert ship_resp.status_code == 200

    db_session.expire_all()
    inv_b = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(pb["variant_id"]))
        .first()
    )
    assert inv_b.quantity_on_hand == 3  # 5 - 2
    assert inv_b.reserved_quantity == 1  # 3 - 2

    res_b = (
        db_session.query(InventoryReservation)
        .filter(InventoryReservation.order_item_id == uuid.UUID(b_item_id))
        .first()
    )
    assert res_b.status == "partially_consumed"
    assert res_b.consumed_quantity == 2

    so_b_db = (
        db_session.query(SellerOrder)
        .filter(SellerOrder.id == uuid.UUID(so_b["id"]))
        .first()
    )
    assert so_b_db.status == "partially_shipped"
    order_db = db_session.query(Order).filter(Order.id == order_obj.id).first()
    assert order_db.status == "partially_fulfilled"

    # Ship remaining 1 unit
    shp2 = client.post(
        f"/businesses/{pb['business_id']}/orders/{so_b['id']}/shipments",
        json={
            "carrier": "BlueDart",
            "items": [{"order_item_id": b_item_id, "quantity": 1}],
        },
        headers=auth_headers(seller_b),
    )
    assert shp2.status_code == 201
    shp2_id = shp2.json()["id"]
    client.patch(
        f"/businesses/{pb['business_id']}/shipments/{shp2_id}/status",
        json={"status": "ready_to_ship"},
        headers=auth_headers(seller_b),
    )
    client.patch(
        f"/businesses/{pb['business_id']}/shipments/{shp2_id}/status",
        json={"status": "shipped"},
        headers=auth_headers(seller_b),
    )

    db_session.expire_all()
    inv_b = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(pb["variant_id"]))
        .first()
    )
    assert inv_b.quantity_on_hand == 2
    assert inv_b.reserved_quantity == 0
    res_b = (
        db_session.query(InventoryReservation)
        .filter(InventoryReservation.order_item_id == uuid.UUID(b_item_id))
        .first()
    )
    assert res_b.status == "consumed"
    assert res_b.consumed_quantity == 3
    movements = (
        db_session.query(InventoryMovement)
        .filter(
            InventoryMovement.inventory_id == inv_b.id,
            InventoryMovement.movement_type == "sale",
        )
        .all()
    )
    assert sum(m.quantity_change for m in movements) == -3


def test_reservation_expiration_and_idempotent_release(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller = create_user(email="exp_seller@example.com")
    item = _create_approved_seller_item(
        client, db_session, user=seller, auth_headers=auth_headers,
        name="Expiring Item", slug="exp-item", price="300.00", stock=4,
    )

    cart_resp = client.post("/marketplace/carts/")
    cart_headers = {"X-Cart-Session": cart_resp.json()["session_id"]}
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": item["variant_id"], "quantity": 2},
        headers=cart_headers,
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json=_checkout_payload("exp.buyer@example.com"),
        headers=cart_headers,
    ).json()

    # Backdate reservation expiry
    res = (
        db_session.query(InventoryReservation)
        .filter(
            InventoryReservation.marketplace_order_id
            == uuid.UUID(order_data["id"])
        )
        .first()
    )
    res.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()

    # Run expiry worker
    summary = expire_stale_reservations(db_session)
    assert summary["expired_orders"] == 1
    assert summary["released_reservations"] == 1

    db_session.expire_all()
    inv = (
        db_session.query(Inventory)
        .filter(Inventory.variant_id == uuid.UUID(item["variant_id"]))
        .first()
    )
    assert inv.reserved_quantity == 0
    order_db = (
        db_session.query(Order)
        .filter(Order.id == uuid.UUID(order_data["id"]))
        .first()
    )
    assert order_db.status == "cancelled"

    # Idempotent: running expiry or release again does nothing
    assert expire_stale_reservations(db_session)["expired_orders"] == 0
    assert (
        release_reservations_for_marketplace_order(
            db_session, uuid.UUID(order_data["id"])
        )
        == 0
    )
    assert inv.reserved_quantity == 0


def test_shipment_dispatch_locks_inventory_in_ascending_variant_id_order(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller = create_user(email="lock_ship@example.com")
    headers = auth_headers(seller)

    biz_id = client.post(
        "/businesses/",
        json={
            "name": "Lock Ship Biz",
            "slug": f"lock-ship-{uuid.uuid4().hex[:6]}",
            "business_type": "retail",
        },
        headers=headers,
    ).json()["id"]
    biz = db_session.query(Business).filter(Business.id == uuid.UUID(biz_id)).first()
    biz.approval_status = "approved"
    db_session.commit()

    store_id = client.post(
        f"/businesses/{biz_id}/stores",
        json={"name": "Lock Ship Store", "slug": f"lock-ship-st-{uuid.uuid4().hex[:6]}"},
        headers=headers,
    ).json()["id"]

    prod_id = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products",
        json={"name": "Multi Variant", "slug": f"multi-var-{uuid.uuid4().hex[:6]}"},
        headers=headers,
    ).json()["id"]
    prod = db_session.query(Product).filter(Product.id == uuid.UUID(prod_id)).first()
    prod.status = "active"
    db_session.commit()

    v1_id = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants",
        json={"name": "V1", "sku": f"LS-V1-{uuid.uuid4().hex[:4]}", "price": "100.00"},
        headers=headers,
    ).json()["id"]
    v2_id = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants",
        json={"name": "V2", "sku": f"LS-V2-{uuid.uuid4().hex[:4]}", "price": "200.00"},
        headers=headers,
    ).json()["id"]

    for vid in (v1_id, v2_id):
        client.post(
            f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants/{vid}/inventory/adjustments",
            json={"quantity_change": 5, "reason": "Init"},
            headers=headers,
        )

    cart_headers = {"X-Cart-Session": client.post("/marketplace/carts/").json()["session_id"]}
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": v1_id, "quantity": 1},
        headers=cart_headers,
    )
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": v2_id, "quantity": 1},
        headers=cart_headers,
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json=_checkout_payload("lock.ship@example.com"),
        headers=cart_headers,
    ).json()

    order_obj = db_session.query(Order).filter(Order.id == uuid.UUID(order_data["id"])).first()
    db_session.add(
        Payment(
            order_id=order_obj.id,
            business_id=uuid.UUID(biz_id),
            store_id=uuid.UUID(store_id),
            payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
            provider="razorpay",
            amount=order_obj.total_amount,
            currency="INR",
            status="captured",
        )
    )
    order_obj.payment_status = "paid"
    db_session.commit()

    so = order_data["seller_orders"][0]
    for st in ("confirmed", "processing"):
        client.patch(
            f"/businesses/{biz_id}/seller-orders/{so['id']}/status",
            json={"status": st},
            headers=headers,
        )

    shp_resp = client.post(
        f"/businesses/{biz_id}/orders/{so['id']}/shipments",
        json={
            "carrier": "Delhivery",
            "items": [
                {"order_item_id": item["id"], "quantity": 1}
                for item in so["items"]
            ],
        },
        headers=headers,
    )
    assert shp_resp.status_code == 201
    shp_id = shp_resp.json()["id"]
    client.patch(
        f"/businesses/{biz_id}/shipments/{shp_id}/status",
        json={"status": "ready_to_ship"},
        headers=headers,
    )

    locked_variants: list[str] = []

    def _listen_inv(conn, cursor, statement, parameters, context, executemany):
        if "FROM inventories" in statement and "inventories.variant_id IN" not in statement and parameters:
            locked_variants.append(str(parameters[0]))

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _listen_inv)
    try:
        shipped = client.patch(
            f"/businesses/{biz_id}/shipments/{shp_id}/status",
            json={"status": "shipped"},
            headers=headers,
        )
        assert shipped.status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", _listen_inv)

    expected_order = sorted([uuid.UUID(v1_id).hex, uuid.UUID(v2_id).hex])
    assert locked_variants == expected_order

    # Duplicate dispatch cannot consume inventory twice
    dup = client.patch(
        f"/businesses/{biz_id}/shipments/{shp_id}/status",
        json={"status": "shipped"},
        headers=headers,
    )
    assert dup.status_code == 400


def test_guest_order_lookup_rate_limiting(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    monkeypatch,
):
    seller = create_user(email="rl_seller@example.com")
    item = _create_approved_seller_item(
        client, db_session, user=seller, auth_headers=auth_headers,
        name="RL Item", slug="rl-item", price="100.00", stock=5,
    )
    cart_headers = {"X-Cart-Session": client.post("/marketplace/carts/").json()["session_id"]}
    client.post(
        "/marketplace/carts/items",
        json={"variant_id": item["variant_id"], "quantity": 1},
        headers=cart_headers,
    )
    order_data = client.post(
        "/marketplace/carts/checkout",
        json=_checkout_payload("rl.guest@example.com"),
        headers=cart_headers,
    ).json()

    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 3)

    for _ in range(3):
        resp = client.post(
            "/marketplace/orders/guest-lookup",
            json={
                "order_number": order_data["order_number"],
                "customer_email": "rl.guest@example.com",
            },
        )
        assert resp.status_code == 200

    limited = client.post(
        "/marketplace/orders/guest-lookup",
        json={
            "order_number": order_data["order_number"],
            "customer_email": "rl.guest@example.com",
        },
    )
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
