from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.models.business import Business
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store


def _setup_seller_product(
    client: TestClient,
    db_session,
    *,
    user,
    auth_headers,
    name: str,
    slug: str,
    price: str,
    stock: int = 10,
    currency: str = "INR",
    approval_status: str = "approved",
    category_ids: list[str] | None = None,
):
    headers = auth_headers(user)
    biz_resp = client.post(
        "/businesses/",
        json={
            "name": f"{name} Biz",
            "slug": f"{slug}-biz",
            "business_type": "retail",
            "currency": currency,
        },
        headers=headers,
    )
    assert biz_resp.status_code == 201
    biz_id = biz_resp.json()["id"]

    # Set approval_status directly (simulating admin approval or pending/suspended state)
    biz = db_session.query(Business).filter(Business.id == uuid.UUID(biz_id)).first()
    biz.approval_status = approval_status
    db_session.commit()

    store_resp = client.post(
        f"/businesses/{biz_id}/stores",
        json={"name": f"{name} Store", "slug": f"{slug}-store"},
        headers=headers,
    )
    assert store_resp.status_code == 201
    store_id = store_resp.json()["id"]

    prod_resp = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products",
        json={
            "name": name,
            "slug": slug,
            "category_ids": category_ids or [],
        },
        headers=headers,
    )
    assert prod_resp.status_code == 201
    prod_id = prod_resp.json()["id"]

    # Activate product
    prod = db_session.query(Product).filter(Product.id == uuid.UUID(prod_id)).first()
    prod.status = "active"
    db_session.commit()

    var_resp = client.post(
        f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants",
        json={
            "name": "Default",
            "sku": f"SKU-{slug.upper()}",
            "price": price,
            "attributes": {"size": "M"},
        },
        headers=headers,
    )
    assert var_resp.status_code == 201
    var_id = var_resp.json()["id"]

    if stock > 0:
        adj_resp = client.post(
            f"/businesses/{biz_id}/stores/{store_id}/products/{prod_id}/variants/{var_id}/inventory/adjustments",
            json={"quantity_change": stock, "reason": "Initial stock"},
            headers=headers,
        )
        assert adj_resp.status_code == 200

    return {
        "business_id": biz_id,
        "store_id": store_id,
        "store_slug": f"{slug}-store",
        "product_id": prod_id,
        "variant_id": var_id,
    }


