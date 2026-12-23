from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.shipping_tax import (
    ShippingRuleCreateRequest,
    ShippingRuleUpdateRequest,
    TaxRuleCreateRequest,
    TaxRuleUpdateRequest,
)
from app.services.marketplace_order_service import checkout_marketplace_cart
from app.services.shipping_tax_admin_service import (
    RuleConflictError,
    create_shipping_rule,
    create_tax_rule,
    set_shipping_rule_active,
    set_tax_rule_active,
    update_shipping_rule,
    update_tax_rule,
)
from tests.pg_isolation import ephemeral_pg_session_factory


def _make_user(db: Session, role: str) -> User:
    u = User(
        first_name=role.title(),
        last_name="User",
        email=f"r645-{role.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
        is_verified=True,
    )
    db.add(u)
    db.flush()
    db.add(UserRole(user_id=u.id, role=role))
    db.commit()
    db.refresh(u)
    return u


def test_admin_shipping_and_tax_rules_crud_validation_and_rbac(
    client: TestClient,
    db_session: Session,
    create_business_with_membership,
    auth_headers,
):
    admin = _make_user(db_session, "MARKETPLACE_ADMIN")
    seller = _make_user(db_session, "SELLER")
    customer = _make_user(db_session, "CUSTOMER")
    biz, _ = create_business_with_membership(user=seller, role="owner")

    a_h = auth_headers(admin)
    s_h = auth_headers(seller)
    c_h = auth_headers(customer)

    # RBAC: sellers & customers cannot access any admin shipping/tax endpoints
    for hdrs in (s_h, c_h):
        assert client.get("/admin/shipping-rules", headers=hdrs).status_code == 403
        assert client.post("/admin/shipping-rules", headers=hdrs, json={"currency": "INR", "flat_rate": "50.00"}).status_code == 403
        assert client.get("/admin/tax-rules", headers=hdrs).status_code == 403
        assert client.post("/admin/tax-rules", headers=hdrs, json={"tax_name": "GST", "rate": "0.1800"}).status_code == 403

    # Invalid inputs rejected (float, bad currency, bad country, wildcard country + region, bad date range, rate > 1)
    assert client.post("/admin/shipping-rules", headers=a_h, json={"currency": "INR", "flat_rate": 50.5}).status_code == 422
    assert client.post("/admin/shipping-rules", headers=a_h, json={"currency": "IN", "flat_rate": "50.00"}).status_code == 422
    assert client.post("/admin/shipping-rules", headers=a_h, json={"currency": "INR", "country_code": "IND", "flat_rate": "50.00"}).status_code == 422
    assert client.post("/admin/shipping-rules", headers=a_h, json={"currency": "INR", "region": "Karnataka", "flat_rate": "50.00"}).status_code == 422
    now = datetime.now(timezone.utc)
    assert (
        client.post(
            "/admin/shipping-rules",
            headers=a_h,
            json={
                "currency": "INR",
                "flat_rate": "50.00",
                "effective_from": now.isoformat(),
                "effective_until": (now - timedelta(days=1)).isoformat(),
            },
        ).status_code
        == 422
    )
    assert client.post("/admin/tax-rules", headers=a_h, json={"tax_name": "GST", "rate": "1.5000"}).status_code == 422
    assert client.post("/admin/tax-rules", headers=a_h, json={"tax_name": "GST", "rate": "0.1800", "tax_class": "BAD CLASS!"}).status_code == 422

    # Missing seller business returns 404
    assert (
        client.post(
            "/admin/shipping-rules",
            headers=a_h,
            json={"business_id": str(uuid.uuid4()), "currency": "INR", "flat_rate": "50.00"},
        ).status_code
        == 404
    )

    # Create, list, get, update, deactivate, activate shipping rule
    sr_resp = client.post(
        "/admin/shipping-rules",
        headers=a_h,
        json={
            "business_id": str(biz.id),
            "country_code": "in",
            "region": "  Karnataka  ",
            "currency": "inr",
            "flat_rate": "45.00",
            "free_shipping_threshold": "999.00",
            "priority": 10,
        },
    )
    assert sr_resp.status_code == 201, sr_resp.text
    sr = sr_resp.json()
    assert sr["country_code"] == "IN"
    assert sr["region"] == "Karnataka"
    assert sr["currency"] == "INR"

    # Overlapping active shipping rule with equal specificity & priority rejected (409)
    dup_sr = client.post(
        "/admin/shipping-rules",
        headers=a_h,
        json={
            "business_id": str(biz.id),
            "country_code": "IN",
            "region": "karnataka",
            "currency": "INR",
            "flat_rate": "55.00",
            "priority": 10,
        },
    )
    assert dup_sr.status_code == 409

    assert client.get("/admin/shipping-rules?scope=seller&currency=INR", headers=a_h).json()["total"] == 1
    assert client.get(f"/admin/shipping-rules/{sr['id']}", headers=a_h).status_code == 200
    assert client.get(f"/admin/shipping-rules/{uuid.uuid4()}", headers=a_h).status_code == 404

    upd_sr = client.patch(f"/admin/shipping-rules/{sr['id']}", headers=a_h, json={"flat_rate": "35.00"})
    assert upd_sr.status_code == 200
    assert Decimal(upd_sr.json()["flat_rate"]) == Decimal("35.00")

    assert client.post(f"/admin/shipping-rules/{sr['id']}/deactivate", headers=a_h).json()["is_active"] is False
    assert client.post(f"/admin/shipping-rules/{sr['id']}/activate", headers=a_h).json()["is_active"] is True

    # Create, list, get, update, deactivate, activate tax rule
    tr_resp = client.post(
        "/admin/tax-rules",
        headers=a_h,
        json={
            "country_code": "in",
            "region": "Karnataka",
            "tax_class": "REDUCED",
            "tax_name": "GST-5",
            "rate": "0.0500",
            "currency": "inr",
            "priority": 5,
        },
    )
    assert tr_resp.status_code == 201, tr_resp.text
    tr = tr_resp.json()
    assert tr["tax_class"] == "reduced"
    assert tr["country_code"] == "IN"

    # Overlapping active tax rule rejected (409)
    dup_tr = client.post(
        "/admin/tax-rules",
        headers=a_h,
        json={
            "country_code": "IN",
            "region": "karnataka",
            "tax_class": "reduced",
            "tax_name": "GST-5-Dup",
            "rate": "0.0500",
            "currency": "INR",
            "priority": 5,
        },
    )
    assert dup_tr.status_code == 409

    assert client.get("/admin/tax-rules?tax_class=reduced", headers=a_h).json()["total"] == 1
    assert client.get(f"/admin/tax-rules/{tr['id']}", headers=a_h).status_code == 200
    assert Decimal(client.patch(f"/admin/tax-rules/{tr['id']}", headers=a_h, json={"rate": "0.1200"}).json()["rate"]) == Decimal("0.1200")
    assert client.post(f"/admin/tax-rules/{tr['id']}/deactivate", headers=a_h).json()["is_active"] is False
    assert client.post(f"/admin/tax-rules/{tr['id']}/activate", headers=a_h).json()["is_active"] is True


