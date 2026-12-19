from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import threading
import uuid

from fastapi.testclient import TestClient
import pytest
import razorpay.errors
import requests
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.core.jwt import create_access_token
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import capture_conflict_service, payment_gateway, payment_service, refund_service
from app.services.inventory_reservation_service import create_reservation_for_order_item
from tests.conftest import engine as sqlite_test_engine


def _seed_conflict_bundle(
    db: Session,
    *,
    admin_user: User | None = None,
    seller_user: User | None = None,
    customer_user: User | None = None,
    multi_seller: bool = True,
    conflict_status: str = "open",
    detected_via: str = "webhook",
    amount: Decimal = Decimal("1500.00"),
    created_at: datetime | None = None,
    resolved_at: datetime | None = None,
    reservation_released: bool = True,
    expired_reservation: bool = False,
    stock_on_hand: int = 10,
    orig_payment_id: str | None = "DEFAULT",
    conflict_gateway_pid: str | None = "DEFAULT",
    gateway_response: dict | None = None,
) -> dict:
    uid = uuid.uuid4().hex[:8]
    if admin_user is None:
        admin_user = User(
            first_name="Admin",
            last_name="Conflict",
            email=f"conf_adm_{uid}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(admin_user)
        db.flush()
        db.add(UserRole(user_id=admin_user.id, role="MARKETPLACE_ADMIN"))

    if seller_user is None:
        seller_user = User(
            first_name="Seller",
            last_name="One",
            email=f"conf_sel1_{uid}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(seller_user)
        db.flush()
        db.add(UserRole(user_id=seller_user.id, role="SELLER"))

    seller2_user = User(
        first_name="Seller",
        last_name="Two",
        email=f"conf_sel2_{uid}@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db.add(seller2_user)
    db.flush()
    db.add(UserRole(user_id=seller2_user.id, role="SELLER"))

    if customer_user is None:
        customer_user = User(
            first_name="Buyer",
            last_name="Market",
            email=f"conf_cust_{uid}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(customer_user)
        db.flush()
        db.add(UserRole(user_id=customer_user.id, role="CUSTOMER"))

    customer = db.execute(
        select(Customer).where(Customer.user_id == customer_user.id)
    ).scalar_one_or_none()
    if customer is None:
        customer = Customer(
            business_id=None,
            user_id=customer_user.id,
            first_name="Buyer",
            last_name="Market",
            email=customer_user.email,
            phone="+919876543210",
            status="active",
        )
        db.add(customer)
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
                created_by_user_id=admin_user.id,
            )
        )
        db.flush()

    so1_amount = (amount / Decimal("2")) if multi_seller else amount
    so2_amount = amount - so1_amount

    def _mk_seller(idx: int, s_user: User, item_total: Decimal):
        biz = Business(
            name=f"Biz{idx} {uid}",
            slug=f"biz{idx}-{uid}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()
        db.add(
            BusinessMembership(
                business_id=biz.id,
                user_id=s_user.id,
                role="owner",
                status="active",
            )
        )
        st = Store(
            business_id=biz.id,
            name=f"Store{idx} {uid}",
            slug=f"store{idx}-{uid}",
            status="active",
        )
        db.add(st)
        db.flush()
        prod = Product(
            business_id=biz.id,
            store_id=st.id,
            name=f"Prod{idx} {uid}",
            slug=f"prod{idx}-{uid}",
            status="active",
        )
        db.add(prod)
        db.flush()
        var = ProductVariant(
            product_id=prod.id,
            name=f"Var{idx}",
            sku=f"SKU-{idx}-{uid}".upper(),
            price=item_total,
            attributes={},
            status="active",
        )
        db.add(var)
        db.flush()
        inv = Inventory(
            variant_id=var.id,
            quantity_on_hand=stock_on_hand,
            reserved_quantity=0,
        )
        db.add(inv)
        db.flush()
        return biz, st, prod, var, inv

    biz1, st1, prod1, var1, inv1 = _mk_seller(1, seller_user, so1_amount)

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(cart)
    db.flush()

    order = Order(
        order_number=f"ORD-4E-{uid}".upper(),
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id,
        customer_name="Buyer Market",
        customer_email=customer.email,
        customer_phone="+919876543210",
        shipping_address={
            "address_line_1": "100 MG Road",
            "city": "Bengaluru",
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
        payment_status="unpaid",
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so1 = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO1-4E-{uid}".upper(),
        business_id=biz1.id,
        store_id=st1.id,
        currency="INR",
        subtotal=so1_amount,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=so1_amount,
        status="pending",
        refund_status="none",
    )
    db.add(so1)
    db.flush()
    oi1 = OrderItem(
        order_id=order.id,
        seller_order_id=so1.id,
        product_id=prod1.id,
        variant_id=var1.id,
        product_name=prod1.name,
        variant_name=var1.name,
        sku=var1.sku,
        quantity=1,
        unit_price=so1_amount,
        line_total=so1_amount,
    )
    db.add(oi1)
    db.flush()

    res1 = create_reservation_for_order_item(
        db,
        inventory=inv1,
        order_item=oi1,
        marketplace_order_id=order.id,
        seller_order_id=so1.id,
    )
    db.flush()
    seller_orders = [so1]
    invs = [inv1]
    reservations = [res1]
    biz2 = None
    so2 = None
    if multi_seller:
        biz2, st2, prod2, var2, inv2 = _mk_seller(2, seller2_user, so2_amount)
        so2 = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO2-4E-{uid}".upper(),
            business_id=biz2.id,
            store_id=st2.id,
            currency="INR",
            subtotal=so2_amount,
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=so2_amount,
            status="pending",
            refund_status="none",
        )
        db.add(so2)
        db.flush()
        oi2 = OrderItem(
            order_id=order.id,
            seller_order_id=so2.id,
            product_id=prod2.id,
            variant_id=var2.id,
            product_name=prod2.name,
            variant_name=var2.name,
            sku=var2.sku,
            quantity=1,
            unit_price=so2_amount,
            line_total=so2_amount,
        )
        db.add(oi2)
        db.flush()
        res2 = create_reservation_for_order_item(
            db,
            inventory=inv2,
            order_item=oi2,
            marketplace_order_id=order.id,
            seller_order_id=so2.id,
        )
        db.flush()
        seller_orders.append(so2)
        invs.append(inv2)
        reservations.append(res2)

    for inv in invs:
        inv.reserved_quantity = 0 if reservation_released else 1
    for res in reservations:
        if reservation_released:
            res.status = "expired" if expired_reservation else "released"
            res.released_at = datetime.now(timezone.utc)
        if expired_reservation:
            res.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)

    poid = f"order_4e_{uid}"
    orig_pid = f"pay_fail1_{uid}" if orig_payment_id == "DEFAULT" else orig_payment_id
    gpid = f"pay_cap2_{uid}" if conflict_gateway_pid == "DEFAULT" else conflict_gateway_pid
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-4E-{uid}".upper(),
        provider="razorpay",
        provider_order_id=poid,
        provider_payment_id=orig_pid,
        amount=amount,
        currency="INR",
        status="failed",
        failure_reason="Gateway timeout",
        gateway_response={"secret": "MUST_NEVER_EXPOSE"},
    )
    db.add(payment)
    db.flush()

    now_utc = datetime.now(timezone.utc)
    conflict_kwargs: dict = {
        "payment_id": payment.id,
        "order_id": order.id,
        "provider": "razorpay",
        "provider_order_id": poid,
        "gateway_payment_id": gpid,
        "captured_amount": amount,
        "currency": "INR",
        "detected_via": detected_via,
        "gateway_response": gateway_response
        if gateway_response is not None
        else {
            "id": gpid,
            "order_id": poid,
            "amount": int((amount * Decimal("100")).to_integral_value()),
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
            "acquirer_data": {
                "upi_transaction_id": f"UPI-{uid}",
                "secret_token": "DO_NOT_LEAK_TOKEN",
            },
            "razorpay_signature": "sig_SECRET_DO_NOT_EXPOSE",
            "key_secret": "rzp_test_SECRET_CREDENTIAL",
        },
        "status": conflict_status,
        "resolved_at": (
            resolved_at
            or (now_utc if conflict_status != "open" else None)
        ),
    }
    if created_at is not None:
        conflict_kwargs["created_at"] = created_at

    # For recovered status in tests without extra ledger setup, keep FK constraints valid
    conflict = PaymentCaptureConflict(**conflict_kwargs)
    if conflict_status == "refunded":
        r = Refund(
            payment_id=payment.id,
            order_id=order.id,
            refund_number=f"RFD-4E-INIT-{uid}",
            provider="razorpay",
            provider_payment_id=gpid,
            provider_refund_id=f"rfnd_4e_init_{uid}",
            amount=amount,
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processed",
        )
        db.add(r)
        db.flush()
        conflict.recovery_refund_id = r.id
        conflict.resolved_by_user_id = admin_user.id

    if conflict_status == "recovered":
        conflict.resolved_by_user_id = admin_user.id

    db.add(conflict)
    db.flush()

    db.add(
        ReconciliationLog(
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            local_status_before="failed",
            gateway_status="captured",
            local_status_after="failed",
            outcome="mismatch",
            error_message="Orphaned capture detected; secret=SECRET_VALUE_MASKED",
        )
    )
    db.commit()

    return {
        "uid": uid,
        "admin": admin_user,
        "admin_id": admin_user.id,
        "seller": seller_user,
        "seller_id": seller_user.id,
        "seller2": seller2_user,
        "customer_user": customer_user,
        "customer_user_id": customer_user.id,
        "customer": customer,
        "customer_id": customer.id,
        "business1": biz1,
        "business2": biz2,
        "order": order,
        "order_id": order.id,
        "seller_orders": seller_orders,
        "so1_id": so1.id,
        "so2_id": so2.id if so2 else None,
        "invs": invs,
        "reservations": reservations,
        "payment": payment,
        "payment_id": payment.id,
        "provider_order_id": poid,
        "orig_payment_id": orig_pid,
        "gateway_payment_id": gpid,
        "conflict": conflict,
        "conflict_id": conflict.id,
        "amount": amount,
        "amount_paise": int((amount * Decimal("100")).to_integral_value()),
    }


def _gw_captured(
    *,
    gpid: str,
    poid: str,
    amount_paise: int = 150000,
    amount_refunded: int = 0,
    status: str = "captured",
    currency: str = "INR",
) -> dict:
    return {
        "id": gpid,
        "order_id": poid,
        "amount": amount_paise,
        "amount_refunded": amount_refunded,
        "currency": currency,
        "status": status,
        "captured": status == "captured",
        "method": "upi",
    }


def _patch_gw(monkeypatch, attr: str, fn) -> None:
    for mod in (payment_gateway, payment_service, refund_service, capture_conflict_service):
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, fn)


def _auth_headers(user_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(str(user_id))}"}


# =====================================================================
# 1. AUTHORIZATION & OPENAPI QUALITY (Tests 1-5 + OpenAPI checks)
# =====================================================================


