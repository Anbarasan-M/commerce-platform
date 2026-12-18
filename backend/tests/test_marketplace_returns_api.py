from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.rate_limit import reset_rate_limiters
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.user_role import UserRole


_SHIPPING_ADDRESS = {
    "address_line_1": "200 API Plaza",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postal_code": "600001",
    "country_code": "IN",
}


def _grant_customer_role(db_session, user):
    if "CUSTOMER" not in user.role_names:
        db_session.add(UserRole(user_id=user.id, role="CUSTOMER"))
        db_session.commit()
        db_session.refresh(user)
    return user


def _seed_marketplace_order_via_db(
    db_session,
    *,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    is_guest: bool = False,
    qty_a: int = 5,
    qty_b: int = 3,
):
    seller_a = create_user(email=f"api_sa_{uuid.uuid4().hex[:6]}@example.com")
    seller_b = create_user(email=f"api_sb_{uuid.uuid4().hex[:6]}@example.com")
    biz_a, _ = create_business_with_membership(user=seller_a, role="owner")
    biz_b, _ = create_business_with_membership(user=seller_b, role="owner")
    staff_a = create_user(email=f"api_staff_a_{uuid.uuid4().hex[:6]}@example.com")
    from app.models.business_membership import BusinessMembership

    db_session.add(
        BusinessMembership(
            user_id=staff_a.id,
            business_id=biz_a.id,
            role="staff",
            status="active",
        )
    )
    store_a = create_store(business=biz_a)
    store_b = create_store(business=biz_b)

    prod_a = create_product(business=biz_a, store=store_a, status="active")
    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_a = create_variant(
        product=prod_a, sku=f"API-A-{uuid.uuid4().hex[:6]}", price=Decimal("500.00")
    )
    var_b = create_variant(
        product=prod_b, sku=f"API-B-{uuid.uuid4().hex[:6]}", price=Decimal("1000.00")
    )
    inv_a = Inventory(variant_id=var_a.id, quantity_on_hand=10, reserved_quantity=0)
    inv_b = Inventory(variant_id=var_b.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add_all([inv_a, inv_b])
    db_session.flush()

    customer_user = None
    customer_id = None
    cust_email = f"guest_{uuid.uuid4().hex[:6]}@example.com"
    if not is_guest:
        customer_user = _grant_customer_role(
            db_session,
            create_user(email=f"cust_{uuid.uuid4().hex[:6]}@example.com"),
        )
        cust_email = customer_user.email
        cust = Customer(
            user_id=customer_user.id,
            first_name="Buyer",
            last_name="One",
            email=cust_email,
        )
        db_session.add(cust)
        db_session.flush()
        customer_id = cust.id

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer_id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    sub_a = Decimal("500.00") * qty_a
    sub_b = Decimal("1000.00") * qty_b
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer_id,
        customer_name="Marketplace Customer",
        customer_email=cust_email,
        customer_phone="+919999999999",
        shipping_address=_SHIPPING_ADDRESS,
        currency="INR",
        subtotal=sub_a + sub_b,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=sub_a + sub_b,
        status="delivered",
        payment_status="paid",
        refund_status="none",
    )
    db_session.add(order)
    db_session.flush()

    so_a = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=biz_a.id,
        store_id=store_a.id,
        currency="INR",
        subtotal=sub_a,
        total_amount=sub_a,
        status="delivered",
    )
    so_b = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=biz_b.id,
        store_id=store_b.id,
        currency="INR",
        subtotal=sub_b,
        total_amount=sub_b,
        status="delivered",
    )
    db_session.add_all([so_a, so_b])
    db_session.flush()

    oi_a = OrderItem(
        order_id=order.id,
        seller_order_id=so_a.id,
        product_id=prod_a.id,
        variant_id=var_a.id,
        product_name=prod_a.name,
        variant_name=var_a.name,
        sku=var_a.sku,
        quantity=qty_a,
        unit_price=Decimal("500.00"),
        line_total=sub_a,
    )
    oi_b = OrderItem(
        order_id=order.id,
        seller_order_id=so_b.id,
        product_id=prod_b.id,
        variant_id=var_b.id,
        product_name=prod_b.name,
        variant_name=var_b.name,
        sku=var_b.sku,
        quantity=qty_b,
        unit_price=Decimal("1000.00"),
        line_total=sub_b,
    )
    db_session.add_all([oi_a, oi_b])
    db_session.flush()

    ship_a = Shipment(
        business_id=biz_a.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        shipment_number=f"SHP-A-{uuid.uuid4().hex[:8].upper()}",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
        inventory_consumed=True,
    )
    ship_b = Shipment(
        business_id=biz_b.id,
        order_id=order.id,
        seller_order_id=so_b.id,
        shipment_number=f"SHP-B-{uuid.uuid4().hex[:8].upper()}",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
        inventory_consumed=True,
    )
    db_session.add_all([ship_a, ship_b])
    db_session.flush()

    si_a = ShipmentItem(shipment_id=ship_a.id, order_item_id=oi_a.id, quantity=qty_a)
    si_b = ShipmentItem(shipment_id=ship_b.id, order_item_id=oi_b.id, quantity=qty_b)
    db_session.add_all([si_a, si_b])

    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:10]}",
        provider_payment_id=f"pay_{uuid.uuid4().hex[:10]}",
        amount=order.total_amount,
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.commit()

    return {
        "seller_a": seller_a,
        "seller_b": seller_b,
        "staff_a": staff_a,
        "customer_user": customer_user,
        "biz_a": biz_a,
        "biz_b": biz_b,
        "order": order,
        "so_a": so_a,
        "so_b": so_b,
        "si_a": si_a,
        "si_b": si_b,
        "inv_a": inv_a,
        "inv_b": inv_b,
    }


