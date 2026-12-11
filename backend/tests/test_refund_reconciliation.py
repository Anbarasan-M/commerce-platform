from decimal import Decimal
import uuid

import pytest

from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.services.refund_reconciliation_service import reconcile_refund


def _seed_refund(
    client,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    *,
    refund_status: str = "processing",
    refund_amount: Decimal = Decimal("500.00"),
    provider_refund_id: str | None = "rfnd_rec_001",
    provider_payment_id: str = "pay_rec_001",
) -> tuple[Order, Payment, Refund]:
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product,
        sku=f"RREC-{uuid.uuid4().hex[:6]}",
        price=Decimal("599.00"),
        status="active",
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
    order.payment_status = "paid"

    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        store_id=store.id,
        payment_number=f"PAY-RREC-{uuid.uuid4().hex[:6].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        provider_payment_id=provider_payment_id,
        amount=Decimal("1198.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    db_session.flush()

    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        refund_number=f"REF-RREC-{uuid.uuid4().hex[:6].upper()}",
        provider="razorpay",
        provider_refund_id=provider_refund_id,
        amount=refund_amount,
        currency="INR",
        status=refund_status,
    )
    db_session.add(refund)
    db_session.commit()
    db_session.refresh(order)
    db_session.refresh(payment)
    db_session.refresh(refund)
    return order, payment, refund


def test_reconcile_processing_refund_to_processed_updates_payment_and_order(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment, refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_proc_1",
        provider_payment_id="pay_proc_1",
    )

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_proc_1",
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        },
    )

    result = reconcile_refund(db_session, refund.id)
    db_session.commit()
    db_session.refresh(refund)
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "processed"
    assert refund.status == "processed"
    assert payment.status == "partially_refunded"
    assert order.payment_status == "partially_refunded"


def test_reconcile_processing_refund_to_failed(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    order, payment, refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_fail_1",
        provider_payment_id="pay_fail_1",
    )

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_fail_1",
            "amount": 50000,
            "currency": "INR",
            "status": "failed",
        },
    )

    result = reconcile_refund(db_session, refund.id)
    db_session.commit()
    db_session.refresh(refund)
    db_session.refresh(payment)
    db_session.refresh(order)

    assert result["local_status"] == "failed"
    assert refund.status == "failed"
    assert payment.status == "captured"
    assert order.payment_status == "paid"


def test_reconcile_processing_refund_still_pending_remains_processing(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, _, refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_pend_1",
        provider_payment_id="pay_pend_1",
    )

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_pend_1",
            "amount": 50000,
            "currency": "INR",
            "status": "pending",
        },
    )

    result = reconcile_refund(db_session, refund.id)
    db_session.refresh(refund)

    assert result["message"] == "Refund is still pending at gateway"
    assert refund.status == "processing"


def test_reconcile_processed_to_processed_no_change(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, _, refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processed",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_done_1",
        provider_payment_id="pay_done_1",
    )

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_done_1",
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
        },
    )

    result = reconcile_refund(db_session, refund.id)
    assert result["message"] == "Refund already reconciled"
    assert result["status"] == "processed"


def test_reconcile_conflicting_terminal_refund_states_flagged_not_overwritten(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # Case A: local failed, gateway processed -> preserve failed & flag
    _, _, failed_refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="failed",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_conf_a",
        provider_payment_id="pay_conf_a",
    )
    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_conf_a",
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
        },
    )
    res_a = reconcile_refund(db_session, failed_refund.id)
    db_session.refresh(failed_refund)
    assert res_a["message"] == "Terminal refund status preserved"
    assert res_a["reconciliation_required"] is True
    assert failed_refund.status == "failed"

    # Case B: local processed, gateway failed -> never downgrade
    _, _, proc_refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processed",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_conf_b",
        provider_payment_id="pay_conf_b",
    )
    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_conf_b",
            "amount": 50000,
            "currency": "INR",
            "status": "failed",
        },
    )
    res_b = reconcile_refund(db_session, proc_refund.id)
    db_session.refresh(proc_refund)
    assert res_b["message"] == "Terminal refund status preserved"
    assert res_b["reconciliation_required"] is True
    assert proc_refund.status == "processed"


def test_reconcile_refund_validations_and_missing_id(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    _, _, missing_id_refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        provider_refund_id=None,
    )
    with pytest.raises(ValueError, match="Razorpay refund ID missing"):
        reconcile_refund(db_session, missing_id_refund.id)

    _, _, refund = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_val_1",
        provider_payment_id="pay_val_1",
    )

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_val_1",
            "amount": 99999,
            "currency": "INR",
            "status": "processed",
        },
    )
    with pytest.raises(ValueError, match="Refund amount mismatch"):
        reconcile_refund(db_session, refund.id)

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda refund_id: {
            "id": refund_id,
            "payment_id": "pay_val_1",
            "amount": 50000,
            "currency": "USD",
            "status": "processed",
        },
    )
    with pytest.raises(ValueError, match="Refund currency mismatch"):
        reconcile_refund(db_session, refund.id)


def test_refund_reconciliation_creates_logs_for_reconciled_and_mismatch(
    client,
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # 4. Successful refund reconciliation creates a "reconciled" log
    _, _, r_ok = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="processing",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_log_ok",
        provider_payment_id="pay_log_ok",
    )
    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda rid: {
            "id": rid,
            "payment_id": "pay_log_ok",
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
        },
    )
    reconcile_refund(db_session, r_ok.id)
    db_session.commit()

    ok_log = (
        db_session.query(ReconciliationLog)
        .filter(
            ReconciliationLog.entity_type == "refund",
            ReconciliationLog.entity_id == r_ok.id,
        )
        .one()
    )
    assert ok_log.local_status_before == "processing"
    assert ok_log.gateway_status == "processed"
    assert ok_log.local_status_after == "processed"
    assert ok_log.outcome == "reconciled"

    # 5. Conflicting refund terminal states create a "mismatch" log
    _, _, r_mis = _seed_refund(
        client, db_session, create_user, create_business_with_membership,
        create_store, create_product, create_variant,
        refund_status="failed",
        refund_amount=Decimal("500.00"),
        provider_refund_id="rfnd_log_mis",
        provider_payment_id="pay_log_mis",
    )
    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        lambda rid: {
            "id": rid,
            "payment_id": "pay_log_mis",
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
        },
    )
    reconcile_refund(db_session, r_mis.id)
    db_session.commit()

    mis_log = (
        db_session.query(ReconciliationLog)
        .filter(
            ReconciliationLog.entity_type == "refund",
            ReconciliationLog.entity_id == r_mis.id,
        )
        .one()
    )
    assert mis_log.local_status_before == "failed"
    assert mis_log.gateway_status == "processed"
    assert mis_log.local_status_after == "failed"
    assert mis_log.outcome == "mismatch"