def test_admin_conflict_endpoints_authz_and_openapi_contracts(
    client: TestClient, db_session: Session
):
    """Covers tests 1, 2, 3, 4, 5 and Section 12 OpenAPI checks."""
    sd = _seed_conflict_bundle(db_session)
    cid = sd["conflict_id"]

    inactive_admin = User(
        first_name="Inactive",
        last_name="Admin",
        email=f"inactive_adm_{sd['uid']}@example.com",
        password_hash="h",
        is_active=False,
        is_verified=True,
    )
    db_session.add(inactive_admin)
    db_session.flush()
    db_session.add(UserRole(user_id=inactive_admin.id, role="MARKETPLACE_ADMIN"))
    db_session.commit()

    endpoints = [
        ("GET", "/admin/payment-capture-conflicts", None),
        ("GET", f"/admin/payment-capture-conflicts/{cid}", None),
        (
            "POST",
            f"/admin/payment-capture-conflicts/{cid}/recover",
            {"resolution_notes": "Attempt recover", "role": "MARKETPLACE_ADMIN"},
        ),
        (
            "POST",
            f"/admin/payment-capture-conflicts/{cid}/refund",
            {"amount": "1500.00", "resolution_notes": "Attempt refund"},
        ),
        ("GET", f"/admin/payment-capture-conflicts/{cid}/refund", None),
        ("POST", f"/admin/payment-capture-conflicts/{cid}/refund/sync", None),
    ]

    # 1. Unauthenticated -> HTTP 401
    for method, url, body in endpoints:
        resp = client.request(method, url, json=body)
        assert resp.status_code == 401, f"{method} {url} gave {resp.status_code}"

    # 2. Customer, 3. Seller, 4. Inactive admin -> HTTP 403
    for actor_id, label in [
        (sd["customer_user_id"], "customer"),
        (sd["seller_id"], "seller"),
        (inactive_admin.id, "inactive_admin"),
    ]:
        hdrs = _auth_headers(actor_id)
        for method, url, body in endpoints:
            resp = client.request(method, url, json=body, headers=hdrs)
            assert resp.status_code == 403, f"{label} {method} {url} -> {resp.status_code}"

    # 5. Active MARKETPLACE_ADMIN allowed
    adm_hdrs = _auth_headers(sd["admin_id"])
    assert (
        client.get("/admin/payment-capture-conflicts", headers=adm_hdrs).status_code
        == 200
    )
    assert (
        client.get(f"/admin/payment-capture-conflicts/{cid}", headers=adm_hdrs).status_code
        == 200
    )

    # OpenAPI schema & quality assertions
    spec = fastapi_app.openapi()
    paths = spec["paths"]
    expected_paths = {
        "/admin/payment-capture-conflicts": {"get"},
        "/admin/payment-capture-conflicts/{conflict_id}": {"get"},
        "/admin/payment-capture-conflicts/{conflict_id}/recover": {"post"},
        "/admin/payment-capture-conflicts/{conflict_id}/refund": {"get", "post"},
        "/admin/payment-capture-conflicts/{conflict_id}/refund/sync": {"post"},
    }
    op_ids: list[str] = []
    for p, ms in paths.items():
        for m, detail in ms.items():
            if m.lower() in {"get", "post", "put", "patch", "delete"}:
                op_ids.append(detail["operationId"])
    assert len(op_ids) == len(set(op_ids)), "Duplicate OpenAPI operationId found"

    for exp_path, exp_methods in expected_paths.items():
        assert exp_path in paths, f"Missing OpenAPI path: {exp_path}"
        for m in exp_methods:
            op = paths[exp_path][m]
            assert "Marketplace Admin - Payment Capture Conflicts" in op.get("tags", [])
            assert op.get("security"), f"Endpoint {m} {exp_path} must require auth"

    # Confirm refund request schema never accepts arbitrary gateway_payment_id
    refund_schema = spec["components"]["schemas"]["AdminConflictRefundRequest"]
    assert "gateway_payment_id" not in refund_schema["properties"]
    assert refund_schema.get("additionalProperties") is False
    recover_schema = spec["components"]["schemas"]["AdminConflictRecoverRequest"]
    assert "gateway_payment_id" not in recover_schema["properties"]
    assert recover_schema.get("additionalProperties") is False


# =====================================================================
# 2. LISTING, FILTERING, SORTING, N+1, DETAILS & SANITIZATION (6-16, 31)
# =====================================================================


def test_list_and_detail_filters_sorting_n_plus_1_and_sanitization(
    client: TestClient, db_session: Session
):
    """Covers tests 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 31."""
    adm = User(
        first_name="List",
        last_name="Admin",
        email="list_adm_4e@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db_session.add(adm)
    db_session.flush()
    db_session.add(UserRole(user_id=adm.id, role="MARKETPLACE_ADMIN"))
    db_session.commit()
    hdrs = _auth_headers(adm.id)

    t_same = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    t_old = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)

    # Create 6 conflicts across different statuses, sources, amounts, dates, and equal timestamps
    b_list = [
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="open",
            detected_via="webhook",
            amount=Decimal("500.00"),
            created_at=t_same,
        ),
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="open",
            detected_via="reconciliation",
            amount=Decimal("1200.00"),
            created_at=t_same,
        ),
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="recovered",
            detected_via="verification",
            amount=Decimal("900.00"),
            created_at=t_old,
            resolved_at=t_old + timedelta(hours=1),
        ),
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="refunded",
            detected_via="webhook",
            amount=Decimal("2000.00"),
            created_at=t_new,
            resolved_at=t_new + timedelta(hours=1),
        ),
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="open",
            detected_via="verification",
            amount=Decimal("300.00"),
            created_at=t_old + timedelta(days=2),
        ),
        _seed_conflict_bundle(
            db_session,
            admin_user=adm,
            conflict_status="open",
            detected_via="webhook",
            amount=Decimal("750.00"),
            created_at=t_same,
        ),
    ]

    # 6. Pagination
    p1 = client.get(
        "/admin/payment-capture-conflicts",
        params={"page": 1, "page_size": 2},
        headers=hdrs,
    )
    assert p1.status_code == 200
    body1 = p1.json()
    assert body1["total"] == 6
    assert body1["page"] == 1
    assert body1["page_size"] == 2
    assert body1["total_pages"] == 3
    assert len(body1["items"]) == 2

    # 7. Filter by status
    st_open = client.get(
        "/admin/payment-capture-conflicts",
        params={"status": "open"},
        headers=hdrs,
    )
    assert st_open.status_code == 200
    assert st_open.json()["total"] == 4
    assert all(x["status"] == "open" for x in st_open.json()["items"])
    assert (
        client.get(
            "/admin/payment-capture-conflicts",
            params={"status": "bogus"},
            headers=hdrs,
        ).status_code
        == 422
    )

    # 8. Filter by payment_id / order_id / gateway_payment_id
    target = b_list[1]
    for param_name, param_val in [
        ("payment_id", str(target["payment_id"])),
        ("order_id", str(target["order_id"])),
        ("gateway_payment_id", target["gateway_payment_id"]),
    ]:
        f_resp = client.get(
            "/admin/payment-capture-conflicts",
            params={param_name: param_val},
            headers=hdrs,
        )
        assert f_resp.status_code == 200
        assert f_resp.json()["total"] == 1
        assert f_resp.json()["items"][0]["id"] == str(target["conflict_id"])

    # 9. Filter by detected_via
    dv_resp = client.get(
        "/admin/payment-capture-conflicts",
        params={"detected_via": "verification"},
        headers=hdrs,
    )
    assert dv_resp.status_code == 200
    assert dv_resp.json()["total"] == 2
    assert all(x["detected_via"] == "verification" for x in dv_resp.json()["items"])

    # 10. Date filtering (both ISO datetime & date strings, plus inverted range 422)
    df_resp = client.get(
        "/admin/payment-capture-conflicts",
        params={"created_from": "2026-12-09", "created_to": "2026-12-11"},
        headers=hdrs,
    )
    assert df_resp.status_code == 200
    assert df_resp.json()["total"] == 3
    assert (
        client.get(
            "/admin/payment-capture-conflicts",
            params={"created_from": "2026-12-15", "created_to": "2026-12-01"},
            headers=hdrs,
        ).status_code
        == 422
    )

    # 11 & 12. Whitelisted sorting & invalid sorting rejected
    for col in ("created_at", "resolved_at", "status", "captured_amount"):
        s_resp = client.get(
            "/admin/payment-capture-conflicts",
            params={"sort_by": col, "sort_order": "asc"},
            headers=hdrs,
        )
        assert s_resp.status_code == 200
    amt_desc = client.get(
        "/admin/payment-capture-conflicts",
        params={"sort_by": "captured_amount", "sort_order": "desc"},
        headers=hdrs,
    ).json()["items"]
    amounts = [Decimal(x["captured_amount"]) for x in amt_desc]
    assert amounts == sorted(amounts, reverse=True)

    assert (
        client.get(
            "/admin/payment-capture-conflicts",
            params={"sort_by": "gateway_response"},
            headers=hdrs,
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/admin/payment-capture-conflicts",
            params={"sort_order": "sideways"},
            headers=hdrs,
        ).status_code
        == 422
    )

    # 13. Deterministic ID tie-breaking across identical created_at rows
    tie_asc = client.get(
        "/admin/payment-capture-conflicts",
        params={
            "created_from": "2026-12-10T12:00:00Z",
            "created_to": "2026-12-10T12:00:00Z",
            "sort_by": "created_at",
            "sort_order": "asc",
        },
        headers=hdrs,
    ).json()["items"]
    tie_ids = [x["id"] for x in tie_asc]
    expected_tie_ids = sorted(
        [
            str(b_list[0]["conflict_id"]),
            str(b_list[1]["conflict_id"]),
            str(b_list[5]["conflict_id"]),
        ]
    )
    assert tie_ids == expected_tie_ids

    # 14. No N+1 queries on list endpoint (constant query count comparing page_size=1 vs page_size=10)
    def _count_queries(params: dict) -> int:
        stmts: list[str] = []

        def _listener(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                stmts.append(statement)

        event.listen(sqlite_test_engine, "before_cursor_execute", _listener)
        try:
            r = client.get(
                "/admin/payment-capture-conflicts",
                params=params,
                headers=hdrs,
            )
            assert r.status_code == 200
        finally:
            event.remove(sqlite_test_engine, "before_cursor_execute", _listener)
        # Filter out auth dependency SELECT queries? Even total SELECT count stays identical!
        return len(stmts)

    q_one = _count_queries({"page": 1, "page_size": 1})
    q_all = _count_queries({"page": 1, "page_size": 20})
    assert q_one == q_all

    # 15, 16 & 31. Sanitization & complete detail payload
    detail_resp = client.get(
        f"/admin/payment-capture-conflicts/{target['conflict_id']}",
        headers=hdrs,
    )
    assert detail_resp.status_code == 200
    d_json = detail_resp.json()
    raw_dump = json.dumps(d_json) + json.dumps(body1)
    for forbidden in (
        "sig_SECRET_DO_NOT_EXPOSE",
        "rzp_test_SECRET_CREDENTIAL",
        "MUST_NEVER_EXPOSE",
        "DO_NOT_LEAK_TOKEN",
        "SECRET_VALUE_MASKED",
        "gateway_response",
    ):
        assert forbidden not in raw_dump

    assert d_json["gateway_metadata"]["method"] == "upi"
    assert d_json["gateway_metadata"]["acquirer_data"]["upi_transaction_id"].startswith("UPI-")
    assert d_json["payment"]["original_provider_payment_id"] == target["orig_payment_id"]
    assert d_json["order"]["order_number"] == target["order"].order_number
    assert len(d_json["seller_orders"]) == 2
    assert d_json["resolution"]["recovery_eligible"] is True
    assert d_json["resolution"]["refund_eligible"] is True
    assert d_json["resolution"]["eligibility_is_informational"] is True
    assert len(d_json["resolution"]["reconciliation_history"]) >= 1
    assert (
        client.get(
            f"/admin/payment-capture-conflicts/{uuid.uuid4()}",
            headers=hdrs,
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/admin/payment-capture-conflicts/not-a-uuid",
            headers=hdrs,
        ).status_code
        == 422
    )


# =====================================================================
# 3. OPTION A RECOVERY API FLOWS & ERRORS (Tests 17, 18, 19, 20, 32)
# =====================================================================


def test_admin_conflict_recovery_api_success_idempotency_and_errors(
    client: TestClient, db_session: Session, monkeypatch
):
    """Covers tests 17, 18, 19, 20, 32."""
    # 17, 19, 32: Successful Option A recovery + idempotent repeat + audit identity
    sd_ok = _seed_conflict_bundle(db_session, multi_seller=True)
    hdrs = _auth_headers(sd_ok["admin_id"])
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_ok["gateway_payment_id"],
            poid=sd_ok["provider_order_id"],
            amount_paise=sd_ok["amount_paise"],
        ),
    )

    # Validation check: blank resolution_notes -> 422
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ok['conflict_id']}/recover",
            json={"resolution_notes": "   "},
            headers=hdrs,
        ).status_code
        == 422
    )

    rec1 = client.post(
        f"/admin/payment-capture-conflicts/{sd_ok['conflict_id']}/recover",
        json={"resolution_notes": "Customer confirmed, stock available"},
        headers=hdrs,
    )
    assert rec1.status_code == 200
    j1 = rec1.json()
    assert j1["result"] == "recovered"
    assert j1["already_recovered"] is False
    assert j1["conflict_status"] == "recovered"
    assert j1["payment_status"] == "captured"
    assert j1["order_payment_status"] == "paid"
    assert j1["resolved_by_user_id"] == str(sd_ok["admin_id"])
    assert j1["resolution_notes"] == "Customer confirmed, stock available"
    assert j1["reactivated_reservations"] == 2
    assert j1["ledger_entries_posted"] == 4

    # 32. Audit log + original detection metadata preserved + no duplicate ledger
    c_row = db_session.get(PaymentCaptureConflict, sd_ok["conflict_id"])
    assert c_row.detected_via == "webhook"
    assert c_row.resolved_by_user_id == sd_ok["admin_id"]
    logs = (
        db_session.execute(
            select(ReconciliationLog).where(
                ReconciliationLog.entity_type == "payment_capture_conflict",
                ReconciliationLog.entity_id == sd_ok["conflict_id"],
                ReconciliationLog.gateway_status == "admin_recover",
            )
        )
        .scalars()
        .all()
    )
    assert len(logs) == 1
    assert str(sd_ok["admin_id"]) in (logs[0].error_message or "")

    # 19. Idempotent repeat returns HTTP 200 with already_recovered=True and ZERO duplicate ledger rows
    rec2 = client.post(
        f"/admin/payment-capture-conflicts/{sd_ok['conflict_id']}/recover",
        json={"resolution_notes": "Repeated click"},
        headers=hdrs,
    )
    assert rec2.status_code == 200
    assert rec2.json()["already_recovered"] is True
    assert rec2.json()["result"] == "already_recovered"
    assert (
        len(
            db_session.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == sd_ok["payment_id"]
                )
            )
            .scalars()
            .all()
        )
        == 4
    )

    # 18. Recovery eligibility failure (expired reservation) returns HTTP 409
    sd_exp = _seed_conflict_bundle(db_session, expired_reservation=True)
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_exp["gateway_payment_id"],
            poid=sd_exp["provider_order_id"],
            amount_paise=sd_exp["amount_paise"],
        ),
    )
    fail_exp = client.post(
        f"/admin/payment-capture-conflicts/{sd_exp['conflict_id']}/recover",
        json={"resolution_notes": "Try expired recovery"},
        headers=_auth_headers(sd_exp["admin_id"]),
    )
    assert fail_exp.status_code == 409

    # Detail also marks recovery_eligible=False cleanly
    det_exp = client.get(
        f"/admin/payment-capture-conflicts/{sd_exp['conflict_id']}",
        headers=_auth_headers(sd_exp["admin_id"]),
    ).json()
    assert det_exp["resolution"]["recovery_eligible"] is False
    assert det_exp["resolution"]["refund_eligible"] is True

    # 20. Refund-active conflict rejects recovery with HTTP 409
    sd_ref_act = _seed_conflict_bundle(db_session)
    db_session.add(
        Refund(
            payment_id=sd_ref_act["payment_id"],
            order_id=sd_ref_act["order_id"],
            refund_number=f"RFD-ACT-{sd_ref_act['uid']}",
            provider="razorpay",
            provider_payment_id=sd_ref_act["gateway_payment_id"],
            amount=sd_ref_act["amount"],
            commissionable_refund_amount=Decimal("0.00"),
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
            currency="INR",
            status="processing",
        )
    )
    db_session.commit()
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_ref_act["gateway_payment_id"],
            poid=sd_ref_act["provider_order_id"],
            amount_paise=sd_ref_act["amount_paise"],
        ),
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref_act['conflict_id']}/recover",
            json={"resolution_notes": "Should reject due to processing refund"},
            headers=_auth_headers(sd_ref_act["admin_id"]),
        ).status_code
        == 409
    )


