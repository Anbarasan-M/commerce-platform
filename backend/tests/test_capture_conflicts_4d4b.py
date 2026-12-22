from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
import threading
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.jwt import create_access_token
from app.core.rate_limit import reset_rate_limiters
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.business import Business
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services.inventory_reservation_service import create_reservation_for_order_item
from app.services import (
    payment_reconciliation_service,
    payment_service,
    payment_webhook_worker,
    refund_reconciliation_service,
    refund_service,
)
from app.services.payment_service import (
    PaymentCaptureConflictError,
    record_payment_capture_conflict,
    verify_marketplace_payment,
)
from app.services.payment_webhook_service import (
    enqueue_razorpay_webhook,
    process_refund_webhook,
)
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.services.reconciliation_runner import (
    get_stale_payment_candidates,
    get_stale_refund_candidates,
    run_reconciliation,
)
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.refund_service import (
    _sync_refund_status_core,
    _validate_refund_gateway_payload,
    resolve_refund_gateway_payment_id,
)

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _seed_marketplace_order(
    db: Session,
    *,
    payment_status: str = "failed",
    order_payment_status: str = "unpaid",
    provider_order_id: str | None = "DEFAULT",
    provider_payment_id: str | None = None,
    amount: Decimal = Decimal("500.00"),
    reserve_stock: bool = False,
    updated_at: datetime | None = None,
) -> dict:
    admin = User(
        first_name="Admin",
        last_name="Conflict",
        email=f"adm_4d4b_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db.add(admin)
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
    db.flush()

    existing_default = db.execute(
        select(CommissionRule).where(
            CommissionRule.business_id.is_(None),
            CommissionRule.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if existing_default is None:
        db.add(
            CommissionRule(
                business_id=None,
                rate=Decimal("0.1000"),
                is_active=True,
                created_by_user_id=admin.id,
            )
        )
        db.flush()

    biz = Business(
        name="Conflict Seller Biz",
        slug=f"conf-biz-{uuid.uuid4().hex[:8]}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.flush()

    store = Store(
        business_id=biz.id,
        name="Conflict Store",
        slug=f"conf-store-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    db.add(store)
    db.flush()

    prod = Product(
        business_id=biz.id,
        store_id=store.id,
        name="Conflict Item",
        slug=f"conf-prod-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    db.add(prod)
    db.flush()

    var = ProductVariant(
        product_id=prod.id,
        name="Default",
        sku=f"SKU-4D4B-{uuid.uuid4().hex[:6].upper()}",
        price=amount,
        attributes={},
        status="active",
    )
    db.add(var)
    db.flush()

    inv = Inventory(
        variant_id=var.id,
        quantity_on_hand=10,
        reserved_quantity=0,
    )
    db.add(inv)
    db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(cart)
    db.flush()

    order = Order(
        order_number=f"ORD-4D4B-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_name="Guest 4D4B",
        customer_email="guest.4d4b@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=amount,
        status="pending",
        payment_status=order_payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-4D4B-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=amount,
        status="pending",
        refund_status="none",
    )
    db.add(so)
    db.flush()

    oi = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=prod.id,
        variant_id=var.id,
        product_name=prod.name,
        variant_name=var.name,
        sku=var.sku,
        quantity=1,
        unit_price=amount,
        line_total=amount,
    )
    db.add(oi)
    db.flush()

    res = create_reservation_for_order_item(
        db,
        inventory=inv,
        order_item=oi,
        marketplace_order_id=order.id,
        seller_order_id=so.id,
    )
    db.flush()

    if not reserve_stock:
        inv.reserved_quantity = 0
        res.status = "released"
        res.released_at = datetime.now(timezone.utc)

    resolved_oid = (
        f"order_4d4b_{uuid.uuid4().hex[:10]}"
        if provider_order_id == "DEFAULT"
        else provider_order_id
    )
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-4D4B-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=resolved_oid,
        provider_payment_id=provider_payment_id,
        amount=amount,
        currency="INR",
        status=payment_status,
        failure_reason="Card declined" if payment_status == "failed" else None,
        gateway_response={"error": "Card declined"} if payment_status == "failed" else None,
        **(
            {"updated_at": updated_at}
            if updated_at is not None
            else {}
        ),
    )
    db.add(payment)
    db.commit()

    return {
        "admin_id": admin.id,
        "business_id": biz.id,
        "order_id": order.id,
        "order_number": order.order_number,
        "seller_order_id": so.id,
        "payment_id": payment.id,
        "provider_order_id": resolved_oid,
        "inventory_id": inv.id,
        "reservation_id": res.id,
        "amount": amount,
        "amount_paise": int(amount * 100),
    }


def _make_alembic_cfg() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
    return cfg


# =====================================================================
# 1. MIGRATION 7 SCHEMA, UPGRADE/DOWNGRADE, CONSTRAINTS & UNIQUENESS
# =====================================================================


def test_postgres_migration_7_upgrade_downgrade_and_constraints(monkeypatch):
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as (pg_engine, SessionLocal):
        _verify_migration_7_upgrade_downgrade_and_constraints(
            pg_engine, SessionLocal, monkeypatch
        )


def _verify_migration_7_upgrade_downgrade_and_constraints(
    pg_engine, SessionLocal, monkeypatch
):
    isolated_db_name = pg_engine.url.database
    assert isolated_db_name and isolated_db_name.startswith("commerce_platform_test_")

    isolated_url = pg_engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", isolated_url)
    alembic_cfg = _make_alembic_cfg()

    # Verify Migration 7 head schema metadata first
    insp = inspect(pg_engine)
    cols = {c["name"]: c for c in insp.get_columns("payment_capture_conflicts")}
    assert "gateway_response" in cols
    assert cols["gateway_response"]["nullable"] is True
    assert "detected_via" in cols
    assert cols["detected_via"]["nullable"] is False
    checks = {c["name"] for c in insp.get_check_constraints("payment_capture_conflicts")}
    assert {
        "ck_capture_conflict_detected_via_valid",
        "ck_capture_conflict_resolution_invariant",
        "ck_capture_conflict_status_valid",
        "ck_capture_conflict_amount_positive",
    }.issubset(checks)
    uniques = {u["name"] for u in insp.get_unique_constraints("payment_capture_conflicts")}
    assert "uq_capture_conflicts_recovery_refund_id" in uniques

    # Seed parent order/payment while schema matches current ORM models (head)
    s_seed = SessionLocal()
    try:
        seeded = _seed_marketplace_order(s_seed, payment_status="failed")
        s_seed.commit()
    finally:
        s_seed.close()

    # Test reversible downgrade -> re-upgrade on clean disposable DB + pre-existing row backfill
    command.downgrade(alembic_cfg, "j7e8f9a0b1c2")
    insp_down = inspect(pg_engine)
    down_cols = {c["name"] for c in insp_down.get_columns("payment_capture_conflicts")}
    assert "gateway_response" not in down_cols
    assert "detected_via" not in down_cols

    # Seed pre-existing pre-Migration-7 open conflict row before re-upgrading
    s = SessionLocal()
    try:
        pre_cid = uuid.uuid4()
        s.execute(
            text(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00)"
            ),
            {
                "cid": pre_cid,
                "pid": seeded["payment_id"],
                "oid": seeded["order_id"],
                "gpid": "pay_pre_mig7",
            },
        )
        s.commit()
    finally:
        s.close()

    command.upgrade(alembic_cfg, "head")

    # Pre-existing row got safe server_default detected_via='webhook' and passes invariant
    s = SessionLocal()
    try:
        migrated = s.get(PaymentCaptureConflict, pre_cid)
        assert migrated is not None
        assert migrated.detected_via == "webhook"
        assert migrated.gateway_response is None
        assert migrated.status == "open"
    finally:
        s.close()

    # Runtime constraint tests inside rolled-back PG transaction
    with pg_engine.connect() as conn:
        tx = conn.begin()
        try:
            pg_s = Session(bind=conn)
            seeded_rt = _seed_marketplace_order(pg_s, payment_status="failed")
            oid = seeded_rt["order_id"]
            pid = seeded_rt["payment_id"]

            ref1 = Refund(
                payment_id=pid,
                order_id=oid,
                seller_order_id=None,
                return_id=None,
                refund_number=f"REF-M7-1-{uuid.uuid4().hex[:6]}",
                provider="razorpay",
                provider_payment_id="pay_m7_ref1",
                amount=Decimal("500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="processed",
            )
            ref2 = Refund(
                payment_id=pid,
                order_id=oid,
                seller_order_id=None,
                return_id=None,
                refund_number=f"REF-M7-2-{uuid.uuid4().hex[:6]}",
                provider="razorpay",
                provider_payment_id="pay_m7_ref2",
                amount=Decimal("500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="processed",
            )
            pg_s.add_all([ref1, ref2])
            pg_s.flush()

            def _assert_violation(sql_str: str, params: dict, expected: str):
                sp = conn.begin_nested()
                try:
                    with pytest.raises(IntegrityError) as exc:
                        conn.execute(text(sql_str), params)
                    assert expected in str(exc.value)
                finally:
                    if sp.is_active:
                        sp.rollback()

            # Invalid detected_via rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, detected_via) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'cli_hack')",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_bad_via"},
                "ck_capture_conflict_detected_via_valid",
            )

            # Open with resolved_at IS NOT NULL rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'open', NOW())",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_open_ts"},
                "ck_capture_conflict_resolution_invariant",
            )

            # Recovered without resolved_at rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'recovered')",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_rec_no_ts"},
                "ck_capture_conflict_resolution_invariant",
            )

            # Recovered with recovery_refund_id IS NOT NULL rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at, recovery_refund_id) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'recovered', NOW(), :rid)",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_rec_with_rid", "rid": ref1.id},
                "ck_capture_conflict_resolution_invariant",
            )

            # Refunded without resolved_at rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, recovery_refund_id) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'refunded', :rid)",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_ref_no_ts", "rid": ref1.id},
                "ck_capture_conflict_resolution_invariant",
            )

            # Refunded without recovery_refund_id rejected
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'refunded', NOW())",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_ref_no_rid"},
                "ck_capture_conflict_resolution_invariant",
            )

            # Valid multiple NULL recovery_refund_id recovered rows succeed
            conn.execute(
                text(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at, detected_via) "
                    "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'recovered', NOW(), 'verification')"
                ),
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_rec_ok_1"},
            )
            conn.execute(
                text(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at, detected_via) "
                    "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'recovered', NOW(), 'reconciliation')"
                ),
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_rec_ok_2"},
            )

            # Duplicate recovery_refund_id rejected by uq_capture_conflicts_recovery_refund_id
            conn.execute(
                text(
                    "INSERT INTO payment_capture_conflicts "
                    "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at, recovery_refund_id) "
                    "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'refunded', NOW(), :rid)"
                ),
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_uniq_ref_1", "rid": ref1.id},
            )
            _assert_violation(
                "INSERT INTO payment_capture_conflicts "
                "(id, payment_id, order_id, gateway_payment_id, captured_amount, status, resolved_at, recovery_refund_id) "
                "VALUES (:cid, :pid, :oid, :gpid, 500.00, 'refunded', NOW(), :rid)",
                {"cid": uuid.uuid4(), "pid": pid, "oid": oid, "gpid": "pay_uniq_ref_2", "rid": ref1.id},
                "uq_capture_conflicts_recovery_refund_id",
            )
        finally:
            if tx.is_active:
                tx.rollback()

    # Non-default conflict data blocks downgrade cleanly instead of silent data loss
    s = SessionLocal()
    try:
        seeded_guard = _seed_marketplace_order(s, payment_status="failed")
        s.add(
            PaymentCaptureConflict(
                payment_id=seeded_guard["payment_id"],
                order_id=seeded_guard["order_id"],
                gateway_payment_id="pay_guard_data",
                captured_amount=Decimal("500.00"),
                currency="INR",
                detected_via="reconciliation",
                gateway_response={"id": "pay_guard_data", "status": "captured"},
                status="open",
            )
        )
        s.commit()
    finally:
        s.close()

    with pytest.raises(RuntimeError, match="Cannot downgrade k8f9a0b1c2d3"):
        command.downgrade(alembic_cfg, "j7e8f9a0b1c2")


