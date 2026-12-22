from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from pathlib import Path
import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.rate_limit import reset_rate_limiters
from app.models.business import Business
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.product import Product
from app.models.product_media import ProductMedia
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.models.user import User
from app.schemas.business import BusinessCreate
from app.services.business_service import BusinessSlugConflictError, create_business
from app.services.cart_service import add_cart_item, create_cart, get_active_cart
from app.services.order_service import checkout_cart
from tests.pg_isolation import ephemeral_pg_session_factory

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _product_url(business_id: uuid.UUID, store_id: uuid.UUID, product_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/stores/{store_id}/products/{product_id}"


def _media_url(business_id: uuid.UUID, store_id: uuid.UUID, product_id: uuid.UUID) -> str:
    return f"{_product_url(business_id, store_id, product_id)}/media"


def _inventory_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID,
) -> str:
    return f"{_product_url(business_id, store_id, product_id)}/variants/{variant_id}/inventory"


def _carts_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/stores/{store_id}/carts"


def _shipping_payload() -> dict:
    return {
        "customer_name": "Guest Buyer",
        "customer_email": "guest@example.com",
        "customer_phone": "+919876543210",
        "shipping_address": {
            "line1": "123 Market St",
            "line2": "Apt 4",
            "city": "Bengaluru",
            "state": "KA",
            "postal_code": "560001",
            "country": "IN",
        },
    }


# ---------------------------------------------------------------------------
# 1. Product publish / unpublish & draft inventory
# ---------------------------------------------------------------------------


def _set_inventory(db_session, variant: ProductVariant, quantity_on_hand: int) -> Inventory:
    inv = Inventory(
        variant_id=variant.id,
        quantity_on_hand=quantity_on_hand,
        reserved_quantity=0,
    )
    db_session.add(inv)
    db_session.commit()
    db_session.refresh(inv)
    return inv


