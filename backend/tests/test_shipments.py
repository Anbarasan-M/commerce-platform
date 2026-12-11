from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from app.models.cart import Cart
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.shipment import Shipment
from app.schemas.shipment import ShipmentCreate, ShipmentItemCreate
from app.services.shipment_service import create_shipment


_SHIPPING_ADDRESS = {
    "address_line_1": "123 Anna Salai",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postal_code": "600032",
    "country_code": "IN",
}


def _seed_order_with_item(
    db_session,
    business,
    store,
    *,
    status: str = "processing",
    quantity: int = 5,
    product_name: str = "Cotton Shirt",
) -> tuple[Order, OrderItem]:
    cart = Cart(
        business_id=business.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}",
        business_id=business.id,
        store_id=store.id,
        cart_id=cart.id,
        customer_name="Anbarasan",
        customer_email="anbu@gmail.com",
        customer_phone="+919876543210",
        shipping_address=_SHIPPING_ADDRESS,
        subtotal=Decimal("500.00") * quantity,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("500.00") * quantity,
        status=status,
        payment_status="paid",
    )
    db_session.add(order)
    db_session.flush()

    order_item = OrderItem(
        order_id=order.id,
        product_id=None,
        variant_id=None,
        product_name=product_name,
        variant_name="M",
        sku=f"SKU-{uuid.uuid4().hex[:6].upper()}",
        quantity=quantity,
        unit_price=Decimal("500.00"),
        line_total=Decimal("500.00") * quantity,
    )
    db_session.add(order_item)
    db_session.commit()
    db_session.refresh(order)
    db_session.refresh(order_item)
    return order, order_item


