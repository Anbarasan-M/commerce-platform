from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.category import Category
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.product import Product
from app.models.product_category import ProductCategory
from app.models.product_variant import ProductVariant
from app.models.return_policy import ReturnPolicy
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.return_policy import ReturnPolicyCreateRequest, ReturnPolicyUpdateRequest
from app.schemas.returns import ReturnCreate, ReturnItemCreate
from app.services.marketplace_order_service import checkout_marketplace_cart
from app.services.return_policy_service import (
    ReturnPolicyConflictError,
    check_order_item_return_window,
    create_return_policy,
    resolve_return_policy,
    update_return_policy,
)
from app.services.return_service import (
    create_guest_marketplace_return,
    create_marketplace_return,
)
from tests.pg_isolation import _BACKEND_DIR, ephemeral_pg_session_factory


def _make_user(db: Session, role: str, *, email_prefix: str = "r65") -> User:
    u = User(
        first_name=role.title(),
        last_name="User",
        email=f"{email_prefix}-{role.lower()}-{uuid.uuid4().hex[:8]}@example.com",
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


def _make_seller_product(
    db: Session,
    *,
    owner: User | None = None,
    approval_status: str = "approved",
    product_status: str = "active",
    price: Decimal = Decimal("100.00"),
    stock: int = 20,
    categories: list[Category] | None = None,
):
    if owner is None:
        owner = _make_user(db, "SELLER")
    suffix = uuid.uuid4().hex[:8]
    biz = Business(
        name=f"Seller {suffix}",
        slug=f"seller-{suffix}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status=approval_status,
    )
    db.add(biz)
    db.flush()
    db.add(
        BusinessMembership(
            business_id=biz.id,
            user_id=owner.id,
            role="owner",
            status="active",
        )
    )
    store = Store(
        business_id=biz.id,
        name=f"Store {suffix}",
        slug=f"store-{suffix}",
        status="active",
    )
    db.add(store)
    db.flush()
    product = Product(
        business_id=biz.id,
        store_id=store.id,
        name=f"Product {suffix}",
        slug=f"product-{suffix}",
        status=product_status,
    )
    db.add(product)
    db.flush()
    if categories:
        for cat in categories:
            db.add(ProductCategory(product_id=product.id, category_id=cat.id))
        db.flush()
    variant = ProductVariant(
        product_id=product.id,
        name="Default",
        sku=f"SKU-{suffix}",
        price=price,
        status="active",
    )
    db.add(variant)
    db.flush()
    inv = Inventory(variant_id=variant.id, quantity_on_hand=stock, reserved_quantity=0)
    db.add(inv)
    db.commit()
    return owner, biz, store, product, variant, inv


def _make_category(db: Session, name: str | None = None) -> Category:
    suffix = uuid.uuid4().hex[:8]
    cat = Category(
        name=name or f"Cat {suffix}",
        slug=f"cat-{suffix}",
        status="active",
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return cat


def _make_customer(db: Session, user: User) -> Customer:
    cust = Customer(
        user_id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        phone="9999999999",
    )
    db.add(cust)
    db.commit()
    db.refresh(cust)
    return cust


def _checkout_cart(
    db: Session,
    *,
    customer: Customer | None,
    email: str,
    variants_qty: list[tuple[ProductVariant, int]],
) -> dict:
    cart = Cart(
        customer_id=customer.id if customer is not None else None,
        session_id=uuid.uuid4(),
        currency="INR",
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    db.add(cart)
    db.flush()
    for variant, qty in variants_qty:
        db.add(
            CartItem(
                cart_id=cart.id,
                variant_id=variant.id,
                quantity=qty,
                unit_price=variant.price,
            )
        )
    db.commit()
    return checkout_marketplace_cart(
        db,
        cart=cart,
        customer_name="Buyer Test",
        customer_email=email,
        customer_phone="9876543210",
        shipping_address={
            "address_line_1": "123 Market St",
            "city": "Bengaluru",
            "state": "Karnataka",
            "postal_code": "560001",
            "country_code": "IN",
        },
    )


def _mark_paid_and_ship_delivered(
    db: Session,
    *,
    order_id: uuid.UUID,
    seller_order_id: uuid.UUID,
    business_id: uuid.UUID,
    order_item_id: uuid.UUID,
    quantity: int,
    delivered_at: datetime,
) -> tuple[Shipment, ShipmentItem]:
    order = db.get(Order, order_id)
    order.payment_status = "paid"
    order.status = "delivered"
    so = db.get(SellerOrder, seller_order_id)
    so.status = "delivered"
    shp = Shipment(
        order_id=order_id,
        seller_order_id=seller_order_id,
        business_id=business_id,
        shipment_number=f"SHP-{uuid.uuid4().hex[:10].upper()}",
        status="delivered",
        shipping_address={"city": "Bengaluru", "country_code": "IN"},
        shipped_at=delivered_at - timedelta(days=2),
        delivered_at=delivered_at,
    )
    db.add(shp)
    db.flush()
    si = ShipmentItem(shipment_id=shp.id, order_item_id=order_item_id, quantity=quantity)
    db.add(si)
    db.commit()
    db.refresh(shp)
    db.refresh(si)
    return shp, si


# ---------------------------------------------------------------------------
# 1. PostgreSQL migration constraints + downgrade/re-upgrade
# ---------------------------------------------------------------------------
def test_postgres_r6_5_constraints_and_migration_roundtrip():
    with ephemeral_pg_session_factory() as (pg_engine, factory):
        with factory() as db:
            _, biz, _, product, _, _ = _make_seller_product(db)
            cat = _make_category(db)
            admin = _make_user(db, "MARKETPLACE_ADMIN")

            # Valid platform policy
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO return_policies (id, scope, return_window_days, is_active, created_by_user_id)
                        VALUES (:id, 'platform', 14, true, :uid)
                        """
                    ),
                    {"id": uuid.uuid4(), "uid": admin.id},
                )

            # Invalid scope rejected
            with pytest.raises(Exception):
                with pg_engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO return_policies (id, scope, return_window_days) VALUES (:id, 'store', 7)"
                        ),
                        {"id": uuid.uuid4()},
                    )

            # Negative window rejected
            with pytest.raises(Exception):
                with pg_engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO return_policies (id, scope, return_window_days) VALUES (:id, 'platform', -1)"
                        ),
                        {"id": uuid.uuid4()},
                    )

            # Scope/FK mismatch rejected (platform with business_id, product without product_id, etc.)
            for sql, params in [
                (
                    "INSERT INTO return_policies (id, scope, business_id, return_window_days) VALUES (:id, 'platform', :bid, 7)",
                    {"id": uuid.uuid4(), "bid": biz.id},
                ),
                (
                    "INSERT INTO return_policies (id, scope, return_window_days) VALUES (:id, 'product', 7)",
                    {"id": uuid.uuid4()},
                ),
                (
                    "INSERT INTO return_policies (id, scope, category_id, business_id, return_window_days) VALUES (:id, 'category', :cid, :bid, 7)",
                    {"id": uuid.uuid4(), "cid": cat.id, "bid": biz.id},
                ),
                (
                    "INSERT INTO return_policies (id, scope, product_id, return_window_days) VALUES (:id, 'seller', :pid, 7)",
                    {"id": uuid.uuid4(), "pid": product.id},
                ),
            ]:
                with pytest.raises(Exception):
                    with pg_engine.begin() as conn:
                        conn.execute(text(sql), params)

            # Inverted effective_until <= effective_from rejected
            now = datetime.now(timezone.utc)
            with pytest.raises(Exception):
                with pg_engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            INSERT INTO return_policies (id, scope, return_window_days, effective_from, effective_until)
                            VALUES (:id, 'platform', 7, :ef, :eu)
                            """
                        ),
                        {"id": uuid.uuid4(), "ef": now, "eu": now - timedelta(hours=1)},
                    )

        # Downgrade -> v9e0f1a2b3c4 and re-upgrade -> w0f1a2b3c4d5
        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = pg_engine.url.render_as_string(hide_password=False)
            cfg = AlembicConfig()
            cfg.set_main_option("path_separator", "os")
            cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
            cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))

            command.downgrade(cfg, "v9e0f1a2b3c4")
            with pg_engine.connect() as conn:
                exists = conn.execute(
                    text(
                        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'return_policies'"
                    )
                ).scalar()
                assert exists == 0
            command.upgrade(cfg, "head")
            with pg_engine.connect() as conn:
                exists = conn.execute(
                    text(
                        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'return_policies'"
                    )
                ).scalar()
                assert exists == 1
        finally:
            settings.DATABASE_URL = orig_url