# =====================================================================
# 2. CANONICAL CONFLICT RECORDING SERVICE & PG CONCURRENCY
# =====================================================================


def test_record_conflict_validation_sanitization_and_resolved_immutability(
    db_session: Session,
):
    seeded = _seed_marketplace_order(db_session, payment_status="failed")
    pid = seeded["payment_id"]
    oid = seeded["order_id"]

    # Sanitizes unexpected secret/credential keys from gateway payload
    c1 = record_payment_capture_conflict(
        db_session,
        payment_id=pid,
        provider_order_id=seeded["provider_order_id"],
        gateway_payment_id="pay_sanitized_1",
        captured_amount=Decimal("500.00"),
        currency="INR",
        detected_via="webhook",
        gateway_response={
            "id": "pay_sanitized_1",
            "status": "captured",
            "amount": 50000,
            "currency": "INR",
            "fee": 1180,
            "method": "upi",
            "key_secret": "SHOULD_NOT_STORE",
            "authorization": "Bearer secret",
        },
        commit=True,
    )
    assert c1.status == "open"
    assert c1.detected_via == "webhook"
    assert c1.gateway_response["fee"] == 1180
    assert "key_secret" not in c1.gateway_response
    assert "authorization" not in c1.gateway_response

    # Amount / currency / provider order validation rejections
    with pytest.raises(ValueError, match="Payment amount mismatch"):
        record_payment_capture_conflict(
            db_session,
            payment_id=pid,
            gateway_payment_id="pay_bad_amt",
            captured_amount=Decimal("499.99"),
            currency="INR",
            commit=True,
        )
    with pytest.raises(ValueError, match="Payment currency mismatch"):
        record_payment_capture_conflict(
            db_session,
            payment_id=pid,
            gateway_payment_id="pay_bad_curr",
            captured_amount=Decimal("500.00"),
            currency="USD",
            commit=True,
        )
    with pytest.raises(ValueError, match="Razorpay order ID mismatch"):
        record_payment_capture_conflict(
            db_session,
            payment_id=pid,
            provider_order_id="order_unrelated_xyz",
            gateway_payment_id="pay_bad_oid",
            captured_amount=Decimal("500.00"),
            currency="INR",
            commit=True,
        )

    # Mark conflict resolved -> duplicate detection must NEVER reopen or overwrite details
    resolved_ts = datetime.now(timezone.utc)
    c1.status = "recovered"
    c1.resolved_by_user_id = seeded["admin_id"]
    c1.resolution_notes = "Order recovered safely"
    c1.resolved_at = resolved_ts
    db_session.commit()

    c_dup = record_payment_capture_conflict(
        db_session,
        payment_id=pid,
        provider_order_id=seeded["provider_order_id"],
        gateway_payment_id="pay_sanitized_1",
        captured_amount=Decimal("500.00"),
        currency="INR",
        detected_via="reconciliation",
        gateway_response={"id": "pay_sanitized_1", "status": "captured", "fee": 9999},
        commit=True,
    )
    assert c_dup.id == c1.id
    assert c_dup.status == "recovered"
    assert c_dup.resolved_by_user_id == seeded["admin_id"]
    assert c_dup.resolution_notes == "Order recovered safely"
    assert c_dup.detected_via == "webhook"

    # Also test refunded resolution cannot be reopened even when Payment remains 'failed'
    orphan_ref = Refund(
        payment_id=pid,
        order_id=oid,
        seller_order_id=None,
        return_id=None,
        refund_number=f"REF-RES-{uuid.uuid4().hex[:6]}",
        provider="razorpay",
        provider_payment_id="pay_res_ref_1",
        amount=Decimal("500.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processed",
    )
    db_session.add(orphan_ref)
    db_session.commit()
    c_ref = record_payment_capture_conflict(
        db_session,
        payment_id=pid,
        gateway_payment_id="pay_res_ref_1",
        captured_amount=Decimal("500.00"),
        currency="INR",
        commit=True,
    )
    c_ref.status = "refunded"
    c_ref.recovery_refund_id = orphan_ref.id
    c_ref.resolved_by_user_id = seeded["admin_id"]
    c_ref.resolution_notes = "Orphaned payment refunded"
    c_ref.resolved_at = resolved_ts
    db_session.commit()

    c_ref_dup = record_payment_capture_conflict(
        db_session,
        payment_id=pid,
        gateway_payment_id="pay_res_ref_1",
        captured_amount=Decimal("500.00"),
        currency="INR",
        detected_via="reconciliation",
        commit=True,
    )
    assert c_ref_dup.id == c_ref.id
    assert c_ref_dup.status == "refunded"
    assert c_ref_dup.recovery_refund_id == orphan_ref.id
    assert c_ref_dup.resolution_notes == "Orphaned payment refunded"


def test_pg_concurrent_duplicate_conflict_recording_creates_single_row(
    pg_isolated_session_factory,
):
    _, PgSession = pg_isolated_session_factory
    uid = uuid.uuid4().hex[:6]
    p1 = f"pay_attempt_1_{uid}"
    p2 = f"pay_attempt_2_{uid}"
    setup_db = PgSession()
    try:
        seeded = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p1
        )
        pid = seeded["payment_id"]
        poid = seeded["provider_order_id"]
    finally:
        setup_db.close()

    barrier = threading.Barrier(2, timeout=10)

    def _worker(source: str):
        s = PgSession()
        try:
            barrier.wait()
            c = record_payment_capture_conflict(
                s,
                payment_id=pid,
                provider_order_id=poid,
                gateway_payment_id=p2,
                captured_amount=Decimal("500.00"),
                currency="INR",
                detected_via=source,
                gateway_response={
                    "id": p2,
                    "order_id": poid,
                    "amount": 50000,
                    "currency": "INR",
                    "status": "captured",
                    "fee": 1200,
                },
                commit=True,
            )
            return c.id
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "webhook")
        f2 = pool.submit(_worker, "reconciliation")
        id1 = f1.result(timeout=15)
        id2 = f2.result(timeout=15)

    assert id1 == id2

    verify_db = PgSession()
    try:
        rows = verify_db.execute(
            select(PaymentCaptureConflict).where(PaymentCaptureConflict.payment_id == pid)
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].gateway_payment_id == p2
        assert rows[0].status == "open"
    finally:
        verify_db.close()


