from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
import threading
import uuid

from fastapi.testclient import TestClient
import pytest
import razorpay.errors
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.core.error_handling import ExternalServiceError
from app.core.security import hash_password
from app.core.jwt import create_access_token
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import (
    payment_gateway,
    refund_reconciliation_service,
    refund_service,
)
from app.services.ledger_service import (
    get_seller_balance,
    post_seller_order_capture_entries,
)
from app.services.marketplace_order_service import update_seller_order_status
from app.services.payment_webhook_service import process_refund_webhook
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.refund_service import (
    finalize_processed_refund,
    handle_failed_refund,
    initiate_marketplace_return_refund,
    initiate_marketplace_seller_order_refund,
    sync_marketplace_refund,
)


def _shipping_address() -> dict:
    return {
        "address_line_1": "42 Residency Road",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560025",
        "country_code": "IN",
    }


def _seed_rich_marketplace_order(
    db: Session,
    *,
    seller_specs: list[dict],
    payment_status: str = "paid",
    local_payment_status: str = "captured",
    provider_payment_id: str | None = "DEFAULT",
) -> dict:
    admin_user = User(
        first_name="Platform",
        last_name="Admin",
        email=f"admin_{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("AdminPass1!"),
        is_active=True,
        is_verified=True,
    )
    buyer_user = User(
        first_name="Buyer",
        last_name="Test",
        email=f"buyer_{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("BuyerPass1!"),
        is_active=True,
        is_verified=True,
    )
    db.add_all([admin_user, buyer_user])
    db.flush()
    db.add_all(
        [
            UserRole(user_id=admin_user.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=buyer_user.id, role="CUSTOMER"),
        ]
    )

    customer = Customer(
        business_id=None,
        user_id=buyer_user.id,
        first_name="Buyer",
        last_name="Test",
        email=buyer_user.email,
        phone="9876543210",
        status="active",
    )
    db.add(customer)
    db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        session_id=uuid.uuid4(),
        status="checked_out",
        currency="INR",
        expires_at=datetime.now(timezone.utc),
    )
    db.add(cart)
    db.flush()

    total_subtotal = sum(
        (s.get("subtotal", Decimal("0.00")) for s in seller_specs),
        Decimal("0.00"),
    )
    total_discount = sum(
        (s.get("discount_amount", Decimal("0.00")) for s in seller_specs),
        Decimal("0.00"),
    )
    total_shipping = sum(
        (s.get("shipping_fee", Decimal("0.00")) for s in seller_specs),
        Decimal("0.00"),
    )
    grand_total = total_subtotal - total_discount + total_shipping

    order = Order(
        order_number=f"ORD-4D3D-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id,
        customer_name="Buyer Test",
        customer_email=buyer_user.email,
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=total_subtotal,
        shipping_fee=total_shipping,
        discount_amount=total_discount,
        total_amount=grand_total,
        status="confirmed" if payment_status == "paid" else "pending",
        payment_status=payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    resolved_pid = (
        f"pay_rzp_{uuid.uuid4().hex[:10]}"
        if provider_payment_id == "DEFAULT"
        else provider_payment_id
    )
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-4D3D-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_4d3d_{uuid.uuid4().hex[:8]}",
        provider_payment_id=resolved_pid,
        amount=grand_total,
        currency="INR",
        status=local_payment_status,
    )
    db.add(payment)
    db.flush()

    sellers = []
    for idx, spec in enumerate(seller_specs):
        seller_user = User(
            first_name=f"Seller{idx}",
            last_name="Owner",
            email=f"seller_{idx}_{uuid.uuid4().hex[:8]}@example.com",
            password_hash=hash_password("SellerPass1!"),
            is_active=True,
            is_verified=True,
        )
        db.add(seller_user)
        db.flush()
        db.add(UserRole(user_id=seller_user.id, role="SELLER"))

        biz = Business(
            name=f"Seller {idx} Store",
            slug=f"seller-{idx}-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()
        db.add(
            BusinessMembership(
                user_id=seller_user.id,
                business_id=biz.id,
                role="owner",
                status="active",
            )
        )
        store = Store(
            business_id=biz.id,
            name=f"Store {idx}",
            slug=f"store-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        db.add(store)
        db.flush()

        sub = spec["subtotal"]
        disc = spec.get("discount_amount", Decimal("0.00"))
        ship = spec.get("shipping_fee", Decimal("0.00"))
        so_total = sub - disc + ship
        comm_rate = spec.get("commission_rate", Decimal("0.1000"))
        comm_base = max(Decimal("0.00"), sub - disc)
        comm_amt = (comm_base * comm_rate).quantize(Decimal("0.01"))
        gw_fee = spec.get("gateway_fee_amount", Decimal("0.00"))
        net_amt = comm_base + ship - comm_amt - gw_fee

        so = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-4D3D-{idx}-{uuid.uuid4().hex[:8].upper()}",
            business_id=biz.id,
            store_id=store.id,
            currency="INR",
            subtotal=sub,
            shipping_fee=ship,
            discount_amount=disc,
            total_amount=so_total,
            commission_rate=comm_rate,
            commission_amount=comm_amt,
            gateway_fee_amount=gw_fee,
            net_seller_amount=net_amt,
            status=spec.get("status", "delivered"),
            refund_status="none",
        )
        db.add(so)
        db.flush()

        qty = spec.get("quantity", 1)
        unit_price = (sub / qty).quantize(Decimal("0.01"))
        product = Product(
            business_id=biz.id,
            store_id=store.id,
            name=f"Product {idx}",
            slug=f"prod-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        db.add(product)
        db.flush()
        variant = ProductVariant(
            product_id=product.id,
            name="Default",
            sku=f"SKU-{idx}-{uuid.uuid4().hex[:6].upper()}",
            price=unit_price,
            status="active",
        )
        db.add(variant)
        db.flush()
        order_item = OrderItem(
            order_id=order.id,
            seller_order_id=so.id,
            product_id=product.id,
            variant_id=variant.id,
            product_name=product.name,
            variant_name=variant.name,
            sku=variant.sku,
            quantity=qty,
            unit_price=unit_price,
            line_total=sub,
        )
        db.add(order_item)
        db.flush()

        completed_returns: list[Return] = []
        req_return_qtys = spec.get("completed_return_quantities")
        if req_return_qtys is None and spec.get("create_completed_return"):
            req_return_qtys = [spec.get("return_quantity", qty)]

        if req_return_qtys:
            shipment = Shipment(
                business_id=biz.id,
                order_id=order.id,
                seller_order_id=so.id,
                inventory_consumed=True,
                shipment_number=f"SHP-{uuid.uuid4().hex[:8].upper()}",
                status="delivered",
                shipping_address=_shipping_address(),
                delivered_at=datetime.now(timezone.utc),
            )
            db.add(shipment)
            db.flush()
            shipment_item = ShipmentItem(
                shipment_id=shipment.id,
                order_item_id=order_item.id,
                quantity=qty,
            )
            db.add(shipment_item)
            db.flush()
            for ret_qty in req_return_qtys:
                completed_return = Return(
                    business_id=biz.id,
                    order_id=order.id,
                    seller_order_id=so.id,
                    requested_by_user_id=buyer_user.id,
                    return_number=f"RET-{uuid.uuid4().hex[:8].upper()}",
                    status="completed",
                    reason="Defective / customer return",
                    completed_at=datetime.now(timezone.utc),
                )
                db.add(completed_return)
                db.flush()
                db.add(
                    ReturnItem(
                        return_id=completed_return.id,
                        shipment_item_id=shipment_item.id,
                        quantity=ret_qty,
                        restock_quantity=spec.get("restock_quantity", ret_qty),
                    )
                )
                db.flush()
                completed_returns.append(completed_return)

        if local_payment_status in {"captured", "partially_refunded", "refunded"}:
            post_seller_order_capture_entries(
                db,
                seller_order=so,
                payment=payment,
                gateway_fee=gw_fee,
            )

        sellers.append(
            {
                "user": seller_user,
                "business": biz,
                "store": store,
                "seller_order": so,
                "order_item": order_item,
                "return": completed_returns[0] if completed_returns else None,
                "returns": completed_returns,
            }
        )

    db.commit()
    db.refresh(order)
    db.refresh(payment)
    for item in sellers:
        db.refresh(item["seller_order"])
        for ret_obj in item["returns"]:
            db.refresh(ret_obj)

    return {
        "admin_user": admin_user,
        "buyer_user": buyer_user,
        "customer": customer,
        "order": order,
        "payment": payment,
        "sellers": sellers,
    }


def _patch_razorpay_all(
    monkeypatch,
    *,
    create_fn=None,
    fetch_fn=None,
    fetch_payment_refunds_fn=None,
):
    for mod in (payment_gateway, refund_service, refund_reconciliation_service):
        if create_fn is not None and hasattr(mod, "create_razorpay_refund"):
            monkeypatch.setattr(mod, "create_razorpay_refund", create_fn)
        if fetch_fn is not None and hasattr(mod, "fetch_razorpay_refund"):
            monkeypatch.setattr(mod, "fetch_razorpay_refund", fetch_fn)
        if fetch_payment_refunds_fn is not None and hasattr(
            mod, "fetch_razorpay_payment_refunds"
        ):
            monkeypatch.setattr(
                mod, "fetch_razorpay_payment_refunds", fetch_payment_refunds_fn
            )


# =====================================================================
# 1. FULFILMENT COVERAGE REGRESSION (DELIVERED RETURN REFUND ON SELLER A)
# =====================================================================


def test_delivered_seller_a_return_refund_does_not_block_funded_seller_b_fulfilment(
    db_session: Session,
):
    """
    Regression test for concrete defect found during 4D-3d audit:
    When Seller A is 'delivered' (not cancelled) and receives a partial or full
    return refund reducing Payment net_paid, active Seller B's pending SellerOrder
    must still be able to confirm and process while underfunded orders stay blocked.
    """
    seeded = _seed_rich_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("500.00"),
                "quantity": 2,
                "status": "delivered",
                "create_completed_return": True,
                "return_quantity": 1,
            },
            {"subtotal": Decimal("1000.00"), "quantity": 1, "status": "pending"},
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so_a = seeded["sellers"][0]["seller_order"]
    ret_a = seeded["sellers"][0]["return"]
    so_b = seeded["sellers"][1]["seller_order"]
    biz_b = seeded["sellers"][1]["business"]

    # Partial return refund (250.00) on delivered Seller A
    partial_ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        return_id=ret_a.id,
        refund_number=f"REF-PART-{uuid.uuid4().hex[:6]}",
        provider="razorpay",
        provider_refund_id=f"rfnd_{uuid.uuid4().hex[:10]}",
        amount=Decimal("250.00"),
        commissionable_refund_amount=Decimal("250.00"),
        refund_type="return",
        is_orphaned_capture_refund=False,
        currency="INR",
        status="processing",
    )
    db_session.add(partial_ref)
    db_session.flush()
    finalize_processed_refund(
        db_session,
        order=order,
        seller_orders=[so_a, so_b],
        payment=payment,
        refund=partial_ref,
    )
    db_session.commit()

    res_conf = update_seller_order_status(
        db_session,
        business_id=biz_b.id,
        seller_order_id=so_b.id,
        new_status="confirmed",
    )
    assert res_conf["status"] == "confirmed"

    # Second partial return refund finishing Seller A's full 500.00 before Seller B moves to processing
    second_ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        return_id=ret_a.id,
        refund_number=f"REF-FULL-{uuid.uuid4().hex[:6]}",
        provider="razorpay",
        provider_refund_id=f"rfnd_{uuid.uuid4().hex[:10]}",
        amount=Decimal("250.00"),
        commissionable_refund_amount=Decimal("250.00"),
        refund_type="return",
        is_orphaned_capture_refund=False,
        currency="INR",
        status="processing",
    )
    db_session.add(second_ref)
    db_session.flush()
    db_session.refresh(so_a)
    db_session.refresh(so_b)
    finalize_processed_refund(
        db_session,
        order=order,
        seller_orders=[so_a, so_b],
        payment=payment,
        refund=second_ref,
    )
    db_session.commit()

    res_proc = update_seller_order_status(
        db_session,
        business_id=biz_b.id,
        seller_order_id=so_b.id,
        new_status="processing",
    )
    assert res_proc["status"] == "processing"

    # Order with unattributed refund draining net_paid below active SellerOrders stays blocked
    unfunded = _seed_rich_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("500.00"), "status": "pending"}],
    )
    u_order = unfunded["order"]
    u_payment = unfunded["payment"]
    u_so = unfunded["sellers"][0]["seller_order"]
    u_biz = unfunded["sellers"][0]["business"]
    orphan_ref = Refund(
        payment_id=u_payment.id,
        order_id=u_order.id,
        seller_order_id=None,
        refund_number=f"REF-UNATTR-{uuid.uuid4().hex[:6]}",
        provider="razorpay",
        provider_refund_id=f"rfnd_{uuid.uuid4().hex[:10]}",
        amount=Decimal("200.00"),
        refund_type="standard",
        is_orphaned_capture_refund=False,
        currency="INR",
        status="processed",
    )
    db_session.add(orphan_ref)
    db_session.commit()

    with pytest.raises(ValueError, match="Outstanding amount: 200.00"):
        update_seller_order_status(
            db_session,
            business_id=u_biz.id,
            seller_order_id=u_so.id,
            new_status="confirmed",
        )


