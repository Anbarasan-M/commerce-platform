from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

import pytest
import razorpay.errors
from sqlalchemy import func, select, text

from app.models.business import Business
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import (
    payment_gateway,
    reconciliation_runner,
    refund_reconciliation_service,
    refund_service,
)
from app.services.payment_webhook_service import process_razorpay_webhook_event
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.refund_service import (
    calculate_marketplace_return_refund_eligibility,
    finalize_processed_refund,
    initiate_marketplace_return_refund,
    initiate_marketplace_seller_order_refund,
    submit_marketplace_refund,
    sync_marketplace_refund,
)


def _patch_gateway(monkeypatch, attr_name: str, fake_fn) -> None:
    """Patch a gateway helper in payment_gateway and every importing service."""
    for mod in (payment_gateway, refund_service, refund_reconciliation_service):
        if hasattr(mod, attr_name):
            monkeypatch.setattr(mod, attr_name, fake_fn)


def _make_create_refund_mock(*, status: str = "processed", id_prefix: str = "rfnd", on_call=None):
    """Match create_razorpay_refund(payment_id, amount, refund_number, speed)."""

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


def _seed_shipping_address() -> dict:
    return {
        "line1": "221B Residency Road",
        "city": "Bengaluru",
        "state": "KA",
        "postal_code": "560001",
        "country": "IN",
    }


def _create_seeded_marketplace_scenario(
    db,
    *,
    items_spec: list[dict],
    discount_amount: Decimal = Decimal("0.00"),
    shipping_fee: Decimal = Decimal("0.00"),
    commission_rate: Decimal = Decimal("0.1000"),
    payment_amount: Decimal | None = None,
    payment_status: str = "captured",
    so_status: str = "delivered",
    order_status: str = "delivered",
    seed_extra_seller_order: dict | None = None,
    post_ledger: bool = True,
) -> dict:
    """
    Create a deterministic multi-vendor/marketplace order scenario with optional
    shipments, delivered items, captured payment, and seller ledger baseline entries.
    Works identically on both SQLite and PostgreSQL sessions.
    """
    suffix = uuid.uuid4().hex[:10]
    addr = _seed_shipping_address()

    admin_user = User(
        first_name="Admin",
        last_name="User",
        email=f"admin-{suffix}@example.com",
        password_hash="hashed-pw",
        is_active=True,
        is_verified=True,
    )
    seller_user = User(
        first_name="Seller",
        last_name="One",
        email=f"seller1-{suffix}@example.com",
        password_hash="hashed-pw",
        is_active=True,
        is_verified=True,
    )
    buyer_user = User(
        first_name="Buyer",
        last_name="One",
        email=f"buyer-{suffix}@example.com",
        password_hash="hashed-pw",
        is_active=True,
        is_verified=True,
    )
    db.add_all([admin_user, seller_user, buyer_user])
    db.flush()

    db.add_all(
        [
            UserRole(user_id=admin_user.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=seller_user.id, role="SELLER"),
            UserRole(user_id=buyer_user.id, role="CUSTOMER"),
        ]
    )

    business1 = Business(
        name=f"Seller One {suffix}",
        slug=f"seller-one-{suffix}",
        business_type="retail",
        country_code="IN",
        currency="INR",
        timezone="Asia/Kolkata",
        status="active",
        approval_status="approved",
    )
    db.add(business1)
    db.flush()

    store1 = Store(
        business_id=business1.id,
        name=f"Store One {suffix}",
        slug=f"store-one-{suffix}",
        status="active",
    )
    customer = Customer(
        business_id=None,
        user_id=buyer_user.id,
        first_name="Buyer",
        last_name="One",
        email=buyer_user.email,
        phone="+919876543210",
    )
    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add_all([store1, customer, cart])
    db.flush()

    so1_subtotal = sum(
        (Decimal(str(spec["unit_price"])) * int(spec["quantity"]) for spec in items_spec),
        Decimal("0.00"),
    )
    so1_total = so1_subtotal - discount_amount + shipping_fee
    so1_comm_base = max(Decimal("0.00"), so1_subtotal - discount_amount)
    so1_comm_amount = (so1_comm_base * commission_rate).quantize(Decimal("0.01"))

    extra_subtotal = Decimal("0.00")
    extra_discount = Decimal("0.00")
    extra_shipping = Decimal("0.00")
    extra_total = Decimal("0.00")
    if seed_extra_seller_order is not None:
        extra_subtotal = Decimal(str(seed_extra_seller_order.get("subtotal", "500.00")))
        extra_discount = Decimal(str(seed_extra_seller_order.get("discount_amount", "0.00")))
        extra_shipping = Decimal(str(seed_extra_seller_order.get("shipping_fee", "0.00")))
        extra_total = extra_subtotal - extra_discount + extra_shipping

    order_subtotal = so1_subtotal + extra_subtotal
    order_discount = discount_amount + extra_discount
    order_shipping = shipping_fee + extra_shipping
    order_total = so1_total + extra_total

    order = Order(
        order_number=f"ORD-{suffix}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id,
        customer_name="Buyer One",
        customer_email=buyer_user.email,
        customer_phone="+919876543210",
        shipping_address=addr,
        currency="INR",
        subtotal=order_subtotal,
        shipping_fee=order_shipping,
        discount_amount=order_discount,
        total_amount=order_total,
        status=order_status,
        payment_status="paid" if payment_status == "captured" else "unpaid",
        refund_status="none",
    )
    db.add(order)
    db.flush()

    seller_order_1 = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO1-{suffix}",
        business_id=business1.id,
        store_id=store1.id,
        currency="INR",
        subtotal=so1_subtotal,
        shipping_fee=shipping_fee,
        discount_amount=discount_amount,
        total_amount=so1_total,
        commission_rate=commission_rate,
        commission_amount=so1_comm_amount,
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=so1_total - so1_comm_amount,
        status=so_status,
        refund_status="none",
    )
    db.add(seller_order_1)
    db.flush()

    product1 = Product(
        business_id=business1.id,
        store_id=store1.id,
        name=f"Product 1 {suffix}",
        slug=f"prod-1-{suffix}",
        status="active",
    )
    db.add(product1)
    db.flush()

    shipment1 = None
    shipment_items1 = []
    if so_status != "cancelled":
        shipment1 = Shipment(
            business_id=business1.id,
            order_id=order.id,
            seller_order_id=seller_order_1.id,
            inventory_consumed=True,
            shipment_number=f"SHP1-{suffix}",
            status="delivered",
            shipping_address=addr,
        )
        db.add(shipment1)
        db.flush()

    order_items1 = []
    for idx, spec in enumerate(items_spec, start=1):
        unit_price = Decimal(str(spec["unit_price"]))
        qty = int(spec["quantity"])
        variant = ProductVariant(
            product_id=product1.id,
            name=f"Var {idx}",
            sku=f"SKU-{suffix}-{idx}",
            price=unit_price,
            attributes={},
            status="active",
        )
        db.add(variant)
        db.flush()

        oi = OrderItem(
            order_id=order.id,
            seller_order_id=seller_order_1.id,
            product_id=product1.id,
            variant_id=variant.id,
            product_name=product1.name,
            variant_name=variant.name,
            sku=variant.sku,
            quantity=qty,
            unit_price=unit_price,
            line_total=unit_price * qty,
        )
        db.add(oi)
        db.flush()
        order_items1.append(oi)

        if shipment1 is not None:
            si = ShipmentItem(
                shipment_id=shipment1.id,
                order_item_id=oi.id,
                quantity=qty,
            )
            db.add(si)
            db.flush()
            shipment_items1.append(si)

    extra_so_bundle = None
    if seed_extra_seller_order is not None:
        business2 = Business(
            name=f"Seller Two {suffix}",
            slug=f"seller-two-{suffix}",
            business_type="retail",
            country_code="IN",
            currency="INR",
            timezone="Asia/Kolkata",
            status="active",
            approval_status="approved",
        )
        db.add(business2)
        db.flush()
        store2 = Store(
            business_id=business2.id,
            name=f"Store Two {suffix}",
            slug=f"store-two-{suffix}",
            status="active",
        )
        db.add(store2)
        db.flush()

        so2_rate = Decimal(str(seed_extra_seller_order.get("commission_rate", "0.1000")))
        so2_comm_base = max(Decimal("0.00"), extra_subtotal - extra_discount)
        so2_comm_amount = (so2_comm_base * so2_rate).quantize(Decimal("0.01"))
        seller_order_2 = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO2-{suffix}",
            business_id=business2.id,
            store_id=store2.id,
            currency="INR",
            subtotal=extra_subtotal,
            shipping_fee=extra_shipping,
            discount_amount=extra_discount,
            total_amount=extra_total,
            commission_rate=so2_rate,
            commission_amount=so2_comm_amount,
            gateway_fee_amount=Decimal("0.00"),
            net_seller_amount=extra_total - so2_comm_amount,
            status=seed_extra_seller_order.get("status", "cancelled"),
            refund_status="none",
        )
        db.add(seller_order_2)
        db.flush()

        product2 = Product(
            business_id=business2.id,
            store_id=store2.id,
            name=f"Product 2 {suffix}",
            slug=f"prod-2-{suffix}",
            status="active",
        )
        db.add(product2)
        db.flush()
        var2 = ProductVariant(
            product_id=product2.id,
            name="Var 2",
            sku=f"SKU2-{suffix}",
            price=extra_subtotal,
            attributes={},
            status="active",
        )
        db.add(var2)
        db.flush()
        oi2 = OrderItem(
            order_id=order.id,
            seller_order_id=seller_order_2.id,
            product_id=product2.id,
            variant_id=var2.id,
            product_name=product2.name,
            variant_name=var2.name,
            sku=var2.sku,
            quantity=1,
            unit_price=extra_subtotal,
            line_total=extra_subtotal,
        )
        db.add(oi2)
        db.flush()
        extra_so_bundle = {
            "business": business2,
            "store": store2,
            "seller_order": seller_order_2,
            "order_item": oi2,
        }

    pay_amt = payment_amount if payment_amount is not None else order_total
    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-{suffix}",
        provider="razorpay",
        provider_order_id=f"order_rzp_{suffix}",
        provider_payment_id=f"pay_rzp_{suffix}",
        amount=pay_amt,
        currency="INR",
        status=payment_status,
    )
    db.add(payment)
    db.flush()

    if post_ledger and payment_status == "captured":
        for so in (
            [seller_order_1, extra_so_bundle["seller_order"]]
            if extra_so_bundle
            else [seller_order_1]
        ):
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
        db.flush()

    db.commit()
    return {
        "suffix": suffix,
        "admin_user": admin_user,
        "seller_user": seller_user,
        "buyer_user": buyer_user,
        "business": business1,
        "store": store1,
        "customer": customer,
        "order": order,
        "seller_order": seller_order_1,
        "order_items": order_items1,
        "shipment": shipment1,
        "shipment_items": shipment_items1,
        "payment": payment,
        "extra_seller_order": extra_so_bundle,
    }


