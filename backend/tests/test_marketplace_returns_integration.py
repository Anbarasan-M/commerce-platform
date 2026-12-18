from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import os
import threading
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, delete, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.rate_limit import reset_rate_limiters
from app.core.security import hash_password
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem, ReturnTrackingEvent
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem, ShipmentTrackingEvent
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.returns import (
    ReturnApproval,
    ReturnCreate,
    ReturnInspection,
    ReturnItemCreate,
    ReturnItemInspection,
)
from app.services import payment_gateway, refund_service, return_service
from app.services.return_service import (
    approve_return,
    complete_return,
    create_marketplace_return,
    inspect_return,
    update_return_status,
)


def _shipping_address() -> dict:
    return {
        "address_line_1": "221B Residency Road",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560001",
        "country_code": "IN",
    }


def _create_marketplace_customer_user(
    db: Session,
    create_user,
    auth_headers,
    *,
    email: str | None = None,
    first_name: str = "Buyer",
    last_name: str = "One",
) -> tuple[User, Customer, dict[str, str]]:
    user = create_user(
        email=email or f"buyer_{uuid.uuid4().hex[:8]}@example.com",
        first_name=first_name,
        last_name=last_name,
    )
    db.add(UserRole(user_id=user.id, role="CUSTOMER"))
    customer = Customer(
        business_id=None,
        user_id=user.id,
        first_name=first_name,
        last_name=last_name,
        email=user.email,
        phone="9876543210",
        status="active",
    )
    db.add(customer)
    db.commit()
    db.refresh(user)
    db.refresh(customer)
    return user, customer, auth_headers(user)


def _seed_seller_catalog(
    db: Session,
    *,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
    seller_name: str,
    sku_prefix: str,
    price: Decimal = Decimal("500.00"),
    stock: int = 20,
) -> dict:
    owner = create_user(email=f"owner_{sku_prefix}_{uuid.uuid4().hex[:6]}@example.com")
    db.add(UserRole(user_id=owner.id, role="SELLER"))
    db.commit()
    biz, _ = create_business_with_membership(
        user=owner,
        role="owner",
        name=seller_name,
        slug=f"{sku_prefix.lower()}-{uuid.uuid4().hex[:6]}",
    )
    biz.approval_status = "approved"
    db.commit()
    db.refresh(biz)

    store = create_store(
        business=biz,
        name=f"{seller_name} Store",
        slug=f"{sku_prefix.lower()}-store-{uuid.uuid4().hex[:6]}",
    )
    product = create_product(business=biz, store=store, name=f"{seller_name} Product")
    variant = create_variant(
        product=product,
        name="Default",
        sku=f"{sku_prefix}-{uuid.uuid4().hex[:6]}",
        price=price,
    )
    inventory = Inventory(
        variant_id=variant.id,
        quantity_on_hand=stock,
        reserved_quantity=0,
    )
    db.add(inventory)
    db.commit()
    db.refresh(inventory)
    return {
        "owner": owner,
        "owner_headers": auth_headers(owner),
        "business": biz,
        "store": store,
        "product": product,
        "variant": variant,
        "inventory": inventory,
    }


def _seed_marketplace_order_graph(
    db: Session,
    *,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
    is_guest: bool = False,
    qty_a: int = 4,
    qty_b: int = 2,
    delivered_a: int | None = None,
    delivered_b: int | None = None,
    payment_status: str = "paid",
    shipment_status: str = "delivered",
) -> dict:
    buyer_user = None
    buyer_customer = None
    buyer_headers = None
    guest_email = f"guest.{uuid.uuid4().hex[:8]}@example.com"

    if not is_guest:
        buyer_user, buyer_customer, buyer_headers = _create_marketplace_customer_user(
            db, create_user, auth_headers
        )

    seller_a = _seed_seller_catalog(
        db,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        seller_name="Seller Alpha",
        sku_prefix="ALP",
        price=Decimal("500.00"),
        stock=25,
    )
    seller_b = _seed_seller_catalog(
        db,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        seller_name="Seller Beta",
        sku_prefix="BET",
        price=Decimal("1000.00"),
        stock=25,
    )

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=buyer_customer.id if buyer_customer else None,
        session_id=uuid.uuid4(),
        status="checked_out",
        currency="INR",
        expires_at=datetime.now(timezone.utc),
    )
    db.add(cart)
    db.flush()

    deliv_a = qty_a if delivered_a is None else delivered_a
    deliv_b = qty_b if delivered_b is None else delivered_b
    sub_a = Decimal("500.00") * qty_a
    sub_b = Decimal("1000.00") * qty_b
    total = sub_a + sub_b

    order_number = f"ORD-MKT-{uuid.uuid4().hex[:8].upper()}"
    order = Order(
        order_number=order_number,
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=buyer_customer.id if buyer_customer else None,
        customer_name=buyer_customer.first_name if buyer_customer else "Guest Buyer",
        customer_email=buyer_customer.email if buyer_customer else guest_email,
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=total,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total,
        status="delivered" if shipment_status == "delivered" else "shipped",
        payment_status=payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so_a = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-A-{uuid.uuid4().hex[:8].upper()}",
        business_id=seller_a["business"].id,
        store_id=seller_a["store"].id,
        currency="INR",
        subtotal=sub_a,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=sub_a,
        commission_rate=Decimal("0.1000"),
        commission_amount=(sub_a * Decimal("0.10")).quantize(Decimal("0.01")),
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=(sub_a * Decimal("0.90")).quantize(Decimal("0.01")),
        status="delivered" if shipment_status == "delivered" else "shipped",
        refund_status="none",
    )
    so_b = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-B-{uuid.uuid4().hex[:8].upper()}",
        business_id=seller_b["business"].id,
        store_id=seller_b["store"].id,
        currency="INR",
        subtotal=sub_b,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=sub_b,
        commission_rate=Decimal("0.1000"),
        commission_amount=(sub_b * Decimal("0.10")).quantize(Decimal("0.01")),
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=(sub_b * Decimal("0.90")).quantize(Decimal("0.01")),
        status="delivered" if shipment_status == "delivered" else "shipped",
        refund_status="none",
    )
    db.add_all([so_a, so_b])
    db.flush()

    oi_a = OrderItem(
        order_id=order.id,
        seller_order_id=so_a.id,
        product_id=seller_a["product"].id,
        variant_id=seller_a["variant"].id,
        product_name=seller_a["product"].name,
        variant_name=seller_a["variant"].name,
        sku=seller_a["variant"].sku,
        quantity=qty_a,
        unit_price=Decimal("500.00"),
        line_total=sub_a,
    )
    oi_b = OrderItem(
        order_id=order.id,
        seller_order_id=so_b.id,
        product_id=seller_b["product"].id,
        variant_id=seller_b["variant"].id,
        product_name=seller_b["product"].name,
        variant_name=seller_b["variant"].name,
        sku=seller_b["variant"].sku,
        quantity=qty_b,
        unit_price=Decimal("1000.00"),
        line_total=sub_b,
    )
    db.add_all([oi_a, oi_b])
    db.flush()

    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
        provider="razorpay",
        provider_order_id=f"order_rzp_{uuid.uuid4().hex[:10]}",
        provider_payment_id=f"pay_rzp_{uuid.uuid4().hex[:10]}" if payment_status == "paid" else None,
        amount=total,
        currency="INR",
        status="captured" if payment_status == "paid" else "pending",
    )
    db.add(payment)
    db.flush()

    ship_a = Shipment(
        business_id=seller_a["business"].id,
        order_id=order.id,
        seller_order_id=so_a.id,
        inventory_consumed=True,
        shipment_number=f"SHP-A-{uuid.uuid4().hex[:8].upper()}",
        tracking_number=f"TRK-A-{uuid.uuid4().hex[:8].upper()}",
        carrier="Delhivery",
        shipping_method="standard",
        status=shipment_status,
        shipping_address=_shipping_address(),
    )
    ship_b = Shipment(
        business_id=seller_b["business"].id,
        order_id=order.id,
        seller_order_id=so_b.id,
        inventory_consumed=True,
        shipment_number=f"SHP-B-{uuid.uuid4().hex[:8].upper()}",
        tracking_number=f"TRK-B-{uuid.uuid4().hex[:8].upper()}",
        carrier="BlueDart",
        shipping_method="express",
        status=shipment_status,
        shipping_address=_shipping_address(),
    )
    db.add_all([ship_a, ship_b])
    db.flush()

    si_a = ShipmentItem(shipment_id=ship_a.id, order_item_id=oi_a.id, quantity=deliv_a)
    si_b = ShipmentItem(shipment_id=ship_b.id, order_item_id=oi_b.id, quantity=deliv_b)
    db.add_all([si_a, si_b])
    db.commit()

    return {
        "buyer_user": buyer_user,
        "buyer_customer": buyer_customer,
        "buyer_headers": buyer_headers,
        "guest_email": guest_email,
        "order": order,
        "payment": payment,
        "seller_a": seller_a,
        "seller_b": seller_b,
        "so_a": so_a,
        "so_b": so_b,
        "oi_a": oi_a,
        "oi_b": oi_b,
        "ship_a": ship_a,
        "ship_b": ship_b,
        "si_a": si_a,
        "si_b": si_b,
    }


