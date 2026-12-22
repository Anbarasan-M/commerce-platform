from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.admin_audit_outbox import AdminAuditOutbox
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
from app.models.payment_recovery_window import PaymentRecoveryWindow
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
from app.services import (
    payment_gateway,
    payment_reconciliation_service,
    payment_service,
    refund_service,
)
from app.services.capture_conflict_service import (
    recover_conflict_via_admin_api,
    refund_conflict_via_admin_api,
)
from app.services.inventory_reservation_service import (
    create_reservation_for_order_item,
    expire_stale_reservations,
)
from app.services.marketplace_order_service import (
    cancel_customer_unpaid_order,
    update_seller_order_status,
)
from app.services.order_payment_service import (
    LOCAL_CANCELLATION_FAILURE_REASON,
    LOCAL_EXPIRY_FAILURE_REASON,
)
from app.services.payment_service import (
    InvalidRecoveryOrderStateError,
    PaymentCaptureConflictError,
    _create_razorpay_order_for_locked_payment,
    create_marketplace_razorpay_order,
    handle_failed_payment,
    recover_payment_capture_conflict,
    verify_marketplace_payment,
)
from app.services.payment_webhook_service import enqueue_razorpay_webhook
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.services.reconciliation_runner import (
    get_stale_payment_candidates,
    run_reconciliation,
)
from app.services.refund_service import initiate_orphaned_capture_refund

from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _make_alembic_cfg() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
    return cfg


def _ensure_commission_rule(db: Session, created_by_user_id: uuid.UUID) -> None:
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
                created_by_user_id=created_by_user_id,
            )
        )
        db.flush()