def _create_return_for_items(
    db,
    *,
    scenario: dict,
    item_quantities: list[tuple[ShipmentItem, int, int, str]],
    status: str = "completed",
    suffix_tag: str = "",
) -> Return:
    ret = Return(
        business_id=scenario["business"].id,
        order_id=scenario["order"].id,
        seller_order_id=scenario["seller_order"].id,
        requested_by_user_id=scenario["buyer_user"].id,
        return_number=f"RET-{scenario['suffix']}-{suffix_tag or uuid.uuid4().hex[:6]}",
        status=status,
        reason="Customer return",
    )
    db.add(ret)
    db.flush()

    for si, qty, restock_qty, condition in item_quantities:
        db.add(
            ReturnItem(
                return_id=ret.id,
                shipment_item_id=si.id,
                quantity=qty,
                restock_quantity=restock_qty,
                item_condition=condition,
            )
        )
    db.commit()
    return ret


# ---------------------------------------------------------------------------
# Part A: Return Eligibility, Discount Proration & Damaged Override Validation
# ---------------------------------------------------------------------------


def test_return_eligibility_full_partial_multi_items_and_shipping_excluded(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[
            {"unit_price": "500.00", "quantity": 2},
            {"unit_price": "500.00", "quantity": 1},
        ],
        discount_amount=Decimal("0.00"),
        shipping_fee=Decimal("100.00"),
        commission_rate=Decimal("0.1000"),
    )
    si1, si2 = scenario["shipment_items"]
    admin = scenario["admin_user"]

    # Partial return 1: 1 x item1 + 1 x item2 => Rs. 1000.00 (shipping 100 excluded)
    ret1 = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si1, 1, 1, "good"), (si2, 1, 1, "good")],
        suffix_tag="R1",
    )

    elig1 = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret1.id
    )
    assert elig1["raw_merchandise_value"] == Decimal("1000.00")
    assert elig1["commissionable_base"] == Decimal("1500.00")
    assert elig1["return_specific_cap"] == Decimal("1000.00")
    assert elig1["seller_order_total_remaining"] == Decimal("1600.00")
    assert elig1["seller_order_merchandise_remaining"] == Decimal("1500.00")
    assert elig1["seller_order_refundable_balance"] == Decimal("1500.00")
    assert elig1["payment_refundable_balance"] == Decimal("1600.00")
    assert elig1["max_refundable_amount"] == Decimal("1000.00")
    assert elig1["has_active_or_processed_refund"] is False
    assert elig1["shipping_excluded"] is True

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed"),
    )

    refund1 = initiate_marketplace_return_refund(
        db_session, return_id=ret1.id, actor_user=admin
    )
    assert refund1.status == "processed"
    assert refund1.amount == Decimal("1000.00")
    assert refund1.commissionable_refund_amount == Decimal("1000.00")

    # Partial return 2: remaining 1 x item1 => Rs. 500.00
    ret2 = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si1, 1, 1, "good")],
        suffix_tag="R2",
    )
    elig2 = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret2.id
    )
    assert elig2["raw_merchandise_value"] == Decimal("500.00")
    assert elig2["return_specific_cap"] == Decimal("500.00")
    assert elig2["seller_order_total_remaining"] == Decimal("600.00")
    assert elig2["seller_order_merchandise_remaining"] == Decimal("500.00")
    assert elig2["max_refundable_amount"] == Decimal("500.00")

    refund2 = initiate_marketplace_return_refund(
        db_session, return_id=ret2.id, actor_user=admin
    )
    assert refund2.status == "processed"
    assert refund2.amount == Decimal("500.00")
    assert refund2.commissionable_refund_amount == Decimal("500.00")

    so = db_session.get(SellerOrder, scenario["seller_order"].id)
    order = db_session.get(Order, scenario["order"].id)
    payment = db_session.get(Payment, scenario["payment"].id)
    assert so.refund_status == "partially_refunded"  # shipping Rs. 100 unrefunded
    assert order.payment_status == "paid"
    assert order.refund_status == "partially_refunded"
    assert payment.status == "partially_refunded"

    reversals = (
        db_session.execute(
            select(func.coalesce(func.sum(SellerLedgerEntry.amount), Decimal("0.00"))).where(
                SellerLedgerEntry.seller_order_id == so.id,
                SellerLedgerEntry.entry_type == "commission_reversal",
            )
        )
        .scalar_one()
    )
    assert Decimal(str(reversals)) == Decimal("150.00")


