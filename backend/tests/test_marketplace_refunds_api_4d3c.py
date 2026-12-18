from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

from fastapi.testclient import TestClient
import pytest
import razorpay.errors
from sqlalchemy import func, select, text

from app.core.jwt import create_access_token
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import payment_gateway, refund_service
from app.services.payment_webhook_service import process_razorpay_webhook_event


def _patch_gateway(monkeypatch, attr_name: str, fake_fn) -> None:
    for mod in (payment_gateway, refund_service):
        if hasattr(mod, attr_name):
            monkeypatch.setattr(mod, attr_name, fake_fn)


def _make_create_refund_mock(*, status: str = "processed", id_prefix: str = "rfnd", on_call=None):
    def _fake(payment_id: str, amount: int, refund_number: str, speed: str = "normal"):
        if on_call is not None:
            on_call(payment_id, amount, refund_number, speed)
        return {
            "id": f"{id_prefix}_{refund_number}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "status": status,
            "speed_processed": speed,
        }

    return _fake


def _seed_marketplace_order_api(
    db,
    *,
    buyer_user: User | None = None,
    seller1_user: User | None = None,
    seller2_user: User | None = None,
    admin_user: User | None = None,
    so1_price: Decimal = Decimal("500.00"),
    so1_qty: int = 1,
    so1_discount: Decimal = Decimal("0.00"),
    so1_shipping: Decimal = Decimal("0.00"),
    so1_status: str = "delivered",
    include_so2: bool = False,
    so2_subtotal: Decimal = Decimal("600.00"),
    so2_shipping: Decimal = Decimal("0.00"),
    so2_status: str = "delivered",
    guest_email: str | None = None,
    commission_rate: Decimal = Decimal("0.1000"),
) -> dict:
    suffix = uuid.uuid4().hex[:10]
    addr = {
        "line1": "100 MG Road",
        "city": "Bengaluru",
        "state": "KA",
        "postal_code": "560001",
        "country": "IN",
    }

    if admin_user is None:
        admin_user = User(
            first_name="Admin",
            last_name="API",
            email=f"adm-{suffix}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(admin_user)
        db.flush()
        db.add(UserRole(user_id=admin_user.id, role="MARKETPLACE_ADMIN"))

    if seller1_user is None:
        seller1_user = User(
            first_name="Sel1",
            last_name="API",
            email=f"sel1-{suffix}@example.com",
            password_hash="h",
            is_active=True,
            is_verified=True,
        )
        db.add(seller1_user)
        db.flush()
        db.add(UserRole(user_id=seller1_user.id, role="SELLER"))

    biz1 = Business(
        name=f"Biz1 {suffix}",
        slug=f"biz1-{suffix}",
        business_type="retail",
        country_code="IN",
        currency="INR",
        timezone="Asia/Kolkata",
        status="active",
        approval_status="approved",
    )
    db.add(biz1)
    db.flush()
    db.add(
        BusinessMembership(
            business_id=biz1.id, user_id=seller1_user.id, role="owner", status="active"
        )
    )
    store1 = Store(
        business_id=biz1.id,
        name=f"Store1 {suffix}",
        slug=f"store1-{suffix}",
        status="active",
    )
    db.add(store1)
    db.flush()

    customer = None
    if guest_email is None:
        if buyer_user is None:
            buyer_user = User(
                first_name="Buy",
                last_name="API",
                email=f"buy-{suffix}@example.com",
                password_hash="h",
                is_active=True,
                is_verified=True,
            )
            db.add(buyer_user)
            db.flush()
            db.add(UserRole(user_id=buyer_user.id, role="CUSTOMER"))

        customer = (
            db.execute(
                select(Customer).where(
                    Customer.user_id == buyer_user.id,
                    Customer.business_id.is_(None),
                )
            ).scalar_one_or_none()
        )
        if customer is None:
            customer = Customer(
                business_id=None,
                user_id=buyer_user.id,
                first_name=buyer_user.first_name,
                last_name=buyer_user.last_name or "Buyer",
                email=buyer_user.email,
                phone="+919876543210",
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

    so1_subtotal = (so1_price * so1_qty).quantize(Decimal("0.01"))
    so1_total = (so1_subtotal - so1_discount + so1_shipping).quantize(Decimal("0.01"))
    so1_comm_base = max(Decimal("0.00"), so1_subtotal - so1_discount)
    so1_comm = (so1_comm_base * commission_rate).quantize(Decimal("0.01"))

    so2_total = (
        (so2_subtotal + so2_shipping).quantize(Decimal("0.01"))
        if include_so2
        else Decimal("0.00")
    )
    order_sub = so1_subtotal + (so2_subtotal if include_so2 else Decimal("0.00"))
    order_ship = so1_shipping + (so2_shipping if include_so2 else Decimal("0.00"))
    order_total = so1_total + so2_total

    order = Order(
        order_number=f"ORD-API-{suffix}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id if customer else None,
        customer_name="Buyer API",
        customer_email=guest_email or buyer_user.email,
        customer_phone="+919876543210",
        shipping_address=addr,
        currency="INR",
        subtotal=order_sub,
        shipping_fee=order_ship,
        discount_amount=so1_discount,
        total_amount=order_total,
        status=so1_status if not include_so2 else "partially_delivered",
        payment_status="paid",
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so1 = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO1-API-{suffix}",
        business_id=biz1.id,
        store_id=store1.id,
        currency="INR",
        subtotal=so1_subtotal,
        shipping_fee=so1_shipping,
        discount_amount=so1_discount,
        total_amount=so1_total,
        commission_rate=commission_rate,
        commission_amount=so1_comm,
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=so1_total - so1_comm,
        status=so1_status,
        refund_status="none",
    )
    db.add(so1)
    db.flush()

    prod1 = Product(
        business_id=biz1.id,
        store_id=store1.id,
        name=f"Prod1 {suffix}",
        slug=f"prod1-{suffix}",
        status="active",
    )
    db.add(prod1)
    db.flush()
    var1 = ProductVariant(
        product_id=prod1.id,
        name="Var1",
        sku=f"SKU1-{suffix}",
        price=so1_price,
        attributes={},
        status="active",
    )
    db.add(var1)
    db.flush()
    oi1 = OrderItem(
        order_id=order.id,
        seller_order_id=so1.id,
        product_id=prod1.id,
        variant_id=var1.id,
        product_name=prod1.name,
        variant_name=var1.name,
        sku=var1.sku,
        quantity=so1_qty,
        unit_price=so1_price,
        line_total=so1_subtotal,
    )
    db.add(oi1)
    db.flush()

    si1 = None
    if so1_status == "delivered":
        shp1 = Shipment(
            business_id=biz1.id,
            order_id=order.id,
            seller_order_id=so1.id,
            inventory_consumed=True,
            shipment_number=f"SHP1-{suffix}",
            status="delivered",
            shipping_address=addr,
        )
        db.add(shp1)
        db.flush()
        si1 = ShipmentItem(shipment_id=shp1.id, order_item_id=oi1.id, quantity=so1_qty)
        db.add(si1)
        db.flush()

    so2_bundle = None
    if include_so2:
        if seller2_user is None:
            seller2_user = User(
                first_name="Sel2",
                last_name="API",
                email=f"sel2-{suffix}@example.com",
                password_hash="h",
                is_active=True,
                is_verified=True,
            )
            db.add(seller2_user)
            db.flush()
            db.add(UserRole(user_id=seller2_user.id, role="SELLER"))

        biz2 = Business(
            name=f"Biz2 {suffix}",
            slug=f"biz2-{suffix}",
            business_type="retail",
            country_code="IN",
            currency="INR",
            timezone="Asia/Kolkata",
            status="active",
            approval_status="approved",
        )
        db.add(biz2)
        db.flush()
        db.add(
            BusinessMembership(
                business_id=biz2.id, user_id=seller2_user.id, role="owner", status="active"
            )
        )
        store2 = Store(
            business_id=biz2.id,
            name=f"Store2 {suffix}",
            slug=f"store2-{suffix}",
            status="active",
        )
        db.add(store2)
        db.flush()

        so2_comm = (so2_subtotal * commission_rate).quantize(Decimal("0.01"))
        so2 = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO2-API-{suffix}",
            business_id=biz2.id,
            store_id=store2.id,
            currency="INR",
            subtotal=so2_subtotal,
            shipping_fee=so2_shipping,
            discount_amount=Decimal("0.00"),
            total_amount=so2_total,
            commission_rate=commission_rate,
            commission_amount=so2_comm,
            gateway_fee_amount=Decimal("0.00"),
            net_seller_amount=so2_total - so2_comm,
            status=so2_status,
            refund_status="none",
        )
        db.add(so2)
        db.flush()
        prod2 = Product(
            business_id=biz2.id,
            store_id=store2.id,
            name=f"Prod2 {suffix}",
            slug=f"prod2-{suffix}",
            status="active",
        )
        db.add(prod2)
        db.flush()
        var2 = ProductVariant(
            product_id=prod2.id,
            name="Var2",
            sku=f"SKU2-{suffix}",
            price=so2_subtotal,
            attributes={},
            status="active",
        )
        db.add(var2)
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
            unit_price=so2_subtotal,
            line_total=so2_subtotal,
        )
        db.add(oi2)
        db.flush()

        si2 = None
        if so2_status == "delivered":
            shp2 = Shipment(
                business_id=biz2.id,
                order_id=order.id,
                seller_order_id=so2.id,
                inventory_consumed=True,
                shipment_number=f"SHP2-{suffix}",
                status="delivered",
                shipping_address=addr,
            )
            db.add(shp2)
            db.flush()
            si2 = ShipmentItem(shipment_id=shp2.id, order_item_id=oi2.id, quantity=1)
            db.add(si2)
            db.flush()
        so2_bundle = {
            "seller_user": seller2_user,
            "business": biz2,
            "store": store2,
            "seller_order": so2,
            "shipment_item": si2,
        }

    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-API-{suffix}",
        provider="razorpay",
        provider_order_id=f"order_rzp_{suffix}",
        provider_payment_id=f"pay_rzp_{suffix}",
        amount=order_total,
        currency="INR",
        status="captured",
    )
    db.add(payment)
    db.flush()

    all_sos = [so1] + ([so2_bundle["seller_order"]] if so2_bundle else [])
    for so in all_sos:
        comm_base = max(Decimal("0.00"), so.subtotal - so.discount_amount)
        if comm_base > Decimal("0.00"):
            db.add(
                SellerLedgerEntry(
                    business_id=so.business_id,
                    seller_order_id=so.id,
                    payment_id=payment.id,
                    entry_type="gross_earning",
                    amount=comm_base,
                    currency=so.currency,
                    source_type="payment_capture",
                    source_id=so.id,
                    description="Gross merchandise earning",
                )
            )
        if so.shipping_fee > Decimal("0.00"):
            db.add(
                SellerLedgerEntry(
                    business_id=so.business_id,
                    seller_order_id=so.id,
                    payment_id=payment.id,
                    entry_type="shipping_earning",
                    amount=so.shipping_fee,
                    currency=so.currency,
                    source_type="payment_capture",
                    source_id=so.id,
                    description="Shipping earning",
                )
            )
        if so.commission_amount > Decimal("0.00"):
            db.add(
                SellerLedgerEntry(
                    business_id=so.business_id,
                    seller_order_id=so.id,
                    payment_id=payment.id,
                    entry_type="marketplace_commission",
                    amount=-so.commission_amount,
                    currency=so.currency,
                    source_type="payment_capture",
                    source_id=so.id,
                    description="Marketplace commission",
                )
            )

    db.commit()
    return {
        "suffix": suffix,
        "admin_user": admin_user,
        "seller1_user": seller1_user,
        "buyer_user": buyer_user,
        "customer": customer,
        "business1": biz1,
        "store1": store1,
        "order": order,
        "seller_order1": so1,
        "shipment_item1": si1,
        "payment": payment,
        "so2": so2_bundle,
    }