# ---------------------------------------------------------------------------
# 2. Precedence, effective dates, inactive skip, multi-category tie-break, conflicts
# ---------------------------------------------------------------------------
def test_precedence_effective_windows_and_conflicts():
    with ephemeral_pg_session_factory() as (_, factory):
        with factory() as db:
            cat_short = _make_category(db, "ShortCat")
            cat_long = _make_category(db, "LongCat")
            _, biz, _, product, _, _ = _make_seller_product(
                db, categories=[cat_short, cat_long]
            )
            now = datetime.now(timezone.utc)

            # None configured -> no invented default
            pol, snap = resolve_return_policy(
                db,
                product_id=product.id,
                category_ids=[cat_short.id, cat_long.id],
                business_id=biz.id,
                as_of=now,
            )
            assert pol is None
            assert snap["source"] == "none_configured"
            assert snap["return_window_days"] is None

            # Platform default (30)
            p_plat = create_return_policy(
                db, ReturnPolicyCreateRequest(scope="platform", return_window_days=30)
            )
            pol, snap = resolve_return_policy(
                db, product_id=product.id, category_ids=[cat_short.id], business_id=biz.id, as_of=now
            )
            assert pol.id == p_plat.id and snap["scope"] == "platform"

            # Seller overrides platform (21)
            p_seller = create_return_policy(
                db,
                ReturnPolicyCreateRequest(scope="seller", business_id=biz.id, return_window_days=21),
            )
            pol, snap = resolve_return_policy(
                db, product_id=product.id, category_ids=[cat_short.id], business_id=biz.id, as_of=now
            )
            assert pol.id == p_seller.id and snap["scope"] == "seller"

            # Category overrides seller; multiple categories tie-break picks longest window (15 > 7)
            create_return_policy(
                db,
                ReturnPolicyCreateRequest(scope="category", category_id=cat_short.id, return_window_days=7),
            )
            p_cat_long = create_return_policy(
                db,
                ReturnPolicyCreateRequest(scope="category", category_id=cat_long.id, return_window_days=15),
            )
            pol, snap = resolve_return_policy(
                db,
                product_id=product.id,
                category_ids=[cat_short.id, cat_long.id],
                business_id=biz.id,
                as_of=now,
            )
            assert pol.id == p_cat_long.id and snap["scope"] == "category" and pol.return_window_days == 15

            # Inactive, expired, and future product policies are ignored
            create_return_policy(
                db,
                ReturnPolicyCreateRequest(
                    scope="product",
                    product_id=product.id,
                    return_window_days=0,
                    is_active=False,
                ),
            )
            create_return_policy(
                db,
                ReturnPolicyCreateRequest(
                    scope="product",
                    product_id=product.id,
                    return_window_days=0,
                    effective_from=now - timedelta(days=10),
                    effective_until=now - timedelta(days=1),
                ),
            )
            create_return_policy(
                db,
                ReturnPolicyCreateRequest(
                    scope="product",
                    product_id=product.id,
                    return_window_days=0,
                    effective_from=now + timedelta(days=1),
                    effective_until=now + timedelta(days=10),
                ),
            )
            pol, snap = resolve_return_policy(
                db,
                product_id=product.id,
                category_ids=[cat_short.id, cat_long.id],
                business_id=biz.id,
                as_of=now,
            )
            assert pol.id == p_cat_long.id  # Still category!

            # Active product policy in window wins
            p_prod = create_return_policy(
                db,
                ReturnPolicyCreateRequest(
                    scope="product",
                    product_id=product.id,
                    return_window_days=5,
                    effective_from=now - timedelta(hours=1),
                    effective_until=now + timedelta(hours=1),
                ),
            )
            pol, snap = resolve_return_policy(
                db,
                product_id=product.id,
                category_ids=[cat_short.id, cat_long.id],
                business_id=biz.id,
                as_of=now,
            )
            assert pol.id == p_prod.id and snap["scope"] == "product" and pol.return_window_days == 5

            # Overlapping active policy rejected
            with pytest.raises(ReturnPolicyConflictError):
                create_return_policy(
                    db,
                    ReturnPolicyCreateRequest(
                        scope="product",
                        product_id=product.id,
                        return_window_days=3,
                        effective_from=now,
                        effective_until=now + timedelta(hours=2),
                    ),
                )

            # Update conflict check: extending expired product policy to overlap active one raises 409
            expired_prod = (
                db.query(ReturnPolicy)
                .filter(
                    ReturnPolicy.scope == "product",
                    ReturnPolicy.product_id == product.id,
                    ReturnPolicy.effective_until < now,
                )
                .first()
            )
            with pytest.raises(ReturnPolicyConflictError):
                update_return_policy(
                    db,
                    expired_prod.id,
                    ReturnPolicyUpdateRequest(effective_until=now + timedelta(hours=1)),
                )