def test_return_eligibility_proportional_discount_and_override_does_not_inflate_subsequent(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[
            {"unit_price": "333.33", "quantity": 1},
            {"unit_price": "333.33", "quantity": 1},
            {"unit_price": "333.34", "quantity": 1},
        ],
        discount_amount=Decimal("100.00"),  # merchandise = 900.00
        shipping_fee=Decimal("50.00"),  # total = 950.00
        commission_rate=Decimal("0.1000"),  # comm = 90.00
    )
    si1, si2, si3 = scenario["shipment_items"]
    admin = scenario["admin_user"]

    ret1 = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si1, 1, 0, "damaged")],
        suffix_tag="D1",
    )
    elig1 = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret1.id
    )
    # 333.33 * 900 / 1000 = 299.997 -> ROUND_HALF_UP => 300.00
    assert elig1["raw_merchandise_value"] == Decimal("333.33")
    assert elig1["return_specific_cap"] == Decimal("300.00")
    assert elig1["max_refundable_amount"] == Decimal("300.00")

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed"),
    )

    # Admin partially overrides ret1 to 200.00 (100.00 restocking/damage deduction)
    refund1 = initiate_marketplace_return_refund(
        db_session,
        return_id=ret1.id,
        actor_user=admin,
        override_amount=Decimal("200.00"),
        override_reason="Partial damage deduction",
    )
    assert refund1.amount == Decimal("200.00")
    assert refund1.commissionable_refund_amount == Decimal("200.00")
    assert "Partial damage deduction" in (refund1.reason or "")

    # Return 2 (333.33) must still have return_specific_cap = 300.00, NOT inflated to 400.00!
    ret2 = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si2, 1, 1, "good")],
        suffix_tag="D2",
    )
    elig2 = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret2.id
    )
    assert elig2["return_specific_cap"] == Decimal("300.00")
    assert elig2["seller_order_merchandise_remaining"] == Decimal("700.00")
    assert elig2["max_refundable_amount"] == Decimal("300.00")

    initiate_marketplace_return_refund(
        db_session, return_id=ret2.id, actor_user=admin
    )

    # Final Return 3 (333.34) uses final-return remainder on theoretical prior returns:
    # 900.00 - 300.00 - 300.00 = 300.00 (zero drift, zero windfall from ret1 deduction)
    ret3 = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si3, 1, 1, "good")],
        suffix_tag="D3",
    )
    elig3 = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret3.id
    )
    assert elig3["return_specific_cap"] == Decimal("300.00")
    assert elig3["max_refundable_amount"] == Decimal("300.00")


def test_damaged_return_defaults_full_and_override_security_validation(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "400.00", "quantity": 1}],
    )
    si = scenario["shipment_items"][0]
    admin = scenario["admin_user"]
    seller = scenario["seller_user"]
    buyer = scenario["buyer_user"]

    # Damaged item with restock_quantity=0 still defaults to full 400.00
    ret_damaged = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si, 1, 0, "damaged")],
        status="completed",
        suffix_tag="DMG",
    )
    elig = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret_damaged.id
    )
    assert elig["max_refundable_amount"] == Decimal("400.00")

    # Non-admin rejections
    for unauthorized in (seller, buyer):
        with pytest.raises(PermissionError):
            initiate_marketplace_return_refund(
                db_session, return_id=ret_damaged.id, actor_user=unauthorized
            )

    # Validation failures on override
    with pytest.raises(ValueError, match="override_reason"):
        initiate_marketplace_return_refund(
            db_session,
            return_id=ret_damaged.id,
            actor_user=admin,
            override_amount=Decimal("200.00"),
            override_reason="   ",
        )

    with pytest.raises(TypeError, match="Decimal"):
        initiate_marketplace_return_refund(
            db_session,
            return_id=ret_damaged.id,
            actor_user=admin,
            override_amount=200.0,  # float forbidden
            override_reason="Float attempt",
        )

    with pytest.raises(ValueError, match="positive"):
        initiate_marketplace_return_refund(
            db_session,
            return_id=ret_damaged.id,
            actor_user=admin,
            override_amount=Decimal("0.00"),
            override_reason="Zero amount",
        )

    with pytest.raises(ValueError, match="cannot exceed"):
        initiate_marketplace_return_refund(
            db_session,
            return_id=ret_damaged.id,
            actor_user=admin,
            override_amount=Decimal("400.01"),
            override_reason="Above cap",
        )

    # Non-completed return rejected
    ret_inspected = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si, 1, 0, "damaged")],
        status="inspected",
        suffix_tag="INSP",
    )
    with pytest.raises(ValueError, match="completed"):
        initiate_marketplace_return_refund(
            db_session, return_id=ret_inspected.id, actor_user=admin
        )

    # Currency mismatch on Return vs SellerOrder rejected
    so = scenario["seller_order"]
    so.currency = "USD"
    db_session.commit()
    with pytest.raises(ValueError, match="Currency mismatch"):
        calculate_marketplace_return_refund_eligibility(
            db_session, return_id=ret_damaged.id
        )
    so.currency = "INR"
    db_session.commit()

    # Valid admin override on damaged return succeeds with full audit reason
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_dmg_override"),
    )
    refund = initiate_marketplace_return_refund(
        db_session,
        return_id=ret_damaged.id,
        actor_user=admin,
        override_amount=Decimal("250.00"),
        override_reason="Customer misuse deduction",
    )
    assert refund.status == "processed"
    assert refund.amount == Decimal("250.00")
    assert refund.commissionable_refund_amount == Decimal("250.00")
    assert "Customer misuse deduction" in (refund.reason or "")


# ---------------------------------------------------------------------------
# Part B: Cancellation Refunds (No Goodwill Refunds) & Carry-Forward Negative Balance
# ---------------------------------------------------------------------------


