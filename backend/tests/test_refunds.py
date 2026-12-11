from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund


def _seed_captured_payment(
    client: TestClient,
    db_session,
    business,
    store,
    variant,
    amount: Decimal = Decimal("599.00"),
    provider_payment_id: str = "pay_rzp_ref_1",
) -> tuple[Order, Payment]:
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
    order.payment_status = "paid"

    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        provider_payment_id=provider_payment_id,
        amount=amount,
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    return order, payment


def test_initiate_partial_and_remaining_refund_success(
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
        product=product, sku="REF-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    _, payment = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("599.00")
    )
    url = f"/businesses/{business.id}/payments/{payment.id}/refunds"

    # Partial refund of 200.00
    part_resp = client.post(
        url,
        json={"amount": "200.00", "reason": "Partial return", "speed_requested": "normal"},
        headers=auth_headers(owner),
    )
    assert part_resp.status_code == 201
    part_data = part_resp.json()
    assert Decimal(part_data["amount"]) == Decimal("200.00")
    assert part_data["status"] == "pending"
    assert part_data["provider_refund_id"] is None

    # Exceeding remaining balance (399.00) -> 400
    over_resp = client.post(
        url,
        json={"amount": "450.00"},
        headers=auth_headers(owner),
    )
    assert over_resp.status_code == 400
    assert "exceeds available balance" in over_resp.json()["detail"]

    # Omitting amount refunds exact remaining balance (399.00)
    rem_resp = client.post(url, json={}, headers=auth_headers(owner))
    assert rem_resp.status_code == 201
    assert Decimal(rem_resp.json()["amount"]) == Decimal("399.00")

    # No balance left -> 400
    none_left = client.post(url, json={}, headers=auth_headers(owner))
    assert none_left.status_code == 400
    assert none_left.json()["detail"] == "No refundable balance available"


def test_initiate_refund_non_captured_and_role_guards(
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
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    from app.models.business_membership import BusinessMembership

    db_session.add(
        BusinessMembership(
            user_id=staff.id, business_id=business.id, role="staff", status="active"
        )
    )
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="REF-GUARD", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    _, payment = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("500.00")
    )
    url = f"/businesses/{business.id}/payments/{payment.id}/refunds"

    assert client.post(url, json={}).status_code == 401
    assert (
        client.post(url, json={}, headers=auth_headers(staff)).status_code == 403
    )

    payment.status = "initiated"
    db_session.commit()
    bad_status = client.post(url, json={}, headers=auth_headers(owner))
    assert bad_status.status_code == 400
    assert bad_status.json()["detail"] == "Only captured payments can be refunded"


def test_submit_refund_success_and_gateway_error_502(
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
    admin = create_user()
    business, _ = create_business_with_membership(user=admin, role="admin")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="REF-SUB", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    _, payment = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("599.00")
    )

    ref_1 = client.post(
        f"/businesses/{business.id}/payments/{payment.id}/refunds",
        json={"amount": "200.00"},
        headers=auth_headers(admin),
    ).json()["id"]

    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        lambda **kwargs: {
            "id": "rfnd_mock_123",
            "status": "pending",
            "amount": 20000,
            "currency": "INR",
            "payment_id": payment.provider_payment_id,
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )

    sub_url = f"/businesses/{business.id}/refunds/{ref_1}/submit"
    resp = client.post(sub_url, headers=auth_headers(admin))
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider_refund_id"] == "rfnd_mock_123"
    assert data["status"] == "pending"
    assert data["speed_processed"] == "normal"

    # Gateway timeout/failure on a second refund -> 502 and leaves status "processing"
    ref_2 = client.post(
        f"/businesses/{business.id}/payments/{payment.id}/refunds",
        json={"amount": "100.00"},
        headers=auth_headers(admin),
    ).json()["id"]

    def _boom(**kwargs):
        raise RuntimeError("Gateway timeout")

    monkeypatch.setattr("app.services.refund_service.create_razorpay_refund", _boom)
    fail_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_2}/submit",
        headers=auth_headers(admin),
    )
    assert fail_resp.status_code == 502

    ref_2_row = db_session.query(Refund).filter(Refund.id == uuid.UUID(ref_2)).first()
    assert ref_2_row.status == "processing"

    # Submitting a "processing" refund again returns 400
    repeat_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_2}/submit",
        headers=auth_headers(admin),
    )
    assert repeat_resp.status_code == 400
    assert repeat_resp.json()["detail"] == "Only pending refunds can be submitted"


def test_sync_refund_partial_and_full_updates_payment_status(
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
        product=product, sku="REF-SYNC", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order, payment = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("599.00")
    )

    ref_1 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number="REF-SYNC-1",
        provider="razorpay",
        provider_refund_id="rfnd_sync_1",
        amount=Decimal("399.00"),
        currency="INR",
        status="pending",
    )
    ref_2 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number="REF-SYNC-2",
        provider="razorpay",
        provider_refund_id="rfnd_sync_2",
        amount=Decimal("200.00"),
        currency="INR",
        status="pending",
    )
    ref_no_id = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number="REF-NO-ID",
        provider="razorpay",
        amount=Decimal("50.00"),
        currency="INR",
        status="pending",
    )
    db_session.add_all([ref_1, ref_2, ref_no_id])
    db_session.commit()

    # Syncing without provider_refund_id -> 400
    missing_id_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_no_id.id}/sync",
        headers=auth_headers(owner),
    )
    assert missing_id_resp.status_code == 400
    assert missing_id_resp.json()["detail"] == "Razorpay refund ID is missing"

    # Sync first refund (399.00) -> payment becomes partially_refunded
    monkeypatch.setattr(
        "app.services.refund_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": payment.provider_payment_id,
            "amount": 39900,
            "currency": "INR",
            "status": "processed",
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )
    sync_1 = client.post(
        f"/businesses/{business.id}/refunds/{ref_1.id}/sync",
        headers=auth_headers(owner),
    )
    assert sync_1.status_code == 200
    assert sync_1.json()["status"] == "processed"
    db_session.refresh(payment)
    assert payment.status == "partially_refunded"

    # Sync second refund (200.00) -> payment becomes refunded
    monkeypatch.setattr(
        "app.services.refund_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": payment.provider_payment_id,
            "amount": 20000,
            "currency": "INR",
            "status": "processed",
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )
    sync_2 = client.post(
        f"/businesses/{business.id}/refunds/{ref_2.id}/sync",
        headers=auth_headers(owner),
    )
    assert sync_2.status_code == 200
    db_session.refresh(payment)
    assert payment.status == "refunded"


