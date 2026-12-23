from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.commission_rule import CommissionRule
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.notification_outbox import NotificationOutbox
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.user import User
from app.models.user_role import UserRole
from app.services.commission_service import set_platform_default_commission_rate
from app.services.email_provider import InMemoryEmailProvider
from app.services.ledger_service import post_ledger_entry
from app.services.marketplace_order_service import (
    cancel_customer_unpaid_order,
    checkout_marketplace_cart,
    update_seller_order_status,
)
from app.services.notification_worker import process_pending_notifications
from app.services.payment_service import finalize_captured_payment, handle_failed_payment
from app.services.refund_service import (
    finalize_processed_refund,
    initiate_marketplace_seller_order_refund,
)
from app.services.settlement_service import (
    approve_seller_settlement,
    create_seller_settlement,
    mark_seller_settlement_paid,
)
from app.services.shipment_service import update_shipment_status


def _make_user(db: Session, *, email: str | None = None, role: str = "CUSTOMER") -> User:
    u = User(
        first_name="Test",
        last_name="User",
        email=(email or f"r62-{uuid.uuid4().hex[:8]}@example.com").lower(),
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


def _ensure_default_commission(db: Session, admin: User) -> None:
    existing = (
        db.query(CommissionRule)
        .filter(CommissionRule.business_id.is_(None), CommissionRule.is_active.is_(True))
        .first()
    )
    if existing is None:
        set_platform_default_commission_rate(
            db, rate=Decimal("0.1000"), actor_user=admin
        )


def _setup_multi_seller_cart(
    db: Session,
    create_business_with_membership,
    create_store,
    *,
    customer_email: str,
    customer_user: User | None = None,
):
    seller1 = _make_user(db, email=f"s1-{uuid.uuid4().hex[:6]}@example.com", role="SELLER")
    seller2 = _make_user(db, email=f"s2-{uuid.uuid4().hex[:6]}@example.com", role="SELLER")
    biz1, _ = create_business_with_membership(user=seller1, role="owner", name="Seller One")
    biz2, _ = create_business_with_membership(user=seller2, role="owner", name="Seller Two")
    store1 = create_store(business=biz1)
    store2 = create_store(business=biz2)

    items_meta = []
    for idx, (biz, store, price) in enumerate(
        [(biz1, store1, Decimal("500.00")), (biz2, store2, Decimal("300.00"))]
    ):
        prod = Product(
            business_id=biz.id,
            store_id=store.id,
            name=f"Prod {idx}",
            slug=f"prod-{idx}-{uuid.uuid4().hex[:6]}",
            status="active",
        )
        db.add(prod)
        db.flush()
        var = ProductVariant(
            product_id=prod.id,
            name=f"Var {idx}",
            sku=f"SKU-{idx}-{uuid.uuid4().hex[:6]}",
            price=price,
            status="active",
        )
        db.add(var)
        db.flush()
        inv = Inventory(
            variant_id=var.id,
            quantity_on_hand=20,
            reserved_quantity=0,
        )
        db.add(inv)
        items_meta.append((biz, store, prod, var))

    customer_id = None
    if customer_user is not None:
        cust = db.query(Customer).filter_by(user_id=customer_user.id).first()
        if cust is None:
            cust = Customer(
                business_id=None,
                user_id=customer_user.id,
                first_name="Buyer",
                last_name="One",
                email=customer_user.email,
                status="active",
            )
            db.add(cust)
            db.flush()
        customer_id = cust.id

    cart = Cart(
        session_id=uuid.uuid4(),
        business_id=None,
        store_id=None,
        customer_id=customer_id,
        currency="INR",
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(cart)
    db.flush()
    for _, _, _, var in items_meta:
        db.add(
            CartItem(
                cart_id=cart.id,
                variant_id=var.id,
                quantity=1,
                unit_price=var.price,
            )
        )
    db.commit()
    db.refresh(cart)
    return cart, seller1, seller2, biz1, biz2, items_meta


def _shipping_addr() -> dict:
    return {
        "address_line_1": "10 MG Road",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560001",
        "country_code": "IN",
    }


def test_checkout_emits_order_and_per_seller_notifications_once(
    db_session: Session, create_business_with_membership, create_store
):
    buyer = _make_user(db_session, email="buyer.chk@example.com")
    cart, seller1, seller2, biz1, biz2, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )

    result = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email="client.override@example.com",  # Authoritative DB user email must win
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
        idempotency_key="idem-r62-1",
    )
    order_id = result["id"]

    # Repeated checkout with same idempotency key does NOT duplicate notifications
    repeat = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email="client.override@example.com",
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
        idempotency_key="idem-r62-1",
    )
    assert repeat["id"] == result["id"]

    notifs = db_session.query(NotificationOutbox).all()
    cust_notifs = [n for n in notifs if n.event_type == "customer.order_placed"]
    seller_notifs = [n for n in notifs if n.event_type == "seller.new_order"]
    assert len(cust_notifs) == 1
    assert cust_notifs[0].recipient_address == buyer.email
    assert cust_notifs[0].entity_id == order_id

    assert len(seller_notifs) == 2
    assert {n.recipient_address for n in seller_notifs} == {seller1.email, seller2.email}

    # Worker delivers all 3 notifications cleanly
    provider = InMemoryEmailProvider()
    counts = process_pending_notifications(
        db_session, provider=provider, lease_renew_interval_seconds=None
    )
    assert counts["sent"] == 3
    assert len(provider.sent_messages) == 3