def test_cancellation_refund_shipping_inclusion_goodwill_rejection_and_negative_balance(
    db_session, monkeypatch
):
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed"),
    )

    # Delivered SellerOrder (goodwill refund) MUST be rejected
    delivered_sc = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "500.00", "quantity": 1}],
        so_status="delivered",
    )
    with pytest.raises(ValueError, match="cancelled"):
        initiate_marketplace_seller_order_refund(
            db_session,
            seller_order_id=delivered_sc["seller_order"].id,
            actor_user=delivered_sc["admin_user"],
        )

    # Cancelled SellerOrder with shipping + discount + prior settlement payout (negative carry-forward)
    cancelled_sc = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "1000.00", "quantity": 1}],
        discount_amount=Decimal("100.00"),  # comm base = 900.00
        shipping_fee=Decimal("100.00"),  # total = 1000.00
        commission_rate=Decimal("0.1000"),  # comm = 90.00
        so_status="cancelled",
        order_status="cancelled",
    )
    so = cancelled_sc["seller_order"]
    admin = cancelled_sc["admin_user"]

    # Simulate seller was already paid out their net 910.00 before refund!
    db_session.add(
        SellerLedgerEntry(
            business_id=so.business_id,
            seller_order_id=so.id,
            entry_type="settlement_payout",
            amount=Decimal("-910.00"),
            currency="INR",
            source_type="settlement_batch",
            source_id=uuid.uuid4(),
            description="Pre-refund settlement payout",
        )
    )
    db_session.commit()

    # Non-admin blocked, float rejected
    with pytest.raises(PermissionError):
        initiate_marketplace_seller_order_refund(
            db_session, seller_order_id=so.id, actor_user=cancelled_sc["seller_user"]
        )
    with pytest.raises(TypeError, match="Decimal"):
        initiate_marketplace_seller_order_refund(
            db_session, seller_order_id=so.id, actor_user=admin, amount=100.0
        )

    # Step 1: Partial cancellation refund of 500.00 (merchandise portion)
    r1 = initiate_marketplace_seller_order_refund(
        db_session,
        seller_order_id=so.id,
        actor_user=admin,
        amount=Decimal("500.00"),
        include_shipping=False,
        reason="Partial cancellation batch 1",
    )
    assert r1.amount == Decimal("500.00")
    assert r1.commissionable_refund_amount == Decimal("500.00")

    # Step 2: Default remaining with include_shipping=True -> remaining 500.00 (400 comm base + 100 shipping)
    # commissionable_refund_amount MUST exclude the 100 shipping => 400.00!
    r2 = initiate_marketplace_seller_order_refund(
        db_session,
        seller_order_id=so.id,
        actor_user=admin,
        amount=None,
        include_shipping=True,
        reason="Remaining cancellation with shipping",
    )
    assert r2.amount == Decimal("500.00")
    assert r2.commissionable_refund_amount == Decimal("400.00")
    assert r2.refund_type == "cancellation"

    db_session.refresh(so)
    assert so.refund_status == "refunded"
    payment = db_session.get(Payment, cancelled_sc["payment"].id)
    assert payment.status == "refunded"

    # Excess third refund fails
    with pytest.raises(ValueError, match="no remaining refundable balance"):
        initiate_marketplace_seller_order_refund(
            db_session, seller_order_id=so.id, actor_user=admin
        )

    # Verify total commission reversed == 90.00 (never reversed on shipping 100.00)
    # AND seller balance is negative (-910.00 carry-forward)!
    reversals = (
        db_session.execute(
            select(func.coalesce(func.sum(SellerLedgerEntry.amount), Decimal("0.00"))).where(
                SellerLedgerEntry.seller_order_id == so.id,
                SellerLedgerEntry.entry_type == "commission_reversal",
            )
        )
        .scalar_one()
    )
    net_balance = (
        db_session.execute(
            select(func.coalesce(func.sum(SellerLedgerEntry.amount), Decimal("0.00"))).where(
                SellerLedgerEntry.business_id == so.business_id,
            )
        )
        .scalar_one()
    )
    assert Decimal(str(reversals)) == Decimal("90.00")
    # Gross 900 + Ship 100 - Comm 90 - Payout 910 - Refund 1000 + Rev 90 = -910.00
    assert Decimal(str(net_balance)) == Decimal("-910.00")


# ---------------------------------------------------------------------------
# Part C: Caps, Active Reservations, Timeouts & Definitive Failure Retries
# ---------------------------------------------------------------------------


def test_caps_active_reservations_timeout_preserves_processing_and_failed_allows_retry(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "600.00", "quantity": 1}],
        seed_extra_seller_order={"subtotal": "600.00", "status": "cancelled"},
    )
    si1 = scenario["shipment_items"][0]
    admin = scenario["admin_user"]
    payment = scenario["payment"]
    so2 = scenario["extra_seller_order"]["seller_order"]

    # Seed unattributed prior refunds on Payment (400 pending + 500 processing = 900 reserved)
    # against a 1200.00 captured Payment, leaving 300.00 Payment cap while SO1 still has 600.00.
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=scenario["order"].id,
            seller_order_id=None,
            refund_number=f"RFD-PEND-{scenario['suffix']}",
            provider="razorpay",
            amount=Decimal("400.00"),
            currency="INR",
            status="pending",
            refund_type="standard",
            commissionable_refund_amount=None,
            provider_payment_id=payment.provider_payment_id,
            is_orphaned_capture_refund=False,
        )
    )
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=scenario["order"].id,
            seller_order_id=None,
            refund_number=f"RFD-PROC-{scenario['suffix']}",
            provider="razorpay",
            amount=Decimal("500.00"),
            currency="INR",
            status="processing",
            refund_type="standard",
            commissionable_refund_amount=None,
            provider_payment_id=payment.provider_payment_id,
            is_orphaned_capture_refund=False,
        )
    )
    # Failed refund must NOT reduce remaining balance
    db_session.add(
        Refund(
            payment_id=payment.id,
            order_id=scenario["order"].id,
            seller_order_id=so2.id,
            refund_number=f"RFD-FAIL-{scenario['suffix']}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            status="failed",
            refund_type="cancellation",
            commissionable_refund_amount=Decimal("100.00"),
            provider_payment_id=payment.provider_payment_id,
            is_orphaned_capture_refund=False,
        )
    )
    db_session.commit()

    ret = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si1, 1, 1, "good")],
        suffix_tag="CAP",
    )

    elig = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret.id
    )
    assert elig["return_specific_cap"] == Decimal("600.00")
    assert elig["seller_order_refundable_balance"] == Decimal("600.00")
    assert elig["payment_refundable_balance"] == Decimal("300.00")  # 1200 - 400 - 500
    assert elig["max_refundable_amount"] == Decimal("300.00")

    # Case 1: Definitive Razorpay BadRequestError -> Refund transitions to failed & releases balance
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            razorpay.errors.BadRequestError("Invalid bank refund request")
        ),
    )
    failed_refund = initiate_marketplace_return_refund(
        db_session,
        return_id=ret.id,
        actor_user=admin,
        override_amount=Decimal("300.00"),
        override_reason="Payment cap constraint",
    )
    assert failed_refund.status == "failed"
    assert failed_refund.provider_refund_id is None
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == failed_refund.id
            )
        ).scalar_one()
        == 0
    )
    # Balance was released because the first attempt definitively failed
    assert (
        calculate_marketplace_return_refund_eligibility(
            db_session, return_id=ret.id
        )["max_refundable_amount"]
        == Decimal("300.00")
    )

    # Case 2: Retry creates NEW Refund with NEW refund_number; simulate ambiguous TimeoutError
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("Gateway timed out")),
    )
    timed_out_refund = initiate_marketplace_return_refund(
        db_session,
        return_id=ret.id,
        actor_user=admin,
        override_amount=Decimal("300.00"),
        override_reason="Retry after definitive failure",
    )
    assert timed_out_refund.id != failed_refund.id
    assert timed_out_refund.refund_number != failed_refund.refund_number
    assert timed_out_refund.status == "processing"
    assert timed_out_refund.provider_refund_id is None

    # Reserved balance MUST stay locked while processing!
    post_timeout_elig = calculate_marketplace_return_refund_eligibility(
        db_session, return_id=ret.id
    )
    assert post_timeout_elig["has_active_or_processed_refund"] is True
    assert post_timeout_elig["payment_refundable_balance"] == Decimal("0.00")
    assert post_timeout_elig["max_refundable_amount"] == Decimal("0.00")

    # Duplicate submit_marketplace_refund against stuck processing refund MUST be rejected
    with pytest.raises(ValueError, match="Only pending refunds can be submitted"):
        submit_marketplace_refund(
            db_session, refund_id=timed_out_refund.id, actor_user=admin
        )

    # Duplicate attempt against same Return MUST fail while processing
    with pytest.raises(ValueError, match="already initiated or processed"):
        initiate_marketplace_return_refund(
            db_session, return_id=ret.id, actor_user=admin
        )