def _seed_marketplace_order(
    db: Session,
    *,
    num_sellers: int = 1,
    item_price: Decimal = Decimal("500.00"),
    item_qty: int = 2,
    stock: int = 10,
    expires_at: datetime | None = None,
    payment_statuses: tuple[str, ...] = ("initiated",),
    order_payment_status: str = "unpaid",
    provider_payment_id: str | None = None,
    with_registered_customer: bool = True,
) -> dict:
    admin = User(
        first_name="Admin",
        last_name="4D6B",
        email=f"adm_4d6b_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db.add(admin)
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
    db.flush()
    _ensure_commission_rule(db, admin.id)

    cust_user = None
    customer = None
    if with_registered_customer:
        cust_user = User(
            first_name="Buyer",
            last_name="4D6B",
            email=f"buyer_4d6b_{uuid.uuid4().hex[:8]}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(cust_user)
        db.flush()
        db.add(UserRole(user_id=cust_user.id, role="CUSTOMER"))
        customer = Customer(
            business_id=None,
            user_id=cust_user.id,
            first_name="Buyer",
            last_name="4D6B",
            email=cust_user.email,
        )
        db.add(customer)
        db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id if customer else None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(cart)
    db.flush()

    line_total = item_price * item_qty
    order_total = line_total * num_sellers

    order = Order(
        order_number=f"ORD-6B-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id if customer else None,
        customer_name="Buyer 4D6B",
        customer_email=cust_user.email if cust_user else "guest_6b@example.com",
        customer_phone="+919999999999",
        shipping_address={
            "address_line_1": "123 Market St",
            "city": "Bengaluru",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=order_total,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=order_total,
        status="pending",
        payment_status=order_payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    res_expiry = expires_at or (datetime.now(timezone.utc) - timedelta(minutes=10))
    sellers: list[dict] = []

    for idx in range(num_sellers):
        biz = Business(
            name=f"Seller 4D6B {idx}",
            slug=f"sel-6b-{idx}-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()

        store = Store(
            business_id=biz.id,
            name=f"Store 4D6B {idx}",
            slug=f"st-6b-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        db.add(store)
        db.flush()

        prod = Product(
            business_id=biz.id,
            store_id=store.id,
            name=f"Prod 4D6B {idx}",
            slug=f"pr-6b-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        db.add(prod)
        db.flush()

        var = ProductVariant(
            product_id=prod.id,
            name="Default",
            sku=f"SKU-6B-{idx}-{uuid.uuid4().hex[:6].upper()}",
            price=item_price,
            attributes={},
            status="active",
        )
        db.add(var)
        db.flush()

        inv = Inventory(
            variant_id=var.id,
            quantity_on_hand=stock,
            reserved_quantity=0,
        )
        db.add(inv)
        db.flush()

        so = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-6B-{idx}-{uuid.uuid4().hex[:8].upper()}",
            business_id=biz.id,
            store_id=store.id,
            currency="INR",
            subtotal=line_total,
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=line_total,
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
            quantity=item_qty,
            unit_price=item_price,
            line_total=line_total,
        )
        db.add(oi)
        db.flush()

        res = create_reservation_for_order_item(
            db,
            inventory=inv,
            order_item=oi,
            marketplace_order_id=order.id,
            seller_order_id=so.id,
            expires_at=res_expiry,
        )
        db.flush()
        sellers.append(
            {
                "business_id": biz.id,
                "store_id": store.id,
                "variant_id": var.id,
                "inventory_id": inv.id,
                "seller_order_id": so.id,
                "order_item_id": oi.id,
                "reservation_id": res.id,
            }
        )

    payments: list[dict] = []
    for p_idx, p_status in enumerate(payment_statuses):
        p_oid = None if p_status == "pending" else f"ord_6b_{uuid.uuid4().hex[:10]}"
        p_pid = provider_payment_id if (p_idx == 0 and provider_payment_id) else None
        if p_status in {"authorized", "captured"} and p_pid is None:
            p_pid = f"pay_6b_init_{uuid.uuid4().hex[:8]}"
        pay = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-6B-{p_idx}-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=p_oid,
            provider_payment_id=p_pid,
            amount=order_total,
            currency="INR",
            status=p_status,
            failure_reason="Card declined" if p_status == "failed" else None,
        )
        db.add(pay)
        db.flush()
        payments.append(
            {
                "payment_id": pay.id,
                "provider_order_id": p_oid,
                "provider_payment_id": p_pid,
                "status": p_status,
            }
        )

    db.commit()
    return {
        "admin": admin,
        "admin_id": admin.id,
        "customer_user": cust_user,
        "customer_id": customer.id if customer else None,
        "order_id": order.id,
        "order_number": order.order_number,
        "amount": order_total,
        "amount_paise": int(order_total * 100),
        "sellers": sellers,
        "payments": payments,
        "payment_id": payments[0]["payment_id"] if payments else None,
        "provider_order_id": payments[0]["provider_order_id"] if payments else None,
    }


def _webhook_payload(
    *,
    event_type: str,
    gateway_payment_id: str,
    gateway_order_id: str,
    amount_paise: int,
    currency: str = "INR",
    error_description: str | None = None,
) -> dict:
    entity: dict = {
        "id": gateway_payment_id,
        "order_id": gateway_order_id,
        "amount": amount_paise,
        "currency": currency,
        "status": "captured" if event_type == "payment.captured" else "failed",
        "method": "upi",
        "captured": event_type == "payment.captured",
    }
    if event_type == "payment.captured":
        entity["fee"] = 1200
    if error_description:
        entity["error_description"] = error_description
    return {
        "event": event_type,
        "payload": {"payment": {"entity": entity}},
    }


# =====================================================================
# MIGRATION 9 (m0b1c2d3e4f5) SCHEMA, CONSTRAINTS & SAFE DOWNGRADE
# =====================================================================


def test_postgres_migration_9_payment_recovery_windows_upgrade_downgrade_and_constraints(
    monkeypatch,
):
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as (pg_engine, PgSession):
        isolated_url = pg_engine.url.render_as_string(hide_password=False)
        monkeypatch.setattr(settings, "DATABASE_URL", isolated_url)
        alembic_cfg = _make_alembic_cfg()

        insp = inspect(pg_engine)
        assert "payment_recovery_windows" in insp.get_table_names()
        cols = {c["name"] for c in insp.get_columns("payment_recovery_windows")}
        assert {
            "id",
            "payment_id",
            "order_id",
            "closure_source",
            "closed_at",
            "created_at",
        }.issubset(cols)
        checks = {
            c["name"] for c in insp.get_check_constraints("payment_recovery_windows")
        }
        assert "ck_payment_recovery_windows_closure_source_valid" in checks
        uniques = {
            u["name"] for u in insp.get_unique_constraints("payment_recovery_windows")
        }
        assert "uq_payment_recovery_windows_payment_id" in uniques
        indexes = {i["name"] for i in insp.get_indexes("payment_recovery_windows")}
        assert {
            "ix_payment_recovery_windows_source_closed_at",
            "ix_payment_recovery_windows_order_id",
        }.issubset(indexes)

        with PgSession() as s:
            seeded = _seed_marketplace_order(s, expires_at=datetime.now(timezone.utc) + timedelta(days=7))
            pid = seeded["payment_id"]
            oid = seeded["order_id"]

            # Invalid closure_source rejected
            s.add(
                PaymentRecoveryWindow(
                    payment_id=pid,
                    order_id=oid,
                    closure_source="bogus_source",
                    closed_at=datetime.now(timezone.utc),
                )
            )
            with pytest.raises(IntegrityError):
                s.flush()
            s.rollback()

            # Valid row + duplicate payment_id rejected
            s.add(
                PaymentRecoveryWindow(
                    payment_id=pid,
                    order_id=oid,
                    closure_source="order_expired",
                    closed_at=datetime.now(timezone.utc),
                )
            )
            s.commit()

            s.add(
                PaymentRecoveryWindow(
                    payment_id=pid,
                    order_id=oid,
                    closure_source="order_cancelled",
                    closed_at=datetime.now(timezone.utc),
                )
            )
            with pytest.raises(IntegrityError):
                s.flush()
            s.rollback()

        # Non-empty table refuses downgrade
        with pytest.raises(RuntimeError, match="Cannot downgrade m0b1c2d3e4f5"):
            command.downgrade(alembic_cfg, "l9a0b1c2d3e4")

        with PgSession() as s_del:
            s_del.execute(text("DELETE FROM payment_recovery_windows"))
            s_del.commit()

        command.downgrade(alembic_cfg, "l9a0b1c2d3e4")
        assert "payment_recovery_windows" not in inspect(pg_engine).get_table_names()

        command.upgrade(alembic_cfg, "m0b1c2d3e4f5")
        insp_re = inspect(pg_engine)
        assert "payment_recovery_windows" in insp_re.get_table_names()
        assert {
            u["name"]
            for u in insp_re.get_unique_constraints("payment_recovery_windows")
        } >= {"uq_payment_recovery_windows_payment_id"}


# =====================================================================
# A. EXPIRY TESTS
# =====================================================================


@pytest.mark.parametrize("initial_status", ["pending", "initiated", "authorized"])
def test_expiry_fails_open_payments_and_creates_recovery_window(
    db_session,
    initial_status,
):
    now = datetime.now(timezone.utc)
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=(initial_status,),
        stock=6,
        item_qty=2,
    )

    summary = expire_stale_reservations(db_session, now=now)
    assert summary["expired_orders"] == 1
    assert summary["released_reservations"] == 1

    db_session.expire_all()
    order = db_session.get(Order, seeded["order_id"])
    so = db_session.get(SellerOrder, seeded["sellers"][0]["seller_order_id"])
    inv = db_session.get(Inventory, seeded["sellers"][0]["inventory_id"])
    res = db_session.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
    pay = db_session.get(Payment, seeded["payment_id"])
    win = db_session.execute(
        select(PaymentRecoveryWindow).where(PaymentRecoveryWindow.payment_id == pay.id)
    ).scalar_one()

    assert order.status == "cancelled"
    assert order.payment_status == "unpaid"
    assert so.status == "cancelled"
    assert inv.reserved_quantity == 0
    assert res.status == "expired"
    assert pay.status == "failed"
    assert pay.failure_reason == LOCAL_EXPIRY_FAILURE_REASON
    assert win.closure_source == "order_expired"
    assert win.order_id == order.id

    # Idempotent repeat expiry does nothing
    second = expire_stale_reservations(db_session, now=now + timedelta(minutes=5))
    assert second["expired_orders"] == 0
    assert second["released_reservations"] == 0
    assert db_session.get(Inventory, seeded["sellers"][0]["inventory_id"]).reserved_quantity == 0

    # Cancelled order / failed pending payment cannot create a Razorpay order
    with pytest.raises(ValueError, match="Cannot pay for a cancelled order|Only pending payments"):
        create_marketplace_razorpay_order(
            db_session,
            payment_id=pay.id,
            customer_id=seeded["customer_id"],
        )


def test_expiry_preserves_captured_payment_and_fails_multiple_open_attempts(
    db_session,
):
    now = datetime.now(timezone.utc)
    # 1. Captured order stays untouched even if reservation happened to be unconsumed
    paid_seed = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("captured",),
        order_payment_status="paid",
    )
    # 2. Unpaid order with multiple open attempts all transition to failed
    multi_seed = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("pending", "initiated", "authorized"),
        order_payment_status="unpaid",
    )

    summary = expire_stale_reservations(db_session, now=now)
    assert summary["expired_orders"] == 1
    assert summary["released_reservations"] == 1

    db_session.expire_all()
    assert db_session.get(Payment, paid_seed["payment_id"]).status == "captured"
    assert db_session.get(Order, paid_seed["order_id"]).status == "pending"
    assert (
        db_session.execute(
            select(PaymentRecoveryWindow).where(
                PaymentRecoveryWindow.payment_id == paid_seed["payment_id"]
            )
        ).scalar_one_or_none()
        is None
    )

    for p_info in multi_seed["payments"]:
        pay = db_session.get(Payment, p_info["payment_id"])
        assert pay.status == "failed"
        assert pay.failure_reason == LOCAL_EXPIRY_FAILURE_REASON
        win = db_session.execute(
            select(PaymentRecoveryWindow).where(
                PaymentRecoveryWindow.payment_id == pay.id
            )
        ).scalar_one()
        assert win.closure_source == "order_expired"


def test_cancelled_order_payment_guard_blocks_razorpay_order_creation(
    db_session, monkeypatch
):
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        payment_statuses=("pending",),
    )
    order = db_session.get(Order, seeded["order_id"])
    pay = db_session.get(Payment, seeded["payment_id"])
    order.status = "cancelled"
    db_session.commit()

    called = False

    class _FakeClient:
        class order:
            @staticmethod
            def create(data):
                nonlocal called
                called = True
                return {"id": "ord_should_never_happen", "status": "created", "amount": 100, "currency": "INR"}

    monkeypatch.setattr(payment_service, "get_razorpay_client", lambda: _FakeClient())

    with pytest.raises(ValueError, match="Cannot pay for a cancelled order"):
        _create_razorpay_order_for_locked_payment(db_session, pay)
    assert called is False


# =====================================================================
# B. CUSTOMER CANCELLATION TESTS
# =====================================================================


def test_customer_unpaid_cancellation_fails_open_payments_and_is_idempotent(
    db_session,
):
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        payment_statuses=("pending", "initiated"),
        stock=8,
        item_qty=3,
    )

    cancel_customer_unpaid_order(
        db_session,
        customer_id=seeded["customer_id"],
        order_id=seeded["order_id"],
    )

    db_session.expire_all()
    assert db_session.get(Order, seeded["order_id"]).status == "cancelled"
    inv = db_session.get(Inventory, seeded["sellers"][0]["inventory_id"])
    assert inv.reserved_quantity == 0

    for p_info in seeded["payments"]:
        pay = db_session.get(Payment, p_info["payment_id"])
        assert pay.status == "failed"
        assert pay.failure_reason == LOCAL_CANCELLATION_FAILURE_REASON
        win = db_session.execute(
            select(PaymentRecoveryWindow).where(PaymentRecoveryWindow.payment_id == pay.id)
        ).scalar_one()
        assert win.closure_source == "order_cancelled"

    # Repeated customer cancel rejected cleanly without double-releasing stock
    with pytest.raises(ValueError, match="Only unpaid pending orders"):
        cancel_customer_unpaid_order(
            db_session,
            customer_id=seeded["customer_id"],
            order_id=seeded["order_id"],
        )
    assert db_session.get(Inventory, seeded["sellers"][0]["inventory_id"]).reserved_quantity == 0

    # Paid order cannot be customer-cancelled
    paid_seed = _seed_marketplace_order(
        db_session,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        payment_statuses=("captured",),
        order_payment_status="paid",
    )
    with pytest.raises(ValueError, match="Only unpaid pending orders"):
        cancel_customer_unpaid_order(
            db_session,
            customer_id=paid_seed["customer_id"],
            order_id=paid_seed["order_id"],
        )
    assert db_session.get(Payment, paid_seed["payment_id"]).status == "captured"


# =====================================================================
# C. SELLER CANCELLATION TESTS (PARTIAL VS FULL)
# =====================================================================