def test_checkout_rollback_leaves_zero_notifications(
    db_session: Session, create_business_with_membership, create_store
):
    buyer = _make_user(db_session, email="buyer.rb@example.com")
    cart, _, _, _, _, items_meta = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    # Force checkout failure via insufficient stock
    inv = db_session.query(Inventory).filter_by(variant_id=items_meta[0][3].id).one()
    inv.quantity_on_hand = 0
    db_session.commit()

    try:
        checkout_marketplace_cart(
            db_session,
            cart=cart,
            customer_name="Buyer One",
            customer_email=buyer.email,
            customer_phone="+919876543210",
            shipping_address=_shipping_addr(),
        )
        raise AssertionError("Expected insufficient stock ValueError")
    except ValueError:
        pass

    assert db_session.query(NotificationOutbox).count() == 0


def test_payment_capture_dedup_and_failure_suppressed_with_active_payment(
    db_session: Session, create_business_with_membership, create_store
):
    admin = _make_user(db_session, role="MARKETPLACE_ADMIN")
    _ensure_default_commission(db_session, admin)
    buyer = _make_user(db_session, email="buyer.pay@example.com")
    cart, _, _, _, _, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order_dict = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order = db_session.get(Order, order_dict["id"])
    sos = db_session.query(SellerOrder).filter_by(marketplace_order_id=order.id).all()

    p1 = Payment(
        order_id=order.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        amount=order.total_amount,
        currency="INR",
        status="initiated",
    )
    p2 = Payment(
        order_id=order.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        amount=order.total_amount,
        currency="INR",
        status="initiated",
    )
    db_session.add_all([p1, p2])
    db_session.commit()

    # Failing p1 while p2 is still initiated -> NO payment_failed notification!
    handle_failed_payment(
        db_session, order=order, payment=p1, failure_reason="card_declined"
    )
    db_session.commit()
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.payment_failed")
        .count()
        == 0
    )

    # Capture p2 twice (verification + webhook convergence) -> ONE payment_captured notification!
    gw = {"id": "pay_r62_1", "status": "captured", "captured": True, "fee": 0, "currency": "INR"}
    assert finalize_captured_payment(
        db_session, order=order, seller_orders=sos, payment=p2, gateway_payment=gw, gateway_payment_id="pay_r62_1"
    ) is True
    assert finalize_captured_payment(
        db_session, order=order, seller_orders=sos, payment=p2, gateway_payment=gw, gateway_payment_id="pay_r62_1"
    ) is False
    db_session.commit()
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.payment_captured")
        .count()
        == 1
    )

    # When NO valid payment remains on another unpaid order, failure DOES notify.
    cart2, _, _, _, _, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order2_dict = checkout_marketplace_cart(
        db_session,
        cart=cart2,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order2 = db_session.get(Order, order2_dict["id"])
    p_only = Payment(
        order_id=order2.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        amount=order2.total_amount,
        currency="INR",
        status="initiated",
    )
    db_session.add(p_only)
    db_session.commit()
    handle_failed_payment(db_session, order=order2, payment=p_only, failure_reason="bank_error")
    db_session.commit()
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.payment_failed", entity_id=p_only.id)
        .count()
        == 1
    )