# =====================================================================
# 4. OPTION B REFUND, SYNC, ISOLATION & COMPATIBILITY (21-33)
# =====================================================================


def test_admin_conflict_refund_sync_cross_conflict_isolation_and_legacy_compat(
    client: TestClient, db_session: Session, monkeypatch
):
    """Covers tests 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33."""
    # 21, 23, 24, 25, 28, 29: Immediate processed Option B refund
    sd_proc = _seed_conflict_bundle(db_session)
    hdrs_proc = _auth_headers(sd_proc["admin_id"])
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_proc["gateway_payment_id"],
            poid=sd_proc["provider_order_id"],
            amount_paise=sd_proc["amount_paise"],
        ),
    )

    # 28. Reject arbitrary gateway_payment_id or invalid amount
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_proc['conflict_id']}/refund",
            json={
                "amount": "1500.00",
                "resolution_notes": "Reject extra payment id",
                "gateway_payment_id": "pay_arbitrary",
            },
            headers=hdrs_proc,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_proc['conflict_id']}/refund",
            json={"amount": "-5.00", "resolution_notes": "Bad amount"},
            headers=hdrs_proc,
        ).status_code
        == 422
    )

    called_gw_pids: list[str] = []

    def _create_processed(*, payment_id: str, amount: int, refund_number: str, speed: str):
        called_gw_pids.append(payment_id)
        return {
            "id": f"rfnd_4e_{sd_proc['uid']}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
        }

    _patch_gw(monkeypatch, "create_razorpay_refund", _create_processed)

    r_ok = client.post(
        f"/admin/payment-capture-conflicts/{sd_proc['conflict_id']}/refund",
        json={"amount": "1500.00", "resolution_notes": "Refund captured orphan"},
        headers=hdrs_proc,
    )
    assert r_ok.status_code == 200
    j_ok = r_ok.json()
    assert j_ok["refund_status"] == "processed"
    assert j_ok["conflict_status"] == "refunded"
    assert j_ok["resolution_state"] == "refunded"
    assert j_ok["provider_payment_id"] == sd_proc["gateway_payment_id"]
    assert j_ok["resolved_at"] is not None
    assert j_ok["resolved_by_user_id"] == str(sd_proc["admin_id"])
    assert j_ok["resolution_notes"] == "Refund captured orphan"
    assert called_gw_pids == [sd_proc["gateway_payment_id"]]

    # Verify Option B audit log & original conflict detection fields preserved
    c_proc_db = db_session.get(PaymentCaptureConflict, sd_proc["conflict_id"])
    assert c_proc_db.detected_via == "webhook"
    assert c_proc_db.resolved_by_user_id == sd_proc["admin_id"]
    b_logs = (
        db_session.execute(
            select(ReconciliationLog).where(
                ReconciliationLog.entity_type == "payment_capture_conflict",
                ReconciliationLog.entity_id == sd_proc["conflict_id"],
                ReconciliationLog.gateway_status == "admin_refund",
            )
        )
        .scalars()
        .all()
    )
    assert len(b_logs) == 1
    assert str(sd_proc["admin_id"]) in (b_logs[0].error_message or "")

    # 24 & 25. Duplicate refund OR Option A recovery on refunded/recovered conflict rejected 409
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_proc['conflict_id']}/refund",
            json={"amount": "1500.00", "resolution_notes": "Duplicate"},
            headers=hdrs_proc,
        ).status_code
        == 409
    )
    sd_rec_done = _seed_conflict_bundle(db_session, conflict_status="recovered")
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_rec_done['conflict_id']}/refund",
            json={"amount": "1500.00", "resolution_notes": "After recovery"},
            headers=_auth_headers(sd_rec_done["admin_id"]),
        ).status_code
        == 409
    )

    # 29. Customer & seller refund history MUST exclude orphaned capture refunds
    cust_hist = client.get(
        f"/marketplace/orders/{sd_proc['order_id']}/refunds",
        headers=_auth_headers(sd_proc["customer_user_id"]),
    )
    assert cust_hist.status_code == 200
    assert cust_hist.json()["total"] == 0
    sel_hist = client.get(
        f"/businesses/{sd_proc['business1'].id}/refunds",
        headers=_auth_headers(sd_proc["seller_id"]),
    )
    assert sel_hist.status_code == 200
    assert sel_hist.json()["total"] == 0

    # 22 & 26 & 33. Timeout -> HTTP 202 processing (conflict remains open), sync settles -> HTTP 200,
    #               and sibling conflict on same Payment cannot access another conflict's refund (404)
    sd_to = _seed_conflict_bundle(db_session)
    hdrs_to = _auth_headers(sd_to["admin_id"])
    sib_conflict = PaymentCaptureConflict(
        payment_id=sd_to["payment_id"],
        order_id=sd_to["order_id"],
        provider="razorpay",
        provider_order_id=sd_to["provider_order_id"],
        gateway_payment_id=f"pay_sib_4e_{sd_to['uid']}",
        captured_amount=sd_to["amount"],
        currency="INR",
        detected_via="reconciliation",
        status="open",
    )
    db_session.add(sib_conflict)
    db_session.commit()

    # GET refund before any refund created -> 404
    assert (
        client.get(
            f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund",
            headers=hdrs_to,
        ).status_code
        == 404
    )

    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_to["gateway_payment_id"],
            poid=sd_to["provider_order_id"],
            amount_paise=sd_to["amount_paise"],
        ),
    )

    def _timeout_refund(**_):
        raise requests.exceptions.ReadTimeout("Razorpay read timeout")

    _patch_gw(monkeypatch, "create_razorpay_refund", _timeout_refund)

    r_to = client.post(
        f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund",
        json={"amount": "1500.00", "resolution_notes": "Timeout refund test"},
        headers=hdrs_to,
    )
    assert r_to.status_code == 202
    j_to = r_to.json()
    assert j_to["refund_status"] == "processing"
    assert j_to["conflict_status"] == "open"
    assert j_to["resolution_state"] == "open"
    assert j_to["resolved_at"] is None
    refund_num_to = j_to["refund_number"]

    # 33. Sibling conflict cannot view or sync sd_to's refund
    assert (
        client.get(
            f"/admin/payment-capture-conflicts/{sib_conflict.id}/refund",
            headers=hdrs_to,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sib_conflict.id}/refund/sync",
            headers=hdrs_to,
        ).status_code
        == 404
    )

    # 24. Active processing duplicate refund rejected 409
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund",
            json={"amount": "1500.00", "resolution_notes": "Active dup"},
            headers=hdrs_to,
        ).status_code
        == 409
    )

    # 26. GET .../refund + POST .../refund/sync (never resubmits create_razorpay_refund!)
    _patch_gw(
        monkeypatch,
        "create_razorpay_refund",
        lambda **_: (_ for _ in ()).throw(AssertionError("Must never resubmit on sync")),
    )
    assert (
        client.get(
            f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund",
            headers=hdrs_to,
        ).status_code
        == 200
    )

    # First sync while still missing on gateway -> stays 202 processing & conflict open
    _patch_gw(monkeypatch, "fetch_razorpay_payment_refunds", lambda gpid: [])
    sync_wait = client.post(
        f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund/sync",
        headers=hdrs_to,
    )
    assert sync_wait.status_code == 202
    assert sync_wait.json()["refund_status"] == "processing"
    assert sync_wait.json()["conflict_status"] == "open"

    # Second sync recovers missing provider_refund_id using exact gateway_payment_id -> 200 refunded
    seen_sync_pids: list[str] = []

    def _sync_found(gpid: str):
        seen_sync_pids.append(gpid)
        return [
            {
                "id": f"rfnd_rec_{sd_to['uid']}",
                "payment_id": gpid,
                "amount": sd_to["amount_paise"],
                "currency": "INR",
                "receipt": refund_num_to,
                "status": "processed",
            }
        ]

    _patch_gw(monkeypatch, "fetch_razorpay_payment_refunds", _sync_found)
    sync_ok = client.post(
        f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund/sync",
        headers=hdrs_to,
    )
    assert sync_ok.status_code == 200
    assert seen_sync_pids == [sd_to["gateway_payment_id"]]
    assert sync_ok.json()["refund_status"] == "processed"
    assert sync_ok.json()["conflict_status"] == "refunded"
    assert sync_ok.json()["provider_refund_id"] == f"rfnd_rec_{sd_to['uid']}"

    # 27. Failed refund leaves conflict open & allows retry OR Option A recovery
    sd_fail = _seed_conflict_bundle(db_session)
    hdrs_fail = _auth_headers(sd_fail["admin_id"])
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_fail["gateway_payment_id"],
            poid=sd_fail["provider_order_id"],
            amount_paise=sd_fail["amount_paise"],
        ),
    )

    def _bad_gw(**_):
        raise razorpay.errors.BadRequestError("Secret key=rzp_test_ABC declined")

    _patch_gw(monkeypatch, "create_razorpay_refund", _bad_gw)
    r_fail = client.post(
        f"/admin/payment-capture-conflicts/{sd_fail['conflict_id']}/refund",
        json={"amount": "1500.00", "resolution_notes": "Failure keeps open"},
        headers=hdrs_fail,
    )
    assert r_fail.status_code == 502
    assert r_fail.json()["refund_status"] == "failed"
    assert r_fail.json()["conflict_status"] == "open"
    assert "rzp_test_" not in client.get(
        f"/admin/payment-capture-conflicts/{sd_fail['conflict_id']}",
        headers=hdrs_fail,
    ).text

    # 31. Gateway error during pre-check returns safe 502 without leaking credentials
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda *_: (_ for _ in ()).throw(
            razorpay.errors.GatewayError("razorpay_secret=LEAK")
        ),
    )
    gw_err_resp = client.post(
        f"/admin/payment-capture-conflicts/{sd_fail['conflict_id']}/recover",
        json={"resolution_notes": "Safe error check"},
        headers=hdrs_fail,
    )
    assert gw_err_resp.status_code == 502
    assert "LEAK" not in gw_err_resp.text

    # 30. Ordinary admin refund endpoint still works and still excludes orphaned refunds from /admin/refunds
    ord_list = client.get("/admin/refunds", headers=hdrs_proc)
    assert ord_list.status_code == 200
    assert all(
        item["is_orphaned_capture_refund"] is False
        for item in ord_list.json()["items"]
    )