# ---------------------------------------------------------------------------
# Part D: Submit, Sync & Missing-provider_refund_id Reconciliation Recovery
# ---------------------------------------------------------------------------


def test_submit_and_sync_marketplace_refund_lifecycle_and_guards(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "500.00", "quantity": 1}],
        commission_rate=Decimal("0.1000"),
    )
    admin = scenario["admin_user"]
    seller = scenario["seller_user"]
    payment = scenario["payment"]
    so = scenario["seller_order"]

    pending_refund = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=so.id,
        refund_number=f"RFD-SUB-{scenario['suffix']}",
        provider="razorpay",
        amount=Decimal("200.00"),
        currency="INR",
        status="pending",
        refund_type="cancellation",
        commissionable_refund_amount=Decimal("200.00"),
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=False,
    )
    db_session.add(pending_refund)
    db_session.commit()

    # Non-admin denied
    with pytest.raises(PermissionError):
        submit_marketplace_refund(
            db_session, refund_id=pending_refund.id, actor_user=seller
        )

    # Submit returns "pending" from gateway -> refund becomes processing with provider_refund_id
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="pending", id_prefix="rfnd_sub"),
    )
    submitted = submit_marketplace_refund(
        db_session, refund_id=pending_refund.id, actor_user=admin
    )
    assert submitted.status == "processing"
    assert submitted.provider_refund_id == f"rfnd_sub_{pending_refund.refund_number}"

    # Second submit rejected (double refund protection)
    with pytest.raises(ValueError, match="Only pending refunds can be submitted"):
        submit_marketplace_refund(
            db_session, refund_id=submitted.id, actor_user=admin
        )

    # Sync returning "pending" keeps refund in "processing" (never downgrades to "pending")
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda refund_id: {
            "id": f"rfnd_sub_{pending_refund.refund_number}",
            "payment_id": payment.provider_payment_id,
            "amount": 20000,
            "currency": "INR",
            "status": "pending",
        },
    )
    synced_pending = sync_marketplace_refund(
        db_session, refund_id=submitted.id, actor_user=admin
    )
    assert synced_pending.status == "processing"

    # Sync fetches "processed" -> converges atomically
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda refund_id: {
            "id": f"rfnd_sub_{pending_refund.refund_number}",
            "payment_id": payment.provider_payment_id,
            "amount": 20000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        },
    )
    synced = sync_marketplace_refund(
        db_session, refund_id=submitted.id, actor_user=admin
    )
    assert synced.status == "processed"

    # Second sync is idempotent and does not duplicate ledger rows
    synced_again = sync_marketplace_refund(
        db_session, refund_id=submitted.id, actor_user=admin
    )
    assert synced_again.status == "processed"
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == submitted.id
            )
        ).scalar_one()
        == 2
    )

    # Orphaned-capture refund blocked in marketplace sync/submit
    orphan = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=None,
        return_id=None,
        refund_number=f"RFD-ORPH-{scenario['suffix']}",
        provider="razorpay",
        amount=Decimal("50.00"),
        currency="INR",
        status="pending",
        refund_type="orphaned_capture",
        commissionable_refund_amount=None,
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=True,
    )
    db_session.add(orphan)
    db_session.commit()
    with pytest.raises(ValueError, match="Only marketplace refunds are supported"):
        submit_marketplace_refund(db_session, refund_id=orphan.id, actor_user=admin)
    with pytest.raises(ValueError, match="Only marketplace refunds are supported"):
        sync_marketplace_refund(db_session, refund_id=orphan.id, actor_user=admin)


def test_missing_provider_refund_id_reconciliation_and_stale_candidates(
    db_session, monkeypatch
):
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "500.00", "quantity": 1}],
        commission_rate=Decimal("0.1000"),
    )
    old_ts = datetime.now(timezone.utc) - timedelta(hours=2)
    payment = scenario["payment"]
    so = scenario["seller_order"]

    # 1. Marketplace non-orphaned processing refund missing provider_refund_id
    mp_missing = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=so.id,
        refund_number=f"RFD-REC-{scenario['suffix']}",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("250.00"),
        currency="INR",
        status="processing",
        refund_type="cancellation",
        commissionable_refund_amount=Decimal("250.00"),
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=False,
        updated_at=old_ts,
    )
    # 2. Orphaned-capture refund missing provider_refund_id (participates in Option B stale runner)
    orphan_missing = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=None,
        return_id=None,
        refund_number=f"RFD-ORPH-REC-{scenario['suffix']}",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("50.00"),
        currency="INR",
        status="processing",
        refund_type="orphaned_capture",
        commissionable_refund_amount=None,
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=True,
        updated_at=old_ts,
    )
    db_session.add_all([mp_missing, orphan_missing])

    # 3. Legacy single-business order refund with provider_refund_id=None
    leg_cart = Cart(
        business_id=scenario["business"].id,
        store_id=scenario["store"].id,
        customer_id=scenario["customer"].id,
        session_id=uuid.uuid4(),
        status="converted",
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db_session.add(leg_cart)
    db_session.flush()

    leg_order = Order(
        order_number=f"ORD-LEG-{scenario['suffix']}",
        business_id=scenario["business"].id,
        store_id=scenario["store"].id,
        cart_id=leg_cart.id,
        customer_id=scenario["customer"].id,
        customer_name="Legacy Buyer",
        customer_email=scenario["buyer_user"].email,
        customer_phone="+919876543210",
        shipping_address=_seed_shipping_address(),
        currency="INR",
        subtotal=Decimal("200.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("200.00"),
        status="paid",
        payment_status="paid",
        refund_status="none",
    )
    db_session.add(leg_order)
    db_session.flush()
    leg_pay = Payment(
        order_id=leg_order.id,
        business_id=scenario["business"].id,
        store_id=scenario["store"].id,
        payment_number=f"PAY-LEG-{scenario['suffix']}",
        provider="razorpay",
        provider_order_id=f"order_leg_{scenario['suffix']}",
        provider_payment_id=f"pay_leg_{scenario['suffix']}",
        amount=Decimal("200.00"),
        currency="INR",
        status="captured",
    )
    db_session.add(leg_pay)
    db_session.flush()
    leg_missing = Refund(
        payment_id=leg_pay.id,
        order_id=leg_order.id,
        refund_number=f"RFD-LEG-{scenario['suffix']}",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("100.00"),
        currency="INR",
        status="processing",
        refund_type="standard",
        updated_at=old_ts,
    )
    db_session.add(leg_missing)
    db_session.commit()

    # Candidate query selects marketplace and orphaned missing-ID refunds (never legacy)!
    candidates = reconciliation_runner.get_stale_refund_candidates(
        db_session, stale_minutes=30, batch_size=50
    )
    candidate_ids = {row[0] for row in candidates}
    assert mp_missing.id in candidate_ids
    assert orphan_missing.id in candidate_ids
    assert leg_missing.id not in candidate_ids

    # Legacy reconcile_refund still raises exact legacy error
    with pytest.raises(ValueError, match="Razorpay refund ID missing"):
        reconcile_refund(db_session, leg_missing.id)

    # Subcase A: No receipt match even if amount matches -> unchanged, stays processing
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_other_receipt",
                "payment_id": pay_id,
                "receipt": "DIFFERENT-RECEIPT",
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
            }
        ],
    )
    res_none = reconcile_refund(db_session, mp_missing.id)
    assert res_none["result"] == "unchanged"
    db_session.refresh(mp_missing)
    assert mp_missing.status == "processing"
    assert mp_missing.provider_refund_id is None

    # Subcase B: Multiple matching receipts -> mismatch + reconciliation_required
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_dup_1",
                "payment_id": pay_id,
                "receipt": mp_missing.refund_number,
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
            },
            {
                "id": "rfnd_dup_2",
                "payment_id": pay_id,
                "receipt": mp_missing.refund_number,
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
            },
        ],
    )
    res_multi = reconcile_refund(db_session, mp_missing.id)
    assert res_multi["result"] == "mismatch"
    assert res_multi.get("reconciliation_required") is True
    db_session.refresh(mp_missing)
    assert mp_missing.status == "processing"

    # Subcase C: Single receipt match with mismatched amount -> raises ValueError and does not finalize
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_bad_amt",
                "payment_id": pay_id,
                "receipt": mp_missing.refund_number,
                "amount": 10000,  # 100.00 != 250.00
                "currency": "INR",
                "status": "processed",
            }
        ],
    )
    with pytest.raises(ValueError, match="Refund amount mismatch"):
        reconcile_refund(db_session, mp_missing.id)
    db_session.rollback()
    db_session.refresh(mp_missing)
    assert mp_missing.status == "processing"
    assert mp_missing.provider_refund_id is None

    # Subcase D: Single valid match "processed" via run_reconciliation -> persists ID + ledger
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_recov_ok_1",
                "payment_id": pay_id,
                "receipt": mp_missing.refund_number,
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
                "speed_processed": "normal",
            }
        ],
    )
    monkeypatch.setattr(
        "app.services.reconciliation_runner.get_stale_payment_candidates",
        lambda *args, **kwargs: [],
    )
    summary = reconciliation_runner.run_reconciliation(
        db_session, refund_stale_minutes=30, refund_batch_size=50
    )
    assert summary["refunds"]["reconciled"] >= 1
    assert summary["refunds"]["failed"] == 0

    db_session.refresh(mp_missing)
    assert mp_missing.provider_refund_id == "rfnd_recov_ok_1"
    assert mp_missing.status == "processed"
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == mp_missing.id
            )
        ).scalar_one()
        == 2
    )

    # Subcase E: Single valid match "failed" recovers ID + releases balance
    mp_failed = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=so.id,
        refund_number=f"RFD-REC-FAIL-{scenario['suffix']}",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("100.00"),
        currency="INR",
        status="processing",
        refund_type="cancellation",
        commissionable_refund_amount=Decimal("100.00"),
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=False,
        updated_at=old_ts,
    )
    db_session.add(mp_failed)
    db_session.commit()

    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_recov_fail_1",
                "payment_id": pay_id,
                "receipt": mp_failed.refund_number,
                "amount": 10000,
                "currency": "INR",
                "status": "failed",
            }
        ],
    )
    res_fail = reconcile_refund(db_session, mp_failed.id)
    assert res_fail["result"] == "reconciled"
    db_session.refresh(mp_failed)
    assert mp_failed.provider_refund_id == "rfnd_recov_fail_1"
    assert mp_failed.status == "failed"


