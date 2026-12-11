from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import event, select

from app.models.cart import Cart
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.refund import Refund
from app.services.order_payment_service import (
    get_order_net_paid,
    recalculate_order_payment_status,
)
from app.services.order_service import get_business_orders
from app.services.pagination import paginate_select


def _capture_sql(engine, fn):
    queries: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _listener)
    return result, queries


def test_get_business_orders_avoids_n_plus_one_and_short_circuits_empty_pages(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user(email="qperf_orders@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, sku="QP-1", price=Decimal("100.00"))

    for idx in range(5):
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
            order_number=f"ORD-QP-{idx}",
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
        db_session.flush()

        db_session.add(
            OrderItem(
                order_id=order.id,
                product_id=product.id,
                variant_id=variant.id,
                product_name=product.name,
                variant_name=variant.name,
                sku=variant.sku,
                quantity=1,
                unit_price=Decimal("100.00"),
                line_total=Decimal("100.00"),
            )
        )
    db_session.commit()
    biz_id = biz.id

    engine = db_session.get_bind()

    res, queries = _capture_sql(
        engine, lambda: get_business_orders(db_session, biz_id, page=1, page_size=10)
    )
    assert res["total"] == 5
    assert len(res["items"]) == 5
    assert all(len(item["items"]) == 1 for item in res["items"])
    # Constant 3 queries (COUNT + SELECT orders + batch SELECT order_items)
    assert len(queries) == 3

    # Out-of-range page short-circuits after COUNT
    empty_res, empty_queries = _capture_sql(
        engine, lambda: get_business_orders(db_session, biz_id, page=10, page_size=10)
    )
    assert empty_res["items"] == []
    assert empty_res["total"] == 5
    assert len(empty_queries) == 1

    # paginate_select also short-circuits after COUNT on out-of-range page
    (page_items, total), page_queries = _capture_sql(
        engine,
        lambda: paginate_select(
            db_session,
            select(Order).where(Order.business_id == biz_id),
            page=10,
            page_size=10,
        ),
    )
    assert page_items == []
    assert total == 5
    assert len(page_queries) == 1


def test_recalculate_order_payment_status_uses_constant_queries(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user(email="qperf_pay@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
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
        order_number="ORD-QP-PAY",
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
        subtotal=Decimal("300.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("300.00"),
        status="confirmed",
        payment_status="paid",
    )
    db_session.add(order)
    db_session.flush()

    for idx in range(3):
        p = Payment(
            order_id=order.id,
            business_id=biz.id,
            store_id=store.id,
            payment_number=f"PAY-QP-{idx}",
            provider="razorpay",
            amount=Decimal("100.00"),
            currency="INR",
            status="partially_refunded" if idx < 2 else "captured",
        )
        db_session.add(p)
        db_session.flush()
        if idx < 2:
            db_session.add(
                Refund(
                    payment_id=p.id,
                    order_id=order.id,
                    refund_number=f"REF-QP-{idx}",
                    provider="razorpay",
                    amount=Decimal("25.00"),
                    currency="INR",
                    status="processed",
                    speed_requested="normal",
                )
            )
    db_session.commit()
    db_session.refresh(order)

    engine = db_session.get_bind()
    status_val, queries = _capture_sql(
        engine, lambda: recalculate_order_payment_status(db_session, order)
    )
    assert status_val == "partially_refunded"
    assert len(queries) == 2

    net_paid, net_queries = _capture_sql(
        engine, lambda: get_order_net_paid(db_session, order)
    )
    assert net_paid == Decimal("250.00")
    assert len(net_queries) == 2