def test_seller_product_tax_class_ownership_and_default(
    client: TestClient,
    db_session: Session,
    create_business_with_membership,
    create_store,
    auth_headers,
):
    seller1 = _make_user(db_session, "SELLER")
    seller2 = _make_user(db_session, "SELLER")
    biz1, _ = create_business_with_membership(user=seller1, role="owner")
    biz2, _ = create_business_with_membership(user=seller2, role="owner")
    store1 = create_store(business=biz1)
    create_store(business=biz2)

    s1_h = auth_headers(seller1)
    s2_h = auth_headers(seller2)

    # Default tax_class == "standard" when omitted
    p_def = client.post(
        f"/businesses/{biz1.id}/stores/{store1.id}/products/",
        headers=s1_h,
        json={"name": "Default Tax Prod", "slug": "default-tax-prod"},
    )
    assert p_def.status_code == 201, p_def.text
    assert p_def.json()["tax_class"] == "standard"

    # Explicit normalized tax_class on create
    p_red = client.post(
        f"/businesses/{biz1.id}/stores/{store1.id}/products/",
        headers=s1_h,
        json={"name": "Book", "slug": "book-item", "tax_class": "  Reduced  "},
    )
    assert p_red.status_code == 201
    assert p_red.json()["tax_class"] == "reduced"

    # Owner can update tax_class
    upd = client.patch(
        f"/businesses/{biz1.id}/stores/{store1.id}/products/{p_def.json()['id']}",
        headers=s1_h,
        json={"tax_class": "exempt"},
    )
    assert upd.status_code == 200
    assert upd.json()["tax_class"] == "exempt"

    # Invalid tax_class rejected
    assert (
        client.patch(
            f"/businesses/{biz1.id}/stores/{store1.id}/products/{p_def.json()['id']}",
            headers=s1_h,
            json={"tax_class": "invalid class!"},
        ).status_code
        == 422
    )

    # Another seller cannot modify seller1's product tax_class
    assert (
        client.patch(
            f"/businesses/{biz1.id}/stores/{store1.id}/products/{p_def.json()['id']}",
            headers=s2_h,
            json={"tax_class": "zero"},
        ).status_code
        == 403
    )