# ---------------------------------------------------------------------------
# 3. Checkout snapshots, immutability, boundaries, 0-day, partial shipments,
#    multi-seller isolation, legacy NULL snapshot, and guest enforcement
# ---------------------------------------------------------------------------
def test_checkout_snapshot_immutability_boundaries_and_partial_shipments():
    with ephemeral_pg_session_factory() as (_, factory):
        with factory() as db:
            buyer_user = _make_user(db, "CUSTOMER")
            customer = _make_customer(db, buyer_user)
            cat = _make_category(db)

            _, biz_a, _, prod_a, var_a, _ = _make_seller_product(db, categories=[cat], stock=20)
            _, biz_b, _, prod_b, var_b, _ = _make_seller_product(db, stock=20)

            # Seller A product has 7-day policy; Seller B has 0-day (non-returnable)
            create_return_policy(
                db, ReturnPolicyCreateRequest(scope="product", product_id=prod_a.id, return_window_days=7)
            )
            create_return_policy(
                db, ReturnPolicyCreateRequest(scope="product", product_id=prod_b.id, return_window_days=0)
            )

            # Checkout multi-seller order
            order_dict = _checkout_cart(
                db,
                customer=customer,
                email=buyer_user.email,
                variants_qty=[(var_a, 4), (var_b, 2)],
            )
            order_id = order_dict["id"]
            so_by_biz = {so["business_id"]: so for so in order_dict["seller_orders"]}
            oi_a = db.get(OrderItem, so_by_biz[biz_a.id]["items"][0].id)
            oi_b = db.get(OrderItem, so_by_biz[biz_b.id]["items"][0].id)

            # Verify snapshot contents & serialized field
            assert oi_a.return_window_days == 7
            assert oi_a.return_policy_snapshot["source"] == "policy"
            assert oi_a.return_policy_snapshot["scope"] == "product"
            assert oi_a.return_policy_snapshot["order_id"] == str(order_id)
            assert oi_a.return_policy_snapshot["seller_order_id"] == str(so_by_biz[biz_a.id]["id"])
            assert oi_a.return_policy_snapshot["order_item_id"] == str(oi_a.id)
            assert so_by_biz[biz_a.id]["items"][0].return_window_days == 7

            assert oi_b.return_window_days == 0
            assert oi_b.return_policy_snapshot["return_window_days"] == 0

            # Mutate live policy AFTER checkout: change prod_a from 7 -> 0 days.
            # OrderItem snapshot MUST stay immutable at 7 days!
            pol_a = (
                db.query(ReturnPolicy)
                .filter(ReturnPolicy.scope == "product", ReturnPolicy.product_id == prod_a.id)
                .one()
            )
            update_return_policy(db, pol_a.id, ReturnPolicyUpdateRequest(return_window_days=0))
            db.refresh(oi_a)
            assert oi_a.return_window_days == 7

            # Exact inclusive UTC boundary unit checks
            delivered_base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
            check_order_item_return_window(
                order_item=oi_a,
                delivered_at=delivered_base,
                now=delivered_base + timedelta(days=7),  # Exact boundary -> allowed
            )
            with pytest.raises(ValueError, match="expired"):
                check_order_item_return_window(
                    order_item=oi_a,
                    delivered_at=delivered_base,
                    now=delivered_base + timedelta(days=7, seconds=1),  # 1s past -> rejected
                )

            # Partial shipments: A1 delivered 10 days ago (expired), A2 delivered 2 days ago (eligible)
            now = datetime.now(timezone.utc)
            _, si_a1 = _mark_paid_and_ship_delivered(
                db,
                order_id=order_id,
                seller_order_id=so_by_biz[biz_a.id]["id"],
                business_id=biz_a.id,
                order_item_id=oi_a.id,
                quantity=2,
                delivered_at=now - timedelta(days=10),
            )
            _, si_a2 = _mark_paid_and_ship_delivered(
                db,
                order_id=order_id,
                seller_order_id=so_by_biz[biz_a.id]["id"],
                business_id=biz_a.id,
                order_item_id=oi_a.id,
                quantity=2,
                delivered_at=now - timedelta(days=2),
            )
            _, si_b = _mark_paid_and_ship_delivered(
                db,
                order_id=order_id,
                seller_order_id=so_by_biz[biz_b.id]["id"],
                business_id=biz_b.id,
                order_item_id=oi_b.id,
                quantity=2,
                delivered_at=now - timedelta(hours=1),
            )

            # Shipment A1 expired -> rejected
            with pytest.raises(ValueError, match="expired"):
                create_marketplace_return(
                    db,
                    order_id=order_id,
                    seller_order_id=so_by_biz[biz_a.id]["id"],
                    customer_id=customer.id,
                    requested_by_user_id=buyer_user.id,
                    return_data=ReturnCreate(
                        reason="Too late",
                        items=[ReturnItemCreate(shipment_item_id=si_a1.id, quantity=1)],
                    ),
                )

            # Shipment A2 within window (using snapshot 7 days even though live policy is now 0!) -> allowed
            ret1 = create_marketplace_return(
                db,
                order_id=order_id,
                seller_order_id=so_by_biz[biz_a.id]["id"],
                customer_id=customer.id,
                requested_by_user_id=buyer_user.id,
                return_data=ReturnCreate(
                    reason="Partial return",
                    items=[ReturnItemCreate(shipment_item_id=si_a2.id, quantity=1)],
                ),
            )
            assert ret1.status == "requested"

            # Excessive duplicate return on A2 still rejected
            with pytest.raises(ValueError, match="remain eligible"):
                create_marketplace_return(
                    db,
                    order_id=order_id,
                    seller_order_id=so_by_biz[biz_a.id]["id"],
                    customer_id=customer.id,
                    requested_by_user_id=buyer_user.id,
                    return_data=ReturnCreate(
                        reason="Too many",
                        items=[ReturnItemCreate(shipment_item_id=si_a2.id, quantity=2)],
                    ),
                )

            # Seller B 0-day return policy -> non-returnable immediately upon delivery
            with pytest.raises(ValueError, match="0-day return policy"):
                create_marketplace_return(
                    db,
                    order_id=order_id,
                    seller_order_id=so_by_biz[biz_b.id]["id"],
                    customer_id=customer.id,
                    requested_by_user_id=buyer_user.id,
                    return_data=ReturnCreate(
                        reason="Changed mind",
                        items=[ReturnItemCreate(shipment_item_id=si_b.id, quantity=1)],
                    ),
                )

            # Legacy historical OrderItem (NULL snapshot) remains returnable even if delivered 90 days ago
            oi_a.return_policy_snapshot = None
            oi_a.return_window_days = None
            db.commit()
            ret_legacy = create_marketplace_return(
                db,
                order_id=order_id,
                seller_order_id=so_by_biz[biz_a.id]["id"],
                customer_id=customer.id,
                requested_by_user_id=buyer_user.id,
                return_data=ReturnCreate(
                    reason="Legacy order return",
                    items=[ReturnItemCreate(shipment_item_id=si_a1.id, quantity=1)],
                ),
            )
            assert ret_legacy.status == "requested"

            # Guest order with no configured policy gets source="none_configured" and stays returnable
            _, biz_c, _, _, var_c, _ = _make_seller_product(db, stock=10)
            guest_email = f"guest-{uuid.uuid4().hex[:6]}@example.com"
            guest_order = _checkout_cart(
                db,
                customer=None,
                email=guest_email,
                variants_qty=[(var_c, 1)],
            )
            g_so = guest_order["seller_orders"][0]
            g_oi = db.get(OrderItem, g_so["items"][0].id)
            assert g_oi.return_window_days is None
            assert g_oi.return_policy_snapshot["source"] == "none_configured"

            _, g_si = _mark_paid_and_ship_delivered(
                db,
                order_id=guest_order["id"],
                seller_order_id=g_so["id"],
                business_id=biz_c.id,
                order_item_id=g_oi.id,
                quantity=1,
                delivered_at=now - timedelta(days=30),
            )
            g_ret = create_guest_marketplace_return(
                db,
                order_number=guest_order["order_number"],
                customer_email=guest_email,
                seller_order_id=g_so["id"],
                return_data=ReturnCreate(
                    reason="Guest return",
                    items=[ReturnItemCreate(shipment_item_id=g_si.id, quantity=1)],
                ),
            )
            assert g_ret.status == "requested"

            # Guest order WITH expired 3-day snapshot is rejected
            create_return_policy(
                db,
                ReturnPolicyCreateRequest(scope="seller", business_id=biz_c.id, return_window_days=3),
            )
            guest_order_2 = _checkout_cart(
                db,
                customer=None,
                email=guest_email,
                variants_qty=[(var_c, 1)],
            )
            g2_so = guest_order_2["seller_orders"][0]
            g2_oi = db.get(OrderItem, g2_so["items"][0].id)
            assert g2_oi.return_window_days == 3
            _, g2_si = _mark_paid_and_ship_delivered(
                db,
                order_id=guest_order_2["id"],
                seller_order_id=g2_so["id"],
                business_id=biz_c.id,
                order_item_id=g2_oi.id,
                quantity=1,
                delivered_at=now - timedelta(days=5),
            )
            with pytest.raises(ValueError, match="expired"):
                create_guest_marketplace_return(
                    db,
                    order_number=guest_order_2["order_number"],
                    customer_email=guest_email,
                    seller_order_id=g2_so["id"],
                    return_data=ReturnCreate(
                        reason="Too late guest",
                        items=[ReturnItemCreate(shipment_item_id=g2_si.id, quantity=1)],
                    ),
                )


