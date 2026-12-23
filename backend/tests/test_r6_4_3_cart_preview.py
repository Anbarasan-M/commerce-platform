from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.shipping_rule import ShippingRule
from app.models.tax_rule import TaxRule
from app.models.user import User
from app.models.user_role import UserRole
from app.services.cart_service import preview_marketplace_cart


def _make_user(db: Session, *, role: str = "CUSTOMER") -> User:
    u = User(
        first_name="Preview",
        last_name="User",
        email=f"r643-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(UserRole(user_id=u.id, role=role))
    db.commit()
    db.refresh(u)
    return u


def _make_seller_item(
    db: Session,
    create_business_with_membership,
    create_store,
    *,
    price: Decimal = Decimal("500.00"),
    tax_class: str = "standard",
    currency: str = "INR",
    product_status: str = "active",
    variant_status: str = "active",
    qty: int = 10,
):
    seller = _make_user(db, role="SELLER")
    biz, _ = create_business_with_membership(user=seller, role="owner")
    biz.currency = currency
    store = create_store(business=biz)
    prod = Product(
        business_id=biz.id,
        store_id=store.id,
        name=f"Item {uuid.uuid4().hex[:6]}",
        slug=f"item-{uuid.uuid4().hex[:6]}",
        status=product_status,
        tax_class=tax_class,
    )
    db.add(prod)
    db.flush()
    var = ProductVariant(
        product_id=prod.id,
        name="Default",
        sku=f"SKU-{uuid.uuid4().hex[:8]}",
        price=price,
        status=variant_status,
    )
    db.add(var)
    db.flush()
    inv = Inventory(variant_id=var.id, quantity_on_hand=qty, reserved_quantity=0)
    db.add(inv)
    db.commit()
    return biz, store, prod, var, inv


def test_cart_preview_multi_seller_seller_override_tax_classes_and_guest_isolation(
    client: TestClient,
    db_session: Session,
    create_business_with_membership,
    create_store,
    auth_headers,
):
    b1, _, _, v1, inv1 = _make_seller_item(
        db_session, create_business_with_membership, create_store, price=Decimal("400.00"), tax_class="standard"
    )
    b2, _, _, v2, inv2 = _make_seller_item(
        db_session, create_business_with_membership, create_store, price=Decimal("200.00"), tax_class="reduced"
    )

    # Seller 1 has specific shipping override (₹25); platform default is ₹60
    db_session.add_all(
        [
            ShippingRule(business_id=None, country_code="IN", region=None, currency="INR", flat_rate=Decimal("60.00")),
            ShippingRule(business_id=b1.id, country_code="IN", region="Karnataka", currency="INR", flat_rate=Decimal("25.00")),
            TaxRule(country_code="IN", region=None, tax_class="standard", tax_name="GST-18", rate=Decimal("0.1800"), currency="INR"),
            TaxRule(country_code="IN", region=None, tax_class="reduced", tax_name="GST-5", rate=Decimal("0.0500"), currency="INR"),
        ]
    )
    db_session.commit()

    # Guest cart preview
    create_resp = client.post("/marketplace/carts/")
    assert create_resp.status_code == 201
    guest_session = create_resp.json()["session_id"]
    g_headers = {"X-Cart-Session": guest_session}

    assert client.post("/marketplace/carts/items", headers=g_headers, json={"variant_id": str(v1.id), "quantity": 1}).status_code == 200
    assert client.post("/marketplace/carts/items", headers=g_headers, json={"variant_id": str(v2.id), "quantity": 1}).status_code == 200

    # Client cannot inject fake shipping/tax/total
    tampered = client.post(
        "/marketplace/carts/preview",
        headers=g_headers,
        json={"country_code": "IN", "state": "Karnataka", "shipping_fee": "0.00"},
    )
    assert tampered.status_code == 422

    prev = client.post(
        "/marketplace/carts/preview",
        headers=g_headers,
        json={"country_code": "in", "state": "Karnataka"},
    )
    assert prev.status_code == 200, prev.text
    data = prev.json()
    assert data["is_preview"] is True
    assert Decimal(data["subtotal"]) == Decimal("600.00")
    assert Decimal(data["shipping_fee"]) == Decimal("85.00")  # 25 + 60
    assert Decimal(data["tax_amount"]) == Decimal("82.00")  # 72 + 10
    assert Decimal(data["estimated_total"]) == Decimal("767.00")
    assert data["shipping_fallback_used"] is False
    assert data["tax_fallback_used"] is False
    assert "rule_id" not in prev.text

    # Cart & inventory & orders remain completely untouched
    db_session.refresh(inv1)
    db_session.refresh(inv2)
    assert inv1.reserved_quantity == 0
    assert inv2.reserved_quantity == 0
    assert db_session.query(Order).count() == 0

    # Authenticated customer cart preview + cross-customer isolation
    cust1 = _make_user(db_session)
    cust2 = _make_user(db_session)
    c1_cart = client.post("/marketplace/carts/", headers=auth_headers(cust1)).json()
    c1_headers = {**auth_headers(cust1), "X-Cart-Session": c1_cart["session_id"]}
    assert client.post("/marketplace/carts/items", headers=c1_headers, json={"variant_id": str(v1.id), "quantity": 1}).status_code == 200

    c1_prev = client.post("/marketplace/carts/preview", headers=c1_headers, json={"country_code": "IN"})
    assert c1_prev.status_code == 200
    assert Decimal(c1_prev.json()["subtotal"]) == Decimal("400.00")

    # Other customer cannot preview cust1's cart
    c2_headers = {**auth_headers(cust2), "X-Cart-Session": c1_cart["session_id"]}
    assert client.post("/marketplace/carts/preview", headers=c2_headers, json={"country_code": "IN"}).status_code == 403


def test_cart_preview_fallback_inactive_currency_mismatch_and_discount(
    client: TestClient,
    db_session: Session,
    create_business_with_membership,
    create_store,
):
    b1, _, prod, v1, _ = _make_seller_item(
        db_session, create_business_with_membership, create_store, price=Decimal("300.00"), tax_class="unconfigured"
    )
    cart_resp = client.post("/marketplace/carts/")
    session_id = cart_resp.json()["session_id"]
    headers = {"X-Cart-Session": session_id}
    assert client.post("/marketplace/carts/items", headers=headers, json={"variant_id": str(v1.id), "quantity": 1}).status_code == 200

    # Missing shipping & tax rules produce explicit fallback indicators
    prev = client.post("/marketplace/carts/preview", headers=headers, json={"country_code": "US", "state": "CA"})
    assert prev.status_code == 200
    body = prev.json()
    assert Decimal(body["shipping_fee"]) == Decimal("0.00")
    assert Decimal(body["tax_amount"]) == Decimal("0.00")
    assert body["shipping_fallback_used"] is True
    assert body["tax_fallback_used"] is True
    assert body["seller_orders"][0]["shipping_source"] == "fallback_zero"
    assert body["seller_orders"][0]["items"][0]["fallback_used"] is True

    # Discount allocation matches service calculation when passed directly
    db_session.add(TaxRule(country_code="IN", region=None, tax_class="unconfigured", tax_name="GST", rate=Decimal("0.1000"), currency="INR"))
    db_session.commit()
    cart = db_session.query(Cart).filter_by(session_id=uuid.UUID(session_id)).one()
    disc_prev = preview_marketplace_cart(
        db_session, cart=cart, country_code="IN", region=None, discount_by_business={b1.id: Decimal("100.00")}
    )
    assert disc_prev["discount_amount"] == Decimal("100.00")
    assert disc_prev["tax_amount"] == Decimal("20.00")  # (300 - 100) * 0.10
    assert disc_prev["estimated_total"] == Decimal("220.00")

    # Currency mismatch rejected
    b1.currency = "USD"
    db_session.commit()
    assert client.post("/marketplace/carts/preview", headers=headers, json={"country_code": "IN"}).status_code == 400

    # Inactive product rejected
    b1.currency = "INR"
    prod.status = "draft"
    db_session.commit()
    assert client.post("/marketplace/carts/preview", headers=headers, json={"country_code": "IN"}).status_code == 400