# =====================================================================
# 3. WEBHOOK CONFLICT DETECTION (SCENARIO A, B, MISMATCH & ROLLBACK)
# =====================================================================


def test_pg_webhook_scenario_a_b_duplicate_and_persistence_failure_fallback(
    pg_isolated_session_factory, monkeypatch
):
    _, PgSession = pg_isolated_session_factory
    uid = uuid.uuid4().hex[:6]
    p_same = f"pay_same_fail_a_{uid}"
    p_att1 = f"pay_attempt_1_{uid}"
    p_att2 = f"pay_attempt_2_{uid}"
    p_other = f"pay_owned_by_other_{uid}"
    p_fail_orig = f"pay_fail_orig_{uid}"
    p_retry_cap = f"pay_retry_cap_{uid}"

    setup_db = PgSession()
    try:
        # Scenario A: matching failed provider_payment_id
        s_a = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p_same
        )
        # Scenario B: failed attempt pay_attempt_1, Razorpay captures sibling pay_attempt_2
        s_b = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p_att1
        )
        # Unrelated cross-payment ID test: another Payment owns pay_owned_by_other
        s_other = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p_other
        )
    finally:
        setup_db.close()

    s = PgSession()
    try:
        evt_a = f"evt_scena_{uuid.uuid4().hex[:8]}"
        evt_b = f"evt_scenb_{uuid.uuid4().hex[:8]}"
        evt_b_dup = f"evt_scenb_dup_{uuid.uuid4().hex[:8]}"
        evt_unrel = f"evt_unrel_{uuid.uuid4().hex[:8]}"

        for eid, poid, gpid in (
            (evt_a, s_a["provider_order_id"], p_same),
            (evt_b, s_b["provider_order_id"], p_att2),
            (evt_b_dup, s_b["provider_order_id"], p_att2),
            (evt_unrel, s_b["provider_order_id"], p_other),
        ):
            enqueue_razorpay_webhook(
                s,
                event_id=eid,
                payload={
                    "event": "payment.captured",
                    "payload": {
                        "payment": {
                            "entity": {
                                "id": gpid,
                                "order_id": poid,
                                "amount": 50000,
                                "currency": "INR",
                                "status": "captured",
                                "method": "upi",
                                "fee": 1000,
                            }
                        }
                    },
                },
            )
        counts = process_pending_webhook_events(s, batch_size=10)
        assert counts["failed"] == 4
        assert counts["processed"] == 0
    finally:
        s.close()

    verify_db = PgSession()
    try:
        # Scenario A conflict recorded & payment/order untouched
        c_a = verify_db.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_a["payment_id"]
            )
        ).scalar_one()
        assert c_a.gateway_payment_id == p_same
        assert c_a.status == "open"
        assert c_a.detected_via == "webhook"
        assert c_a.gateway_response["fee"] == 1000

        # Scenario B conflict recorded with actual pay_attempt_2; duplicate webhook yielded single conflict
        c_b_rows = verify_db.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_b["payment_id"]
            )
        ).scalars().all()
        assert len(c_b_rows) == 1
        assert c_b_rows[0].gateway_payment_id == p_att2
        assert c_b_rows[0].status == "open"

        p_b = verify_db.get(Payment, s_b["payment_id"])
        o_b = verify_db.get(Order, s_b["order_id"])
        inv_b = verify_db.get(Inventory, s_b["inventory_id"])
        res_b = verify_db.get(InventoryReservation, s_b["reservation_id"])
        assert p_b.status == "failed"
        assert p_b.provider_payment_id == p_att1  # preserved untouched
        assert o_b.payment_status == "unpaid"
        assert inv_b.reserved_quantity == 0
        assert res_b.status == "released"
        assert (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id.in_([s_a["payment_id"], s_b["payment_id"]])
                )
            )
            .scalars()
            .all()
            == []
        )

        # Unrelated cross-payment ID did NOT create a conflict and remains retryable/normal mismatch
        ev_unrel = verify_db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == evt_unrel)
        ).scalar_one()
        assert "mismatch" in (ev_unrel.processing_error or "").lower()
    finally:
        verify_db.close()

    # Worker resilience: transient failure persisting conflict schedules retry instead of silent loss
    s_rec = PgSession()
    try:
        seeded_err = _seed_marketplace_order(
            s_rec, payment_status="failed", provider_payment_id=p_fail_orig
        )
        evt_retry = f"evt_retry_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            s_rec,
            event_id=evt_retry,
            payload={
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": p_retry_cap,
                            "order_id": seeded_err["provider_order_id"],
                            "amount": 50000,
                            "currency": "INR",
                            "status": "captured",
                        }
                    }
                },
            },
        )
    finally:
        s_rec.close()

    orig_record = payment_webhook_worker.record_payment_capture_conflict

    def _boom(*args, **kwargs):
        raise RuntimeError("Transient conflict insert error")

    monkeypatch.setattr(payment_webhook_worker, "record_payment_capture_conflict", _boom)
    s_fail = PgSession()
    try:
        process_pending_webhook_events(s_fail, batch_size=10, max_attempts=5)
        ev = s_fail.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == evt_retry)
        ).scalar_one()
        assert ev.status == "failed"
        assert ev.attempt_count == 1
        assert ev.next_retry_at is not None  # recoverable retry scheduled
        assert "conflict persistence failed" in (ev.processing_error or "").lower()
        assert (
            s_fail.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == seeded_err["payment_id"]
                )
            )
            .scalars()
            .all()
            == []
        )
        # Re-open retry eligibility for second worker pass
        ev.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        s_fail.commit()
    finally:
        s_fail.close()

    monkeypatch.setattr(payment_webhook_worker, "record_payment_capture_conflict", orig_record)
    s_ok = PgSession()
    try:
        process_pending_webhook_events(s_ok, batch_size=10, max_attempts=5)
        conflicts = s_ok.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == seeded_err["payment_id"]
            )
        ).scalars().all()
        assert len(conflicts) == 1
        assert conflicts[0].gateway_payment_id == p_retry_cap
    finally:
        s_ok.close()


# =====================================================================
# 4. RECONCILIATION SIBLING DISCOVERY & BOUNDED FAILED POLICY
# =====================================================================