# =====================================================================
# 5. POSTGRESQL HTTP API CONCURRENCY & ROLLBACK (Tests 34, 35, 36)
# =====================================================================


def test_pg_admin_conflict_api_concurrency_and_rollback(
    pg_isolated_session_factory, monkeypatch
):
    """Covers tests 34, 35, and 36 using real PostgreSQL and HTTP TestClient."""
    _, PgSession = pg_isolated_session_factory
    with PgSession() as s_seed:
        sd_race = _seed_conflict_bundle(s_seed, multi_seller=True)
        sd_dup = _seed_conflict_bundle(s_seed, multi_seller=False)
        sd_rb = _seed_conflict_bundle(s_seed, multi_seller=False)
        adm_id = sd_race["admin_id"]
        race_cid = sd_race["conflict_id"]
        race_pid = sd_race["payment_id"]
        race_oid = sd_race["order_id"]
        race_gpid = sd_race["gateway_payment_id"]
        race_poid = sd_race["provider_order_id"]
        dup_cid = sd_dup["conflict_id"]
        dup_pid = sd_dup["payment_id"]
        dup_gpid = sd_dup["gateway_payment_id"]
        dup_poid = sd_dup["provider_order_id"]
        rb_cid = sd_rb["conflict_id"]
        rb_pid = sd_rb["payment_id"]
        rb_oid = sd_rb["order_id"]
        rb_gpid = sd_rb["gateway_payment_id"]
        rb_poid = sd_rb["provider_order_id"]

    gw_map = {
        race_gpid: _gw_captured(gpid=race_gpid, poid=race_poid),
        dup_gpid: _gw_captured(gpid=dup_gpid, poid=dup_poid),
        rb_gpid: _gw_captured(gpid=rb_gpid, poid=rb_poid),
    }
    _patch_gw(monkeypatch, "fetch_razorpay_payment", lambda gpid: gw_map[gpid])

    hdrs = _auth_headers(adm_id)

    def _override_pg():
        with PgSession() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_pg
    try:
        with TestClient(fastapi_app, raise_server_exceptions=False) as pg_client:
            # 34. Concurrent POST /recover and POST /refund on same conflict cannot both succeed
            gw_calls = {"race": 0, "dup": 0}
            gw_lock = threading.Lock()

            def _pg_create_refund(*, payment_id: str, amount: int, refund_number: str, speed: str):
                with gw_lock:
                    if payment_id == race_gpid:
                        gw_calls["race"] += 1
                    elif payment_id == dup_gpid:
                        gw_calls["dup"] += 1
                return {
                    "id": f"rfnd_pg_{uuid.uuid4().hex[:10]}",
                    "payment_id": payment_id,
                    "amount": amount,
                    "currency": "INR",
                    "receipt": refund_number,
                    "status": "processed",
                }

            _patch_gw(monkeypatch, "create_razorpay_refund", _pg_create_refund)

            b34 = threading.Barrier(2, timeout=10)

            def _post_recover():
                b34.wait()
                return pg_client.post(
                    f"/admin/payment-capture-conflicts/{race_cid}/recover",
                    json={"resolution_notes": "Concurrent recover"},
                    headers=hdrs,
                )

            def _post_refund():
                b34.wait()
                return pg_client.post(
                    f"/admin/payment-capture-conflicts/{race_cid}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Concurrent refund"},
                    headers=hdrs,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_rec = pool.submit(_post_recover)
                f_ref = pool.submit(_post_refund)
                r_rec = f_rec.result(timeout=20)
                r_ref = f_ref.result(timeout=20)

            assert sorted([r_rec.status_code, r_ref.status_code]) == [200, 409]

            # 35. Concurrent duplicate POST /refund creates at most one refund
            b35 = threading.Barrier(2, timeout=10)

            def _post_dup_refund():
                b35.wait()
                return pg_client.post(
                    f"/admin/payment-capture-conflicts/{dup_cid}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Concurrent dup refund"},
                    headers=hdrs,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                fd1 = pool.submit(_post_dup_refund)
                fd2 = pool.submit(_post_dup_refund)
                d1 = fd1.result(timeout=20)
                d2 = fd2.result(timeout=20)

            assert sorted([d1.status_code, d2.status_code]) == [200, 409]
            assert gw_calls["dup"] == 1

            # 36. Forced internal failure during recovery rolls back atomically with HTTP 500 & zero partial rows
            orig_rec_log = payment_service.create_reconciliation_log
            monkeypatch.setattr(
                payment_service,
                "create_reconciliation_log",
                lambda **_: (_ for _ in ()).throw(
                    RuntimeError("Internal SQL traceback secret_password=XYZ")
                ),
            )
            try:
                rb_resp = pg_client.post(
                    f"/admin/payment-capture-conflicts/{rb_cid}/recover",
                    json={"resolution_notes": "Trigger rollback"},
                    headers=hdrs,
                )
                assert rb_resp.status_code == 500
                assert "secret_password" not in rb_resp.text
                assert "Traceback" not in rb_resp.text
            finally:
                monkeypatch.setattr(
                    payment_service, "create_reconciliation_log", orig_rec_log
                )
    finally:
        fastapi_app.dependency_overrides.clear()

    # Independent PG verification of final state across 34, 35, and 36
    with PgSession() as ver:
        # 34 outcome: either cleanly recovered OR cleanly refunded
        c_race = ver.get(PaymentCaptureConflict, race_cid)
        p_race = ver.get(Payment, race_pid)
        o_race = ver.get(Order, race_oid)
        refs_race = (
            ver.execute(select(Refund).where(Refund.payment_id == race_pid))
            .scalars()
            .all()
        )
        ledger_race = (
            ver.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.payment_id == race_pid
                )
            )
            .scalars()
            .all()
        )
        if c_race.status == "recovered":
            assert p_race.status == "captured"
            assert o_race.payment_status == "paid"
            assert refs_race == []
            assert len(ledger_race) == 4
        else:
            assert c_race.status == "refunded"
            assert p_race.status == "failed"
            assert o_race.payment_status == "unpaid"
            assert len(refs_race) == 1
            assert ledger_race == []

        # 35 outcome: single orphaned refund & refunded conflict
        dup_refs = (
            ver.execute(select(Refund).where(Refund.payment_id == dup_pid))
            .scalars()
            .all()
        )
        assert len(dup_refs) == 1
        c_dup = ver.get(PaymentCaptureConflict, dup_cid)
        assert c_dup.status == "refunded"
        assert c_dup.recovery_refund_id == dup_refs[0].id

        # 36 outcome: zero partial conflict, payment, order, inventory, ledger, or audit writes
        c_rb = ver.get(PaymentCaptureConflict, rb_cid)
        assert c_rb.status == "open"
        assert c_rb.resolved_at is None
        assert c_rb.resolved_by_user_id is None
        assert ver.get(Payment, rb_pid).status == "failed"
        assert ver.get(Order, rb_oid).payment_status == "unpaid"
        assert (
            ver.execute(
                select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == rb_pid)
            )
            .scalars()
            .all()
            == []
        )
        assert (
            ver.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == rb_cid,
                )
            )
            .scalars()
            .all()
            == []
        )


# =====================================================================
# 6. ADMINISTRATIVE AUDIT LOGGING, IDEMPOTENCY & DURABILITY (4D-4e AUDIT)
# =====================================================================