def test_sync_refund_recalculates_order_payment_status_and_handles_failure(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="SYNC-ORD-1", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order, payment = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("599.00")
    )

    ref_failed = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_refund_id="rfnd_fail_sync",
        amount=Decimal("200.00"),
        currency="INR",
        status="pending",
    )
    ref_partial = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_refund_id="rfnd_ok_part_sync",
        amount=Decimal("200.00"),
        currency="INR",
        status="pending",
    )
    ref_rest = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_refund_id="rfnd_ok_rest_sync",
        amount=Decimal("399.00"),
        currency="INR",
        status="pending",
    )
    db_session.add_all([ref_failed, ref_partial, ref_rest])
    db_session.commit()

    # 1. Failed refund sync keeps payment captured and order paid
    monkeypatch.setattr(
        "app.services.refund_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": payment.provider_payment_id,
            "amount": 20000,
            "currency": "INR",
            "status": "failed",
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )
    fail_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_failed.id}/sync",
        headers=auth_headers(owner),
    )
    assert fail_resp.status_code == 200
    assert fail_resp.json()["status"] == "failed"
    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "captured"
    assert order.payment_status == "paid"

    # 2. Partial processed refund sync updates payment & order to partially_refunded
    monkeypatch.setattr(
        "app.services.refund_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": payment.provider_payment_id,
            "amount": 20000,
            "currency": "INR",
            "status": "processed",
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )
    part_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_partial.id}/sync",
        headers=auth_headers(owner),
    )
    assert part_resp.status_code == 200
    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "partially_refunded"
    assert order.payment_status == "partially_refunded"

    # 3. Remaining processed refund sync updates payment & order to refunded
    monkeypatch.setattr(
        "app.services.refund_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": payment.provider_payment_id,
            "amount": 39900,
            "currency": "INR",
            "status": "processed",
            "speed_requested": "normal",
            "speed_processed": "normal",
        },
    )
    full_resp = client.post(
        f"/businesses/{business.id}/refunds/{ref_rest.id}/sync",
        headers=auth_headers(owner),
    )
    assert full_resp.status_code == 200
    db_session.refresh(payment)
    db_session.refresh(order)
    assert payment.status == "refunded"
    assert order.payment_status == "refunded"


def test_list_business_refunds_pagination_filtering_and_sorting(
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
        product=product, sku="REF-PAG-1", price=Decimal("500.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=0)
    )
    db_session.commit()

    order_1, payment_1 = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("500.00"), provider_payment_id="pay_ref_pag_1"
    )
    order_2, payment_2 = _seed_captured_payment(
        client, db_session, business, store, variant, amount=Decimal("500.00"), provider_payment_id="pay_ref_pag_2"
    )

    r1 = Refund(
        payment_id=payment_1.id,
        order_id=order_1.id,
        refund_number="REF-PAG-1",
        provider="razorpay",
        amount=Decimal("100.00"),
        currency="INR",
        status="processed",
    )
    r2 = Refund(
        payment_id=payment_1.id,
        order_id=order_1.id,
        refund_number="REF-PAG-2",
        provider="razorpay",
        amount=Decimal("300.00"),
        currency="INR",
        status="pending",
    )
    r3 = Refund(
        payment_id=payment_2.id,
        order_id=order_2.id,
        refund_number="REF-PAG-3",
        provider="razorpay",
        amount=Decimal("200.00"),
        currency="INR",
        status="processed",
    )
    db_session.add_all([r1, r2, r3])
    db_session.commit()

    # Pagination
    resp = client.get(
        f"/businesses/{business.id}/refunds?page=2&page_size=2",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    assert resp.json()["total"] == 3
    assert resp.json()["total_pages"] == 2
    assert len(resp.json()["items"]) == 1

    # Filter by status=processed & order_id
    filt = client.get(
        f"/businesses/{business.id}/refunds?status=processed&order_id={order_1.id}",
        headers=auth_headers(owner),
    )
    assert filt.status_code == 200
    assert filt.json()["total"] == 1
    assert filt.json()["items"][0]["refund_number"] == "REF-PAG-1"

    # Sort by amount desc
    sorted_resp = client.get(
        f"/businesses/{business.id}/refunds?sort_by=amount&sort_order=desc",
        headers=auth_headers(owner),
    )
    assert sorted_resp.status_code == 200
    assert [Decimal(i["amount"]) for i in sorted_resp.json()["items"]] == [
        Decimal("300.00"),
        Decimal("200.00"),
        Decimal("100.00"),
    ]
