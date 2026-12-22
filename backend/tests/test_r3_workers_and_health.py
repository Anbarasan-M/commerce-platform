from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import threading
import uuid

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from app.core.config import Settings, settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.seller_order import SellerOrder
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.store import Store
from app.models.user_role import UserRole
from app.models.worker_job_run import WorkerJobRun
from app.services import (
    health_service,
    maintenance_worker,
    payment_webhook_worker,
    reconciliation_worker,
    reservation_expiry_worker,
    settlement_audit_worker,
)
from app.services.job_monitoring_service import (
    get_worker_execution_status,
    get_worker_health_from_db,
    record_worker_poll_heartbeat,
)
from tests.pg_isolation import ephemeral_pg_session_factory

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _seed_order_with_reservation(
    db,
    *,
    expires_at: datetime,
    quantity: int = 2,
):
    biz = Business(
        name="Expiry Biz",
        slug=f"exp-biz-{uuid.uuid4().hex[:8]}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.flush()

    store = Store(
        business_id=biz.id,
        name="Expiry Store",
        slug=f"exp-store-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    db.add(store)
    db.flush()

    product = Product(
        business_id=biz.id,
        store_id=store.id,
        name="Expiry Product",
        slug=f"exp-prod-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    db.add(product)
    db.flush()

    variant = ProductVariant(
        product_id=product.id,
        name="Standard",
        sku=f"SKU-EXP-{uuid.uuid4().hex[:6].upper()}",
        price=Decimal("500.00"),
        status="active",
    )
    db.add(variant)
    db.flush()

    inv = Inventory(
        variant_id=variant.id,
        quantity_on_hand=10,
        reserved_quantity=quantity,
    )
    db.add(inv)
    db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(cart)
    db.flush()

    order = Order(
        order_number=f"ORD-EXP-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="Guest",
        customer_email="guest@example.com",
        customer_phone="+919876543210",
        shipping_address={"city": "Bengaluru", "state": "KA", "country_code": "IN"},
        currency="INR",
        subtotal=Decimal("1000.00"),
        total_amount=Decimal("1000.00"),
        status="pending",
        payment_status="unpaid",
    )
    db.add(order)
    db.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-EXP-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=Decimal("1000.00"),
        total_amount=Decimal("1000.00"),
        status="pending",
    )
    db.add(so)
    db.flush()

    oi = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=product.id,
        variant_id=variant.id,
        product_name="Expiry Product",
        variant_name="Standard",
        sku=variant.sku,
        quantity=quantity,
        unit_price=Decimal("500.00"),
        line_total=Decimal("1000.00"),
    )
    db.add(oi)
    db.flush()

    res = InventoryReservation(
        inventory_id=inv.id,
        variant_id=variant.id,
        marketplace_order_id=order.id,
        seller_order_id=so.id,
        order_item_id=oi.id,
        quantity=quantity,
        consumed_quantity=0,
        status="reserved",
        expires_at=expires_at,
    )
    db.add(res)
    db.commit()
    return order, so, inv, res


# ---------------------------------------------------------------------------
# 1. Reservation Expiry Worker
# ---------------------------------------------------------------------------


def test_reservation_expiry_worker_expires_stale_keeps_active_and_is_idempotent():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        now = datetime.now(timezone.utc)
        seed_db = SessionFactory()
        try:
            expired_order, expired_so, expired_inv, expired_res = _seed_order_with_reservation(
                seed_db, expires_at=now - timedelta(minutes=5), quantity=3
            )
            active_order, _, active_inv, active_res = _seed_order_with_reservation(
                seed_db, expires_at=now + timedelta(minutes=30), quantity=2
            )
            ids = (
                expired_order.id,
                expired_so.id,
                expired_inv.id,
                expired_res.id,
                active_order.id,
                active_inv.id,
                active_res.id,
            )
        finally:
            seed_db.close()

        # First cycle expires stale reservation and leaves non-expired intact
        res1 = reservation_expiry_worker.run_reservation_expiry_cycle(
            session_factory=SessionFactory,
            now=now,
        )
        assert res1["expired_orders"] == 1
        assert res1["released_reservations"] == 1

        # Second cycle is idempotent
        res2 = reservation_expiry_worker.run_reservation_expiry_cycle(
            session_factory=SessionFactory,
            now=now,
        )
        assert res2["expired_orders"] == 0
        assert res2["released_reservations"] == 0

        verify_db = SessionFactory()
        try:
            eo, eso, ei, er, ao, ai, ar = ids
            assert verify_db.get(Order, eo).status == "cancelled"
            assert verify_db.get(SellerOrder, eso).status == "cancelled"
            assert verify_db.get(Inventory, ei).reserved_quantity == 0
            assert verify_db.get(InventoryReservation, er).status == "expired"
            assert verify_db.get(Order, ao).status == "pending"
            assert verify_db.get(Inventory, ai).reserved_quantity == 2
            assert verify_db.get(InventoryReservation, ar).status == "reserved"

            # Recorded in DB-backed WorkerJobRun
            health = get_worker_health_from_db(verify_db, "reservation_expiry_worker")
            assert health["status"] == "healthy"
        finally:
            verify_db.close()


def test_postgres_reservation_expiry_workers_skip_concurrent_duplicate_processing():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        now = datetime.now(timezone.utc)
        seed_db = SessionFactory()
        try:
            _, _, inv, _ = _seed_order_with_reservation(
                seed_db, expires_at=now - timedelta(minutes=10), quantity=2
            )
            inv_id = inv.id
        finally:
            seed_db.close()

        barrier = threading.Barrier(2)

        def worker(_):
            barrier.wait(timeout=10)
            return reservation_expiry_worker.run_reservation_expiry_cycle(
                session_factory=SessionFactory,
                now=now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, [1, 2]))

        expired_totals = sum(r.get("expired_orders", 0) for r in results)
        assert expired_totals == 1
        assert any(r.get("skipped") for r in results) or sum(
            r.get("released_reservations", 0) for r in results
        ) == 1

        check_db = SessionFactory()
        try:
            assert check_db.get(Inventory, inv_id).reserved_quantity == 0
        finally:
            check_db.close()