def test_partial_seller_cancel_preserves_payment_while_final_seller_cancel_fails_open_payments(
    db_session,
):
    seeded = _seed_marketplace_order(
        db_session,
        num_sellers=2,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        payment_statuses=("initiated",),
        stock=5,
        item_qty=2,
    )
    s0, s1 = seeded["sellers"]

    # 1. Seller 0 cancels while Seller 1 remains pending -> payment must remain initiated!
    update_seller_order_status(
        db_session,
        business_id=s0["business_id"],
        seller_order_id=s0["seller_order_id"],
        new_status="cancelled",
    )

    db_session.expire_all()
    assert db_session.get(Order, seeded["order_id"]).status == "pending"
    assert db_session.get(SellerOrder, s0["seller_order_id"]).status == "cancelled"
    assert db_session.get(SellerOrder, s1["seller_order_id"]).status == "pending"
    assert db_session.get(Inventory, s0["inventory_id"]).reserved_quantity == 0
    assert db_session.get(Inventory, s1["inventory_id"]).reserved_quantity == 2
    assert db_session.get(Payment, seeded["payment_id"]).status == "initiated"
    assert (
        db_session.execute(
            select(PaymentRecoveryWindow).where(
                PaymentRecoveryWindow.payment_id == seeded["payment_id"]
            )
        ).scalar_one_or_none()
        is None
    )

    # 2. Final Seller 1 cancels -> whole unpaid order becomes cancelled and open payment fails!
    update_seller_order_status(
        db_session,
        business_id=s1["business_id"],
        seller_order_id=s1["seller_order_id"],
        new_status="cancelled",
    )

    db_session.expire_all()
    assert db_session.get(Order, seeded["order_id"]).status == "cancelled"
    assert db_session.get(Inventory, s1["inventory_id"]).reserved_quantity == 0
    pay = db_session.get(Payment, seeded["payment_id"])
    assert pay.status == "failed"
    assert pay.failure_reason == LOCAL_CANCELLATION_FAILURE_REASON
    win = db_session.execute(
        select(PaymentRecoveryWindow).where(PaymentRecoveryWindow.payment_id == pay.id)
    ).scalar_one()
    assert win.closure_source == "order_cancelled"


def test_full_seller_cancel_preserves_captured_payment(db_session):
    paid_seed = _seed_marketplace_order(
        db_session,
        num_sellers=2,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        payment_statuses=("captured",),
        order_payment_status="paid",
    )
    for seller in paid_seed["sellers"]:
        update_seller_order_status(
            db_session,
            business_id=seller["business_id"],
            seller_order_id=seller["seller_order_id"],
            new_status="cancelled",
        )
    db_session.expire_all()
    assert db_session.get(Order, paid_seed["order_id"]).status == "cancelled"
    assert db_session.get(Payment, paid_seed["payment_id"]).status == "captured"


# =====================================================================
# D. LATE CAPTURE CONFLICTS (VERIFY, WEBHOOK, SIBLING, DELAYED FAIL)
# =====================================================================


def test_sync_verification_after_expiry_creates_conflict_and_returns_409(
    client, db_session, auth_headers, monkeypatch
):
    now = datetime.now(timezone.utc)
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("initiated",),
    )
    expire_stale_reservations(db_session, now=now)

    gw_pay_id = f"pay_late_ver_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(payment_service, "verify_razorpay_signature", lambda **kw: True)
    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda pid: {
            "id": gw_pay_id,
            "order_id": seeded["provider_order_id"],
            "amount": seeded["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "card",
            "captured": True,
        },
    )

    resp = client.post(
        f"/marketplace/payments/{seeded['payment_id']}/verify",
        headers=auth_headers(seeded["customer_user"]),
        json={
            "razorpay_payment_id": gw_pay_id,
            "razorpay_order_id": seeded["provider_order_id"],
            "razorpay_signature": "valid_sig",
        },
    )
    assert resp.status_code == 409

    db_session.expire_all()
    conflict = db_session.execute(
        select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == seeded["payment_id"]
        )
    ).scalar_one()
    assert conflict.gateway_payment_id == gw_pay_id
    assert conflict.detected_via == "verification"
    assert conflict.status == "open"
    assert db_session.get(Payment, seeded["payment_id"]).provider_payment_id is None
    assert db_session.get(Order, seeded["order_id"]).payment_status == "unpaid"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.payment_id == seeded["payment_id"]
            )
        ).all()
        == []
    )


def test_delayed_webhook_duplicate_and_sibling_after_expiry(
    db_session,
):
    now = datetime.now(timezone.utc)
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("authorized",),
    )
    original_auth_pid = seeded["payments"][0]["provider_payment_id"]
    expire_stale_reservations(db_session, now=now)

    sib_pid = f"pay_sib_late_{uuid.uuid4().hex[:8]}"
    evt1 = f"evt_6b_1_{uuid.uuid4().hex[:8]}"
    evt2 = f"evt_6b_2_{uuid.uuid4().hex[:8]}"
    payload = _webhook_payload(
        event_type="payment.captured",
        gateway_payment_id=sib_pid,
        gateway_order_id=seeded["provider_order_id"],
        amount_paise=seeded["amount_paise"],
    )
    enqueue_razorpay_webhook(db_session, evt1, payload)
    enqueue_razorpay_webhook(db_session, evt2, payload)

    counts = process_pending_webhook_events(db_session, batch_size=10)
    assert counts["failed"] == 2
    assert counts["processed"] == 0

    db_session.expire_all()
    conflicts = (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == seeded["payment_id"]
            )
        )
        .scalars()
        .all()
    )
    assert len(conflicts) == 1
    assert conflicts[0].gateway_payment_id == sib_pid
    assert conflicts[0].detected_via == "webhook"

    pay = db_session.get(Payment, seeded["payment_id"])
    assert pay.status == "failed"
    assert pay.provider_payment_id == original_auth_pid
    assert pay.failure_reason == LOCAL_EXPIRY_FAILURE_REASON

    for eid in (evt1, evt2):
        ev = db_session.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == eid)
        ).scalar_one()
        assert ev.status == "failed"
        assert ev.next_retry_at is None

    # Delayed payment.failed after expiry preserves closure window & failure_reason
    seeded_none_pid = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("initiated",),
    )
    expire_stale_reservations(db_session, now=now)
    pay_none = db_session.get(Payment, seeded_none_pid["payment_id"])
    ord_none = db_session.get(Order, seeded_none_pid["order_id"])
    win_before = db_session.execute(
        select(PaymentRecoveryWindow).where(
            PaymentRecoveryWindow.payment_id == pay_none.id
        )
    ).scalar_one()
    orig_closed_at = win_before.closed_at
    handle_failed_payment(
        db_session,
        order=ord_none,
        payment=pay_none,
        failure_reason="Gateway declined after expiry",
        gateway_payment_id="pay_after_expiry_fail",
    )
    db_session.commit()
    db_session.refresh(pay_none)
    db_session.refresh(win_before)
    assert pay_none.failure_reason == LOCAL_EXPIRY_FAILURE_REASON
    assert pay_none.provider_payment_id == "pay_after_expiry_fail"
    assert win_before.closed_at == orig_closed_at


# =====================================================================
# E. RECONCILIATION RECOVERY WINDOW TESTS
# =====================================================================