# ---------------------------------------------------------------------------
# Part E: Real PostgreSQL Concurrency & Lock-Order Verification
# ---------------------------------------------------------------------------


def test_pg_concurrent_same_return_refund_initiation(pg_isolated_session_factory, monkeypatch):
    _, SessionFactory = pg_isolated_session_factory
    with SessionFactory() as db:
        scenario = _create_seeded_marketplace_scenario(
            db,
            items_spec=[{"unit_price": "500.00", "quantity": 1}],
            commission_rate=Decimal("0.1000"),
        )
        ret = _create_return_for_items(
            db,
            scenario=scenario,
            item_quantities=[(scenario["shipment_items"][0], 1, 1, "good")],
            suffix_tag="PG1",
        )
        admin_id = scenario["admin_user"].id
        ret_id = ret.id
        so_id = scenario["seller_order"].id

    gw_calls = {"count": 0}
    gw_lock = threading.Lock()

    def _on_pg1_call(*_args):
        with gw_lock:
            gw_calls["count"] += 1

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(
            status="processed", id_prefix="rfnd_pg_ret", on_call=_on_pg1_call
        ),
    )

    barrier = threading.Barrier(2)

    def worker():
        with SessionFactory() as s:
            admin = s.get(User, admin_id)
            barrier.wait(timeout=10)
            return initiate_marketplace_return_refund(
                s, return_id=ret_id, actor_user=admin
            ).id

    outcomes = []
    errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(worker), pool.submit(worker)]
        for fut in futs:
            try:
                outcomes.append(fut.result())
            except Exception as exc:
                errors.append(exc)

    assert len(outcomes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)
    assert gw_calls["count"] == 1

    with SessionFactory() as verify_db:
        refunds = (
            verify_db.execute(select(Refund).where(Refund.return_id == ret_id))
            .scalars()
            .all()
        )
        assert len(refunds) == 1
        assert refunds[0].status == "processed"
        entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so_id,
                    SellerLedgerEntry.refund_id == refunds[0].id,
                )
            )
            .scalars()
            .all()
        )
        assert len(entries) == 2


def test_pg_concurrent_sibling_seller_orders_competing_for_payment_cap(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionFactory = pg_isolated_session_factory
    with SessionFactory() as db:
        scenario = _create_seeded_marketplace_scenario(
            db,
            items_spec=[{"unit_price": "600.00", "quantity": 1}],
            so_status="cancelled",
            order_status="cancelled",
            payment_amount=Decimal("1200.00"),
            seed_extra_seller_order={"subtotal": "600.00", "status": "cancelled"},
        )
        # Pre-seed an unattributed 400.00 processed refund so only 800.00 remains on Payment
        # while both SO1 (600) and SO2 (600) have >= 500 refundable on their own SellerOrders.
        db.add(
            Refund(
                payment_id=scenario["payment"].id,
                order_id=scenario["order"].id,
                seller_order_id=None,
                refund_number=f"RFD-PG-PRE-{scenario['suffix']}",
                provider="razorpay",
                provider_refund_id=f"rfnd_pre_{scenario['suffix']}",
                amount=Decimal("400.00"),
                currency="INR",
                status="processed",
                refund_type="standard",
                commissionable_refund_amount=None,
                provider_payment_id=scenario["payment"].provider_payment_id,
                is_orphaned_capture_refund=False,
            )
        )
        db.commit()
        admin_id = scenario["admin_user"].id
        so1_id = scenario["seller_order"].id
        so2_id = scenario["extra_seller_order"]["seller_order"].id
        payment_id = scenario["payment"].id

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_pg_sib"),
    )

    barrier = threading.Barrier(2)

    def worker(target_so_id):
        with SessionFactory() as s:
            admin = s.get(User, admin_id)
            barrier.wait(timeout=10)
            return initiate_marketplace_seller_order_refund(
                s,
                seller_order_id=target_so_id,
                actor_user=admin,
                amount=Decimal("500.00"),
                reason="Sibling cap race",
            ).id

    outcomes = []
    errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(worker, so1_id), pool.submit(worker, so2_id)]
        for fut in futs:
            try:
                outcomes.append(fut.result())
            except Exception as exc:
                errors.append(exc)

    assert len(outcomes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)

    with SessionFactory() as verify_db:
        total_refunded = (
            verify_db.execute(
                select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                    Refund.payment_id == payment_id,
                    Refund.status == "processed",
                )
            )
            .scalar_one()
        )
        # 400.00 pre-existing + exactly one winning 500.00 sibling refund = 900.00 <= 1200.00
        assert Decimal(str(total_refunded)) == Decimal("900.00")


