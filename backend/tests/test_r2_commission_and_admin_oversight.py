from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect, select, text

from app.core.config import settings
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_media import ProductMedia
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.models.user_role import UserRole
from app.services.commission_service import (
    resolve_effective_commission_rate,
    snapshot_seller_order_commission,
)
from tests.pg_isolation import ephemeral_pg_session_factory

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_SEED_RULE_ID = uuid.UUID("00000000-0000-4000-8000-00000000c001")


def _make_inactive_admin(db_session, create_user):
    user = create_user(is_active=False)
    db_session.add(UserRole(user_id=user.id, role="MARKETPLACE_ADMIN"))
    db_session.commit()
    db_session.refresh(user)
    return user


def _make_customer_user(db_session, create_user):
    user = create_user()
    db_session.add(UserRole(user_id=user.id, role="CUSTOMER"))
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_marketplace_order_graph(
    db_session,
    *,
    business,
    store,
    variant,
    customer: Customer | None = None,
    order_number: str | None = None,
    status: str = "confirmed",
    payment_status: str = "paid",
    refund_status: str = "none",
    subtotal: Decimal = Decimal("1000.00"),
    shipping_fee: Decimal = Decimal("50.00"),
    discount_amount: Decimal = Decimal("0.00"),
    commission_rate: Decimal = Decimal("0.1000"),
    commission_amount: Decimal = Decimal("100.00"),
    gateway_fee_amount: Decimal = Decimal("20.00"),
    net_seller_amount: Decimal = Decimal("930.00"),
    with_payment_and_refund: bool = False,
):
    exp = datetime.now(timezone.utc) + timedelta(days=7)
    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id if customer else None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=exp,
    )
    db_session.add(cart)
    db_session.flush()

    total = subtotal + shipping_fee - discount_amount
    order = Order(
        order_number=order_number or f"ORD-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id if customer else None,
        customer_name="Ada Lovelace",
        customer_email="ada@example.com",
        customer_phone="+919876543210",
        shipping_address={
            "address_line_1": "42 Secret Lane",
            "city": "Bengaluru",
            "state": "KA",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=subtotal,
        shipping_fee=shipping_fee,
        discount_amount=discount_amount,
        total_amount=total,
        status=status,
        payment_status=payment_status,
        refund_status=refund_status,
    )
    db_session.add(order)
    db_session.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:8].upper()}",
        business_id=business.id,
        store_id=store.id,
        currency="INR",
        subtotal=subtotal,
        shipping_fee=shipping_fee,
        discount_amount=discount_amount,
        total_amount=total,
        commission_rate=commission_rate,
        commission_amount=commission_amount,
        gateway_fee_amount=gateway_fee_amount,
        net_seller_amount=net_seller_amount,
        status=status,
        refund_status=refund_status,
    )
    db_session.add(so)
    db_session.flush()

    item = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=variant.product_id,
        variant_id=variant.id,
        product_name="Sample Product",
        variant_name=variant.name,
        sku=variant.sku,
        quantity=1,
        unit_price=subtotal,
        line_total=subtotal,
    )
    db_session.add(item)

    payment = None
    refund = None
    if with_payment_and_refund:
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=f"order_{uuid.uuid4().hex[:10]}",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:10]}",
            amount=total,
            currency="INR",
            status="captured",
            payment_method="upi",
            gateway_response={"secret_internal": "do-not-expose"},
        )
        db_session.add(payment)
        db_session.flush()

        refund = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so.id,
            refund_number=f"REF-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            status="processed",
            refund_type="cancellation",
            is_orphaned_capture_refund=False,
            commissionable_refund_amount=Decimal("100.00"),
        )
        db_session.add(refund)

    db_session.commit()
    db_session.refresh(order)
    db_session.refresh(so)
    return order, so, payment, refund


# ---------------------------------------------------------------------------
# 1. Commission Rule Management APIs & Historical Snapshot Safety
# ---------------------------------------------------------------------------