def test_reconciliation_bounded_cadence_discovers_late_capture_and_respects_boundaries(
    db_session, monkeypatch
):
    t0 = datetime.now(timezone.utc) - timedelta(hours=10)
    monkeypatch.setattr(settings, "PAYMENT_CLOSURE_RECONCILIATION_WINDOW_HOURS", 6)
    monkeypatch.setattr(
        settings, "PAYMENT_CLOSURE_RECONCILIATION_PROBE_SCHEDULE_MINUTES", [15, 60, 180]
    )
    monkeypatch.setattr(settings, "PAYMENT_CLOSURE_RECONCILIATION_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "PAYMENT_CLOSURE_RECONCILIATION_MIN_COOLDOWN_MINUTES", 30)

    # 1. Expired payment (entered closure recovery window)
    exp_seed = _seed_marketplace_order(
        db_session,
        expires_at=t0 - timedelta(minutes=5),
        payment_statuses=("initiated",),
    )
    expire_stale_reservations(db_session, now=t0)

    # 2. Normal gateway failure (must be probed only ONCE)
    gw_seed = _seed_marketplace_order(
        db_session,
        expires_at=t0 + timedelta(days=7),
        payment_statuses=("failed",),
        provider_payment_id="pay_norm_fail",
    )
    gw_pay = db_session.get(Payment, gw_seed["payment_id"])
    gw_pay.updated_at = t0
    db_session.commit()

    # Probe state tracker
    probe_state = {"exp_status": "created"}

    def _fake_fetch_order_payments(oid: str):
        if oid == exp_seed["provider_order_id"]:
            if probe_state["exp_status"] == "captured":
                return {
                    "items": [
                        {
                            "id": "pay_exp_cap_probe2",
                            "order_id": oid,
                            "amount": exp_seed["amount_paise"],
                            "currency": "INR",
                            "status": "captured",
                            "fee": 500,
                        }
                    ]
                }
            return {
                "items": [
                    {
                        "id": "pay_exp_auth",
                        "order_id": oid,
                        "amount": exp_seed["amount_paise"],
                        "currency": "INR",
                        "status": "authorized",
                    }
                ]
            }
        return {"items": []}

    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_payment",
        lambda pid: {
            "id": pid,
            "order_id": gw_seed["provider_order_id"],
            "amount": gw_seed["amount_paise"],
            "currency": "INR",
            "status": "failed",
        },
    )
    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_order_payments",
        _fake_fetch_order_payments,
    )

    # Before 15m stale delay -> neither selected
    assert (
        get_stale_payment_candidates(db_session, stale_minutes=15, now=t0 + timedelta(minutes=10))
        == []
    )

    # Probe 1 at t0+20m -> both gateway failure and expired closure probed once ("unchanged")
    s1 = run_reconciliation(db_session, payment_stale_minutes=15, now=t0 + timedelta(minutes=20))
    assert s1["payments"]["checked"] == 2
    assert s1["payments"]["unchanged"] == 2

    # At t0+45m (< 60m schedule checkpoint #2) -> skipped cleanly
    s_skip = run_reconciliation(db_session, payment_stale_minutes=15, now=t0 + timedelta(minutes=45))
    assert s_skip["payments"]["checked"] == 0

    # Bank settles capture; at t0+60m (>= 60m checkpoint #2) -> ONLY expired closure probed again, conflict discovered!
    probe_state["exp_status"] = "captured"
    s2 = run_reconciliation(db_session, payment_stale_minutes=15, now=t0 + timedelta(minutes=60))
    assert s2["payments"]["checked"] == 1
    assert s2["payments"]["mismatch"] == 1

    conf = db_session.execute(
        select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == exp_seed["payment_id"]
        )
    ).scalar_one()
    assert conf.gateway_payment_id == "pay_exp_cap_probe2"
    assert conf.detected_via == "reconciliation"

    # Once conflict exists, stops probing permanently
    s3 = run_reconciliation(db_session, payment_stale_minutes=15, now=t0 + timedelta(minutes=120))
    assert s3["payments"]["checked"] == 0


def test_reconciliation_max_attempts_window_close_multiple_captures_and_starvation(
    db_session, monkeypatch
):
    t0 = datetime.now(timezone.utc) - timedelta(hours=10)

    # Candidate A: reaches max_attempts=2 across separate sessions ("worker restart")
    seed_max = _seed_marketplace_order(db_session, expires_at=t0 - timedelta(minutes=5), payment_statuses=("initiated",))
    expire_stale_reservations(db_session, now=t0)

    # Candidate B: multiple_captured at gateway -> logs mismatch without arbitrary selection and stops
    seed_multi_gw = _seed_marketplace_order(db_session, expires_at=t0 - timedelta(minutes=5), payment_statuses=("initiated",))
    expire_stale_reservations(db_session, now=t0)

    # Candidate C: expires past window_hours=2 without hitting max_attempts
    seed_win = _seed_marketplace_order(db_session, expires_at=t0 - timedelta(minutes=5), payment_statuses=("initiated",))
    expire_stale_reservations(db_session, now=t0)

    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_order_payments",
        lambda oid: (
            {
                "items": [
                    {"id": "pay_m1", "order_id": oid, "amount": seed_multi_gw["amount_paise"], "currency": "INR", "status": "captured"},
                    {"id": "pay_m2", "order_id": oid, "amount": seed_multi_gw["amount_paise"], "currency": "INR", "status": "captured"},
                ]
            }
            if oid == seed_multi_gw["provider_order_id"]
            else {"items": []}
        ),
    )

    # Run 1 at t0 + 20m (Probe #1)
    r1 = run_reconciliation(
        db_session,
        payment_stale_minutes=15,
        closure_window_hours=4,
        closure_probe_schedule_minutes=[15, 60, 120],
        closure_max_attempts=2,
        now=t0 + timedelta(minutes=20),
    )
    assert r1["payments"]["checked"] == 3
    assert r1["payments"]["mismatch"] == 1
    assert r1["payments"]["unchanged"] == 2
    assert (
        db_session.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == seed_multi_gw["payment_id"]
            )
        ).all()
        == []
    )

    # Simulate worker restart / fresh check at t0 + 60m -> only seed_max and seed_win probed (seed_multi_gw stopped on mismatch)
    r2 = run_reconciliation(
        db_session,
        payment_stale_minutes=15,
        closure_window_hours=4,
        closure_probe_schedule_minutes=[15, 60, 120],
        closure_max_attempts=2,
        now=t0 + timedelta(minutes=60),
    )
    assert r2["payments"]["checked"] == 2

    # Run 3 at t0 + 120m -> max_attempts=2 exhausted for BOTH remaining!
    r3 = run_reconciliation(
        db_session,
        payment_stale_minutes=15,
        closure_window_hours=4,
        closure_probe_schedule_minutes=[15, 60, 120],
        closure_max_attempts=2,
        now=t0 + timedelta(minutes=120),
    )
    assert r3["payments"]["checked"] == 0

    # Also test window_hours elapsed even if max_attempts=10 still has room
    assert (
        get_stale_payment_candidates(
            db_session,
            stale_minutes=15,
            closure_window_hours=4,
            closure_probe_schedule_minutes=[15, 60, 120],
            closure_max_attempts=10,
            now=t0 + timedelta(hours=5),
        )
        == []
    )

    # Test active candidate priority + fair budget split between gateway failure & closure
    seed_act = _seed_marketplace_order(
        db_session,
        expires_at=t0 + timedelta(days=7),
        payment_statuses=("initiated",),
    )
    pay_act = db_session.get(Payment, seed_act["payment_id"])
    pay_act.updated_at = t0
    seed_gw_fail = _seed_marketplace_order(
        db_session,
        expires_at=t0 + timedelta(days=7),
        payment_statuses=("failed",),
        provider_payment_id="pay_gw_fair",
    )
    db_session.get(Payment, seed_gw_fail["payment_id"]).updated_at = t0
    db_session.commit()

    # batch_size=1 selects ONLY active candidate (never starved)
    top1 = get_stale_payment_candidates(
        db_session,
        stale_minutes=15,
        batch_size=1,
        closure_window_hours=24,
        closure_probe_schedule_minutes=[15, 60, 120, 240],
        closure_max_attempts=10,
        now=t0 + timedelta(hours=2),
    )
    assert [c[0] for c in top1] == [seed_act["payment_id"]]

    # batch_size=3 with failed_batch_limit=2 interleaves 1 gateway + 1 closure candidate fairly
    top3 = get_stale_payment_candidates(
        db_session,
        stale_minutes=15,
        batch_size=3,
        failed_batch_limit=2,
        closure_window_hours=24,
        closure_probe_schedule_minutes=[15, 60, 120, 240],
        closure_max_attempts=10,
        now=t0 + timedelta(hours=2),
    )
    top3_ids = [c[0] for c in top3]
    assert top3_ids[0] == seed_act["payment_id"]
    assert seed_gw_fail["payment_id"] in top3_ids
    assert any(
        pid in top3_ids for pid in (seed_max["payment_id"], seed_win["payment_id"])
    )


# =====================================================================
# F. CONFLICT RESOLUTION (OPTION A REJECTS, OPTION B REFUNDS + OUTBOX)
# =====================================================================


