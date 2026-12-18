from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import uuid

import pytest
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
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
from app.models.store import Store
from app.models.user import User
from app.schemas.returns import (
    GuestReturnCreate,
    GuestReturnListLookupRequest,
    ReturnApproval,
    ReturnCreate,
    ReturnInspection,
    ReturnItemCreate,
    ReturnItemInspection,
    ReturnListResponse,
    ReturnResponse,
)
from app.schemas.shipment import ShipmentResponse
from app.services.return_service import (
    approve_return,
    cancel_customer_return,
    cancel_guest_marketplace_return,
    complete_return,
    create_guest_marketplace_return,
    create_marketplace_return,
    create_return,
    get_admin_return_by_id,
    get_business_returns,
    get_customer_return_by_id,
    get_guest_return_by_id,
    get_return_by_id,
    inspect_return,
    list_admin_returns,
    list_customer_order_shipments,
    list_customer_returns,
    list_guest_order_shipments,
    list_guest_returns,
    reject_return,
    update_return_status,
)


_SHIPPING_ADDRESS = {
    "address_line_1": "100 Marketplace Way",
    "city": "Bengaluru",
    "state": "Karnataka",
    "postal_code": "560001",
    "country_code": "IN",
}


def _seed_marketplace_delivered_order(
    db_session,
    *,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    customer_user=None,
    is_guest: bool = False,
    payment_status: str = "paid",
    qty_a: int = 5,
    qty_b: int = 4,
    shipment_status_a: str = "delivered",
    shipment_status_b: str = "delivered",
    stock_a: int = 20,
    stock_b: int = 20,
):
    seller_a_owner = create_user(email=f"seller_a_{uuid.uuid4().hex[:6]}@example.com")
    seller_b_owner = create_user(email=f"seller_b_{uuid.uuid4().hex[:6]}@example.com")
    biz_a, _ = create_business_with_membership(user=seller_a_owner, role="owner")
    biz_b, _ = create_business_with_membership(user=seller_b_owner, role="owner")
    store_a = create_store(business=biz_a)
    store_b = create_store(business=biz_b)

    prod_a = create_product(business=biz_a, store=store_a, status="active")
    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_a = create_variant(
        product=prod_a, sku=f"SKU-A-{uuid.uuid4().hex[:6]}", price=Decimal("500.00")
    )
    var_b = create_variant(
        product=prod_b, sku=f"SKU-B-{uuid.uuid4().hex[:6]}", price=Decimal("1000.00")
    )
    inv_a = Inventory(variant_id=var_a.id, quantity_on_hand=stock_a, reserved_quantity=0)
    inv_b = Inventory(variant_id=var_b.id, quantity_on_hand=stock_b, reserved_quantity=0)
    db_session.add_all([inv_a, inv_b])
    db_session.flush()

    customer_id = None
    cust_email = f"guest_{uuid.uuid4().hex[:6]}@example.com"
    if not is_guest:
        cust_user = customer_user or create_user(
            email=f"cust_{uuid.uuid4().hex[:6]}@example.com"
        )
        cust_email = cust_user.email
        customer = Customer(
            user_id=cust_user.id,
            first_name=cust_user.first_name,
            last_name=cust_user.last_name,
            email=cust_user.email,
        )
        db_session.add(customer)
        db_session.flush()
        customer_id = customer.id
        customer_user = cust_user

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer_id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(cart)
    db_session.flush()

    subtotal_a = Decimal("500.00") * qty_a
    subtotal_b = Decimal("1000.00") * qty_b
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer_id,
        customer_name="Marketplace Buyer",
        customer_email=cust_email,
        customer_phone="+919999999999",
        shipping_address=_SHIPPING_ADDRESS,
        currency="INR",
        subtotal=subtotal_a + subtotal_b,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=subtotal_a + subtotal_b,
        status="delivered"
        if shipment_status_a == "delivered" and shipment_status_b == "delivered"
        else "processing",
        payment_status=payment_status,
        refund_status="none",
    )
    db_session.add(order)
    db_session.flush()

    so_a = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=biz_a.id,
        store_id=store_a.id,
        currency="INR",
        subtotal=subtotal_a,
        total_amount=subtotal_a,
        commission_rate=Decimal("0.1000"),
        commission_amount=(subtotal_a * Decimal("0.10")).quantize(Decimal("0.01")),
        net_seller_amount=(subtotal_a * Decimal("0.90")).quantize(Decimal("0.01")),
        status=shipment_status_a if shipment_status_a == "delivered" else "processing",
    )
    so_b = SellerOrder(
        marketplace_order_id=order.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:10].upper()}",
        business_id=biz_b.id,
        store_id=store_b.id,
        currency="INR",
        subtotal=subtotal_b,
        total_amount=subtotal_b,
        commission_rate=Decimal("0.1000"),
        commission_amount=(subtotal_b * Decimal("0.10")).quantize(Decimal("0.01")),
        net_seller_amount=(subtotal_b * Decimal("0.90")).quantize(Decimal("0.01")),
        status=shipment_status_b if shipment_status_b == "delivered" else "processing",
    )
    db_session.add_all([so_a, so_b])
    db_session.flush()

    oi_a = OrderItem(
        order_id=order.id,
        seller_order_id=so_a.id,
        product_id=prod_a.id,
        variant_id=var_a.id,
        product_name=prod_a.name,
        variant_name=var_a.name,
        sku=var_a.sku,
        quantity=qty_a,
        unit_price=Decimal("500.00"),
        line_total=subtotal_a,
    )
    oi_b = OrderItem(
        order_id=order.id,
        seller_order_id=so_b.id,
        product_id=prod_b.id,
        variant_id=var_b.id,
        product_name=prod_b.name,
        variant_name=var_b.name,
        sku=var_b.sku,
        quantity=qty_b,
        unit_price=Decimal("1000.00"),
        line_total=subtotal_b,
    )
    db_session.add_all([oi_a, oi_b])
    db_session.flush()

    ship_a = Shipment(
        business_id=biz_a.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        shipment_number=f"SHP-A-{uuid.uuid4().hex[:8].upper()}",
        status=shipment_status_a,
        shipping_address=_SHIPPING_ADDRESS,
        inventory_consumed=shipment_status_a in {"shipped", "delivered"},
    )
    ship_b = Shipment(
        business_id=biz_b.id,
        order_id=order.id,
        seller_order_id=so_b.id,
        shipment_number=f"SHP-B-{uuid.uuid4().hex[:8].upper()}",
        status=shipment_status_b,
        shipping_address=_SHIPPING_ADDRESS,
        inventory_consumed=shipment_status_b in {"shipped", "delivered"},
    )
    db_session.add_all([ship_a, ship_b])
    db_session.flush()

    si_a = ShipmentItem(shipment_id=ship_a.id, order_item_id=oi_a.id, quantity=qty_a)
    si_b = ShipmentItem(shipment_id=ship_b.id, order_item_id=oi_b.id, quantity=qty_b)
    db_session.add_all([si_a, si_b])

    payment = None
    if payment_status == "paid":
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-{uuid.uuid4().hex[:10].upper()}",
            provider="razorpay",
            provider_order_id=f"order_{uuid.uuid4().hex[:10]}",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:10]}",
            amount=order.total_amount,
            currency="INR",
            status="captured",
        )
        db_session.add(payment)

    db_session.commit()
    return {
        "customer_user": customer_user,
        "customer_id": customer_id,
        "order": order,
        "biz_a": biz_a,
        "biz_b": biz_b,
        "store_a": store_a,
        "so_a": so_a,
        "so_b": so_b,
        "oi_a": oi_a,
        "oi_b": oi_b,
        "ship_a": ship_a,
        "ship_b": ship_b,
        "si_a": si_a,
        "si_b": si_b,
        "var_a": var_a,
        "var_b": var_b,
        "inv_a": inv_a,
        "inv_b": inv_b,
        "payment": payment,
    }


