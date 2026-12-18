from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import json
import uuid

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services.inventory_reservation_service import create_reservation_for_order_item
from app.services.payment_reconciliation_service import reconcile_payment
from app.services.payment_service import verify_marketplace_payment
from app.services.payment_webhook_service import enqueue_razorpay_webhook
from app.services.payment_webhook_worker import process_pending_webhook_events


def _seed_pg_marketplace_order(
    setup_db,
    *,
    stock: int = 5,
    qty: int = 2,
    provider_payment_id: str | None = None,
    price: Decimal = Decimal("500.00"),
):
    admin = User(
        first_name="PG",
        last_name="Admin",
        email=f"pg-h-adm-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="h",
        is_active=True,
    )
    setup_db.add(admin)
    setup_db.flush()
    setup_db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
    setup_db.flush()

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

    biz = Business(
        name="PG Hardening Biz",
        slug=f"pg-hb-{uuid.uuid4().hex[:8]}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    setup_db.add(biz)
    setup_db.flush()

    store = Store(
        business_id=biz.id,
        name="PG Store",
        slug=f"pg-hs-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    setup_db.add(store)
    setup_db.flush()

    prod = Product(
        business_id=biz.id,
        store_id=store.id,
        name="PG Item",
        slug=f"pg-prod-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    setup_db.add(prod)
    setup_db.flush()

    var = ProductVariant(
        product_id=prod.id,
        name="Default",
        sku=f"SKU-PG-{uuid.uuid4().hex[:6].upper()}",
        price=price,
        attributes={},
        status="active",
    )
    setup_db.add(var)
    setup_db.flush()

    inv = Inventory(
        variant_id=var.id,
        quantity_on_hand=stock,
        reserved_quantity=0,
    )
    setup_db.add(inv)
    setup_db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc),
    )
    setup_db.add(cart)
    setup_db.flush()

    total = price * qty
    order = Order(
        order_number=f"ORD-PGH-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="PG Guest",
        customer_email="pg.guest@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=total,
        total_amount=total,
        status="pending",
        payment_status="unpaid",
        refund_status="none",
    )
    setup_db.add(order)
    setup_db.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-PGH-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=total,
        total_amount=total,
    )
    setup_db.add(so)
    setup_db.flush()

    oi = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=prod.id,
        variant_id=var.id,
        product_name=prod.name,
        variant_name=var.name,
        sku=var.sku,
        quantity=qty,
        unit_price=price,
        line_total=total,
    )
    setup_db.add(oi)
    setup_db.flush()

    res = create_reservation_for_order_item(
        setup_db,
        inventory=inv,
        order_item=oi,
        marketplace_order_id=order.id,
        seller_order_id=so.id,
    )
    setup_db.flush()

    rzp_order_id = f"order_pgh_{uuid.uuid4().hex[:8]}"
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-PGH-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=rzp_order_id,
        provider_payment_id=provider_payment_id,
        amount=total,
        currency="INR",
        status="initiated",
    )
    setup_db.add(payment)
    setup_db.commit()

    return {
        "order_id": order.id,
        "order_number": order.order_number,
        "seller_order_id": so.id,
        "payment_id": payment.id,
        "rzp_order_id": rzp_order_id,
        "inventory_id": inv.id,
        "reservation_id": res.id,
        "amount_paise": int(total * 100),
    }


def test_postgres_reconcile_calls_gateway_outside_db_locks_and_supports_order_lookup(
    monkeypatch,
):
    pg_engine = create_engine(settings.DATABASE_URL)
    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    setup_db = SessionLocal()
    try:
        seeded = _seed_pg_marketplace_order(setup_db, provider_payment_id=None)
    finally:
        setup_db.close()

    timeline: list[str] = []

    def _sql_listener(conn, cursor, statement, parameters, context, executemany):
        upper = statement.upper()
        if "FOR UPDATE" in upper:
            if "FROM ORDERS" in upper:
                timeline.append("lock:order")
            elif "FROM SELLER_ORDERS" in upper:
                timeline.append("lock:seller_order")
            elif "FROM PAYMENTS" in upper:
                timeline.append("lock:payment")
        elif "FROM PAYMENTS" in upper:
            timeline.append("read:payment_hint")

    def _fake_order_payments(order_id):
        timeline.append("gateway:fetch_order_payments")
        return {
            "items": [
                {
                    "id": f"pay_pgh_{uuid.uuid4().hex[:8]}",
                    "order_id": seeded["rzp_order_id"],
                    "amount": seeded["amount_paise"],
                    "currency": "INR",
                    "status": "captured",
                    "method": "upi",
                    "fee": 2000,
                }
            ]
        }

    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        _fake_order_payments,
    )

    rec_db = SessionLocal()
    event.listen(pg_engine, "before_cursor_execute", _sql_listener)
    try:
        result = reconcile_payment(rec_db, seeded["payment_id"])
        rec_db.commit()
    finally:
        event.remove(pg_engine, "before_cursor_execute", _sql_listener)
        rec_db.close()

    assert result["result"] == "reconciled"
    assert result["local_status"] == "captured"
    # Verify gateway call occurred BEFORE any FOR UPDATE row locks
    assert timeline == [
        "read:payment_hint",
        "gateway:fetch_order_payments",
        "lock:order",
        "lock:seller_order",
        "lock:payment",
    ]

    check_db = SessionLocal()
    try:
        entries = (
            check_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == seeded["payment_id"]
                )
            )
            .scalars()
            .all()
        )
        assert len(entries) == 3  # gross_earning, marketplace_commission, gateway_fee
        inv = check_db.get(Inventory, seeded["inventory_id"])
        assert inv.reserved_quantity == 2
    finally:
        check_db.close()
        pg_engine.dispose()


