from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.returns import Return
from app.models.shipment import Shipment, ShipmentItem


def test_idor_business_a_cannot_access_or_mutate_business_b_order_payment_shipment_return(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
):
    owner_a = create_user(email="tenant_a@example.com")
    owner_b = create_user(email="tenant_b@example.com")
    biz_a, _ = create_business_with_membership(user=owner_a, role="owner")
    biz_b, _ = create_business_with_membership(user=owner_b, role="owner")
    store_b = create_store(business=biz_b)
    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_b = create_variant(product=prod_b, sku="TENANT-B-1", price=Decimal("500.00"))

    cart_b = Cart(
        business_id=biz_b.id,
        store_id=store_b.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart_b)
    db_session.flush()

    order_b = Order(
        business_id=biz_b.id,
        store_id=store_b.id,
        cart_id=cart_b.id,
        order_number="ORD-TENANT-B-1",
        customer_name="Bob",
        customer_email="bob@example.com",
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
        status="delivered",
        payment_status="paid",
    )
    db_session.add(order_b)
    db_session.flush()

    order_item_b = OrderItem(
        order_id=order_b.id,
        product_id=prod_b.id,
        variant_id=var_b.id,
        product_name=prod_b.name,
        variant_name=var_b.name,
        sku=var_b.sku,
        quantity=1,
        unit_price=Decimal("500.00"),
        line_total=Decimal("500.00"),
    )
    db_session.add(order_item_b)
    db_session.flush()

    payment_b = Payment(
        order_id=order_b.id,
        business_id=biz_b.id,
        store_id=store_b.id,
        payment_number="PAY-TENANT-B-1",
        provider="razorpay",
        amount=Decimal("500.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment_b)

    shipment_b = Shipment(
        business_id=biz_b.id,
        order_id=order_b.id,
        shipment_number="SHP-TENANT-B-1",
        status="delivered",
        shipping_address=order_b.shipping_address,
    )
    db_session.add(shipment_b)
    db_session.flush()

    shipment_item_b = ShipmentItem(
        shipment_id=shipment_b.id,
        order_item_id=order_item_b.id,
        quantity=1,
    )
    db_session.add(shipment_item_b)

    return_b = Return(
        business_id=biz_b.id,
        order_id=order_b.id,
        return_number="RET-TENANT-B-1",
        status="requested",
        reason="Damaged",
    )
    db_session.add(return_b)
    db_session.commit()

    headers_a = auth_headers(owner_a)

    # Order IDOR checks using Owner A's valid business_id + Business B's order_id
    assert (
        client.get(
            f"/businesses/{biz_a.id}/orders/{order_b.id}", headers=headers_a
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/businesses/{biz_a.id}/orders/{order_b.id}/status",
            json={"status": "cancelled"},
            headers=headers_a,
        ).status_code
        == 400
    )

    # Payment & Refund IDOR checks
    assert (
        client.post(
            f"/businesses/{biz_a.id}/orders/{order_b.id}/payments",
            json={"provider": "razorpay"},
            headers=headers_a,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/businesses/{biz_a.id}/payments/{payment_b.id}/razorpay-order",
            headers=headers_a,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/businesses/{biz_a.id}/payments/{payment_b.id}/refunds",
            json={"reason": "IDOR", "speed_requested": "normal"},
            headers=headers_a,
        ).status_code
        == 400
    )

    # Shipment & Return IDOR checks
    assert (
        client.get(
            f"/businesses/{biz_a.id}/orders/{order_b.id}/shipments", headers=headers_a
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{biz_a.id}/shipments/{shipment_b.id}", headers=headers_a
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{biz_a.id}/returns/{return_b.id}", headers=headers_a
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/businesses/{biz_a.id}/returns/{return_b.id}/approve",
            json={"decision_notes": "IDOR"},
            headers=headers_a,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/businesses/{biz_a.id}/orders/{order_b.id}/returns",
            json={
                "reason": "IDOR",
                "items": [{"shipment_item_id": str(shipment_item_b.id), "quantity": 1}],
            },
            headers=headers_a,
        ).status_code
        == 400
    )


def test_idor_cross_business_catalog_inventory_and_cart_isolation(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
):
    owner_a = create_user(email="cat_a@example.com")
    owner_b = create_user(email="cat_b@example.com")
    biz_a, _ = create_business_with_membership(user=owner_a, role="owner")
    biz_b, _ = create_business_with_membership(user=owner_b, role="owner")
    store_a = create_store(business=biz_a)
    store_b = create_store(business=biz_b)

    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_b = create_variant(product=prod_b, sku="CAT-B-1", price=Decimal("100.00"))
    db_session.add(
        Inventory(variant_id=var_b.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    headers_a = auth_headers(owner_a)
    headers_b = auth_headers(owner_b)

    # Create category in Business B
    cat_b_resp = client.post(
        f"/businesses/{biz_b.id}/categories",
        json={"name": "Biz B Cat", "slug": "biz-b-cat"},
        headers=headers_b,
    )
    assert cat_b_resp.status_code == 201
    cat_b_id = cat_b_resp.json()["id"]

    # Business A cannot attach Business B's category to Business A's product
    prod_a_resp = client.post(
        f"/businesses/{biz_a.id}/stores/{store_a.id}/products",
        json={
            "name": "Biz A Prod",
            "slug": "biz-a-prod",
            "category_ids": [cat_b_id],
        },
        headers=headers_a,
    )
    assert prod_a_resp.status_code == 400

    # Business A cannot access Business B's product or inventory via Store A path
    assert (
        client.get(
            f"/businesses/{biz_a.id}/stores/{store_a.id}/products/{prod_b.id}",
            headers=headers_a,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/businesses/{biz_a.id}/stores/{store_a.id}/products/{prod_b.id}/variants/{var_b.id}/inventory/adjustments",
            json={"quantity_change": 5, "reason": "IDOR"},
            headers=headers_a,
        ).status_code
        == 400
    )

    # Storefront cart in Business A / Store A cannot add Business B's variant
    cart_a_session = client.post(
        f"/businesses/{biz_a.id}/stores/{store_a.id}/carts"
    ).json()["session_id"]
    add_resp = client.post(
        f"/businesses/{biz_a.id}/stores/{store_a.id}/carts/items",
        json={"variant_id": str(var_b.id), "quantity": 1},
        headers={"X-Cart-Session": cart_a_session},
    )
    assert add_resp.status_code == 400

    # Cart A cannot modify/delete a CartItem belonging to Cart B
    cart_b_session = client.post(
        f"/businesses/{biz_b.id}/stores/{store_b.id}/carts"
    ).json()["session_id"]
    cart_b_item_id = client.post(
        f"/businesses/{biz_b.id}/stores/{store_b.id}/carts/items",
        json={"variant_id": str(var_b.id), "quantity": 1},
        headers={"X-Cart-Session": cart_b_session},
    ).json()["items"][0]["id"]

    assert (
        client.patch(
            f"/businesses/{biz_a.id}/stores/{store_a.id}/carts/items/{cart_b_item_id}",
            json={"quantity": 2},
            headers={"X-Cart-Session": cart_a_session},
        ).status_code
        in {400, 404}
    )
    assert (
        client.delete(
            f"/businesses/{biz_a.id}/stores/{store_a.id}/carts/items/{cart_b_item_id}",
            headers={"X-Cart-Session": cart_a_session},
        ).status_code
        in {400, 404}
    )