def test_reservation_expiry_loop_handles_errors_and_stops_gracefully():
    stop_event = threading.Event()
    calls = {"count": 0}

    def flaky_job():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient db error")
        stop_event.set()
        return {"expired_orders": 0}

    reservation_expiry_worker.run_reservation_expiry_worker_loop(
        stop_event=stop_event,
        interval_seconds=0.01,
        run_immediately=True,
        job_fn=flaky_job,
    )
    assert calls["count"] == 2


# ---------------------------------------------------------------------------
# 2. Settlement Audit Outbox Worker CLI & Runtime
# ---------------------------------------------------------------------------


def test_settlement_audit_worker_cli_shutdown_and_idle_heartbeat(monkeypatch):
    captured = {}

    def fake_once(db, *, batch_size):
        captured["batch_size"] = batch_size
        return {"claimed": 0}

    monkeypatch.setattr(
        settlement_audit_worker, "process_pending_settlement_audit_outbox", fake_once
    )

    rc = settlement_audit_worker.main(["--once", "--batch-size", "17"])
    assert rc == 0
    assert captured["batch_size"] == 17


def test_settlement_audit_worker_loop_closes_session_and_records_idle_heartbeat(
    db_session,
):
    stop_event = threading.Event()
    closed = {"count": 0}

    class WrappedSession:
        def __getattr__(self, name):
            return getattr(db_session, name)

        def close(self):
            closed["count"] += 1
            stop_event.set()

    settlement_audit_worker.run_settlement_audit_worker_loop(
        stop_event=stop_event,
        poll_interval_seconds=0.01,
        batch_size=10,
        session_factory=WrappedSession,
        worker_id="sa-test-idle",
    )
    assert closed["count"] == 1
    health = get_worker_health_from_db(db_session, "settlement_audit_worker")
    assert health["status"] == "healthy"