# ---------------------------------------------------------------------------
# 4. Admin, Seller, and Public APIs (RBAC, extra="forbid", isolation, 404/409)
# ---------------------------------------------------------------------------
def test_return_policy_admin_seller_and_public_apis(
    client: TestClient,
    db_session: Session,
    auth_headers,
):
    admin = _make_user(db_session, "MARKETPLACE_ADMIN")
    seller_a_user, biz_a, _, prod_a, _, _ = _make_seller_product(db_session)
    seller_b_user, biz_b, _, _, _, _ = _make_seller_product(db_session)
    draft_user, _, _, draft_prod, _, _ = _make_seller_product(db_session, product_status="draft")
    pending_user, _, _, pending_prod, _, _ = _make_seller_product(
        db_session, approval_status="pending"
    )
    staff = _make_user(db_session, "SELLER", email_prefix="r65staff")
    db_session.add(
        BusinessMembership(business_id=biz_a.id, user_id=staff.id, role="staff", status="active")
    )
    db_session.commit()
    customer = _make_user(db_session, "CUSTOMER")
    cat = _make_category(db_session)

    a_h = auth_headers(admin)
    sa_h = auth_headers(seller_a_user)
    sb_h = auth_headers(seller_b_user)
    st_h = auth_headers(staff)
    c_h = auth_headers(customer)

    # Admin RBAC
    for hdrs in (sa_h, c_h):
        assert client.get("/admin/return-policies", headers=hdrs).status_code == 403
        assert (
            client.post(
                "/admin/return-policies",
                headers=hdrs,
                json={"scope": "platform", "return_window_days": 14},
            ).status_code
            == 403
        )
    assert client.get("/admin/return-policies").status_code == 401

    # Public endpoint before any policy -> none_configured, returnable=True
    pub = client.get(f"/marketplace/products/{prod_a.id}/return-policy")
    assert pub.status_code == 200
    assert pub.json() == {
        "product_id": str(prod_a.id),
        "source": "none_configured",
        "scope": None,
        "return_window_days": None,
        "returnable": True,
    }
    # Draft, pending-seller, and nonexistent products return 404
    assert client.get(f"/marketplace/products/{draft_prod.id}/return-policy").status_code == 404
    assert client.get(f"/marketplace/products/{pending_prod.id}/return-policy").status_code == 404
    assert client.get(f"/marketplace/products/{uuid.uuid4()}/return-policy").status_code == 404

    # Admin validation: extra="forbid", invalid scope/FK, negative days, missing target
    assert (
        client.post(
            "/admin/return-policies",
            headers=a_h,
            json={"scope": "platform", "return_window_days": 10, "extra": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/admin/return-policies",
            headers=a_h,
            json={"scope": "platform", "return_window_days": -1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/admin/return-policies",
            headers=a_h,
            json={"scope": "platform", "business_id": str(biz_a.id), "return_window_days": 10},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/admin/return-policies",
            headers=a_h,
            json={"scope": "category", "category_id": str(uuid.uuid4()), "return_window_days": 10},
        ).status_code
        == 404
    )

    # Admin creates platform & category policies; verifies audit user IDs
    r_plat = client.post(
        "/admin/return-policies",
        headers=a_h,
        json={"scope": "platform", "return_window_days": 30},
    )
    assert r_plat.status_code == 201
    assert r_plat.json()["created_by_user_id"] == str(admin.id)

    # Duplicate overlapping platform policy -> 409
    assert (
        client.post(
            "/admin/return-policies",
            headers=a_h,
            json={"scope": "platform", "return_window_days": 14},
        ).status_code
        == 409
    )

    r_cat = client.post(
        "/admin/return-policies",
        headers=a_h,
        json={"scope": "category", "category_id": str(cat.id), "return_window_days": 10},
    )
    assert r_cat.status_code == 201

    # Seller A cannot inject scope/business_id
    assert (
        client.post(
            f"/businesses/{biz_a.id}/return-policy",
            headers=sa_h,
            json={"scope": "platform", "return_window_days": 99},
        ).status_code
        == 422
    )
    # Staff can read, cannot mutate; Seller B & customer blocked
    assert client.get(f"/businesses/{biz_a.id}/return-policy", headers=st_h).status_code == 200
    assert (
        client.post(
            f"/businesses/{biz_a.id}/return-policy",
            headers=st_h,
            json={"return_window_days": 12},
        ).status_code
        == 403
    )
    assert client.get(f"/businesses/{biz_a.id}/return-policy", headers=sb_h).status_code == 403
    assert client.get(f"/businesses/{biz_a.id}/return-policy", headers=c_h).status_code == 403

    # Seller A creates seller policy (0 days -> public shows returnable=False)
    r_sa = client.post(
        f"/businesses/{biz_a.id}/return-policy",
        headers=sa_h,
        json={"return_window_days": 0},
    )
    assert r_sa.status_code == 201
    sa_pol_id = r_sa.json()["id"]
    assert r_sa.json()["scope"] == "seller"
    assert r_sa.json()["business_id"] == str(biz_a.id)
    assert r_sa.json()["created_by_user_id"] == str(seller_a_user.id)

    pub2 = client.get(f"/marketplace/products/{prod_a.id}/return-policy")
    assert pub2.status_code == 200
    assert pub2.json()["scope"] == "seller"
    assert pub2.json()["return_window_days"] == 0
    assert pub2.json()["returnable"] is False

    # Seller A updates & deactivates -> public falls back to platform (30 days)
    r_upd = client.patch(
        f"/businesses/{biz_a.id}/return-policy/{sa_pol_id}",
        headers=sa_h,
        json={"return_window_days": 12},
    )
    assert r_upd.status_code == 200 and r_upd.json()["return_window_days"] == 12
    assert (
        client.post(
            f"/businesses/{biz_a.id}/return-policy/{sa_pol_id}/deactivate",
            headers=sa_h,
        ).status_code
        == 200
    )
    pub3 = client.get(f"/marketplace/products/{prod_a.id}/return-policy")
    assert pub3.json()["scope"] == "platform" and pub3.json()["return_window_days"] == 30

    # Seller B cannot touch Seller A's policy
    assert (
        client.patch(
            f"/businesses/{biz_b.id}/return-policy/{sa_pol_id}",
            headers=sb_h,
            json={"return_window_days": 5},
        ).status_code
        == 404
    )

    # Admin lists with filter, gets, updates, deactivates, reactivates
    lst = client.get("/admin/return-policies?scope=platform&is_active=true", headers=a_h)
    assert lst.status_code == 200 and lst.json()["total"] == 1
    assert client.get(f"/admin/return-policies/{r_plat.json()['id']}", headers=a_h).status_code == 200
    assert (
        client.post(
            f"/admin/return-policies/{r_plat.json()['id']}/deactivate",
            headers=a_h,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/admin/return-policies/{r_plat.json()['id']}/activate",
            headers=a_h,
        ).status_code
        == 200
    )