def test_customer_marketplace_return_endpoints_and_ownership(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    ctx = _seed_marketplace_order_via_db(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=False,
    )
    other_cust = _grant_customer_role(
        db_session, create_user(email="other.cust@example.com")
    )
    cust_headers = auth_headers(ctx["customer_user"])
    other_headers = auth_headers(other_cust)
    seller_headers = auth_headers(ctx["seller_a"])

    # Non-CUSTOMER role blocked from customer return endpoints
    assert (
        client.get(
            f"/marketplace/orders/{ctx['order'].id}/shipments",
            headers=seller_headers,
        ).status_code
        == 403
    )

    # Customer discovers delivered ShipmentItem IDs via shipments endpoint
    ships_resp = client.get(
        f"/marketplace/orders/{ctx['order'].id}/shipments",
        headers=cust_headers,
    )
    assert ships_resp.status_code == 200
    ships = ships_resp.json()
    assert len(ships) == 2
    assert {s["seller_order_id"] for s in ships} == {
        str(ctx["so_a"].id),
        str(ctx["so_b"].id),
    }

    # Customer B cannot access Customer A's shipments or order returns
    assert (
        client.get(
            f"/marketplace/orders/{ctx['order'].id}/shipments",
            headers=other_headers,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/marketplace/orders/{ctx['order'].id}/returns",
            headers=other_headers,
        ).status_code
        == 404
    )

    # Cross-seller ShipmentItem rejected with 400
    bad_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_a'].id}/returns",
        json={
            "reason": "Cross seller attempt",
            "items": [{"shipment_item_id": str(ctx["si_b"].id), "quantity": 1}],
        },
        headers=cust_headers,
    )
    assert bad_resp.status_code == 400

    # Valid customer return creation returns 201 and SellerOrder attribution
    create_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_a'].id}/returns",
        json={
            "reason": "Leaf damage",
            "items": [{"shipment_item_id": str(ctx["si_a"].id), "quantity": 2}],
        },
        headers=cust_headers,
    )
    assert create_resp.status_code == 201
    ret_body = create_resp.json()
    ret_id = ret_body["id"]
    assert ret_body["seller_order_id"] == str(ctx["so_a"].id)
    assert ret_body["business_id"] == str(ctx["biz_a"].id)
    assert ret_body["requested_by_user_id"] == str(ctx["customer_user"].id)
    assert ret_body["status"] == "requested"

    # List endpoints scoped to customer
    assert (
        client.get(
            f"/marketplace/orders/{ctx['order'].id}/returns",
            headers=cust_headers,
        ).json()["total"]
        == 1
    )
    assert (
        client.get("/marketplace/returns", headers=cust_headers).json()["total"] == 1
    )
    assert (
        client.get("/marketplace/returns", headers=other_headers).json()["total"] == 0
    )
    assert (
        client.get(f"/marketplace/returns/{ret_id}", headers=cust_headers).status_code
        == 200
    )
    assert (
        client.get(f"/marketplace/returns/{ret_id}", headers=other_headers).status_code
        == 404
    )

    # Customer B cannot cancel Customer A's return
    assert (
        client.post(
            f"/marketplace/returns/{ret_id}/cancel",
            json={"note": "Hijack"},
            headers=other_headers,
        ).status_code
        == 404
    )

    # Owning customer cancels while requested -> frees quantity
    cancel_resp = client.post(
        f"/marketplace/returns/{ret_id}/cancel",
        json={"note": "Changed mind"},
        headers=cust_headers,
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # Re-create return for all 5 units, seller approves, then customer cancel fails with 400
    recreate_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_a'].id}/returns",
        json={
            "reason": "Actually broken",
            "items": [{"shipment_item_id": str(ctx["si_a"].id), "quantity": 5}],
        },
        headers=cust_headers,
    )
    assert recreate_resp.status_code == 201
    ret_2_id = recreate_resp.json()["id"]

    assert (
        client.patch(
            f"/businesses/{ctx['biz_a'].id}/returns/{ret_2_id}/approve",
            json={"decision_notes": "Approved"},
            headers=seller_headers,
        ).status_code
        == 200
    )
    late_cancel = client.post(
        f"/marketplace/returns/{ret_2_id}/cancel",
        headers=cust_headers,
    )
    assert late_cancel.status_code == 400