def test_reconciliation_sibling_capture_multiple_captured_and_bounded_policy(
    db_session: Session, monkeypatch
):
    stale_time = datetime.now(timezone.utc) - timedelta(minutes=25)
    old_failed_time = datetime.now(timezone.utc) - timedelta(hours=72)

    # 1. Failed payment with pay_attempt_1 -> sibling pay_attempt_2 captured on Razorpay order
    s_sib = _seed_marketplace_order(
        db_session,
        payment_status="failed",
        provider_payment_id="pay_sib_1",
        updated_at=stale_time,
    )
    # 2. Failed payment with provider_payment_id=None -> 1 failed + 1 captured on Razorpay order
    s_none = _seed_marketplace_order(
        db_session,
        payment_status="failed",
        provider_payment_id=None,
        updated_at=stale_time,
    )
    # 3. Failed payment with TWO captured gateway attempts -> mismatch without arbitrary choice
    s_multi = _seed_marketplace_order(
        db_session,
        payment_status="failed",
        provider_payment_id=None,
        updated_at=stale_time,
    )
    # 4. Very old failed payment (> 48h lookback) -> skipped by bounded candidate policy
    s_old = _seed_marketplace_order(
        db_session,
        payment_status="failed",
        provider_payment_id="pay_very_old",
        updated_at=old_failed_time,
    )
    # 5. Recent failed payment with truly failed gateway payment -> probed once, skipped on repeat run
    s_genuine_fail = _seed_marketplace_order(
        db_session,
        payment_status="failed",
        provider_payment_id="pay_gen_fail",
        updated_at=stale_time,
    )

    # Verify bounded candidate selection skips >48h failed payment
    candidates = get_stale_payment_candidates(db_session, stale_minutes=15, batch_size=50)
    candidate_ids = {c[0] for c in candidates}
    assert {
        s_sib["payment_id"],
        s_none["payment_id"],
        s_multi["payment_id"],
        s_genuine_fail["payment_id"],
    }.issubset(candidate_ids)
    assert s_old["payment_id"] not in candidate_ids

    call_log = []

    def _fake_fetch_payment(pid: str):
        call_log.append(("payment", pid))
        if pid == "pay_sib_1":
            return {
                "id": "pay_sib_1",
                "order_id": s_sib["provider_order_id"],
                "amount": 50000,
                "currency": "INR",
                "status": "failed",
            }
        return {
            "id": pid,
            "order_id": s_genuine_fail["provider_order_id"],
            "amount": 50000,
            "currency": "INR",
            "status": "failed",
        }

    def _fake_fetch_order_payments(oid: str):
        call_log.append(("order", oid))
        if oid == s_sib["provider_order_id"]:
            return {
                "items": [
                    {
                        "id": "pay_sib_1",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "failed",
                    },
                    {
                        "id": "pay_sib_2",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                        "fee": 1250,
                    },
                ]
            }
        if oid == s_none["provider_order_id"]:
            return {
                "items": [
                    {
                        "id": "pay_n_1",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "failed",
                    },
                    {
                        "id": "pay_n_2",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                    },
                ]
            }
        if oid == s_multi["provider_order_id"]:
            return {
                "items": [
                    {
                        "id": "pay_cap_x1",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                    },
                    {
                        "id": "pay_cap_x2",
                        "order_id": oid,
                        "amount": 50000,
                        "currency": "INR",
                        "status": "captured",
                    },
                ]
            }
        return {
            "items": [
                {
                    "id": "pay_gen_fail",
                    "order_id": oid,
                    "amount": 50000,
                    "currency": "INR",
                    "status": "failed",
                }
            ]
        }

    monkeypatch.setattr(
        payment_reconciliation_service, "fetch_razorpay_payment", _fake_fetch_payment
    )
    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_order_payments",
        _fake_fetch_order_payments,
    )

    first_summary = run_reconciliation(db_session, payment_stale_minutes=15)
    assert first_summary["payments"]["checked"] == 4
    assert first_summary["payments"]["mismatch"] == 3
    assert first_summary["payments"]["unchanged"] == 1

    # Verify sibling conflicts created once, multiple_captured did NOT pick either arbitrarily
    sib_conflicts = db_session.execute(
        select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == s_sib["payment_id"]
        )
    ).scalars().all()
    assert len(sib_conflicts) == 1
    assert sib_conflicts[0].gateway_payment_id == "pay_sib_2"
    assert sib_conflicts[0].detected_via == "reconciliation"
    assert db_session.get(Payment, s_sib["payment_id"]).provider_payment_id == "pay_sib_1"

    none_conflicts = db_session.execute(
        select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == s_none["payment_id"]
        )
    ).scalars().all()
    assert len(none_conflicts) == 1
    assert none_conflicts[0].gateway_payment_id == "pay_n_2"

    multi_conflicts = db_session.execute(
        select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == s_multi["payment_id"]
        )
    ).scalars().all()
    assert multi_conflicts == []  # zero arbitrary selection
    multi_log = db_session.execute(
        select(ReconciliationLog).where(
            ReconciliationLog.entity_type == "payment",
            ReconciliationLog.entity_id == s_multi["payment_id"],
        )
    ).scalar_one()
    assert multi_log.outcome == "mismatch"
    assert multi_log.gateway_status == "multiple_captured"

    # Second run makes ZERO extra gateway API calls for already probed/conflicted failed payments
    call_log.clear()
    second_summary = run_reconciliation(db_session, payment_stale_minutes=15)
    assert second_summary["payments"]["checked"] == 0
    assert call_log == []


# =====================================================================
# 5. LOCK HIERARCHY & ORPHANED REFUND PAYMENT ID FOUNDATION
# =====================================================================


