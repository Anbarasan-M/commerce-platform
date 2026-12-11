from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import time
import uuid

import pytest
from sqlalchemy import create_engine, delete, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.services.order_service import get_business_orders
from app.services.payment_webhook_service import enqueue_razorpay_webhook
from app.services.reconciliation_worker import (
    release_reconciliation_lock,
    try_acquire_reconciliation_lock,
)


@pytest.fixture()
def pg_session_factory():
    """Provide a PostgreSQL sessionmaker if a PostgreSQL instance is reachable."""
    db_url = os.getenv("POSTGRES_TEST_DATABASE_URL") or settings.DATABASE_URL
    if not db_url.startswith("postgresql"):
        pytest.skip("PostgreSQL URL not configured")

    pg_engine = create_engine(db_url, connect_args={"connect_timeout": 2})
    try:
        conn = pg_engine.connect()
        conn.close()
    except OperationalError as exc:
        pg_engine.dispose()
        pytest.skip(f"PostgreSQL server not reachable: {exc}")

    factory = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    try:
        yield factory
    finally:
        pg_engine.dispose()


def test_postgres_for_update_skip_locked_webhook_claiming(pg_session_factory):
    now = datetime.now(timezone.utc)
    evt_1_id = f"evt_pg_skip_{uuid.uuid4().hex[:10]}"
    evt_2_id = f"evt_pg_skip_{uuid.uuid4().hex[:10]}"

    setup_db = pg_session_factory()
    try:
        setup_db.add_all(
            [
                PaymentWebhookEvent(
                    event_id=evt_1_id,
                    event_type="order.paid",
                    payload={"event": "order.paid"},
                    status="pending",
                    attempt_count=0,
                    received_at=now - timedelta(seconds=10),
                ),
                PaymentWebhookEvent(
                    event_id=evt_2_id,
                    event_type="order.paid",
                    payload={"event": "order.paid"},
                    status="pending",
                    attempt_count=0,
                    received_at=now - timedelta(seconds=5),
                ),
            ]
        )
        setup_db.commit()

        session_a = pg_session_factory()
        session_b = pg_session_factory()
        try:
            claim_stmt = (
                select(PaymentWebhookEvent)
                .where(
                    PaymentWebhookEvent.event_id.in_([evt_1_id, evt_2_id]),
                    PaymentWebhookEvent.status == "pending",
                )
                .order_by(PaymentWebhookEvent.received_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )

            # Session A locks evt_1 without committing yet.
            claimed_a = session_a.execute(claim_stmt).scalar_one()
            assert claimed_a.event_id == evt_1_id

            # Session B skips locked evt_1 and claims evt_2.
            claimed_b = session_b.execute(claim_stmt).scalar_one()
            assert claimed_b.event_id == evt_2_id

            claimed_a.status = "processed"
            session_a.commit()

            claimed_b.status = "processed"
            session_b.commit()

            # Neither event is claimable once both sessions commit.
            verify_db = pg_session_factory()
            try:
                remaining = verify_db.execute(claim_stmt).scalar_one_or_none()
                assert remaining is None
            finally:
                verify_db.close()
        finally:
            session_a.close()
            session_b.close()
    finally:
        setup_db.execute(
            delete(PaymentWebhookEvent).where(
                PaymentWebhookEvent.event_id.in_([evt_1_id, evt_2_id])
            )
        )
        setup_db.commit()
        setup_db.close()


def test_postgres_advisory_lock_prevents_concurrent_reconciliation(pg_session_factory):
    test_lock_id = 748291034599887766
    session_a = pg_session_factory()
    session_b = pg_session_factory()

    acquired_a = False
    acquired_b_after = False
    try:
        acquired_a = try_acquire_reconciliation_lock(session_a, lock_id=test_lock_id)
        assert acquired_a is True

        # While Session A holds the advisory lock, Session B must fail to acquire it.
        acquired_b_while_held = try_acquire_reconciliation_lock(
            session_b, lock_id=test_lock_id
        )
        assert acquired_b_while_held is False

        release_reconciliation_lock(session_a, lock_id=test_lock_id)
        acquired_a = False

        # Once Session A releases the lock, Session B can acquire it.
        acquired_b_after = try_acquire_reconciliation_lock(
            session_b, lock_id=test_lock_id
        )
        assert acquired_b_after is True
    finally:
        if acquired_a:
            release_reconciliation_lock(session_a, lock_id=test_lock_id)
        if acquired_b_after:
            release_reconciliation_lock(session_b, lock_id=test_lock_id)
        session_a.close()
        session_b.close()


def test_postgres_concurrent_inventory_row_locking_prevents_oversell(pg_session_factory):
    suffix = uuid.uuid4().hex[:10]
    setup_db = pg_session_factory()
    biz_id = None
    try:
        biz = Business(
            name=f"PG Inv Biz {suffix}",
            slug=f"pg-inv-biz-{suffix}",
            business_type="retail",
            country_code="IN",
            currency="INR",
            timezone="Asia/Kolkata",
            status="active",
        )
        setup_db.add(biz)
        setup_db.flush()
        biz_id = biz.id

        store = Store(
            business_id=biz.id,
            name=f"PG Inv Store {suffix}",
            slug=f"pg-inv-store-{suffix}",
            status="active",
        )
        setup_db.add(store)
        setup_db.flush()

        product = Product(
            business_id=biz.id,
            store_id=store.id,
            name="PG Product",
            slug=f"pg-prod-{suffix}",
            status="active",
        )
        setup_db.add(product)
        setup_db.flush()

        variant = ProductVariant(
            product_id=product.id,
            name="Standard",
            sku=f"PG-SKU-{suffix}",
            price=Decimal("100.00"),
            status="active",
        )
        setup_db.add(variant)
        setup_db.flush()

        inv = Inventory(
            variant_id=variant.id,
            quantity_on_hand=5,
            reserved_quantity=0,
        )
        setup_db.add(inv)
        setup_db.commit()
        variant_id = variant.id

        locked_a = threading.Event()
        errors_b: list[Exception] = []
        outcome_b: list[str] = []

        def worker_a():
            sess = pg_session_factory()
            try:
                row = sess.execute(
                    select(Inventory)
                    .where(Inventory.variant_id == variant_id)
                    .with_for_update()
                ).scalar_one()
                locked_a.set()
                time.sleep(0.15)
                assert row.quantity_on_hand - row.reserved_quantity >= 4
                row.reserved_quantity += 4
                sess.commit()
            finally:
                sess.close()

        def worker_b():
            assert locked_a.wait(timeout=2.0)
            sess = pg_session_factory()
            try:
                row = sess.execute(
                    select(Inventory)
                    .where(Inventory.variant_id == variant_id)
                    .with_for_update()
                ).scalar_one()
                available = row.quantity_on_hand - row.reserved_quantity
                if available < 4:
                    outcome_b.append("rejected_insufficient_stock")
                    sess.rollback()
                else:
                    row.reserved_quantity += 4
                    sess.commit()
                    outcome_b.append("reserved")
            except Exception as exc:
                errors_b.append(exc)
                sess.rollback()
            finally:
                sess.close()

        t_a = threading.Thread(target=worker_a)
        t_b = threading.Thread(target=worker_b)
        t_a.start()
        t_b.start()
        t_a.join(timeout=5.0)
        t_b.join(timeout=5.0)

        assert not errors_b
        assert outcome_b == ["rejected_insufficient_stock"]

        verify_db = pg_session_factory()
        try:
            final_inv = verify_db.execute(
                select(Inventory).where(Inventory.variant_id == variant_id)
            ).scalar_one()
            assert final_inv.reserved_quantity == 4
        finally:
            verify_db.close()
    finally:
        if biz_id is not None:
            setup_db.execute(delete(Business).where(Business.id == biz_id))
            setup_db.commit()
        setup_db.close()


def test_postgres_webhook_enqueue_on_conflict_do_nothing_integration(pg_session_factory):
    event_id = f"evt_pg_idem_{uuid.uuid4().hex[:12]}"
    db = pg_session_factory()
    try:
        first = enqueue_razorpay_webhook(
            db, event_id=event_id, payload={"event": "order.paid"}
        )
        assert first["message"] == "Webhook accepted for processing"

        second = enqueue_razorpay_webhook(
            db, event_id=event_id, payload={"event": "order.paid"}
        )
        assert second == {
            "message": "Duplicate webhook ignored",
            "event_id": event_id,
        }

        count = db.execute(
            select(func.count(PaymentWebhookEvent.id)).where(
                PaymentWebhookEvent.event_id == event_id
            )
        ).scalar_one()
        assert count == 1
    finally:
        db.execute(
            delete(PaymentWebhookEvent).where(
                PaymentWebhookEvent.event_id == event_id
            )
        )
        db.commit()
        db.close()


def test_postgres_query_performance_benchmark(pg_session_factory):
    suffix = uuid.uuid4().hex[:10]
    setup_db = pg_session_factory()
    biz_id = None
    try:
        biz = Business(
            name=f"PG Bench Biz {suffix}",
            slug=f"pg-bench-biz-{suffix}",
            business_type="retail",
            country_code="IN",
            currency="INR",
            timezone="Asia/Kolkata",
            status="active",
        )
        setup_db.add(biz)
        setup_db.flush()
        biz_id = biz.id

        store = Store(
            business_id=biz.id,
            name=f"PG Bench Store {suffix}",
            slug=f"pg-bench-store-{suffix}",
            status="active",
        )
        setup_db.add(store)
        setup_db.flush()

        for idx in range(25):
            cart = Cart(
                business_id=biz.id,
                store_id=store.id,
                session_id=uuid.uuid4(),
                status="converted",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            setup_db.add(cart)
            setup_db.flush()

            order = Order(
                business_id=biz.id,
                store_id=store.id,
                cart_id=cart.id,
                order_number=f"ORD-PGBENCH-{suffix}-{idx}",
                customer_name="Alice",
                customer_email="alice@example.com",
                customer_phone="+919876543210",
                shipping_address={
                    "address_line_1": "123 Street",
                    "city": "Chennai",
                    "state": "TN",
                    "postal_code": "600001",
                    "country_code": "IN",
                },
                subtotal=Decimal("100.00"),
                shipping_fee=Decimal("0.00"),
                discount_amount=Decimal("0.00"),
                total_amount=Decimal("100.00"),
                status="pending",
                payment_status="unpaid",
            )
            setup_db.add(order)
            setup_db.flush()

            setup_db.add(
                OrderItem(
                    order_id=order.id,
                    product_name="Bench Item",
                    variant_name="Default",
                    sku=f"BENCH-{idx}",
                    quantity=1,
                    unit_price=Decimal("100.00"),
                    line_total=Decimal("100.00"),
                )
            )
        setup_db.commit()

        bench_db = pg_session_factory()
        queries: list[str] = []

        def _listener(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        engine = bench_db.get_bind()
        event.listen(engine, "before_cursor_execute", _listener)
        try:
            start = time.perf_counter()
            res = get_business_orders(bench_db, biz_id, page=1, page_size=25)
            elapsed = time.perf_counter() - start
        finally:
            event.remove(engine, "before_cursor_execute", _listener)
            bench_db.close()

        assert res["total"] == 25
        assert len(res["items"]) == 25
        assert len(queries) == 3
        assert elapsed < 1.0
    finally:
        if biz_id is not None:
            # Delete orders first because orders.cart_id -> carts.id uses ondelete="RESTRICT"
            setup_db.execute(delete(Order).where(Order.business_id == biz_id))
            setup_db.execute(delete(Business).where(Business.id == biz_id))
            setup_db.commit()
        setup_db.close()