def test_shipment_dispatch_and_delivery_notifications_without_duplicates(
    db_session: Session, create_business_with_membership, create_store
):
    admin = _make_user(db_session, role="MARKETPLACE_ADMIN")
    _ensure_default_commission(db_session, admin)
    buyer = _make_user(db_session, email="buyer.ship@example.com")
    cart, _, _, biz1, _, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order_dict = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order = db_session.get(Order, order_dict["id"])
    so1 = db_session.query(SellerOrder).filter_by(marketplace_order_id=order.id, business_id=biz1.id).one()
    oi1 = db_session.query(OrderItem).filter_by(seller_order_id=so1.id).one()

    shipment = Shipment(
        business_id=biz1.id,
        order_id=order.id,
        seller_order_id=so1.id,
        shipment_number=f"SHP-{uuid.uuid4().hex[:8].upper()}",
        carrier="BlueDart",
        tracking_number="BD123456",
        shipping_address=_shipping_addr(),
        status="ready_to_ship",
    )
    db_session.add(shipment)
    db_session.flush()
    db_session.add(ShipmentItem(shipment_id=shipment.id, order_item_id=oi1.id, quantity=oi1.quantity))
    db_session.commit()

    update_shipment_status(db_session, biz1.id, shipment.id, "shipped", "Dispatched")
    # Repeated invalid transition must fail and NOT emit a duplicate
    try:
        update_shipment_status(db_session, biz1.id, shipment.id, "shipped", "Repeat")
    except ValueError:
        pass
    update_shipment_status(db_session, biz1.id, shipment.id, "in_transit", "In transit")
    update_shipment_status(db_session, biz1.id, shipment.id, "out_for_delivery", "OFD")
    update_shipment_status(db_session, biz1.id, shipment.id, "delivered", "Delivered")

    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.shipment_dispatched", entity_id=shipment.id)
        .count()
        == 1
    )
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.shipment_delivered", entity_id=shipment.id)
        .count()
        == 1
    )


def test_order_and_seller_cancellation_notifications(
    db_session: Session, create_business_with_membership, create_store
):
    buyer = _make_user(db_session, email="buyer.can@example.com")
    cart, seller1, seller2, biz1, biz2, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order_dict = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order = db_session.get(Order, order_dict["id"])
    cancel_customer_unpaid_order(db_session, customer_id=order.customer_id, order_id=order.id)

    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.order_cancelled", entity_id=order.id)
        .count()
        == 1
    )
    s_cancels = (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="seller.order_cancelled")
        .all()
    )
    assert {n.recipient_address for n in s_cancels} == {seller1.email, seller2.email}

    # Single SellerOrder cancellation notifies only that seller (parent order still pending)
    cart2, s1_b, _, b1_b, _, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order2_dict = checkout_marketplace_cart(
        db_session,
        cart=cart2,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order2 = db_session.get(Order, order2_dict["id"])
    so1_b = db_session.query(SellerOrder).filter_by(marketplace_order_id=order2.id, business_id=b1_b.id).one()
    update_seller_order_status(db_session, business_id=b1_b.id, seller_order_id=so1_b.id, new_status="cancelled")

    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="seller.order_cancelled", entity_id=so1_b.id)
        .count()
        == 1
    )
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.order_cancelled", entity_id=order2.id)
        .count()
        == 0
    )