def test_schemas_backward_compatibility_and_guest_models():
    req = GuestReturnCreate(
        customer_email="guest@example.com",
        reason="Size too small",
        items=[ReturnItemCreate(shipment_item_id=uuid.uuid4(), quantity=1)],
    )
    assert req.customer_email == "guest@example.com"

    lookup = GuestReturnListLookupRequest(
        order_number="ORD-123456",
        customer_email="guest@example.com",
    )
    assert lookup.seller_order_id is None

    # Minimal ReturnResponse dict without optional 4D-2 fields remains valid
    legacy_payload = ReturnResponse(
        id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        order_id=uuid.uuid4(),
        return_number="RET-LEGACY01",
        status="requested",
        reason="Damaged",
        decision_notes=None,
        requested_at=datetime.now(timezone.utc),
        approved_at=None,
        items=[],
    )
    assert legacy_payload.seller_order_id is None
    assert legacy_payload.tracking_events == []


def test_marketplace_return_single_seller_order_and_cross_seller_rejection(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
    )

    # Return created on SellerOrder A attributes strictly to Seller A
    ret_a = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Plant pot cracked",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2)],
        ),
    )
    assert ret_a.order_id == ctx["order"].id
    assert ret_a.seller_order_id == ctx["so_a"].id
    assert ret_a.business_id == ctx["biz_a"].id
    assert ret_a.requested_by_user_id == ctx["customer_user"].id
    assert ReturnResponse.model_validate(ret_a).seller_order_id == ctx["so_a"].id

    # Cross-seller: Seller B's shipment item submitted against Seller A's SellerOrder fails
    with pytest.raises(ValueError, match="do not belong to this seller order"):
        create_marketplace_return(
            db_session,
            order_id=ctx["order"].id,
            seller_order_id=ctx["so_a"].id,
            customer_id=ctx["customer_id"],
            requested_by_user_id=ctx["customer_user"].id,
            return_data=ReturnCreate(
                reason="Wrong seller item",
                items=[ReturnItemCreate(shipment_item_id=ctx["si_b"].id, quantity=1)],
            ),
        )

    # Mixing items from Seller A and Seller B in one Return fails
    with pytest.raises(ValueError, match="do not belong to this seller order"):
        create_marketplace_return(
            db_session,
            order_id=ctx["order"].id,
            seller_order_id=ctx["so_a"].id,
            customer_id=ctx["customer_id"],
            requested_by_user_id=ctx["customer_user"].id,
            return_data=ReturnCreate(
                reason="Mixed sellers",
                items=[
                    ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=1),
                    ReturnItemCreate(shipment_item_id=ctx["si_b"].id, quantity=1),
                ],
            ),
        )

    # Legacy seller-initiated create_return rejects marketplace orders (business_id IS NULL)
    with pytest.raises(ValueError, match="Marketplace returns must be requested by the customer"):
        create_return(
            db=db_session,
            business_id=ctx["biz_a"].id,
            order_id=ctx["order"].id,
            return_data=ReturnCreate(
                reason="Seller trying to force return",
                items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=1)],
            ),
        )