def test_postgres_delayed_captured_webhook_after_failed_preserves_failed_and_logs_mismatch():
    pg_engine = create_engine(settings.DATABASE_URL)
    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    setup_db = SessionLocal()
    try:
        seeded = _seed_pg_marketplace_order(setup_db)
        rzp_pay_id = f"pay_delay_{uuid.uuid4().hex[:8]}"

        # 1. Enqueue and process payment.failed webhook
        evt_fail = f"evt_fail_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            setup_db,
            event_id=evt_fail,
            payload={
                "event": "payment.failed",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": rzp_pay_id,
                            "order_id": seeded["rzp_order_id"],
                            "amount": seeded["amount_paise"],
                            "currency": "INR",
                            "status": "failed",
                            "error_description": "Bank declined",
                        }
                    }
                },
            },
        )
        process_pending_webhook_events(setup_db, batch_size=10)

        inv = setup_db.get(Inventory, seeded["inventory_id"])
        res = setup_db.get(InventoryReservation, seeded["reservation_id"])
        assert inv.reserved_quantity == 0
        assert res.status == "released"

        # 2. Delayed payment.captured webhook arrives for the failed payment
        evt_cap = f"evt_cap_late_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            setup_db,
            event_id=evt_cap,
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": rzp_pay_id,
                            "order_id": seeded["rzp_order_id"],
                            "amount": seeded["amount_paise"],
                            "currency": "INR",
                            "status": "captured",
                            "method": "upi",
                        }
                    }
                },
            },
        )
        counts = process_pending_webhook_events(setup_db, batch_size=10)
        assert counts["failed"] == 1
        assert counts["processed"] == 0

        setup_db.expire_all()
        payment = setup_db.get(Payment, seeded["payment_id"])
        order = setup_db.get(Order, seeded["order_id"])
        inv = setup_db.get(Inventory, seeded["inventory_id"])
        assert payment.status == "failed"
        assert order.payment_status == "unpaid"
        assert inv.reserved_quantity == 0

        # Webhook event is marked failed (never silently ignored/processed), with no retry flood
        wh_evt = setup_db.execute(
            select(PaymentWebhookEvent).where(
                PaymentWebhookEvent.event_id == evt_cap
            )
        ).scalar_one()
        assert wh_evt.status == "failed"
        assert wh_evt.next_retry_at is None
        assert "manual reconciliation" in (wh_evt.processing_error or "").lower()

        # Auditable ReconciliationLog mismatch persisted
        mis_log = setup_db.execute(
            select(ReconciliationLog).where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == seeded["payment_id"],
                ReconciliationLog.outcome == "mismatch",
            )
        ).scalar_one()
        assert mis_log.local_status_before == "failed"
        assert mis_log.gateway_status == "captured"
        assert mis_log.local_status_after == "failed"

        # Zero ledger entries posted
        ledger_count = (
            setup_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == seeded["payment_id"]
                )
            )
            .scalars()
            .all()
        )
        assert len(ledger_count) == 0
    finally:
        setup_db.query(PaymentWebhookEvent).filter(
            PaymentWebhookEvent.event_id.in_([evt_fail, evt_cap])
        ).delete(synchronize_session=False)
        setup_db.commit()
        setup_db.close()
        pg_engine.dispose()