def test_admin_conflict_audit_outcomes_idempotency_distinct_admins_and_sanitization(
    client: TestClient, db_session: Session, monkeypatch
):
    """
    Covers audit scenarios 1-9 and 14 across HTTP endpoints:
      - Recovery success & idempotent repeat (1 'recovered' row)
      - Rejected recovery (multiple distinct admins & sanitized error classes)
      - Initiated (pending) vs Processed vs Timeout vs Definitive failure vs Retry refund
      - Sync processing -> processed, failed sync, error sync, duplicate sync idempotency
      - Sanitization of JWTs, Razorpay keys, secrets, passwords, and tracebacks
    """
    admin1 = User(
        first_name="Audit",
        last_name="One",
        email="aud1_4e@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    admin2 = User(
        first_name="Audit",
        last_name="Two",
        email="aud2_4e@example.com",
        password_hash="h",
        is_active=True,
        is_verified=True,
    )
    db_session.add_all([admin1, admin2])
    db_session.flush()
    db_session.add_all(
        [
            UserRole(user_id=admin1.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=admin2.id, role="MARKETPLACE_ADMIN"),
        ]
    )
    db_session.commit()
    hdr1 = _auth_headers(admin1.id)
    hdr2 = _auth_headers(admin2.id)

    def _conflict_logs(cid: uuid.UUID) -> list[ReconciliationLog]:
        return (
            db_session.execute(
                select(ReconciliationLog)
                .where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == cid,
                )
                .order_by(ReconciliationLog.created_at.asc(), ReconciliationLog.id.asc())
            )
            .scalars()
            .all()
        )

    # 1 & 8 & 9 & 14: Successful recovery, repeated idempotency, sensitive data sanitization
    sd_rec = _seed_conflict_bundle(db_session, admin_user=admin1, multi_seller=False)
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_rec["gateway_payment_id"],
            poid=sd_rec["provider_order_id"],
            amount_paise=sd_rec["amount_paise"],
        ),
    )
    secret_notes = (
        "Recover token=secret_tok eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig "
        "rzp_test_PRIVATE password=badpass ok"
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_rec['conflict_id']}/recover",
            json={"resolution_notes": secret_notes},
            headers=hdr1,
        ).status_code
        == 200
    )
    # Repeated recovery by admin1 and admin2 -> no duplicate 'recovered' audit records
    for hdr in (hdr1, hdr2):
        assert (
            client.post(
                f"/admin/payment-capture-conflicts/{sd_rec['conflict_id']}/recover",
                json={"resolution_notes": "Idempotent replay"},
                headers=hdr,
            ).status_code
            == 200
        )

    rec_logs = _conflict_logs(sd_rec["conflict_id"])
    assert len(rec_logs) == 1
    assert rec_logs[0].gateway_status == "admin_recover"
    assert rec_logs[0].outcome == "recovered"
    assert rec_logs[0].local_status_before == "open"
    assert rec_logs[0].local_status_after == "recovered"
    msg_rec = rec_logs[0].error_message or ""
    assert str(admin1.id) in msg_rec
    for leak in ("secret_tok", "eyJhbGciOi", "rzp_test_PRIVATE", "badpass"):
        assert leak not in msg_rec
    det_rec = client.get(
        f"/admin/payment-capture-conflicts/{sd_rec['conflict_id']}",
        headers=hdr1,
    ).text
    for leak in ("secret_tok", "eyJhbGciOi", "rzp_test_PRIVATE", "badpass"):
        assert leak not in det_rec

    # 2 & 9: Rejected recoveries by distinct admins produce distinct audit rows with error classification
    sd_rej = _seed_conflict_bundle(
        db_session, admin_user=admin1, expired_reservation=True
    )
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_rej["gateway_payment_id"],
            poid=sd_rej["provider_order_id"],
            amount_paise=sd_rej["amount_paise"],
        ),
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_rej['conflict_id']}/recover",
            json={"resolution_notes": "Admin1 attempt"},
            headers=hdr1,
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_rej['conflict_id']}/recover",
            json={"resolution_notes": "Admin2 attempt"},
            headers=hdr2,
        ).status_code
        == 409
    )
    rej_logs = _conflict_logs(sd_rej["conflict_id"])
    assert len(rej_logs) == 2
    assert all(log.outcome == "recovery_rejected" for log in rej_logs)
    assert all("ReservationRecoveryError" in (log.error_message or "") for log in rej_logs)
    assert str(admin1.id) in (rej_logs[0].error_message or "")
    assert str(admin2.id) in (rej_logs[1].error_message or "")
    c_rej = db_session.get(PaymentCaptureConflict, sd_rej["conflict_id"])
    assert c_rej.status == "open"
    assert c_rej.detected_via == "webhook"

    # 3, 4, 8, 9: Definitive failure followed by initiated (pending) retry + duplicate initiation rejected
    sd_ref = _seed_conflict_bundle(db_session, admin_user=admin1)
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_ref["gateway_payment_id"],
            poid=sd_ref["provider_order_id"],
            amount_paise=sd_ref["amount_paise"],
        ),
    )

    def _fail_gw(**_):
        raise razorpay.errors.BadRequestError("Bank error")

    _patch_gw(monkeypatch, "create_razorpay_refund", _fail_gw)
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund",
            json={"amount": "1500.00", "resolution_notes": "First failed refund"},
            headers=hdr1,
        ).status_code
        == 502
    )

    def _pending_gw(*, payment_id: str, amount: int, refund_number: str, speed: str):
        return {
            "id": f"rfnd_pend_{sd_ref['uid']}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "pending",
        }

    _patch_gw(monkeypatch, "create_razorpay_refund", _pending_gw)
    r_pend = client.post(
        f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund",
        json={"amount": "1500.00", "resolution_notes": "Retry by admin2"},
        headers=hdr2,
    )
    assert r_pend.status_code == 202
    pend_ref_id = r_pend.json()["refund_id"]

    # Duplicate POST /refund while processing -> 409; MUST NOT create another 'admin_refund_initiated'
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund",
            json={"amount": "1500.00", "resolution_notes": "Duplicate init"},
            headers=hdr2,
        ).status_code
        == 409
    )

    ref_logs = _conflict_logs(sd_ref["conflict_id"])
    assert [l.outcome for l in ref_logs] == [
        "admin_refund_failed",
        "admin_refund_initiated",
        "admin_refund_rejected",
    ]
    assert [l.outcome for l in ref_logs].count("admin_refund_initiated") == 1
    assert str(admin1.id) in (ref_logs[0].error_message or "")
    assert str(admin2.id) in (ref_logs[1].error_message or "")
    assert f"refund_id={pend_ref_id}" in (ref_logs[1].error_message or "")

    # 6 & 7 & 8: Sync processing -> error sync -> processed sync -> duplicate processed sync
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda gw_id: {
            "id": gw_id,
            "payment_id": sd_ref["gateway_payment_id"],
            "amount": sd_ref["amount_paise"],
            "currency": "INR",
            "status": "pending",
        },
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund/sync",
            headers=hdr1,
        ).status_code
        == 202
    )
    # Sync gateway error audited as admin_sync_error
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda gw_id: (_ for _ in ()).throw(
            razorpay.errors.GatewayError("Timeout during sync")
        ),
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund/sync",
            headers=hdr1,
        ).status_code
        == 502
    )
    # Sync processed -> duplicate sync calls create at most one 'admin_sync_processed'
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda gw_id: {
            "id": gw_id,
            "payment_id": sd_ref["gateway_payment_id"],
            "amount": sd_ref["amount_paise"],
            "currency": "INR",
            "status": "processed",
        },
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund/sync",
            headers=hdr1,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/admin/payment-capture-conflicts/{sd_ref['conflict_id']}/refund/sync",
            headers=hdr2,
        ).status_code
        == 200
    )

    all_ref_logs = _conflict_logs(sd_ref["conflict_id"])
    outcomes = [l.outcome for l in all_ref_logs]
    assert outcomes.count("admin_sync_processing") == 1
    assert outcomes.count("admin_sync_error") == 1
    assert outcomes.count("admin_sync_processed") == 1

    # 5: Ambiguous refund timeout -> distinct 'admin_refund_timeout' outcome
    sd_to = _seed_conflict_bundle(db_session, admin_user=admin1)
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(
            gpid=sd_to["gateway_payment_id"],
            poid=sd_to["provider_order_id"],
            amount_paise=sd_to["amount_paise"],
        ),
    )

    def _timeout_gw(**_):
        raise requests.exceptions.ReadTimeout("Gateway timeout")

    _patch_gw(monkeypatch, "create_razorpay_refund", _timeout_gw)
    r_to = client.post(
        f"/admin/payment-capture-conflicts/{sd_to['conflict_id']}/refund",
        json={"amount": "1500.00", "resolution_notes": "Timeout audit test"},
        headers=hdr1,
    )
    assert r_to.status_code == 202
    to_logs = _conflict_logs(sd_to["conflict_id"])
    assert len(to_logs) == 1
    assert to_logs[0].outcome == "admin_refund_timeout"
    assert f"refund_id={r_to.json()['refund_id']}" in (to_logs[0].error_message or "")

    # 7b: Sync discovering definitive gateway 'failed' refund -> 'admin_sync_failed'
    sd_sf = _seed_conflict_bundle(db_session, admin_user=admin1)
    r_sf = Refund(
        payment_id=sd_sf["payment_id"],
        order_id=sd_sf["order_id"],
        refund_number=f"RFD-SF-{sd_sf['uid']}",
        provider="razorpay",
        provider_payment_id=sd_sf["gateway_payment_id"],
        provider_refund_id=f"rfnd_sf_{sd_sf['uid']}",
        amount=sd_sf["amount"],
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processing",
    )
    db_session.add(r_sf)
    db_session.commit()
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda gw_id: {
            "id": gw_id,
            "payment_id": sd_sf["gateway_payment_id"],
            "amount": sd_sf["amount_paise"],
            "currency": "INR",
            "status": "failed",
        },
    )
    sf_resp = client.post(
        f"/admin/payment-capture-conflicts/{sd_sf['conflict_id']}/refund/sync",
        headers=hdr1,
    )
    assert sf_resp.status_code == 502
    assert sf_resp.json()["refund_status"] == "failed"
    assert sf_resp.json()["conflict_status"] == "open"
    sf_logs = _conflict_logs(sd_sf["conflict_id"])
    assert len(sf_logs) == 1
    assert sf_logs[0].outcome == "admin_sync_failed"
    assert "GatewayRefundFailed" in (sf_logs[0].error_message or "")