def test_customer_and_seller_isolation_and_admin_oversight(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
    )
    other_user = create_user(email="stranger@example.com")
    other_cust = Customer(
        user_id=other_user.id,
        first_name="Other",
        last_name="Buyer",
        email=other_user.email,
    )
    db_session.add(other_cust)
    db_session.commit()

    ret_a = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Defective",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=1)],
        ),
    )

    # Other customer cannot read shipments, create returns, view, or cancel Customer A's return
    with pytest.raises(ValueError, match="Order not found"):
        list_customer_order_shipments(
            db_session, customer_id=other_cust.id, order_id=ctx["order"].id
        )
    with pytest.raises(ValueError, match="Order not found"):
        create_marketplace_return(
            db_session,
            order_id=ctx["order"].id,
            seller_order_id=ctx["so_a"].id,
            customer_id=other_cust.id,
            requested_by_user_id=other_user.id,
            return_data=ReturnCreate(
                reason="Hijack",
                items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=1)],
            ),
        )
    with pytest.raises(ValueError, match="Return request not found"):
        get_customer_return_by_id(
            db_session, customer_id=other_cust.id, return_id=ret_a.id
        )
    with pytest.raises(ValueError, match="Order not found"):
        cancel_customer_return(
            db_session, return_id=ret_a.id, customer_id=other_cust.id
        )

    assert (
        list_customer_returns(db_session, customer_id=other_cust.id)["total"] == 0
    )

    # Owner customer sees shipments (with seller_order_id) and returns
    shipments = list_customer_order_shipments(
        db_session, customer_id=ctx["customer_id"], order_id=ctx["order"].id
    )
    assert len(shipments) == 2
    assert ShipmentResponse.model_validate(shipments[0]).seller_order_id in {
        ctx["so_a"].id,
        ctx["so_b"].id,
    }
    cust_returns = list_customer_returns(
        db_session,
        customer_id=ctx["customer_id"],
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
    )
    assert ReturnListResponse.model_validate(cust_returns).total == 1

    # Seller B cannot access, approve, reject, inspect, or complete Seller A's return
    with pytest.raises(ValueError, match="Return request not found"):
        get_return_by_id(db_session, ctx["biz_b"].id, ret_a.id)
    with pytest.raises(ValueError, match="Return request not found"):
        approve_return(db_session, ctx["biz_b"].id, ret_a.id, ReturnApproval())
    with pytest.raises(ValueError, match="Return request not found"):
        reject_return(db_session, ctx["biz_b"].id, ret_a.id, ReturnApproval())
    with pytest.raises(ValueError, match="Return request not found"):
        inspect_return(
            db_session,
            ctx["biz_b"].id,
            ret_a.id,
            ReturnInspection(
                items=[
                    ReturnItemInspection(
                        return_item_id=ret_a.items[0].id,
                        item_condition="good",
                        restock_quantity=1,
                    )
                ]
            ),
        )
    with pytest.raises(ValueError, match="Return request not found"):
        update_return_status(
            db_session,
            ctx["biz_b"].id,
            ret_a.id,
            "rejected",
            description="Unauthorized seller B update",
        )
    with pytest.raises(ValueError, match="Return request not found"):
        complete_return(db_session, ctx["biz_b"].id, ret_a.id)

    # Approve as Seller A and verify Seller B still cannot transition status via update_return_status
    approved_by_a = approve_return(
        db_session, ctx["biz_a"].id, ret_a.id, ReturnApproval(decision_notes="OK")
    )
    assert approved_by_a.status == "approved"
    with pytest.raises(ValueError, match="Return request not found"):
        update_return_status(
            db_session,
            ctx["biz_b"].id,
            ret_a.id,
            "pickup_scheduled",
            description="Cross-seller hijack",
        )
    db_session.refresh(ret_a)
    assert ret_a.status == "approved"

    # Seller A lists with seller_order_id filter; Admin oversees both sellers
    biz_a_page = get_business_returns(
        db_session, ctx["biz_a"].id, seller_order_id=ctx["so_a"].id
    )
    assert biz_a_page["total"] == 1
    assert get_business_returns(db_session, ctx["biz_b"].id)["total"] == 0

    admin_all = list_admin_returns(db_session, order_id=ctx["order"].id)
    assert admin_all["total"] == 1
    assert get_admin_return_by_id(db_session, return_id=ret_a.id).id == ret_a.id


def test_guest_return_ownership_and_registered_order_rejection(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    guest_ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=True,
    )
    reg_ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=False,
    )

    # Guest lists shipments and submits return with normalized email/order_number
    guest_ships = list_guest_order_shipments(
        db_session,
        order_number=guest_ctx["order"].order_number.lower(),
        customer_email=guest_ctx["order"].customer_email.upper(),
    )
    assert len(guest_ships) == 2

    guest_ret = create_guest_marketplace_return(
        db_session,
        order_number=guest_ctx["order"].order_number.lower(),
        customer_email="  " + guest_ctx["order"].customer_email.upper() + " ",
        seller_order_id=guest_ctx["so_a"].id,
        return_data=ReturnCreate(
            reason="Arrived chipped",
            items=[ReturnItemCreate(shipment_item_id=guest_ctx["si_a"].id, quantity=2)],
        ),
    )
    assert guest_ret.requested_by_user_id is None
    assert guest_ret.seller_order_id == guest_ctx["so_a"].id

    listed = list_guest_returns(
        db_session,
        order_number=guest_ctx["order"].order_number,
        customer_email=guest_ctx["order"].customer_email,
    )
    assert listed["total"] == 1
    assert (
        get_guest_return_by_id(
            db_session,
            order_number=guest_ctx["order"].order_number,
            customer_email=guest_ctx["order"].customer_email,
            return_id=guest_ret.id,
        ).id
        == guest_ret.id
    )

    # Wrong guest email rejected
    with pytest.raises(ValueError, match="Order not found"):
        create_guest_marketplace_return(
            db_session,
            order_number=guest_ctx["order"].order_number,
            customer_email="wrong@example.com",
            seller_order_id=guest_ctx["so_a"].id,
            return_data=ReturnCreate(
                reason="Wrong email",
                items=[ReturnItemCreate(shipment_item_id=guest_ctx["si_a"].id, quantity=1)],
            ),
        )

    # Registered customer order (customer_id IS NOT NULL) blocked from unauthenticated guest helpers
    for fn in (
        lambda: list_guest_order_shipments(
            db_session,
            order_number=reg_ctx["order"].order_number,
            customer_email=reg_ctx["order"].customer_email,
        ),
        lambda: list_guest_returns(
            db_session,
            order_number=reg_ctx["order"].order_number,
            customer_email=reg_ctx["order"].customer_email,
        ),
        lambda: create_guest_marketplace_return(
            db_session,
            order_number=reg_ctx["order"].order_number,
            customer_email=reg_ctx["order"].customer_email,
            seller_order_id=reg_ctx["so_a"].id,
            return_data=ReturnCreate(
                reason="Bypass login",
                items=[ReturnItemCreate(shipment_item_id=reg_ctx["si_a"].id, quantity=1)],
            ),
        ),
    ):
        with pytest.raises(ValueError, match="Registered customer orders"):
            fn()


