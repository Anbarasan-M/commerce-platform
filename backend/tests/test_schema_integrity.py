from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product_variant import ProductVariant


def test_schema_check_constraints_reject_invalid_amounts_and_quantities(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user(email="schema@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, sku="SCH-1", price=Decimal("100.00"))

    # 1. Negative variant price rejected
    bad_variant = ProductVariant(
        product_id=product.id,
        name="Bad",
        sku="SCH-NEG",
        price=Decimal("-1.00"),
        status="active",
    )
    db_session.add(bad_variant)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # 2. Zero/negative cart item quantity rejected
    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    bad_cart_item = CartItem(
        cart_id=cart.id,
        variant_id=variant.id,
        quantity=0,
        unit_price=Decimal("100.00"),
    )
    db_session.add(bad_cart_item)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Re-create cart after rollback for order/payment/order_item checks
    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    # 3. Negative order total_amount rejected
    bad_order = Order(
        business_id=biz.id,
        store_id=store.id,
        cart_id=cart.id,
        order_number="ORD-BAD-1",
        customer_name="Alice",
        customer_email="alice@example.com",
        customer_phone="+919876543210",
        shipping_address={
            "address_line_1": "123 Street",
            "city": "Chennai",
            "state": "TN",
            "postal_code": "600001",
            "country_code": "IN",
        },
        subtotal=Decimal("100.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("-5.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add(bad_order)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Create valid cart + order for payment and order_item checks
    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        business_id=biz.id,
        store_id=store.id,
        cart_id=cart.id,
        order_number="ORD-GOOD-1",
        customer_name="Alice",
        customer_email="alice@example.com",
        customer_phone="+919876543210",
        shipping_address={
            "address_line_1": "123 Street",
            "city": "Chennai",
            "state": "TN",
            "postal_code": "600001",
            "country_code": "IN",
        },
        subtotal=Decimal("100.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("100.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add(order)
    db_session.commit()

    # 4. Zero/negative order_item quantity rejected
    bad_order_item = OrderItem(
        order_id=order.id,
        product_id=product.id,
        variant_id=variant.id,
        product_name=product.name,
        variant_name=variant.name,
        sku=variant.sku,
        quantity=0,
        unit_price=Decimal("100.00"),
        line_total=Decimal("0.00"),
    )
    db_session.add(bad_order_item)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # 5. Zero/negative payment amount rejected
    bad_payment = Payment(
        order_id=order.id,
        business_id=biz.id,
        store_id=store.id,
        payment_number="PAY-ZERO-1",
        provider="razorpay",
        amount=Decimal("0.00"),
        currency="INR",
        status="pending",
    )
    db_session.add(bad_payment)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_expected_performance_indexes_present_and_redundant_indexes_removed():
    from app.database.base import Base

    tables = Base.metadata.tables

    assert {idx.name for idx in tables["order_items"].indexes} >= {
        "ix_order_items_order_id",
    }
    assert {idx.name for idx in tables["orders"].indexes} >= {
        "ix_orders_business_created_at",
        "ix_orders_business_status_created_at",
    }
    assert {idx.name for idx in tables["payments"].indexes} >= {
        "ix_payments_business_status",
        "ix_payments_provider_order_id",
        "ix_payments_reconciliation_candidates",
    }
    assert {idx.name for idx in tables["refunds"].indexes} >= {
        "ix_refunds_reconciliation_candidates",
    }
    assert {idx.name for idx in tables["shipments"].indexes} >= {
        "ix_shipments_business_status",
    }

    assert tables["businesses"].c.slug.index is not True
    assert tables["users"].c.email.index is not True
    assert tables["stores"].c.business_id.index is not True
    assert tables["stores"].c.slug.index is not True