def test_pg_admin_conflict_audit_durability_failures_and_idempotent_retry(
    pg_isolated_session_factory, monkeypatch, caplog
):
    """
    Covers durability & PostgreSQL transaction-boundary requirements 10, 11, 12, 13, 15:
      - Audit write failure AFTER successful recovery preserves financial/order/inventory/ledger state
        and emits structured error log + metric without rolling back recovery.
      - Audit write failure AFTER refund initiation (202) and AFTER immediate processed refund (200)
        preserves committed Refund and Conflict state without misrepresenting financial outcome.
      - Idempotent replay / concurrent audit retry reconstructs missing audit entry exactly once.
    """
    import logging
    from app.core.metrics import admin_conflict_audit_failures_total
    from app.services.capture_conflict_service import retry_admin_conflict_audit

    _, PgSession = pg_isolated_session_factory
    with PgSession() as s_seed:
        sd_a = _seed_conflict_bundle(s_seed, multi_seller=False)
        sd_b_init = _seed_conflict_bundle(s_seed, multi_seller=False)
        sd_b_proc = _seed_conflict_bundle(s_seed, multi_seller=False)
        adm_id = sd_a["admin_id"]
        a_cid, a_pid, a_oid, a_gpid, a_poid = (
            sd_a["conflict_id"],
            sd_a["payment_id"],
            sd_a["order_id"],
            sd_a["gateway_payment_id"],
            sd_a["provider_order_id"],
        )
        bi_cid, bi_pid, bi_gpid, bi_poid = (
            sd_b_init["conflict_id"],
            sd_b_init["payment_id"],
            sd_b_init["gateway_payment_id"],
            sd_b_init["provider_order_id"],
        )
        bp_cid, bp_pid, bp_gpid, bp_poid = (
            sd_b_proc["conflict_id"],
            sd_b_proc["payment_id"],
            sd_b_proc["gateway_payment_id"],
            sd_b_proc["provider_order_id"],
        )

    gw_map = {
        a_gpid: _gw_captured(gpid=a_gpid, poid=a_poid),
        bi_gpid: _gw_captured(gpid=bi_gpid, poid=bi_poid),
        bp_gpid: _gw_captured(gpid=bp_gpid, poid=bp_poid),
    }
    _patch_gw(monkeypatch, "fetch_razorpay_payment", lambda gpid: gw_map[gpid])

    def _refund_dispatch(*, payment_id: str, amount: int, refund_number: str, speed: str):
        if payment_id == bi_gpid:
            return {
                "id": f"rfnd_aud_pend_{bi_gpid[-6:]}",
                "payment_id": payment_id,
                "amount": amount,
                "currency": "INR",
                "receipt": refund_number,
                "status": "pending",
            }
        return {
            "id": f"rfnd_aud_proc_{bp_gpid[-6:]}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
        }

    _patch_gw(monkeypatch, "create_razorpay_refund", _refund_dispatch)
    hdrs = _auth_headers(adm_id)

    def _override_pg():
        with PgSession() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_pg
    orig_audit_fn = capture_conflict_service.record_admin_conflict_action_audit
    captured_reconstructions: list[dict] = []
    real_safe = capture_conflict_service._record_audit_safely

    def _capturing_safe(db, **kwargs):
        res_payload = real_safe(db, **kwargs)
        captured_reconstructions.append(res_payload)
        return res_payload

    try:
        # Force secondary audit DB write failure AFTER committed financial transactions
        monkeypatch.setattr(
            capture_conflict_service,
            "record_admin_conflict_action_audit",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("Simulated audit write failure")
            ),
        )
        monkeypatch.setattr(
            capture_conflict_service, "_record_audit_safely", _capturing_safe
        )

        rec_fail_before = admin_conflict_audit_failures_total.get(action="admin_recover")
        ref_fail_before = admin_conflict_audit_failures_total.get(action="admin_refund")

        with caplog.at_level(logging.ERROR, logger="app.services.capture_conflict_service"):
            with TestClient(fastapi_app) as pg_client:
                # 10 & 15: Audit failure after successful Option A recovery still returns 200
                r10 = pg_client.post(
                    f"/admin/payment-capture-conflicts/{a_cid}/recover",
                    json={"resolution_notes": "Recover despite audit outage"},
                    headers=hdrs,
                )
                assert r10.status_code == 200
                assert r10.json()["conflict_status"] == "recovered"

                # 11 & 15: Audit failure after refund initiation still returns 202
                r11 = pg_client.post(
                    f"/admin/payment-capture-conflicts/{bi_cid}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Init despite audit outage"},
                    headers=hdrs,
                )
                assert r11.status_code == 202
                assert r11.json()["refund_status"] == "processing"

                # 12 & 15: Audit failure after processed refund still returns 200 refunded
                r12 = pg_client.post(
                    f"/admin/payment-capture-conflicts/{bp_cid}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Processed despite audit outage"},
                    headers=hdrs,
                )
                assert r12.status_code == 200
                assert r12.json()["refund_status"] == "processed"
                assert r12.json()["conflict_status"] == "refunded"
    finally:
        fastapi_app.dependency_overrides.clear()
        monkeypatch.setattr(
            capture_conflict_service, "record_admin_conflict_action_audit", orig_audit_fn
        )

    assert admin_conflict_audit_failures_total.get(action="admin_recover") >= rec_fail_before + 1
    assert admin_conflict_audit_failures_total.get(action="admin_refund") >= ref_fail_before + 2
    assert len(captured_reconstructions) == 3
    err_records = [r for r in caplog.records if "audit persistence failed" in r.message.lower()]
    assert len(err_records) == 3
    for rec in err_records:
        ctx = getattr(rec, "audit_reconstruction", {})
        assert ctx.get("admin_user_id") == str(adm_id)
        assert ctx.get("audit_key") or ctx.get("idempotency_key")

    # 15. Independent verification: financial state in PostgreSQL remained 100% intact
    with PgSession() as ver:
        assert ver.get(PaymentCaptureConflict, a_cid).status == "recovered"
        assert ver.get(Payment, a_pid).status == "captured"
        assert ver.get(Order, a_oid).payment_status == "paid"
        assert len(
            ver.execute(
                select(SellerLedgerEntry).where(SellerLedgerEntry.payment_id == a_pid)
            )
            .scalars()
            .all()
        ) == 2

        bi_refs = (
            ver.execute(select(Refund).where(Refund.payment_id == bi_pid))
            .scalars()
            .all()
        )
        assert len(bi_refs) == 1 and bi_refs[0].status == "processing"
        assert ver.get(PaymentCaptureConflict, bi_cid).status == "open"

        bp_refs = (
            ver.execute(select(Refund).where(Refund.payment_id == bp_pid))
            .scalars()
            .all()
        )
        assert len(bp_refs) == 1 and bp_refs[0].status == "processed"
        assert ver.get(PaymentCaptureConflict, bp_cid).status == "refunded"

        # Before retry, missing admin action logs do not exist yet
        assert (
            ver.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == a_cid,
                    ReconciliationLog.gateway_status == "admin_recover",
                )
            )
            .scalars()
            .all()
            == []
        )

    # 13. Concurrent retry_admin_conflict_audit reconstructs each missing audit entry ONCE (no duplicates!)
    b_retry = threading.Barrier(2, timeout=10)

    def _run_concurrent_retry(payload: dict) -> bool:
        s = PgSession()
        try:
            b_retry.wait()
            return retry_admin_conflict_audit(s, payload)
        finally:
            s.close()

    for recon_payload in captured_reconstructions:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_concurrent_retry, recon_payload)
            f2 = pool.submit(_run_concurrent_retry, recon_payload)
            outcomes = sorted([f1.result(timeout=20), f2.result(timeout=20)])
        assert outcomes == [False, True]

    # Also repeat POST /recover once more via HTTP -> still creates zero duplicate 'recovered' rows
    def _override_pg_2():
        with PgSession() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_pg_2
    try:
        with TestClient(fastapi_app) as pg_client2:
            assert (
                pg_client2.post(
                    f"/admin/payment-capture-conflicts/{a_cid}/recover",
                    json={"resolution_notes": "Late replay after retry"},
                    headers=hdrs,
                ).status_code
                == 200
            )
    finally:
        fastapi_app.dependency_overrides.clear()

    with PgSession() as ver2:
        a_logs = (
            ver2.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == a_cid,
                    ReconciliationLog.gateway_status == "admin_recover",
                )
            )
            .scalars()
            .all()
        )
        assert len(a_logs) == 1 and a_logs[0].outcome == "recovered"

        bi_logs = (
            ver2.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == bi_cid,
                    ReconciliationLog.gateway_status == "admin_refund",
                )
            )
            .scalars()
            .all()
        )
        assert len(bi_logs) == 1 and bi_logs[0].outcome == "admin_refund_initiated"

        bp_logs = (
            ver2.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == bp_cid,
                    ReconciliationLog.gateway_status == "admin_refund",
                )
            )
            .scalars()
            .all()
        )
        assert len(bp_logs) == 1 and bp_logs[0].outcome == "admin_refund_processed"


def _make_alembic_cfg_4e() -> "AlembicConfig":
    from pathlib import Path
    from alembic.config import Config as AlembicConfig

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = AlembicConfig()
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(backend_dir))
    return cfg


def test_postgres_migration_8_admin_audit_outbox_upgrade_downgrade_and_constraints(
    monkeypatch,
):
    """
    Verifies Migration 8 (`l9a0b1c2d3e4`) on an isolated disposable PostgreSQL DB:
      - Columns, unique constraint, check constraints, and indexes exist on head.
      - PostgreSQL rejects invalid action_type, negative attempt_count, and duplicate idempotency_key.
      - Downgrade refuses cleanly while admin_audit_outbox holds rows (no silent data loss).
      - Downgrade drops table/indexes when empty, and re-upgrade restores full schema cleanly.
    """
    from alembic import command
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import IntegrityError
    from app.core.config import settings
    from app.models.admin_audit_outbox import AdminAuditOutbox
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as (pg_engine, PgSession):
        isolated_url = pg_engine.url.render_as_string(hide_password=False)
        monkeypatch.setattr(settings, "DATABASE_URL", isolated_url)
        alembic_cfg = _make_alembic_cfg_4e()

        insp = inspect(pg_engine)
        assert "admin_audit_outbox" in insp.get_table_names()
        cols = {c["name"]: c for c in insp.get_columns("admin_audit_outbox")}
        assert {
            "id",
            "idempotency_key",
            "admin_user_id",
            "conflict_id",
            "refund_id",
            "provider",
            "action_type",
            "previous_status",
            "resulting_status",
            "outcome",
            "error_classification",
            "resolution_notes",
            "occurred_at",
            "created_at",
            "delivered_at",
            "attempt_count",
            "last_error",
        }.issubset(set(cols.keys()))
        checks = {c["name"] for c in insp.get_check_constraints("admin_audit_outbox")}
        assert {
            "ck_admin_audit_outbox_attempt_count_non_negative",
            "ck_admin_audit_outbox_action_type_valid",
        }.issubset(checks)
        uniques = {u["name"] for u in insp.get_unique_constraints("admin_audit_outbox")}
        assert "uq_admin_audit_outbox_idempotency_key" in uniques
        indexes = {i["name"] for i in insp.get_indexes("admin_audit_outbox")}
        assert {
            "ix_admin_audit_outbox_pending",
            "ix_admin_audit_outbox_conflict_created",
        }.issubset(indexes)

        with PgSession() as s:
            sd = _seed_conflict_bundle(s, multi_seller=False)
            cid = sd["conflict_id"]
            aid = sd["admin_id"]

            # Invalid action_type rejected by DB constraint
            bad_action = AdminAuditOutbox(
                idempotency_key=f"bad-act-{uuid.uuid4()}",
                admin_user_id=aid,
                conflict_id=cid,
                provider="razorpay",
                action_type="bogus_action",
                outcome="recovered",
                occurred_at=datetime.now(timezone.utc),
            )
            s.add(bad_action)
            with pytest.raises(IntegrityError):
                s.flush()
            s.rollback()

            # Negative attempt_count rejected by DB constraint
            bad_attempts = AdminAuditOutbox(
                idempotency_key=f"bad-cnt-{uuid.uuid4()}",
                admin_user_id=aid,
                conflict_id=cid,
                provider="razorpay",
                action_type="admin_recover",
                outcome="recovered",
                attempt_count=-1,
                occurred_at=datetime.now(timezone.utc),
            )
            s.add(bad_attempts)
            with pytest.raises(IntegrityError):
                s.flush()
            s.rollback()

            # Valid row + duplicate idempotency_key rejection
            shared_key = f"mig8-dup-{uuid.uuid4()}"
            s.add(
                AdminAuditOutbox(
                    idempotency_key=shared_key,
                    admin_user_id=aid,
                    conflict_id=cid,
                    provider="razorpay",
                    action_type="admin_recover",
                    outcome="recovered",
                    occurred_at=datetime.now(timezone.utc),
                )
            )
            s.commit()

            s.add(
                AdminAuditOutbox(
                    idempotency_key=shared_key,
                    admin_user_id=aid,
                    conflict_id=cid,
                    provider="razorpay",
                    action_type="admin_recover",
                    outcome="recovered",
                    occurred_at=datetime.now(timezone.utc),
                )
            )
            with pytest.raises(IntegrityError):
                s.flush()
            s.rollback()

        # Non-empty admin_audit_outbox refuses downgrade rather than dropping data
        with pytest.raises(RuntimeError, match="Cannot downgrade l9a0b1c2d3e4"):
            command.downgrade(alembic_cfg, "k8f9a0b1c2d3")

        with PgSession() as s_del:
            s_del.execute(text("DELETE FROM admin_audit_outbox"))
            s_del.commit()

        # Empty table cleanly downgrades and re-upgrades
        command.downgrade(alembic_cfg, "k8f9a0b1c2d3")
        assert "admin_audit_outbox" not in inspect(pg_engine).get_table_names()

        command.upgrade(alembic_cfg, "l9a0b1c2d3e4")
        insp_re = inspect(pg_engine)
        assert "admin_audit_outbox" in insp_re.get_table_names()
        assert {
            u["name"] for u in insp_re.get_unique_constraints("admin_audit_outbox")
        } >= {"uq_admin_audit_outbox_idempotency_key"}