def test_guest_return_cancellation_lifecycle(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    guest_ctx_1 = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=True,
        qty_a=4,
    )
    guest_ctx_2 = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=True,
        qty_a=4,
    )
    reg_ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        is_guest=False,
        qty_a=4,
    )

    ret_1 = create_guest_marketplace_return(
        db_session,
        order_number=guest_ctx_1["order"].order_number,
        customer_email=guest_ctx_1["order"].customer_email,
        seller_order_id=guest_ctx_1["so_a"].id,
        return_data=ReturnCreate(
            reason="Need to change items",
            items=[ReturnItemCreate(shipment_item_id=guest_ctx_1["si_a"].id, quantity=4)],
        ),
    )
    ret_reg = create_marketplace_return(
        db_session,
        order_id=reg_ctx["order"].id,
        seller_order_id=reg_ctx["so_a"].id,
        customer_id=reg_ctx["customer_id"],
        requested_by_user_id=reg_ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Registered customer return",
            items=[ReturnItemCreate(shipment_item_id=reg_ctx["si_a"].id, quantity=2)],
        ),
    )

    # Wrong email rejected
    with pytest.raises(ValueError, match="Order not found"):
        cancel_guest_marketplace_return(
            db_session,
            return_id=ret_1.id,
            order_number=guest_ctx_1["order"].order_number,
            customer_email="wrong@example.com",
        )

    # Wrong order number rejected
    with pytest.raises(ValueError, match="Order not found"):
        cancel_guest_marketplace_return(
            db_session,
            return_id=ret_1.id,
            order_number="ORD-NONEXISTENT",
            customer_email=guest_ctx_1["order"].customer_email,
        )

    # Never allow cancellation by return ID alone when paired with another verified guest order
    with pytest.raises(ValueError, match="Return request not found"):
        cancel_guest_marketplace_return(
            db_session,
            return_id=ret_1.id,
            order_number=guest_ctx_2["order"].order_number,
            customer_email=guest_ctx_2["order"].customer_email,
        )

    # Registered customer order (customer_id IS NOT NULL) rejected
    with pytest.raises(ValueError, match="Registered customer orders"):
        cancel_guest_marketplace_return(
            db_session,
            return_id=ret_reg.id,
            order_number=reg_ctx["order"].order_number,
            customer_email=reg_ctx["order"].customer_email,
        )

    # Valid normalized guest cancellation in 'requested' status succeeds and releases qty
    cancelled = cancel_guest_marketplace_return(
        db_session,
        return_id=ret_1.id,
        order_number=" " + guest_ctx_1["order"].order_number.lower() + " ",
        customer_email=" " + guest_ctx_1["order"].customer_email.upper() + " ",
        note="Guest changed mind",
    )
    assert cancelled.status == "cancelled"
    assert cancelled.tracking_events[-1].description == "Guest changed mind"

    # Re-submitting all 4 units succeeds because cancelled released the reservation,
    # then seller approval blocks subsequent guest cancellation
    ret_1b = create_guest_marketplace_return(
        db_session,
        order_number=guest_ctx_1["order"].order_number,
        customer_email=guest_ctx_1["order"].customer_email,
        seller_order_id=guest_ctx_1["so_a"].id,
        return_data=ReturnCreate(
            reason="Re-request after cancel",
            items=[ReturnItemCreate(shipment_item_id=guest_ctx_1["si_a"].id, quantity=4)],
        ),
    )
    approve_return(db_session, guest_ctx_1["biz_a"].id, ret_1b.id, ReturnApproval())
    with pytest.raises(ValueError, match="only cancel returns in requested status"):
        cancel_guest_marketplace_return(
            db_session,
            return_id=ret_1b.id,
            order_number=guest_ctx_1["order"].order_number,
            customer_email=guest_ctx_1["order"].customer_email,
        )