def _seed_return(
    db,
    *,
    business_id: uuid.UUID,
    order_id: uuid.UUID,
    seller_order_id: uuid.UUID,
    shipment_item_id: uuid.UUID,
    requested_by_user_id: uuid.UUID | None,
    qty: int = 1,
    status: str = "completed",
) -> Return:
    ret = Return(
        business_id=business_id,
        order_id=order_id,
        seller_order_id=seller_order_id,
        requested_by_user_id=requested_by_user_id,
        return_number=f"RET-{uuid.uuid4().hex[:10].upper()}",
        status=status,
        reason="Defect / unwanted",
    )
    db.add(ret)
    db.flush()
    db.add(
        ReturnItem(
            return_id=ret.id,
            shipment_item_id=shipment_item_id,
            quantity=qty,
            restock_quantity=qty,
            item_condition="good",
        )
    )
    db.commit()
    return ret


# ---------------------------------------------------------------------------
# Section 8: Security & Authorization Tests
# ---------------------------------------------------------------------------


def test_authorization_and_isolation_matrix(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    admin = create_marketplace_admin(email="adm_sec@example.com")
    cust_a = create_user(email="cust_a_sec@example.com")
    cust_b = create_user(email="cust_b_sec@example.com")
    sel_a = create_user(email="sel_a_sec@example.com")
    sel_b = create_user(email="sel_b_sec@example.com")
    db_session.add_all(
        [
            UserRole(user_id=cust_a.id, role="CUSTOMER"),
            UserRole(user_id=cust_b.id, role="CUSTOMER"),
            UserRole(user_id=sel_a.id, role="SELLER"),
            UserRole(user_id=sel_b.id, role="SELLER"),
        ]
    )
    db_session.commit()

    sc_a = _seed_marketplace_order_api(
        db_session,
        admin_user=admin,
        buyer_user=cust_a,
        seller1_user=sel_a,
        seller2_user=sel_b,
        so1_price=Decimal("500.00"),
        so1_qty=1,
        include_so2=True,
        so2_subtotal=Decimal("600.00"),
        so2_status="delivered",
    )
    sc_b = _seed_marketplace_order_api(
        db_session,
        admin_user=admin,
        buyer_user=cust_b,
        seller1_user=sel_b,
        so1_price=Decimal("300.00"),
        so1_qty=1,
    )
    guest_sc = _seed_marketplace_order_api(
        db_session,
        admin_user=admin,
        guest_email="guest.only@example.com",
        seller1_user=sel_a,
    )

    ret_complete = _seed_return(
        db_session,
        business_id=sc_a["business1"].id,
        order_id=sc_a["order"].id,
        seller_order_id=sc_a["seller_order1"].id,
        shipment_item_id=sc_a["shipment_item1"].id,
        requested_by_user_id=cust_a.id,
        status="completed",
    )
    ret_incomplete = _seed_return(
        db_session,
        business_id=sc_a["so2"]["business"].id,
        order_id=sc_a["order"].id,
        seller_order_id=sc_a["so2"]["seller_order"].id,
        shipment_item_id=sc_a["so2"]["shipment_item"].id,
        requested_by_user_id=cust_a.id,
        status="approved",
    )

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_sec"),
    )

    # Create one processed refund for SO1 and one for Order B
    r_so1 = client.post(
        f"/admin/returns/{ret_complete.id}/refund",
        headers=auth_headers(admin),
    )
    assert r_so1.status_code == 200
    refund_so1_id = r_so1.json()["id"]

    ret_b = _seed_return(
        db_session,
        business_id=sc_b["business1"].id,
        order_id=sc_b["order"].id,
        seller_order_id=sc_b["seller_order1"].id,
        shipment_item_id=sc_b["shipment_item1"].id,
        requested_by_user_id=cust_b.id,
        status="completed",
    )
    assert (
        client.post(
            f"/admin/returns/{ret_b.id}/refund", headers=auth_headers(admin)
        ).status_code
        == 200
    )

    # 1. Unauthenticated guests cannot call admin, customer, or seller refund APIs
    for method, url in [
        ("POST", f"/admin/returns/{ret_complete.id}/refund"),
        ("POST", f"/admin/seller-orders/{sc_a['seller_order1'].id}/refund"),
        ("GET", "/admin/refunds"),
        ("GET", f"/admin/refunds/{refund_so1_id}"),
        ("POST", f"/admin/refunds/{refund_so1_id}/submit"),
        ("POST", f"/admin/refunds/{refund_so1_id}/sync"),
        ("GET", f"/marketplace/orders/{sc_a['order'].id}/refunds"),
        ("GET", f"/businesses/{sc_a['business1'].id}/seller-orders/{sc_a['seller_order1'].id}/refunds"),
    ]:
        unauth = client.request(method, url)
        assert unauth.status_code in {401, 403}

    # 2. Non-admin users (customers & sellers) rejected with 403 on all admin refund endpoints
    for non_admin in (cust_a, sel_a, sel_b):
        hdrs = auth_headers(non_admin)
        assert client.post(f"/admin/returns/{ret_complete.id}/refund", headers=hdrs).status_code == 403
        assert client.post(f"/admin/seller-orders/{sc_a['seller_order1'].id}/refund", headers=hdrs).status_code == 403
        assert client.get("/admin/refunds", headers=hdrs).status_code == 403
        assert client.get(f"/admin/refunds/{refund_so1_id}", headers=hdrs).status_code == 403
        assert client.post(f"/admin/refunds/{refund_so1_id}/submit", headers=hdrs).status_code == 403
        assert client.post(f"/admin/refunds/{refund_so1_id}/sync", headers=hdrs).status_code == 403

    # 3. Legacy seller return-refund endpoint rejects marketplace return with 403
    leg_resp = client.post(
        f"/businesses/{sc_a['business1'].id}/returns/{ret_complete.id}/refund",
        headers=auth_headers(sel_a),
    )
    assert leg_resp.status_code == 403

    # 4. Incomplete return and non-cancelled SellerOrder (goodwill) rejected with 400
    assert (
        client.post(
            f"/admin/returns/{ret_incomplete.id}/refund", headers=auth_headers(admin)
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/admin/seller-orders/{sc_a['seller_order1'].id}/refund",
            headers=auth_headers(admin),
        ).status_code
        == 400
    )

    # 5. Customer isolation: Customer A can view own refunds (no secrets/gateway_response exposed),
    # gets 404 on Customer B's order and 404 on unlinked Guest order
    own_cust = client.get(
        f"/marketplace/orders/{sc_a['order'].id}/refunds",
        headers=auth_headers(cust_a),
    )
    assert own_cust.status_code == 200
    cust_items = own_cust.json()["items"]
    assert len(cust_items) == 1
    assert cust_items[0]["id"] == refund_so1_id
    assert "gateway_response" not in cust_items[0]
    assert "provider_payment_id" not in cust_items[0]
    assert "initiated_by_user_id" not in cust_items[0]

    assert (
        client.get(
            f"/marketplace/orders/{sc_b['order'].id}/refunds",
            headers=auth_headers(cust_a),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/marketplace/orders/{guest_sc['order'].id}/refunds",
            headers=auth_headers(cust_a),
        ).status_code
        == 404
    )

    # 6. Seller isolation: Seller B gets 403 on Business A path and 404 accessing SO1 under Business B
    assert (
        client.get(
            f"/businesses/{sc_a['business1'].id}/seller-orders/{sc_a['seller_order1'].id}/refunds",
            headers=auth_headers(sel_b),
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/businesses/{sc_a['so2']['business'].id}/seller-orders/{sc_a['seller_order1'].id}/refunds",
            headers=auth_headers(sel_b),
        ).status_code
        == 404
    )
    # Seller A sees ONLY SO1's refund, Seller B sees 0 refunds on SO2, Customer A blocked (403)
    assert (
        client.get(
            f"/businesses/{sc_a['business1'].id}/seller-orders/{sc_a['seller_order1'].id}/refunds",
            headers=auth_headers(cust_a),
        ).status_code
        == 403
    )
    sel_a_res = client.get(
        f"/businesses/{sc_a['business1'].id}/seller-orders/{sc_a['seller_order1'].id}/refunds",
        headers=auth_headers(sel_a),
    )
    assert sel_a_res.status_code == 200
    assert [item["id"] for item in sel_a_res.json()["items"]] == [refund_so1_id]
    sel_b_res = client.get(
        f"/businesses/{sc_a['so2']['business'].id}/seller-orders/{sc_a['so2']['seller_order'].id}/refunds",
        headers=auth_headers(sel_b),
    )
    assert sel_b_res.status_code == 200
    assert sel_b_res.json()["items"] == []

    # 7. Legacy single-business return / refund rejected cleanly by admin marketplace refund endpoints
    leg_owner = create_user(email="leg_own@example.com")
    leg_biz, _ = create_business_with_membership(user=leg_owner, role="owner")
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
        order_number=f"ORD-LEG-{uuid.uuid4().hex[:8]}",
        business_id=leg_biz.id,
        store_id=leg_store.id,
        cart_id=leg_cart.id,
        customer_name="Leg",
        customer_email="leg@example.com",
        customer_phone="+919999999999",
        shipping_address={"line1": "x"},
        currency="INR",
        subtotal=Decimal("100.00"),
        total_amount=Decimal("100.00"),
        status="delivered",
        payment_status="paid",
    )
    db_session.add(leg_order)
    db_session.flush()
    leg_pay = Payment(
        order_id=leg_order.id,
        business_id=leg_biz.id,
        store_id=leg_store.id,
        payment_number=f"PAY-LEG-{uuid.uuid4().hex[:8]}",
        provider="razorpay",
        provider_order_id="ord_l",
        provider_payment_id="pay_l",
        amount=Decimal("100.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(leg_pay)
    db_session.flush()
    leg_ret = Return(
        business_id=leg_biz.id,
        order_id=leg_order.id,
        return_number="RET-LEG-1",
        status="completed",
        reason="Legacy",
    )
    db_session.add(leg_ret)
    leg_ref = Refund(
        payment_id=leg_pay.id,
        order_id=leg_order.id,
        refund_number="RFD-LEG-ADMIN-1",
        provider="razorpay",
        amount=Decimal("50.00"),
        currency="INR",
        status="pending",
    )
    db_session.add(leg_ref)
    db_session.commit()

    assert (
        client.post(f"/admin/returns/{leg_ret.id}/refund", headers=auth_headers(admin)).status_code
        == 400
    )
    assert (
        client.get(f"/admin/refunds/{leg_ref.id}", headers=auth_headers(admin)).status_code
        == 400
    )
    admin_ids = {item["id"] for item in client.get("/admin/refunds", headers=auth_headers(admin)).json()["items"]}
    assert str(leg_ref.id) not in admin_ids


# ---------------------------------------------------------------------------
# Section 9: Financial & Lifecycle API Tests
# ---------------------------------------------------------------------------


def test_admin_return_refund_api_full_partial_override_202_and_failure_retry(
    client: TestClient,
    db_session,
    create_marketplace_admin,
    auth_headers,
    monkeypatch,
):
    admin = create_marketplace_admin(email="adm_ret_life@example.com")
    sc = _seed_marketplace_order_api(
        db_session,
        admin_user=admin,
        so1_price=Decimal("500.00"),
        so1_qty=2,  # 1000.00 merchandise
        so1_shipping=Decimal("100.00"),  # total 1100.00
    )
    cust = sc["buyer_user"]
    so = sc["seller_order1"]
    order = sc["order"]
    si = sc["shipment_item1"]
    hdrs = auth_headers(admin)

    # Partial return of 1 unit => 500.00 cap
    ret1 = _seed_return(
        db_session,
        business_id=sc["business1"].id,
        order_id=order.id,
        seller_order_id=so.id,
        shipment_item_id=si.id,
        requested_by_user_id=cust.id,
        qty=1,
        status="completed",
    )

    # Validation: override without reason -> 400; override <= 0 -> 422; override above cap -> 400
    assert (
        client.post(
            f"/admin/returns/{ret1.id}/refund",
            json={"override_amount": "250.00"},
            headers=hdrs,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/admin/returns/{ret1.id}/refund",
            json={"override_amount": "0", "override_reason": "bad"},
            headers=hdrs,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/admin/returns/{ret1.id}/refund",
            json={"override_amount": "500.01", "override_reason": "too big"},
            headers=hdrs,
        ).status_code
        == 400
    )

    # Valid partial override (250.00) with immediate gateway processed -> HTTP 200
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_part_ok"),
    )
    r1_resp = client.post(
        f"/admin/returns/{ret1.id}/refund",
        json={"override_amount": "250.00", "override_reason": "Partial wear deduction"},
        headers=hdrs,
    )
    assert r1_resp.status_code == 200
    r1_data = r1_resp.json()
    assert r1_data["status"] == "processed"
    assert Decimal(r1_data["amount"]) == Decimal("250.00")
    assert Decimal(r1_data["commissionable_refund_amount"]) == Decimal("250.00")
    assert r1_data["seller_order_id"] == str(so.id)
    assert r1_data["return_id"] == str(ret1.id)
    assert r1_data["refund_type"] == "return"

    # Duplicate refund attempt on ret1 -> 400
    assert (
        client.post(f"/admin/returns/{ret1.id}/refund", headers=hdrs).status_code == 400
    )

    # Check SellerOrderResponse exposes refund_status == "partially_refunded"
    so_api = client.get(
        f"/businesses/{sc['business1'].id}/seller-orders/{so.id}",
        headers=auth_headers(sc["seller1_user"]),
    )
    assert so_api.status_code == 200
    assert so_api.json()["refund_status"] == "partially_refunded"
    ord_api = client.get(
        f"/marketplace/orders/{order.id}", headers=auth_headers(cust)
    )
    assert ord_api.status_code == 200
    assert ord_api.json()["seller_orders"][0]["refund_status"] == "partially_refunded"
    assert ord_api.json()["refund_status"] == "partially_refunded"

    # Remaining return (1 unit => 500.00):
    ret2 = _seed_return(
        db_session,
        business_id=sc["business1"].id,
        order_id=order.id,
        seller_order_id=so.id,
        shipment_item_id=si.id,
        requested_by_user_id=cust.id,
        qty=1,
        status="completed",
    )

    # Case A: Definitive BadRequestError -> HTTP 502 returning persisted Refund(status="failed")
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            razorpay.errors.BadRequestError("Bank rejected refund")
        ),
    )
    fail_resp = client.post(f"/admin/returns/{ret2.id}/refund", headers=hdrs)
    assert fail_resp.status_code == 502
    fail_data = fail_resp.json()
    assert fail_data["status"] == "failed"
    assert fail_data["id"]

    # Case B: Retry after definitive failure + ambiguous TimeoutError -> HTTP 202 preserving processing!
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("Gateway network timeout")),
    )
    timeout_resp = client.post(f"/admin/returns/{ret2.id}/refund", headers=hdrs)
    assert timeout_resp.status_code == 202
    timeout_data = timeout_resp.json()
    assert timeout_data["id"] != fail_data["id"]
    assert timeout_data["status"] == "processing"
    assert timeout_data["provider_refund_id"] is None
    assert Decimal(timeout_data["amount"]) == Decimal("500.00")

    # Resubmit blocked with 400 while processing
    assert (
        client.post(f"/admin/refunds/{timeout_data['id']}/submit", headers=hdrs).status_code
        == 400
    )

    # Case C: Admin sync recovers missing provider_refund_id via receipt & finalizes idempotently!
    recovered_gid = f"rfnd_sync_ret2_{sc['suffix']}"
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pid: [
            {
                "id": recovered_gid,
                "payment_id": pid,
                "receipt": timeout_data["refund_number"],
                "amount": 50000,
                "currency": "INR",
                "status": "processed",
                "speed_processed": "normal",
            }
        ],
    )
    sync1 = client.post(f"/admin/refunds/{timeout_data['id']}/sync", headers=hdrs)
    assert sync1.status_code == 200
    assert sync1.json()["status"] == "processed"
    assert sync1.json()["provider_refund_id"] == recovered_gid

    # Repeated sync uses fetch_razorpay_refund and does NOT duplicate ledger entries
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda rid: {
            "id": recovered_gid,
            "payment_id": sc["payment"].provider_payment_id,
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        },
    )
    sync2 = client.post(f"/admin/refunds/{timeout_data['id']}/sync", headers=hdrs)
    assert sync2.status_code == 200
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == uuid.UUID(timeout_data["id"])
            )
        ).scalar_one()
        == 2
    )

    # Customer & Seller history reflect processed refunds accurately
    cust_hist = client.get(
        f"/marketplace/orders/{order.id}/refunds", headers=auth_headers(cust)
    )
    assert cust_hist.status_code == 200
    assert cust_hist.json()["total"] == 3  # 2 processed + 1 failed