# =====================================================================
# 2. POSTGRESQL LOCK HIERARCHY & EXTERNAL I/O OUTSIDE LOCKS
# =====================================================================


def test_pg_lock_hierarchy_and_zero_locks_held_during_razorpay_io(
    pg_isolated_session_factory, monkeypatch
):
    """
    Verify directly against PostgreSQL that all refund lifecycle flows:
    1) Acquire FOR UPDATE locks in canonical order:
       orders -> seller_orders (id ASC) -> returns -> payments (id ASC) -> refunds (id ASC)
    2) Hold zero database locks or active write transactions across external Razorpay HTTP calls.
    """
    engine, PgSession = pg_isolated_session_factory
    seed_db = PgSession()
    try:
        seeded = _seed_rich_marketplace_order(
            seed_db,
            seller_specs=[
                {
                    "subtotal": Decimal("500.00"),
                    "quantity": 1,
                    "status": "delivered",
                    "create_completed_return": True,
                },
                {
                    "subtotal": Decimal("700.00"),
                    "quantity": 1,
                    "status": "cancelled",
                    "shipping_fee": Decimal("50.00"),
                },
                {
                    "subtotal": Decimal("200.00"),
                    "quantity": 1,
                    "status": "cancelled",
                },
            ],
        )
        admin_id = seeded["admin_user"].id
        ret_id = seeded["sellers"][0]["return"].id
        so_cancel_id = seeded["sellers"][1]["seller_order"].id
        so_sync_id = seeded["sellers"][2]["seller_order"].id
        order_id = seeded["order"].id
        payment_id = seeded["payment"].id
        provider_payment_id = seeded["payment"].provider_payment_id
    finally:
        seed_db.close()

    rank_map = {
        "orders": 1,
        "seller_orders": 2,
        "returns": 3,
        "payments": 4,
        "refunds": 5,
    }
    lock_events: list[tuple[str, str]] = []
    probe_observations: list[list[tuple]] = []

    def _inspect_pg_locks_from_external_probe():
        probe = PgSession()
        try:
            active_locks = probe.execute(
                text(
                    """
                    SELECT l.locktype, l.mode, COALESCE(c.relname, '')
                    FROM pg_locks l
                    LEFT JOIN pg_class c ON c.oid = l.relation
                    WHERE l.pid != pg_backend_pid()
                      AND (
                        l.locktype = 'transactionid'
                        OR (
                          c.relname IN ('orders', 'seller_orders', 'returns', 'payments', 'refunds')
                          AND l.mode IN (
                            'RowShareLock',
                            'RowExclusiveLock',
                            'ShareUpdateExclusiveLock',
                            'ShareLock',
                            'ShareRowExclusiveLock',
                            'ExclusiveLock',
                            'AccessExclusiveLock'
                          )
                        )
                      )
                    """
                )
            ).all()
            probe_observations.append(list(active_locks))
            assert active_locks == [], f"Locks held during Razorpay HTTP call: {active_locks}"
        finally:
            probe.close()

    @event.listens_for(engine, "before_cursor_execute")
    def _before_exec(conn, cursor, statement, parameters, context, executemany):
        upper = statement.upper()
        if "FOR UPDATE" not in upper:
            return
        m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
        if not m:
            return
        tbl = m.group(1).lower()
        if tbl in rank_map:
            lock_events.append((tbl, statement))

    def _fake_create_refund(
        payment_id: str, amount: int, refund_number: str, speed: str = "normal"
    ):
        _inspect_pg_locks_from_external_probe()
        return {
            "id": f"rfnd_{uuid.uuid4().hex[:12]}",
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    def _fake_fetch_refund(gateway_refund_id: str):
        _inspect_pg_locks_from_external_probe()
        probe = PgSession()
        try:
            amt = probe.execute(
                select(Refund.amount).where(Refund.provider_refund_id == gateway_refund_id)
            ).scalar_one()
        finally:
            probe.close()
        return {
            "id": gateway_refund_id,
            "entity": "refund",
            "amount": int((Decimal(str(amt)) * Decimal("100")).quantize(Decimal("1"))),
            "currency": "INR",
            "payment_id": provider_payment_id,
            "status": "processed",
            "speed_processed": "normal",
        }

    def _fake_fetch_payment_refunds(gateway_payment_id: str):
        _inspect_pg_locks_from_external_probe()
        # Look up the processing refund_number from DB cleanly via separate probe
        probe = PgSession()
        try:
            ref_num = probe.execute(
                select(Refund.refund_number).where(
                    Refund.order_id == order_id,
                    Refund.status == "processing",
                    Refund.provider_refund_id.is_(None),
                )
            ).scalar_one_or_none()
        finally:
            probe.close()
        if not ref_num:
            return []
        return [
            {
                "id": f"rfnd_rec_{uuid.uuid4().hex[:10]}",
                "entity": "refund",
                "amount": 75000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": ref_num,
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    _patch_razorpay_all(
        monkeypatch,
        create_fn=_fake_create_refund,
        fetch_fn=_fake_fetch_refund,
        fetch_payment_refunds_fn=_fake_fetch_payment_refunds,
    )

    try:
        # Step A: initiate_marketplace_return_refund
        lock_events.clear()
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            ref1 = initiate_marketplace_return_refund(s, return_id=ret_id, actor_user=admin)
            assert ref1.status == "processed"
        finally:
            s.close()

        def _assert_monotonic_locks(events: list[tuple[str, str]], min_segments: int = 1):
            for tbl, stmt in events:
                if tbl in {"seller_orders", "payments", "refunds"}:
                    assert f"{tbl}.id ASC" in stmt or f"{tbl}.id = " in stmt
            ranks = [rank_map[t] for t, _ in events]
            segments = []
            cur = []
            for r in ranks:
                if cur and r < cur[-1]:
                    segments.append(cur)
                    cur = [r]
                else:
                    cur.append(r)
            if cur:
                segments.append(cur)
            assert len(segments) >= min_segments
            for seg in segments:
                assert seg == sorted(seg), f"Canonical lock order violated in segment: {seg}"

        _assert_monotonic_locks(lock_events, min_segments=2)

        # Step B: timeout initiation -> leaves processing without provider_refund_id -> sync missing ID
        def _timeout_create(*args, **kwargs):
            _inspect_pg_locks_from_external_probe()
            raise ExternalServiceError("Gateway timeout", status_code=504)

        _patch_razorpay_all(monkeypatch, create_fn=_timeout_create)
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            ref2 = initiate_marketplace_seller_order_refund(
                s,
                seller_order_id=so_cancel_id,
                actor_user=admin,
                include_shipping=True,
            )
            assert ref2.status == "processing"
            assert ref2.provider_refund_id is None
            ref2_id = ref2.id
        finally:
            s.close()

        lock_events.clear()
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            synced = sync_marketplace_refund(s, refund_id=ref2_id, actor_user=admin)
            assert synced.status == "processed"
            assert synced.provider_refund_id is not None
        finally:
            s.close()
        _assert_monotonic_locks(lock_events, min_segments=1)

        # Step C: reconcile_refund on already-processed refund
        lock_events.clear()
        s = PgSession()
        try:
            rec_res = reconcile_refund(s, ref2_id)
            assert rec_res["result"] == "unchanged"
        finally:
            s.close()
        _assert_monotonic_locks(lock_events, min_segments=1)

        # Step D: sync_marketplace_refund when provider_refund_id IS set on processing refund
        s = PgSession()
        try:
            proc_with_id = Refund(
                payment_id=payment_id,
                order_id=order_id,
                seller_order_id=so_sync_id,
                refund_number=f"REF-SYNC2-{uuid.uuid4().hex[:6]}",
                provider="razorpay",
                provider_payment_id=provider_payment_id,
                provider_refund_id=f"rfnd_withid_{uuid.uuid4().hex[:8]}",
                amount=Decimal("200.00"),
                commissionable_refund_amount=Decimal("200.00"),
                refund_type="cancellation",
                is_orphaned_capture_refund=False,
                currency="INR",
                status="processing",
            )
            s.add(proc_with_id)
            s.commit()
            proc_with_id_uuid = proc_with_id.id
        finally:
            s.close()

        lock_events.clear()
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            synced_with_id = sync_marketplace_refund(
                s, refund_id=proc_with_id_uuid, actor_user=admin
            )
            assert synced_with_id.status == "processed"
        finally:
            s.close()
        _assert_monotonic_locks(lock_events, min_segments=1)

        assert len(probe_observations) >= 5
    finally:
        event.remove(engine, "before_cursor_execute", _before_exec)


# =====================================================================
# 3. POSTGRESQL CONCURRENCY & IDEMPOTENCY RACES
# =====================================================================


def test_pg_concurrent_full_cancellation_refund_initiation_allows_only_one(
    pg_isolated_session_factory, monkeypatch
):
    _, PgSession = pg_isolated_session_factory
    seed_db = PgSession()
    try:
        seeded = _seed_rich_marketplace_order(
            seed_db,
            seller_specs=[
                {
                    "subtotal": Decimal("600.00"),
                    "shipping_fee": Decimal("50.00"),
                    "status": "cancelled",
                }
            ],
        )
        admin_id = seeded["admin_user"].id
        so_id = seeded["sellers"][0]["seller_order"].id
    finally:
        seed_db.close()

    call_count = 0
    call_lock = threading.Lock()

    def _fake_create(
        payment_id: str, amount: int, refund_number: str, speed: str = "normal"
    ):
        nonlocal call_count
        with call_lock:
            call_count += 1
        return {
            "id": f"rfnd_cancel_{uuid.uuid4().hex[:10]}",
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    _patch_razorpay_all(monkeypatch, create_fn=_fake_create)

    barrier = threading.Barrier(2, timeout=10)
    orig_lock_fn = refund_service._lock_order_refund_rows

    def _barrier_lock(*args, **kwargs):
        # Synchronize both threads right before Order/SellerOrder locking
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return orig_lock_fn(*args, **kwargs)

    monkeypatch.setattr(refund_service, "_lock_order_refund_rows", _barrier_lock)

    def _worker():
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            res = initiate_marketplace_seller_order_refund(
                s, seller_order_id=so_id, actor_user=admin, include_shipping=True
            )
            return ("ok", res.id, res.amount)
        except ValueError as exc:
            return ("err", str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result(timeout=15) for f in (pool.submit(_worker), pool.submit(_worker))]

    oks = [r for r in results if r[0] == "ok"]
    errs = [r for r in results if r[0] == "err"]
    assert len(oks) == 1
    assert len(errs) == 1
    assert "no remaining refundable balance" in errs[0][1]
    assert call_count == 1

    verify_db = PgSession()
    try:
        refunds = verify_db.execute(select(Refund).where(Refund.seller_order_id == so_id)).scalars().all()
        assert len(refunds) == 1
        assert refunds[0].status == "processed"
        assert refunds[0].amount == Decimal("650.00")
        assert refunds[0].commissionable_refund_amount == Decimal("600.00")
        entries = verify_db.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == so_id,
                SellerLedgerEntry.entry_type.in_(["refund_debit", "commission_reversal"]),
            )
        ).scalars().all()
        assert len(entries) == 2
    finally:
        verify_db.close()


def test_pg_concurrent_two_sync_requests_never_resubmit_and_converge(
    pg_isolated_session_factory, monkeypatch
):
    _, PgSession = pg_isolated_session_factory
    seed_db = PgSession()
    try:
        seeded = _seed_rich_marketplace_order(
            seed_db,
            seller_specs=[
                {
                    "subtotal": Decimal("500.00"),
                    "quantity": 1,
                    "status": "delivered",
                    "create_completed_return": True,
                }
            ],
        )
        admin_id = seeded["admin_user"].id
        so = seeded["sellers"][0]["seller_order"]
        ret = seeded["sellers"][0]["return"]
        payment = seeded["payment"]
        order = seeded["order"]

        # Part A: processing refund missing provider_refund_id
        ref_missing = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so.id,
            return_id=ret.id,
            refund_number="REF-CONC-SYNC-MISS",
            provider="razorpay",
            provider_payment_id=payment.provider_payment_id,
            provider_refund_id=None,
            amount=Decimal("250.00"),
            commissionable_refund_amount=Decimal("250.00"),
            refund_type="return",
            is_orphaned_capture_refund=False,
            currency="INR",
            status="processing",
        )
        seed_db.add(ref_missing)
        seed_db.commit()
        ref_missing_id = ref_missing.id
        provider_pid = payment.provider_payment_id
        so_id = so.id
        payment_id = payment.id
        order_id = order.id
        ret_id = ret.id
    finally:
        seed_db.close()

    create_calls = 0

    def _forbid_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        raise AssertionError("create_razorpay_refund must NEVER be called during sync")

    io_barrier = threading.Barrier(2, timeout=10)
    recovered_rzp_id = f"rfnd_recovered_{uuid.uuid4().hex[:8]}"

    def _fake_fetch_payment_refunds(gateway_payment_id: str):
        try:
            io_barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return [
            {
                "id": recovered_rzp_id,
                "entity": "refund",
                "amount": 25000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": "REF-CONC-SYNC-MISS",
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    _patch_razorpay_all(
        monkeypatch,
        create_fn=_forbid_create,
        fetch_payment_refunds_fn=_fake_fetch_payment_refunds,
    )

    def _sync_worker(rid: uuid.UUID):
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            out = sync_marketplace_refund(s, refund_id=rid, actor_user=admin)
            return (out.status, out.provider_refund_id)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            f.result(timeout=15)
            for f in (pool.submit(_sync_worker, ref_missing_id), pool.submit(_sync_worker, ref_missing_id))
        ]

    assert results == [("processed", recovered_rzp_id), ("processed", recovered_rzp_id)]
    assert create_calls == 0

    # Part B: processing refund WITH provider_refund_id already present, synced by 2 admins simultaneously
    seed_db = PgSession()
    try:
        ref_with_id = Refund(
            payment_id=payment_id,
            order_id=order_id,
            seller_order_id=so_id,
            return_id=ret_id,
            refund_number="REF-CONC-SYNC-ID",
            provider="razorpay",
            provider_payment_id=provider_pid,
            provider_refund_id=f"rfnd_existing_{uuid.uuid4().hex[:8]}",
            amount=Decimal("250.00"),
            commissionable_refund_amount=Decimal("250.00"),
            refund_type="return",
            is_orphaned_capture_refund=False,
            currency="INR",
            status="processing",
        )
        seed_db.add(ref_with_id)
        seed_db.commit()
        ref_with_id_uuid = ref_with_id.id
        expected_rzp_id = ref_with_id.provider_refund_id
    finally:
        seed_db.close()

    io_barrier_b = threading.Barrier(2, timeout=10)

    def _fake_fetch_refund(gateway_refund_id: str):
        try:
            io_barrier_b.wait()
        except threading.BrokenBarrierError:
            pass
        return {
            "id": gateway_refund_id,
            "entity": "refund",
            "amount": 25000,
            "currency": "INR",
            "payment_id": provider_pid,
            "status": "processed",
            "speed_processed": "normal",
        }

    _patch_razorpay_all(
        monkeypatch, create_fn=_forbid_create, fetch_fn=_fake_fetch_refund
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results_b = [
            f.result(timeout=15)
            for f in (
                pool.submit(_sync_worker, ref_with_id_uuid),
                pool.submit(_sync_worker, ref_with_id_uuid),
            )
        ]

    assert results_b == [("processed", expected_rzp_id), ("processed", expected_rzp_id)]
    assert create_calls == 0

    verify_db = PgSession()
    try:
        entries = verify_db.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == so_id,
                SellerLedgerEntry.entry_type.in_(["refund_debit", "commission_reversal"]),
            )
        ).scalars().all()
        assert len(entries) == 4  # 2 per refund, zero duplicates
        so_final = verify_db.get(SellerOrder, so_id)
        order_final = verify_db.get(Order, order_id)
        assert so_final.refund_status == "refunded"
        assert order_final.refund_status == "refunded"
        assert order_final.payment_status == "paid"
    finally:
        verify_db.close()


def test_pg_concurrent_initiation_vs_reconcile_refund_race(
    pg_isolated_session_factory, monkeypatch
):
    _, PgSession = pg_isolated_session_factory
    seed_db = PgSession()
    try:
        seeded = _seed_rich_marketplace_order(
            seed_db,
            seller_specs=[
                {
                    "subtotal": Decimal("800.00"),
                    "quantity": 1,
                    "status": "delivered",
                    "create_completed_return": True,
                }
            ],
        )
        admin_id = seeded["admin_user"].id
        ret_id = seeded["sellers"][0]["return"].id
        so_id = seeded["sellers"][0]["seller_order"].id
        provider_pid = seeded["payment"].provider_payment_id
    finally:
        seed_db.close()

    in_gateway = threading.Event()
    recon_done = threading.Event()
    rzp_refund_id = f"rfnd_init_recon_{uuid.uuid4().hex[:8]}"
    captured_receipt = {}

    def _paused_create(
        payment_id: str, amount: int, refund_number: str, speed: str = "normal"
    ):
        captured_receipt["receipt"] = refund_number
        in_gateway.set()
        assert recon_done.wait(timeout=10), "Reconcile worker did not finish"
        return {
            "id": rzp_refund_id,
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    def _fake_fetch_payment_refunds(gateway_payment_id: str):
        return [
            {
                "id": rzp_refund_id,
                "entity": "refund",
                "amount": 80000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": captured_receipt["receipt"],
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    _patch_razorpay_all(
        monkeypatch,
        create_fn=_paused_create,
        fetch_payment_refunds_fn=_fake_fetch_payment_refunds,
    )

    def _initiator():
        s = PgSession()
        try:
            admin = s.get(User, admin_id)
            out = initiate_marketplace_return_refund(s, return_id=ret_id, actor_user=admin)
            return (out.id, out.status, out.provider_refund_id)
        finally:
            s.close()

    def _reconciler():
        assert in_gateway.wait(timeout=10)
        s = PgSession()
        try:
            proc_id = s.execute(
                select(Refund.id).where(Refund.refund_number == captured_receipt["receipt"])
            ).scalar_one()
            rec = reconcile_refund(s, proc_id)
            return rec
        finally:
            recon_done.set()
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_init = pool.submit(_initiator)
        f_recon = pool.submit(_reconciler)
        init_res = f_init.result(timeout=15)
        recon_res = f_recon.result(timeout=15)

    assert recon_res["result"] == "reconciled"
    assert init_res[1] == "processed"
    assert init_res[2] == rzp_refund_id

    verify_db = PgSession()
    try:
        entries = verify_db.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.seller_order_id == so_id,
                SellerLedgerEntry.entry_type.in_(["refund_debit", "commission_reversal"]),
            )
        ).scalars().all()
        assert len(entries) == 2
        debits = [e for e in entries if e.entry_type == "refund_debit"]
        revs = [e for e in entries if e.entry_type == "commission_reversal"]
        assert debits[0].amount == Decimal("-800.00")
        assert revs[0].amount == Decimal("80.00")
    finally:
        verify_db.close()


def test_pg_duplicate_processed_webhook_and_repeated_reconcile_idempotency(
    pg_isolated_session_factory, monkeypatch
):
    _, PgSession = pg_isolated_session_factory
    seed_db = PgSession()
    try:
        seeded = _seed_rich_marketplace_order(
            seed_db,
            seller_specs=[
                {
                    "subtotal": Decimal("500.00"),
                    "quantity": 1,
                    "status": "delivered",
                    "create_completed_return": True,
                }
            ],
        )
        admin_id = seeded["admin_user"].id
        ret_id = seeded["sellers"][0]["return"].id
        so_id = seeded["sellers"][0]["seller_order"].id
        biz_id = seeded["sellers"][0]["business"].id
        provider_pid = seeded["payment"].provider_payment_id
    finally:
        seed_db.close()

    rzp_id = f"rfnd_dup_{uuid.uuid4().hex[:10]}"

    def _create(payment_id: str, amount: int, refund_number: str, speed: str = "normal"):
        return {
            "id": rzp_id,
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    def _fetch(gateway_refund_id: str):
        return {
            "id": gateway_refund_id,
            "entity": "refund",
            "amount": 50000,
            "currency": "INR",
            "payment_id": provider_pid,
            "status": "processed",
            "speed_processed": "normal",
        }

    _patch_razorpay_all(monkeypatch, create_fn=_create, fetch_fn=_fetch)

    s = PgSession()
    try:
        admin = s.get(User, admin_id)
        ref = initiate_marketplace_return_refund(s, return_id=ret_id, actor_user=admin)
        ref_id = ref.id
        assert ref.status == "processed"
    finally:
        s.close()

    webhook_payload = {
        "payload": {
            "refund": {
                "entity": {
                    "id": rzp_id,
                    "payment_id": provider_pid,
                    "amount": 50000,
                    "currency": "INR",
                    "status": "processed",
                    "speed_processed": "normal",
                }
            }
        }
    }

    barrier = threading.Barrier(2, timeout=10)

    def _webhook_worker():
        ws = PgSession()
        try:
            barrier.wait()
            return process_refund_webhook(ws, event_type="refund.processed", payload=webhook_payload)
        finally:
            ws.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        wh_res = [f.result(timeout=15) for f in (pool.submit(_webhook_worker), pool.submit(_webhook_worker))]
    assert all(r["status"] == "processed" for r in wh_res)

    s = PgSession()
    try:
        rec1 = reconcile_refund(s, ref_id)
        s.commit()
        rec2 = reconcile_refund(s, ref_id)
        s.commit()
        assert rec1["result"] == "unchanged"
        assert rec2["result"] == "unchanged"

        entries = s.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.business_id == biz_id,
                SellerLedgerEntry.seller_order_id == so_id,
                SellerLedgerEntry.entry_type.in_(["refund_debit", "commission_reversal"]),
            )
        ).scalars().all()
        assert len(entries) == 2

        logs = s.execute(
            select(ReconciliationLog).where(ReconciliationLog.entity_id == ref_id)
        ).scalars().all()
        assert len(logs) == 2
        assert all(log.outcome == "unchanged" for log in logs)
    finally:
        s.close()


# =====================================================================
# 4. FINANCIAL LEDGER, ROUNDING, ORPHANED ISOLATION & LEGACY COMPAT
# =====================================================================


def test_financial_matrix_processing_failed_orphaned_and_partial_rounding(
    db_session: Session, monkeypatch
):
    # A. Multi-partial commission reversal remainder without float drift (subtotal 99.99 @ 10% -> comm 10.00;
    #    3 separate 33.33 returns reverse 3.33 + 3.34 + 3.33 = exact 10.00)
    seeded = _seed_rich_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("99.99"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("25.00"),
                "commission_rate": Decimal("0.1000"),
                "gateway_fee_amount": Decimal("2.12"),
                "quantity": 3,
                "status": "delivered",
                "completed_return_quantities": [1, 1, 1],
            }
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so = seeded["sellers"][0]["seller_order"]
    biz = seeded["sellers"][0]["business"]
    returns = seeded["sellers"][0]["returns"]
    admin = seeded["admin_user"]

    orig_comm = so.commission_amount  # 99.99 * 0.10 = 9.999 -> 10.00
    assert orig_comm == Decimal("10.00")
    initial_bal = get_seller_balance(db_session, business_id=biz.id)["total_balance"]

    # Step 1: Timeout -> status='processing' reserves balance without posting ledger or changing refund_status
    def _timeout(*args, **kwargs):
        raise ExternalServiceError("Gateway timeout", status_code=504)

    _patch_razorpay_all(monkeypatch, create_fn=_timeout)
    ref_timeout = initiate_marketplace_return_refund(
        db_session,
        return_id=returns[0].id,
        actor_user=admin,
        reason="Partial return 1 timeout test",
    )
    assert ref_timeout.status == "processing"
    db_session.refresh(so)
    db_session.refresh(order)
    db_session.refresh(payment)
    assert so.refund_status == "none"
    assert order.refund_status == "none"
    assert payment.status == "captured"
    assert get_seller_balance(db_session, business_id=biz.id)["total_balance"] == initial_bal

    # Step 2: Fail that processing refund -> balance unaffected & capacity released so retry succeeds
    changed = handle_failed_refund(
        db_session,
        order=order,
        seller_orders=[so],
        payment=payment,
        refund=ref_timeout,
        gateway_payload={"id": "rfnd_fail_1", "status": "failed"},
    )
    assert changed is True
    db_session.commit()
    assert get_seller_balance(db_session, business_id=biz.id)["total_balance"] == initial_bal

    # Step 3: Retry return 0 and execute returns 1 & 2 (33.33 x 3 = 99.99) -> exact 10.00 commission reversal
    def _ok_create(payment_id: str, amount: int, refund_number: str, speed: str = "normal"):
        return {
            "id": f"rfnd_{uuid.uuid4().hex[:10]}",
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    _patch_razorpay_all(monkeypatch, create_fn=_ok_create)
    for idx, ret_obj in enumerate(returns, start=1):
        ref = initiate_marketplace_return_refund(
            db_session,
            return_id=ret_obj.id,
            actor_user=admin,
            reason=f"Return installment {idx}",
        )
        assert ref.status == "processed"

    entries = db_session.execute(
        select(SellerLedgerEntry).where(SellerLedgerEntry.seller_order_id == so.id)
    ).scalars().all()
    gw_entries = [e for e in entries if e.entry_type == "gateway_fee"]
    rev_entries = [e for e in entries if e.entry_type == "commission_reversal"]
    deb_entries = [e for e in entries if e.entry_type == "refund_debit"]
    assert len(gw_entries) == 1
    assert gw_entries[0].amount == Decimal("-2.12")  # gateway fee preserved untouched
    assert sum((e.amount for e in deb_entries), Decimal("0.00")) == Decimal("-99.99")
    assert sum((e.amount for e in rev_entries), Decimal("0.00")) == orig_comm
    assert [e.amount for e in sorted(rev_entries, key=lambda x: x.created_at)] == [
        Decimal("3.33"),
        Decimal("3.34"),
        Decimal("3.33"),
    ]

    # B. Orphaned capture refund keeps Payment.status == 'failed', creates zero seller ledger rows
    failed_seeded = _seed_rich_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("300.00"), "status": "cancelled"}],
        payment_status="unpaid",
        local_payment_status="failed",
    )
    f_order = failed_seeded["order"]
    f_payment = failed_seeded["payment"]
    f_so = failed_seeded["sellers"][0]["seller_order"]
    f_biz = failed_seeded["sellers"][0]["business"]
    orphan_ref = Refund(
        payment_id=f_payment.id,
        order_id=f_order.id,
        seller_order_id=None,
        return_id=None,
        refund_number=f"REF-ORPH-{uuid.uuid4().hex[:6]}",
        provider="razorpay",
        provider_payment_id=f_payment.provider_payment_id,
        provider_refund_id=f"rfnd_orph_{uuid.uuid4().hex[:8]}",
        amount=Decimal("300.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processing",
    )
    db_session.add(orphan_ref)
    db_session.flush()
    finalize_processed_refund(
        db_session,
        order=f_order,
        seller_orders=[f_so],
        payment=f_payment,
        refund=orphan_ref,
    )
    db_session.commit()
    db_session.refresh(f_payment)
    db_session.refresh(f_order)
    db_session.refresh(f_so)
    assert f_payment.status == "failed"
    assert f_order.payment_status == "unpaid"
    assert f_order.refund_status == "none"
    assert f_so.refund_status == "none"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(SellerLedgerEntry.business_id == f_biz.id)
        )
        .scalars()
        .all()
        == []
    )


