from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.payment import Payment


_SHIPPING_ADDRESS = {
    "address_line_1": "123 Anna Salai",
    "address_line_2": "Near Guindy",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postal_code": "600032",
    "country_code": "IN",
}


def _checkout_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/stores/{store_id}/carts/checkout"


def _orders_url(business_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/orders"


def _order_detail_url(business_id: uuid.UUID, order_id: uuid.UUID) -> str:
    return f"{_orders_url(business_id)}/{order_id}"


def _order_status_url(business_id: uuid.UUID, order_id: uuid.UUID) -> str:
    return f"{_order_detail_url(business_id, order_id)}/status"


def _seed_checked_out_order(
    client: TestClient,
    db_session,
    business,
    store,
    variant,
    quantity: int = 2,
):
    cart_resp = client.post(f"/businesses/{business.id}/stores/{store.id}/carts")
    assert cart_resp.status_code == 201
    session_id = cart_resp.json()["session_id"]

    add_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": quantity},
        headers={"X-Cart-Session": session_id},
    )
    assert add_resp.status_code == 200

    checkout_resp = client.post(
        _checkout_url(business.id, store.id),
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
            "customer_phone": "+919876543210",
            "shipping_address": _SHIPPING_ADDRESS,
        },
        headers={"X-Cart-Session": session_id},
    )
    assert checkout_resp.status_code == 201
    return checkout_resp.json(), session_id


def test_checkout_success_reserves_stock_and_converts_cart(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, name="Shirt", status="active")
    variant = create_variant(
        product=product, name="M", sku="SHIRT-M", price=Decimal("500.00"), status="active"
    )
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, session_id = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=3
    )

    assert order_data["status"] == "pending"
    assert order_data["payment_status"] == "unpaid"
    assert Decimal(order_data["subtotal"]) == Decimal("1500.00")
    assert Decimal(order_data["total_amount"]) == Decimal("1500.00")
    assert len(order_data["items"]) == 1
    assert order_data["items"][0]["sku"] == "SHIRT-M"
    assert order_data["items"][0]["quantity"] == 3

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 10
    assert inventory.reserved_quantity == 3

    cart = db_session.query(Cart).filter(Cart.session_id == uuid.UUID(session_id)).first()
    assert cart.status == "converted"