def test_expired_order_conflicts_reject_option_a_and_support_independent_option_b_refunds(
    db_session, monkeypatch
):
    now = datetime.now(timezone.utc)
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=now - timedelta(minutes=5),
        payment_statuses=("initiated", "initiated"),
    )
    expire_stale_reservations(db_session, now=now)

    p1_id = seeded["payments"][0]["payment_id"]
    p2_id = seeded["payments"][1]["payment_id"]
    ord_1 = seeded["payments"][0]["provider_order_id"]
    ord_2 = seeded["payments"][1]["provider_order_id"]
    gw_p1 = f"pay_optb_1_{uuid.uuid4().hex[:8]}"
    gw_p2 = f"pay_optb_2_{uuid.uuid4().hex[:8]}"

    enqueue_razorpay_webhook(
        db_session,
        f"evt_ob_1_{uuid.uuid4().hex[:8]}",
        _webhook_payload(event_type="payment.captured", gateway_payment_id=gw_p1, gateway_order_id=ord_1, amount_paise=seeded["amount_paise"]),
    )
    enqueue_razorpay_webhook(
        db_session,
        f"evt_ob_2_{uuid.uuid4().hex[:8]}",
        _webhook_payload(event_type="payment.captured", gateway_payment_id=gw_p2, gateway_order_id=ord_2, amount_paise=seeded["amount_paise"]),
    )
    process_pending_webhook_events(db_session, batch_size=10)

    conflicts = (
        db_session.execute(
            select(PaymentCaptureConflict)
            .where(PaymentCaptureConflict.order_id == seeded["order_id"])
            .order_by(PaymentCaptureConflict.payment_id.asc())
        )
        .scalars()
        .all()
    )
    assert len(conflicts) == 2
    by_pid = {c.payment_id: c for c in conflicts}
    c1, c2 = by_pid[p1_id], by_pid[p2_id]

    gw_payments = {
        gw_p1: {
            "id": gw_p1,
            "order_id": ord_1,
            "amount": seeded["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "captured": True,
            "amount_refunded": 0,
            "refund_status": None,
        },
        gw_p2: {
            "id": gw_p2,
            "order_id": ord_2,
            "amount": seeded["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "captured": True,
            "amount_refunded": 0,
            "refund_status": None,
        },
    }
    monkeypatch.setattr(payment_service, "fetch_razorpay_payment", lambda pid: gw_payments[pid])
    monkeypatch.setattr(refund_service, "fetch_razorpay_payment", lambda pid: gw_payments[pid])

    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda *, payment_id, amount, refund_number, speed: {
            "id": f"rfnd_{payment_id}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "status": "processed",
            "speed_requested": speed,
            "receipt": refund_number,
        },
    )

    # 1. Option A must reject expired/cancelled order conflict & record admin audit outbox
    with pytest.raises(InvalidRecoveryOrderStateError):
        recover_conflict_via_admin_api(
            db_session,
            conflict_id=c1.id,
            actor_user=seeded["admin"],
            resolution_notes="Attempt recovery on expired order",
        )
    rej_outbox = db_session.execute(
        select(AdminAuditOutbox).where(
            AdminAuditOutbox.conflict_id == c1.id,
            AdminAuditOutbox.outcome == "recovery_rejected",
        )
    ).scalar_one()
    assert rej_outbox.resulting_status == "open"

    # 2. Option B independently refunds BOTH c1 and c2 against their exact gateway_payment_id
    r1 = refund_conflict_via_admin_api(
        db_session,
        conflict_id=c1.id,
        actor_user=seeded["admin"],
        amount=seeded["amount"],
        resolution_notes="Refund late capture 1",
    )
    r2 = refund_conflict_via_admin_api(
        db_session,
        conflict_id=c2.id,
        actor_user=seeded["admin"],
        amount=seeded["amount"],
        resolution_notes="Refund late capture 2",
    )
    assert r1.provider_payment_id == gw_p1
    assert r2.provider_payment_id == gw_p2

    db_session.expire_all()
    assert db_session.get(PaymentCaptureConflict, c1.id).status == "refunded"
    assert db_session.get(PaymentCaptureConflict, c2.id).status == "refunded"
    assert db_session.get(Order, seeded["order_id"]).payment_status == "unpaid"
    assert db_session.get(Payment, p1_id).status == "failed"
    assert db_session.get(Payment, p2_id).status == "failed"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.payment_id.in_([p1_id, p2_id])
            )
        ).all()
        == []
    )


# =====================================================================
# G. POSTGRESQL CONCURRENCY TESTS (12 ISOLATED PG SCENARIOS)
# =====================================================================


def test_pg_1_expiry_racing_with_sync_verification(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=5,
            item_qty=2,
        )
    finally:
        s.close()

    gw_pid = f"pay_pg1_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(payment_service, "verify_razorpay_signature", lambda **kw: True)
    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda pid: {
            "id": gw_pid,
            "order_id": seeded["provider_order_id"],
            "amount": seeded["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        },
    )

    barrier = threading.Barrier(2)

    def _run_expiry():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    def _run_verify():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            p = verify_marketplace_payment(
                db,
                payment_id=seeded["payment_id"],
                razorpay_payment_id=gw_pid,
                razorpay_order_id=seeded["provider_order_id"],
                razorpay_signature="sig",
                customer_id=seeded["customer_id"],
            )
            return ("captured", p.status)
        except PaymentCaptureConflictError:
            return ("conflict", None)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_exp = pool.submit(_run_expiry)
        f_ver = pool.submit(_run_verify)
        exp_res = f_exp.result(timeout=15)
        ver_res = f_ver.result(timeout=15)

    check_db = SessionLocal()
    try:
        order = check_db.get(Order, seeded["order_id"])
        pay = check_db.get(Payment, seeded["payment_id"])
        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        conflicts = (
            check_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == pay.id
                )
            )
            .scalars()
            .all()
        )
        assert inv.reserved_quantity >= 0
        if ver_res[0] == "captured":
            assert order.payment_status == "paid"
            assert pay.status == "captured"
            assert inv.reserved_quantity == 2
            assert conflicts == []
        else:
            assert ver_res[0] == "conflict"
            assert exp_res["expired_orders"] >= 1
            assert order.status == "cancelled"
            assert order.payment_status == "unpaid"
            assert pay.status == "failed"
            assert inv.reserved_quantity == 0
            assert len(conflicts) == 1
            assert conflicts[0].detected_via == "verification"
    finally:
        check_db.close()


def test_pg_2_expiry_racing_with_payment_captured_webhook(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=5,
            item_qty=2,
        )
        gw_pid = f"pay_pg2_{uuid.uuid4().hex[:8]}"
        evt_id = f"evt_pg2_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            s,
            evt_id,
            _webhook_payload(
                event_type="payment.captured",
                gateway_payment_id=gw_pid,
                gateway_order_id=seeded["provider_order_id"],
                amount_paise=seeded["amount_paise"],
            ),
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _run_expiry():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    def _run_webhook():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return process_pending_webhook_events(db, batch_size=1)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_exp = pool.submit(_run_expiry)
        f_wh = pool.submit(_run_webhook)
        f_exp.result(timeout=15)
        wh_res = f_wh.result(timeout=15)

    check_db = SessionLocal()
    try:
        order = check_db.get(Order, seeded["order_id"])
        pay = check_db.get(Payment, seeded["payment_id"])
        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        assert inv.reserved_quantity >= 0
        if wh_res["processed"] == 1:
            assert order.payment_status == "paid"
            assert pay.status == "captured"
            assert inv.reserved_quantity == 2
        else:
            assert order.status == "cancelled"
            assert pay.status == "failed"
            assert inv.reserved_quantity == 0
            confs = check_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == pay.id
                )
            ).scalars().all()
            assert len(confs) == 1
            assert confs[0].detected_via == "webhook"
    finally:
        check_db.close()


def test_pg_3_expiry_racing_with_payment_failed_webhook(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=5,
            item_qty=2,
        )
        evt_id = f"evt_pg3_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            s,
            evt_id,
            _webhook_payload(
                event_type="payment.failed",
                gateway_payment_id=f"pay_pg3_{uuid.uuid4().hex[:8]}",
                gateway_order_id=seeded["provider_order_id"],
                amount_paise=seeded["amount_paise"],
                error_description="Insufficient funds",
            ),
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _run_expiry():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    def _run_webhook():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return process_pending_webhook_events(db, batch_size=1)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_exp = pool.submit(_run_expiry)
        f_wh = pool.submit(_run_webhook)
        f_exp.result(timeout=15)
        f_wh.result(timeout=15)

    check_db = SessionLocal()
    try:
        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        res = check_db.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
        pay = check_db.get(Payment, seeded["payment_id"])
        assert pay.status == "failed"
        assert inv.reserved_quantity == 0
        assert res.status in {"expired", "released"}
    finally:
        check_db.close()


def test_pg_4_two_concurrent_expiry_workers_release_once(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=6,
            item_qty=3,
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _worker(_):
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_worker, range(2)))

    assert sum(r["released_reservations"] for r in results) >= 1
    check_db = SessionLocal()
    try:
        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        res = check_db.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
        pay = check_db.get(Payment, seeded["payment_id"])
        assert inv.reserved_quantity == 0
        assert res.status == "expired"
        assert pay.status == "failed"
        assert (
            check_db.execute(
                select(PaymentRecoveryWindow).where(
                    PaymentRecoveryWindow.payment_id == pay.id
                )
            ).scalar_one().closure_source
            == "order_expired"
        )
    finally:
        check_db.close()