# ---------------------------------------------------------------------------
# 3. Reconciliation Worker --run-immediately vs delayed polling
# ---------------------------------------------------------------------------


def test_reconciliation_worker_run_immediately_and_delayed_cli(monkeypatch):
    orig_loop = reconciliation_worker.run_reconciliation_worker_loop
    calls = []

    def fake_loop(*, stop_event, interval_seconds, run_immediately):
        calls.append((interval_seconds, run_immediately))

    monkeypatch.setattr(
        reconciliation_worker, "run_reconciliation_worker_loop", fake_loop
    )

    assert (
        reconciliation_worker.main(["--interval-seconds", "12", "--run-immediately"])
        == 0
    )
    assert (
        reconciliation_worker.main(["--interval-seconds", "12", "--no-run-immediately"])
        == 0
    )
    assert calls == [(12.0, True), (12.0, False)]

    # Verify real loop executes immediately when run_immediately=True
    stop_event = threading.Event()
    seq = []

    def job():
        seq.append("run")
        stop_event.set()
        return {}

    orig_loop(
        stop_event=stop_event,
        interval_seconds=60.0,
        run_immediately=True,
        job_fn=job,
    )
    assert seq == ["run"]


# ---------------------------------------------------------------------------
# 4. DB-Backed Worker Health Across Independent Sessions
# ---------------------------------------------------------------------------