def test_pg_refund_lock_hierarchy_includes_conflict_before_refund_and_id_resolution(
    pg_isolated_session_factory, monkeypatch
):
    pg_engine, PgSession = pg_isolated_session_factory
    uid = uuid.uuid4().hex[:6]
    u_lo, u_hi = sorted([uuid.uuid4(), uuid.uuid4()])
    p_fail_1 = f"pay_fail_1_{uid}"
    p_cap_2 = f"pay_cap_2_{uid}"
    p_cap_other = f"pay_cap_other_{uid}"
    ref_num_1 = f"REF-ORPH-4D4B-1-{uid}"
    ref_num_2 = f"REF-ORPH-4D4B-2-{uid}"
    rfnd_1 = f"rfnd_orph_4d4b_1_{uid}"
    rfnd_2 = f"rfnd_orph_4d4b_2_{uid}"

    setup_db = PgSession()
    try:
        # Payment provider_payment_id = pay_fail_1; conflict captured pay_cap_2
        seeded = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p_fail_1
        )
        pid = seeded["payment_id"]
        oid = seeded["order_id"]

        # Seed two conflicts so id ASC lock ordering is also verified
        c_hi = PaymentCaptureConflict(
            id=u_hi,
            payment_id=pid,
            order_id=oid,
            provider_order_id=seeded["provider_order_id"],
            gateway_payment_id=p_cap_other,
            captured_amount=Decimal("500.00"),
            currency="INR",
            status="open",
        )
        c_lo = PaymentCaptureConflict(
            id=u_lo,
            payment_id=pid,
            order_id=oid,
            provider_order_id=seeded["provider_order_id"],
            gateway_payment_id=p_cap_2,
            captured_amount=Decimal("500.00"),
            currency="INR",
            status="open",
        )
        setup_db.add_all([c_hi, c_lo])
        setup_db.flush()

        orphaned_ref = Refund(
            payment_id=pid,
            order_id=oid,
            seller_order_id=None,
            return_id=None,
            refund_number=ref_num_1,
            provider="razorpay",
            provider_payment_id=p_cap_2,
            provider_refund_id=None,
            amount=Decimal("500.00"),
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
        setup_db.add(orphaned_ref)
        setup_db.flush()
        c_lo.recovery_refund_id = orphaned_ref.id
        setup_db.commit()
        ref_id = orphaned_ref.id
        c_lo_id = c_lo.id
    finally:
        setup_db.close()

    # Stale refund candidate selector includes processing orphaned capture refunds
    s_chk = PgSession()
    try:
        orph = s_chk.get(Refund, ref_id)
        orph.updated_at = datetime.now(timezone.utc) - timedelta(hours=2)
        s_chk.commit()
        stale_refs = get_stale_refund_candidates(s_chk, stale_minutes=30, batch_size=50)
        assert ref_id in {r[0] for r in stale_refs}
    finally:
        s_chk.close()

    rank_map = {
        "orders": 1,
        "seller_orders": 2,
        "returns": 3,
        "payments": 4,
        "payment_capture_conflicts": 5,
        "refunds": 6,
    }
    lock_events: list[tuple[str, str]] = []

    @event.listens_for(pg_engine, "before_cursor_execute")
    def _track_locks(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" not in statement.upper():
            return
        m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
        if m and m.group(1).lower() in rank_map:
            lock_events.append((m.group(1).lower(), statement))

    def _inspect_no_locks():
        probe = PgSession()
        try:
            active = probe.execute(
                text(
                    """
                    SELECT l.locktype, l.mode, COALESCE(c.relname, '')
                    FROM pg_locks l
                    LEFT JOIN pg_class c ON c.oid = l.relation
                    WHERE l.pid != pg_backend_pid()
                      AND (
                        l.locktype = 'transactionid'
                        OR (
                          c.relname IN ('orders', 'seller_orders', 'payments', 'payment_capture_conflicts', 'refunds')
                          AND l.mode IN ('RowShareLock', 'RowExclusiveLock', 'ExclusiveLock')
                        )
                      )
                    """
                )
            ).all()
            assert active == [], f"Locks held during gateway call: {active}"
        finally:
            probe.close()

    def _fake_payment_refunds(gateway_pid: str):
        # Must query pay_cap_2 (from refund), NOT pay_fail_1 (on Payment)
        assert gateway_pid == p_cap_2
        _inspect_no_locks()
        return [
            {
                "id": rfnd_1,
                "payment_id": p_cap_2,
                "amount": 50000,
                "currency": "INR",
                "receipt": ref_num_1,
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    monkeypatch.setattr(
        refund_reconciliation_service,
        "fetch_razorpay_payment_refunds",
        _fake_payment_refunds,
    )

    def _fake_fetch_refund(gateway_refund_id: str):
        _inspect_no_locks()
        return {
            "id": gateway_refund_id,
            "payment_id": p_cap_other,
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        }

    monkeypatch.setattr(refund_service, "fetch_razorpay_refund", _fake_fetch_refund)

    try:
        # 1. Verify reconcile_refund recovers provider_refund_id using pay_cap_2, locks conflicts BEFORE refund,
        # does NOT transition conflict to 'refunded' yet in 4D-4b, and keeps zero seller ledger entries.
        s_rec = PgSession()
        try:
            res = reconcile_refund(s_rec, ref_id)
            s_rec.commit()
            assert res["result"] == "reconciled"
            assert res["local_status"] == "processed"
            assert res["provider_refund_id"] == rfnd_1
        finally:
            s_rec.close()

        ranks = [rank_map[tbl] for tbl, _ in lock_events]
        assert 5 in ranks and 6 in ranks
        assert ranks == sorted(ranks)
        assert ranks.index(5) < ranks.index(6)
        conf_stmt = next(stmt for tbl, stmt in lock_events if tbl == "payment_capture_conflicts")
        assert "payment_capture_conflicts.id ASC" in conf_stmt

        # 2. Duplicate processed refund webhook using pay_cap_2 works cleanly & respects canonical lock order
        lock_events.clear()
        s_wh = PgSession()
        try:
            wh_out = process_refund_webhook(
                s_wh,
                event_type="refund.processed",
                payload={
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": rfnd_1,
                                "payment_id": p_cap_2,
                                "amount": 50000,
                                "currency": "INR",
                                "status": "processed",
                                "speed_processed": "normal",
                            }
                        }
                    }
                },
            )
            s_wh.commit()
            assert wh_out["status"] == "processed"
        finally:
            s_wh.close()

        wh_ranks = [rank_map[tbl] for tbl, _ in lock_events]
        assert 5 in wh_ranks and 6 in wh_ranks
        assert wh_ranks == sorted(wh_ranks)
        assert wh_ranks.index(5) < wh_ranks.index(6)

        # 3. _sync_refund_status_core with provider_refund_id uses orphaned gateway payment ID and canonical lock order
        s_sync = PgSession()
        try:
            ref_other = Refund(
                payment_id=pid,
                order_id=oid,
                seller_order_id=None,
                return_id=None,
                refund_number=ref_num_2,
                provider="razorpay",
                provider_payment_id=p_cap_other,
                provider_refund_id=rfnd_2,
                amount=Decimal("500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="processing",
            )
            s_sync.add(ref_other)
            s_sync.commit()
            ref_other_id = ref_other.id
        finally:
            s_sync.close()

        lock_events.clear()
        s_sync2 = PgSession()
        try:
            synced_other = _sync_refund_status_core(
                s_sync2, refund_id=ref_other_id, business_id=None, require_marketplace=False
            )
            assert synced_other.status == "processed"
        finally:
            s_sync2.close()

        sync_ranks = [rank_map[tbl] for tbl, _ in lock_events]
        assert 5 in sync_ranks and 6 in sync_ranks
        assert sync_ranks == sorted(sync_ranks)
        assert sync_ranks.index(5) < sync_ranks.index(6)

        # Verify conflict transitioned atomically to 'refunded' while payment stayed 'failed' and ledger stayed empty
        s_ver = PgSession()
        try:
            p_final = s_ver.get(Payment, pid)
            c_final = s_ver.get(PaymentCaptureConflict, c_lo_id)
            assert p_final.status == "failed"
            assert p_final.provider_payment_id == p_fail_1
            assert c_final.status == "refunded"
            assert c_final.recovery_refund_id == ref_id
            assert c_final.resolved_at is not None
            assert (
                s_ver.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.seller_order_id == seeded["seller_order_id"]
                    )
                )
                .scalars()
                .all()
                == []
            )
        finally:
            s_ver.close()
    finally:
        event.remove(pg_engine, "before_cursor_execute", _track_locks)