def test_commission_rule_admin_auth_guards(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
):
    seller = create_user()
    create_business_with_membership(user=seller, role="owner", approval_status="approved")
    customer = _make_customer_user(db_session, create_user)
    inactive_admin = _make_inactive_admin(db_session, create_user)
    admin = create_marketplace_admin()

    # Unauthenticated -> 401
    assert client.get("/admin/commission-rules").status_code == 401
    # Non-admin / inactive admin -> 403
    for blocked in (seller, customer, inactive_admin):
        assert (
            client.get("/admin/commission-rules", headers=auth_headers(blocked)).status_code
            == 403
        )
        assert (
            client.post(
                "/admin/commission-rules",
                json={"rate": "0.1200"},
                headers=auth_headers(blocked),
            ).status_code
            == 403
        )

    # Missing default returns 404 safely
    missing_default = client.get(
        "/admin/commission-rules/default", headers=auth_headers(admin)
    )
    assert missing_default.status_code == 404


def test_commission_rule_crud_validation_activation_and_snapshot_preservation(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    admin = create_marketplace_admin()
    seller = create_user()
    biz, _ = create_business_with_membership(
        user=seller, role="owner", approval_status="approved"
    )
    assert biz.default_commission_rate is None
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("1000.00"), status="active")

    # Reject invalid rates (float, out-of-range, >4 dp, blank, extra role field)
    for bad_payload in [
        {"rate": 0.12},  # raw JSON float rejected
        {"rate": "1.0001"},
        {"rate": "-0.01"},
        {"rate": "0.12345"},
        {"rate": "   "},
        {"rate": "0.10", "role": "MARKETPLACE_ADMIN"},
    ]:
        resp = client.post(
            "/admin/commission-rules",
            json=bad_payload,
            headers=auth_headers(admin),
        )
        assert resp.status_code == 422, f"Expected 422 for {bad_payload}, got {resp.status_code}"

    # Create active platform default 10%
    def_1 = client.post(
        "/admin/commission-rules",
        json={"business_id": None, "rate": "0.1000", "is_active": True},
        headers=auth_headers(admin),
    )
    assert def_1.status_code == 201
    def_1_id = def_1.json()["id"]
    assert def_1.json()["scope"] == "default"
    assert Decimal(def_1.json()["rate"]) == Decimal("0.1000")

    # Approved seller without Business.default_commission_rate resolves platform default cleanly
    assert resolve_effective_commission_rate(db_session, biz.id) == Decimal("0.1000")

    # Block deactivating the sole active platform default
    assert (
        client.post(
            f"/admin/commission-rules/{def_1_id}/deactivate",
            headers=auth_headers(admin),
        ).status_code
        == 409
    )

    # Create inactive default 15% -> active default remains 10%
    def_2 = client.post(
        "/admin/commission-rules",
        json={"business_id": None, "rate": "0.1500", "is_active": False},
        headers=auth_headers(admin),
    )
    assert def_2.status_code == 201
    def_2_id = def_2.json()["id"]
    assert (
        Decimal(
            client.get(
                "/admin/commission-rules/default", headers=auth_headers(admin)
            ).json()["rate"]
        )
        == Decimal("0.1000")
    )

    # Snapshot a historical SellerOrder under 10% default
    _, so_hist, _, _ = _create_marketplace_order_graph(
        db_session,
        business=biz,
        store=store,
        variant=variant,
        commission_rate=Decimal("0.0000"),
        commission_amount=Decimal("0.00"),
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=Decimal("0.00"),
    )
    snapshot_seller_order_commission(db_session, so_hist)
    db_session.commit()
    assert so_hist.commission_rate == Decimal("0.1000")
    assert so_hist.commission_amount == Decimal("100.00")

    # Activate def_2 -> atomically supersedes def_1 (only one active default!)
    act = client.post(
        f"/admin/commission-rules/{def_2_id}/activate",
        headers=auth_headers(admin),
    )
    assert act.status_code == 200
    assert act.json()["is_active"] is True
    assert resolve_effective_commission_rate(db_session, biz.id) == Decimal("0.1500")

    # Historical SellerOrder snapshot MUST stay at 10%
    db_session.refresh(so_hist)
    assert so_hist.commission_rate == Decimal("0.1000")
    assert so_hist.commission_amount == Decimal("100.00")

    # Seller-specific override unknown business -> 404
    assert (
        client.post(
            "/admin/commission-rules",
            json={"business_id": str(uuid.uuid4()), "rate": "0.0800", "is_active": False},
            headers=auth_headers(admin),
        ).status_code
        == 404
    )

    # Create seller override 7.5% -> takes precedence over platform default
    ovr = client.post(
        "/admin/commission-rules",
        json={"business_id": str(biz.id), "rate": "0.0750", "is_active": True},
        headers=auth_headers(admin),
    )
    assert ovr.status_code == 201
    ovr_id = ovr.json()["id"]
    assert resolve_effective_commission_rate(db_session, biz.id) == Decimal("0.0750")

    # Update override rate to 6.0%
    upd = client.patch(
        f"/admin/commission-rules/{ovr_id}",
        json={"rate": "0.0600"},
        headers=auth_headers(admin),
    )
    assert upd.status_code == 200
    assert Decimal(upd.json()["rate"]) == Decimal("0.0600")
    assert resolve_effective_commission_rate(db_session, biz.id) == Decimal("0.0600")

    # Deactivate override -> falls back to active platform default 15%
    deact = client.post(
        f"/admin/commission-rules/{ovr_id}/deactivate",
        headers=auth_headers(admin),
    )
    assert deact.status_code == 200
    assert deact.json()["is_active"] is False
    assert resolve_effective_commission_rate(db_session, biz.id) == Decimal("0.1500")

    # List filtering and pagination
    listed = client.get(
        "/admin/commission-rules?scope=default&is_active=true&page=1&page_size=10",
        headers=auth_headers(admin),
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == def_2_id


# ---------------------------------------------------------------------------
# 2. SellerOrder Financial Breakdown & Cross-Seller / Customer Isolation
# ---------------------------------------------------------------------------


def test_seller_order_financial_breakdown_and_customer_isolation(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    seller_a = create_user()
    seller_b = create_user()
    buyer_user = _make_customer_user(db_session, create_user)

    biz_a, _ = create_business_with_membership(user=seller_a, role="owner")
    biz_b, _ = create_business_with_membership(user=seller_b, role="owner")
    store_a = create_store(business=biz_a)
    prod_a = create_product(business=biz_a, store=store_a, status="active")
    var_a = create_variant(product=prod_a, price=Decimal("1000.00"), status="active")

    customer = Customer(
        business_id=None,
        user_id=buyer_user.id,
        first_name="Ada",
        last_name="Lovelace",
        email="ada@example.com",
        status="active",
    )
    db_session.add(customer)
    db_session.commit()

    order, so_a, _, _ = _create_marketplace_order_graph(
        db_session,
        business=biz_a,
        store=store_a,
        variant=var_a,
        customer=customer,
        commission_rate=Decimal("0.1250"),
        commission_amount=Decimal("125.00"),
        gateway_fee_amount=Decimal("21.50"),
        net_seller_amount=Decimal("903.50"),
    )

    # Seller A sees exact Decimal financial breakdown on list and detail
    detail = client.get(
        f"/businesses/{biz_a.id}/seller-orders/{so_a.id}",
        headers=auth_headers(seller_a),
    )
    assert detail.status_code == 200
    d = detail.json()
    assert Decimal(d["commission_rate"]) == Decimal("0.1250")
    assert Decimal(d["commission_amount"]) == Decimal("125.00")
    assert Decimal(d["gateway_fee_amount"]) == Decimal("21.50")
    assert Decimal(d["net_seller_amount"]) == Decimal("903.50")

    listed = client.get(
        f"/businesses/{biz_a.id}/seller-orders",
        headers=auth_headers(seller_a),
    )
    assert listed.status_code == 200
    assert Decimal(listed.json()["items"][0]["net_seller_amount"]) == Decimal("903.50")

    # Cross-seller access blocked
    assert (
        client.get(
            f"/businesses/{biz_b.id}/seller-orders/{so_a.id}",
            headers=auth_headers(seller_b),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/businesses/{biz_a.id}/seller-orders/{so_a.id}",
            headers=auth_headers(seller_b),
        ).status_code
        == 403
    )

    # Customer-facing parent order response MUST NOT leak commission/fee/net payout
    cust_order = client.get(
        f"/marketplace/orders/{order.id}",
        headers=auth_headers(buyer_user),
    )
    assert cust_order.status_code == 200
    so_public = cust_order.json()["seller_orders"][0]
    for hidden_key in (
        "commission_rate",
        "commission_amount",
        "gateway_fee_amount",
        "net_seller_amount",
    ):
        assert hidden_key not in so_public


# ---------------------------------------------------------------------------
# 3. Admin Order Oversight (Read-Only)
# ---------------------------------------------------------------------------


def test_admin_order_oversight_filtering_detail_and_privacy(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    admin = create_marketplace_admin()
    seller = create_user()
    inactive_admin = _make_inactive_admin(db_session, create_user)
    biz, _ = create_business_with_membership(user=seller, role="owner", name="Acme Shop")
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("1000.00"), status="active")

    # Marketplace order
    order_1, so_1, payment_1, refund_1 = _create_marketplace_order_graph(
        db_session,
        business=biz,
        store=store,
        variant=variant,
        order_number="ORD-MKT-1001",
        status="confirmed",
        payment_status="paid",
        refund_status="partially_refunded",
        with_payment_and_refund=True,
    )
    # Legacy single-business order MUST be excluded from admin marketplace order oversight
    legacy_cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db_session.add(legacy_cart)
    db_session.flush()
    legacy_order = Order(
        order_number="ORD-LEG-9999",
        business_id=biz.id,
        store_id=store.id,
        cart_id=legacy_cart.id,
        customer_name="Legacy",
        customer_email="legacy@example.com",
        customer_phone="+919999999999",
        shipping_address={"city": "Delhi", "state": "DL", "country_code": "IN"},
        currency="INR",
        subtotal=Decimal("100.00"),
        total_amount=Decimal("100.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add(legacy_order)
    db_session.commit()

    # Auth guards
    assert client.get("/admin/orders", headers=auth_headers(seller)).status_code == 403
    assert client.get("/admin/orders", headers=auth_headers(inactive_admin)).status_code == 403

    # List & filter
    listed = client.get(
        "/admin/orders?status=confirmed&payment_status=paid&order_number=mkt-1001",
        headers=auth_headers(admin),
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    row = body["items"][0]
    assert row["order_number"] == "ORD-MKT-1001"
    assert row["seller_order_count"] == 1
    assert "customer_email" not in row
    assert "customer_phone" not in row
    assert "shipping_address" not in row

    # Detail view includes SellerOrder financial breakdown, payments & refunds, minimized PII
    detail = client.get(
        f"/admin/orders/{order_1.id}",
        headers=auth_headers(admin),
    )
    assert detail.status_code == 200
    d = detail.json()
    assert d["shipping_city"] == "Bengaluru"
    assert "customer_email" not in d
    assert "customer_phone" not in d
    assert "shipping_address" not in d
    assert d["seller_orders"][0]["id"] == str(so_1.id)
    assert d["seller_orders"][0]["business_name"] == "Acme Shop"
    assert Decimal(d["seller_orders"][0]["net_seller_amount"]) == Decimal("930.00")
    assert d["payments"][0]["id"] == str(payment_1.id)
    assert "gateway_response" not in d["payments"][0]
    assert d["refunds"][0]["id"] == str(refund_1.id)

    # Legacy order is 404 on admin marketplace order endpoint
    assert (
        client.get(f"/admin/orders/{legacy_order.id}", headers=auth_headers(admin)).status_code
        == 404
    )
    # Read-only: no mutation route
    assert client.delete(f"/admin/orders/{order_1.id}", headers=auth_headers(admin)).status_code == 405


# ---------------------------------------------------------------------------
# 4. Admin Product Moderation
# ---------------------------------------------------------------------------


def test_admin_product_moderation_delist_restore_and_visibility(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    admin = create_marketplace_admin()
    seller = create_user()
    biz, _ = create_business_with_membership(
        user=seller, role="owner", approval_status="approved"
    )
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active", name="Moderated Lamp")
    variant = create_variant(product=product, price=Decimal("799.00"), status="active")
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.add(
        ProductMedia(
            product_id=product.id,
            image_url="https://cdn.example.com/lamp.jpg",
            position=0,
            is_primary=True,
        )
    )
    deleted_product = create_product(business=biz, store=store, status="inactive", name="Old")
    db_session.commit()

    # Non-admin blocked
    assert client.get("/admin/products", headers=auth_headers(seller)).status_code == 403

    # Initially publicly visible
    assert client.get(f"/marketplace/products/{product.id}").status_code == 200

    # Admin list & detail
    listed = client.get(
        f"/admin/products?business_id={biz.id}&search=Moderated",
        headers=auth_headers(admin),
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["primary_image_url"] == "https://cdn.example.com/lamp.jpg"

    # Delist active product
    delist = client.post(
        f"/admin/products/{product.id}/delist",
        json={"reason": "Policy violation: misleading claim"},
        headers=auth_headers(admin),
    )
    assert delist.status_code == 200
    dd = delist.json()
    assert dd["status"] == "delisted"
    assert dd["moderated_by_user_id"] == str(admin.id)
    assert dd["moderated_at"] is not None
    assert dd["moderation_reason"] == "Policy violation: misleading claim"
    assert dd["media_count"] == 1
    assert dd["variants"][0]["quantity_on_hand"] == 10

    # Public discovery & cart purchase blocked
    assert client.get(f"/marketplace/products/{product.id}").status_code == 404
    cart_resp = client.post("/marketplace/carts")
    assert cart_resp.status_code == 201
    add_item = client.post(
        "/marketplace/carts/items",
        json={"variant_id": str(variant.id), "quantity": 1},
        headers={"X-Cart-Session": cart_resp.json()["session_id"]},
    )
    assert add_item.status_code == 400

    # Seller cannot self-republish or bypass via PATCH
    assert (
        client.post(
            f"/businesses/{biz.id}/stores/{store.id}/products/{product.id}/publish",
            headers=auth_headers(seller),
        ).status_code
        == 409
    )
    patch = client.patch(
        f"/businesses/{biz.id}/stores/{store.id}/products/{product.id}",
        json={"status": "active", "name": "Moderated Lamp v2"},
        headers=auth_headers(seller),
    )
    assert patch.status_code == 200 or patch.status_code == 404
    db_session.refresh(product)
    assert product.status == "delisted"

    # Soft-deleted inactive product cannot be delisted or restored
    assert (
        client.post(
            f"/admin/products/{deleted_product.id}/delist",
            json={"reason": "Test reason"},
            headers=auth_headers(admin),
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/admin/products/{deleted_product.id}/restore",
            json={"target_status": "draft"},
            headers=auth_headers(admin),
        ).status_code
        == 409
    )

    # Restore to active fails if seller becomes suspended
    biz.approval_status = "suspended"
    db_session.commit()
    assert (
        client.post(
            f"/admin/products/{product.id}/restore",
            json={"target_status": "active"},
            headers=auth_headers(admin),
        ).status_code
        == 403
    )

    # Restore to draft succeeds even while seller suspended
    restored_draft = client.post(
        f"/admin/products/{product.id}/restore",
        json={"target_status": "draft", "reason": "Reviewed and cleared"},
        headers=auth_headers(admin),
    )
    assert restored_draft.status_code == 200
    assert restored_draft.json()["status"] == "draft"
    assert restored_draft.json()["moderation_reason"] == "Reviewed and cleared"

    # Delist again and restore to active once seller re-approved -> publicly visible again
    biz.approval_status = "approved"
    db_session.commit()
    assert (
        client.post(
            f"/admin/products/{product.id}/delist",
            json={"reason": "Re-check"},
            headers=auth_headers(admin),
        ).status_code
        == 200
    )
    restored_active = client.post(
        f"/admin/products/{product.id}/restore",
        json={"target_status": "active"},
        headers=auth_headers(admin),
    )
    assert restored_active.status_code == 200
    assert restored_active.json()["status"] == "active"
    assert client.get(f"/marketplace/products/{product.id}").status_code == 200


# ---------------------------------------------------------------------------
# 5. Seller Staff Visibility
# ---------------------------------------------------------------------------


def test_seller_staff_visibility_and_cross_business_isolation(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    owner_a = create_user()
    staff_a = create_user()
    owner_b = create_user()
    admin = create_marketplace_admin()

    biz_a, _ = create_business_with_membership(user=owner_a, role="owner")
    biz_b, _ = create_business_with_membership(user=owner_b, role="owner")
    db_session.add(
        BusinessMembership(
            user_id=staff_a.id,
            business_id=biz_a.id,
            role="staff",
            status="active",
        )
    )
    db_session.commit()
    store_a = create_store(business=biz_a)

    # Staff can READ store list and detail, but still CANNOT mutate stores
    assert (
        client.get(
            f"/businesses/{biz_a.id}/stores",
            headers=auth_headers(staff_a),
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/businesses/{biz_a.id}/stores/{store_a.id}",
            headers=auth_headers(staff_a),
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/businesses/{biz_a.id}/stores/{store_a.id}",
            json={"name": "Unauthorized Rename"},
            headers=auth_headers(staff_a),
        ).status_code
        == 403
    )

    # Owner and staff can view their own business staff without exposing sensitive columns
    staff_resp = client.get(
        f"/businesses/{biz_a.id}/staff",
        headers=auth_headers(staff_a),
    )
    assert staff_resp.status_code == 200
    rows = staff_resp.json()
    assert len(rows) == 2
    assert {r["role"] for r in rows} == {"owner", "staff"}
    for r in rows:
        for secret in ("password_hash", "phone", "is_verified", "token"):
            assert secret not in r

    # Cross-business staff access blocked
    assert (
        client.get(
            f"/businesses/{biz_a.id}/staff",
            headers=auth_headers(owner_b),
        ).status_code
        == 403
    )

    # Marketplace admin can inspect any seller's staff; non-admin blocked
    assert (
        client.get(
            f"/admin/sellers/{biz_a.id}/staff",
            headers=auth_headers(owner_b),
        ).status_code
        == 403
    )
    admin_staff = client.get(
        f"/admin/sellers/{biz_a.id}/staff",
        headers=auth_headers(admin),
    )
    assert admin_staff.status_code == 200
    assert len(admin_staff.json()) == 2
    assert (
        client.get(
            f"/admin/sellers/{uuid.uuid4()}/staff",
            headers=auth_headers(admin),
        ).status_code
        == 404
    )


# ---------------------------------------------------------------------------
# 6. Isolated PostgreSQL Migration Test for q4f5a6b7c8d9
# ---------------------------------------------------------------------------


def test_postgres_r2_migration_idempotent_default_seed_and_downgrade():
    with ephemeral_pg_session_factory() as (pg_engine, SessionFactory):
        cols = {c["name"] for c in inspect(pg_engine).get_columns("products")}
        assert {"moderated_by_user_id", "moderated_at", "moderation_reason"} <= cols

        db = SessionFactory()
        try:
            rules = (
                db.execute(
                    select(CommissionRule).where(
                        CommissionRule.business_id.is_(None),
                        CommissionRule.is_active.is_(True),
                    )
                )
                .scalars()
                .all()
            )
            assert len(rules) == 1
            assert rules[0].id == _SEED_RULE_ID
            assert Decimal(str(rules[0].rate)) == Decimal("0.1000")
        finally:
            db.close()

        ephemeral_url_str = pg_engine.url.render_as_string(hide_password=False)
        pg_engine.dispose()
        orig_url = settings.DATABASE_URL
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
        alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
        try:
            settings.DATABASE_URL = ephemeral_url_str
            # Downgrade removes seeded rule and moderation columns
            command.downgrade(alembic_cfg, "p3e4f5a6b7c8")
            cols_after_down = {c["name"] for c in inspect(pg_engine).get_columns("products")}
            assert "moderated_by_user_id" not in cols_after_down

            # Insert operator-configured active default BEFORE re-upgrading
            op_id = uuid.uuid4()
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO commission_rules (id, business_id, rate, is_active) "
                        "VALUES (:id, NULL, 0.1500, TRUE)"
                    ),
                    {"id": op_id},
                )

            # Re-upgrade must NOT duplicate default and must preserve 0.1500
            command.upgrade(alembic_cfg, "head")
            with pg_engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT id, rate FROM commission_rules "
                        "WHERE business_id IS NULL AND is_active IS TRUE"
                    )
                ).fetchall()
                assert len(rows) == 1
                assert rows[0][0] == op_id
                assert Decimal(str(rows[0][1])) == Decimal("0.1500")

            # Downgrade must NOT delete operator-configured default
            command.downgrade(alembic_cfg, "p3e4f5a6b7c8")
            with pg_engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT id FROM commission_rules "
                        "WHERE business_id IS NULL AND is_active IS TRUE"
                    )
                ).fetchall()
                assert len(rows) == 1
                assert rows[0][0] == op_id

            command.upgrade(alembic_cfg, "head")
        finally:
            settings.DATABASE_URL = orig_url