def test_legacy_single_business_refund_preserves_compatibility_and_no_ledger(
    client: TestClient, db_session: Session, monkeypatch
):
    seller = User(
        first_name="Leg",
        last_name="Owner",
        email=f"leg_{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("LegPass1!"),
        is_active=True,
        is_verified=True,
    )
    db_session.add(seller)
    db_session.flush()
    db_session.add(UserRole(user_id=seller.id, role="SELLER"))
    biz = Business(
        name="Legacy Biz",
        slug=f"leg-{uuid.uuid4().hex[:8]}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db_session.add(biz)
    db_session.flush()
    db_session.add(
        BusinessMembership(
            user_id=seller.id, business_id=biz.id, role="owner", status="active"
        )
    )
    store = Store(
        business_id=biz.id,
        name="Leg Store",
        slug=f"leg-store-{uuid.uuid4().hex[:8]}",
        status="active",
    )
    db_session.add(store)
    db_session.flush()

    leg_cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="checked_out",
        currency="INR",
        expires_at=datetime.now(timezone.utc),
    )
    db_session.add(leg_cart)
    db_session.flush()

    leg_order = Order(
        order_number=f"ORD-LEG-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        cart_id=leg_cart.id,
        customer_name="Legacy Buyer",
        customer_email="legbuyer@example.com",
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=Decimal("400.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("400.00"),
        status="confirmed",
        payment_status="paid",
        refund_status="none",
    )
    db_session.add(leg_order)
    db_session.flush()
    leg_pay = Payment(
        order_id=leg_order.id,
        business_id=biz.id,
        store_id=store.id,
        payment_number=f"PAY-LEG-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_leg_{uuid.uuid4().hex[:6]}",
        provider_payment_id=f"pay_leg_{uuid.uuid4().hex[:6]}",
        amount=Decimal("400.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(leg_pay)
    db_session.commit()

    def _ok_create(payment_id: str, amount: int, refund_number: str, speed: str = "normal"):
        return {
            "id": f"rfnd_leg_{uuid.uuid4().hex[:8]}",
            "entity": "refund",
            "amount": amount,
            "currency": "INR",
            "payment_id": payment_id,
            "receipt": refund_number,
            "status": "processed",
            "speed_processed": "normal",
        }

    _patch_razorpay_all(monkeypatch, create_fn=_ok_create)

    token = create_access_token(user_id=str(seller.id), roles=["SELLER"])
    resp = client.post(
        f"/businesses/{biz.id}/payments/{leg_pay.id}/refunds",
        json={"amount": "150.00", "reason": "Legacy partial"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201
    body = resp.json()
    ref_id = uuid.UUID(body["id"])

    sub_resp = client.post(
        f"/businesses/{biz.id}/refunds/{ref_id}/submit",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert sub_resp.status_code == 200
    assert sub_resp.json()["status"] == "processed"

    db_session.refresh(leg_pay)
    db_session.refresh(leg_order)
    assert leg_pay.status == "partially_refunded"
    assert leg_order.payment_status == "partially_refunded"
    assert (
        db_session.execute(
            select(SellerLedgerEntry).where(SellerLedgerEntry.business_id == biz.id)
        )
        .scalars()
        .all()
        == []
    )


# =====================================================================
# 5. HTTP API HARDENING (202/200/502, MULTIPLE RECEIPT MATCH, NO SECRETS)
# =====================================================================


def test_http_api_hardening_ambiguous_202_multiple_receipt_match_and_no_secret_leak(
    client: TestClient, db_session: Session, monkeypatch
):
    seeded = _seed_rich_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("500.00"),
                "quantity": 1,
                "status": "delivered",
                "create_completed_return": True,
            }
        ],
    )
    admin = seeded["admin_user"]
    buyer = seeded["buyer_user"]
    seller_user = seeded["sellers"][0]["user"]
    biz = seeded["sellers"][0]["business"]
    so = seeded["sellers"][0]["seller_order"]
    ret = seeded["sellers"][0]["return"]
    order = seeded["order"]

    admin_hdrs = {
        "Authorization": f"Bearer {create_access_token(user_id=str(admin.id), roles=['MARKETPLACE_ADMIN'])}"
    }
    buyer_hdrs = {
        "Authorization": f"Bearer {create_access_token(user_id=str(buyer.id), roles=['CUSTOMER'])}"
    }
    seller_hdrs = {
        "Authorization": f"Bearer {create_access_token(user_id=str(seller_user.id), roles=['SELLER'])}"
    }

    # 1. Gateway timeout -> HTTP 202 and Refund persisted as 'processing'
    def _timeout(*args, **kwargs):
        raise ExternalServiceError("Razorpay read timeout", status_code=504)

    _patch_razorpay_all(monkeypatch, create_fn=_timeout)
    r_202 = client.post(
        f"/admin/returns/{ret.id}/refund",
        json={"reason": "Customer returned defective item"},
        headers=admin_hdrs,
    )
    assert r_202.status_code == 202
    data_202 = r_202.json()
    assert data_202["status"] == "processing"
    assert data_202["provider_refund_id"] is None
    refund_id = data_202["id"]
    refund_number = data_202["refund_number"]

    # 2. Ambiguous multiple receipt match during sync -> error without corrupting status or creating duplicate
    create_calls = 0

    def _forbid_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        raise AssertionError("Sync must not create refund")

    def _ambiguous_refunds(gateway_payment_id: str):
        return [
            {
                "id": "rfnd_dup_1",
                "amount": 50000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": refund_number,
                "status": "processed",
            },
            {
                "id": "rfnd_dup_2",
                "amount": 50000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": refund_number,
                "status": "processed",
            },
        ]

    _patch_razorpay_all(
        monkeypatch,
        create_fn=_forbid_create,
        fetch_payment_refunds_fn=_ambiguous_refunds,
    )
    r_ambig = client.post(f"/admin/refunds/{refund_id}/sync", headers=admin_hdrs)
    assert r_ambig.status_code == 400
    assert create_calls == 0

    r_detail = client.get(f"/admin/refunds/{refund_id}", headers=admin_hdrs)
    assert r_detail.status_code == 200
    assert r_detail.json()["status"] == "processing"

    # 3. Clean recovery -> HTTP 200 processed
    def _clean_refunds(gateway_payment_id: str):
        return [
            {
                "id": "rfnd_clean_rec",
                "amount": 50000,
                "currency": "INR",
                "payment_id": gateway_payment_id,
                "receipt": refund_number,
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    _patch_razorpay_all(monkeypatch, fetch_payment_refunds_fn=_clean_refunds)
    r_sync_ok = client.post(f"/admin/refunds/{refund_id}/sync", headers=admin_hdrs)
    assert r_sync_ok.status_code == 200
    assert r_sync_ok.json()["status"] == "processed"
    assert r_sync_ok.json()["provider_refund_id"] == "rfnd_clean_rec"

    # 4. Response surface leak check across Admin / Customer / Seller read endpoints
    r_cust = client.get(f"/marketplace/orders/{order.id}/refunds", headers=buyer_hdrs)
    r_sell = client.get(
        f"/businesses/{biz.id}/seller-orders/{so.id}/refunds",
        headers=seller_hdrs,
    )
    assert r_cust.status_code == 200
    assert r_sell.status_code == 200
    for payload in (
        r_detail.json(),
        r_cust.json()["items"][0],
        r_sell.json()["items"][0],
    ):
        serialized = json.dumps(payload).lower()
        for forbidden in (
            "key_secret",
            "webhook_secret",
            "raw_payload",
            "reconciliation_logs",
            "initiated_by_user_id",
            "traceback",
        ):
            assert forbidden not in serialized