def test_product_publish_unpublish_lifecycle_and_public_visibility(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(
        user=owner, role="owner", approval_status="approved"
    )
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="draft", name="Desk Lamp")
    variant = create_variant(product=product, price=Decimal("1299.00"), status="active")
    _set_inventory(db_session, variant, 15)

    # Draft product is hidden publicly
    assert client.get(f"/marketplace/products/{product.id}").status_code == 404

    # Seller can view and adjust inventory while product is still draft
    inv_url = _inventory_url(business.id, store.id, product.id, variant.id)
    inv_get = client.get(inv_url, headers=auth_headers(owner))
    assert inv_get.status_code == 200
    assert inv_get.json()["quantity_on_hand"] == 15

    inv_adjust = client.post(
        f"{inv_url}/adjustments",
        json={"quantity_change": 5, "reason": "initial_stock"},
        headers=auth_headers(owner),
    )
    assert inv_adjust.status_code == 200
    assert inv_adjust.json()["quantity_on_hand"] == 20

    # Still hidden publicly after draft inventory adjustment
    assert client.get(f"/marketplace/products/{product.id}").status_code == 404

    # ProductUpdate cannot bypass publishing by injecting status
    patch_resp = client.patch(
        _product_url(business.id, store.id, product.id),
        json={"name": "Desk Lamp Pro", "status": "active"},
        headers=auth_headers(owner),
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "draft"
    assert patch_resp.json()["name"] == "Desk Lamp Pro"

    # Attach media before publishing
    media_resp = client.post(
        _media_url(business.id, store.id, product.id),
        json={
            "image_url": "https://cdn.example.com/lamp-main.jpg",
            "alt_text": "Desk Lamp front view",
            "is_primary": True,
        },
        headers=auth_headers(owner),
    )
    assert media_resp.status_code == 201

    # Publish draft -> active
    pub_url = f"{_product_url(business.id, store.id, product.id)}/publish"
    pub_resp = client.post(pub_url, headers=auth_headers(owner))
    assert pub_resp.status_code == 200
    assert pub_resp.json()["status"] == "active"

    # Repeated publish is idempotent
    pub_again = client.post(pub_url, headers=auth_headers(owner))
    assert pub_again.status_code == 200
    assert pub_again.json()["status"] == "active"

    # Now publicly discoverable with primary image URL
    public_resp = client.get(f"/marketplace/products/{product.id}")
    assert public_resp.status_code == 200
    assert public_resp.json()["primary_image_url"] == "https://cdn.example.com/lamp-main.jpg"

    # Unpublish active -> draft removes from discovery but preserves media
    unpub_url = f"{_product_url(business.id, store.id, product.id)}/unpublish"
    unpub_resp = client.post(unpub_url, headers=auth_headers(owner))
    assert unpub_resp.status_code == 200
    assert unpub_resp.json()["status"] == "draft"

    # Repeated unpublish is idempotent
    unpub_again = client.post(unpub_url, headers=auth_headers(owner))
    assert unpub_again.status_code == 200
    assert unpub_again.json()["status"] == "draft"

    assert client.get(f"/marketplace/products/{product.id}").status_code == 404
    media_list = client.get(
        _media_url(business.id, store.id, product.id),
        headers=auth_headers(owner),
    )
    assert media_list.status_code == 200
    assert len(media_list.json()) == 1


@pytest.mark.parametrize("approval_status", ["pending", "rejected", "suspended"])
def test_product_publish_blocked_for_unapproved_sellers(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    approval_status: str,
):
    owner = create_user()
    business, _ = create_business_with_membership(
        user=owner, role="owner", approval_status=approval_status
    )
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="draft")
    create_variant(product=product, price=Decimal("250.00"), status="active")

    resp = client.post(
        f"{_product_url(business.id, store.id, product.id)}/publish",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 403


def test_product_publish_guards_variants_fields_deleted_and_cross_seller(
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
    biz_a, _ = create_business_with_membership(
        user=seller_a, role="owner", approval_status="approved"
    )
    create_business_with_membership(
        user=seller_b, role="owner", approval_status="approved"
    )
    store_a = create_store(business=biz_a)

    # No variants -> 400
    no_var = create_product(business=biz_a, store=store_a, status="draft")
    resp = client.post(
        f"{_product_url(biz_a.id, store_a.id, no_var.id)}/publish",
        headers=auth_headers(seller_a),
    )
    assert resp.status_code == 400

    # Zero-price variant -> 400
    zero_price = create_product(business=biz_a, store=store_a, status="draft")
    create_variant(product=zero_price, price=Decimal("0.00"), status="active")
    resp = client.post(
        f"{_product_url(biz_a.id, store_a.id, zero_price.id)}/publish",
        headers=auth_headers(seller_a),
    )
    assert resp.status_code == 400

    # Invalid short name -> 400
    bad_name = create_product(business=biz_a, store=store_a, status="draft", name="X")
    create_variant(product=bad_name, price=Decimal("100.00"), status="active")
    resp = client.post(
        f"{_product_url(biz_a.id, store_a.id, bad_name.id)}/publish",
        headers=auth_headers(seller_a),
    )
    assert resp.status_code == 400

    # Soft-deleted inactive product -> 409 on publish and unpublish
    deleted = create_product(business=biz_a, store=store_a, status="inactive")
    create_variant(product=deleted, price=Decimal("100.00"), status="active")
    assert (
        client.post(
            f"{_product_url(biz_a.id, store_a.id, deleted.id)}/publish",
            headers=auth_headers(seller_a),
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{_product_url(biz_a.id, store_a.id, deleted.id)}/unpublish",
            headers=auth_headers(seller_a),
        ).status_code
        == 409
    )

    # Cross-seller publish -> 403
    valid_draft = create_product(business=biz_a, store=store_a, status="draft")
    create_variant(product=valid_draft, price=Decimal("500.00"), status="active")
    assert (
        client.post(
            f"{_product_url(biz_a.id, store_a.id, valid_draft.id)}/publish",
            headers=auth_headers(seller_b),
        ).status_code
        == 403
    )

    # Inactive business -> 403 on publish and unpublish
    biz_a.status = "inactive"
    db_session.commit()
    assert (
        client.post(
            f"{_product_url(biz_a.id, store_a.id, valid_draft.id)}/publish",
            headers=auth_headers(seller_a),
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{_product_url(biz_a.id, store_a.id, valid_draft.id)}/unpublish",
            headers=auth_headers(seller_a),
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# 2. Product media CRUD, validation, ordering, isolation & public serialization
# ---------------------------------------------------------------------------


def test_product_media_crud_primary_scope_reorder_and_public_serialization(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    seller_a = create_user()
    seller_b = create_user()
    biz_a, _ = create_business_with_membership(
        user=seller_a, role="owner", approval_status="approved"
    )
    biz_b, _ = create_business_with_membership(
        user=seller_b, role="owner", approval_status="approved"
    )
    store_a = create_store(business=biz_a)
    store_b = create_store(business=biz_b)

    prod_a = create_product(business=biz_a, store=store_a, status="active")
    other_prod_a = create_product(business=biz_a, store=store_a, status="active")
    var_a = create_variant(product=prod_a, price=Decimal("499.00"), status="active")
    other_var_a = create_variant(product=other_prod_a, price=Decimal("199.00"), status="active")

    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_b = create_variant(product=prod_b, price=Decimal("299.00"), status="active")

    base = _media_url(biz_a.id, store_a.id, prod_a.id)

    # Add primary product image
    m1 = client.post(
        base,
        json={
            "image_url": "https://cdn.example.com/p1.jpg",
            "alt_text": "Front",
            "position": 1,
            "is_primary": True,
        },
        headers=auth_headers(seller_a),
    )
    assert m1.status_code == 201
    m1_id = m1.json()["id"]

    # Second primary product image -> 409
    dup_prod_primary = client.post(
        base,
        json={"image_url": "https://cdn.example.com/p2.jpg", "is_primary": True},
        headers=auth_headers(seller_a),
    )
    assert dup_prod_primary.status_code == 409

    # Non-primary product image -> 201
    m2 = client.post(
        base,
        json={
            "image_url": "https://cdn.example.com/p2.jpg",
            "alt_text": "Side",
            "position": 0,
            "is_primary": False,
        },
        headers=auth_headers(seller_a),
    )
    assert m2.status_code == 201
    m2_id = m2.json()["id"]

    # Variant-scoped primary image coexists cleanly with product-scoped primary
    mv1 = client.post(
        base,
        json={
            "image_url": "https://cdn.example.com/v1.jpg",
            "variant_id": str(var_a.id),
            "position": 2,
            "is_primary": True,
        },
        headers=auth_headers(seller_a),
    )
    assert mv1.status_code == 201
    mv1_id = mv1.json()["id"]

    # Duplicate variant-scoped primary -> 409
    dup_var_primary = client.post(
        base,
        json={
            "image_url": "https://cdn.example.com/v2.jpg",
            "variant_id": str(var_a.id),
            "is_primary": True,
        },
        headers=auth_headers(seller_a),
    )
    assert dup_var_primary.status_code == 409

    # Cross-product and cross-seller variant references -> 404
    assert (
        client.post(
            base,
            json={
                "image_url": "https://cdn.example.com/cross-prod.jpg",
                "variant_id": str(other_var_a.id),
            },
            headers=auth_headers(seller_a),
        ).status_code
        == 404
    )
    assert (
        client.post(
            base,
            json={
                "image_url": "https://cdn.example.com/cross-seller.jpg",
                "variant_id": str(var_b.id),
            },
            headers=auth_headers(seller_a),
        ).status_code
        == 404
    )

    # Cross-seller access -> 403
    assert client.get(base, headers=auth_headers(seller_b)).status_code == 403
    assert (
        client.delete(f"{base}/{m1_id}", headers=auth_headers(seller_b)).status_code == 403
    )

    # Reorder: put m1 first, mv1 second; omitted m2 moves behind
    reorder = client.put(
        f"{base}/reorder",
        json={"ordered_ids": [m1_id, mv1_id]},
        headers=auth_headers(seller_a),
    )
    assert reorder.status_code == 200
    assert [row["id"] for row in reorder.json()] == [m1_id, mv1_id, m2_id]
    assert [row["position"] for row in reorder.json()] == [0, 1, 2]

    # Public marketplace serialization carries primary_image_url, product media, and variant media
    pub = client.get(f"/marketplace/products/{prod_a.id}")
    assert pub.status_code == 200
    pub_json = pub.json()
    assert pub_json["primary_image_url"] == "https://cdn.example.com/p1.jpg"
    assert [item["id"] for item in pub_json["media"]] == [m1_id, m2_id]
    variant_payload = next(v for v in pub_json["variants"] if v["id"] == str(var_a.id))
    assert [item["id"] for item in variant_payload["media"]] == [mv1_id]

    # Unset primary on m1, promote m2 -> public primary switches
    assert (
        client.patch(
            f"{base}/{m1_id}",
            json={"is_primary": False},
            headers=auth_headers(seller_a),
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"{base}/{m2_id}",
            json={"is_primary": True},
            headers=auth_headers(seller_a),
        ).status_code
        == 200
    )
    pub_after = client.get(f"/marketplace/products/{prod_a.id}").json()
    assert pub_after["primary_image_url"] == "https://cdn.example.com/p2.jpg"

    # Delete m2 -> 204 and removed
    assert client.delete(f"{base}/{m2_id}", headers=auth_headers(seller_a)).status_code == 204
    listed = client.get(base, headers=auth_headers(seller_a)).json()
    assert {item["id"] for item in listed} == {m1_id, mv1_id}


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "javascript:alert(1)",
        "data:image/png;base64,abc",
        "file:///etc/passwd",
        "ftp://cdn.example.com/a.jpg",
        "//cdn.example.com/a.jpg",
        "https://user:pass@cdn.example.com/a.jpg",
        "https://cdn.example.com/has space.jpg",
        "https://cdn.example.com/bad\nline.jpg",
        "not-a-url",
    ],
)
def test_product_media_rejects_unsafe_urls(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    bad_url: str,
):
    owner = create_user()
    business, _ = create_business_with_membership(
        user=owner, role="owner", approval_status="approved"
    )
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="draft")

    resp = client.post(
        _media_url(business.id, store.id, product.id),
        json={"image_url": bad_url},
        headers=auth_headers(owner),
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 3. Business slug validation, normalization & concurrent duplicate conflict
# ---------------------------------------------------------------------------


def test_business_slug_normalization_blank_rejection_and_duplicate_409(
    client: TestClient,
    create_user,
    auth_headers,
):
    user = create_user()

    # Whitespace-only / too-short after trim -> 422
    for bad_slug in ["   ", " a "]:
        resp = client.post(
            "/businesses/",
            json={"name": "Bad Slug Biz", "slug": bad_slug, "business_type": "retail"},
            headers=auth_headers(user),
        )
        assert resp.status_code == 422

    # Normalization on create
    first = client.post(
        "/businesses/",
        json={
            "name": "Alpha Goods",
            "slug": "  Alpha-Goods  ",
            "business_type": "retail",
        },
        headers=auth_headers(user),
    )
    assert first.status_code == 201
    assert first.json()["slug"] == "alpha-goods"
    assert first.json()["approval_status"] == "pending"

    # Duplicate slug (different case/padding) -> 409 with no SQL leak
    dup = client.post(
        "/businesses/",
        json={
            "name": "Alpha Copy",
            "slug": "ALPHA-GOODS",
            "business_type": "retail",
        },
        headers=auth_headers(user),
    )
    assert dup.status_code == 409
    detail = dup.json()["detail"].lower()
    assert "slug" in detail
    assert "insert into" not in detail
    assert "psycopg" not in detail


def test_postgres_concurrent_duplicate_business_slug_creation():
    with ephemeral_pg_session_factory() as (_engine, SessionFactory):
        seed_db = SessionFactory()
        try:
            u1 = User(
                email=f"slug-u1-{uuid.uuid4().hex[:8]}@example.com",
                password_hash="hash",
                first_name="User",
                last_name="One",
            )
            u2 = User(
                email=f"slug-u2-{uuid.uuid4().hex[:8]}@example.com",
                password_hash="hash",
                first_name="User",
                last_name="Two",
            )
            seed_db.add_all([u1, u2])
            seed_db.commit()
            u1_id, u2_id = u1.id, u2.id
        finally:
            seed_db.close()

        shared_slug = f"race-slug-{uuid.uuid4().hex[:8]}"
        barrier = threading.Barrier(2)

        def worker(owner_id: uuid.UUID) -> str:
            db = SessionFactory()
            try:
                barrier.wait(timeout=10)
                create_business(
                    db,
                    BusinessCreate(
                        name="Race Biz",
                        slug=f"  {shared_slug.upper()}  ",
                        business_type="retail",
                    ),
                    owner_id=owner_id,
                )
                return "ok"
            except BusinessSlugConflictError:
                return "conflict"
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(worker, [u1_id, u2_id]))

        assert results == ["conflict", "ok"]


# ---------------------------------------------------------------------------
# 4. Legacy storefront approval & status guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("approval_status", ["pending", "rejected", "suspended"])
def test_legacy_storefront_blocks_unapproved_sellers(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    approval_status: str,
):
    owner = create_user()
    biz, _ = create_business_with_membership(
        user=owner, role="owner", approval_status=approval_status
    )
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("100.00"), status="active")
    _set_inventory(db_session, variant, 10)

    # HTTP cart create -> 403
    assert client.post(_carts_url(biz.id, store.id)).status_code == 403

    # Service-layer cart create -> PermissionError
    with pytest.raises(PermissionError):
        create_cart(db_session, biz.id, store.id)


def test_legacy_storefront_blocks_seller_revoked_after_cart_creation(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    biz, _ = create_business_with_membership(
        user=owner, role="owner", approval_status="approved"
    )
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("250.00"), status="active")
    _set_inventory(db_session, variant, 10)

    # Works while approved & active
    cart_resp = client.post(_carts_url(biz.id, store.id))
    assert cart_resp.status_code == 201
    session_id = cart_resp.json()["session_id"]

    add_ok = client.post(
        f"{_carts_url(biz.id, store.id)}/items",
        json={"variant_id": str(variant.id), "quantity": 1},
        headers={"X-Cart-Session": session_id},
    )
    assert add_ok.status_code == 200

    # Suspend seller after cart creation
    biz.approval_status = "suspended"
    db_session.commit()

    # All subsequent cart/checkout HTTP & service ops blocked
    assert (
        client.get(
            f"{_carts_url(biz.id, store.id)}/current",
            headers={"X-Cart-Session": session_id},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{_carts_url(biz.id, store.id)}/items",
            json={"variant_id": str(variant.id), "quantity": 1},
            headers={"X-Cart-Session": session_id},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{_carts_url(biz.id, store.id)}/checkout",
            json=_shipping_payload(),
            headers={"X-Cart-Session": session_id},
        ).status_code
        == 403
    )

    with pytest.raises(PermissionError):
        get_active_cart(db_session, biz.id, store.id, uuid.UUID(session_id))

    cart_row = db_session.query(Cart).filter(Cart.session_id == uuid.UUID(session_id)).one()
    with pytest.raises(ValueError, match="not found or inactive"):
        add_cart_item(db_session, cart_row, variant.id, 1)
    with pytest.raises(PermissionError):
        checkout_cart(
            db=db_session,
            cart=cart_row,
            customer_name="Guest",
            customer_email="guest@example.com",
            customer_phone="+919876543210",
            shipping_address=_shipping_payload()["shipping_address"],
        )

    # Restore approval, deactivate business -> still 403
    biz.approval_status = "approved"
    biz.status = "inactive"
    db_session.commit()
    assert client.post(_carts_url(biz.id, store.id)).status_code == 403


# ---------------------------------------------------------------------------
# 5. Guest order lookup security & rate limiting
# ---------------------------------------------------------------------------


def test_guest_order_lookup_rejects_registered_and_legacy_orders_and_rate_limits(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    monkeypatch,
):
    reset_rate_limiters()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 5)

    owner = create_user()
    biz, _ = create_business_with_membership(
        user=owner, role="owner", approval_status="approved"
    )
    store = create_store(business=biz)

    customer = Customer(
        business_id=None,
        user_id=owner.id,
        email="registered@example.com",
        first_name="Registered",
        last_name="Buyer",
        status="active",
    )
    db_session.add(customer)
    db_session.flush()

    exp = datetime.now(timezone.utc) + timedelta(days=7)
    guest_cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=exp,
    )
    reg_cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=exp,
    )
    leg_cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        customer_id=None,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=exp,
    )
    db_session.add_all([guest_cart, reg_cart, leg_cart])
    db_session.flush()

    addr = _shipping_payload()["shipping_address"]
    guest_order = Order(
        order_number="ORD-GUEST-0001",
        business_id=None,
        store_id=None,
        cart_id=guest_cart.id,
        customer_id=None,
        customer_name="Guest Buyer",
        customer_email="guest@example.com",
        customer_phone="+919876543210",
        shipping_address=addr,
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
    )
    registered_order = Order(
        order_number="ORD-REG-0001",
        business_id=None,
        store_id=None,
        cart_id=reg_cart.id,
        customer_id=customer.id,
        customer_name="Registered Buyer",
        customer_email="registered@example.com",
        customer_phone="+919876543210",
        shipping_address=addr,
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
    )
    legacy_order = Order(
        order_number="ORD-LEG-0001",
        business_id=biz.id,
        store_id=store.id,
        cart_id=leg_cart.id,
        customer_id=None,
        customer_name="Legacy Buyer",
        customer_email="legacy@example.com",
        customer_phone="+919876543210",
        shipping_address=addr,
        currency="INR",
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add_all([guest_order, registered_order, legacy_order])
    db_session.commit()

    # Valid guest lookup succeeds (case-insensitive order_number & email)
    ok = client.post(
        "/marketplace/orders/guest-lookup",
        json={"order_number": " ord-guest-0001 ", "customer_email": " GUEST@EXAMPLE.COM "},
    )
    assert ok.status_code == 200
    assert ok.json()["order_number"] == "ORD-GUEST-0001"

    # Registered marketplace order -> 404
    reg = client.post(
        "/marketplace/orders/guest-lookup",
        json={"order_number": "ORD-REG-0001", "customer_email": "registered@example.com"},
    )
    assert reg.status_code == 404

    # Legacy single-business order -> 404
    leg = client.post(
        "/marketplace/orders/guest-lookup",
        json={"order_number": "ORD-LEG-0001", "customer_email": "legacy@example.com"},
    )
    assert leg.status_code == 404

    # Wrong email -> 404
    wrong = client.post(
        "/marketplace/orders/guest-lookup",
        json={"order_number": "ORD-GUEST-0001", "customer_email": "other@example.com"},
    )
    assert wrong.status_code == 404

    # Exceeding configured rate limit -> 429 with Retry-After
    last_resp = None
    for _ in range(settings.AUTH_RATE_LIMIT_REQUESTS + 2):
        last_resp = client.post(
            "/marketplace/orders/guest-lookup",
            json={"order_number": "ORD-GUEST-0001", "customer_email": "guest@example.com"},
        )
        if last_resp.status_code == 429:
            break
    assert last_resp is not None and last_resp.status_code == 429
    assert "retry-after" in {k.lower() for k in last_resp.headers.keys()}
    reset_rate_limiters()


# ---------------------------------------------------------------------------
# 6. Isolated PostgreSQL migration test for p3e4f5a6b7c8
# ---------------------------------------------------------------------------


def test_postgres_product_media_migration_constraints_and_downgrade():
    with ephemeral_pg_session_factory() as (pg_engine, SessionFactory):
        assert "product_media" in inspect(pg_engine).get_table_names()

        db = SessionFactory()
        try:
            biz = Business(
                name="Media PG Biz",
                slug=f"media-pg-{uuid.uuid4().hex[:8]}",
                business_type="retail",
                status="active",
                approval_status="approved",
            )
            db.add(biz)
            db.flush()
            store = Store(
                business_id=biz.id,
                name="Main",
                slug=f"main-{uuid.uuid4().hex[:8]}",
                status="active",
            )
            db.add(store)
            db.flush()
            product = Product(
                business_id=biz.id,
                store_id=store.id,
                name="PG Product",
                slug=f"pg-prod-{uuid.uuid4().hex[:8]}",
                status="active",
            )
            db.add(product)
            db.flush()
            variant = ProductVariant(
                product_id=product.id,
                name="Standard",
                sku=f"SKU-{uuid.uuid4().hex[:8]}",
                price=Decimal("100.00"),
                status="active",
            )
            db.add(variant)
            db.flush()

            # Product primary + variant primary coexist
            db.add(
                ProductMedia(
                    product_id=product.id,
                    variant_id=None,
                    image_url="https://cdn.example.com/p-primary.jpg",
                    position=0,
                    is_primary=True,
                )
            )
            db.add(
                ProductMedia(
                    product_id=product.id,
                    variant_id=variant.id,
                    image_url="https://cdn.example.com/v-primary.jpg",
                    position=0,
                    is_primary=True,
                )
            )
            db.commit()

            # Duplicate product primary violates partial unique index
            db.add(
                ProductMedia(
                    product_id=product.id,
                    variant_id=None,
                    image_url="https://cdn.example.com/p-dup.jpg",
                    position=1,
                    is_primary=True,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()

            # Duplicate variant primary violates partial unique index
            db.add(
                ProductMedia(
                    product_id=product.id,
                    variant_id=variant.id,
                    image_url="https://cdn.example.com/v-dup.jpg",
                    position=1,
                    is_primary=True,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()

            # Negative position rejected by CHECK constraint
            db.add(
                ProductMedia(
                    product_id=product.id,
                    image_url="https://cdn.example.com/neg.jpg",
                    position=-1,
                    is_primary=False,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()

            # Blank image_url rejected by CHECK constraint
            db.add(
                ProductMedia(
                    product_id=product.id,
                    image_url="   ",
                    position=0,
                    is_primary=False,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()
        finally:
            db.close()

        # Verify clean downgrade -> o2d3e4f5a6b7 and re-upgrade -> p3e4f5a6b7c8
        ephemeral_url_str = pg_engine.url.render_as_string(hide_password=False)
        pg_engine.dispose()
        orig_url = settings.DATABASE_URL
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
        alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
        try:
            settings.DATABASE_URL = ephemeral_url_str
            command.downgrade(alembic_cfg, "o2d3e4f5a6b7")
            assert "product_media" not in inspect(pg_engine).get_table_names()

            command.upgrade(alembic_cfg, "head")
            assert "product_media" in inspect(pg_engine).get_table_names()
        finally:
            settings.DATABASE_URL = orig_url