def _block_all_razorpay(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("Razorpay must NOT be invoked during 4D-2 return workflows")

    for attr in (
        "get_razorpay_client",
        "create_razorpay_refund",
        "fetch_razorpay_refund",
        "fetch_razorpay_payment",
        "fetch_razorpay_order_payments",
        "verify_razorpay_signature",
        "verify_razorpay_webhook_signature",
    ):
        monkeypatch.setattr(payment_gateway, attr, _fail)

    monkeypatch.setattr(refund_service, "create_razorpay_refund", _fail)
    monkeypatch.setattr(refund_service, "fetch_razorpay_refund", _fail)
    monkeypatch.setattr(refund_service, "initiate_return_refund", _fail)


@pytest.fixture()
def pg_session_factory():
    """Provide a real PostgreSQL sessionmaker if PostgreSQL is reachable."""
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
        yield pg_engine, factory
    finally:
        pg_engine.dispose()


def _cleanup_pg_entities(
    db: Session,
    *,
    order_ids: list[uuid.UUID],
    variant_ids: list[uuid.UUID],
    business_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
    cart_ids: list[uuid.UUID],
    customer_ids: list[uuid.UUID] | None = None,
    store_ids: list[uuid.UUID] | None = None,
    product_ids: list[uuid.UUID] | None = None,
) -> None:
    db.rollback()
    if order_ids:
        ret_ids = list(
            db.execute(select(Return.id).where(Return.order_id.in_(order_ids))).scalars()
        )
        if ret_ids:
            db.execute(
                delete(ReturnTrackingEvent).where(ReturnTrackingEvent.return_id.in_(ret_ids))
            )
            db.execute(delete(ReturnItem).where(ReturnItem.return_id.in_(ret_ids)))
            db.execute(delete(Return).where(Return.id.in_(ret_ids)))

        ship_ids = list(
            db.execute(select(Shipment.id).where(Shipment.order_id.in_(order_ids))).scalars()
        )
        if ship_ids:
            db.execute(
                delete(ShipmentTrackingEvent).where(
                    ShipmentTrackingEvent.shipment_id.in_(ship_ids)
                )
            )
            db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(ship_ids)))
            db.execute(delete(Shipment).where(Shipment.id.in_(ship_ids)))

        db.execute(delete(Payment).where(Payment.order_id.in_(order_ids)))
        db.execute(delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        db.execute(delete(SellerOrder).where(SellerOrder.marketplace_order_id.in_(order_ids)))
        db.execute(delete(Order).where(Order.id.in_(order_ids)))

    if cart_ids:
        db.execute(delete(Cart).where(Cart.id.in_(cart_ids)))

    if variant_ids:
        inv_ids = list(
            db.execute(select(Inventory.id).where(Inventory.variant_id.in_(variant_ids))).scalars()
        )
        if inv_ids:
            db.execute(
                delete(InventoryMovement).where(InventoryMovement.inventory_id.in_(inv_ids))
            )
            db.execute(delete(Inventory).where(Inventory.id.in_(inv_ids)))
        db.execute(delete(ProductVariant).where(ProductVariant.id.in_(variant_ids)))

    if product_ids:
        db.execute(delete(Product).where(Product.id.in_(product_ids)))
    if store_ids:
        db.execute(delete(Store).where(Store.id.in_(store_ids)))
    if customer_ids:
        db.execute(delete(Customer).where(Customer.id.in_(customer_ids)))
    if business_ids:
        db.execute(
            delete(BusinessMembership).where(BusinessMembership.business_id.in_(business_ids))
        )
        db.execute(delete(Business).where(Business.id.in_(business_ids)))
    if user_ids:
        db.execute(delete(UserRole).where(UserRole.user_id.in_(user_ids)))
        db.execute(delete(User).where(User.id.in_(user_ids)))
    db.commit()


# =====================================================================
# 1. GUEST API RATE-LIMITING, NORMALIZATION & DATA-DISCLOSURE TESTS
# =====================================================================


@pytest.mark.parametrize(
    "endpoint_key",
    [
        "guest_shipments",
        "guest_create_return",
        "guest_order_returns_lookup",
        "guest_return_by_id",
        "guest_cancel_return",
    ],
)
def test_all_five_guest_return_endpoints_rate_limited_before_data_disclosure(
    client: TestClient,
    db_session: Session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
    monkeypatch,
    endpoint_key: str,
):
    """
    Verify every guest marketplace return endpoint enforces rate_limit_guest_lookup:
    - Exceeding limit returns HTTP 429 + valid positive integer Retry-After header.
    - Rate limiter dependency blocks BEFORE route service/DB execution runs (no guest data disclosed,
      no return created or cancelled when limited).
    - Separate client IP remains unblocked.
    """
    seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=True,
        qty_a=5,
    )
    order = seeded["order"]
    so_a = seeded["so_a"]
    si_a = seeded["si_a"]
    guest_email = seeded["guest_email"]

    # Seed one requested return for lookup and cancel tests.
    initial_ret_res = client.post(
        f"/marketplace/orders/guest/{order.order_number}/seller-orders/{so_a.id}/returns",
        json={
            "customer_email": guest_email,
            "reason": "Seeded requested return",
            "items": [{"shipment_item_id": str(si_a.id), "quantity": 1}],
        },
        headers={"X-Forwarded-For": "198.51.100.1"},
    )
    assert initial_ret_res.status_code == 201
    existing_ret_id = uuid.UUID(initial_ret_res.json()["id"])

    reset_rate_limiters()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)

    def _request_for(key: str, ip: str, *, valid_creds: bool = True):
        email = guest_email if valid_creds else "wrong.guest@example.com"
        hdrs = {"X-Forwarded-For": ip}
        if key == "guest_shipments":
            return client.post(
                "/marketplace/orders/guest-shipments",
                json={"order_number": order.order_number, "customer_email": email},
                headers=hdrs,
            )
        if key == "guest_create_return":
            return client.post(
                f"/marketplace/orders/guest/{order.order_number}/seller-orders/{so_a.id}/returns",
                json={
                    "customer_email": email,
                    "reason": "Rate-limit test",
                    "items": [{"shipment_item_id": str(si_a.id), "quantity": 1}],
                },
                headers=hdrs,
            )
        if key == "guest_order_returns_lookup":
            return client.post(
                f"/marketplace/orders/guest/{order.order_number}/returns/lookup",
                json={"customer_email": email},
                headers=hdrs,
            )
        if key == "guest_return_by_id":
            return client.post(
                f"/marketplace/returns/{existing_ret_id}/guest-lookup",
                json={"order_number": order.order_number, "customer_email": email},
                headers=hdrs,
            )
        assert key == "guest_cancel_return"
        return client.post(
            f"/marketplace/orders/guest/{order.order_number}/returns/{existing_ret_id}/cancel",
            json={"customer_email": email, "note": "Should not execute once limited"},
            headers=hdrs,
        )

    service_attr_by_key = {
        "guest_shipments": "list_guest_order_shipments",
        "guest_create_return": "create_guest_marketplace_return",
        "guest_order_returns_lookup": "list_guest_returns",
        "guest_return_by_id": "get_guest_return_by_id",
        "guest_cancel_return": "cancel_guest_marketplace_return",
    }

    ip_limited = "198.51.100.42"
    # Consume quota with invalid-credential probes (limit = 2).
    for _ in range(2):
        probe_res = _request_for(endpoint_key, ip_limited, valid_creds=False)
        assert probe_res.status_code == 404

    # Spy on the underlying return_service call inside marketplace_returns API module:
    # Even with VALID credentials on the 3rd request, dependency rate limiting fires FIRST.
    import app.api.marketplace_returns as mr_api

    service_calls = 0
    original_fn = getattr(mr_api, service_attr_by_key[endpoint_key])

    def _spy(*args, **kwargs):
        nonlocal service_calls
        service_calls += 1
        return original_fn(*args, **kwargs)

    monkeypatch.setattr(mr_api, service_attr_by_key[endpoint_key], _spy)

    blocked = _request_for(endpoint_key, ip_limited, valid_creds=True)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers
    retry_after = int(blocked.headers["Retry-After"])
    assert 1 <= retry_after <= 60
    assert service_calls == 0  # Rejected BEFORE DB lookup / guest data disclosure
    assert "tracking_number" not in blocked.text
    assert "return_number" not in blocked.text

    # Confirm no state mutation occurred from limited requests.
    db_session.expire_all()
    ret_after = db_session.get(Return, existing_ret_id)
    assert ret_after is not None
    assert ret_after.status == "requested"
    ret_count = db_session.execute(
        select(func.count(Return.id)).where(Return.order_id == order.id)
    ).scalar_one()
    assert ret_count == 1

    # Different IP still passes.
    allowed_other_ip = _request_for(endpoint_key, "198.51.100.99", valid_creds=True)
    assert allowed_other_ip.status_code in (200, 201)
    assert service_calls == 1