def test_refund_initiated_vs_completed_and_settlement_paid_notifications(
    db_session: Session, create_business_with_membership, create_store, monkeypatch
):
    admin = _make_user(db_session, role="MARKETPLACE_ADMIN")
    _ensure_default_commission(db_session, admin)
    buyer = _make_user(db_session, email="buyer.ref@example.com")
    cart, seller1, _, biz1, _, _ = _setup_multi_seller_cart(
        db_session,
        create_business_with_membership,
        create_store,
        customer_email=buyer.email,
        customer_user=buyer,
    )
    order_dict = checkout_marketplace_cart(
        db_session,
        cart=cart,
        customer_name="Buyer One",
        customer_email=buyer.email,
        customer_phone="+919876543210",
        shipping_address=_shipping_addr(),
    )
    order = db_session.get(Order, order_dict["id"])
    sos = db_session.query(SellerOrder).filter_by(marketplace_order_id=order.id).all()
    so1 = next(s for s in sos if s.business_id == biz1.id)

    pay = Payment(
        order_id=order.id,
        payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
        provider_payment_id="pay_r62_ref",
        amount=order.total_amount,
        currency="INR",
        status="initiated",
    )
    db_session.add(pay)
    db_session.commit()
    finalize_captured_payment(
        db_session,
        order=order,
        seller_orders=sos,
        payment=pay,
        gateway_payment={"id": "pay_r62_ref", "status": "captured", "captured": True, "fee": 0, "currency": "INR"},
        gateway_payment_id="pay_r62_ref",
    )
    db_session.commit()

    # Cancel SellerOrder 1, then initiate marketplace cancellation refund (mock gateway pending)
    update_seller_order_status(db_session, business_id=biz1.id, seller_order_id=so1.id, new_status="cancelled")
    import app.services.refund_service as rs
    monkeypatch.setattr(
        rs,
        "create_razorpay_refund",
        lambda **_kw: {
            "id": "rfnd_r62_1",
            "payment_id": "pay_r62_ref",
            "status": "pending",
            "amount": int(so1.total_amount * 100),
            "currency": "INR",
        },
    )
    refund = initiate_marketplace_seller_order_refund(
        db_session,
        actor_user=admin,
        seller_order_id=so1.id,
        reason="Seller cancelled item",
    )
    # Initiation emits ONLY refund_initiated, NOT refund_completed or seller.refund_processed!
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.refund_initiated", entity_id=refund.id)
        .count()
        == 1
    )
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.refund_completed", entity_id=refund.id)
        .count()
        == 0
    )

    # Finalize refund twice -> exactly ONE refund_completed + ONE seller.refund_processed!
    locked_order = db_session.get(Order, order.id)
    locked_so1 = db_session.get(SellerOrder, so1.id)
    locked_pay = db_session.get(Payment, pay.id)
    locked_refund = db_session.get(Refund, refund.id)
    assert finalize_processed_refund(
        db_session,
        refund=locked_refund,
        order=locked_order,
        seller_orders=sos,
        payment=locked_pay,
        gateway_payload={"id": "rfnd_r62_1", "status": "processed", "amount": int(so1.total_amount * 100), "currency": "INR", "payment_id": "pay_r62_ref"},
    ) is True
    assert finalize_processed_refund(
        db_session,
        refund=locked_refund,
        order=locked_order,
        seller_orders=sos,
        payment=locked_pay,
        gateway_payload={"id": "rfnd_r62_1", "status": "processed", "amount": int(so1.total_amount * 100), "currency": "INR", "payment_id": "pay_r62_ref"},
    ) is False
    db_session.commit()

    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="customer.refund_completed", entity_id=refund.id)
        .count()
        == 1
    )
    seller_ref_notifs = (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="seller.refund_processed", entity_id=refund.id)
        .all()
    )
    assert len(seller_ref_notifs) == 1
    assert seller_ref_notifs[0].recipient_address == seller1.email

    # Settlement: create & approve do NOT notify; mark paid notifies seller ONCE!
    post_ledger_entry(
        db_session,
        business_id=biz1.id,
        entry_type="seller_adjustment",
        amount=Decimal("2000.00"),
        currency="INR",
        source_type="manual_adjustment",
        source_id=uuid.uuid4(),
        description="Credit for settlement test",
        created_by_user_id=admin.id,
    )
    db_session.commit()
    settlement = create_seller_settlement(
        db_session,
        business_id=biz1.id,
        currency="INR",
        actor_user=admin,
        idempotency_key="set-r62-create",
    )
    approve_seller_settlement(
        db_session,
        settlement_id=settlement.id,
        actor_user=admin,
        idempotency_key="set-r62-approve",
    )
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="seller.settlement_paid")
        .count()
        == 0
    )

    mark_seller_settlement_paid(
        db_session,
        settlement_id=settlement.id,
        actor_user=admin,
        payout_method="bank_transfer",
        payout_reference="UTR-R62-123456",
        idempotency_key="set-r62-pay",
    )
    paid_notifs = (
        db_session.query(NotificationOutbox)
        .filter_by(event_type="seller.settlement_paid", entity_id=settlement.id)
        .all()
    )
    assert len(paid_notifs) == 1
    assert paid_notifs[0].recipient_address == seller1.email