def test_admin_cancellation_refund_list_filter_sort_and_submit_api(
    client: TestClient,
    db_session,
    create_marketplace_admin,
    auth_headers,
    monkeypatch,
):
    admin = create_marketplace_admin(email="adm_can_list@example.com")
    sc = _seed_marketplace_order_api(
        db_session,
        admin_user=admin,
        so1_price=Decimal("1000.00"),
        so1_qty=1,
        so1_discount=Decimal("100.00"),  # comm_base = 900.00
        so1_shipping=Decimal("100.00"),  # total = 1000.00
        so1_status="cancelled",
        include_so2=True,
        so2_subtotal=Decimal("500.00"),
        so2_shipping=Decimal("50.00"),
        so2_status="cancelled",
    )
    hdrs = auth_headers(admin)
    so1 = sc["seller_order1"]
    so2 = sc["so2"]["seller_order"]

    # 1. Partial cancellation without shipping (pending -> HTTP 202)
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="pending", id_prefix="rfnd_can_pend"),
    )
    c1 = client.post(
        f"/admin/seller-orders/{so1.id}/refund",
        json={"amount": "500.00", "include_shipping": False, "reason": "Part 1"},
        headers=hdrs,
    )
    assert c1.status_code == 202
    assert c1.json()["status"] == "processing"
    assert Decimal(c1.json()["commissionable_refund_amount"]) == Decimal("500.00")

    # Sync c1 to processed
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda rid: {
            "id": rid,
            "payment_id": sc["payment"].provider_payment_id,
            "amount": 50000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        },
    )
    assert client.post(f"/admin/refunds/{c1.json()['id']}/sync", headers=hdrs).status_code == 200

    # 2. Remaining cancellation WITH shipping (processed -> HTTP 200; comm excludes 100 shipping!)
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_can_rest"),
    )
    c2 = client.post(
        f"/admin/seller-orders/{so1.id}/refund",
        json={"include_shipping": True, "reason": "Remaining + shipping"},
        headers=hdrs,
    )
    assert c2.status_code == 200
    assert Decimal(c2.json()["amount"]) == Decimal("500.00")
    assert Decimal(c2.json()["commissionable_refund_amount"]) == Decimal("400.00")

    # SO1 exhausted -> 400
    assert client.post(f"/admin/seller-orders/{so1.id}/refund", headers=hdrs).status_code == 400

    # 3. Draft pending refund submitted via /admin/refunds/{id}/submit -> 202 on pending, 400 on repeat
    draft_ts = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    draft_ref = Refund(
        payment_id=sc["payment"].id,
        order_id=sc["order"].id,
        seller_order_id=so2.id,
        refund_number=f"RFD-DRAFT-{sc['suffix']}",
        provider="razorpay",
        amount=Decimal("200.00"),
        commissionable_refund_amount=Decimal("200.00"),
        refund_type="cancellation",
        is_orphaned_capture_refund=False,
        currency="INR",
        status="pending",
        provider_payment_id=sc["payment"].provider_payment_id,
        created_at=draft_ts,
        updated_at=draft_ts,
    )
    draft_ref_tie = Refund(
        payment_id=sc["payment"].id,
        order_id=sc["order"].id,
        seller_order_id=so2.id,
        refund_number=f"RFD-DRAFT2-{sc['suffix']}",
        provider="razorpay",
        amount=Decimal("200.00"),
        commissionable_refund_amount=Decimal("200.00"),
        refund_type="cancellation",
        is_orphaned_capture_refund=False,
        currency="INR",
        status="processing",
        provider_payment_id=sc["payment"].provider_payment_id,
        created_at=draft_ts,
        updated_at=draft_ts,
    )
    db_session.add_all([draft_ref, draft_ref_tie])
    db_session.commit()

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="pending", id_prefix="rfnd_sub_api"),
    )
    sub_resp = client.post(f"/admin/refunds/{draft_ref.id}/submit", headers=hdrs)
    assert sub_resp.status_code == 202
    assert sub_resp.json()["status"] == "processing"
    # Second submit rejected
    assert client.post(f"/admin/refunds/{draft_ref.id}/submit", headers=hdrs).status_code == 400

    # 4. Admin list filters & deterministic ID tie-breaker sorting
    by_biz = client.get(
        "/admin/refunds",
        params={"business_id": str(sc["business1"].id), "refund_type": "cancellation"},
        headers=hdrs,
    )
    assert by_biz.status_code == 200
    assert by_biz.json()["total"] == 2

    sorted_asc = client.get(
        "/admin/refunds",
        params={
            "seller_order_id": str(so2.id),
            "sort_by": "created_at",
            "sort_order": "asc",
        },
        headers=hdrs,
    )
    assert sorted_asc.status_code == 200
    tie_ids = [item["id"] for item in sorted_asc.json()["items"]]
    expected_tie_order = sorted([str(draft_ref.id), str(draft_ref_tie.id)])
    assert tie_ids == expected_tie_order

    detail_ok = client.get(f"/admin/refunds/{draft_ref.id}", headers=hdrs)
    assert detail_ok.status_code == 200
    assert detail_ok.json()["id"] == str(draft_ref.id)
    assert (
        client.get(f"/admin/refunds/{uuid.uuid4()}", headers=hdrs).status_code == 404
    )