def test_marketplace_admin_cannot_be_self_assigned_via_register_or_business(
    client: TestClient,
):
    reg = client.post(
        "/auth/register",
        json={
            "first_name": "Sneaky",
            "email": "sneaky@example.com",
            "password": "StrongPassword123!",
            "role": "MARKETPLACE_ADMIN",
            "roles": ["MARKETPLACE_ADMIN"],
        },
    )
    assert reg.status_code == 201
    assert reg.json()["roles"] == ["CUSTOMER"]

    token = client.post(
        "/auth/login",
        json={"email": "sneaky@example.com", "password": "StrongPassword123!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    biz = client.post(
        "/businesses/",
        json={
            "name": "Sneaky Biz",
            "slug": "sneaky-biz",
            "business_type": "retail",
            "role": "MARKETPLACE_ADMIN",
        },
        headers=headers,
    )
    assert biz.status_code == 201
    me = client.get("/auth/me", headers=headers).json()
    assert "MARKETPLACE_ADMIN" not in me["roles"]
    assert set(me["roles"]) == {"CUSTOMER", "SELLER"}


def test_global_categories_and_seller_category_isolation(
    client: TestClient,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    admin = create_marketplace_admin(email="cat_admin@example.com")
    seller_a = create_user(email="cat_seller_a@example.com")
    seller_b = create_user(email="cat_seller_b@example.com")

    # Non-admin cannot create global category
    assert (
        client.post(
            "/admin/categories/",
            json={"name": "Electronics", "slug": "electronics"},
            headers=auth_headers(seller_a),
        ).status_code
        == 403
    )

    # Admin creates global category
    global_cat = client.post(
        "/admin/categories/",
        json={"name": "Electronics", "slug": "electronics"},
        headers=auth_headers(admin),
    )
    assert global_cat.status_code == 201
    global_cat_id = global_cat.json()["id"]
    assert global_cat.json()["business_id"] is None

    # Public can list global categories
    pub_cats = client.get("/marketplace/categories")
    assert pub_cats.status_code == 200
    assert len(pub_cats.json()) == 1
    assert pub_cats.json()[0]["id"] == global_cat_id

    # Seller A can attach global category, but Seller B cannot attach Seller A's private category
    biz_a = client.post(
        "/businesses/",
        json={"name": "A Biz", "slug": "a-biz-cat", "business_type": "retail"},
        headers=auth_headers(seller_a),
    ).json()
    store_a = client.post(
        f"/businesses/{biz_a['id']}/stores",
        json={"name": "A Store", "slug": "a-store-cat"},
        headers=auth_headers(seller_a),
    ).json()
    priv_cat_a = client.post(
        f"/businesses/{biz_a['id']}/categories",
        json={"name": "Private A", "slug": "private-a"},
        headers=auth_headers(seller_a),
    ).json()

    prod_global = client.post(
        f"/businesses/{biz_a['id']}/stores/{store_a['id']}/products",
        json={
            "name": "Laptop",
            "slug": "laptop-global",
            "category_ids": [global_cat_id],
        },
        headers=auth_headers(seller_a),
    )
    assert prod_global.status_code == 201

    biz_b = client.post(
        "/businesses/",
        json={"name": "B Biz", "slug": "b-biz-cat", "business_type": "retail"},
        headers=auth_headers(seller_b),
    ).json()
    store_b = client.post(
        f"/businesses/{biz_b['id']}/stores",
        json={"name": "B Store", "slug": "b-store-cat"},
        headers=auth_headers(seller_b),
    ).json()
    cross_cat = client.post(
        f"/businesses/{biz_b['id']}/stores/{store_b['id']}/products",
        json={
            "name": "Sneaky",
            "slug": "sneaky-prod",
            "category_ids": [priv_cat_a["id"]],
        },
        headers=auth_headers(seller_b),
    )
    assert cross_cat.status_code == 400


def test_public_product_discovery_excludes_pending_and_suspended_sellers(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller_a = create_user(email="disc_a@example.com")
    seller_b = create_user(email="disc_b@example.com")
    seller_pending = create_user(email="disc_pending@example.com")

    p1 = _setup_seller_product(
        client,
        db_session,
        user=seller_a,
        auth_headers=auth_headers,
        name="Indoor Plant",
        slug="indoor-plant",
        price="500.00",
        approval_status="approved",
    )
    p2 = _setup_seller_product(
        client,
        db_session,
        user=seller_b,
        auth_headers=auth_headers,
        name="Laptop Pro",
        slug="laptop-pro",
        price="50000.00",
        approval_status="approved",
    )
    p_pending = _setup_seller_product(
        client,
        db_session,
        user=seller_pending,
        auth_headers=auth_headers,
        name="Hidden Pending Item",
        slug="hidden-pending",
        price="999.00",
        approval_status="pending",
    )

    # Public discovery lists only approved sellers
    listing = client.get("/marketplace/products")
    assert listing.status_code == 200
    data = listing.json()
    assert data["total"] == 2
    returned_ids = {item["id"] for item in data["items"]}
    assert returned_ids == {p1["product_id"], p2["product_id"]}
    assert p_pending["product_id"] not in returned_ids

    # Pending seller product & store return 404 publicly
    assert (
        client.get(f"/marketplace/products/{p_pending['product_id']}").status_code
        == 404
    )
    assert (
        client.get(f"/marketplace/stores/{p_pending['store_slug']}").status_code == 404
    )

    # Approved seller store & product detail work publicly
    assert client.get(f"/marketplace/stores/{p1['store_slug']}").status_code == 200
    detail = client.get(f"/marketplace/products/{p1['product_id']}")
    assert detail.status_code == 200
    assert detail.json()["variants"][0]["available_quantity"] == 10

    # Price filter works
    filtered = client.get("/marketplace/products?min_price=1000")
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["id"] == p2["product_id"]


def test_guest_multi_seller_cart_and_customer_isolation(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
):
    seller_a = create_user(email="cart_sa@example.com")
    seller_b = create_user(email="cart_sb@example.com")
    seller_c = create_user(email="cart_sc@example.com")
    seller_pending = create_user(email="cart_sp@example.com")
    seller_usd = create_user(email="cart_usd@example.com")

    pa = _setup_seller_product(
        client,
        db_session,
        user=seller_a,
        auth_headers=auth_headers,
        name="Indoor Plant",
        slug="plant-cart",
        price="500.00",
        approval_status="approved",
    )
    pb = _setup_seller_product(
        client,
        db_session,
        user=seller_b,
        auth_headers=auth_headers,
        name="Laptop",
        slug="laptop-cart",
        price="50000.00",
        approval_status="approved",
    )
    pc = _setup_seller_product(
        client,
        db_session,
        user=seller_c,
        auth_headers=auth_headers,
        name="Shirt",
        slug="shirt-cart",
        price="1000.00",
        approval_status="approved",
    )
    p_pending = _setup_seller_product(
        client,
        db_session,
        user=seller_pending,
        auth_headers=auth_headers,
        name="Pending Gadget",
        slug="pending-gadget",
        price="250.00",
        approval_status="pending",
    )
    p_usd = _setup_seller_product(
        client,
        db_session,
        user=seller_usd,
        auth_headers=auth_headers,
        name="USD Item",
        slug="usd-item",
        price="10.00",
        currency="USD",
        approval_status="approved",
    )

    # 1. Guest creates a marketplace cart (no auth)
    cart_resp = client.post("/marketplace/carts/")
    assert cart_resp.status_code == 201
    session_id = cart_resp.json()["session_id"]
    cart_headers = {"X-Cart-Session": session_id}

    # 2. Add items from 3 different approved sellers
    for variant_id in (pa["variant_id"], pb["variant_id"], pc["variant_id"]):
        add_resp = client.post(
            "/marketplace/carts/items",
            json={"variant_id": variant_id, "quantity": 1},
            headers=cart_headers,
        )
        assert add_resp.status_code == 200

    current = client.get("/marketplace/carts/current", headers=cart_headers)
    assert current.status_code == 200
    assert len(current.json()["items"]) == 3
    assert Decimal(current.json()["subtotal"]) == Decimal("51500.00")

    # 3. Pending seller variant & mismatched currency rejected
    assert (
        client.post(
            "/marketplace/carts/items",
            json={"variant_id": p_pending["variant_id"], "quantity": 1},
            headers=cart_headers,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/marketplace/carts/items",
            json={"variant_id": p_usd["variant_id"], "quantity": 1},
            headers=cart_headers,
        ).status_code
        == 400
    )

    # 4. Registered customer associates guest cart & another customer is blocked (403)
    client.post(
        "/auth/register",
        json={
            "first_name": "Cust1",
            "email": "cust1@example.com",
            "password": "StrongPassword123!",
        },
    )
    cust1_token = client.post(
        "/auth/login",
        json={"email": "cust1@example.com", "password": "StrongPassword123!"},
    ).json()["access_token"]
    cust1_headers = {"Authorization": f"Bearer {cust1_token}", **cart_headers}

    attached = client.get("/marketplace/carts/current", headers=cust1_headers)
    assert attached.status_code == 200
    assert attached.json()["customer_id"] is not None

    # Customer profile self-service works and cannot access seller customer lists
    me_cust = client.get(
        "/marketplace/customers/me",
        headers={"Authorization": f"Bearer {cust1_token}"},
    )
    assert me_cust.status_code == 200
    assert me_cust.json()["business_id"] is None
    assert (
        client.get(
            f"/businesses/{pa['business_id']}/customers",
            headers={"Authorization": f"Bearer {cust1_token}"},
        ).status_code
        == 403
    )

    # Another customer cannot access cust1's cart
    client.post(
        "/auth/register",
        json={
            "first_name": "Cust2",
            "email": "cust2@example.com",
            "password": "StrongPassword123!",
        },
    )
    cust2_token = client.post(
        "/auth/login",
        json={"email": "cust2@example.com", "password": "StrongPassword123!"},
    ).json()["access_token"]
    cust2_headers = {"Authorization": f"Bearer {cust2_token}", **cart_headers}
    assert client.get("/marketplace/carts/current", headers=cust2_headers).status_code == 403