def test_delivered_quantity_accounting_cancel_reject_and_active_statuses(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # Unpaid or non-delivered shipments cannot be returned
    unpaid_ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        payment_status="unpaid",
    )
    with pytest.raises(ValueError, match="Only paid marketplace orders can be returned"):
        create_marketplace_return(
            db_session,
            order_id=unpaid_ctx["order"].id,
            seller_order_id=unpaid_ctx["so_a"].id,
            customer_id=unpaid_ctx["customer_id"],
            requested_by_user_id=unpaid_ctx["customer_user"].id,
            return_data=ReturnCreate(
                reason="Unpaid return",
                items=[ReturnItemCreate(shipment_item_id=unpaid_ctx["si_a"].id, quantity=1)],
            ),
        )

    shipped_ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        shipment_status_a="shipped",
    )
    with pytest.raises(ValueError, match="Only delivered shipment items can be returned"):
        create_marketplace_return(
            db_session,
            order_id=shipped_ctx["order"].id,
            seller_order_id=shipped_ctx["so_a"].id,
            customer_id=shipped_ctx["customer_id"],
            requested_by_user_id=shipped_ctx["customer_user"].id,
            return_data=ReturnCreate(
                reason="Not delivered yet",
                items=[ReturnItemCreate(shipment_item_id=shipped_ctx["si_a"].id, quantity=1)],
            ),
        )

    # Dynamic accounting across every active lifecycle status and release states
    ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        qty_a=5,
    )

    def _assert_remaining(expected_remaining: int):
        with pytest.raises(
            ValueError,
            match=f"Only {expected_remaining} units remain eligible for return.",
        ):
            create_marketplace_return(
                db_session,
                order_id=ctx["order"].id,
                seller_order_id=ctx["so_a"].id,
                customer_id=ctx["customer_id"],
                requested_by_user_id=ctx["customer_user"].id,
                return_data=ReturnCreate(
                    reason="Probe remaining quantity",
                    items=[
                        ReturnItemCreate(
                            shipment_item_id=ctx["si_a"].id,
                            quantity=expected_remaining + 1,
                        )
                    ],
                ),
            )

    # Reserve 3 and advance sequentially through every active status:
    # requested -> approved -> pickup_scheduled -> picked_up -> received -> inspected -> completed
    ret_active = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Active reservation 3",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=3)],
        ),
    )
    _assert_remaining(2)

    approve_return(db_session, ctx["biz_a"].id, ret_active.id, ReturnApproval())
    _assert_remaining(2)

    for status_step in ("pickup_scheduled", "picked_up", "received"):
        update_return_status(db_session, ctx["biz_a"].id, ret_active.id, status_step)
        _assert_remaining(2)

    inspect_return(
        db_session,
        ctx["biz_a"].id,
        ret_active.id,
        ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret_active.items[0].id,
                    item_condition="good",
                    restock_quantity=2,
                )
            ]
        ),
    )
    _assert_remaining(2)

    complete_return(db_session, ctx["biz_a"].id, ret_active.id)
    _assert_remaining(2)

    # Now use the remaining 2 units to prove cancel / reject / seller-cancel release quantities cleanly
    r_cust_cancel = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Customer cancel release",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2)],
        ),
    )
    _assert_remaining(0)
    cancel_customer_return(
        db_session,
        return_id=r_cust_cancel.id,
        customer_id=ctx["customer_id"],
        note="Keep remaining 2",
    )
    _assert_remaining(2)

    r_reject = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Seller reject release",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2)],
        ),
    )
    _assert_remaining(0)
    rejected = reject_return(
        db_session,
        ctx["biz_a"].id,
        r_reject.id,
        ReturnApproval(decision_notes="Outside policy"),
    )
    assert rejected.status == "rejected"
    _assert_remaining(2)

    r_seller_cancel = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Approved then seller-cancelled",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2)],
        ),
    )
    approve_return(db_session, ctx["biz_a"].id, r_seller_cancel.id, ReturnApproval())
    with pytest.raises(ValueError, match="only cancel returns in requested status"):
        cancel_customer_return(
            db_session, return_id=r_seller_cancel.id, customer_id=ctx["customer_id"]
        )
    update_return_status(db_session, ctx["biz_a"].id, r_seller_cancel.id, "cancelled")
    _assert_remaining(2)

    r_final = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Claim remaining 2 after release",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2)],
        ),
    )
    assert r_final.items[0].quantity == 2