def test_pg_5_expiry_racing_with_customer_cancellation(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=7,
            item_qty=4,
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _run_expiry():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    def _run_cancel():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return cancel_customer_unpaid_order(
                db,
                customer_id=seeded["customer_id"],
                order_id=seeded["order_id"],
            )
        except ValueError as exc:
            return {"rejected": str(exc)}
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_expiry)
        f2 = pool.submit(_run_cancel)
        f1.result(timeout=15)
        f2.result(timeout=15)

    check_db = SessionLocal()
    try:
        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        res = check_db.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
        pay = check_db.get(Payment, seeded["payment_id"])
        order = check_db.get(Order, seeded["order_id"])
        assert inv.reserved_quantity == 0
        assert res.status in {"expired", "released"}
        assert order.status == "cancelled"
        assert pay.status == "failed"
    finally:
        check_db.close()


def test_pg_6_expiry_racing_with_full_seller_cancellation(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            num_sellers=2,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=6,
            item_qty=2,
        )
        # Cancel seller 0 first cleanly so seller 1 is the final active seller
        s0, s1 = seeded["sellers"]
        update_seller_order_status(
            s,
            business_id=s0["business_id"],
            seller_order_id=s0["seller_order_id"],
            new_status="cancelled",
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _run_expiry():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return expire_stale_reservations(db, now=now)
        finally:
            db.close()

    def _run_final_seller_cancel():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return update_seller_order_status(
                db,
                business_id=s1["business_id"],
                seller_order_id=s1["seller_order_id"],
                new_status="cancelled",
            )
        except ValueError as exc:
            return {"rejected": str(exc)}
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_expiry)
        f2 = pool.submit(_run_final_seller_cancel)
        f1.result(timeout=15)
        f2.result(timeout=15)

    check_db = SessionLocal()
    try:
        assert check_db.get(Order, seeded["order_id"]).status == "cancelled"
        assert check_db.get(Payment, seeded["payment_id"]).status == "failed"
        assert check_db.get(Inventory, s0["inventory_id"]).reserved_quantity == 0
        assert check_db.get(Inventory, s1["inventory_id"]).reserved_quantity == 0
    finally:
        check_db.close()


def test_pg_7_two_payment_attempts_captured_after_expiry_concurrently(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated", "initiated"),
        )
        expire_stale_reservations(s, now=now)

        gw1 = f"pay_pg7_a_{uuid.uuid4().hex[:8]}"
        gw2 = f"pay_pg7_b_{uuid.uuid4().hex[:8]}"
        e1 = f"evt_pg7_a_{uuid.uuid4().hex[:8]}"
        e2 = f"evt_pg7_b_{uuid.uuid4().hex[:8]}"
        enqueue_razorpay_webhook(
            s,
            e1,
            _webhook_payload(
                event_type="payment.captured",
                gateway_payment_id=gw1,
                gateway_order_id=seeded["payments"][0]["provider_order_id"],
                amount_paise=seeded["amount_paise"],
            ),
        )
        enqueue_razorpay_webhook(
            s,
            e2,
            _webhook_payload(
                event_type="payment.captured",
                gateway_payment_id=gw2,
                gateway_order_id=seeded["payments"][1]["provider_order_id"],
                amount_paise=seeded["amount_paise"],
            ),
        )
    finally:
        s.close()

    barrier = threading.Barrier(2)

    def _wh(_):
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return process_pending_webhook_events(db, batch_size=1)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_wh, range(2)))

    check_db = SessionLocal()
    try:
        confs = (
            check_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.order_id == seeded["order_id"]
                )
            )
            .scalars()
            .all()
        )
        assert len(confs) == 2
        assert {(c.payment_id, c.gateway_payment_id) for c in confs} == {
            (seeded["payments"][0]["payment_id"], gw1),
            (seeded["payments"][1]["payment_id"], gw2),
        }
        assert (
            check_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id.in_(
                        [seeded["payments"][0]["payment_id"], seeded["payments"][1]["payment_id"]]
                    )
                )
            ).all()
            == []
        )
    finally:
        check_db.close()


def test_pg_8_9_duplicate_and_concurrent_conflict_persistence_plus_10_11_inventory_safety(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated",),
            stock=5,
            item_qty=3,
        )
        expire_stale_reservations(s, now=now)

        gw_pid = f"pay_pg89_{uuid.uuid4().hex[:8]}"
        e1 = f"evt_pg8_{uuid.uuid4().hex[:8]}"
        e2 = f"evt_pg9_{uuid.uuid4().hex[:8]}"
        pl = _webhook_payload(
            event_type="payment.captured",
            gateway_payment_id=gw_pid,
            gateway_order_id=seeded["provider_order_id"],
            amount_paise=seeded["amount_paise"],
        )
        enqueue_razorpay_webhook(s, e1, pl)
        enqueue_razorpay_webhook(s, e2, pl)
    finally:
        s.close()

    monkeypatch.setattr(payment_service, "verify_razorpay_signature", lambda **kw: True)
    monkeypatch.setattr(
        payment_service,
        "fetch_razorpay_payment",
        lambda pid: {
            "id": gw_pid,
            "order_id": seeded["provider_order_id"],
            "amount": seeded["amount_paise"],
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        },
    )

    barrier = threading.Barrier(3)

    def _wh(_):
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            return process_pending_webhook_events(db, batch_size=1)
        finally:
            db.close()

    def _ver():
        db = SessionLocal()
        try:
            barrier.wait(timeout=5)
            verify_marketplace_payment(
                db,
                payment_id=seeded["payment_id"],
                razorpay_payment_id=gw_pid,
                razorpay_order_id=seeded["provider_order_id"],
                razorpay_signature="sig",
                customer_id=seeded["customer_id"],
            )
            return "unexpected"
        except PaymentCaptureConflictError:
            return "conflict"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_wh, 0)
        f2 = pool.submit(_wh, 1)
        f3 = pool.submit(_ver)
        f1.result(timeout=15)
        f2.result(timeout=15)
        assert f3.result(timeout=15) == "conflict"

    check_db = SessionLocal()
    try:
        confs = (
            check_db.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.payment_id == seeded["payment_id"]
                )
            )
            .scalars()
            .all()
        )
        assert len(confs) == 1
        assert confs[0].gateway_payment_id == gw_pid

        inv = check_db.get(Inventory, seeded["sellers"][0]["inventory_id"])
        res = check_db.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
        assert inv.reserved_quantity == 0
        assert inv.quantity_on_hand == 5
        assert res.status == "expired"
    finally:
        check_db.close()


def test_pg_12_active_competing_payment_preserved_before_expiry_then_failed_on_expiry(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=now - timedelta(minutes=5),
            payment_statuses=("initiated", "initiated"),
            stock=6,
            item_qty=2,
        )
        order = s.get(Order, seeded["order_id"])
        p_fail = s.get(Payment, seeded["payments"][0]["payment_id"])
        p_active_id = seeded["payments"][1]["payment_id"]

        # Failing Attempt A while Attempt B is active MUST preserve reservation!
        handle_failed_payment(
            s,
            order=order,
            payment=p_fail,
            failure_reason="Card declined",
            gateway_payment_id="pay_comp_fail_a",
        )
        s.commit()

        s.expire_all()
        inv = s.get(Inventory, seeded["sellers"][0]["inventory_id"])
        res = s.get(InventoryReservation, seeded["sellers"][0]["reservation_id"])
        assert inv.reserved_quantity == 2
        assert res.status == "reserved"
        assert (
            s.execute(
                select(PaymentRecoveryWindow).where(
                    PaymentRecoveryWindow.payment_id == p_fail.id
                )
            ).scalar_one_or_none()
            is None
        )

        # Now expiry fires -> cancels order, expires reservation once, and fails Attempt B with window!
        expire_stale_reservations(s, now=now)
        s.expire_all()
        assert s.get(Order, seeded["order_id"]).status == "cancelled"
        assert s.get(Inventory, seeded["sellers"][0]["inventory_id"]).reserved_quantity == 0
        assert (
            s.get(InventoryReservation, seeded["sellers"][0]["reservation_id"]).status
            == "expired"
        )
        assert s.get(Payment, p_active_id).status == "failed"
        assert (
            s.execute(
                select(PaymentRecoveryWindow).where(
                    PaymentRecoveryWindow.payment_id == p_active_id
                )
            ).scalar_one().closure_source
            == "order_expired"
        )
    finally:
        s.close()