def test_create_shipment_success_creates_items_and_initial_tracking_event(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, order_item = _seed_order_with_item(
        db_session, business, store, status="processing", quantity=5
    )

    shipment = create_shipment(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        shipment_data=ShipmentCreate(
            items=[ShipmentItemCreate(order_item_id=order_item.id, quantity=3)],
            carrier="Delhivery",
            shipping_method="express",
            tracking_number="TRK123456",
        ),
    )

    assert shipment.business_id == business.id
    assert shipment.order_id == order.id
    assert shipment.shipment_number.startswith("SHP-")
    assert shipment.carrier == "Delhivery"
    assert shipment.shipping_method == "express"
    assert shipment.tracking_number == "TRK123456"
    assert shipment.status == "pending"
    assert shipment.shipping_address == _SHIPPING_ADDRESS
    assert len(shipment.items) == 1
    assert shipment.items[0].order_item_id == order_item.id
    assert shipment.items[0].quantity == 3
    assert len(shipment.tracking_events) == 1
    assert shipment.tracking_events[0].status == "pending"
    assert shipment.tracking_events[0].description == "Shipment created"


def test_create_shipment_partial_allocations_and_cancelled_shipment_ignored(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, order_item = _seed_order_with_item(
        db_session, business, store, status="processing", quantity=5, product_name="Jacket"
    )

    # First shipment takes 3 units
    first = create_shipment(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        shipment_data=ShipmentCreate(
            items=[ShipmentItemCreate(order_item_id=order_item.id, quantity=3)]
        ),
    )
    assert first.items[0].quantity == 3

    # A cancelled shipment for 4 units should not block remaining capacity
    cancelled = create_shipment(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        shipment_data=ShipmentCreate(
            items=[ShipmentItemCreate(order_item_id=order_item.id, quantity=2)]
        ),
    )
    cancelled.status = "cancelled"
    db_session.commit()

    # Second active shipment can still take remaining 2 units
    second = create_shipment(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        shipment_data=ShipmentCreate(
            items=[ShipmentItemCreate(order_item_id=order_item.id, quantity=2)]
        ),
    )
    assert second.items[0].quantity == 2

    # Exceeding remaining 0 units raises ValueError
    with pytest.raises(
        ValueError,
        match="Cannot allocate 1 units of Jacket. Only 0 units remain.",
    ):
        create_shipment(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            shipment_data=ShipmentCreate(
                items=[ShipmentItemCreate(order_item_id=order_item.id, quantity=1)]
            ),
        )


def test_create_shipment_order_not_found_or_wrong_business_raises(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    biz_a, _ = create_business_with_membership(user=owner, role="owner")
    biz_b, _ = create_business_with_membership(user=owner, role="owner")
    store_b = create_store(business=biz_b)
    order_b, item_b = _seed_order_with_item(db_session, biz_b, store_b)

    for target_order, target_item in [
        (uuid.uuid4(), uuid.uuid4()),
        (order_b.id, item_b.id),
    ]:
        with pytest.raises(ValueError, match="Order not found"):
            create_shipment(
                db=db_session,
                business_id=biz_a.id,
                order_id=target_order,
                shipment_data=ShipmentCreate(
                    items=[ShipmentItemCreate(order_item_id=target_item, quantity=1)]
                ),
            )


def test_create_shipment_non_processing_order_raises(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    for bad_status in ["pending", "confirmed", "shipped", "cancelled"]:
        order, item = _seed_order_with_item(
            db_session, business, store, status=bad_status
        )
        with pytest.raises(
            ValueError,
            match="Shipments can only be created for orders in processing status",
        ):
            create_shipment(
                db=db_session,
                business_id=business.id,
                order_id=order.id,
                shipment_data=ShipmentCreate(
                    items=[ShipmentItemCreate(order_item_id=item.id, quantity=1)]
                ),
            )


def test_create_shipment_duplicate_order_items_raises(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, item = _seed_order_with_item(
        db_session, business, store, status="processing", quantity=5
    )

    with pytest.raises(ValueError, match="Duplicate order items are not allowed"):
        create_shipment(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            shipment_data=ShipmentCreate(
                items=[
                    ShipmentItemCreate(order_item_id=item.id, quantity=1),
                    ShipmentItemCreate(order_item_id=item.id, quantity=2),
                ]
            ),
        )


def test_create_shipment_foreign_order_item_raises(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order_1, _ = _seed_order_with_item(db_session, business, store, status="processing")
    _, item_2 = _seed_order_with_item(db_session, business, store, status="processing")

    with pytest.raises(
        ValueError,
        match="One or more order items do not belong to this order",
    ):
        create_shipment(
            db=db_session,
            business_id=business.id,
            order_id=order_1.id,
            shipment_data=ShipmentCreate(
                items=[ShipmentItemCreate(order_item_id=item_2.id, quantity=1)]
            ),
        )



def test_shipment_api_full_lifecycle_and_retrieval_endpoints(
    client,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.inventory import Inventory
    from app.models.inventory_movement import InventoryMovement

    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, name="Shoes", status="active")
    variant = create_variant(
        product=product, sku="SHOE-SHP-1", price=Decimal("1000.00"), status="active"
    )
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=2)
    db_session.add(inventory)

    order, order_item = _seed_order_with_item(
        db_session, business, store, status="processing", quantity=2, product_name="Shoes"
    )
    order_item.product_id = product.id
    order_item.variant_id = variant.id
    db_session.commit()

    # 1. Create shipment via API
    create_resp = client.post(
        f"/businesses/{business.id}/orders/{order.id}/shipments",
        json={
            "items": [{"order_item_id": str(order_item.id), "quantity": 2}],
            "carrier": "Delhivery",
            "shipping_method": "express",
            "tracking_number": "TRK-API-001",
        },
        headers=auth_headers(staff),
    )
    assert create_resp.status_code == 201
    shipment_id = create_resp.json()["id"]
    assert create_resp.json()["status"] == "pending"

    # 2. List shipments for order
    list_resp = client.get(
        f"/businesses/{business.id}/orders/{order.id}/shipments",
        headers=auth_headers(staff),
    )
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["id"] == shipment_id

    # 3. Invalid jump pending -> shipped returns 400
    bad_jump = client.patch(
        f"/businesses/{business.id}/shipments/{shipment_id}/status",
        json={"status": "shipped"},
        headers=auth_headers(staff),
    )
    assert bad_jump.status_code == 400
    assert "Cannot change shipment status from pending to shipped" in bad_jump.json()["detail"]

    # 4. Walk full lifecycle: ready_to_ship -> shipped -> in_transit -> out_for_delivery -> delivered
    status_url = f"/businesses/{business.id}/shipments/{shipment_id}/status"
    for next_status, desc, loc in [
        ("ready_to_ship", "Packed", "Chennai Warehouse"),
        ("shipped", "Handed over", "Chennai Hub"),
        ("in_transit", "In transit", "Bengaluru Hub"),
        ("out_for_delivery", "Out for delivery", "Chennai South"),
        ("delivered", "Delivered", "Chennai"),
    ]:
        step_resp = client.patch(
            status_url,
            json={"status": next_status, "description": desc, "location": loc},
            headers=auth_headers(staff),
        )
        assert step_resp.status_code == 200
        assert step_resp.json()["status"] == next_status

    # Verify inventory deduction, sale movement, and order status sync
    db_session.refresh(inventory)
    db_session.refresh(order)
    assert inventory.quantity_on_hand == 8
    assert inventory.reserved_quantity == 0
    assert order.status == "delivered"

    movement = (
        db_session.query(InventoryMovement)
        .filter(InventoryMovement.inventory_id == inventory.id)
        .first()
    )
    assert movement is not None
    assert movement.movement_type == "sale"
    assert movement.quantity_change == -2

    # 5. Get shipment detail & tracking history
    detail_resp = client.get(
        f"/businesses/{business.id}/shipments/{shipment_id}",
        headers=auth_headers(staff),
    )
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["shipped_at"] is not None
    assert detail["delivered_at"] is not None
    assert len(detail["tracking_events"]) == 6

    tracking_resp = client.get(
        f"/businesses/{business.id}/shipments/{shipment_id}/tracking",
        headers=auth_headers(staff),
    )
    assert tracking_resp.status_code == 200
    assert [e["status"] for e in tracking_resp.json()] == [
        "pending",
        "ready_to_ship",
        "shipped",
        "in_transit",
        "out_for_delivery",
        "delivered",
    ]


def test_shipment_api_not_found_and_auth_guards(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    assert (
        client.get(
            f"/businesses/{business.id}/orders/{uuid.uuid4()}/shipments"
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/businesses/{business.id}/orders/{uuid.uuid4()}/shipments",
            headers=auth_headers(outsider),
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/businesses/{business.id}/shipments/{uuid.uuid4()}",
            headers=auth_headers(owner),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{business.id}/shipments/{uuid.uuid4()}/tracking",
            headers=auth_headers(owner),
        ).status_code
        == 404
    )


def test_multiple_shipments_partial_delivery_keeps_order_shipped_until_all_delivered(
    client,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.inventory import Inventory
    from app.models.payment import Payment

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="MULTI-SHP-1", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    # 1. Checkout two units
    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]
    assert (
        client.post(
            f"/businesses/{business.id}/stores/{store.id}/carts/items",
            json={"variant_id": str(variant.id), "quantity": 2},
            headers={"X-Cart-Session": session_id},
        ).status_code
        == 200
    )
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
    order_data = checkout_resp.json()
    order_id = uuid.UUID(order_data["id"])
    order_item_id = order_data["items"][0]["id"]

    order = db_session.get(Order, order_id)
    order.payment_status = "paid"
    db_session.add(
        Payment(
            order_id=order.id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
            amount=order.total_amount,
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()

    for next_status in ("confirmed", "processing"):
        assert (
            client.patch(
                f"/businesses/{business.id}/orders/{order_id}/status",
                json={"status": next_status},
                headers=auth_headers(owner),
            ).status_code
            == 200
        )

    # 2. Create two shipments, each containing one unit
    shp_1 = client.post(
        f"/businesses/{business.id}/orders/{order_id}/shipments",
        json={
            "carrier_name": "Delhivery",
            "tracking_number": "TRK-PART-1",
            "items": [{"order_item_id": order_item_id, "quantity": 1}],
        },
        headers=auth_headers(owner),
    )
    assert shp_1.status_code == 201
    shp_1_id = shp_1.json()["id"]

    shp_2 = client.post(
        f"/businesses/{business.id}/orders/{order_id}/shipments",
        json={
            "carrier_name": "Delhivery",
            "tracking_number": "TRK-PART-2",
            "items": [{"order_item_id": order_item_id, "quantity": 1}],
        },
        headers=auth_headers(owner),
    )
    assert shp_2.status_code == 201
    shp_2_id = shp_2.json()["id"]

    # 3. Ship both shipments
    for shp_id in (shp_1_id, shp_2_id):
        for status_val in ("ready_to_ship", "shipped"):
            assert (
                client.patch(
                    f"/businesses/{business.id}/shipments/{shp_id}/status",
                    json={"status": status_val},
                    headers=auth_headers(owner),
                ).status_code
                == 200
            )

    db_session.refresh(order)
    assert order.status == "shipped"

    # 4. Deliver the first shipment
    for status_val in ("in_transit", "out_for_delivery", "delivered"):
        assert (
            client.patch(
                f"/businesses/{business.id}/shipments/{shp_1_id}/status",
                json={"status": status_val},
                headers=auth_headers(owner),
            ).status_code
            == 200
        )

    # 5. Assert order status is still shipped
    db_session.refresh(order)
    assert order.status == "shipped"

    # 6. Deliver the second shipment
    for status_val in ("in_transit", "out_for_delivery", "delivered"):
        assert (
            client.patch(
                f"/businesses/{business.id}/shipments/{shp_2_id}/status",
                json={"status": status_val},
                headers=auth_headers(owner),
            ).status_code
            == 200
        )

    # 7. Assert order status becomes delivered
    db_session.refresh(order)
    assert order.status == "delivered"


def test_list_business_shipments_pagination_filtering_and_sorting(
    client,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    order_1, _ = _seed_order_with_item(db_session, business, store, status="processing", quantity=2)
    order_2, _ = _seed_order_with_item(db_session, business, store, status="processing", quantity=2)

    s1 = Shipment(
        business_id=business.id,
        order_id=order_1.id,
        shipment_number="SHP-PAG-1",
        status="pending",
        shipping_address=_SHIPPING_ADDRESS,
    )
    s2 = Shipment(
        business_id=business.id,
        order_id=order_1.id,
        shipment_number="SHP-PAG-2",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
    )
    s3 = Shipment(
        business_id=business.id,
        order_id=order_2.id,
        shipment_number="SHP-PAG-3",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
    )
    db_session.add_all([s1, s2, s3])
    db_session.commit()

    # Pagination
    resp = client.get(
        f"/businesses/{business.id}/shipments?page=2&page_size=2",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3
    assert body["page"] == 2
    assert body["page_size"] == 2
    assert body["total_pages"] == 2
    assert len(body["items"]) == 1

    # Filter by status and order_id
    filt = client.get(
        f"/businesses/{business.id}/shipments?status=delivered&order_id={order_1.id}",
        headers=auth_headers(owner),
    )
    assert filt.status_code == 200
    assert filt.json()["total"] == 1
    assert filt.json()["items"][0]["shipment_number"] == "SHP-PAG-2"

    # Sort by status asc
    sorted_resp = client.get(
        f"/businesses/{business.id}/shipments?sort_by=status&sort_order=asc",
        headers=auth_headers(owner),
    )
    assert sorted_resp.status_code == 200
    statuses = [item["status"] for item in sorted_resp.json()["items"]]
    assert statuses == ["delivered", "delivered", "pending"]