def test_complete_return_restocking_exactly_once_and_no_financial_side_effects(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    ctx = _seed_marketplace_delivered_order(
        db_session,
        create_user=create_user,
        create_business_with_membership=create_business_with_membership,
        create_store=create_store,
        create_product=create_product,
        create_variant=create_variant,
        qty_a=5,
        stock_a=10,
    )

    # Split the SAME OrderItem (oi_a, qty=5 on var_a) across two partial delivered shipments:
    # Shipment 1: 3 units, Shipment 2: 2 units (3 + 2 = 5).
    ctx["si_a"].quantity = 3
    ship_a2 = Shipment(
        business_id=ctx["biz_a"].id,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        shipment_number=f"SHP-A2-{uuid.uuid4().hex[:8].upper()}",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
        inventory_consumed=True,
    )
    db_session.add(ship_a2)
    db_session.flush()
    si_a2 = ShipmentItem(
        shipment_id=ship_a2.id,
        order_item_id=ctx["oi_a"].id,
        quantity=2,
    )
    db_session.add(si_a2)
    db_session.commit()

    # Create ONE return containing BOTH ShipmentItems mapping to the SAME OrderItem/variant
    ret = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Returning units from both partial shipments",
            items=[
                ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=2),
                ReturnItemCreate(shipment_item_id=si_a2.id, quantity=2),
            ],
        ),
    )

    approve_return(db_session, ctx["biz_a"].id, ret.id, ReturnApproval(decision_notes="OK"))
    for st in ("pickup_scheduled", "picked_up", "received"):
        update_return_status(db_session, ctx["biz_a"].id, ret.id, st)

    # Attempting to bypass inspect/complete via update_return_status is blocked
    with pytest.raises(ValueError, match="Use dedicated workflow endpoint"):
        update_return_status(db_session, ctx["biz_a"].id, ret.id, "inspected")

    # Stock untouched before completion
    db_session.refresh(ctx["inv_a"])
    assert ctx["inv_a"].quantity_on_hand == 10

    item_by_si = {ri.shipment_item_id: ri for ri in ret.items}
    inspected = inspect_return(
        db_session,
        ctx["biz_a"].id,
        ret.id,
        ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=item_by_si[ctx["si_a"].id].id,
                    item_condition="good",
                    restock_quantity=2,
                ),
                ReturnItemInspection(
                    return_item_id=item_by_si[si_a2.id].id,
                    item_condition="good",
                    restock_quantity=1,
                ),
            ],
            notes="Both partial shipment items approved with positive restock",
        ),
    )
    assert inspected.status == "inspected"

    completed = complete_return(db_session, ctx["biz_a"].id, ret.id)
    assert completed.status == "completed"
    assert completed.completed_at is not None

    # Combined inventory increase: 10 + 2 + 1 = 13
    db_session.refresh(ctx["inv_a"])
    assert ctx["inv_a"].quantity_on_hand == 13

    # Assert exact deterministic sequential movements
    expected_ordered_restocks = [
        ri.restock_quantity
        for ri in sorted(
            ret.items,
            key=lambda item: (ctx["oi_a"].variant_id, item.shipment_item_id, item.id),
        )
    ]
    assert set(expected_ordered_restocks) == {1, 2}

    movements = (
        db_session.query(InventoryMovement)
        .filter(InventoryMovement.inventory_id == ctx["inv_a"].id)
        .all()
    )
    assert len(movements) == 2
    assert [m.movement_type for m in movements] == ["return", "return"]
    assert [m.quantity_change for m in movements] == expected_ordered_restocks
    assert movements[0].quantity_after == 10 + expected_ordered_restocks[0]
    assert movements[1].quantity_after == 13

    # Retry completion -> rejected, inventory and movement count unchanged
    with pytest.raises(ValueError, match="Only inspected returns can be completed"):
        complete_return(db_session, ctx["biz_a"].id, ret.id)
    db_session.refresh(ctx["inv_a"])
    assert ctx["inv_a"].quantity_on_hand == 13
    assert db_session.query(InventoryMovement).count() == 2

    # Damaged item from remaining 1 unit on si_a completes with 0 inventory change
    ret_damaged = create_marketplace_return(
        db_session,
        order_id=ctx["order"].id,
        seller_order_id=ctx["so_a"].id,
        customer_id=ctx["customer_id"],
        requested_by_user_id=ctx["customer_user"].id,
        return_data=ReturnCreate(
            reason="Remaining damaged unit",
            items=[ReturnItemCreate(shipment_item_id=ctx["si_a"].id, quantity=1)],
        ),
    )
    approve_return(db_session, ctx["biz_a"].id, ret_damaged.id, ReturnApproval())
    for st in ("pickup_scheduled", "picked_up", "received"):
        update_return_status(db_session, ctx["biz_a"].id, ret_damaged.id, st)
    inspect_return(
        db_session,
        ctx["biz_a"].id,
        ret_damaged.id,
        ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret_damaged.items[0].id,
                    item_condition="damaged",
                    restock_quantity=0,
                )
            ]
        ),
    )
    assert complete_return(db_session, ctx["biz_a"].id, ret_damaged.id).status == "completed"
    db_session.refresh(ctx["inv_a"])
    assert ctx["inv_a"].quantity_on_hand == 13
    assert db_session.query(InventoryMovement).count() == 2

    # Strict 4D-2 boundary: ZERO financial side effects created
    db_session.refresh(ctx["order"])
    db_session.refresh(ctx["so_a"])
    assert db_session.query(Refund).count() == 0
    assert db_session.query(SellerLedgerEntry).count() == 0
    assert ctx["order"].payment_status == "paid"
    assert ctx["order"].refund_status == "none"
    assert ctx["so_a"].refund_status == "none"