def test_pg_durable_outbox_crash_restart_all_outcomes_monitoring_and_metrics(
    pg_isolated_session_factory, monkeypatch
):
    """
    End-to-end PostgreSQL crash/restart durability proof covering ALL 11 admin conflict audit outcomes:
      - recovered, recovery_rejected (x2 distinct admins), admin_refund_rejected,
        admin_refund_initiated, admin_refund_timeout, admin_refund_failed, admin_refund_processed,
        admin_sync_processing, admin_sync_error, admin_sync_failed, admin_sync_processed.
      - Forces secondary ReconciliationLog delivery failure on every operation (zero ReconciliationLog written).
      - Confirms AdminAuditOutbox rows survive process restart WITHOUT any in-memory payload passing.
      - Verifies /monitoring/reconciliation and /metrics reflect pending & failed audit delivery backlog.
      - Runs reconciliation_worker.run_reconciliation_cycle after restart; confirms all 11 outcome classes
        are reconstructed into ReconciliationLog with exact actor/outcome metadata while financial state
        remains 100% untouched.
    """
    from sqlalchemy import func
    from app.models.admin_audit_outbox import AdminAuditOutbox
    from app.services.reconciliation_worker import run_reconciliation_cycle

    _, PgSession = pg_isolated_session_factory

    with PgSession() as s_seed:
        sd_rec = _seed_conflict_bundle(s_seed, multi_seller=False)
        admin1 = sd_rec["admin"]
        admin2 = User(
            first_name="Admin",
            last_name="Second",
            email=f"conf_adm2_{uuid.uuid4().hex[:8]}@example.com",
            password_hash="h",
            is_active=True,
        )
        s_seed.add(admin2)
        s_seed.flush()
        s_seed.add(UserRole(user_id=admin2.id, role="MARKETPLACE_ADMIN"))
        s_seed.commit()
        admin1_id = admin1.id
        admin2_id = admin2.id

        # Recovery rejected (stock_on_hand lowered to 0 after reservation release -> RecoveryEligibilityError)
        sd_rec_rej = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False, stock_on_hand=10
        )
        for inv in sd_rec_rej["invs"]:
            inv_row = s_seed.get(Inventory, inv.id)
            inv_row.quantity_on_hand = 0
        s_seed.commit()
        # Refund rejected before Refund creation (excessive amount > 1500.00)
        sd_ref_rej = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False
        )
        # Refund outcomes: initiated, timeout, failed, processed
        sd_ref_init = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False
        )
        sd_ref_to = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False
        )
        sd_ref_fail = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False
        )
        sd_ref_proc = _seed_conflict_bundle(
            s_seed, admin_user=admin1, multi_seller=False
        )
        # Sync outcomes: processing, error, failed, processed
        sd_sp = _seed_conflict_bundle(s_seed, admin_user=admin1, multi_seller=False)
        sd_se = _seed_conflict_bundle(s_seed, admin_user=admin1, multi_seller=False)
        sd_sf = _seed_conflict_bundle(s_seed, admin_user=admin1, multi_seller=False)
        sd_sok = _seed_conflict_bundle(s_seed, admin_user=admin1, multi_seller=False)

        sync_refunds: dict[str, str] = {}
        for label, bundle, prid in (
            ("proc", sd_sp, f"rfnd_sp_{sd_sp['uid']}"),
            ("err", sd_se, f"rfnd_se_{sd_se['uid']}"),
            ("fail", sd_sf, f"rfnd_sf_{sd_sf['uid']}"),
            ("ok", sd_sok, f"rfnd_sok_{sd_sok['uid']}"),
        ):
            r = Refund(
                payment_id=bundle["payment_id"],
                order_id=bundle["order_id"],
                refund_number=f"RFD-SY-{label.upper()}-{bundle['uid']}",
                provider="razorpay",
                provider_payment_id=bundle["gateway_payment_id"],
                provider_refund_id=prid,
                amount=Decimal("1500.00"),
                commissionable_refund_amount=Decimal("0.00"),
                currency="INR",
                status="processing",
                initiated_by_user_id=admin1_id,
                refund_type="orphaned_capture",
                is_orphaned_capture_refund=True,
            )
            s_seed.add(r)
            s_seed.flush()
            sync_refunds[label] = prid
        s_seed.commit()

        ids = {
            "rec": sd_rec["conflict_id"],
            "rec_pay": sd_rec["payment_id"],
            "rec_rej": sd_rec_rej["conflict_id"],
            "ref_rej": sd_ref_rej["conflict_id"],
            "ref_init": sd_ref_init["conflict_id"],
            "ref_to": sd_ref_to["conflict_id"],
            "ref_fail": sd_ref_fail["conflict_id"],
            "ref_proc": sd_ref_proc["conflict_id"],
            "sp": sd_sp["conflict_id"],
            "se": sd_se["conflict_id"],
            "sf": sd_sf["conflict_id"],
            "sok": sd_sok["conflict_id"],
        }
        gw_pay_map = {
            b["gateway_payment_id"]: _gw_captured(
                gpid=b["gateway_payment_id"], poid=b["provider_order_id"]
            )
            for b in (
                sd_rec,
                sd_rec_rej,
                sd_ref_rej,
                sd_ref_init,
                sd_ref_to,
                sd_ref_fail,
                sd_ref_proc,
            )
        }
        ref_init_gpid = sd_ref_init["gateway_payment_id"]
        ref_to_gpid = sd_ref_to["gateway_payment_id"]
        ref_fail_gpid = sd_ref_fail["gateway_payment_id"]
        sync_gp_by_prid = {
            sync_refunds["proc"]: sd_sp["gateway_payment_id"],
            sync_refunds["err"]: sd_se["gateway_payment_id"],
            sync_refunds["fail"]: sd_sf["gateway_payment_id"],
            sync_refunds["ok"]: sd_sok["gateway_payment_id"],
        }

    _patch_gw(monkeypatch, "fetch_razorpay_payment", lambda gpid: gw_pay_map[gpid])

    def _mock_create_refund(*, payment_id: str, amount: int, refund_number: str, speed: str):
        if payment_id == ref_init_gpid:
            return {
                "id": f"rfnd_init_{ref_init_gpid[-6:]}",
                "payment_id": payment_id,
                "amount": amount,
                "currency": "INR",
                "receipt": refund_number,
                "status": "pending",
            }
        if payment_id == ref_to_gpid:
            raise TimeoutError("Simulated gateway read timeout")
        if payment_id == ref_fail_gpid:
            raise razorpay.errors.BadRequestError("Simulated provider rejection")
        return {
            "id": f"rfnd_proc_{payment_id[-6:]}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "receipt": refund_number,
            "status": "processed",
        }

    _patch_gw(monkeypatch, "create_razorpay_refund", _mock_create_refund)

    def _mock_fetch_refund(prid: str):
        if prid == sync_refunds["err"]:
            raise razorpay.errors.GatewayError("Simulated transient gateway sync outage")
        status_val = {
            sync_refunds["proc"]: "pending",
            sync_refunds["fail"]: "failed",
            sync_refunds["ok"]: "processed",
        }[prid]
        return {
            "id": prid,
            "payment_id": sync_gp_by_prid[prid],
            "amount": 150000,
            "currency": "INR",
            "status": status_val,
        }

    _patch_gw(monkeypatch, "fetch_razorpay_refund", _mock_fetch_refund)

    hdr1 = _auth_headers(admin1_id)
    hdr2 = _auth_headers(admin2_id)
    orig_record_fn = capture_conflict_service.record_admin_conflict_action_audit

    def _override_pg():
        with PgSession() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_pg
    test_cids = [v for k, v in ids.items() if k != "rec_pay"]
    try:
        with TestClient(fastapi_app) as pg_client:
            base_mon = pg_client.get("/monitoring/reconciliation", headers=hdr1).json()
            base_pending = base_mon["pending_admin_audits"]
            base_failed = base_mon["failed_admin_audit_deliveries"]
            base_delivered = base_mon["delivered_admin_audits"]

            # Simulate secondary ReconciliationLog audit writes failing across ALL 11 outcomes
            monkeypatch.setattr(
                capture_conflict_service,
                "record_admin_conflict_action_audit",
                lambda *args, **kwargs: (_ for _ in ()).throw(
                    RuntimeError("Simulated persistent ReconciliationLog outage")
                ),
            )
            # 1. recovered
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['rec']}/recover",
                    json={"resolution_notes": "Recover outbox 1"},
                    headers=hdr1,
                ).status_code
                == 200
            )
            # 2. recovery_rejected by Admin 1 and Admin 2
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['rec_rej']}/recover",
                    json={"resolution_notes": "Admin1 rejected attempt"},
                    headers=hdr1,
                ).status_code
                == 409
            )
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['rec_rej']}/recover",
                    json={"resolution_notes": "Admin2 rejected attempt"},
                    headers=hdr2,
                ).status_code
                == 409
            )
            # 3. admin_refund_rejected before Refund creation
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['ref_rej']}/refund",
                    json={"amount": "9999.00", "resolution_notes": "Too large"},
                    headers=hdr1,
                ).status_code
                == 422
            )
            # 4. admin_refund_initiated (202)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['ref_init']}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Init outbox"},
                    headers=hdr1,
                ).status_code
                == 202
            )
            # 5. admin_refund_timeout (202)
            r_to = pg_client.post(
                f"/admin/payment-capture-conflicts/{ids['ref_to']}/refund",
                json={"amount": "1500.00", "resolution_notes": "Timeout outbox"},
                headers=hdr1,
            )
            assert r_to.status_code == 202
            assert r_to.json()["refund_status"] == "processing"
            assert r_to.json()["provider_refund_id"] is None
            # 6. admin_refund_failed (502)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['ref_fail']}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Fail outbox"},
                    headers=hdr1,
                ).status_code
                == 502
            )
            # 7. admin_refund_processed (200)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['ref_proc']}/refund",
                    json={"amount": "1500.00", "resolution_notes": "Processed outbox"},
                    headers=hdr1,
                ).status_code
                == 200
            )
            # 8. admin_sync_processing (202)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['sp']}/refund/sync",
                    headers=hdr1,
                ).status_code
                == 202
            )
            # 9. admin_sync_error (502)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['se']}/refund/sync",
                    headers=hdr1,
                ).status_code
                == 502
            )
            # 10. admin_sync_failed (502)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['sf']}/refund/sync",
                    headers=hdr1,
                ).status_code
                == 502
            )
            # 11. admin_sync_processed (200)
            assert (
                pg_client.post(
                    f"/admin/payment-capture-conflicts/{ids['sok']}/refund/sync",
                    headers=hdr1,
                ).status_code
                == 200
            )

            # Monitoring endpoint & /metrics report durable pending + failed audit backlog
            mon_before = pg_client.get(
                "/monitoring/reconciliation", headers=hdr1
            )
            assert mon_before.status_code == 200
            m_data = mon_before.json()
            assert m_data["pending_admin_audits"] == base_pending + 12
            assert m_data["failed_admin_audit_deliveries"] == base_failed + 12
            assert m_data["delivered_admin_audits"] == base_delivered

            met_before = pg_client.get("/metrics", headers=hdr1)
            assert met_before.status_code == 200
            assert f"admin_audit_outbox_pending {float(base_pending + 12)}" in met_before.text
            assert (
                f"admin_audit_outbox_failed_deliveries {float(base_failed + 12)}"
                in met_before.text
            )

        # Pre-restart check in independent session: 0 admin ReconciliationLog rows, 12 undelivered outbox rows
        admin_gw_actions = ("admin_recover", "admin_refund", "admin_refund_sync")
        with PgSession() as ver_pre:
            pre_recon_count = ver_pre.execute(
                select(func.count(ReconciliationLog.id)).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id.in_(test_cids),
                    ReconciliationLog.gateway_status.in_(admin_gw_actions),
                )
            ).scalar_one()
            assert pre_recon_count == 0
            outbox_rows = (
                ver_pre.execute(
                    select(AdminAuditOutbox).where(
                        AdminAuditOutbox.conflict_id.in_(test_cids)
                    )
                )
                .scalars()
                .all()
            )
            assert len(outbox_rows) == 12
            assert all(row.delivered_at is None for row in outbox_rows)
            assert all(row.attempt_count >= 1 and row.last_error for row in outbox_rows)

        # Simulate full process restart: restore normal DB audit writer, mock external gateway unchanged,
        # pass ZERO in-memory dicts, and run reconciliation_worker cycle using fresh PgSession!
        monkeypatch.setattr(
            capture_conflict_service,
            "record_admin_conflict_action_audit",
            orig_record_fn,
        )
        # Prevent external payment/refund recon from calling gateway during worker cycle
        monkeypatch.setattr(
            "app.services.reconciliation_worker.run_reconciliation",
            lambda db, **kwargs: {
                "payments": {"checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0},
                "refunds": {"checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0},
            },
        )

        cycle_summary = run_reconciliation_cycle(
            session_factory=PgSession,
            lock_id=77441122,
        )
        assert cycle_summary["admin_audit_outbox"]["scanned"] == 12
        assert cycle_summary["admin_audit_outbox"]["delivered"] == 12
        assert cycle_summary["admin_audit_outbox"]["failed"] == 0

        # Monitoring & /metrics reflect drained backlog after restart recovery
        with TestClient(fastapi_app) as pg_client_after:
            mon_after = pg_client_after.get("/monitoring/reconciliation", headers=hdr1)
            assert mon_after.status_code == 200
            assert mon_after.json()["pending_admin_audits"] == 0
            assert mon_after.json()["failed_admin_audit_deliveries"] == 0
            assert mon_after.json()["delivered_admin_audits"] == base_delivered + 12

            met_after = pg_client_after.get("/metrics", headers=hdr1)
            assert met_after.status_code == 200
            assert "admin_audit_outbox_pending 0.0" in met_after.text
            assert "admin_audit_outbox_failed_deliveries 0.0" in met_after.text
    finally:
        fastapi_app.dependency_overrides.clear()
        monkeypatch.setattr(
            capture_conflict_service,
            "record_admin_conflict_action_audit",
            orig_record_fn,
        )

    # Independent verification of all 11 reconstructed outcome categories + financial immutability
    with PgSession() as ver_post:
        post_logs = (
            ver_post.execute(
                select(ReconciliationLog).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id.in_(test_cids),
                    ReconciliationLog.gateway_status.in_(admin_gw_actions),
                )
            )
            .scalars()
            .all()
        )
        assert len(post_logs) == 12
        by_cid: dict[uuid.UUID, list[ReconciliationLog]] = {}
        for lg in post_logs:
            by_cid.setdefault(lg.entity_id, []).append(lg)

        assert by_cid[ids["rec"]][0].outcome == "recovered"
        rej_logs = by_cid[ids["rec_rej"]]
        assert len(rej_logs) == 2
        assert all(l.outcome == "recovery_rejected" for l in rej_logs)
        assert any(str(admin1_id) in (l.error_message or "") for l in rej_logs)
        assert any(str(admin2_id) in (l.error_message or "") for l in rej_logs)

        assert by_cid[ids["ref_rej"]][0].outcome == "admin_refund_rejected"
        assert by_cid[ids["ref_init"]][0].outcome == "admin_refund_initiated"
        assert by_cid[ids["ref_to"]][0].outcome == "admin_refund_timeout"
        assert by_cid[ids["ref_fail"]][0].outcome == "admin_refund_failed"
        assert by_cid[ids["ref_proc"]][0].outcome == "admin_refund_processed"
        assert by_cid[ids["sp"]][0].outcome == "admin_sync_processing"
        assert by_cid[ids["se"]][0].outcome == "admin_sync_error"
        assert by_cid[ids["sf"]][0].outcome == "admin_sync_failed"
        assert by_cid[ids["sok"]][0].outcome == "admin_sync_processed"

        # Confirm AdminAuditOutbox marked delivered and financial records unaffected by recovery
        outbox_post = (
            ver_post.execute(
                select(AdminAuditOutbox).where(
                    AdminAuditOutbox.conflict_id.in_(test_cids)
                )
            )
            .scalars()
            .all()
        )
        assert len(outbox_post) == 12
        assert all(o.delivered_at is not None and o.last_error is None for o in outbox_post)
        assert ver_post.get(PaymentCaptureConflict, ids["rec"]).status == "recovered"
        assert ver_post.get(PaymentCaptureConflict, ids["rec_rej"]).status == "open"
        assert ver_post.get(PaymentCaptureConflict, ids["ref_rej"]).status == "open"
        assert ver_post.get(PaymentCaptureConflict, ids["ref_proc"]).status == "refunded"
        assert ver_post.get(PaymentCaptureConflict, ids["sok"]).status == "refunded"
        # Option A recovery posted ledger entries once only; retry didn't alter them
        assert (
            ver_post.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.payment_id == ids["rec_pay"]
                )
            ).scalar_one()
            == 2
        )