def test_resolve_refund_gateway_payment_id_rules_and_ordinary_guard(
    db_session: Session,
):
    pay_none = Payment(
        id=uuid.uuid4(),
        order_id=uuid.uuid4(),
        payment_number="P1",
        provider="razorpay",
        provider_payment_id=None,
        amount=Decimal("100.00"),
        currency="INR",
        status="failed",
    )
    pay_old = Payment(
        id=uuid.uuid4(),
        order_id=pay_none.order_id,
        payment_number="P2",
        provider="razorpay",
        provider_payment_id="pay_old_1",
        amount=Decimal("100.00"),
        currency="INR",
        status="failed",
    )

    orph_own = Refund(
        payment_id=pay_old.id,
        order_id=pay_old.order_id,
        refund_number="R-O-1",
        provider="razorpay",
        provider_payment_id="pay_cap_sibling_2",
        amount=Decimal("100.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
    )
    orph_fallback = Refund(
        payment_id=pay_old.id,
        order_id=pay_old.order_id,
        refund_number="R-O-2",
        provider="razorpay",
        provider_payment_id=None,
        amount=Decimal("100.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
    )
    orph_both_missing = Refund(
        payment_id=pay_none.id,
        order_id=pay_none.order_id,
        refund_number="R-O-3",
        provider="razorpay",
        provider_payment_id=None,
        amount=Decimal("100.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
    )
    ordinary_mismatch = Refund(
        payment_id=pay_old.id,
        order_id=pay_old.order_id,
        refund_number="R-NORM-1",
        provider="razorpay",
        provider_payment_id="pay_cap_sibling_2",
        amount=Decimal("100.00"),
        refund_type="return",
        is_orphaned_capture_refund=False,
        currency="INR",
    )

    assert resolve_refund_gateway_payment_id(payment=pay_old, refund=orph_own) == "pay_cap_sibling_2"
    with pytest.raises(ValueError, match="Gateway payment ID is missing"):
        resolve_refund_gateway_payment_id(payment=pay_old, refund=orph_fallback)
    with pytest.raises(ValueError, match="Gateway payment ID is missing"):
        resolve_refund_gateway_payment_id(payment=pay_none, refund=orph_both_missing)

    # Ordinary refund still enforces strict Payment.provider_payment_id match
    with pytest.raises(ValueError, match="Gateway payment does not match internal payment"):
        resolve_refund_gateway_payment_id(payment=pay_old, refund=ordinary_mismatch)
    with pytest.raises(ValueError, match="Gateway payment ID is missing"):
        resolve_refund_gateway_payment_id(
            payment=pay_none,
            refund=Refund(
                payment_id=pay_none.id,
                order_id=pay_none.order_id,
                refund_number="R-NORM-2",
                provider="razorpay",
                provider_payment_id=None,
                amount=Decimal("100.00"),
                refund_type="standard",
                is_orphaned_capture_refund=False,
                currency="INR",
            ),
        )

    # _validate_refund_gateway_payload rejects mismatch for orphaned & normal refunds alike
    _validate_refund_gateway_payload(
        payment=pay_old,
        refund=orph_own,
        gateway_payload={
            "id": "rfnd_ok",
            "payment_id": "pay_cap_sibling_2",
            "amount": 10000,
            "currency": "INR",
            "status": "processed",
        },
        expected_status="processed",
    )
    with pytest.raises(ValueError, match="Gateway payment does not match internal payment"):
        _validate_refund_gateway_payload(
            payment=pay_old,
            refund=orph_own,
            gateway_payload={
                "id": "rfnd_bad",
                "payment_id": "pay_wrong_pid",
                "amount": 10000,
                "currency": "INR",
                "status": "processed",
            },
            expected_status="processed",
        )


# =====================================================================
# 6. SYNCHRONOUS PAYMENT VERIFICATION CONFLICT PERSISTENCE
# =====================================================================


def test_pg_sync_verification_conflict_persistence_scenarios_a_and_b_and_http_lifecycle(
    pg_isolated_session_factory, monkeypatch
):
    """
    Verify on real PostgreSQL + FastAPI dependency lifecycle (including get_db rollback
    on HTTPException) that synchronous verification durably persists Scenario A (matching ID),
    Scenario B (secondary captured attempt), duplicate idempotency, and resolved immutability.
    """
    _, PgSession = pg_isolated_session_factory
    reset_rate_limiters()
    uid = uuid.uuid4().hex[:6]
    p_a_id_str = f"pay_sync_a_{uid}"
    p_b_orig_str = f"pay_sync_b_1_{uid}"
    p_b_sib_str = f"pay_sync_b_2_{uid}"
    p_rec_str = f"pay_sync_rec_{uid}"
    p_ref_orig_str = f"pay_sync_ref_1_{uid}"
    p_ref_sib_str = f"pay_sync_ref_2_{uid}"

    def _override_pg_db():
        s = PgSession()
        try:
            yield s
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    fastapi_app.dependency_overrides[get_db] = _override_pg_db
    try:
        setup_db = PgSession()
        try:
            # Scenario A: guest order, failed payment with pay_sync_a
            s_a = _seed_marketplace_order(
                setup_db, payment_status="failed", provider_payment_id=p_a_id_str
            )

            # Scenario B: registered customer order, failed payment with pay_sync_b_1
            cust_user = User(
                first_name="Sync",
                last_name="Buyer",
                email=f"sync_buyer_{uid}@example.com",
                password_hash="h",
                is_active=True,
                is_verified=True,
            )
            setup_db.add(cust_user)
            setup_db.flush()
            setup_db.add(UserRole(user_id=cust_user.id, role="CUSTOMER"))
            cust = Customer(
                business_id=None,
                user_id=cust_user.id,
                first_name="Sync",
                last_name="Buyer",
                email=cust_user.email,
                phone="+919999999999",
                status="active",
            )
            setup_db.add(cust)
            setup_db.flush()
            cust_headers = {
                "Authorization": f"Bearer {create_access_token(str(cust_user.id))}"
            }

            s_b = _seed_marketplace_order(
                setup_db, payment_status="failed", provider_payment_id=p_b_orig_str
            )
            ord_b = setup_db.get(Order, s_b["order_id"])
            ord_b.customer_id = cust.id
            setup_db.commit()

            # Pre-resolved refunded conflict (Payment stays 'failed')
            s_ref = _seed_marketplace_order(
                setup_db, payment_status="failed", provider_payment_id=p_ref_orig_str
            )
            orphan_refund = Refund(
                payment_id=s_ref["payment_id"],
                order_id=s_ref["order_id"],
                seller_order_id=None,
                return_id=None,
                refund_number=f"REF-SYNC-IMM-{uid}",
                provider="razorpay",
                provider_payment_id=p_ref_sib_str,
                amount=Decimal("500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
                currency="INR",
                status="processed",
            )
            setup_db.add(orphan_refund)
            setup_db.commit()
            orphan_refund_id = orphan_refund.id
            c_refunded = record_payment_capture_conflict(
                setup_db,
                payment_id=s_ref["payment_id"],
                provider_order_id=s_ref["provider_order_id"],
                gateway_payment_id=p_ref_sib_str,
                captured_amount=Decimal("500.00"),
                currency="INR",
                detected_via="webhook",
                commit=True,
            )
            ref_resolved_ts = datetime.now(timezone.utc)
            c_refunded.status = "refunded"
            c_refunded.recovery_refund_id = orphan_refund_id
            c_refunded.resolved_by_user_id = s_ref["admin_id"]
            c_refunded.resolution_notes = "Already refunded orphaned capture"
            c_refunded.resolved_at = ref_resolved_ts
            setup_db.commit()
            c_refunded_id = c_refunded.id

            # Pre-recovered conflict (Payment already 'captured' via recovered ID)
            s_rec = _seed_marketplace_order(
                setup_db,
                payment_status="captured",
                order_payment_status="paid",
                provider_payment_id=p_rec_str,
                reserve_stock=True,
            )
            c_rec = PaymentCaptureConflict(
                payment_id=s_rec["payment_id"],
                order_id=s_rec["order_id"],
                provider_order_id=s_rec["provider_order_id"],
                gateway_payment_id=p_rec_str,
                captured_amount=Decimal("500.00"),
                currency="INR",
                detected_via="webhook",
                status="recovered",
                resolved_by_user_id=s_rec["admin_id"],
                resolution_notes="Order recovered",
                resolved_at=datetime.now(timezone.utc),
            )
            setup_db.add(c_rec)
            setup_db.commit()
            c_rec_id = c_rec.id
        finally:
            setup_db.close()

        gw_by_pid = {
            p_a_id_str: {
                "id": p_a_id_str,
                "order_id": s_a["provider_order_id"],
                "amount": s_a["amount_paise"],
                "currency": "INR",
                "status": "captured",
                "method": "upi",
                "captured": True,
                "fee": 1100,
                "key_secret": "DO_NOT_PERSIST",
            },
            p_b_sib_str: {
                "id": p_b_sib_str,
                "order_id": s_b["provider_order_id"],
                "amount": s_b["amount_paise"],
                "currency": "INR",
                "status": "captured",
                "method": "card",
                "captured": True,
                "fee": 1250,
            },
            p_ref_sib_str: {
                "id": p_ref_sib_str,
                "order_id": s_ref["provider_order_id"],
                "amount": s_ref["amount_paise"],
                "currency": "INR",
                "status": "captured",
                "method": "upi",
                "captured": True,
                "fee": 1000,
            },
        }
        monkeypatch.setattr(
            "app.services.payment_service.verify_razorpay_signature",
            lambda **kwargs: None,
        )
        monkeypatch.setattr(
            "app.services.payment_service.fetch_razorpay_payment",
            lambda gpid: gw_by_pid[gpid],
        )

        with TestClient(fastapi_app) as pg_client:
            # 1. Scenario A via guest verification API -> HTTP 409 (not 200), durable conflict committed
            resp_a = pg_client.post(
                f"/marketplace/payments/{s_a['payment_id']}/guest-verify",
                json={
                    "order_number": s_a["order_number"],
                    "customer_email": "guest.4d4b@example.com",
                    "razorpay_payment_id": p_a_id_str,
                    "razorpay_order_id": s_a["provider_order_id"],
                    "razorpay_signature": "valid_sig",
                },
            )
            assert resp_a.status_code == 409
            assert "manual reconciliation" in resp_a.json()["detail"].lower()

            # 2. Scenario B via authenticated customer verification API -> HTTP 409
            resp_b1 = pg_client.post(
                f"/marketplace/payments/{s_b['payment_id']}/verify",
                headers=cust_headers,
                json={
                    "razorpay_payment_id": p_b_sib_str,
                    "razorpay_order_id": s_b["provider_order_id"],
                    "razorpay_signature": "valid_sig",
                },
            )
            assert resp_b1.status_code == 409

            # 3. Duplicate synchronous verification -> HTTP 409, idempotent single conflict row
            resp_b2 = pg_client.post(
                f"/marketplace/payments/{s_b['payment_id']}/verify",
                headers=cust_headers,
                json={
                    "razorpay_payment_id": p_b_sib_str,
                    "razorpay_order_id": s_b["provider_order_id"],
                    "razorpay_signature": "valid_sig",
                },
            )
            assert resp_b2.status_code == 409

        # Independent session confirms durable PG persistence even after get_db rollback on 409
        verify_db = PgSession()
        try:
            # Scenario A assertions
            conf_a = verify_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == s_a["payment_id"]
                )
            ).scalar_one()
            assert conf_a.gateway_payment_id == p_a_id_str
            assert conf_a.detected_via == "verification"
            assert conf_a.status == "open"
            assert conf_a.gateway_response["fee"] == 1100
            assert "key_secret" not in conf_a.gateway_response

            log_a = verify_db.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment",
                    ReconciliationLog.entity_id == s_a["payment_id"],
                )
            ).scalar_one()
            assert log_a.outcome == "mismatch"
            assert log_a.local_status_before == "failed"
            assert log_a.gateway_status == "captured"
            assert log_a.local_status_after == "failed"

            assert verify_db.get(Payment, s_a["payment_id"]).status == "failed"
            assert verify_db.get(Order, s_a["order_id"]).payment_status == "unpaid"
            assert verify_db.get(Inventory, s_a["inventory_id"]).reserved_quantity == 0
            assert verify_db.get(InventoryReservation, s_a["reservation_id"]).status == "released"

            # Scenario B assertions (pay_sync_b_2 captured on conflict; original pay_sync_b_1 preserved)
            conf_b_rows = verify_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == s_b["payment_id"]
                )
            ).scalars().all()
            assert len(conf_b_rows) == 1
            assert conf_b_rows[0].gateway_payment_id == p_b_sib_str
            assert conf_b_rows[0].detected_via == "verification"
            assert conf_b_rows[0].status == "open"

            pay_b = verify_db.get(Payment, s_b["payment_id"])
            assert pay_b.status == "failed"
            assert pay_b.provider_payment_id == p_b_orig_str
            assert verify_db.get(Order, s_b["order_id"]).payment_status == "unpaid"
            assert verify_db.get(Inventory, s_b["inventory_id"]).reserved_quantity == 0
            assert verify_db.get(InventoryReservation, s_b["reservation_id"]).status == "released"
            assert (
                verify_db.execute(
                    select(SellerLedgerEntry).where(
                        SellerLedgerEntry.payment_id.in_(
                            [s_a["payment_id"], s_b["payment_id"]]
                        )
                    )
                )
                .scalars()
                .all()
                == []
            )

            # Resolved 'refunded' conflict never reopened on verification replay
            with pytest.raises(PaymentCaptureConflictError):
                verify_marketplace_payment(
                    verify_db,
                    payment_id=s_ref["payment_id"],
                    razorpay_payment_id=p_ref_sib_str,
                    razorpay_order_id=s_ref["provider_order_id"],
                    razorpay_signature="valid_sig",
                    guest_order_number=s_ref["order_number"],
                    guest_email="guest.4d4b@example.com",
                )
            verify_db.expire_all()
            c_ref_after = verify_db.get(PaymentCaptureConflict, c_refunded_id)
            assert c_ref_after.status == "refunded"
            assert c_ref_after.recovery_refund_id == orphan_refund_id
            assert c_ref_after.resolution_notes == "Already refunded orphaned capture"
            assert c_ref_after.detected_via == "webhook"

            # Resolved 'recovered' conflict never reopened on verification replay
            verified_rec = verify_marketplace_payment(
                verify_db,
                payment_id=s_rec["payment_id"],
                razorpay_payment_id=p_rec_str,
                razorpay_order_id=s_rec["provider_order_id"],
                razorpay_signature="valid_sig",
                guest_order_number=s_rec["order_number"],
                guest_email="guest.4d4b@example.com",
            )
            assert verified_rec.status == "captured"
            c_rec_after = verify_db.get(PaymentCaptureConflict, c_rec_id)
            assert c_rec_after.status == "recovered"
            assert c_rec_after.resolution_notes == "Order recovered"
        finally:
            verify_db.close()
    finally:
        fastapi_app.dependency_overrides.clear()
        reset_rate_limiters()