def test_pg_concurrent_partial_cancellation_refunds_same_seller_order(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionFactory = pg_isolated_session_factory
    with SessionFactory() as db:
        scenario = _create_seeded_marketplace_scenario(
            db,
            items_spec=[{"unit_price": "900.00", "quantity": 1}],
            shipping_fee=Decimal("100.00"),
            so_status="cancelled",
            order_status="cancelled",
        )
        admin_id = scenario["admin_user"].id
        so_id = scenario["seller_order"].id
        order_id = scenario["order"].id

    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="processed", id_prefix="rfnd_pg_can"),
    )

    barrier = threading.Barrier(2)

    def worker(include_shipping: bool):
        with SessionFactory() as s:
            admin = s.get(User, admin_id)
            barrier.wait(timeout=10)
            return initiate_marketplace_seller_order_refund(
                s,
                seller_order_id=so_id,
                actor_user=admin,
                amount=Decimal("600.00"),
                include_shipping=include_shipping,
                reason="Concurrent partial cancellation",
            ).id

    outcomes = []
    errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(worker, False), pool.submit(worker, True)]
        for fut in futs:
            try:
                outcomes.append(fut.result())
            except Exception as exc:
                errors.append(exc)

    assert len(outcomes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)

    with SessionFactory() as verify_db:
        order = verify_db.get(Order, order_id)
        so = verify_db.get(SellerOrder, so_id)
        assert order.payment_status == "paid"
        assert so.refund_status == "partially_refunded"
        debits = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so_id,
                    SellerLedgerEntry.entry_type == "refund_debit",
                )
            )
            .scalars()
            .all()
        )
        assert len(debits) == 1
        assert debits[0].amount == Decimal("-600.00")


def test_pg_concurrent_missing_id_reconcile_releases_locks_during_io_and_converges_with_webhook(
    pg_isolated_session_factory, monkeypatch
):
    _, SessionFactory = pg_isolated_session_factory
    with SessionFactory() as db:
        scenario = _create_seeded_marketplace_scenario(
            db,
            items_spec=[{"unit_price": "500.00", "quantity": 1}],
            commission_rate=Decimal("0.1000"),
        )
        payment = scenario["payment"]
        so = scenario["seller_order"]
        refund = Refund(
            payment_id=payment.id,
            order_id=scenario["order"].id,
            seller_order_id=so.id,
            refund_number=f"RFD-PG-RACE-{scenario['suffix']}",
            provider="razorpay",
            provider_refund_id=None,
            amount=Decimal("250.00"),
            currency="INR",
            status="processing",
            refund_type="cancellation",
            commissionable_refund_amount=Decimal("250.00"),
            provider_payment_id=payment.provider_payment_id,
            is_orphaned_capture_refund=False,
        )
        db.add(refund)
        db.commit()
        refund_id = refund.id
        refund_number = refund.refund_number
        provider_payment_id = payment.provider_payment_id
        so_id = so.id

    entered_gateway = threading.Event()
    webhook_done = threading.Event()
    held_row_locks_during_io = []

    def fake_fetch_payment_refunds(pay_id):
        # Verify zero table/row exclusive locks are held while executing external HTTP!
        with SessionFactory() as inspect_db:
            locks = inspect_db.execute(
                text(
                    "SELECT relname, mode FROM pg_locks l "
                    "JOIN pg_class c ON l.relation = c.oid "
                    "WHERE relname IN ('orders', 'seller_orders', 'returns', 'payments', 'refunds') "
                    "AND mode ILIKE '%Exclusive%'"
                )
            ).fetchall()
            held_row_locks_during_io.extend(locks)
        entered_gateway.set()
        assert webhook_done.wait(timeout=10)
        return [
            {
                "id": f"rfnd_pg_race_{refund_number}",
                "payment_id": pay_id,
                "receipt": refund_number,
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
                "speed_processed": "normal",
            }
        ]

    _patch_gateway(
        monkeypatch, "fetch_razorpay_payment_refunds", fake_fetch_payment_refunds
    )

    def run_reconcile():
        with SessionFactory() as s:
            return reconcile_refund(s, refund_id)

    def run_webhook():
        assert entered_gateway.wait(timeout=10)
        try:
            with SessionFactory() as s:
                # Persist provider_refund_id (as concurrent submit recovery would) then deliver webhook
                r = s.get(Refund, refund_id)
                r.provider_refund_id = f"rfnd_pg_race_{refund_number}"
                s.commit()

                wh_result = process_razorpay_webhook_event(
                    db=s,
                    event_id=f"evt_pg_race_{refund_number}",
                    payload={
                        "event": "refund.processed",
                        "payload": {
                            "refund": {
                                "entity": {
                                    "id": f"rfnd_pg_race_{refund_number}",
                                    "payment_id": provider_payment_id,
                                    "amount": 25000,
                                    "currency": "INR",
                                    "status": "processed",
                                    "speed_processed": "normal",
                                }
                            }
                        },
                    },
                )
                s.commit()
                return wh_result
        finally:
            webhook_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        rec_fut = pool.submit(run_reconcile)
        wh_fut = pool.submit(run_webhook)
        wh_res = wh_fut.result()
        rec_res = rec_fut.result()

    assert held_row_locks_during_io == []
    assert wh_res["status"] == "processed"
    assert rec_res["result"] in {"unchanged", "updated", "recovered"}

    with SessionFactory() as verify_db:
        ref = verify_db.get(Refund, refund_id)
        assert ref.status == "processed"
        assert ref.provider_refund_id == f"rfnd_pg_race_{refund_number}"
        entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so_id,
                    SellerLedgerEntry.refund_id == refund_id,
                )
            )
            .scalars()
            .all()
        )
        assert len(entries) == 2
        types_to_amounts = {e.entry_type: e.amount for e in entries}
        assert types_to_amounts == {
            "refund_debit": Decimal("-250.00"),
            "commission_reversal": Decimal("25.00"),
        }