def test_pg_admin_audit_outbox_concurrent_delivery_and_tx_rollback_atomicity(
    pg_isolated_session_factory, monkeypatch
):
    """
    Verifies:
      - Concurrent deliver_admin_audit_outbox_event workers racing on the same pending outbox entry
        acquire canonical row locks without deadlock and create at most one ReconciliationLog row.
      - An unhandled failure inside Option A's on_before_commit hook rolls back ALL financial,
        inventory, ledger, AND AdminAuditOutbox changes atomically (0 orphan outbox rows).
    """
    from sqlalchemy import func
    from app.models.admin_audit_outbox import AdminAuditOutbox
    from app.services.capture_conflict_service import deliver_admin_audit_outbox_event
    from app.services.payment_service import recover_payment_capture_conflict

    _, PgSession = pg_isolated_session_factory
    with PgSession() as s_seed:
        sd = _seed_conflict_bundle(s_seed, multi_seller=False)
        sd_rb = _seed_conflict_bundle(s_seed, multi_seller=False)
        cid = sd["conflict_id"]
        rb_cid = sd_rb["conflict_id"]
        rb_pid = sd_rb["payment_id"]
        rb_oid = sd_rb["order_id"]
        adm_id = sd["admin_id"]

        outbox = AdminAuditOutbox(
            idempotency_key=f"recover:recovered:{cid}",
            admin_user_id=adm_id,
            conflict_id=cid,
            provider="razorpay",
            action_type="admin_recover",
            previous_status="open",
            resulting_status="recovered",
            outcome="recovered",
            resolution_notes="Concurrent delivery test",
            occurred_at=datetime.now(timezone.utc),
        )
        s_seed.add(outbox)
        s_seed.commit()
        outbox_id = outbox.id

    barrier = threading.Barrier(2, timeout=10)

    def _deliver_worker() -> bool:
        s = PgSession()
        try:
            barrier.wait()
            return deliver_admin_audit_outbox_event(s, outbox_id=outbox_id)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_deliver_worker)
        f2 = pool.submit(_deliver_worker)
        res = sorted([f1.result(timeout=20), f2.result(timeout=20)])
    assert res == [False, True]

    with PgSession() as ver:
        assert (
            ver.execute(
                select(func.count(ReconciliationLog.id)).where(
                    ReconciliationLog.entity_type == "payment_capture_conflict",
                    ReconciliationLog.entity_id == cid,
                )
            ).scalar_one()
            == 1
        )
        refreshed_outbox = ver.get(AdminAuditOutbox, outbox_id)
        assert refreshed_outbox is not None and refreshed_outbox.delivered_at is not None

    # Unhandled failure in Option A on_before_commit rolls back financial + outbox atomically
    _patch_gw(
        monkeypatch,
        "fetch_razorpay_payment",
        lambda gpid: _gw_captured(gpid=gpid, poid=sd_rb["provider_order_id"]),
    )
    with PgSession() as s_rb:
        admin_user = s_rb.get(User, adm_id)

        def _failing_hook(_db, _res):
            raise RuntimeError("Simulated crash before TX commit")

        with pytest.raises(RuntimeError, match="Simulated crash before TX commit"):
            recover_payment_capture_conflict(
                s_rb,
                conflict_id=rb_cid,
                actor_user=admin_user,
                resolution_notes="Must roll back completely",
                on_before_commit=_failing_hook,
            )

    with PgSession() as ver_rb:
        assert ver_rb.get(PaymentCaptureConflict, rb_cid).status == "open"
        assert ver_rb.get(Payment, rb_pid).status == "failed"
        assert ver_rb.get(Order, rb_oid).payment_status != "paid"
        assert (
            ver_rb.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.payment_id == rb_pid
                )
            ).scalar_one()
            == 0
        )
        assert (
            ver_rb.execute(
                select(func.count(AdminAuditOutbox.id)).where(
                    AdminAuditOutbox.conflict_id == rb_cid
                )
            ).scalar_one()
            == 0
        )