def test_pg_sync_verification_tx_boundaries_race_and_persistence_failure_retry(
    pg_isolated_session_factory, monkeypatch
):
    """
    Verify on real PostgreSQL:
      1. Conflict persistence failure rolls back both conflict & reconciliation log atomically
         and surfaces the error rather than returning success; a subsequent retry persists cleanly.
      2. A concurrent failure race occurring while external gateway verification runs outside DB
         locks is caught after FOR UPDATE re-lock, rolls back cleanly, and durably persists conflict.
    """
    _, PgSession = pg_isolated_session_factory
    uid = uuid.uuid4().hex[:6]
    p_fail_retry = f"pay_fail_retry_{uid}"
    p_race_fail = f"pay_race_fail_{uid}"
    p_race_cap = f"pay_race_cap_{uid}"

    setup_db = PgSession()
    try:
        s_retry = _seed_marketplace_order(
            setup_db, payment_status="failed", provider_payment_id=p_fail_retry
        )
        s_race = _seed_marketplace_order(
            setup_db,
            payment_status="initiated",
            provider_payment_id=None,
            reserve_stock=True,
        )
    finally:
        setup_db.close()

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda gpid: {
            "id": p_fail_retry,
            "order_id": s_retry["provider_order_id"],
            "amount": s_retry["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
            "fee": 1000,
        },
    )

    # 1. Fail INSIDE fresh persistence transaction (after conflict flush) -> rollback atomicity + error surfaced
    orig_create_log = payment_service.create_reconciliation_log

    def _boom_log(*args, **kwargs):
        raise RuntimeError("Simulated audit log persistence outage")

    monkeypatch.setattr(payment_service, "create_reconciliation_log", _boom_log)
    s_err = PgSession()
    try:
        with pytest.raises(RuntimeError, match="Simulated audit log persistence outage"):
            verify_marketplace_payment(
                s_err,
                payment_id=s_retry["payment_id"],
                razorpay_payment_id=p_fail_retry,
                razorpay_order_id=s_retry["provider_order_id"],
                razorpay_signature="sig",
                guest_order_number=s_retry["order_number"],
                guest_email="guest.4d4b@example.com",
            )
    finally:
        s_err.close()

    chk1 = PgSession()
    try:
        # Both conflict and reconciliation log rolled back atomically on failure
        assert (
            chk1.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == s_retry["payment_id"]
                )
            )
            .scalars()
            .all()
            == []
        )
        assert (
            chk1.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment",
                    ReconciliationLog.entity_id == s_retry["payment_id"],
                )
            )
            .scalars()
            .all()
            == []
        )
        assert chk1.get(Payment, s_retry["payment_id"]).status == "failed"
    finally:
        chk1.close()

    # 2. Retry succeeds in discovering & durably persisting conflict + reconciliation log
    monkeypatch.setattr(payment_service, "create_reconciliation_log", orig_create_log)
    s_ok = PgSession()
    try:
        with pytest.raises(PaymentCaptureConflictError):
            verify_marketplace_payment(
                s_ok,
                payment_id=s_retry["payment_id"],
                razorpay_payment_id=p_fail_retry,
                razorpay_order_id=s_retry["provider_order_id"],
                razorpay_signature="sig",
                guest_order_number=s_retry["order_number"],
                guest_email="guest.4d4b@example.com",
            )
    finally:
        s_ok.close()

    chk2 = PgSession()
    try:
        c_persisted = chk2.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_retry["payment_id"]
            )
        ).scalar_one()
        assert c_persisted.gateway_payment_id == p_fail_retry
        assert c_persisted.detected_via == "verification"
        assert (
            chk2.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment",
                    ReconciliationLog.entity_id == s_retry["payment_id"],
                )
            )
            .scalar_one()
            .outcome
            == "mismatch"
        )
    finally:
        chk2.close()

    # 3. Race: payment starts 'initiated', webhook marks it 'failed' WHILE gateway call runs outside locks
    race_fired = {"done": False}

    def _racing_fetch(gpid: str):
        if not race_fired["done"]:
            race_fired["done"] = True
            s_wh = PgSession()
            try:
                p_row = s_wh.get(Payment, s_race["payment_id"])
                p_row.status = "failed"
                p_row.provider_payment_id = p_race_fail
                s_wh.get(Inventory, s_race["inventory_id"]).reserved_quantity = 0
                res_row = s_wh.get(InventoryReservation, s_race["reservation_id"])
                res_row.status = "released"
                res_row.released_at = datetime.now(timezone.utc)
                s_wh.commit()
            finally:
                s_wh.close()
        return {
            "id": p_race_cap,
            "order_id": s_race["provider_order_id"],
            "amount": s_race["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
            "fee": 1200,
        }

    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        _racing_fetch,
    )

    s_ver = PgSession()
    try:
        with pytest.raises(PaymentCaptureConflictError):
            verify_marketplace_payment(
                s_ver,
                payment_id=s_race["payment_id"],
                razorpay_payment_id=p_race_cap,
                razorpay_order_id=s_race["provider_order_id"],
                razorpay_signature="sig",
                guest_order_number=s_race["order_number"],
                guest_email="guest.4d4b@example.com",
            )
    finally:
        s_ver.close()

    chk3 = PgSession()
    try:
        c_race = chk3.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_race["payment_id"]
            )
        ).scalar_one()
        assert c_race.gateway_payment_id == p_race_cap
        assert c_race.detected_via == "verification"
        pay_race = chk3.get(Payment, s_race["payment_id"])
        assert pay_race.status == "failed"
        assert pay_race.provider_payment_id == p_race_fail
        assert chk3.get(Order, s_race["order_id"]).payment_status == "unpaid"
        assert chk3.get(Inventory, s_race["inventory_id"]).reserved_quantity == 0
        assert chk3.get(InventoryReservation, s_race["reservation_id"]).status == "released"
        assert (
            chk3.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == s_race["payment_id"]
                )
            )
            .scalars()
            .all()
            == []
        )
    finally:
        chk3.close()


