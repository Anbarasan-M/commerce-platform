from decimal import Decimal
import uuid

import pytest

from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment

from app.services.payment_reconciliation_service import (
    reconcile_payment,
)


def test_reconcile_pending_payment_to_captured(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # Create business and store
    owner = create_user()

    business, _ = create_business_with_membership(
        user=owner,
        role="owner",
    )

    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store,
        status="active",
    )

    variant = create_variant(
        product=product,
        sku="REC-001",
        price=Decimal("599.00"),
        status="active",
    )

    db_session.add(
        Inventory(
            variant_id=variant.id,
            quantity_on_hand=10,
            reserved_quantity=0,
        )
    )

    db_session.commit()

    # Create order through checkout
    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]

    client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={
            "variant_id": str(variant.id),
            "quantity": 2,
        },
        headers={"X-Cart-Session": session_id},
    )

    order_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Test Customer",
            "customer_email": "test@example.com",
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

    order = db_session.get(Order, uuid.UUID(order_id))

    # Create pending payment
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number="PAY-REC-001",
        provider="razorpay",
        provider_order_id="order_rec_001",
        amount=Decimal("1198.00"),
        currency="INR",
        status="pending",
    )

    db_session.add(payment)
    db_session.commit()

    # Mock Razorpay response
    gateway_response = {
        "id": "pay_rec_001",
        "order_id": "order_rec_001",
        "amount": 119800,
        "currency": "INR",
        "status": "captured",
        "method": "upi",
    }

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        lambda order_id: {"items": [gateway_response]},
    )

    # Execute reconciliation
    result = reconcile_payment(
        db_session,
        payment.id,
    )

    db_session.commit()

    # Verify
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "captured"
    assert payment.status == "captured"
    assert payment.provider_payment_id == "pay_rec_001"
    assert payment.payment_method == "upi"
    assert order.payment_status == "paid"


def _seed_order_and_payment(
    client,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    *,
    payment_status: str = "pending",
    provider_order_id: str = "order_rec_seed",
    provider_payment_id: str | None = None,
    amount: Decimal = Decimal("1198.00"),
) -> tuple[Order, Payment]:
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku=f"REC-{uuid.uuid4().hex[:6]}", price=Decimal("599.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]
    client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": 2},
        headers={"X-Cart-Session": session_id},
    )
    order_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Test Customer",
            "customer_email": "test@example.com",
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

    order = db_session.get(Order, uuid.UUID(order_id))
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-REC-{uuid.uuid4().hex[:6].upper()}",
        provider="razorpay",
        provider_order_id=provider_order_id,
        provider_payment_id=provider_payment_id,
        amount=amount,
        currency="INR",
        status=payment_status,
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    return order, payment


def test_reconcile_pending_to_authorized(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_auth_1",
        provider_payment_id="pay_auth_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_auth_1",
            "amount": 119800,
            "currency": "INR",
            "status": "authorized",
            "method": "card",
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.commit()
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "authorized"
    assert payment.status == "authorized"
    assert order.payment_status == "unpaid"


def test_reconcile_pending_to_failed(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_fail_1",
        provider_payment_id="pay_fail_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_fail_1",
            "amount": 119800,
            "currency": "INR",
            "status": "failed",
            "error_description": "Card declined",
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.commit()
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "failed"
    assert payment.status == "failed"
    assert payment.failure_reason == "Card declined"
    assert order.payment_status == "unpaid"


def test_reconcile_initiated_to_captured(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="initiated",
        provider_order_id="order_init_1",
        provider_payment_id="pay_init_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_init_1",
            "amount": 119800,
            "currency": "INR",
            "status": "captured",
            "method": "netbanking",
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.commit()
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "captured"
    assert payment.status == "captured"
    assert order.payment_status == "paid"


def test_reconcile_captured_to_failed_preserves_captured(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="captured",
        provider_order_id="order_cap_1",
        provider_payment_id="pay_cap_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_cap_1",
            "amount": 119800,
            "currency": "INR",
            "status": "failed",
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.refresh(payment)

    assert result["message"] == "Terminal payment status preserved"
    assert result["local_status"] == "captured"
    assert result["gateway_status"] == "failed"
    assert result["reconciliation_required"] is True
    assert payment.status == "captured"


def test_reconcile_failed_to_captured_preserves_failed(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="failed",
        provider_order_id="order_fail_term",
        provider_payment_id="pay_fail_term",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_fail_term",
            "amount": 119800,
            "currency": "INR",
            "status": "captured",
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["message"] == "Terminal payment status preserved"
    assert result["local_status"] == "failed"
    assert result["gateway_status"] == "captured"
    assert result["reconciliation_required"] is True
    assert payment.status == "failed"
    assert order.payment_status == "unpaid"


def test_reconcile_amount_mismatch_raises_value_error(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_amt_1",
        provider_payment_id="pay_amt_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_amt_1",
            "amount": 99999,
            "currency": "INR",
            "status": "captured",
        },
    )

    with pytest.raises(ValueError, match="Payment amount mismatch"):
        reconcile_payment(db_session, payment.id)


def test_reconcile_currency_mismatch_raises_value_error(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_cur_1",
        provider_payment_id="pay_cur_1",
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda payment_id: {
            "id": payment_id,
            "order_id": "order_cur_1",
            "amount": 119800,
            "currency": "USD",
            "status": "captured",
        },
    )

    with pytest.raises(ValueError, match="Payment currency mismatch"):
        reconcile_payment(db_session, payment.id)


def test_reconcile_missing_payment_id_fetches_by_order_id(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_lookup_1",
        provider_payment_id=None,
    )

    called_order_ids = []

    def _fake_order_payments(order_id):
        called_order_ids.append(order_id)
        return {
            "items": [
                {
                    "id": "pay_from_order_1",
                    "order_id": "order_lookup_1",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                    "method": "upi",
                }
            ]
        }

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        _fake_order_payments,
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.commit()
    db_session.refresh(payment)

    assert called_order_ids == ["order_lookup_1"]
    assert result["local_status"] == "captured"
    assert payment.provider_payment_id == "pay_from_order_1"


def test_reconcile_multiple_matching_payments_does_not_update(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment = _seed_order_and_payment(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        payment_status="pending",
        provider_order_id="order_multi_1",
        provider_payment_id=None,
    )

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        lambda order_id: {
            "items": [
                {
                    "id": "pay_m_1",
                    "order_id": "order_multi_1",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "failed",
                },
                {
                    "id": "pay_m_2",
                    "order_id": "order_multi_1",
                    "amount": 119800,
                    "currency": "INR",
                    "status": "captured",
                },
            ]
        },
    )

    result = reconcile_payment(db_session, payment.id)
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["message"] == "Unable to uniquely identify gateway payment"
    assert result["matches"] == 2
    assert payment.status == "pending"
    assert payment.provider_payment_id is None
    assert order.payment_status == "unpaid"