def test_pg_reconciliation_worker_restart_preserves_cadence_and_discovers_two_attempts_independently(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionLocal = pg_isolated_session_factory
    t0 = datetime.now(timezone.utc) - timedelta(hours=8)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=t0 - timedelta(minutes=5),
            payment_statuses=("initiated", "initiated"),
            stock=6,
            item_qty=2,
        )
        expire_stale_reservations(s, now=t0)
        p1_id = seeded["payments"][0]["payment_id"]
        p2_id = seeded["payments"][1]["payment_id"]
        ord_1 = seeded["payments"][0]["provider_order_id"]
        ord_2 = seeded["payments"][1]["provider_order_id"]
    finally:
        s.close()

    gw_state = {"captured": False}
    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_order_payments",
        lambda oid: (
            {
                "items": [
                    {
                        "id": f"pay_rc_{'1' if oid == ord_1 else '2'}",
                        "order_id": oid,
                        "amount": seeded["amount_paise"],
                        "currency": "INR",
                        "status": "captured",
                        "fee": 500,
                    }
                ]
            }
            if gw_state["captured"]
            else {"items": []}
        ),
    )

    # Worker session 1: probes both at t0 + 20m -> unchanged (1 attempt each persisted in DB)
    w1 = SessionLocal()
    try:
        r1 = run_reconciliation(
            w1,
            payment_stale_minutes=15,
            closure_window_hours=48,
            closure_max_attempts=8,
            now=t0 + timedelta(minutes=20),
        )
        assert r1["payments"]["unchanged"] >= 2
    finally:
        w1.close()

    # Worker restart -> fresh session 2 before 60m schedule mark (t0 + 45m) -> skipped
    w2 = SessionLocal()
    try:
        c_early = get_stale_payment_candidates(
            w2,
            stale_minutes=15,
            closure_window_hours=48,
            closure_max_attempts=8,
            now=t0 + timedelta(minutes=45),
        )
        assert p1_id not in {c[0] for c in c_early}
        assert p2_id not in {c[0] for c in c_early}
    finally:
        w2.close()

    # Worker restart -> fresh session 3 at t0 + 60m with captures settled -> discovers BOTH independently
    gw_state["captured"] = True
    w3 = SessionLocal()
    try:
        run_reconciliation(
            w3,
            payment_stale_minutes=15,
            closure_window_hours=48,
            closure_max_attempts=8,
            now=t0 + timedelta(minutes=60),
        )
        confs = (
            w3.execute(
                select(PaymentCaptureConflict).where(
                    PaymentCaptureConflict.order_id == seeded["order_id"]
                )
            )
            .scalars()
            .all()
        )
        assert {(c.payment_id, c.gateway_payment_id) for c in confs} == {
            (p1_id, "pay_rc_1"),
            (p2_id, "pay_rc_2"),
        }
    finally:
        w3.close()


def test_http_customer_cancel_endpoint_fails_open_payments_and_returns_cancelled_order(
    client, db_session, auth_headers
):
    seeded = _seed_marketplace_order(
        db_session,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        payment_statuses=("initiated",),
    )
    resp = client.post(
        f"/marketplace/orders/{seeded['order_id']}/cancel",
        headers=auth_headers(seeded["customer_user"]),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    db_session.expire_all()
    assert db_session.get(Payment, seeded["payment_id"]).status == "failed"


# =====================================================================
# H. 48-HOUR DISTRIBUTED SCHEDULE & CONCURRENT WORKER PG TESTS
# =====================================================================


def test_pg_recovery_window_all_8_attempts_span_48h_and_survive_restarts_and_failed_webhooks(
    monkeypatch,
):
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as (_, SessionLocal):
        t0 = datetime.now(timezone.utc) - timedelta(days=3)
        s = SessionLocal()
        try:
            seeded = _seed_marketplace_order(
                s,
                expires_at=t0 - timedelta(minutes=5),
                payment_statuses=("initiated",),
            )
            expire_stale_reservations(s, now=t0)
            pid = seeded["payment_id"]
            oid = seeded["order_id"]
            poid = seeded["provider_order_id"]
        finally:
            s.close()

        monkeypatch.setattr(
            payment_reconciliation_service,
            "fetch_razorpay_order_payments",
            lambda gw_oid: {"items": []},
        )

        # Polling every 30 minutes across first 4 hours consumes ONLY 3 attempts (15m, 1h, 3h),
        # never exhausting the 8-attempt budget inside 4 hours.
        for mins in (10, 15, 30, 60, 90, 120, 150, 180, 210, 240):
            ws = SessionLocal()
            try:
                run_reconciliation(ws, now=t0 + timedelta(minutes=mins))
            finally:
                ws.close()

        mid_db = SessionLocal()
        try:
            early_logs = (
                mid_db.execute(
                    select(ReconciliationLog)
                    .where(
                        ReconciliationLog.entity_type == "payment",
                        ReconciliationLog.entity_id == pid,
                    )
                    .order_by(ReconciliationLog.created_at.asc())
                )
                .scalars()
                .all()
            )
            assert len(early_logs) == 3
            assert [l.created_at for l in early_logs] == [
                t0 + timedelta(minutes=15),
                t0 + timedelta(minutes=60),
                t0 + timedelta(minutes=180),
            ]

            # Delayed payment.failed webhook mid-window must NOT reset closed_at or attempt count
            pay = mid_db.get(Payment, pid)
            ord_obj = mid_db.get(Order, oid)
            handle_failed_payment(
                mid_db,
                order=ord_obj,
                payment=pay,
                failure_reason="Gateway declined late",
                gateway_payment_id="pay_mid_fail_1",
            )
            mid_db.commit()
        finally:
            mid_db.close()

        # Continue through remaining 5 checkpoints across 48h (6h, 12h, 24h, 36h, 47h).
        # Mock direct fetch (since provider_payment_id is now populated) as failed so order payments check returns [].
        monkeypatch.setattr(
            payment_reconciliation_service,
            "fetch_razorpay_payment",
            lambda gw_pid: {
                "id": gw_pid,
                "order_id": poid,
                "amount": seeded["amount_paise"],
                "currency": "INR",
                "status": "failed",
            },
        )
        expected_remaining = [360, 720, 1440, 2160, 2820]
        for checkpoint_min in expected_remaining:
            # Verify 1 minute BEFORE checkpoint is still not due
            c_before_db = SessionLocal()
            try:
                assert (
                    get_stale_payment_candidates(
                        c_before_db, now=t0 + timedelta(minutes=checkpoint_min - 1)
                    )
                    == []
                )
            finally:
                c_before_db.close()

            # Verify exact checkpoint executes probe across fresh worker session ("restart")
            ws = SessionLocal()
            try:
                res = run_reconciliation(
                    ws, now=t0 + timedelta(minutes=checkpoint_min)
                )
                assert res["payments"]["checked"] == 1
            finally:
                ws.close()

        # Verify all 8 attempts completed spanning 15m -> 47h and no 9th probe happens at 47h30m or 49h
        final_db = SessionLocal()
        try:
            all_logs = (
                final_db.execute(
                    select(ReconciliationLog)
                    .where(
                        ReconciliationLog.entity_type == "payment",
                        ReconciliationLog.entity_id == pid,
                    )
                    .order_by(ReconciliationLog.created_at.asc())
                )
                .scalars()
                .all()
            )
            assert len(all_logs) == 8
            assert [l.created_at for l in all_logs] == [
                t0 + timedelta(minutes=m)
                for m in (15, 60, 180, 360, 720, 1440, 2160, 2820)
            ]
            assert (
                get_stale_payment_candidates(
                    final_db, now=t0 + timedelta(minutes=2850)
                )
                == []
            )
            assert (
                get_stale_payment_candidates(
                    final_db, now=t0 + timedelta(hours=49)
                )
                == []
            )
        finally:
            final_db.close()


@pytest.mark.parametrize("capture_hour", [12, 24, 36])
def test_pg_late_capture_discovered_at_12h_24h_or_36h_creates_durable_conflict(
    pg_isolated_session_factory, monkeypatch, capture_hour
):
    _, SessionLocal = pg_isolated_session_factory
    t0 = datetime.now(timezone.utc) - timedelta(days=3)
    s = SessionLocal()
    try:
        seeded = _seed_marketplace_order(
            s,
            expires_at=t0 - timedelta(minutes=5),
            payment_statuses=("initiated",),
        )
        expire_stale_reservations(s, now=t0)
        pid = seeded["payment_id"]
        poid = seeded["provider_order_id"]
    finally:
        s.close()

    gw_captured_flag = {"captured": False}
    gw_cap_id = f"pay_late_{capture_hour}h_{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(
        payment_reconciliation_service,
        "fetch_razorpay_order_payments",
        lambda gw_oid: (
            {
                "items": [
                    {
                        "id": gw_cap_id,
                        "order_id": gw_oid,
                        "amount": seeded["amount_paise"],
                        "currency": "INR",
                        "status": "captured",
                        "fee": 800,
                    }
                ]
            }
            if gw_captured_flag["captured"] and gw_oid == poid
            else {"items": []}
        ),
    )

    # Probe prior checkpoints as unchanged up to right before capture_hour
    checkpoint_minutes = [m for m in (15, 60, 180, 360, 720, 1440, 2160, 2820) if m < capture_hour * 60]
    for cp in checkpoint_minutes:
        ws = SessionLocal()
        try:
            run_reconciliation(ws, now=t0 + timedelta(minutes=cp))
        finally:
            ws.close()

    # Now bank settles capture; probe at capture_hour discovers it
    gw_captured_flag["captured"] = True
    ws_cap = SessionLocal()
    try:
        run_reconciliation(ws_cap, now=t0 + timedelta(hours=capture_hour))
        c = ws_cap.execute(
            select(PaymentCaptureConflict).where(
                PaymentCaptureConflict.payment_id == pid
            )
        ).scalar_one()
        assert c.gateway_payment_id == gw_cap_id
        assert c.detected_via == "reconciliation"
        assert c.status == "open"
        # Future checkpoints no longer select this payment
        assert (
            get_stale_payment_candidates(
                ws_cap, now=t0 + timedelta(hours=47)
            )
            == []
            or pid
            not in {
                x[0]
                for x in get_stale_payment_candidates(
                    ws_cap, now=t0 + timedelta(hours=47)
                )
            }
        )
    finally:
        ws_cap.close()


