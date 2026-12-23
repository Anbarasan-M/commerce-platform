from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipping_rule import ShippingRule
from app.models.store import Store
from app.models.tax_rule import TaxRule
from app.models.user import User
from app.models.user_role import UserRole
from app.services.cart_service import preview_marketplace_cart
from app.services.marketplace_order_service import (
    build_checkout_scope_key,
    checkout_marketplace_cart,
    compute_checkout_request_hash,
)
from app.services.payment_service import (
    finalize_captured_payment,
    initiate_marketplace_payment,
)
from tests.pg_isolation import ephemeral_pg_session_factory


def _seed_marketplace_fixture(
    db: Session,
    *,
    single_seller: bool = False,
    seller1_price: Decimal = Decimal("400.00"),
    seller2_price: Decimal = Decimal("600.00"),
    seller1_tax_class: str = "standard",
    seller2_tax_class: str = "reduced",
    stock: int = 20,
):
    admin = User(
        first_name="Admin",
        last_name="One",
        email=f"adm-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
        is_verified=True,
    )
    buyer_user = User(
        first_name="Buyer",
        last_name="One",
        email=f"buy-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
        is_verified=True,
    )
    db.add_all([admin, buyer_user])
    db.flush()
    db.add_all(
        [
            UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=buyer_user.id, role="CUSTOMER"),
        ]
    )
    if (
        db.query(CommissionRule)
        .filter(CommissionRule.business_id.is_(None), CommissionRule.is_active.is_(True))
        .first()
        is None
    ):
        db.add(CommissionRule(business_id=None, rate=Decimal("0.1000"), is_active=True))

    customer = Customer(
        business_id=None,
        user_id=buyer_user.id,
        first_name="Buyer",
        last_name="One",
        email=buyer_user.email,
        status="active",
    )
    db.add(customer)
    db.flush()

    specs = [(seller1_price, seller1_tax_class)]
    if not single_seller:
        specs.append((seller2_price, seller2_tax_class))

    sellers = []
    for idx, (price, tax_class) in enumerate(specs):
        su = User(
            first_name=f"Seller{idx}",
            last_name="Owner",
            email=f"sel{idx}-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=hash_password("StrongPassword123!"),
            is_active=True,
        )
        db.add(su)
        db.flush()
        biz = Business(
            name=f"Biz {idx}",
            slug=f"biz-{idx}-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()
        db.add(
            BusinessMembership(
                user_id=su.id, business_id=biz.id, role="owner", status="active"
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
        prod = Product(
            business_id=biz.id,
            store_id=store.id,
            name=f"Product {idx}",
            slug=f"prod-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
            tax_class=tax_class,
        )
        db.add(prod)
        db.flush()
        var = ProductVariant(
            product_id=prod.id,
            name="Default",
            sku=f"SKU-{idx}-{uuid.uuid4().hex[:8]}",
            price=price,
            status="active",
        )
        db.add(var)
        db.flush()
        inv = Inventory(variant_id=var.id, quantity_on_hand=stock, reserved_quantity=0)
        db.add(inv)
        sellers.append((biz, store, prod, var, inv))

    cart = Cart(
        session_id=uuid.uuid4(),
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        currency="INR",
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(cart)
    db.flush()
    for _, _, _, var, _ in sellers:
        db.add(
            CartItem(
                cart_id=cart.id,
                variant_id=var.id,
                quantity=1,
                unit_price=var.price,
            )
        )
    db.commit()
    return admin, buyer_user, customer, cart, sellers


def _addr(country_code: str = "IN", state: str = "Karnataka") -> dict:
    return {
        "address_line_1": "10 MG Road",
        "city": "Bengaluru",
        "state": state,
        "postal_code": "560001",
        "country_code": country_code,
    }


def test_postgres_single_and_multi_seller_checkout_snapshots_commission_and_payment():
    with ephemeral_pg_session_factory() as (_, pg_factory):
        with pg_factory() as s:
            _, buyer, customer, cart, sellers = _seed_marketplace_fixture(
                s,
                single_seller=False,
                seller1_price=Decimal("400.00"),
                seller2_price=Decimal("600.00"),
                seller1_tax_class="standard",
                seller2_tax_class="reduced",
            )
            biz1, _, _, _, _ = sellers[0]
            biz2, _, _, _, _ = sellers[1]

            # Platform default: ₹50, free shipping >= ₹500 (so seller 2 gets FREE shipping!).
            # Seller 1 override in Karnataka: ₹30 flat rate (no free threshold).
            r_plat = ShippingRule(
                business_id=None,
                country_code="IN",
                region=None,
                currency="INR",
                flat_rate=Decimal("50.00"),
                free_shipping_threshold=Decimal("500.00"),
            )
            r_s1 = ShippingRule(
                business_id=biz1.id,
                country_code="IN",
                region="Karnataka",
                currency="INR",
                flat_rate=Decimal("30.00"),
            )
            t_std = TaxRule(
                country_code="IN",
                region=None,
                tax_class="standard",
                tax_name="GST-18",
                rate=Decimal("0.1800"),
                currency="INR",
            )
            t_red = TaxRule(
                country_code="IN",
                region=None,
                tax_class="reduced",
                tax_name="GST-5",
                rate=Decimal("0.0500"),
                currency="INR",
            )
            s.add_all([r_plat, r_s1, t_std, t_red])
            s.commit()

            # Preview MUST match checkout totals bit-for-bit!
            preview = preview_marketplace_cart(
                s, cart=cart, country_code="IN", region="Karnataka"
            )
            assert preview["subtotal"] == Decimal("1000.00")
            assert preview["shipping_fee"] == Decimal("30.00")  # Seller 1: 30, Seller 2: 0 (free >= 500)
            assert preview["tax_amount"] == Decimal("102.00")  # 400*0.18=72 + 600*0.05=30
            assert preview["estimated_total"] == Decimal("1132.00")

            order_dict = checkout_marketplace_cart(
                s,
                cart=cart,
                customer_name="Buyer One",
                customer_email=buyer.email,
                customer_phone="+919876543210",
                shipping_address=_addr(),
                idempotency_key="pg-r644-snap",
            )
            order = s.get(Order, order_dict["id"])
            assert order.subtotal == preview["subtotal"]
            assert order.shipping_fee == preview["shipping_fee"]
            assert order.tax_amount == preview["tax_amount"]
            assert order.total_amount == preview["estimated_total"]
            assert order.tax_snapshot["tax_amount"] == "102.00"

            sos = (
                s.query(SellerOrder)
                .filter_by(marketplace_order_id=order.id)
                .all()
            )
            so_by_biz = {so.business_id: so for so in sos}
            so1, so2 = so_by_biz[biz1.id], so_by_biz[biz2.id]
            assert so1.shipping_fee == Decimal("30.00")
            assert so1.shipping_rule_snapshot["rule_id"] == str(r_s1.id)
            assert so1.tax_amount == Decimal("72.00")
            assert so1.total_amount == Decimal("502.00")

            assert so2.shipping_fee == Decimal("0.00")
            assert so2.shipping_rule_snapshot["free_shipping_applied"] is True
            assert so2.tax_amount == Decimal("30.00")
            assert so2.total_amount == Decimal("630.00")

            # Parent == exact sum of children
            assert order.shipping_fee == so1.shipping_fee + so2.shipping_fee
            assert order.tax_amount == so1.tax_amount + so2.tax_amount
            assert order.total_amount == so1.total_amount + so2.total_amount

            # Item snapshots persisted
            oi1 = s.query(OrderItem).filter_by(seller_order_id=so1.id).one()
            assert oi1.tax_amount == Decimal("72.00")
            assert oi1.tax_snapshot["rate"] == "0.1800"
            assert oi1.tax_snapshot["taxable_amount"] == "400.00"

            # Payment amount MUST match persisted checkout total including shipping & tax
            pay = initiate_marketplace_payment(
                s,
                order_id=order.id,
                customer_id=customer.id,
                guest_email=None,
            )
            assert pay.amount == Decimal("1132.00")

            # Capture payment -> verify commissionable base excludes shipping & tax and NO tax ledger entry!
            finalize_captured_payment(
                s,
                order=order,
                seller_orders=sos,
                payment=pay,
                gateway_payment={
                    "id": "pay_r644_1",
                    "status": "captured",
                    "captured": True,
                    "fee": 0,
                    "currency": "INR",
                },
                gateway_payment_id="pay_r644_1",
            )
            s.commit()

            s.refresh(so1)
            s.refresh(so2)
            # 10% commission on merchandise ONLY (400 -> 40, 600 -> 60), NOT on shipping or tax!
            assert so1.commission_amount == Decimal("40.00")
            assert so2.commission_amount == Decimal("60.00")

            ledger_types = {
                e.entry_type
                for e in s.query(SellerLedgerEntry)
                .filter_by(seller_order_id=so1.id)
                .all()
            }
            assert "gross_earning" in ledger_types
            assert "shipping_earning" in ledger_types
            assert "marketplace_commission" in ledger_types
            assert not any("tax" in t for t in ledger_types)

            # Mutate / deactivate all rules -> idempotent retry MUST return original snapshots!
            r_plat.is_active = False
            r_s1.flat_rate = Decimal("999.00")
            t_std.rate = Decimal("0.2800")
            t_red.is_active = False
            s.commit()

            retry = checkout_marketplace_cart(
                s,
                cart=cart,
                customer_name="Buyer One",
                customer_email=buyer.email,
                customer_phone="+919876543210",
                shipping_address=_addr(),
                idempotency_key="pg-r644-snap",
            )
            assert retry["id"] == order.id
            assert Decimal(str(retry["shipping_fee"])) == Decimal("30.00")
            assert Decimal(str(retry["tax_amount"])) == Decimal("102.00")
            assert Decimal(str(retry["total_amount"])) == Decimal("1132.00")

            s.refresh(so1)
            assert so1.shipping_rule_snapshot["flat_rate"] == "30.00"


def test_postgres_concurrent_checkout_idempotency_and_rollback():
    with ephemeral_pg_session_factory() as (_, pg_factory):
        with pg_factory() as s:
            _, buyer, customer, cart, sellers = _seed_marketplace_fixture(
                s, single_seller=True, seller1_price=Decimal("250.00"), stock=10
            )
            s.add(
                ShippingRule(
                    business_id=None, country_code="IN", currency="INR", flat_rate=Decimal("40.00")
                )
            )
            s.add(
                TaxRule(
                    country_code="IN", tax_class="standard", tax_name="GST", rate=Decimal("0.1200"), currency="INR"
                )
            )
            s.commit()
            cart_id = cart.id
            buyer_email = buyer.email
            customer_id = customer.id
            var_id = sellers[0][3].id

        addr = _addr()
        scope_key = build_checkout_scope_key(customer_id=customer_id, customer_email=buyer_email)
        req_hash = compute_checkout_request_hash(
            cart_id=cart_id,
            customer_name="Buyer One",
            customer_email=buyer_email,
            customer_phone="+919876543210",
            shipping_address=addr,
        )

        def _do_checkout(_):
            with pg_factory() as s:
                c = s.get(Cart, cart_id)
                res = checkout_marketplace_cart(
                    s,
                    cart=c,
                    customer_name="Buyer One",
                    customer_email=buyer_email,
                    customer_phone="+919876543210",
                    shipping_address=addr,
                    idempotency_key="pg-r644-race",
                    scope_key=scope_key,
                    request_hash=req_hash,
                )
                return (res["id"], Decimal(str(res["total_amount"])))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_do_checkout, range(2)))
        assert len({r[0] for r in results}) == 1
        assert results[0][1] == Decimal("320.00")  # 250 + 40 shipping + 30 tax

        # Rollback test: insufficient stock leaves zero partial orders/reservations
        with pg_factory() as s:
            _, b2, _, c2, sel2 = _seed_marketplace_fixture(
                s, single_seller=True, seller1_price=Decimal("200.00"), stock=0
            )
            before_orders = s.query(Order).count()
            before_res = s.query(InventoryReservation).count()
            try:
                checkout_marketplace_cart(
                    s,
                    cart=c2,
                    customer_name="Fail Buyer",
                    customer_email=b2.email,
                    customer_phone="+919876543210",
                    shipping_address=addr,
                )
                raise AssertionError("Expected insufficient stock ValueError")
            except ValueError:
                pass
            assert s.query(Order).count() == before_orders
            assert s.query(InventoryReservation).count() == before_res
            assert s.query(Inventory).filter_by(variant_id=sel2[0][3].id).one().reserved_quantity == 0
            assert s.query(Inventory).filter_by(variant_id=var_id).one().reserved_quantity == 1
