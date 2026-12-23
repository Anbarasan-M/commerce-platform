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
from app.models.shipping_rule import ShippingRule
from app.models.store import Store
from app.models.tax_rule import TaxRule
from app.models.user import User
from app.models.user_role import UserRole
from app.services.ledger_service import get_seller_balance
from app.services.marketplace_order_service import (
    checkout_marketplace_cart,
    update_seller_order_status,
)
from app.services.payment_service import (
    finalize_captured_payment,
    initiate_marketplace_payment,
)
import app.services.refund_service as rs
from app.services.refund_service import (
    finalize_processed_refund,
    initiate_marketplace_return_refund,
    initiate_marketplace_seller_order_refund,
)
from tests.pg_isolation import ephemeral_pg_session_factory


def _seed_taxed_order(
    db: Session,
    *,
    price: Decimal = Decimal("500.00"),
    qty: int = 2,
    shipping_rate: Decimal = Decimal("50.00"),
    tax_rate: Decimal = Decimal("0.1800"),
):
    admin = User(
        first_name="Admin",
        last_name="R646",
        email=f"adm646-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
        is_verified=True,
    )
    buyer = User(
        first_name="Buyer",
        last_name="R646",
        email=f"buy646-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
        is_verified=True,
    )
    seller = User(
        first_name="Seller",
        last_name="R646",
        email=f"sel646-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("StrongPassword123!"),
        is_active=True,
    )
    db.add_all([admin, buyer, seller])
    db.flush()
    db.add_all(
        [
            UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=buyer.id, role="CUSTOMER"),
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
        user_id=buyer.id,
        first_name="Buyer",
        last_name="R646",
        email=buyer.email,
        status="active",
    )
    biz = Business(
        name="TaxRefund Biz",
        slug=f"trb-{uuid.uuid4().hex[:8]}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add_all([customer, biz])
    db.flush()
    db.add(BusinessMembership(user_id=seller.id, business_id=biz.id, role="owner", status="active"))
    store = Store(business_id=biz.id, name="TR Store", slug=f"trs-{uuid.uuid4().hex[:8]}", status="active")
    db.add(store)
    db.flush()
    prod = Product(business_id=biz.id, store_id=store.id, name="Taxed Item", slug=f"ti-{uuid.uuid4().hex[:8]}", status="active", tax_class="standard")
    db.add(prod)
    db.flush()
    var = ProductVariant(product_id=prod.id, name="Default", sku=f"SKU-{uuid.uuid4().hex[:8]}", price=price, status="active")
    db.add(var)
    db.flush()
    db.add(Inventory(variant_id=var.id, quantity_on_hand=20, reserved_quantity=0))

    sr = ShippingRule(business_id=None, country_code="IN", currency="INR", flat_rate=shipping_rate)
    tr = TaxRule(country_code="IN", tax_class="standard", tax_name="GST-18", rate=tax_rate, currency="INR")
    cart = Cart(
        session_id=uuid.uuid4(),
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        currency="INR",
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add_all([sr, tr, cart])
    db.flush()
    db.add(CartItem(cart_id=cart.id, variant_id=var.id, quantity=qty, unit_price=price))
    db.commit()

    order_dict = checkout_marketplace_cart(
        db,
        cart=cart,
        customer_name="Buyer R646",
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
    order = db.get(Order, order_dict["id"])
    so = db.query(SellerOrder).filter_by(marketplace_order_id=order.id).one()
    oi = db.query(OrderItem).filter_by(seller_order_id=so.id).one()
    pay = initiate_marketplace_payment(db, order_id=order.id, customer_id=customer.id, guest_email=None)
    gw_pay_id = f"pay_{uuid.uuid4().hex[:10]}"
    pay.provider_payment_id = gw_pay_id
    db.commit()
    finalize_captured_payment(
        db,
        order=order,
        seller_orders=[so],
        payment=pay,
        gateway_payment={"id": gw_pay_id, "status": "captured", "captured": True, "fee": 0, "currency": "INR"},
        gateway_payment_id=gw_pay_id,
    )
    db.commit()
    return admin, biz, order, so, oi, pay, sr, tr


def test_postgres_taxed_return_partial_refunds_ledger_and_commission_reconciliation(monkeypatch):
    with ephemeral_pg_session_factory() as (_, pg_factory):
        with pg_factory() as s:
            # Subtotal: 1000.00 (2 x 500), Shipping: 50.00, Tax: 180.00 (18%), Total: 1230.00
            # Commission: 10% of 1000.00 = 100.00 (excludes shipping & tax!)
            # Seller balance after capture: 1000 + 50 - 100 = 950.00 (tax NEVER enters ledger!)
            admin, biz, order, so, oi, pay, sr, tr = _seed_taxed_order(s)
            assert order.total_amount == Decimal("1230.00")
            assert so.tax_amount == Decimal("180.00")
            assert so.commission_amount == Decimal("100.00")
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("950.00")

            # Change live rules AFTER checkout -> refunds MUST still use historical snapshot!
            tr.rate = Decimal("0.2800")
            sr.flat_rate = Decimal("999.00")
            s.commit()

            # Deliver 2 units and create TWO partial completed returns (1 unit each)
            shp = Shipment(
                business_id=biz.id,
                order_id=order.id,
                seller_order_id=so.id,
                shipment_number=f"SHP-{uuid.uuid4().hex[:8].upper()}",
                shipping_address=order.shipping_address,
                status="delivered",
                delivered_at=datetime.now(timezone.utc),
            )
            s.add(shp)
            s.flush()
            si = ShipmentItem(shipment_id=shp.id, order_item_id=oi.id, quantity=2)
            s.add(si)
            s.flush()

            ret_ids = []
            for idx in range(2):
                ret = Return(
                    business_id=biz.id,
                    order_id=order.id,
                    seller_order_id=so.id,
                    return_number=f"RET-{idx}-{uuid.uuid4().hex[:6].upper()}",
                    status="completed",
                    reason="Damaged",
                    completed_at=datetime.now(timezone.utc),
                )
                s.add(ret)
                s.flush()
                s.add(ReturnItem(return_id=ret.id, shipment_item_id=si.id, quantity=1))
                ret_ids.append(ret.id)
            s.commit()

            rfnd_counter = {"n": 0}

            def _mock_create_refund(**kw):
                rfnd_counter["n"] += 1
                return {
                    "id": f"rfnd_tax_{rfnd_counter['n']}_{uuid.uuid4().hex[:6]}",
                    "payment_id": kw["payment_id"],
                    "status": "processed",
                    "amount": kw["amount"],
                    "currency": "INR",
                }

            monkeypatch.setattr(rs, "create_razorpay_refund", _mock_create_refund)

            # Refund 1 (1 of 2 units): merchandise 500 + tax 90 = 590.00 (excludes shipping 50!)
            r1 = initiate_marketplace_return_refund(s, return_id=ret_ids[0], actor_user=admin)
            assert r1.amount == Decimal("590.00")
            assert r1.commissionable_refund_amount == Decimal("500.00")
            assert r1.tax_refund_amount == Decimal("90.00")
            # Seller balance: 950 - 500 (debit, NOT 590!) + 50 (commission reversal on 500) = 500.00
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("500.00")

            # Duplicate replay of finalize_processed_refund does NOT duplicate ledger entries
            assert finalize_processed_refund(
                s,
                refund=s.get(Refund, r1.id),
                order=s.get(Order, order.id),
                seller_orders=[s.get(SellerOrder, so.id)],
                payment=s.get(Payment, pay.id),
                gateway_payload={
                    "id": r1.provider_refund_id,
                    "payment_id": pay.provider_payment_id,
                    "status": "processed",
                    "amount": 59000,
                    "currency": "INR",
                },
            ) is False
            s.commit()
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("500.00")

            # Refund 2 (2nd of 2 units): merchandise 500 + tax 90 = 590.00
            r2 = initiate_marketplace_return_refund(s, return_id=ret_ids[1], actor_user=admin)
            assert r2.amount == Decimal("590.00")
            assert r2.commissionable_refund_amount == Decimal("500.00")
            assert r2.tax_refund_amount == Decimal("90.00")
            # Seller balance: 500 - 500 + 50 = 50.00 (exact retained shipping_earning!)
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("50.00")

            # Zero tax ledger entries exist!
            entry_types = {
                e.entry_type for e in s.query(SellerLedgerEntry).filter_by(seller_order_id=so.id).all()
            }
            assert not any("tax" in t for t in entry_types)

            # Historical snapshots remain completely untouched
            s.refresh(so)
            assert so.tax_snapshot["lines"][0]["rate"] == "0.1800"
            assert so.shipping_rule_snapshot["flat_rate"] == "50.00"


def test_postgres_taxed_cancellation_refund_with_and_without_shipping(monkeypatch):
    with ephemeral_pg_session_factory() as (_, pg_factory):
        # Case A: include_shipping=True -> full refund (1000 merch + 180 tax + 50 ship = 1230), seller balance -> 0.00!
        with pg_factory() as s:
            admin, biz, order, so, _, pay, _, _ = _seed_taxed_order(s)
            update_seller_order_status(s, business_id=biz.id, seller_order_id=so.id, new_status="cancelled")
            monkeypatch.setattr(
                rs,
                "create_razorpay_refund",
                lambda **kw: {
                    "id": f"rfnd_can_{uuid.uuid4().hex[:8]}",
                    "payment_id": kw["payment_id"],
                    "status": "processed",
                    "amount": kw["amount"],
                    "currency": "INR",
                },
            )
            r = initiate_marketplace_seller_order_refund(
                s, seller_order_id=so.id, actor_user=admin, include_shipping=True, reason="Cancelled"
            )
            assert r.amount == Decimal("1230.00")
            assert r.commissionable_refund_amount == Decimal("1000.00")
            assert r.tax_refund_amount == Decimal("180.00")
            # Capture: +1000 +50 -100 = 950; Refund debit: -(1230 - 180) = -1050; Comm rev: +100 -> EXACT 0.00!
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("0.00")

        # Case B: include_shipping=False -> 1000 merch + 180 tax = 1180, seller retains 50.00 shipping!
        with pg_factory() as s:
            admin, biz, order, so, _, pay, _, _ = _seed_taxed_order(s)
            update_seller_order_status(s, business_id=biz.id, seller_order_id=so.id, new_status="cancelled")
            r = initiate_marketplace_seller_order_refund(
                s, seller_order_id=so.id, actor_user=admin, include_shipping=False, reason="No ship"
            )
            assert r.amount == Decimal("1180.00")
            assert r.commissionable_refund_amount == Decimal("1000.00")
            assert r.tax_refund_amount == Decimal("180.00")
            assert get_seller_balance(s, business_id=biz.id, currency="INR")["available_unsettled_balance"] == Decimal("50.00")


def test_postgres_concurrent_partial_cancellation_refunds_on_taxed_order(monkeypatch):
    with ephemeral_pg_session_factory() as (_, pg_factory):
        with pg_factory() as s:
            admin, biz, _, so, _, _, _, _ = _seed_taxed_order(s)
            update_seller_order_status(s, business_id=biz.id, seller_order_id=so.id, new_status="cancelled")
            admin_id, so_id = admin.id, so.id

        monkeypatch.setattr(
            rs,
            "create_razorpay_refund",
            lambda **kw: {
                "id": f"rfnd_conc_{uuid.uuid4().hex[:8]}",
                "payment_id": kw["payment_id"],
                "status": "processed",
                "amount": kw["amount"],
                "currency": "INR",
            },
        )

        # Two concurrent 700.00 refund attempts against a 1230.00 total: ONLY 1 may succeed!
        def _attempt(_):
            with pg_factory() as s:
                u = s.get(User, admin_id)
                try:
                    initiate_marketplace_seller_order_refund(
                        s,
                        seller_order_id=so_id,
                        actor_user=u,
                        amount=Decimal("700.00"),
                        include_shipping=True,
                        reason="Race",
                    )
                    return "ok"
                except ValueError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_attempt, range(2)))
        assert sorted(outcomes) == ["ok", "rejected"], outcomes