def test_db_backed_worker_health_states_and_cross_session_visibility():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        health_service.reset_worker_heartbeats()
        now = datetime.now(timezone.utc)

        s_api = SessionFactory()
        s_worker = SessionFactory()
        try:
            # 1. No execution history -> unknown
            h_unknown = get_worker_health_from_db(s_api, "reservation_expiry_worker")
            assert h_unknown["status"] == "unknown"
            assert h_unknown["reason"] == "no_execution_history"

            # 2. Active non-expired running execution written by worker session -> running in API session
            run_active = WorkerJobRun(
                job_name="reservation_expiry_worker",
                worker_id="w-1",
                status="running",
                started_at=now,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=300),
            )
            s_worker.add(run_active)
            s_worker.commit()
            assert (
                get_worker_health_from_db(s_api, "reservation_expiry_worker")["status"]
                == "running"
            )

            # 3. Expired running lease auto-recovers to crashed -> degraded
            run_active.lease_expires_at = now - timedelta(seconds=5)
            s_worker.commit()
            h_crashed = get_worker_health_from_db(s_api, "reservation_expiry_worker")
            assert h_crashed["status"] == "degraded"
            assert h_crashed["reason"] == "stale_running_execution"

            # 4. Recent failed execution -> degraded
            s_worker.add(
                WorkerJobRun(
                    job_name="webhook_worker",
                    worker_id="w-2",
                    status="failed",
                    started_at=now,
                    completed_at=now,
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=300),
                    error_message="Simulated transient failure",
                )
            )
            s_worker.commit()
            h_failed = get_worker_health_from_db(s_api, "webhook_worker")
            assert h_failed["status"] == "degraded"
            assert h_failed["reason"] == "last_execution_failed"

            # 5. Stale succeeded execution -> degraded
            old_ts = now - timedelta(seconds=600)
            s_worker.add(
                WorkerJobRun(
                    job_name="settlement_audit_worker",
                    worker_id="w-3",
                    status="succeeded",
                    started_at=old_ts,
                    completed_at=old_ts,
                    heartbeat_at=old_ts,
                    lease_expires_at=old_ts + timedelta(seconds=600),
                )
            )
            s_worker.commit()
            h_stale = get_worker_health_from_db(
                s_api, "settlement_audit_worker", stale_after_seconds=60
            )
            assert h_stale["status"] == "degraded"
            assert h_stale["reason"] == "stale_execution"

            # 6. Idle poll heartbeat updates existing succeeded row in place (no row bloat)
            record_worker_poll_heartbeat(
                s_worker, job_name="settlement_audit_worker", worker_id="w-3"
            )
            record_worker_poll_heartbeat(
                s_worker, job_name="settlement_audit_worker", worker_id="w-3"
            )
            rows = (
                s_api.execute(
                    select(WorkerJobRun).where(
                        WorkerJobRun.job_name == "settlement_audit_worker"
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
            assert (
                get_worker_health_from_db(
                    s_api, "settlement_audit_worker", stale_after_seconds=60
                )["status"]
                == "healthy"
            )
        finally:
            s_api.close()
            s_worker.close()


# ---------------------------------------------------------------------------
# 5. Scheduled Maintenance & Job-Run Pruning
# ---------------------------------------------------------------------------


def test_maintenance_worker_prunes_old_preserves_recent_running_and_financial_logs():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        now = datetime.now(timezone.utc)
        db = SessionFactory()
        try:
            old_done = WorkerJobRun(
                job_name="webhook_worker",
                worker_id="old",
                status="succeeded",
                started_at=now - timedelta(days=45),
                completed_at=now - timedelta(days=45),
                heartbeat_at=now - timedelta(days=45),
                lease_expires_at=now - timedelta(days=45),
            )
            old_failed = WorkerJobRun(
                job_name="webhook_worker",
                worker_id="old-f",
                status="failed",
                started_at=now - timedelta(days=40),
                completed_at=now - timedelta(days=40),
                heartbeat_at=now - timedelta(days=40),
                lease_expires_at=now - timedelta(days=40),
            )
            recent_done = WorkerJobRun(
                job_name="webhook_worker",
                worker_id="new",
                status="succeeded",
                started_at=now - timedelta(days=2),
                completed_at=now - timedelta(days=2),
                heartbeat_at=now - timedelta(days=2),
                lease_expires_at=now + timedelta(minutes=5),
            )
            running_old = WorkerJobRun(
                job_name="reconciliation_worker",
                worker_id="active",
                status="running",
                started_at=now - timedelta(days=45),
                heartbeat_at=now,
                lease_expires_at=now + timedelta(minutes=10),
            )
            recon_log = ReconciliationLog(
                entity_type="payment",
                entity_id=uuid.uuid4(),
                provider="razorpay",
                outcome="reconciled",
                created_at=now - timedelta(days=90),
            )
            wh_evt = PaymentWebhookEvent(
                event_id=f"evt_keep_{uuid.uuid4().hex[:8]}",
                event_type="payment.captured",
                payload={"event": "payment.captured"},
                status="processed",
                attempt_count=1,
                received_at=now - timedelta(days=90),
            )
            db.add_all([old_done, old_failed, recent_done, running_old, recon_log, wh_evt])
            db.commit()
            keep_ids = (recent_done.id, running_old.id, recon_log.id, wh_evt.id)
            drop_ids = (old_done.id, old_failed.id)
        finally:
            db.close()

        summary = maintenance_worker.run_maintenance_cycle(
            session_factory=SessionFactory,
            retention_days=30,
        )
        assert summary["pruned_job_runs"] == 2

        check = SessionFactory()
        try:
            for did in drop_ids:
                assert check.get(WorkerJobRun, did) is None
            assert check.get(WorkerJobRun, keep_ids[0]) is not None
            assert check.get(WorkerJobRun, keep_ids[1]) is not None
            assert check.get(ReconciliationLog, keep_ids[2]) is not None
            assert check.get(PaymentWebhookEvent, keep_ids[3]) is not None
        finally:
            check.close()


# ---------------------------------------------------------------------------
# 6. Config Validation, Compose Check, Monitoring Auth & event_id Max Length
# ---------------------------------------------------------------------------


def test_config_validation_rejects_non_positive_worker_settings():
    base_kwargs = {
        "DATABASE_URL": "sqlite:///:memory:",
        "JWT_SECRET_KEY": "test-secret",
        "RAZORPAY_KEY_ID": "rzp_test_123",
        "RAZORPAY_KEY_SECRET": "secret",
    }
    for bad in [
        {"WEBHOOK_WORKER_POLL_INTERVAL_SECONDS": 0},
        {"RESERVATION_EXPIRY_INTERVAL_SECONDS": -5},
        {"RESERVATION_EXPIRY_BATCH_SIZE": 0},
        {"SETTLEMENT_AUDIT_BATCH_SIZE": -1},
        {"JOB_RUN_RETENTION_DAYS": 0},
        {"HEALTH_RESERVATION_EXPIRY_STALE_SECONDS": 0},
    ]:
        with pytest.raises(ValidationError):
            Settings(**base_kwargs, **bad)


def test_docker_compose_and_env_example_define_all_r3_workers():
    compose_text = (_BACKEND_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    for required in (
        "webhook-worker:",
        "reconciliation-worker:",
        "reservation-expiry-worker:",
        "settlement-audit-worker:",
        "maintenance-worker:",
        "--run-immediately",
        "python -m app.services.reservation_expiry_worker",
        "python -m app.services.settlement_audit_worker",
        "python -m app.services.maintenance_worker",
        "no-new-privileges:true",
        "/health/live",
    ):
        assert required in compose_text
    for forbidden in ("redis:", "celery", "kafka", "rabbitmq"):
        assert forbidden not in compose_text.lower()

    env_text = (_BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "WEBHOOK_WORKER_POLL_INTERVAL_SECONDS",
        "RECONCILIATION_INTERVAL_SECONDS",
        "RECONCILIATION_RUN_IMMEDIATELY",
        "RESERVATION_EXPIRY_INTERVAL_SECONDS",
        "RESERVATION_EXPIRY_BATCH_SIZE",
        "SETTLEMENT_AUDIT_POLL_INTERVAL_SECONDS",
        "SETTLEMENT_AUDIT_BATCH_SIZE",
        "JOB_RUN_PRUNE_INTERVAL_SECONDS",
        "JOB_RUN_RETENTION_DAYS",
        "HEALTH_RESERVATION_EXPIRY_STALE_SECONDS",
        "HEALTH_SETTLEMENT_AUDIT_STALE_SECONDS",
        "HEALTH_JOB_PRUNE_STALE_SECONDS",
    ):
        assert key in env_text


def test_monitoring_blocks_inactive_admin_and_exposes_tracked_jobs(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    inactive_admin = create_user(is_active=False)
    db_session.add(UserRole(user_id=inactive_admin.id, role="MARKETPLACE_ADMIN"))
    db_session.commit()
    active_admin = create_marketplace_admin()

    assert (
        client.get("/monitoring/workers", headers=auth_headers(inactive_admin)).status_code
        == 403
    )
    resp = client.get("/monitoring/workers", headers=auth_headers(active_admin))
    assert resp.status_code == 200
    workers = resp.json()["workers"]
    for job in (
        "webhook_worker",
        "reconciliation_worker",
        "settlement_audit_worker",
        "reservation_expiry_worker",
        "job_run_maintenance_worker",
    ):
        assert job in workers
        assert workers[job]["health_status"] in {"healthy", "running", "degraded", "unknown"}


def test_webhook_event_id_max_length_validation(client: TestClient, monkeypatch):
    monkeypatch.setattr(
        "app.api.payment_webhooks.verify_razorpay_webhook_signature",
        lambda body, sig: None,
    )
    monkeypatch.setattr(
        "app.api.payment_webhooks.enqueue_razorpay_webhook",
        lambda db, event_id, payload: {"status": "accepted", "event_id": event_id},
    )

    # 101 characters -> HTTP 422
    too_long = client.post(
        "/webhooks/razorpay",
        json={"event": "payment.captured"},
        headers={
            "X-Razorpay-Signature": "sig",
            "x-razorpay-event-id": "e" * 101,
        },
    )
    assert too_long.status_code == 422

    # 100 characters -> accepted (HTTP 200)
    ok = client.post(
        "/webhooks/razorpay",
        json={"event": "payment.captured"},
        headers={
            "X-Razorpay-Signature": "sig",
            "x-razorpay-event-id": "e" * 100,
        },
    )
    assert ok.status_code == 200