def test_checkout_empty_cart_returns_400(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    session_id = client.post(f"/businesses/{business.id}/stores/{store.id}/carts").json()[
        "session_id"
    ]

    response = client.post(
        _checkout_url(business.id, store.id),
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
            "customer_phone": "+919876543210",
            "shipping_address": _SHIPPING_ADDRESS,
        },
        headers={"X-Cart-Session": session_id},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Cannot checkout an empty cart"


def test_list_and_get_order_success_and_guards(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, sku="ORD-GET-1", status="active")
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(client, db_session, business, store, variant)
    order_id = uuid.UUID(order_data["id"])

    list_resp = client.get(_orders_url(business.id), headers=auth_headers(staff))
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["total"] == 1
    assert body["page"] == 1
    assert body["page_size"] == 10
    assert body["total_pages"] == 1
    assert len(body["items"]) == 1
    assert body["items"][0]["id"] == order_data["id"]

    get_resp = client.get(_order_detail_url(business.id, order_id), headers=auth_headers(staff))
    assert get_resp.status_code == 200
    assert get_resp.json()["order_number"] == order_data["order_number"]

    not_found = client.get(
        _order_detail_url(business.id, uuid.uuid4()), headers=auth_headers(staff)
    )
    assert not_found.status_code == 404

    assert client.get(_orders_url(business.id)).status_code == 401
    assert client.get(_orders_url(business.id), headers=auth_headers(outsider)).status_code == 403


def test_order_status_full_lifecycle_pending_to_delivered_deducts_stock_on_ship(
    client: TestClient,
    db_session,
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
    variant = create_variant(product=product, sku="SHIP-1", status="active")
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=4
    )
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()
    status_url = _order_status_url(business.id, order_id)

    for next_status in ["confirmed", "processing"]:
        resp = client.patch(
            status_url, json={"status": next_status}, headers=auth_headers(staff)
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == next_status

    # Direct processing -> shipped via order status endpoint is now blocked (must go through shipments)
    direct_ship = client.patch(
        status_url, json={"status": "shipped"}, headers=auth_headers(staff)
    )
    assert direct_ship.status_code == 400
    assert (
        direct_ship.json()["detail"]
        == "Cannot change order status from processing to shipped"
    )

    # Create and ship via Shipments API -> deducts physical stock, releases reservation, and moves order to shipped
    order_item_id = order_data["items"][0]["id"]
    shipment_resp = client.post(
        f"/businesses/{business.id}/orders/{order_id}/shipments",
        json={"items": [{"order_item_id": order_item_id, "quantity": 4}]},
        headers=auth_headers(staff),
    )
    assert shipment_resp.status_code == 201
    shipment_id = shipment_resp.json()["id"]

    assert (
        client.patch(
            f"/businesses/{business.id}/shipments/{shipment_id}/status",
            json={"status": "ready_to_ship"},
            headers=auth_headers(staff),
        ).status_code
        == 200
    )
    ship_resp = client.patch(
        f"/businesses/{business.id}/shipments/{shipment_id}/status",
        json={"status": "shipped"},
        headers=auth_headers(staff),
    )
    assert ship_resp.status_code == 200
    assert ship_resp.json()["status"] == "shipped"

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 6
    assert inventory.reserved_quantity == 0

    movement = (
        db_session.query(InventoryMovement)
        .filter(InventoryMovement.inventory_id == inventory.id)
        .first()
    )
    assert movement is not None
    assert movement.movement_type == "sale"
    assert movement.quantity_change == -4
    assert movement.quantity_after == 6

    deliver_resp = client.patch(
        status_url, json={"status": "delivered"}, headers=auth_headers(staff)
    )
    assert deliver_resp.status_code == 200
    assert deliver_resp.json()["status"] == "delivered"


def test_order_status_cancel_releases_reserved_stock(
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
    variant = create_variant(product=product, sku="CANCEL-1", status="active")
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=3
    )
    order_id = uuid.UUID(order_data["id"])

    db_session.refresh(inventory)
    assert inventory.reserved_quantity == 3

    cancel_resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 10
    assert inventory.reserved_quantity == 0


def test_order_status_invalid_transitions_return_400(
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
    variant = create_variant(product=product, sku="INV-TRANS", status="active")
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(client, db_session, business, store, variant)
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()
    status_url = _order_status_url(business.id, order_id)

    # Cannot jump directly from pending to shipped or delivered
    for bad_target in ["shipped", "delivered"]:
        resp = client.patch(
            status_url, json={"status": bad_target}, headers=auth_headers(owner)
        )
        assert resp.status_code == 400
        assert (
            resp.json()["detail"]
            == f"Cannot change order status from pending to {bad_target}"
        )

    # Cancel, then try transitioning out of cancelled
    assert (
        client.patch(
            status_url, json={"status": "cancelled"}, headers=auth_headers(owner)
        ).status_code
        == 200
    )
    after_cancel = client.patch(
        status_url, json={"status": "confirmed"}, headers=auth_headers(owner)
    )
    assert after_cancel.status_code == 400
    assert (
        after_cancel.json()["detail"]
        == "Cannot change order status from cancelled to confirmed"
    )


def test_order_status_validation_missing_and_auth_guards(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    missing_url = _order_status_url(business.id, uuid.uuid4())

    assert client.patch(missing_url, json={"status": "confirmed"}).status_code == 401
    assert (
        client.patch(
            missing_url, json={"status": "confirmed"}, headers=auth_headers(outsider)
        ).status_code
        == 403
    )
    assert (
        client.patch(
            missing_url, json={"status": "invalid_state"}, headers=auth_headers(owner)
        ).status_code
        == 422
    )

    not_found = client.patch(
        missing_url, json={"status": "confirmed"}, headers=auth_headers(owner)
    )
    assert not_found.status_code == 400
    assert not_found.json()["detail"] == "Order not found"



def test_order_status_unpaid_order_cannot_confirm_process_or_ship(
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
    variant = create_variant(product=product, sku="UNPAID-ORD", status="active")
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(client, db_session, business, store, variant)
    status_url = _order_status_url(business.id, uuid.UUID(order_data["id"]))

    for target in ["confirmed", "processing", "shipped"]:
        resp = client.patch(
            status_url, json={"status": target}, headers=auth_headers(owner)
        )
        assert resp.status_code == 400
        assert (
            resp.json()["detail"]
            == f"Cannot move order to {target}. Outstanding amount: {order_data['total_amount']}"
        )



def test_order_status_partially_paid_cannot_confirm(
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
        product=product, sku="PART-PAID", price=Decimal("500.00"), status="active"
    )
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=2
    )
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("400.00"),
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "confirmed"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Cannot move order to confirmed. Outstanding amount: 600.00"


def test_order_status_partially_refunded_with_outstanding_balance_cannot_ship(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="PART-REF-SHIP", price=Decimal("500.00"), status="active"
    )
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=2
    )
    order_id = uuid.UUID(order_data["id"])
    status_url = _order_status_url(business.id, order_id)

    payment = Payment(
        order_id=order_id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("1000.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.commit()

    # Confirm and move to processing while fully paid
    assert client.patch(status_url, json={"status": "confirmed"}, headers=auth_headers(owner)).status_code == 200
    assert client.patch(status_url, json={"status": "processing"}, headers=auth_headers(owner)).status_code == 200

    # Partial refund of 300.00 leaves net_paid = 700.00 (< 1000.00)
    payment.status = "partially_refunded"
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order_id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("300.00"),
            currency="INR",
            status="processed",
        )
    )
    db_session.commit()

    ship_resp = client.patch(status_url, json={"status": "shipped"}, headers=auth_headers(owner))
    assert ship_resp.status_code == 400
    assert ship_resp.json()["detail"] == "Cannot move order to shipped. Outstanding amount: 300.00"


def test_order_status_fully_refunded_cannot_confirm(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="FULL-REF", price=Decimal("500.00"), status="active"
    )
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=1
    )
    order_id = uuid.UUID(order_data["id"])
    payment = Payment(
        order_id=order_id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        amount=Decimal("500.00"),
        currency="INR",
        status="refunded",
    )
    db_session.add(payment)
    db_session.flush()
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order_id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("500.00"),
            currency="INR",
            status="processed",
        )
    )
    db_session.commit()

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "confirmed"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Cannot move order to confirmed. Outstanding amount: 500.00"


