from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import event

from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.payment import Payment
from app.services.order_service import checkout_cart
from app.services.payment_service import verify_payment


def test_verify_payment_fetches_outside_lock_and_locks_order_before_payment(
    db_session,
    monkeypatch,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user(email="tx_pay@example.com")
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
        order_number="ORD-TX-1",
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
        subtotal=Decimal("500.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("500.00"),
        status="pending",
        payment_status="unpaid",
    )
    db_session.add(order)
    db_session.flush()

    payment = Payment(
        order_id=order.id,
        business_id=biz.id,
        store_id=store.id,
        payment_number="PAY-TX-1",
        provider="razorpay",
        provider_order_id="order_tx_1",
        amount=Decimal("500.00"),
        currency="INR",
        status="initiated",
    )
    db_session.add(payment)
    db_session.commit()
    biz_id = biz.id
    payment_id = payment.id

    timeline: list[str] = []

    def _sql_listener(conn, cursor, statement, parameters, context, executemany):
        if "FROM orders" in statement:
            timeline.append("sql:orders")
        elif "FROM payments" in statement:
            timeline.append("sql:payments")

    def fake_verify_sig(**kwargs):
        timeline.append("gateway:verify_sig")

    def fake_fetch(payment_id):
        timeline.append("gateway:fetch")
        return {
            "id": payment_id,
            "order_id": "order_tx_1",
            "amount": 50000,
            "currency": "INR",
            "status": "captured",
            "method": "upi",
            "captured": True,
        }

    monkeypatch.setattr(
        "app.services.payment_service.verify_razorpay_signature", fake_verify_sig
    )
    monkeypatch.setattr(
        "app.services.payment_service.fetch_razorpay_payment", fake_fetch
    )

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _sql_listener)
    try:
        updated = verify_payment(
            db_session,
            business_id=biz_id,
            payment_id=payment_id,
            razorpay_payment_id="pay_tx_1",
            razorpay_order_id="order_tx_1",
            razorpay_signature="sig_tx_1",
        )
    finally:
        event.remove(engine, "before_cursor_execute", _sql_listener)

    assert updated.status == "captured"
    # Phase 1: hint read (sql:payments), Phase 2: gateway calls,
    # Phase 3: Order -> Payment lock + final db.refresh(payment)
    assert timeline == [
        "sql:payments",
        "gateway:verify_sig",
        "gateway:fetch",
        "sql:orders",
        "sql:payments",
        "sql:payments",
    ]


def test_checkout_cart_locks_inventory_in_deterministic_variant_id_order(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user(email="tx_cart@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    v1 = create_variant(product=product, sku="TX-V1", price=Decimal("100.00"))
    v2 = create_variant(product=product, sku="TX-V2", price=Decimal("100.00"))
    v_low, v_high = sorted([v1, v2], key=lambda v: v.id)

    db_session.add_all(
        [
            Inventory(variant_id=v_low.id, quantity_on_hand=10, reserved_quantity=0),
            Inventory(variant_id=v_high.id, quantity_on_hand=10, reserved_quantity=0),
        ]
    )

    cart = Cart(
        business_id=biz.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    # Insert high variant_id first, then low variant_id
    db_session.add(
        CartItem(
            cart_id=cart.id,
            variant_id=v_high.id,
            quantity=1,
            unit_price=Decimal("100.00"),
        )
    )
    db_session.add(
        CartItem(
            cart_id=cart.id,
            variant_id=v_low.id,
            quantity=1,
            unit_price=Decimal("100.00"),
        )
    )
    db_session.commit()

    locked_variant_ids: list[str] = []

    def _inv_listener(conn, cursor, statement, parameters, context, executemany):
        if "FROM inventories" in statement and parameters:
            locked_variant_ids.append(str(parameters[0]))

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _inv_listener)
    try:
        checkout_cart(
            db=db_session,
            cart=cart,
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
        )
    finally:
        event.remove(engine, "before_cursor_execute", _inv_listener)

    assert locked_variant_ids == [v_low.id.hex, v_high.id.hex]