def test_postgres_rule_updates_preserve_historical_order_snapshots():
    with ephemeral_pg_session_factory() as (_, pg_factory):
        with pg_factory() as s:
            buyer = _make_user(s, "CUSTOMER")
            seller = _make_user(s, "SELLER")
            customer = Customer(
                business_id=None,
                user_id=buyer.id,
                first_name="B",
                last_name="One",
                email=buyer.email,
                status="active",
            )
            s.add(customer)
            biz = Business(
                name="Hist Biz",
                slug=f"hb-{uuid.uuid4().hex[:8]}",
                business_type="retail",
                currency="INR",
                status="active",
                approval_status="approved",
            )
            s.add(biz)
            s.flush()
            s.add(BusinessMembership(user_id=seller.id, business_id=biz.id, role="owner", status="active"))
            store = Store(business_id=biz.id, name="Hist Store", slug=f"hs-{uuid.uuid4().hex[:8]}", status="active")
            s.add(store)
            s.flush()
            prod = Product(business_id=biz.id, store_id=store.id, name="P", slug=f"p-{uuid.uuid4().hex[:8]}", status="active", tax_class="standard")
            s.add(prod)
            s.flush()
            var = ProductVariant(product_id=prod.id, name="V", sku=f"SKU-{uuid.uuid4().hex[:8]}", price=Decimal("500.00"), status="active")
            s.add(var)
            s.flush()
            s.add(Inventory(variant_id=var.id, quantity_on_hand=10, reserved_quantity=0))
            cart = Cart(
                session_id=uuid.uuid4(),
                business_id=None,
                store_id=None,
                customer_id=customer.id,
                currency="INR",
                status="active",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
            s.add(cart)
            s.flush()
            s.add(CartItem(cart_id=cart.id, variant_id=var.id, quantity=1, unit_price=Decimal("500.00")))
            s.commit()

            sr = create_shipping_rule(
                s,
                ShippingRuleCreateRequest(
                    business_id=None,
                    country_code="IN",
                    currency="INR",
                    flat_rate=Decimal("40.00"),
                ),
            )
            tr = create_tax_rule(
                s,
                TaxRuleCreateRequest(
                    country_code="IN",
                    tax_class="standard",
                    tax_name="GST",
                    rate=Decimal("0.1800"),
                    currency="INR",
                ),
            )

            order_dict = checkout_marketplace_cart(
                s,
                cart=cart,
                customer_name="B One",
                customer_email=buyer.email,
                customer_phone="+919876543210",
                shipping_address={
                    "address_line_1": "10 MG Road",
                    "city": "Bengaluru",
                    "state": "Karnataka",
                    "postal_code": "560001",
                    "country_code": "IN",
                },
            )
            order_id = order_dict["id"]

            # Update and deactivate both rules via admin service
            update_shipping_rule(s, sr.id, ShippingRuleUpdateRequest(flat_rate=Decimal("250.00")))
            set_shipping_rule_active(s, sr.id, is_active=False)
            update_tax_rule(s, tr.id, TaxRuleUpdateRequest(rate=Decimal("0.2800")))
            set_tax_rule_active(s, tr.id, is_active=False)

            # Conflict check also enforced on PG
            tr2 = create_tax_rule(
                s,
                TaxRuleCreateRequest(
                    country_code="IN",
                    tax_class="standard",
                    tax_name="GST-New",
                    rate=Decimal("0.1200"),
                    currency="INR",
                ),
            )
            assert tr2.is_active is True
            try:
                set_tax_rule_active(s, tr.id, is_active=True)
                raise AssertionError("Expected RuleConflictError")
            except RuleConflictError:
                pass

            order = s.get(Order, order_id)
            so = s.query(SellerOrder).filter_by(marketplace_order_id=order_id).one()
            assert order.shipping_fee == Decimal("40.00")
            assert order.tax_amount == Decimal("90.00")
            assert order.total_amount == Decimal("630.00")
            assert so.shipping_rule_snapshot["flat_rate"] == "40.00"
            assert so.tax_snapshot["lines"][0]["rate"] == "0.1800"