# ---------------------------------------------------------------------------
# Section 10: Real PostgreSQL HTTP API Concurrency & Race Tests
# ---------------------------------------------------------------------------


def test_pg_concurrent_api_return_refund_and_sync_webhook_race(
    pg_isolated_session_factory, monkeypatch
):
    """
    Real PostgreSQL HTTP integration test using TestClient + independent DB sessions per request:
      1. Two concurrent admin POST /admin/returns/{return_id}/refund requests race on the same Return:
         one succeeds (HTTP 200), loser gets HTTP 400, exactly 1 Refund and 2 ledger rows created.
      2. A stuck processing refund (provider_refund_id=None) raced by POST /admin/refunds/{id}/sync
         vs refund.processed webhook proves zero Exclusive DB locks during gateway I/O, canonical convergence,
         no deadlocks, and exactly 2 ledger entries.
    """
    _, SessionFactory = pg_isolated_session_factory

    with SessionFactory() as db:
        sc = _seed_marketplace_order_api(
            db,
            so1_price=Decimal("500.00"),
            so1_qty=2,  # 1000.00
            so1_status="delivered",
            include_so2=True,
            so2_subtotal=Decimal("600.00"),
            so2_status="cancelled",
        )
        ret = _seed_return(
            db,
            business_id=sc["business1"].id,
            order_id=sc["order"].id,
            seller_order_id=sc["seller_order1"].id,
            shipment_item_id=sc["shipment_item1"].id,
            requested_by_user_id=sc["buyer_user"].id,
            qty=1,
            status="completed",
        )
        stuck = Refund(
            payment_id=sc["payment"].id,
            order_id=sc["order"].id,
            seller_order_id=sc["so2"]["seller_order"].id,
            refund_number=f"RFD-PG-API-SYNC-{sc['suffix']}",
            provider="razorpay",
            provider_refund_id=None,
            amount=Decimal("300.00"),
            commissionable_refund_amount=Decimal("300.00"),
            refund_type="cancellation",
            is_orphaned_capture_refund=False,
            currency="INR",
            status="processing",
            provider_payment_id=sc["payment"].provider_payment_id,
        )
        db.add(stuck)
        db.commit()

        admin_id = sc["admin_user"].id
        ret_id = ret.id
        stuck_id = stuck.id
        stuck_number = stuck.refund_number
        so1_id = sc["seller_order1"].id
        so2_id = sc["so2"]["seller_order"].id
        provider_payment_id = sc["payment"].provider_payment_id

    admin_token = create_access_token(str(admin_id))
    headers = {"Authorization": f"Bearer {admin_token}"}

    def _override_pg_db():
        with SessionFactory() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_pg_db
    try:
        with TestClient(fastapi_app) as pg_client:
            # 1. Concurrent duplicate POST /admin/returns/{ret_id}/refund
            gw_calls = {"count": 0}
            gw_lock = threading.Lock()

            def _on_call(*_args):
                with gw_lock:
                    gw_calls["count"] += 1

            _patch_gateway(
                monkeypatch,
                "create_razorpay_refund",
                _make_create_refund_mock(
                    status="processed", id_prefix="rfnd_pg_api", on_call=_on_call
                ),
            )

            barrier = threading.Barrier(2)

            def _hit_return_refund():
                barrier.wait(timeout=10)
                return pg_client.post(
                    f"/admin/returns/{ret_id}/refund", headers=headers
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                r1, r2 = [
                    f.result()
                    for f in [
                        pool.submit(_hit_return_refund),
                        pool.submit(_hit_return_refund),
                    ]
                ]

            assert sorted([r1.status_code, r2.status_code]) == [200, 400]
            assert gw_calls["count"] == 1

            # 2. Concurrent POST /admin/refunds/{stuck_id}/sync vs refund.processed webhook
            entered_gateway = threading.Event()
            webhook_done = threading.Event()
            held_locks_during_sync_io: list = []

            def _slow_fetch_pay_refunds(pid: str):
                with SessionFactory() as inspect_db:
                    locks = inspect_db.execute(
                        text(
                            "SELECT relname, mode FROM pg_locks l "
                            "JOIN pg_class c ON l.relation = c.oid "
                            "WHERE relname IN ('orders', 'seller_orders', 'returns', 'payments', 'refunds') "
                            "AND mode ILIKE '%Exclusive%'"
                        )
                    ).fetchall()
                    held_locks_during_sync_io.extend(locks)
                entered_gateway.set()
                assert webhook_done.wait(timeout=10)
                return [
                    {
                        "id": f"rfnd_pg_sync_{stuck_number}",
                        "payment_id": pid,
                        "receipt": stuck_number,
                        "amount": 30000,
                        "currency": "INR",
                        "status": "processed",
                        "speed_processed": "normal",
                    }
                ]

            _patch_gateway(
                monkeypatch, "fetch_razorpay_payment_refunds", _slow_fetch_pay_refunds
            )

            def _hit_sync():
                return pg_client.post(
                    f"/admin/refunds/{stuck_id}/sync", headers=headers
                )

            def _run_webhook():
                assert entered_gateway.wait(timeout=10)
                try:
                    with SessionFactory() as s:
                        wh = process_razorpay_webhook_event(
                            db=s,
                            event_id=f"evt_pg_api_sync_{stuck_number}",
                            payload={
                                "event": "refund.processed",
                                "payload": {
                                    "refund": {
                                        "entity": {
                                            "id": f"rfnd_pg_sync_{stuck_number}",
                                            "payment_id": provider_payment_id,
                                            "receipt": stuck_number,
                                            "amount": 30000,
                                            "currency": "INR",
                                            "status": "processed",
                                            "speed_processed": "normal",
                                        }
                                    }
                                },
                            },
                        )
                        s.commit()
                        return wh
                finally:
                    webhook_done.set()

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_sync = pool.submit(_hit_sync)
                f_wh = pool.submit(_run_webhook)
                wh_out = f_wh.result()
                sync_out = f_sync.result()

            assert held_locks_during_sync_io == []
            assert wh_out["status"] == "processed"
            assert sync_out.status_code == 200
            assert sync_out.json()["status"] == "processed"

            # 3. Concurrent cancellation requests exceeding remaining SO2 balance (300 left out of 600)
            _patch_gateway(
                monkeypatch,
                "create_razorpay_refund",
                _make_create_refund_mock(status="processed", id_prefix="rfnd_pg_can_api"),
            )
            can_barrier = threading.Barrier(2)

            def _hit_cancel_refund():
                can_barrier.wait(timeout=10)
                return pg_client.post(
                    f"/admin/seller-orders/{so2_id}/refund",
                    json={"amount": "200.00", "reason": "Concurrent cap check"},
                    headers=headers,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                c1, c2 = [
                    f.result()
                    for f in [
                        pool.submit(_hit_cancel_refund),
                        pool.submit(_hit_cancel_refund),
                    ]
                ]
            assert sorted([c1.status_code, c2.status_code]) == [200, 400]
    finally:
        fastapi_app.dependency_overrides.clear()

    with SessionFactory() as verify_db:
        # Exactly 1 Refund + 2 ledger entries on ret_id
        ret_refunds = (
            verify_db.execute(select(Refund).where(Refund.return_id == ret_id))
            .scalars()
            .all()
        )
        assert len(ret_refunds) == 1
        assert ret_refunds[0].status == "processed"
        so1_entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so1_id,
                    SellerLedgerEntry.refund_id == ret_refunds[0].id,
                )
            )
            .scalars()
            .all()
        )
        assert {e.entry_type: e.amount for e in so1_entries} == {
            "refund_debit": Decimal("-500.00"),
            "commission_reversal": Decimal("50.00"),
        }

        # Stuck refund (300) + exactly 1 winning cancellation refund (200) converged cleanly
        stuck_final = verify_db.get(Refund, stuck_id)
        assert stuck_final.status == "processed"
        assert stuck_final.provider_refund_id == f"rfnd_pg_sync_{stuck_number}"
        so2_refunded_total = (
            verify_db.execute(
                select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                    Refund.seller_order_id == so2_id,
                    Refund.status == "processed",
                )
            )
            .scalar_one()
        )
        assert Decimal(str(so2_refunded_total)) == Decimal("500.00")
        so2_entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so2_id,
                    SellerLedgerEntry.refund_id == stuck_id,
                )
            )
            .scalars()
            .all()
        )
        assert {e.entry_type: e.amount for e in so2_entries} == {
            "refund_debit": Decimal("-300.00"),
            "commission_reversal": Decimal("30.00"),
        }