def test_order_status_fully_paid_cancel_allows_and_releases_stock(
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
        product=product, sku="PAID-CANCEL", price=Decimal("500.00"), status="active"
    )
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=3
    )
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 10
    assert inventory.reserved_quantity == 0



def test_order_cancel_partially_refunded_payment_refunds_only_remaining_balance(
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
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="CAN-PART", price=Decimal("500.00"), status="active"
    )
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=2
    )
    order_id = uuid.UUID(order_data["id"])
    payment = Payment(
        order_id=order_id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_payment_id="pay_can_part_1",
        amount=Decimal("1000.00"),
        currency="INR",
        status="partially_refunded",
    )
    db_session.add(payment)
    db_session.flush()
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=order_id,
            refund_number="REF-PRIOR-1",
            provider="razorpay",
            provider_refund_id="rfnd_prior_1",
            amount=Decimal("300.00"),
            currency="INR",
            status="processed",
        )
    )
    db_session.commit()

    submitted = []
    monkeypatch.setattr(
        "app.services.order_service.submit_refund_to_razorpay",
        lambda db, business_id, refund_id: submitted.append(refund_id),
    )

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"

    refunds = db_session.query(Refund).filter(Refund.payment_id == payment.id).all()
    assert len(refunds) == 2
    new_refund = next(r for r in refunds if r.refund_number != "REF-PRIOR-1")
    assert Decimal(str(new_refund.amount)) == Decimal("700.00")
    assert submitted == [new_refund.id]


def test_order_cancel_pending_payment_creates_no_refund(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, sku="CAN-PEND", status="active")
    db_session.add(Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0))
    db_session.commit()

    order_data, _ = _seed_checked_out_order(client, db_session, business, store, variant)
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="pending",
        )
    )
    db_session.commit()

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert db_session.query(Refund).filter(Refund.order_id == order_id).count() == 0


def test_order_cancel_razorpay_submission_failure_keeps_cancellation_committed(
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
    from app.models.order import Order
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, sku="CAN-FAIL-SUB", status="active")
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, _ = _seed_checked_out_order(client, db_session, business, store, variant)
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_payment_id="pay_fail_sub_1",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="captured",
        )
    )
    db_session.commit()

    def _boom(**kwargs):
        raise RuntimeError("Razorpay unreachable")

    monkeypatch.setattr("app.services.order_service.submit_refund_to_razorpay", _boom)

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"

    order = db_session.query(Order).filter(Order.id == order_id).first()
    refund = db_session.query(Refund).filter(Refund.order_id == order_id).first()
    db_session.refresh(inventory)
    assert order.status == "cancelled"
    assert inventory.reserved_quantity == 0
    assert refund is not None
    assert refund.status == "pending"