def test_pg_transient_failures_count_toward_budget_expired_window_closes_and_active_unstarved(
    monkeypatch,
):
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as (_, SessionLocal):
        t0 = datetime.now(timezone.utc) - timedelta(days=3)
        s = SessionLocal()
        try:
            # 1. Payment with mix of transient errors and unchanged hits max_attempts=8 cap
            s_fail = _seed_marketplace_order(
                s, expires_at=t0 - timedelta(minutes=5), payment_statuses=("initiated",)
            )
            # 2. Payment whose window reaches >48h after only 1 probe
            s_win = _seed_marketplace_order(
                s, expires_at=t0 - timedelta(minutes=5), payment_statuses=("initiated",)
            )
            expire_stale_reservations(s, now=t0)

            # 3. Active initiated payment must retain batch_size priority
            s_act = _seed_marketplace_order(
                s, expires_at=t0 + timedelta(days=7), payment_statuses=("initiated",)
            )
            pay_act = s.get(Payment, s_act["payment_id"])
            pay_act.updated_at = t0
            s.commit()
        finally:
            s.close()

        # Simulate transient gateway failures on odd checkpoints for s_fail, normal empty for s_win
        fail_flag = {"raise": True}

        def _transient_or_empty(gw_oid: str):
            if fail_flag["raise"] and gw_oid == s_fail["provider_order_id"]:
                raise TimeoutError("Razorpay read timed out")
            return {"items": []}

        monkeypatch.setattr(
            payment_reconciliation_service,
            "fetch_razorpay_order_payments",
            _transient_or_empty,
        )

        # With batch_size=1 at t0+15m, ONLY active s_act is selected (not starved)
        check_s = SessionLocal()
        try:
            c1 = get_stale_payment_candidates(
                check_s, batch_size=1, now=t0 + timedelta(minutes=15)
            )
            assert [c[0] for c in c1] == [s_act["payment_id"]]
        finally:
            check_s.close()

        # Move active out of queue by marking paid/captured so it stops consuming slot
        upd_s = SessionLocal()
        try:
            upd_s.get(Payment, s_act["payment_id"]).status = "captured"
            upd_s.commit()
        finally:
            upd_s.close()

        # Run s_fail through 4 transient failures + 4 unchanged across all 8 schedule marks;
        # after probe 1, pause s_win window verification by testing 49h expiry on s_win later
        for idx, cp in enumerate((15, 60, 180, 360, 720, 1440, 2160, 2820)):
            fail_flag["raise"] = idx % 2 == 0
            ws = SessionLocal()
            try:
                run_reconciliation(ws, now=t0 + timedelta(minutes=cp))
            finally:
                ws.close()

        ver_db = SessionLocal()
        try:
            fail_logs = (
                ver_db.execute(
                    select(ReconciliationLog).where(
                        ReconciliationLog.entity_type == "payment",
                        ReconciliationLog.entity_id == s_fail["payment_id"],
                    )
                )
                .scalars()
                .all()
            )
            assert len(fail_logs) == 8
            assert sum(1 for l in fail_logs if l.outcome == "failed") == 4
            assert sum(1 for l in fail_logs if l.outcome == "unchanged") == 4

            # Beyond 48h window (even for an unexhausted schedule or completed budget) -> empty
            assert (
                get_stale_payment_candidates(
                    ver_db, now=t0 + timedelta(hours=48, minutes=1)
                )
                == []
            )

            # Seed an unprobed expired payment at T0 = now - 49h -> never queried after 48h window!
            old_t0 = t0 - timedelta(hours=50)
            s_old = _seed_marketplace_order(
                ver_db, expires_at=old_t0 - timedelta(minutes=5), payment_statuses=("initiated",)
            )
            expire_stale_reservations(ver_db, now=old_t0)
            assert (
                get_stale_payment_candidates(
                    ver_db, now=old_t0 + timedelta(hours=49)
                )
                == []
            )
        finally:
            ver_db.close()


def test_pg_concurrent_reconciliation_workers_cannot_schedule_duplicate_probes(
    monkeypatch,
):
    from tests.pg_isolation import ephemeral_pg_session_factory
    from app.services.reconciliation_worker import run_reconciliation_cycle

    with ephemeral_pg_session_factory() as (_, SessionLocal):
        t0 = datetime.now(timezone.utc) - timedelta(hours=2)
        s = SessionLocal()
        try:
            seeded = _seed_marketplace_order(
                s,
                expires_at=t0 - timedelta(minutes=5),
                payment_statuses=("initiated",),
            )
            expire_stale_reservations(s, now=t0)
            pid = seeded["payment_id"]
        finally:
            s.close()

        monkeypatch.setattr(
            payment_reconciliation_service,
            "fetch_razorpay_order_payments",
            lambda gw_oid: {"items": []},
        )

        # 1. Two direct run_reconciliation calls racing simultaneously at t0+15m checkpoint:
        #    Phase 3 FOR UPDATE closure-schedule guard ensures strictly 1 probe log is created!
        barrier = threading.Barrier(2)

        def _direct_runner():
            db = SessionLocal()
            try:
                barrier.wait(timeout=5)
                return run_reconciliation(db, now=t0 + timedelta(minutes=15))
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_direct_runner)
            f2 = pool.submit(_direct_runner)
            f1.result(timeout=15)
            f2.result(timeout=15)

        chk1 = SessionLocal()
        try:
            logs_15m = (
                chk1.execute(
                    select(ReconciliationLog).where(
                        ReconciliationLog.entity_type == "payment",
                        ReconciliationLog.entity_id == pid,
                    )
                )
                .scalars()
                .all()
            )
            assert len(logs_15m) == 1
        finally:
            chk1.close()

        # 2. Two worker cycles holding advisory lock racing at t0+60m checkpoint:
        #    Wait until one completes? Better: run two concurrent worker cycles with a controlled pause inside
        #    run_reconciliation so BOTH overlap on the advisory lock!
        orig_run_recon = __import__(
            "app.services.reconciliation_worker", fromlist=["run_reconciliation"]
        ).run_reconciliation
        entered = threading.Event()
        release = threading.Event()

        def _slow_cycle_run(db, **kwargs):
            entered.set()
            release.wait(timeout=5)
            return orig_run_recon(db, now=t0 + timedelta(minutes=60), **kwargs)

        monkeypatch.setattr(
            "app.services.reconciliation_worker.run_reconciliation",
            _slow_cycle_run,
        )

        def _cycle_first():
            return run_reconciliation_cycle(session_factory=SessionLocal)

        def _cycle_second():
            entered.wait(timeout=5)
            try:
                return run_reconciliation_cycle(session_factory=SessionLocal)
            finally:
                release.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fc1 = pool.submit(_cycle_first)
            fc2 = pool.submit(_cycle_second)
            rc1 = fc1.result(timeout=15)
            rc2 = fc2.result(timeout=15)

        results = [rc1, rc2]
        assert sum(1 for r in results if r.get("skipped") is True and r.get("reason") == "lock_not_acquired") == 1
        assert sum(1 for r in results if not r.get("skipped")) == 1

        chk2 = SessionLocal()
        try:
            logs_total = (
                chk2.execute(
                    select(ReconciliationLog)
                    .where(
                        ReconciliationLog.entity_type == "payment",
                        ReconciliationLog.entity_id == pid,
                    )
                    .order_by(ReconciliationLog.created_at.asc())
                )
                .scalars()
                .all()
            )
            assert len(logs_total) == 2
        finally:
            chk2.close()