def test_sync_verification_ordinary_capture_and_mismatch_guards_intact(
    client: TestClient,
    db_session: Session,
    monkeypatch,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    """
    Ensure fixing failed-payment conflict discovery leaves ordinary verification
    (initiated -> captured + ledger), cross-payment sibling rejections, authorized
    mismatch rejection, captured mismatch rejection, and gateway-failed verification intact.
    """
    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature",
        lambda **kwargs: None,
    )

    # 1. Ordinary initiated guest payment verification still succeeds (HTTP 200) and posts ledger
    s_ok = _seed_marketplace_order(
        db_session, payment_status="initiated", provider_payment_id=None, reserve_stock=True
    )
    s_other_owner = _seed_marketplace_order(
        db_session, payment_status="failed", provider_payment_id="pay_other_owner_guard"
    )
    s_fail_with_other_pid = _seed_marketplace_order(
        db_session, payment_status="failed", provider_payment_id="pay_fail_guard_orig"
    )
    s_auth = _seed_marketplace_order(
        db_session, payment_status="authorized", provider_payment_id="pay_auth_guard_1", reserve_stock=True
    )
    s_fail_gw_fail = _seed_marketplace_order(
        db_session, payment_status="failed", provider_payment_id="pay_fail_still_fail"
    )

    gw_map = {
        "pay_ok_1": {
            "id": "pay_ok_1",
            "order_id": s_ok["provider_order_id"],
            "amount": s_ok["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
            "fee": 1000,
        },
        "pay_other_owner_guard": {
            "id": "pay_other_owner_guard",
            "order_id": s_fail_with_other_pid["provider_order_id"],
            "amount": s_fail_with_other_pid["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        },
        "pay_auth_guard_2": {
            "id": "pay_auth_guard_2",
            "order_id": s_auth["provider_order_id"],
            "amount": s_auth["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        },
        "pay_fail_still_fail": {
            "id": "pay_fail_still_fail",
            "order_id": s_fail_gw_fail["provider_order_id"],
            "amount": s_fail_gw_fail["amount_paise"],
            "currency": "INR",
            "status": "failed",
            "error_description": "Card declined",
        },
    }
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment",
        lambda gpid: gw_map[gpid],
    )

    ok_resp = client.post(
        f"/marketplace/payments/{s_ok['payment_id']}/guest-verify",
        json={
            "order_number": s_ok["order_number"],
            "customer_email": "guest.4d4b@example.com",
            "razorpay_payment_id": "pay_ok_1",
            "razorpay_order_id": s_ok["provider_order_id"],
            "razorpay_signature": "sig",
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "captured"
    assert db_session.get(Order, s_ok["order_id"]).payment_status == "paid"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.payment_id == s_ok["payment_id"]
            )
        )
        .scalars()
        .all()
        != []
    )
    assert (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_ok["payment_id"]
            )
        )
        .scalars()
        .all()
        == []
    )

    # 2. Captured payment re-verified with different ID -> HTTP 400 Another payment captured
    cap_diff = client.post(
        f"/marketplace/payments/{s_ok['payment_id']}/guest-verify",
        json={
            "order_number": s_ok["order_number"],
            "customer_email": "guest.4d4b@example.com",
            "razorpay_payment_id": "pay_diff_after_cap",
            "razorpay_order_id": s_ok["provider_order_id"],
            "razorpay_signature": "sig",
        },
    )
    assert cap_diff.status_code == 400
    assert cap_diff.json()["detail"] == "Another payment has already been captured"

    # 3. Failed payment cannot claim gateway payment ID already owned by another local Payment
    cross_owner = client.post(
        f"/marketplace/payments/{s_fail_with_other_pid['payment_id']}/guest-verify",
        json={
            "order_number": s_fail_with_other_pid["order_number"],
            "customer_email": "guest.4d4b@example.com",
            "razorpay_payment_id": "pay_other_owner_guard",
            "razorpay_order_id": s_fail_with_other_pid["provider_order_id"],
            "razorpay_signature": "sig",
        },
    )
    assert cross_owner.status_code == 400
    assert cross_owner.json()["detail"] == "Razorpay payment ID mismatch"
    assert (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_fail_with_other_pid["payment_id"]
            )
        )
        .scalars()
        .all()
        == []
    )

    # 4. Authorized payment keeps strict Razorpay payment ID mismatch protection
    auth_mismatch = client.post(
        f"/marketplace/payments/{s_auth['payment_id']}/guest-verify",
        json={
            "order_number": s_auth["order_number"],
            "customer_email": "guest.4d4b@example.com",
            "razorpay_payment_id": "pay_auth_guard_2",
            "razorpay_order_id": s_auth["provider_order_id"],
            "razorpay_signature": "sig",
        },
    )
    assert auth_mismatch.status_code == 400
    assert auth_mismatch.json()["detail"] == "Razorpay payment ID mismatch"
    assert db_session.get(Payment, s_auth["payment_id"]).status == "authorized"

    # 5. Failed payment when gateway ALSO says 'failed' -> HTTP 400, NO conflict persisted
    still_fail = client.post(
        f"/marketplace/payments/{s_fail_gw_fail['payment_id']}/guest-verify",
        json={
            "order_number": s_fail_gw_fail["order_number"],
            "customer_email": "guest.4d4b@example.com",
            "razorpay_payment_id": "pay_fail_still_fail",
            "razorpay_order_id": s_fail_gw_fail["provider_order_id"],
            "razorpay_signature": "sig",
        },
    )
    assert still_fail.status_code == 400
    assert still_fail.json()["detail"] == "Cannot verify payment with status failed"
    assert (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == s_fail_gw_fail["payment_id"]
            )
        )
        .scalars()
        .all()
        == []
    )

    # 6. Legacy single-business verify endpoint also persists capture conflict and returns HTTP 409
    owner = create_user()
    leg_biz, _ = create_business_with_membership(user=owner, role="owner")
    leg_store = create_store(business=leg_biz)
    leg_cart = Cart(
        business_id=leg_biz.id,
        store_id=leg_store.id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(leg_cart)
    db_session.flush()
    leg_order = Order(
        order_number=f"LEG-4D4B-{uuid.uuid4().hex[:6].upper()}",
        business_id=leg_biz.id,
        store_id=leg_store.id,
        cart_id=leg_cart.id,
        customer_name="Legacy Buyer",
        customer_email="legacy.4d4b@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "MG Rd",
            "city": "BLR",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=Decimal("500.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
        refund_status="none",
    )
    db_session.add(leg_order)
    db_session.flush()
    leg_pay = Payment(
        order_id=leg_order.id,
        business_id=leg_biz.id,
        store_id=leg_store.id,
        payment_number=f"PAY-LEG-{uuid.uuid4().hex[:6].upper()}",
        provider="razorpay",
        provider_order_id="order_leg_fail_1",
        provider_payment_id="pay_leg_fail_1",
        amount=Decimal("500.00"),
        currency="INR",
        status="failed",
    )
    db_session.add(leg_pay)
    db_session.commit()
    gw_map["pay_leg_fail_1"] = {
        "id": "pay_leg_fail_1",
        "order_id": "order_leg_fail_1",
        "amount": 50000,
        "currency": "INR",
        "status": "captured",
        "method": "upi",
        "captured": True,
    }
    leg_resp = client.post(
        f"/businesses/{leg_biz.id}/payments/{leg_pay.id}/verify",
        headers=auth_headers(owner),
        json={
            "razorpay_payment_id": "pay_leg_fail_1",
            "razorpay_order_id": "order_leg_fail_1",
            "razorpay_signature": "sig",
        },
    )
    assert leg_resp.status_code == 409
    assert (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == leg_pay.id
            )
        )
        .scalar_one()
        .detected_via
        == "verification"
    )