def test_order_cancel_insufficient_reserved_inventory_rolls_back(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from app.models.order import Order
    from app.models.refund import Refund

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, sku="CAN-ROLLBACK", status="active")
    inventory = Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    db_session.add(inventory)
    db_session.commit()

    order_data, _ = _seed_checked_out_order(
        client, db_session, business, store, variant, quantity=3
    )
    order_id = uuid.UUID(order_data["id"])
    db_session.add(
        Payment(
            order_id=order_id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_payment_id="pay_rb_1",
            amount=Decimal(order_data["total_amount"]),
            currency="INR",
            status="captured",
        )
    )
    # Simulate corrupted/insufficient reserved stock
    inventory.reserved_quantity = 1
    db_session.commit()

    resp = client.patch(
        _order_status_url(business.id, order_id),
        json={"status": "cancelled"},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Reserved inventory is insufficient to cancel this order"

    order = db_session.query(Order).filter(Order.id == order_id).first()
    assert order.status == "pending"
    assert db_session.query(Refund).filter(Refund.order_id == order_id).count() == 0


def test_list_orders_pagination_filtering_and_sorting(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    from datetime import datetime, timedelta, timezone
    from app.models.order import Order

    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="PAG-1", price=Decimal("100.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=50, reserved_quantity=0)
    )
    db_session.commit()

    # Empty business returns 0 total, 0 total_pages
    empty_resp = client.get(_orders_url(business.id), headers=auth_headers(owner))
    assert empty_resp.status_code == 200
    assert empty_resp.json() == {
        "items": [],
        "total": 0,
        "page": 1,
        "page_size": 10,
        "total_pages": 0,
    }

    # Seed 5 orders with varying amounts, statuses, payment_statuses, and timestamps
    base_time = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    configs = [
        ("pending", "unpaid", 1, 0),
        ("confirmed", "paid", 3, 1),
        ("processing", "paid", 2, 2),
        ("processing", "paid", 5, 3),
        ("cancelled", "unpaid", 4, 4),
    ]
    created_ids = []
    for ord_status, pay_status, qty, day_offset in configs:
        order_data, _ = _seed_checked_out_order(
            client, db_session, business, store, variant, quantity=qty
        )
        ord_row = db_session.get(Order, uuid.UUID(order_data["id"]))
        ord_row.status = ord_status
        ord_row.payment_status = pay_status
        ord_row.created_at = base_time + timedelta(days=day_offset)
        created_ids.append(str(ord_row.id))
    db_session.commit()

    # Seed another business's order to verify isolation
    other_biz, _ = create_business_with_membership(user=owner, role="owner")
    other_store = create_store(business=other_biz)
    other_prod = create_product(business=other_biz, store=other_store, status="active")
    other_var = create_variant(
        product=other_prod, sku="PAG-OTHER", price=Decimal("100.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=other_var.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()
    _seed_checked_out_order(client, db_session, other_biz, other_store, other_var, quantity=1)

    # 1. Pagination: page 2 of page_size 2 -> 2 items, total 5, total_pages 3
    p2_resp = client.get(
        f"{_orders_url(business.id)}?page=2&page_size=2",
        headers=auth_headers(owner),
    )
    assert p2_resp.status_code == 200
    p2 = p2_resp.json()
    assert p2["total"] == 5
    assert p2["page"] == 2
    assert p2["page_size"] == 2
    assert p2["total_pages"] == 3
    assert len(p2["items"]) == 2
    # Default sort is created_at desc -> page 1 has offsets 4, 3; page 2 has 2, 1
    assert [item["id"] for item in p2["items"]] == [created_ids[2], created_ids[1]]

    # 2. Filter by status and payment_status
    filt_resp = client.get(
        f"{_orders_url(business.id)}?status=processing&payment_status=paid",
        headers=auth_headers(owner),
    )
    assert filt_resp.status_code == 200
    filt = filt_resp.json()
    assert filt["total"] == 2
    assert filt["total_pages"] == 1
    assert {item["id"] for item in filt["items"]} == {created_ids[2], created_ids[3]}

    # 3. Filter by date range (days 1..3)
    date_resp = client.get(
        _orders_url(business.id),
        params={
            "date_from": (base_time + timedelta(days=1)).isoformat(),
            "date_to": (base_time + timedelta(days=3)).isoformat(),
        },
        headers=auth_headers(owner),
    )
    assert date_resp.status_code == 200
    assert date_resp.json()["total"] == 3

    # 4. Sort by total_amount asc
    sort_resp = client.get(
        f"{_orders_url(business.id)}?sort_by=total_amount&sort_order=asc&page_size=5",
        headers=auth_headers(owner),
    )
    assert sort_resp.status_code == 200
    totals = [Decimal(item["total_amount"]) for item in sort_resp.json()["items"]]
    assert totals == [
        Decimal("100.00"),
        Decimal("200.00"),
        Decimal("300.00"),
        Decimal("400.00"),
        Decimal("500.00"),
    ]

    # 5. Validation guards on query params
    assert (
        client.get(
            f"{_orders_url(business.id)}?page=0", headers=auth_headers(owner)
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"{_orders_url(business.id)}?page_size=101", headers=auth_headers(owner)
        ).status_code
        == 422
    )