def test_guest_rate_limit_blocks_path_param_rotation_and_case_variation(
    client: TestClient,
    monkeypatch,
):
    """
    Rotating {order_number} / {return_id} path values or changing casing from the same IP
    must still hit the route-template rate limit rather than creating fresh buckets.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)

    parameterized_urls = [
        lambda i: (
            f"/marketplace/orders/guest/ORD-ROTATE-{i}/seller-orders/{uuid.uuid4()}/returns",
            {
                "customer_email": "probe@example.com",
                "reason": "Probe rotation",
                "items": [{"shipment_item_id": str(uuid.uuid4()), "quantity": 1}],
            },
        ),
        lambda i: (
            f"/marketplace/orders/guest/{'ord-case-a' if i % 2 else 'ORD-CASE-B-' + str(i)}/returns/lookup",
            {"customer_email": "probe@example.com"},
        ),
        lambda i: (
            f"/marketplace/returns/{uuid.uuid4()}/guest-lookup",
            {"order_number": f"ORD-{i}", "customer_email": "probe@example.com"},
        ),
        lambda i: (
            f"/marketplace/orders/guest/ORD-ROTATE-{i}/returns/{uuid.uuid4()}/cancel",
            {"customer_email": "probe@example.com"},
        ),
    ]

    for idx, url_builder in enumerate(parameterized_urls):
        reset_rate_limiters()
        ip = f"203.0.113.{10 + idx}"
        for attempt in range(3):
            url, body = url_builder(attempt)
            resp = client.post(url, json=body, headers={"X-Forwarded-For": ip})
            assert resp.status_code == 404

        url4, body4 = url_builder(99)
        limited = client.post(url4, json=body4, headers={"X-Forwarded-For": ip})
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) >= 1


def test_guest_normalization_and_registered_order_rejection_across_all_endpoints(
    client: TestClient,
    db_session: Session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
):
    """
    Verify normalized order_number + email works consistently across all 5 guest endpoints,
    path/body mismatches return 400, and registered orders are blocked with 403.
    """
    guest_seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=True,
        qty_a=3,
    )
    g_order = guest_seeded["order"]
    g_so_a = guest_seeded["so_a"]
    g_si_a = guest_seeded["si_a"]

    mixed_order_num = f"  {g_order.order_number.lower()}  "
    mixed_email = f"  {guest_seeded['guest_email'].upper()}  "

    # 1. Guest shipments (raw email + spaced order_number)
    ship_res = client.post(
        "/marketplace/orders/guest-shipments",
        json={"order_number": mixed_order_num, "customer_email": mixed_email},
    )
    assert ship_res.status_code == 200
    assert len(ship_res.json()) == 2

    # 2. Create return with lowercase path order_number + mixed-case email
    create_res = client.post(
        f"/marketplace/orders/guest/{g_order.order_number.lower()}/seller-orders/{g_so_a.id}/returns",
        json={
            "customer_email": mixed_email,
            "reason": "Normalized guest return",
            "items": [{"shipment_item_id": str(g_si_a.id), "quantity": 1}],
        },
    )
    assert create_res.status_code == 201
    ret_id = create_res.json()["id"]

    # 3. Order-scoped lookup mismatch vs normalized match
    mismatch_lookup = client.post(
        f"/marketplace/orders/guest/{g_order.order_number}/returns/lookup",
        json={"order_number": "ORD-DIFFERENT", "customer_email": mixed_email},
    )
    assert mismatch_lookup.status_code == 400

    list_res = client.post(
        f"/marketplace/orders/guest/{g_order.order_number.lower()}/returns/lookup",
        json={"order_number": mixed_order_num, "customer_email": mixed_email},
    )
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1

    # 4. Return detail guest-lookup
    detail_res = client.post(
        f"/marketplace/returns/{ret_id}/guest-lookup",
        json={"order_number": mixed_order_num, "customer_email": mixed_email},
    )
    assert detail_res.status_code == 200
    assert detail_res.json()["id"] == ret_id

    # 5. Guest cancel with mismatched body order_number -> 400, then valid normalized cancel -> 200
    mismatch_cancel = client.post(
        f"/marketplace/orders/guest/{g_order.order_number}/returns/{ret_id}/cancel",
        json={"order_number": "ORD-OTHER", "customer_email": mixed_email},
    )
    assert mismatch_cancel.status_code == 400

    cancel_res = client.post(
        f"/marketplace/orders/guest/{g_order.order_number.lower()}/returns/{ret_id}/cancel",
        json={"order_number": mixed_order_num, "customer_email": mixed_email, "note": "Changed mind"},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "cancelled"

    # Registered customer order cannot be touched by ANY guest endpoint -> HTTP 403
    reg_seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=False,
        qty_a=3,
    )
    reg_order = reg_seeded["order"]
    reg_so_a = reg_seeded["so_a"]
    reg_si_a = reg_seeded["si_a"]
    reg_email = reg_order.customer_email

    reg_ret_res = client.post(
        f"/marketplace/orders/{reg_order.id}/seller-orders/{reg_so_a.id}/returns",
        headers=reg_seeded["buyer_headers"],
        json={
            "reason": "Registered return",
            "items": [{"shipment_item_id": str(reg_si_a.id), "quantity": 1}],
        },
    )
    assert reg_ret_res.status_code == 201
    reg_ret_id = reg_ret_res.json()["id"]

    for method_call in (
        lambda: client.post(
            "/marketplace/orders/guest-shipments",
            json={"order_number": reg_order.order_number, "customer_email": reg_email},
        ),
        lambda: client.post(
            f"/marketplace/orders/guest/{reg_order.order_number}/seller-orders/{reg_so_a.id}/returns",
            json={
                "customer_email": reg_email,
                "reason": "Guest hijack",
                "items": [{"shipment_item_id": str(reg_si_a.id), "quantity": 1}],
            },
        ),
        lambda: client.post(
            f"/marketplace/orders/guest/{reg_order.order_number}/returns/lookup",
            json={"customer_email": reg_email},
        ),
        lambda: client.post(
            f"/marketplace/returns/{reg_ret_id}/guest-lookup",
            json={"order_number": reg_order.order_number, "customer_email": reg_email},
        ),
        lambda: client.post(
            f"/marketplace/orders/guest/{reg_order.order_number}/returns/{reg_ret_id}/cancel",
            json={"customer_email": reg_email},
        ),
    ):
        resp = method_call()
        assert resp.status_code == 403


# =====================================================================
# 2. POSTGRESQL CONCURRENT RETURN CREATION & LOCK ORDERING
# =====================================================================


def _seed_pg_return_order(
    db: Session,
    *,
    delivered_qty_1: int = 5,
    delivered_qty_2: int | None = None,
    initial_stock: int = 10,
    with_second_inventory: bool = True,
) -> dict:
    user_seller = User(
        first_name="PG",
        last_name="Seller",
        email=f"pg_seller_{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("ValidPass1!"),
        is_active=True,
        is_verified=True,
    )
    user_buyer = User(
        first_name="PG",
        last_name="Buyer",
        email=f"pg_buyer_{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("ValidPass1!"),
        is_active=True,
        is_verified=True,
    )
    db.add_all([user_seller, user_buyer])
    db.flush()

    db.add_all(
        [
            UserRole(user_id=user_seller.id, role="SELLER"),
            UserRole(user_id=user_buyer.id, role="CUSTOMER"),
        ]
    )

    biz = Business(
        name="PG Return Seller",
        slug=f"pg-ret-biz-{uuid.uuid4().hex[:10]}",
        business_type="retail",
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.flush()

    db.add(BusinessMembership(user_id=user_seller.id, business_id=biz.id, role="owner", status="active"))
    store = Store(
        business_id=biz.id,
        name="PG Store",
        slug=f"pg-store-{uuid.uuid4().hex[:10]}",
        status="active",
    )
    db.add(store)
    db.flush()

    customer = Customer(
        business_id=None,
        user_id=user_buyer.id,
        first_name="PG",
        last_name="Buyer",
        email=user_buyer.email,
        phone="9876543210",
        status="active",
    )
    db.add(customer)
    db.flush()

    product = Product(
        business_id=biz.id,
        store_id=store.id,
        name="PG Product",
        slug=f"pg-prod-{uuid.uuid4().hex[:10]}",
        status="active",
    )
    db.add(product)
    db.flush()

    v1 = ProductVariant(
        product_id=product.id,
        name="V1",
        sku=f"PG-V1-{uuid.uuid4().hex[:8]}",
        price=Decimal("200.00"),
        status="active",
    )
    variants = [v1]
    if delivered_qty_2 is not None:
        v2 = ProductVariant(
            product_id=product.id,
            name="V2",
            sku=f"PG-V2-{uuid.uuid4().hex[:8]}",
            price=Decimal("300.00"),
            status="active",
        )
        variants.append(v2)
    db.add_all(variants)
    db.flush()

    inventories = [
        Inventory(variant_id=v1.id, quantity_on_hand=initial_stock, reserved_quantity=0)
    ]
    if delivered_qty_2 is not None and with_second_inventory:
        inventories.append(
            Inventory(variant_id=variants[1].id, quantity_on_hand=initial_stock, reserved_quantity=0)
        )
    db.add_all(inventories)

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

    total = Decimal("200.00") * delivered_qty_1
    if delivered_qty_2 is not None:
        total += Decimal("300.00") * delivered_qty_2

    order = Order(
        order_number=f"ORD-PG-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id,
        customer_name="PG Buyer",
        customer_email=user_buyer.email,
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=total,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total,
        status="delivered",
        payment_status="paid",
        refund_status="none",
    )
    db.add(order)
    db.flush()

    so = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-PG-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        currency="INR",
        subtotal=total,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=total,
        status="delivered",
        refund_status="none",
    )
    db.add(so)
    db.flush()

    oi_1 = OrderItem(
        order_id=order.id,
        seller_order_id=so.id,
        product_id=product.id,
        variant_id=v1.id,
        product_name=product.name,
        variant_name=v1.name,
        sku=v1.sku,
        quantity=delivered_qty_1,
        unit_price=Decimal("200.00"),
        line_total=Decimal("200.00") * delivered_qty_1,
    )
    order_items = [oi_1]
    if delivered_qty_2 is not None:
        oi_2 = OrderItem(
            order_id=order.id,
            seller_order_id=so.id,
            product_id=product.id,
            variant_id=variants[1].id,
            product_name=product.name,
            variant_name=variants[1].name,
            sku=variants[1].sku,
            quantity=delivered_qty_2,
            unit_price=Decimal("300.00"),
            line_total=Decimal("300.00") * delivered_qty_2,
        )
        order_items.append(oi_2)
    db.add_all(order_items)
    db.flush()

    shipment = Shipment(
        business_id=biz.id,
        order_id=order.id,
        seller_order_id=so.id,
        inventory_consumed=True,
        shipment_number=f"SHP-PG-{uuid.uuid4().hex[:8].upper()}",
        carrier="Delhivery",
        status="delivered",
        shipping_address=_shipping_address(),
    )
    db.add(shipment)
    db.flush()

    si_1 = ShipmentItem(shipment_id=shipment.id, order_item_id=oi_1.id, quantity=delivered_qty_1)
    shipment_items = [si_1]
    if delivered_qty_2 is not None:
        si_2 = ShipmentItem(
            shipment_id=shipment.id, order_item_id=order_items[1].id, quantity=delivered_qty_2
        )
        shipment_items.append(si_2)
    db.add_all(shipment_items)
    db.commit()

    return {
        "user_ids": [user_seller.id, user_buyer.id],
        "business_id": biz.id,
        "store_id": store.id,
        "product_id": product.id,
        "customer_id": customer.id,
        "cart_id": cart.id,
        "order_id": order.id,
        "seller_order_id": so.id,
        "buyer_user_id": user_buyer.id,
        "variant_ids": [v.id for v in variants],
        "shipment_item_ids": [si.id for si in shipment_items],
    }


def test_pg_concurrent_three_way_multi_item_return_creation_and_lock_order(pg_session_factory):
    """
    3 concurrent PostgreSQL sessions race for (item1=2, item2=2) out of (5, 4) delivered units.
    At most 2 can succeed; the 3rd must lose with ValueError cleanly without deadlocks.
    Also captures real PostgreSQL FOR UPDATE SQL statements to prove canonical lock order:
    orders -> seller_orders -> returns, with ZERO FOR UPDATE locks on shipments/shipment_items.
    """
    pg_engine, factory = pg_session_factory
    setup_db = factory()
    seeded = None
    try:
        seeded = _seed_pg_return_order(setup_db, delivered_qty_1=5, delivered_qty_2=4)
        si1_id, si2_id = seeded["shipment_item_ids"]

        barrier = threading.Barrier(3)

        def _worker():
            worker_db = factory()
            try:
                barrier.wait(timeout=10)
                ret = create_marketplace_return(
                    worker_db,
                    order_id=seeded["order_id"],
                    seller_order_id=seeded["seller_order_id"],
                    customer_id=seeded["customer_id"],
                    requested_by_user_id=seeded["buyer_user_id"],
                    return_data=ReturnCreate(
                        reason="Concurrent multi-item request",
                        items=[
                            ReturnItemCreate(shipment_item_id=si1_id, quantity=2),
                            ReturnItemCreate(shipment_item_id=si2_id, quantity=2),
                        ],
                    ),
                )
                return ("ok", ret.id)
            except ValueError as exc:
                worker_db.rollback()
                return ("error", str(exc))
            finally:
                worker_db.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = [f.result() for f in [pool.submit(_worker) for _ in range(3)]]

        successes = [r for r in results if r[0] == "ok"]
        errors = [r for r in results if r[0] == "error"]
        assert len(successes) == 2
        assert len(errors) == 1
        assert "remain eligible for return" in errors[0][1]

        # Verify persisted DB totals strictly match winning requests (4 units each).
        verify_db = factory()
        try:
            qty1 = verify_db.execute(
                select(func.coalesce(func.sum(ReturnItem.quantity), 0)).where(
                    ReturnItem.shipment_item_id == si1_id
                )
            ).scalar_one()
            qty2 = verify_db.execute(
                select(func.coalesce(func.sum(ReturnItem.quantity), 0)).where(
                    ReturnItem.shipment_item_id == si2_id
                )
            ).scalar_one()
            assert qty1 == 4
            assert qty2 == 4
        finally:
            verify_db.close()

        # Verify real PostgreSQL SELECT ... FOR UPDATE acquisition order for a subsequent request
        # taking the final 1 remaining unit of item 1 (when active sibling returns already exist).
        for_update_sql: list[str] = []

        def _capture_sql(conn, cursor, statement, parameters, context, executemany):
            if "FOR UPDATE" in statement.upper():
                for_update_sql.append(statement)

        event.listen(pg_engine, "before_cursor_execute", _capture_sql)
        lock_db = factory()
        try:
            last_ret = create_marketplace_return(
                lock_db,
                order_id=seeded["order_id"],
                seller_order_id=seeded["seller_order_id"],
                customer_id=seeded["customer_id"],
                requested_by_user_id=seeded["buyer_user_id"],
                return_data=ReturnCreate(
                    reason="Lock order capture",
                    items=[ReturnItemCreate(shipment_item_id=si1_id, quantity=1)],
                ),
            )
            assert last_ret.status == "requested"
        finally:
            event.remove(pg_engine, "before_cursor_execute", _capture_sql)
            lock_db.close()

        assert len(for_update_sql) >= 3
        locked_tables = []
        for stmt in for_update_sql:
            upper = stmt.upper()
            assert "FROM SHIPMENTS" not in upper
            assert "FROM SHIPMENT_ITEMS" not in upper
            if "FROM ORDERS" in upper:
                locked_tables.append("orders")
            elif "FROM SELLER_ORDERS" in upper:
                assert "ORDER BY SELLER_ORDERS.ID ASC" in upper
                locked_tables.append("seller_orders")
            elif "FROM RETURNS" in upper:
                assert "ORDER BY RETURNS.ID ASC" in upper
                locked_tables.append("returns")

        assert locked_tables[:3] == ["orders", "seller_orders", "returns"]
    finally:
        if seeded is not None:
            _cleanup_pg_entities(
                setup_db,
                order_ids=[seeded["order_id"]],
                variant_ids=seeded["variant_ids"],
                business_ids=[seeded["business_id"]],
                user_ids=seeded["user_ids"],
                cart_ids=[seeded["cart_id"]],
                customer_ids=[seeded["customer_id"]],
                store_ids=[seeded["store_id"]],
                product_ids=[seeded["product_id"]],
            )
        setup_db.close()


# =====================================================================
# 3. POSTGRESQL CONCURRENT RETURN COMPLETION & ATOMICITY TESTS
# =====================================================================


def _advance_pg_return_to_inspected(
    db: Session,
    *,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    restocks_by_item_id: dict[uuid.UUID, int],
) -> None:
    approve_return(db, business_id, return_id, ReturnApproval(decision_notes="ok"))
    for st in ("pickup_scheduled", "picked_up", "received"):
        update_return_status(db, business_id, return_id, st)
    inspect_return(
        db,
        business_id,
        return_id,
        ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=item_id,
                    item_condition="good",
                    restock_quantity=qty,
                )
                for item_id, qty in restocks_by_item_id.items()
            ]
        ),
    )


def test_pg_concurrent_completion_shared_variants_across_returns_no_deadlock(pg_session_factory):
    """
    Two separate Returns (on two Orders) share the SAME two Inventory variants in opposite item order:
      - Return 1: [var_high: +2, var_low: +3]
      - Return 2: [var_low: +4, var_high: +5]
    Completing them simultaneously across PostgreSQL sessions must lock inventories in variant_id ASC
    order without deadlocking, combine inventory stock accurately, and produce valid sequential
    InventoryMovement.quantity_after values.
    """
    pg_engine, factory = pg_session_factory
    setup_db = factory()
    s1 = None
    order2_id = None
    cart2_id = None
    try:
        s1 = _seed_pg_return_order(
            setup_db, delivered_qty_1=5, delivered_qty_2=5, initial_stock=10
        )
        v1_id, v2_id = s1["variant_ids"]
        var_low = min(v1_id, v2_id)
        var_high = max(v1_id, v2_id)

        # Map shipment items for Order 1 by variant UUID.
        si_rows_1 = list(
            setup_db.execute(
                select(ShipmentItem, OrderItem.variant_id)
                .join(OrderItem, OrderItem.id == ShipmentItem.order_item_id)
                .where(ShipmentItem.id.in_(s1["shipment_item_ids"]))
            ).all()
        )
        si1_by_var = {vid: si.id for si, vid in si_rows_1}

        # Create second Order + SellerOrder + Shipment under same seller/variants.
        cart2 = Cart(
            business_id=None,
            store_id=None,
            customer_id=s1["customer_id"],
            session_id=uuid.uuid4(),
            status="checked_out",
            currency="INR",
            expires_at=datetime.now(timezone.utc),
        )
        setup_db.add(cart2)
        setup_db.flush()
        cart2_id = cart2.id

        order2 = Order(
            order_number=f"ORD-PG2-{uuid.uuid4().hex[:8].upper()}",
            business_id=None,
            store_id=None,
            cart_id=cart2.id,
            customer_id=s1["customer_id"],
            customer_name="PG Buyer",
            customer_email="pg_buyer2@example.com",
            customer_phone="9876543210",
            shipping_address=_shipping_address(),
            currency="INR",
            subtotal=Decimal("2500.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("2500.00"),
            status="delivered",
            payment_status="paid",
            refund_status="none",
        )
        setup_db.add(order2)
        setup_db.flush()
        order2_id = order2.id

        so2 = SellerOrder(
            marketplace_order_id=order2.id,
            seller_order_number=f"SO-PG2-{uuid.uuid4().hex[:8].upper()}",
            business_id=s1["business_id"],
            store_id=s1["store_id"],
            currency="INR",
            subtotal=Decimal("2500.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("2500.00"),
            status="delivered",
            refund_status="none",
        )
        setup_db.add(so2)
        setup_db.flush()

        oi2_low = OrderItem(
            order_id=order2.id,
            seller_order_id=so2.id,
            product_id=s1["product_id"],
            variant_id=var_low,
            product_name="PG Product",
            variant_name="Low",
            sku="LOW",
            quantity=5,
            unit_price=Decimal("200.00"),
            line_total=Decimal("1000.00"),
        )
        oi2_high = OrderItem(
            order_id=order2.id,
            seller_order_id=so2.id,
            product_id=s1["product_id"],
            variant_id=var_high,
            product_name="PG Product",
            variant_name="High",
            sku="HIGH",
            quantity=5,
            unit_price=Decimal("300.00"),
            line_total=Decimal("1500.00"),
        )
        setup_db.add_all([oi2_low, oi2_high])
        setup_db.flush()

        ship2 = Shipment(
            business_id=s1["business_id"],
            order_id=order2.id,
            seller_order_id=so2.id,
            inventory_consumed=True,
            shipment_number=f"SHP-PG2-{uuid.uuid4().hex[:8].upper()}",
            carrier="Delhivery",
            status="delivered",
            shipping_address=_shipping_address(),
        )
        setup_db.add(ship2)
        setup_db.flush()

        si2_low = ShipmentItem(shipment_id=ship2.id, order_item_id=oi2_low.id, quantity=5)
        si2_high = ShipmentItem(shipment_id=ship2.id, order_item_id=oi2_high.id, quantity=5)
        setup_db.add_all([si2_low, si2_high])
        setup_db.commit()

        # Create Return 1 (high first, then low) and Return 2 (low first, then high) -> inspect both.
        ret1 = create_marketplace_return(
            setup_db,
            order_id=s1["order_id"],
            seller_order_id=s1["seller_order_id"],
            customer_id=s1["customer_id"],
            requested_by_user_id=s1["buyer_user_id"],
            return_data=ReturnCreate(
                reason="Shared variants R1",
                items=[
                    ReturnItemCreate(shipment_item_id=si1_by_var[var_high], quantity=2),
                    ReturnItemCreate(shipment_item_id=si1_by_var[var_low], quantity=3),
                ],
            ),
        )
        ret1_restocks = {
            ri.id: (2 if ri.shipment_item_id == si1_by_var[var_high] else 3)
            for ri in ret1.items
        }
        _advance_pg_return_to_inspected(
            setup_db,
            business_id=s1["business_id"],
            return_id=ret1.id,
            restocks_by_item_id=ret1_restocks,
        )

        ret2 = create_marketplace_return(
            setup_db,
            order_id=order2.id,
            seller_order_id=so2.id,
            customer_id=s1["customer_id"],
            requested_by_user_id=s1["buyer_user_id"],
            return_data=ReturnCreate(
                reason="Shared variants R2",
                items=[
                    ReturnItemCreate(shipment_item_id=si2_low.id, quantity=4),
                    ReturnItemCreate(shipment_item_id=si2_high.id, quantity=5),
                ],
            ),
        )
        ret2_restocks = {
            ri.id: (4 if ri.shipment_item_id == si2_low.id else 5)
            for ri in ret2.items
        }
        _advance_pg_return_to_inspected(
            setup_db,
            business_id=s1["business_id"],
            return_id=ret2.id,
            restocks_by_item_id=ret2_restocks,
        )

        # Capture SELECT ... FOR UPDATE SQL across concurrent completions.
        captured_inv_locks: list[str] = []
        lock_capture_guard = threading.Lock()

        def _capture_inv_sql(conn, cursor, statement, parameters, context, executemany):
            upper = statement.upper()
            if "FOR UPDATE" in upper and "FROM INVENTORIES" in upper:
                with lock_capture_guard:
                    captured_inv_locks.append(statement)

        event.listen(pg_engine, "before_cursor_execute", _capture_inv_sql)
        barrier = threading.Barrier(2)

        def _complete_worker(target_return_id: uuid.UUID):
            worker_db = factory()
            try:
                barrier.wait(timeout=10)
                completed = complete_return(worker_db, s1["business_id"], target_return_id)
                return ("ok", completed.status)
            finally:
                worker_db.close()

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_complete_worker, ret1.id)
                f2 = pool.submit(_complete_worker, ret2.id)
                res1, res2 = f1.result(), f2.result()
        finally:
            event.remove(pg_engine, "before_cursor_execute", _capture_inv_sql)

        assert res1 == ("ok", "completed")
        assert res2 == ("ok", "completed")

        assert len(captured_inv_locks) == 2
        for stmt in captured_inv_locks:
            assert "ORDER BY INVENTORIES.VARIANT_ID ASC" in stmt.upper()

        verify_db = factory()
        try:
            inv_low = verify_db.execute(
                select(Inventory).where(Inventory.variant_id == var_low)
            ).scalar_one()
            inv_high = verify_db.execute(
                select(Inventory).where(Inventory.variant_id == var_high)
            ).scalar_one()
            assert inv_low.quantity_on_hand == 17  # 10 + 3 + 4
            assert inv_high.quantity_on_hand == 17  # 10 + 2 + 5

            mvs_low = list(
                verify_db.execute(
                    select(InventoryMovement)
                    .where(InventoryMovement.inventory_id == inv_low.id)
                    .order_by(InventoryMovement.quantity_after.asc())
                ).scalars()
            )
            mvs_high = list(
                verify_db.execute(
                    select(InventoryMovement)
                    .where(InventoryMovement.inventory_id == inv_high.id)
                    .order_by(InventoryMovement.quantity_after.asc())
                ).scalars()
            )
            assert [(m.quantity_change, m.quantity_after) for m in mvs_low] in (
                [(3, 13), (4, 17)],
                [(4, 14), (3, 17)],
            )
            assert [(m.quantity_change, m.quantity_after) for m in mvs_high] in (
                [(2, 12), (5, 17)],
                [(5, 15), (2, 17)],
            )
            assert all(m.movement_type == "return" for m in mvs_low + mvs_high)
        finally:
            verify_db.close()
    finally:
        if s1 is not None:
            o_ids = [s1["order_id"]] + ([order2_id] if order2_id else [])
            c_ids = [s1["cart_id"]] + ([cart2_id] if cart2_id else [])
            _cleanup_pg_entities(
                setup_db,
                order_ids=o_ids,
                variant_ids=s1["variant_ids"],
                business_ids=[s1["business_id"]],
                user_ids=s1["user_ids"],
                cart_ids=c_ids,
                customer_ids=[s1["customer_id"]],
                store_ids=[s1["store_id"]],
                product_ids=[s1["product_id"]],
            )
        setup_db.close()


def test_pg_concurrent_duplicate_completion_multi_variant_restocks_once(pg_session_factory):
    """
    Two concurrent PostgreSQL sessions attempt complete_return on the SAME inspected multi-variant
    return simultaneously. Exactly 1 succeeds, 1 raises ValueError, and inventory restocks ONCE.
    """
    _, factory = pg_session_factory
    setup_db = factory()
    s = None
    try:
        s = _seed_pg_return_order(setup_db, delivered_qty_1=5, delivered_qty_2=5, initial_stock=10)
        si1_id, si2_id = s["shipment_item_ids"]
        v1_id, v2_id = s["variant_ids"]

        ret = create_marketplace_return(
            setup_db,
            order_id=s["order_id"],
            seller_order_id=s["seller_order_id"],
            customer_id=s["customer_id"],
            requested_by_user_id=s["buyer_user_id"],
            return_data=ReturnCreate(
                reason="Concurrent duplicate completion",
                items=[
                    ReturnItemCreate(shipment_item_id=si1_id, quantity=2),
                    ReturnItemCreate(shipment_item_id=si2_id, quantity=3),
                ],
            ),
        )
        restocks = {
            ri.id: (2 if ri.shipment_item_id == si1_id else 3)
            for ri in ret.items
        }
        _advance_pg_return_to_inspected(
            setup_db, business_id=s["business_id"], return_id=ret.id, restocks_by_item_id=restocks
        )

        barrier = threading.Barrier(2)

        def _worker():
            wdb = factory()
            try:
                barrier.wait(timeout=10)
                done = complete_return(wdb, s["business_id"], ret.id)
                return ("ok", done.status)
            except ValueError as exc:
                wdb.rollback()
                return ("error", str(exc))
            finally:
                wdb.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(_worker) for _ in range(2)]
            res = [f.result() for f in futures]

        assert sorted(r[0] for r in res) == ["error", "ok"]
        err_msg = [r[1] for r in res if r[0] == "error"][0]
        assert "Only inspected returns can be completed" in err_msg

        # Sequential retry after completion also raises cleanly without extra stock changes.
        retry_db = factory()
        try:
            with pytest.raises(ValueError, match="Only inspected returns can be completed"):
                complete_return(retry_db, s["business_id"], ret.id)
        finally:
            retry_db.close()

        vdb = factory()
        try:
            inv1 = vdb.execute(select(Inventory).where(Inventory.variant_id == v1_id)).scalar_one()
            inv2 = vdb.execute(select(Inventory).where(Inventory.variant_id == v2_id)).scalar_one()
            assert inv1.quantity_on_hand == 12
            assert inv2.quantity_on_hand == 13
            mv_count = vdb.execute(
                select(func.count(InventoryMovement.id)).where(
                    InventoryMovement.inventory_id.in_([inv1.id, inv2.id])
                )
            ).scalar_one()
            assert mv_count == 2
        finally:
            vdb.close()
    finally:
        if s is not None:
            _cleanup_pg_entities(
                setup_db,
                order_ids=[s["order_id"]],
                variant_ids=s["variant_ids"],
                business_ids=[s["business_id"]],
                user_ids=s["user_ids"],
                cart_ids=[s["cart_id"]],
                customer_ids=[s["customer_id"]],
                store_ids=[s["store_id"]],
                product_ids=[s["product_id"]],
            )
        setup_db.close()


def test_pg_complete_return_atomic_rollback_when_inventory_missing(pg_session_factory):
    """
    If one ReturnItem variant has no Inventory row, complete_return must fail atomically:
    neither the healthy variant's Inventory nor Return.status may mutate, and 0 movements persist.
    """
    _, factory = pg_session_factory
    setup_db = factory()
    s = None
    try:
        s = _seed_pg_return_order(
            setup_db,
            delivered_qty_1=3,
            delivered_qty_2=3,
            initial_stock=10,
            with_second_inventory=False,
        )
        si1_id, si2_id = s["shipment_item_ids"]
        v1_id = s["variant_ids"][0]

        ret = create_marketplace_return(
            setup_db,
            order_id=s["order_id"],
            seller_order_id=s["seller_order_id"],
            customer_id=s["customer_id"],
            requested_by_user_id=s["buyer_user_id"],
            return_data=ReturnCreate(
                reason="Missing second inventory rollback check",
                items=[
                    ReturnItemCreate(shipment_item_id=si1_id, quantity=2),
                    ReturnItemCreate(shipment_item_id=si2_id, quantity=2),
                ],
            ),
        )
        _advance_pg_return_to_inspected(
            setup_db,
            business_id=s["business_id"],
            return_id=ret.id,
            restocks_by_item_id={ri.id: 2 for ri in ret.items},
        )

        fail_db = factory()
        try:
            with pytest.raises(ValueError, match="Inventory record not found for variant"):
                complete_return(fail_db, s["business_id"], ret.id)
        finally:
            fail_db.close()

        vdb = factory()
        try:
            inv1 = vdb.execute(select(Inventory).where(Inventory.variant_id == v1_id)).scalar_one()
            refreshed_ret = vdb.get(Return, ret.id)
            assert inv1.quantity_on_hand == 10
            assert refreshed_ret is not None
            assert refreshed_ret.status == "inspected"
            assert refreshed_ret.completed_at is None
            mv_count = vdb.execute(
                select(func.count(InventoryMovement.id)).where(
                    InventoryMovement.inventory_id == inv1.id
                )
            ).scalar_one()
            assert mv_count == 0
        finally:
            vdb.close()
    finally:
        if s is not None:
            _cleanup_pg_entities(
                setup_db,
                order_ids=[s["order_id"]],
                variant_ids=s["variant_ids"],
                business_ids=[s["business_id"]],
                user_ids=s["user_ids"],
                cart_ids=[s["cart_id"]],
                customer_ids=[s["customer_id"]],
                store_ids=[s["store_id"]],
                product_ids=[s["product_id"]],
            )
        setup_db.close()


# =====================================================================
# 4. FINANCIAL ISOLATION TESTS ACROSS ALL 4D-2 ENDPOINTS
# =====================================================================


def test_all_4d2_operations_preserve_financial_isolation(
    client: TestClient,
    db_session: Session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
    monkeypatch,
):
    """
    Exercise customer create/cancel, guest create/cancel, seller approve/reject/status/inspect/complete,
    and admin list/detail. Verify zero Refund, zero SellerLedgerEntry, zero Razorpay calls, and unchanged
    Payment.status, Order.payment_status, Order.refund_status, and SellerOrder.refund_status.
    """
    _block_all_razorpay(monkeypatch)
    admin = create_marketplace_admin()
    admin_headers = auth_headers(admin)

    cust_seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=False,
        qty_a=4,
    )
    guest_seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=True,
        qty_a=3,
    )

    c_order = cust_seeded["order"]
    c_payment = cust_seeded["payment"]
    c_so_a = cust_seeded["so_a"]
    c_so_b = cust_seeded["so_b"]
    c_si_a = cust_seeded["si_a"]
    c_hdrs = cust_seeded["buyer_headers"]
    s_a_hdrs = cust_seeded["seller_a"]["owner_headers"]
    s_a_biz_id = cust_seeded["seller_a"]["business"].id

    g_order = guest_seeded["order"]
    g_payment = guest_seeded["payment"]
    g_so_a = guest_seeded["so_a"]
    g_si_a = guest_seeded["si_a"]
    g_email = guest_seeded["guest_email"]

    def _assert_no_financial_effects():
        db_session.expire_all()
        assert db_session.execute(select(func.count(Refund.id))).scalar_one() == 0
        assert db_session.execute(select(func.count(SellerLedgerEntry.id))).scalar_one() == 0
        for o in (c_order, g_order):
            refreshed_o = db_session.get(Order, o.id)
            assert refreshed_o.payment_status == "paid"
            assert refreshed_o.refund_status == "none"
        for p in (c_payment, g_payment):
            assert db_session.get(Payment, p.id).status == "captured"
        for so in (c_so_a, c_so_b, g_so_a, guest_seeded["so_b"]):
            assert db_session.get(SellerOrder, so.id).refund_status == "none"

    # 1. Customer create + cancel
    r_cust_cancel = client.post(
        f"/marketplace/orders/{c_order.id}/seller-orders/{c_so_a.id}/returns",
        headers=c_hdrs,
        json={
            "reason": "Cancel path",
            "items": [{"shipment_item_id": str(c_si_a.id), "quantity": 1}],
        },
    )
    assert r_cust_cancel.status_code == 201
    _assert_no_financial_effects()

    cancel_res = client.post(
        f"/marketplace/returns/{r_cust_cancel.json()['id']}/cancel",
        headers=c_hdrs,
        json={"note": "Keeping item"},
    )
    assert cancel_res.status_code == 200
    _assert_no_financial_effects()

    # 2. Guest create + cancel
    r_guest = client.post(
        f"/marketplace/orders/guest/{g_order.order_number}/seller-orders/{g_so_a.id}/returns",
        json={
            "customer_email": g_email,
            "reason": "Guest path",
            "items": [{"shipment_item_id": str(g_si_a.id), "quantity": 1}],
        },
    )
    assert r_guest.status_code == 201
    _assert_no_financial_effects()

    g_cancel = client.post(
        f"/marketplace/orders/guest/{g_order.order_number}/returns/{r_guest.json()['id']}/cancel",
        json={"customer_email": g_email, "note": "Keep"},
    )
    assert g_cancel.status_code == 200
    _assert_no_financial_effects()

    # 3. Full seller completion flow (approve -> pickup -> picked_up -> received -> inspect -> complete)
    r_complete = client.post(
        f"/marketplace/orders/{c_order.id}/seller-orders/{c_so_a.id}/returns",
        headers=c_hdrs,
        json={
            "reason": "Full completion path",
            "items": [{"shipment_item_id": str(c_si_a.id), "quantity": 2}],
        },
    )
    assert r_complete.status_code == 201
    ret_id = r_complete.json()["id"]
    ri_id = r_complete.json()["items"][0]["id"]

    assert (
        client.patch(
            f"/businesses/{s_a_biz_id}/returns/{ret_id}/approve",
            headers=s_a_hdrs,
            json={"decision_notes": "Approved"},
        ).status_code
        == 200
    )
    for st in ("pickup_scheduled", "picked_up", "received"):
        assert (
            client.patch(
                f"/businesses/{s_a_biz_id}/returns/{ret_id}/status",
                headers=s_a_hdrs,
                json={"status": st},
            ).status_code
            == 200
        )
    assert (
        client.patch(
            f"/businesses/{s_a_biz_id}/returns/{ret_id}/inspect",
            headers=s_a_hdrs,
            json={
                "items": [
                    {
                        "return_item_id": ri_id,
                        "item_condition": "good",
                        "restock_quantity": 2,
                    }
                ]
            },
        ).status_code
        == 200
    )
    comp_res = client.post(
        f"/businesses/{s_a_biz_id}/returns/{ret_id}/complete",
        headers=s_a_hdrs,
    )
    assert comp_res.status_code == 200
    assert comp_res.json()["status"] == "completed"
    _assert_no_financial_effects()

    # 4. Seller reject flow
    r_rej = client.post(
        f"/marketplace/orders/{c_order.id}/seller-orders/{c_so_a.id}/returns",
        headers=c_hdrs,
        json={
            "reason": "Reject path",
            "items": [{"shipment_item_id": str(c_si_a.id), "quantity": 1}],
        },
    )
    assert r_rej.status_code == 201
    assert (
        client.patch(
            f"/businesses/{s_a_biz_id}/returns/{r_rej.json()['id']}/reject",
            headers=s_a_hdrs,
            json={"decision_notes": "Out of policy"},
        ).status_code
        == 200
    )
    _assert_no_financial_effects()

    # 5. Admin list and detail
    assert client.get("/admin/returns", headers=admin_headers).status_code == 200
    assert client.get(f"/admin/returns/{ret_id}", headers=admin_headers).status_code == 200
    _assert_no_financial_effects()


# =====================================================================
# 5. LEGACY SINGLE-BUSINESS RETURN & REFUND COMPATIBILITY
# =====================================================================


def test_legacy_single_business_returns_and_refund_compatibility(
    client: TestClient,
    db_session: Session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    create_customer,
    auth_headers,
    monkeypatch,
):
    """
    Verify legacy single-business return creation, approval/rejection, inspection, completion,
    HTTP 400 validation contracts, and legacy refund endpoint (HTTP 200) remain preserved.
    Also confirm legacy refund/return endpoints reject marketplace returns/orders with 403.
    """
    owner = create_user(email="legacy.owner@example.com")
    biz, _ = create_business_with_membership(
        user=owner, role="owner", name="LegacyBiz", slug=f"leg-{uuid.uuid4().hex[:6]}"
    )
    store = create_store(business=biz, name="Legacy Store", slug=f"legst-{uuid.uuid4().hex[:6]}")
    prod = create_product(business=biz, store=store, name="Legacy Shirt")
    var = create_variant(product=prod, name="M", sku=f"LEG-{uuid.uuid4().hex[:6]}", price=Decimal("400.00"))
    inv = Inventory(variant_id=var.id, quantity_on_hand=15, reserved_quantity=0)
    db_session.add(inv)
    cust = create_customer(business=biz, email="legacy.buyer@example.com")
    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        customer_id=cust.id,
        session_id=uuid.uuid4(),
        status="checked_out",
        currency="INR",
        expires_at=datetime.now(timezone.utc),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=f"ORD-LEG-{uuid.uuid4().hex[:8].upper()}",
        business_id=biz.id,
        store_id=store.id,
        cart_id=cart.id,
        customer_id=cust.id,
        customer_name="Legacy Buyer",
        customer_email=cust.email,
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=Decimal("1200.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("1200.00"),
        status="delivered",
        payment_status="paid",
        refund_status="none",
    )
    db_session.add(order)
    db_session.flush()

    oi = OrderItem(
        order_id=order.id,
        seller_order_id=None,
        product_id=prod.id,
        variant_id=var.id,
        product_name=prod.name,
        variant_name=var.name,
        sku=var.sku,
        quantity=3,
        unit_price=Decimal("400.00"),
        line_total=Decimal("1200.00"),
    )
    db_session.add(oi)
    db_session.flush()

    payment = Payment(
        order_id=order.id,
        business_id=biz.id,
        store_id=store.id,
        payment_number=f"PAY-LEG-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_leg_{uuid.uuid4().hex[:8]}",
        provider_payment_id=f"pay_leg_{uuid.uuid4().hex[:8]}",
        amount=Decimal("1200.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(payment)
    ship = Shipment(
        business_id=biz.id,
        order_id=order.id,
        seller_order_id=None,
        inventory_consumed=True,
        shipment_number=f"SHP-LEG-{uuid.uuid4().hex[:8].upper()}",
        carrier="Delhivery",
        status="delivered",
        shipping_address=_shipping_address(),
    )
    db_session.add(ship)
    db_session.flush()
    si = ShipmentItem(shipment_id=ship.id, order_item_id=oi.id, quantity=3)
    db_session.add(si)
    db_session.commit()

    hdrs = auth_headers(owner)

    # Create legacy return #1 (qty=2) -> full completion + legacy refund
    create_1 = client.post(
        f"/businesses/{biz.id}/orders/{order.id}/returns",
        headers=hdrs,
        json={
            "reason": "Too small",
            "items": [{"shipment_item_id": str(si.id), "quantity": 2}],
        },
    )
    assert create_1.status_code == 201
    assert create_1.json()["seller_order_id"] is None
    ret1_id = create_1.json()["id"]
    ri1_id = create_1.json()["items"][0]["id"]

    # Approve + repeated approve 400 contract
    assert (
        client.patch(
            f"/businesses/{biz.id}/returns/{ret1_id}/approve",
            headers=hdrs,
            json={"decision_notes": "ok"},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/businesses/{biz.id}/returns/{ret1_id}/approve",
            headers=hdrs,
            json={"decision_notes": "dup"},
        ).status_code
        == 400
    )

    # Invalid premature complete -> 400
    assert (
        client.post(f"/businesses/{biz.id}/returns/{ret1_id}/complete", headers=hdrs).status_code
        == 400
    )

    for st in ("pickup_scheduled", "picked_up", "received"):
        assert (
            client.patch(
                f"/businesses/{biz.id}/returns/{ret1_id}/status",
                headers=hdrs,
                json={"status": st},
            ).status_code
            == 200
        )

    assert (
        client.patch(
            f"/businesses/{biz.id}/returns/{ret1_id}/inspect",
            headers=hdrs,
            json={
                "items": [
                    {
                        "return_item_id": ri1_id,
                        "item_condition": "good",
                        "restock_quantity": 2,
                    }
                ]
            },
        ).status_code
        == 200
    )

    assert (
        client.post(f"/businesses/{biz.id}/returns/{ret1_id}/complete", headers=hdrs).status_code
        == 200
    )
    assert (
        client.post(f"/businesses/{biz.id}/returns/{ret1_id}/complete", headers=hdrs).status_code
        == 400
    )

    db_session.refresh(inv)
    assert inv.quantity_on_hand == 17

    # Legacy refund permission & HTTP 200 contract preserved
    monkeypatch.setattr(
        refund_service,
        "create_razorpay_refund",
        lambda **kwargs: {"id": "rfnd_legacy_123", "status": "processed", "speed_processed": "normal"},
    )
    leg_refund_res = client.post(
        f"/businesses/{biz.id}/returns/{ret1_id}/refund",
        headers=hdrs,
    )
    assert leg_refund_res.status_code == 200
    refunds_data = leg_refund_res.json()["refunds"]
    assert len(refunds_data) == 1
    assert Decimal(str(refunds_data[0]["amount"])) == Decimal("800.00")

    # Reject flow on legacy return #2 (qty=1) -> 200, repeat reject -> 400
    create_2 = client.post(
        f"/businesses/{biz.id}/orders/{order.id}/returns",
        headers=hdrs,
        json={
            "reason": "Reject test",
            "items": [{"shipment_item_id": str(si.id), "quantity": 1}],
        },
    )
    assert create_2.status_code == 201
    ret2_id = create_2.json()["id"]
    assert (
        client.patch(
            f"/businesses/{biz.id}/returns/{ret2_id}/reject",
            headers=hdrs,
            json={"decision_notes": "Final sale"},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/businesses/{biz.id}/returns/{ret2_id}/reject",
            headers=hdrs,
            json={"decision_notes": "Dup"},
        ).status_code
        == 400
    )

    # Confirm marketplace order/return remains blocked on legacy endpoints -> 403
    mkt_seeded = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
    )
    mkt_ret_res = client.post(
        f"/marketplace/orders/{mkt_seeded['order'].id}/seller-orders/{mkt_seeded['so_a'].id}/returns",
        headers=mkt_seeded["buyer_headers"],
        json={
            "reason": "Mkt item",
            "items": [{"shipment_item_id": str(mkt_seeded["si_a"].id), "quantity": 1}],
        },
    )
    assert mkt_ret_res.status_code == 201
    mkt_ret_id = mkt_ret_res.json()["id"]
    mkt_biz_id = mkt_seeded["seller_a"]["business"].id
    mkt_hdrs = mkt_seeded["seller_a"]["owner_headers"]

    assert (
        client.post(
            f"/businesses/{mkt_biz_id}/orders/{mkt_seeded['order'].id}/returns",
            headers=mkt_hdrs,
            json={
                "reason": "Wrong endpoint",
                "items": [{"shipment_item_id": str(mkt_seeded["si_a"].id), "quantity": 1}],
            },
        ).status_code
        == 403
    )
    assert (
        client.post(f"/businesses/{mkt_biz_id}/returns/{mkt_ret_id}/refund", headers=mkt_hdrs).status_code
        == 403
    )


# =====================================================================
# 6. SECURITY, AUTHORIZATION & RETURN-ID ISOLATION MATRIX
# =====================================================================


def test_marketplace_returns_security_and_isolation_matrix(
    client: TestClient,
    db_session: Session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
):
    """
    Comprehensive cross-actor authorization & isolation matrix:
    - Customer A cannot read/create/cancel Customer B's shipments, orders, or returns.
    - Seller B cannot view, list by SellerOrder, or mutate Seller A's return / SellerOrder.
    - Non-admin users receive 403 on admin return endpoints.
    - Guest Order 1 cannot access or cancel Guest Order 2's return.
    - Return IDs alone never expose or mutate returns without ownership/verified credentials.
    """
    admin = create_marketplace_admin()
    _ = auth_headers(admin)

    seeded_a = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=False,
        qty_a=4,
    )
    _, _, cust_other_hdrs = _create_marketplace_customer_user(
        db_session, create_user, auth_headers, first_name="Other", last_name="Buyer"
    )

    order_a = seeded_a["order"]
    so_a = seeded_a["so_a"]
    so_b = seeded_a["so_b"]
    si_a = seeded_a["si_a"]
    hdrs_buyer = seeded_a["buyer_headers"]
    biz_a = seeded_a["seller_a"]["business"].id
    biz_b = seeded_a["seller_b"]["business"].id
    hdrs_seller_b = seeded_a["seller_b"]["owner_headers"]

    # Create return for Seller A by Customer A
    create_res = client.post(
        f"/marketplace/orders/{order_a.id}/seller-orders/{so_a.id}/returns",
        headers=hdrs_buyer,
        json={
            "reason": "Isolation test",
            "items": [{"shipment_item_id": str(si_a.id), "quantity": 1}],
        },
    )
    assert create_res.status_code == 201
    ret_a_id = create_res.json()["id"]

    # Cross-SellerOrder injection attempt by owning Customer A: si_a belongs to so_a, submitted under so_b
    assert (
        client.post(
            f"/marketplace/orders/{order_a.id}/seller-orders/{so_b.id}/returns",
            headers=hdrs_buyer,
            json={
                "reason": "Wrong SellerOrder",
                "items": [{"shipment_item_id": str(si_a.id), "quantity": 1}],
            },
        ).status_code
        == 400
    )

    # Cross-Customer isolation (Customer B knowing Customer A's IDs)
    assert client.get(f"/marketplace/orders/{order_a.id}/shipments", headers=cust_other_hdrs).status_code == 404
    assert client.get(f"/marketplace/orders/{order_a.id}/returns", headers=cust_other_hdrs).status_code == 404
    assert (
        client.post(
            f"/marketplace/orders/{order_a.id}/seller-orders/{so_a.id}/returns",
            headers=cust_other_hdrs,
            json={
                "reason": "Hijack",
                "items": [{"shipment_item_id": str(si_a.id), "quantity": 1}],
            },
        ).status_code
        == 404
    )
    assert client.get(f"/marketplace/returns/{ret_a_id}", headers=cust_other_hdrs).status_code == 404
    assert client.post(f"/marketplace/returns/{ret_a_id}/cancel", headers=cust_other_hdrs).status_code == 404
    assert client.get("/marketplace/returns", headers=cust_other_hdrs).json()["total"] == 0

    # Cross-Seller isolation (Seller B knowing Seller A's return/SellerOrder IDs)
    assert client.get(f"/businesses/{biz_b}/returns/{ret_a_id}", headers=hdrs_seller_b).status_code == 404
    assert client.get(f"/businesses/{biz_b}/seller-orders/{so_a.id}/returns", headers=hdrs_seller_b).status_code == 404
    assert (
        client.patch(
            f"/businesses/{biz_b}/returns/{ret_a_id}/approve",
            headers=hdrs_seller_b,
            json={"decision_notes": "IDOR"},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/businesses/{biz_b}/returns/{ret_a_id}/reject",
            headers=hdrs_seller_b,
            json={"decision_notes": "IDOR"},
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/businesses/{biz_b}/returns/{ret_a_id}/status",
            headers=hdrs_seller_b,
            json={"status": "received"},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/businesses/{biz_b}/returns/{ret_a_id}/inspect",
            headers=hdrs_seller_b,
            json={
                "items": [
                    {
                        "return_item_id": create_res.json()["items"][0]["id"],
                        "item_condition": "good",
                        "restock_quantity": 1,
                    }
                ]
            },
        ).status_code
        == 400
    )
    assert client.post(f"/businesses/{biz_b}/returns/{ret_a_id}/complete", headers=hdrs_seller_b).status_code == 400

    # Non-admin users blocked from admin endpoints (403)
    for non_admin_hdrs in (hdrs_buyer, hdrs_seller_b):
        assert client.get("/admin/returns", headers=non_admin_hdrs).status_code == 403
        assert client.get(f"/admin/returns/{ret_a_id}", headers=non_admin_hdrs).status_code == 403

    # Unauthenticated Return-ID-only probes blocked (401/403)
    assert client.get(f"/marketplace/returns/{ret_a_id}").status_code in (401, 403)
    assert client.post(f"/marketplace/returns/{ret_a_id}/cancel").status_code in (401, 403)
    assert client.get(f"/admin/returns/{ret_a_id}").status_code in (401, 403)
    assert client.get(f"/businesses/{biz_a}/returns/{ret_a_id}").status_code in (401, 403)

    # Guest cross-order isolation & Return-ID-only rejection
    g1 = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=True,
        qty_a=2,
    )
    g2 = _seed_marketplace_order_graph(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        auth_headers=auth_headers,
        is_guest=True,
        qty_a=2,
    )
    g2_ret_res = client.post(
        f"/marketplace/orders/guest/{g2['order'].order_number}/seller-orders/{g2['so_a'].id}/returns",
        json={
            "customer_email": g2["guest_email"],
            "reason": "Guest 2 return",
            "items": [{"shipment_item_id": str(g2["si_a"].id), "quantity": 1}],
        },
    )
    assert g2_ret_res.status_code == 201
    g2_ret_id = g2_ret_res.json()["id"]

    # Guest return lookup by ID without credentials -> 422; with Guest 1's valid order -> 404
    assert client.post(f"/marketplace/returns/{g2_ret_id}/guest-lookup", json={}).status_code == 422
    assert (
        client.post(
            f"/marketplace/returns/{g2_ret_id}/guest-lookup",
            json={"order_number": g1["order"].order_number, "customer_email": g1["guest_email"]},
        ).status_code
        == 404
    )
    # Guest 1 cannot cancel Guest 2's return using Guest 1's verified order_number + email -> 404
    assert (
        client.post(
            f"/marketplace/orders/guest/{g1['order'].order_number}/returns/{g2_ret_id}/cancel",
            json={"customer_email": g1["guest_email"]},
        ).status_code
        == 404
    )