def test_postgres_canonical_lock_order_and_concurrent_return_safety():
    """
    Verify on live PostgreSQL:
      1. Canonical FOR UPDATE lock sequence (Order -> SellerOrder -> Return -> Inventory variant_id ASC),
         with ZERO FOR UPDATE locks acquired on Shipment or ShipmentItem.
      2. Concurrent overlapping return creation serializes without exceeding delivered quantity.
      3. Concurrent duplicate complete_return increments inventory exactly once.
    """
    pg_engine = create_engine(settings.DATABASE_URL)
    pg_factory = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    created_ids: dict = {}

    try:
        setup_db = pg_factory()
        try:
            suffix = uuid.uuid4().hex[:8]
            seller_u = User(
                first_name="S",
                last_name="Owner",
                email=f"pg_ret_s_{suffix}@example.com",
                password_hash="x",
                is_active=True,
            )
            cust_u = User(
                first_name="C",
                last_name="Buyer",
                email=f"pg_ret_c_{suffix}@example.com",
                password_hash="x",
                is_active=True,
            )
            biz = Business(
                name=f"PG Ret Biz {suffix}",
                slug=f"pg-ret-biz-{suffix}",
                business_type="retail",
                status="active",
                approval_status="approved",
            )
            setup_db.add_all([seller_u, cust_u, biz])
            setup_db.flush()

            store = Store(
                business_id=biz.id,
                name="Store",
                slug=f"pg-ret-store-{suffix}",
                status="active",
            )
            customer = Customer(
                user_id=cust_u.id,
                first_name="C",
                last_name="Buyer",
                email=cust_u.email,
            )
            cart = Cart(
                business_id=None,
                store_id=None,
                session_id=uuid.uuid4(),
                status="converted",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            setup_db.add_all([store, customer, cart])
            setup_db.flush()

            prod = Product(
                business_id=biz.id,
                store_id=store.id,
                name="Item",
                slug=f"item-{suffix}",
                status="active",
            )
            setup_db.add(prod)
            setup_db.flush()

            v_low_id, v_high_id = sorted([uuid.uuid4(), uuid.uuid4()])
            var_1 = ProductVariant(
                id=v_low_id,
                product_id=prod.id,
                name="V1",
                sku=f"PG-V1-{suffix}",
                price=Decimal("100.00"),
                status="active",
            )
            var_2 = ProductVariant(
                id=v_high_id,
                product_id=prod.id,
                name="V2",
                sku=f"PG-V2-{suffix}",
                price=Decimal("100.00"),
                status="active",
            )
            order = Order(
                order_number=f"ORD-PGR-{suffix.upper()}",
                business_id=None,
                store_id=None,
                cart_id=cart.id,
                customer_id=customer.id,
                customer_name="C Buyer",
                customer_email=cust_u.email,
                customer_phone="+919999999999",
                shipping_address=_SHIPPING_ADDRESS,
                currency="INR",
                subtotal=Decimal("1000.00"),
                total_amount=Decimal("1000.00"),
                status="delivered",
                payment_status="paid",
            )
            setup_db.add_all([var_1, var_2, order])
            setup_db.flush()
            inv_1 = Inventory(variant_id=var_1.id, quantity_on_hand=10, reserved_quantity=0)
            inv_2 = Inventory(variant_id=var_2.id, quantity_on_hand=10, reserved_quantity=0)
            setup_db.add_all([inv_1, inv_2])
            setup_db.flush()

            so = SellerOrder(
                marketplace_order_id=order.id,
                seller_order_number=f"SO-PGR-{suffix.upper()}",
                business_id=biz.id,
                store_id=store.id,
                currency="INR",
                subtotal=Decimal("1000.00"),
                total_amount=Decimal("1000.00"),
                status="delivered",
            )
            setup_db.add(so)
            setup_db.flush()

            oi_1 = OrderItem(
                order_id=order.id,
                seller_order_id=so.id,
                product_id=prod.id,
                variant_id=var_1.id,
                product_name="Item",
                variant_name="V1",
                sku=var_1.sku,
                quantity=5,
                unit_price=Decimal("100.00"),
                line_total=Decimal("500.00"),
            )
            oi_2 = OrderItem(
                order_id=order.id,
                seller_order_id=so.id,
                product_id=prod.id,
                variant_id=var_2.id,
                product_name="Item",
                variant_name="V2",
                sku=var_2.sku,
                quantity=5,
                unit_price=Decimal("100.00"),
                line_total=Decimal("500.00"),
            )
            ship = Shipment(
                business_id=biz.id,
                order_id=order.id,
                seller_order_id=so.id,
                shipment_number=f"SHP-PGR-{suffix.upper()}",
                status="delivered",
                shipping_address=_SHIPPING_ADDRESS,
                inventory_consumed=True,
            )
            setup_db.add_all([oi_1, oi_2, ship])
            setup_db.flush()
            si_1 = ShipmentItem(shipment_id=ship.id, order_item_id=oi_1.id, quantity=5)
            si_2 = ShipmentItem(shipment_id=ship.id, order_item_id=oi_2.id, quantity=5)
            setup_db.add_all([si_1, si_2])
            setup_db.commit()

            created_ids = {
                "order_id": order.id,
                "so_id": so.id,
                "biz_id": biz.id,
                "store_id": store.id,
                "cust_id": customer.id,
                "cust_user_id": cust_u.id,
                "seller_user_id": seller_u.id,
                "prod_id": prod.id,
                "var_1_id": var_1.id,
                "var_2_id": var_2.id,
                "inv_1_id": inv_1.id,
                "inv_2_id": inv_2.id,
                "ship_id": ship.id,
                "si_1_id": si_1.id,
                "si_2_id": si_2.id,
                "cart_id": cart.id,
            }
        finally:
            setup_db.close()

        # 1. Concurrent overlapping create_marketplace_return (3 + 3 vs 5 delivered si_1)
        barrier = threading.Barrier(2)

        def _worker_create():
            db = pg_factory()
            try:
                barrier.wait(timeout=5)
                ret = create_marketplace_return(
                    db,
                    order_id=created_ids["order_id"],
                    seller_order_id=created_ids["so_id"],
                    customer_id=created_ids["cust_id"],
                    requested_by_user_id=created_ids["cust_user_id"],
                    return_data=ReturnCreate(
                        reason="Concurrent request",
                        items=[
                            ReturnItemCreate(
                                shipment_item_id=created_ids["si_1_id"], quantity=3
                            )
                        ],
                    ),
                )
                return ("ok", ret.id)
            except ValueError as exc:
                return ("err", str(exc))
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: _worker_create(), range(2)))

        statuses = sorted(r[0] for r in results)
        assert statuses == ["err", "ok"]
        err_msg = next(r[1] for r in results if r[0] == "err")
        assert "Only 2 units remain eligible" in err_msg

        # 2. Seed a multi-variant return (si_2 + si_1 in reverse order), advance to inspected,
        # record SQL FOR UPDATE lock order during complete_return under concurrency!
        prep_db = pg_factory()
        try:
            multi_ret = create_marketplace_return(
                prep_db,
                order_id=created_ids["order_id"],
                seller_order_id=created_ids["so_id"],
                customer_id=created_ids["cust_id"],
                requested_by_user_id=created_ids["cust_user_id"],
                return_data=ReturnCreate(
                    reason="Multi-variant lock order test",
                    items=[
                        ReturnItemCreate(shipment_item_id=created_ids["si_2_id"], quantity=2),
                        ReturnItemCreate(shipment_item_id=created_ids["si_1_id"], quantity=1),
                    ],
                ),
            )
            approve_return(prep_db, created_ids["biz_id"], multi_ret.id, ReturnApproval())
            for st in ("pickup_scheduled", "picked_up", "received"):
                update_return_status(prep_db, created_ids["biz_id"], multi_ret.id, st)
            by_si = {ri.shipment_item_id: ri.id for ri in multi_ret.items}
            inspect_return(
                prep_db,
                created_ids["biz_id"],
                multi_ret.id,
                ReturnInspection(
                    items=[
                        ReturnItemInspection(
                            return_item_id=by_si[created_ids["si_2_id"]],
                            item_condition="good",
                            restock_quantity=2,
                        ),
                        ReturnItemInspection(
                            return_item_id=by_si[created_ids["si_1_id"]],
                            item_condition="good",
                            restock_quantity=1,
                        ),
                    ]
                ),
            )
            multi_ret_id = multi_ret.id
        finally:
            prep_db.close()

        for_update_by_conn: dict[int, list[str]] = {}
        trace_lock = threading.Lock()

        @event.listens_for(pg_engine, "before_cursor_execute")
        def _capture_for_update(conn, cursor, statement, params, context, executemany):
            if "FOR UPDATE" in statement.upper():
                with trace_lock:
                    for_update_by_conn.setdefault(id(conn), []).append(statement)

        # Concurrent duplicate complete_return on multi_ret_id
        comp_barrier = threading.Barrier(2)

        def _worker_complete():
            db = pg_factory()
            try:
                comp_barrier.wait(timeout=5)
                done = complete_return(db, created_ids["biz_id"], multi_ret_id)
                return ("ok", done.status)
            except ValueError as exc:
                return ("err", str(exc))
            finally:
                db.close()

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                comp_results = list(pool.map(lambda _: _worker_complete(), range(2)))
        finally:
            event.remove(pg_engine, "before_cursor_execute", _capture_for_update)

        assert sorted(r[0] for r in comp_results) == ["err", "ok"]
        comp_err = next(r[1] for r in comp_results if r[0] == "err")
        assert "Only inspected returns can be completed" in comp_err

        # Verify FOR UPDATE statements per connection follow Order -> SellerOrder -> Return -> Inventory (variant_id ASC),
        # with ZERO FOR UPDATE on shipments or shipment_items!
        all_for_update = [s for sqls in for_update_by_conn.values() for s in sqls]
        assert not any(
            "FROM shipments" in sql or "FROM shipment_items" in sql
            for sql in all_for_update
        )
        winner_sqls = next(
            sqls
            for sqls in for_update_by_conn.values()
            if any("FROM inventories" in sql for sql in sqls)
        )
        inv_idx = next(
            i for i, sql in enumerate(winner_sqls) if "FROM inventories" in sql
        )
        assert "ORDER BY inventories.variant_id ASC" in winner_sqls[inv_idx]
        tables_before_inv = [
            "orders"
            if "FROM orders" in s
            else "seller_orders"
            if "FROM seller_orders" in s
            else "returns"
            if "FROM returns" in s
            else "other"
            for s in winner_sqls[:inv_idx]
        ]
        assert tables_before_inv == ["orders", "seller_orders", "returns"]

        verify_db = pg_factory()
        try:
            inv_1_after = verify_db.get(Inventory, created_ids["inv_1_id"])
            inv_2_after = verify_db.get(Inventory, created_ids["inv_2_id"])
            assert inv_1_after.quantity_on_hand == 11
            assert inv_2_after.quantity_on_hand == 12
            mv_count = (
                verify_db.query(InventoryMovement)
                .filter(
                    InventoryMovement.inventory_id.in_(
                        [created_ids["inv_1_id"], created_ids["inv_2_id"]]
                    )
                )
                .count()
            )
            assert mv_count == 2  # exactly once per restocked item
        finally:
            verify_db.close()

    finally:
        if created_ids:
            cleanup_db = pg_factory()
            try:
                order_id = created_ids["order_id"]
                ret_ids = [
                    r[0]
                    for r in cleanup_db.execute(
                        select(Return.id).where(Return.order_id == order_id)
                    ).all()
                ]
                if ret_ids:
                    cleanup_db.execute(
                        delete(ReturnItem).where(ReturnItem.return_id.in_(ret_ids))
                    )
                cleanup_db.execute(delete(Return).where(Return.order_id == order_id))
                cleanup_db.execute(
                    delete(ShipmentItem).where(
                        ShipmentItem.shipment_id == created_ids["ship_id"]
                    )
                )
                cleanup_db.execute(delete(Shipment).where(Shipment.order_id == order_id))
                cleanup_db.execute(delete(OrderItem).where(OrderItem.order_id == order_id))
                cleanup_db.execute(
                    delete(SellerOrder).where(
                        SellerOrder.marketplace_order_id == order_id
                    )
                )
                cleanup_db.execute(delete(Order).where(Order.id == order_id))
                cleanup_db.execute(delete(Cart).where(Cart.id == created_ids["cart_id"]))
                cleanup_db.execute(
                    delete(InventoryMovement).where(
                        InventoryMovement.inventory_id.in_(
                            [created_ids["inv_1_id"], created_ids["inv_2_id"]]
                        )
                    )
                )
                cleanup_db.execute(
                    delete(Inventory).where(
                        Inventory.id.in_(
                            [created_ids["inv_1_id"], created_ids["inv_2_id"]]
                        )
                    )
                )
                cleanup_db.execute(
                    delete(ProductVariant).where(
                        ProductVariant.id.in_(
                            [created_ids["var_1_id"], created_ids["var_2_id"]]
                        )
                    )
                )
                cleanup_db.execute(
                    delete(Product).where(Product.id == created_ids["prod_id"])
                )
                cleanup_db.execute(
                    delete(Customer).where(Customer.id == created_ids["cust_id"])
                )
                cleanup_db.execute(
                    delete(Store).where(Store.id == created_ids["store_id"])
                )
                cleanup_db.execute(
                    delete(Business).where(Business.id == created_ids["biz_id"])
                )
                cleanup_db.execute(
                    delete(User).where(
                        User.id.in_(
                            [created_ids["cust_user_id"], created_ids["seller_user_id"]]
                        )
                    )
                )
                cleanup_db.commit()
            finally:
                cleanup_db.close()
        pg_engine.dispose()