def test_admin_sync_recovers_missing_provider_refund_id_safely_without_resubmitting(
    db_session, monkeypatch
):
    """
    Simulate an API process crash / network timeout after TX1 committed Refund(status='processing')
    and verify:
      - create_razorpay_refund is NEVER blindly re-invoked (submit_marketplace_refund rejects).
      - sync_marketplace_refund handles missing match safely (stays 'processing'), recovers
        provider_refund_id when matched by receipt ('pending' -> 'processing', 'processed' -> finalized),
        and never guesses by amount alone.
      - Direct initiate_marketplace_return_refund with synchronous gateway 'pending' keeps 'processing'.
    """
    scenario = _create_seeded_marketplace_scenario(
        db_session,
        items_spec=[{"unit_price": "500.00", "quantity": 2}],
        commission_rate=Decimal("0.1000"),
    )
    si = scenario["shipment_items"][0]
    admin = scenario["admin_user"]
    payment = scenario["payment"]
    so = scenario["seller_order"]

    # Scenario A: Processing refund with provider_refund_id=None (crash/timeout aftermath)
    stuck_refund = Refund(
        payment_id=payment.id,
        order_id=scenario["order"].id,
        seller_order_id=so.id,
        refund_number=f"RFD-STUCK-{scenario['suffix']}",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("250.00"),
        currency="INR",
        status="processing",
        refund_type="cancellation",
        commissionable_refund_amount=Decimal("250.00"),
        provider_payment_id=payment.provider_payment_id,
        is_orphaned_capture_refund=False,
    )
    db_session.add(stuck_refund)
    db_session.commit()

    def _forbid_resubmit(*args, **kwargs):
        raise AssertionError("create_razorpay_refund must NEVER be called for processing refund")

    _patch_gateway(monkeypatch, "create_razorpay_refund", _forbid_resubmit)

    with pytest.raises(ValueError, match="Only pending refunds can be submitted"):
        submit_marketplace_refund(
            db_session, refund_id=stuck_refund.id, actor_user=admin
        )

    # Sync when gateway shows no matching receipt yet (even if another refund has same amount): stays processing
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": "rfnd_wrong_receipt",
                "payment_id": pay_id,
                "receipt": "RFD-SOME-OTHER",
                "amount": 25000,
                "currency": "INR",
                "status": "processed",
            }
        ],
    )
    still_processing = sync_marketplace_refund(
        db_session, refund_id=stuck_refund.id, actor_user=admin
    )
    assert still_processing.status == "processing"
    assert still_processing.provider_refund_id is None

    # Sync recovers provider_refund_id when matched by receipt with 'pending' status -> stays processing
    recovered_id = f"rfnd_recovered_{scenario['suffix']}"
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_payment_refunds",
        lambda pay_id: [
            {
                "id": recovered_id,
                "payment_id": pay_id,
                "receipt": stuck_refund.refund_number,
                "amount": 25000,
                "currency": "INR",
                "status": "pending",
                "speed_processed": "normal",
            }
        ],
    )
    synced_pending = sync_marketplace_refund(
        db_session, refund_id=stuck_refund.id, actor_user=admin
    )
    assert synced_pending.status == "processing"
    assert synced_pending.provider_refund_id == recovered_id
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == stuck_refund.id
            )
        ).scalar_one()
        == 0
    )

    # Subsequent sync now uses fetch_razorpay_refund with recovered ID -> finalizes cleanly
    _patch_gateway(
        monkeypatch,
        "fetch_razorpay_refund",
        lambda rid: {
            "id": recovered_id,
            "payment_id": payment.provider_payment_id,
            "amount": 25000,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        },
    )
    finalized = sync_marketplace_refund(
        db_session, refund_id=stuck_refund.id, actor_user=admin
    )
    assert finalized.status == "processed"
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id == stuck_refund.id
            )
        ).scalar_one()
        == 2
    )

    # Scenario B: Direct initiation returning immediate 'pending' preserves 'processing' & sync settles
    ret = _create_return_for_items(
        db_session,
        scenario=scenario,
        item_quantities=[(si, 1, 1, "good")],
        suffix_tag="SYNC_INIT",
    )
    _patch_gateway(
        monkeypatch,
        "create_razorpay_refund",
        _make_create_refund_mock(status="pending", id_prefix="rfnd_init_pend"),
    )
    init_refund = initiate_marketplace_return_refund(
        db_session, return_id=ret.id, actor_user=admin
    )
    assert init_refund.status == "processing"
    assert init_refund.provider_refund_id == f"rfnd_init_pend_{init_refund.refund_number}"
    with pytest.raises(ValueError, match="Only pending refunds can be submitted"):
        submit_marketplace_refund(db_session, refund_id=init_refund.id, actor_user=admin)


def test_pg_webhook_settles_refund_before_initial_gateway_response_persisted(
    pg_isolated_session_factory, monkeypatch
):
    """
    Real PostgreSQL test:
      - Thread 1 initiates a return refund (commits processing, releases locks, calls Razorpay).
      - While Thread 1 is blocked inside create_razorpay_refund (verifying zero DB Exclusive locks held),
        Thread 2 delivers refund.processed webhook matching by receipt BEFORE Thread 1 returns to TX2.
      - Thread 1 then returns a stale 'pending' synchronous response and acquires TX2 canonical locks:
        verifies 'processed' is NOT downgraded, zero duplicate ledger entries occur, and gateway is called once.
    """
    _, SessionFactory = pg_isolated_session_factory
    with SessionFactory() as db:
        scenario = _create_seeded_marketplace_scenario(
            db,
            items_spec=[{"unit_price": "500.00", "quantity": 1}],
            commission_rate=Decimal("0.1000"),
        )
        ret = _create_return_for_items(
            db,
            scenario=scenario,
            item_quantities=[(scenario["shipment_items"][0], 1, 1, "good")],
            suffix_tag="WH_BEFORE_PERSIST",
        )
        admin_id = scenario["admin_user"].id
        ret_id = ret.id
        so_id = scenario["seller_order"].id
        provider_payment_id = scenario["payment"].provider_payment_id

    entered_gateway = threading.Event()
    webhook_done = threading.Event()
    captured_refund_number: dict[str, str | None] = {"value": None}
    held_locks_during_gateway: list = []
    gateway_calls = {"count": 0}

    def slow_create_refund(payment_id: str, amount: int, refund_number: str, speed: str = "normal"):
        gateway_calls["count"] += 1
        captured_refund_number["value"] = refund_number
        with SessionFactory() as inspect_db:
            locks = inspect_db.execute(
                text(
                    "SELECT relname, mode FROM pg_locks l "
                    "JOIN pg_class c ON l.relation = c.oid "
                    "WHERE relname IN ('orders', 'seller_orders', 'returns', 'payments', 'refunds') "
                    "AND mode ILIKE '%Exclusive%'"
                )
            ).fetchall()
            held_locks_during_gateway.extend(locks)
        entered_gateway.set()
        assert webhook_done.wait(timeout=10)
        return {
            "id": f"rfnd_early_wh_{refund_number}",
            "payment_id": payment_id,
            "amount": amount,
            "currency": "INR",
            "status": "pending",  # stale sync status after webhook already finalized!
            "speed_processed": "normal",
        }

    _patch_gateway(monkeypatch, "create_razorpay_refund", slow_create_refund)

    def run_initiate():
        with SessionFactory() as s:
            admin = s.get(User, admin_id)
            return initiate_marketplace_return_refund(
                s, return_id=ret_id, actor_user=admin
            ).id

    def run_early_webhook():
        assert entered_gateway.wait(timeout=10)
        try:
            rnum = captured_refund_number["value"]
            assert rnum is not None
            with SessionFactory() as s:
                wh_res = process_razorpay_webhook_event(
                    db=s,
                    event_id=f"evt_early_wh_{rnum}",
                    payload={
                        "event": "refund.processed",
                        "payload": {
                            "refund": {
                                "entity": {
                                    "id": f"rfnd_early_wh_{rnum}",
                                    "payment_id": provider_payment_id,
                                    "receipt": rnum,
                                    "amount": 50000,
                                    "currency": "INR",
                                    "status": "processed",
                                    "speed_processed": "normal",
                                }
                            }
                        },
                    },
                )
                s.commit()
                return wh_res
        finally:
            webhook_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        init_fut = pool.submit(run_initiate)
        wh_fut = pool.submit(run_early_webhook)
        wh_res = wh_fut.result()
        refund_id = init_fut.result()

    assert held_locks_during_gateway == []
    assert gateway_calls["count"] == 1
    assert wh_res["status"] == "processed"

    with SessionFactory() as verify_db:
        ref = verify_db.get(Refund, refund_id)
        assert ref.status == "processed"
        assert ref.provider_refund_id == f"rfnd_early_wh_{ref.refund_number}"
        entries = (
            verify_db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.seller_order_id == so_id,
                    SellerLedgerEntry.refund_id == refund_id,
                )
            )
            .scalars()
            .all()
        )
        assert {e.entry_type: e.amount for e in entries} == {
            "refund_debit": Decimal("-500.00"),
            "commission_reversal": Decimal("50.00"),
        }
        admin = verify_db.get(User, admin_id)
        with pytest.raises(ValueError, match="Only pending refunds can be submitted"):
            submit_marketplace_refund(verify_db, refund_id=refund_id, actor_user=admin)