def test_postgres_concurrent_failed_and_captured_webhooks_stay_consistent():
    pg_engine = create_engine(settings.DATABASE_URL)
    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    setup_db = SessionLocal()
    try:
        seeded = _seed_pg_marketplace_order(setup_db)
        rzp_pay_id = f"pay_fc_{uuid.uuid4().hex[:8]}"
        evt_fail = f"evt_fc_fail_{uuid.uuid4().hex[:8]}"
        evt_cap = f"evt_fc_cap_{uuid.uuid4().hex[:8]}"

        enqueue_razorpay_webhook(
            setup_db,
            event_id=evt_fail,
            payload={
                "event": "payment.failed",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": rzp_pay_id,
                            "order_id": seeded["rzp_order_id"],
                            "amount": seeded["amount_paise"],
                            "currency": "INR",
                            "status": "failed",
                            "error_description": "Race fail",
                        }
                    }
                },
            },
        )
        enqueue_razorpay_webhook(
            setup_db,
            event_id=evt_cap,
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": rzp_pay_id,
                            "order_id": seeded["rzp_order_id"],
                            "amount": seeded["amount_paise"],
                            "currency": "INR",
                            "status": "captured",
                            "method": "upi",
                        }
                    }
                },
            },
        )
    finally:
        setup_db.close()

    def _run_worker(_):
        s = SessionLocal()
        try:
            return process_pending_webhook_events(s, batch_size=1)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_run_worker, range(2)))

    assert sum(r["claimed"] for r in results) == 2

    check_db = SessionLocal()
    try:
        payment = check_db.get(Payment, seeded["payment_id"])
        order = check_db.get(Order, seeded["order_id"])
        inv = check_db.get(Inventory, seeded["inventory_id"])
        res = check_db.get(InventoryReservation, seeded["reservation_id"])
        entries = (
            check_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == seeded["payment_id"]
                )
            )
            .scalars()
            .all()
        )

        # Two valid mutually consistent invariants:
        if payment.status == "captured":
            assert order.payment_status == "paid"
            assert inv.reserved_quantity == 2
            assert res.status == "reserved"
            assert len(entries) == 2  # gross_earning + marketplace_commission
        else:
            assert payment.status == "failed"
            assert order.payment_status == "unpaid"
            assert inv.reserved_quantity == 0
            assert res.status == "released"
            assert len(entries) == 0
    finally:
        check_db.query(PaymentWebhookEvent).filter(
            PaymentWebhookEvent.event_id.in_([evt_fail, evt_cap])
        ).delete(synchronize_session=False)
        check_db.commit()
        check_db.close()
        pg_engine.dispose()


def test_postgres_concurrent_verify_and_reconcile_without_provider_payment_id(
    monkeypatch,
):
    pg_engine = create_engine(settings.DATABASE_URL)
    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    setup_db = SessionLocal()
    try:
        seeded = _seed_pg_marketplace_order(setup_db, provider_payment_id=None)
    finally:
        setup_db.close()

    rzp_pay_id = f"pay_vr_{uuid.uuid4().hex[:8]}"
    gw_item = {
        "id": rzp_pay_id,
        "order_id": seeded["rzp_order_id"],
        "amount": seeded["amount_paise"],
        "currency": "INR",
        "status": "captured",
        "method": "card",
        "captured": True,
        "fee": 1500,
    }

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda pid: gw_item,
    )
    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_payment",
        lambda pid: gw_item,
    )
    monkeypatch.setattr(
        "app.services.payment_reconciliation_service.fetch_razorpay_order_payments",
        lambda oid: {"items": [gw_item]},
    )

    def _run_verify():
        s = SessionLocal()
        try:
            verify_marketplace_payment(
                s,
                payment_id=seeded["payment_id"],
                razorpay_payment_id=rzp_pay_id,
                razorpay_order_id=seeded["rzp_order_id"],
                razorpay_signature="sig",
                guest_order_number=seeded["order_number"],
                guest_email="pg.guest@example.com",
            )
            return "verify_ok"
        finally:
            s.close()

    def _run_reconcile():
        s = SessionLocal()
        try:
            res = reconcile_payment(s, seeded["payment_id"])
            s.commit()
            return res["result"]
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fv = pool.submit(_run_verify)
        fr = pool.submit(_run_reconcile)
        assert fv.result() == "verify_ok"
        assert fr.result() in {"reconciled", "unchanged"}

    check_db = SessionLocal()
    try:
        payment = check_db.get(Payment, seeded["payment_id"])
        order = check_db.get(Order, seeded["order_id"])
        inv = check_db.get(Inventory, seeded["inventory_id"])
        entries = (
            check_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == seeded["payment_id"]
                )
            )
            .scalars()
            .all()
        )
        assert payment.status == "captured"
        assert payment.provider_payment_id == rzp_pay_id
        assert order.payment_status == "paid"
        assert inv.reserved_quantity == 2
        assert len(entries) == 3  # gross_earning, marketplace_commission, gateway_fee
    finally:
        check_db.close()
        pg_engine.dispose()