def test_guest_marketplace_return_endpoints_rate_limiting_and_isolation(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    guest_1 = _seed_marketplace_order_via_db(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=True,
    )
    guest_2 = _seed_marketplace_order_via_db(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=True,
    )
    reg_ctx = _seed_marketplace_order_via_db(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=False,
    )

    # 1. Guest lookup shipments
    ships = client.post(
        "/marketplace/orders/guest-shipments",
        json={
            "order_number": guest_1["order"].order_number.lower(),
            "customer_email": guest_1["order"].customer_email.upper(),
        },
    )
    assert ships.status_code == 200
    assert len(ships.json()) == 2

    # 2. Guest create return
    create_resp = client.post(
        f"/marketplace/orders/guest/{guest_1['order'].order_number}/seller-orders/{guest_1['so_a'].id}/returns",
        json={
            "customer_email": guest_1["order"].customer_email.upper(),
            "reason": "Scratched glass",
            "items": [{"shipment_item_id": str(guest_1["si_a"].id), "quantity": 3}],
        },
    )
    assert create_resp.status_code == 201
    guest_ret_id = create_resp.json()["id"]
    assert create_resp.json()["requested_by_user_id"] is None

    # 3. Guest lookup returns list + detail
    list_resp = client.post(
        f"/marketplace/orders/guest/{guest_1['order'].order_number}/returns/lookup",
        json={"customer_email": guest_1["order"].customer_email},
    )
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 1

    # Mismatched body order_number vs path rejected
    assert (
        client.post(
            f"/marketplace/orders/guest/{guest_1['order'].order_number}/returns/lookup",
            json={
                "order_number": guest_2["order"].order_number,
                "customer_email": guest_1["order"].customer_email,
            },
        ).status_code
        == 400
    )

    detail_resp = client.post(
        f"/marketplace/returns/{guest_ret_id}/guest-lookup",
        json={
            "order_number": guest_1["order"].order_number,
            "customer_email": guest_1["order"].customer_email,
        },
    )
    assert detail_resp.status_code == 200

    # Cannot look up or cancel using return_id paired with a DIFFERENT guest order
    assert (
        client.post(
            f"/marketplace/returns/{guest_ret_id}/guest-lookup",
            json={
                "order_number": guest_2["order"].order_number,
                "customer_email": guest_2["order"].customer_email,
            },
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/marketplace/orders/guest/{guest_2['order'].order_number}/returns/{guest_ret_id}/cancel",
            json={"customer_email": guest_2["order"].customer_email},
        ).status_code
        == 404
    )

    # Wrong email rejected
    assert (
        client.post(
            f"/marketplace/orders/guest/{guest_1['order'].order_number}/returns/{guest_ret_id}/cancel",
            json={"customer_email": "wrong@example.com"},
        ).status_code
        == 404
    )

    # Registered customer orders rejected with 403 across all guest endpoints
    reg_payload = {
        "order_number": reg_ctx["order"].order_number,
        "customer_email": reg_ctx["order"].customer_email,
    }
    assert (
        client.post("/marketplace/orders/guest-shipments", json=reg_payload).status_code
        == 403
    )
    assert (
        client.post(
            f"/marketplace/orders/guest/{reg_ctx['order'].order_number}/seller-orders/{reg_ctx['so_a'].id}/returns",
            json={
                "customer_email": reg_ctx["order"].customer_email,
                "reason": "Bypass",
                "items": [{"shipment_item_id": str(reg_ctx["si_a"].id), "quantity": 1}],
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/marketplace/orders/guest/{reg_ctx['order'].order_number}/returns/lookup",
            json={"customer_email": reg_ctx["order"].customer_email},
        ).status_code
        == 403
    )

    # Valid guest cancel
    cancel_resp = client.post(
        f"/marketplace/orders/guest/{guest_1['order'].order_number}/returns/{guest_ret_id}/cancel",
        json={
            "customer_email": guest_1["order"].customer_email,
            "note": "No longer needed",
        },
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # Rate limit enforcement returns HTTP 429 with Retry-After header
    reset_rate_limiters()
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 3)
    for _ in range(3):
        ok = client.post(
            "/marketplace/orders/guest-shipments",
            json={
                "order_number": guest_1["order"].order_number,
                "customer_email": guest_1["order"].customer_email,
            },
        )
        assert ok.status_code == 200
    limited = client.post(
        "/marketplace/orders/guest-shipments",
        json={
            "order_number": guest_1["order"].order_number,
            "customer_email": guest_1["order"].customer_email,
        },
    )
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_seller_return_workflow_isolation_admin_oversight_and_legacy_refund_guard(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    ctx = _seed_marketplace_order_via_db(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=False,
    )
    admin_user = create_marketplace_admin(email="admin.ret@example.com")

    cust_headers = auth_headers(ctx["customer_user"])
    seller_a_headers = auth_headers(ctx["seller_a"])
    staff_a_headers = auth_headers(ctx["staff_a"])
    seller_b_headers = auth_headers(ctx["seller_b"])
    admin_headers = auth_headers(admin_user)

    # Customer creates two returns on Seller A (one to reject, one to complete) and one on Seller B
    r_reject_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_a'].id}/returns",
        json={
            "reason": "Will reject",
            "items": [{"shipment_item_id": str(ctx["si_a"].id), "quantity": 1}],
        },
        headers=cust_headers,
    )
    assert r_reject_resp.status_code == 201
    r_reject_id = r_reject_resp.json()["id"]

    r_done_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_a'].id}/returns",
        json={
            "reason": "Damaged unit",
            "items": [{"shipment_item_id": str(ctx["si_a"].id), "quantity": 2}],
        },
        headers=cust_headers,
    )
    assert r_done_resp.status_code == 201
    r_done_id = r_done_resp.json()["id"]
    r_done_item_id = r_done_resp.json()["items"][0]["id"]

    r_b_resp = client.post(
        f"/marketplace/orders/{ctx['order'].id}/seller-orders/{ctx['so_b'].id}/returns",
        json={
            "reason": "Seller B return",
            "items": [{"shipment_item_id": str(ctx["si_b"].id), "quantity": 1}],
        },
        headers=cust_headers,
    )
    assert r_b_resp.status_code == 201

    # Legacy seller create-return route blocks marketplace orders (403)
    assert (
        client.post(
            f"/businesses/{ctx['biz_a'].id}/orders/{ctx['order'].id}/returns",
            json={
                "reason": "Seller hijack",
                "items": [{"shipment_item_id": str(ctx["si_a"].id), "quantity": 1}],
            },
            headers=seller_a_headers,
        ).status_code
        == 403
    )

    # Seller A listings (with seller_order_id filter & /seller-orders/{so_id}/returns)
    assert (
        client.get(
            f"/businesses/{ctx['biz_a'].id}/returns?seller_order_id={ctx['so_a'].id}",
            headers=staff_a_headers,
        ).json()["total"]
        == 2
    )
    so_list_resp = client.get(
        f"/businesses/{ctx['biz_a'].id}/seller-orders/{ctx['so_a'].id}/returns",
        headers=staff_a_headers,
    )
    assert so_list_resp.status_code == 200
    assert so_list_resp.json()["total"] == 2

    # Seller B cannot access Seller A's SellerOrder or returns via HTTP (404 / 403)
    assert (
        client.get(
            f"/businesses/{ctx['biz_b'].id}/seller-orders/{ctx['so_a'].id}/returns",
            headers=seller_b_headers,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{ctx['biz_b'].id}/returns/{r_done_id}",
            headers=seller_b_headers,
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/businesses/{ctx['biz_b'].id}/returns/{r_done_id}/approve",
            json={},
            headers=seller_b_headers,
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/businesses/{ctx['biz_b'].id}/returns/{r_reject_id}/reject",
            json={"decision_notes": "cross seller"},
            headers=seller_b_headers,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}",
            headers=seller_b_headers,
        ).status_code
        == 403
    )

    # Seller A staff rejects r_reject
    rej_http = client.patch(
        f"/businesses/{ctx['biz_a'].id}/returns/{r_reject_id}/reject",
        json={"decision_notes": "Expired window"},
        headers=staff_a_headers,
    )
    assert rej_http.status_code == 200
    assert rej_http.json()["status"] == "rejected"
    assert rej_http.json()["decision_notes"] == "Expired window"

    # Seller A staff drives r_done through approve -> status -> inspect -> complete
    assert (
        client.patch(
            f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/approve",
            json={"decision_notes": "Return approved"},
            headers=staff_a_headers,
        ).status_code
        == 200
    )
    for st in ("pickup_scheduled", "picked_up", "received"):
        assert (
            client.patch(
                f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/status",
                json={"status": st},
                headers=staff_a_headers,
            ).status_code
            == 200
        )
    assert (
        client.patch(
            f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/inspect",
            json={
                "items": [
                    {
                        "return_item_id": r_done_item_id,
                        "item_condition": "good",
                        "restock_quantity": 2,
                        "inspection_notes": "Resalable",
                    }
                ],
                "notes": "OK",
            },
            headers=staff_a_headers,
        ).status_code
        == 200
    )
    comp_resp = client.post(
        f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/complete",
        headers=staff_a_headers,
    )
    assert comp_resp.status_code == 200
    assert comp_resp.json()["status"] == "completed"
    assert comp_resp.json()["completed_at"] is not None

    # Repeat complete rejected with 400 and no duplicate restock
    assert (
        client.post(
            f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/complete",
            headers=staff_a_headers,
        ).status_code
        == 400
    )

    db_session.refresh(ctx["inv_a"])
    db_session.refresh(ctx["order"])
    db_session.refresh(ctx["so_a"])
    assert ctx["inv_a"].quantity_on_hand == 12
    assert db_session.query(InventoryMovement).count() == 1
    assert db_session.query(Refund).count() == 0
    assert db_session.query(SellerLedgerEntry).count() == 0
    assert ctx["order"].payment_status == "paid"
    assert ctx["order"].refund_status == "none"

    # Legacy seller return-refund endpoint MUST reject marketplace returns with HTTP 403
    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("Razorpay must not be called")),
    )
    blocked_refund = client.post(
        f"/businesses/{ctx['biz_a'].id}/returns/{r_done_id}/refund",
        headers=seller_a_headers,
    )
    assert blocked_refund.status_code == 403
    assert db_session.query(Refund).count() == 0

    # Admin oversight: non-admins blocked (403); MARKETPLACE_ADMIN inspects across all sellers
    assert client.get("/admin/returns", headers=cust_headers).status_code == 403
    assert client.get("/admin/returns", headers=seller_a_headers).status_code == 403
    assert (
        client.get(f"/admin/returns/{r_done_id}", headers=seller_a_headers).status_code
        == 403
    )

    admin_list = client.get("/admin/returns", headers=admin_headers)
    assert admin_list.status_code == 200
    assert admin_list.json()["total"] == 3

    admin_filtered = client.get(
        f"/admin/returns?business_id={ctx['biz_b'].id}",
        headers=admin_headers,
    )
    assert admin_filtered.status_code == 200
    assert admin_filtered.json()["total"] == 1

    assert (
        client.get(f"/admin/returns/{r_done_id}", headers=admin_headers).status_code
        == 200
    )
    assert (
        client.get(f"/admin/returns/{uuid.uuid4()}", headers=admin_headers).status_code
        == 404
    )
