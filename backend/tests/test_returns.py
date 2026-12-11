from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.cart import Cart
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.models.shipment import Shipment, ShipmentItem
from app.schemas.returns import (
    ReturnApproval,
    ReturnCreate,
    ReturnInspection,
    ReturnItemCreate,
    ReturnItemInspection,
)
from app.services.return_service import (
    approve_return,
    complete_return,
    create_return,
    inspect_return,
)


_SHIPPING_ADDRESS = {
    "address_line_1": "123 Anna Salai",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postal_code": "600032",
    "country_code": "IN",
}


def _seed_shipment_with_item(
    db_session,
    business,
    store,
    *,
    shipment_status: str = "delivered",
    quantity: int = 5,
    product_id: uuid.UUID | None = None,
    variant_id: uuid.UUID | None = None,
) -> tuple[Order, Shipment, ShipmentItem]:
    cart = Cart(
        business_id=business.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}",
        business_id=business.id,
        store_id=store.id,
        cart_id=cart.id,
        customer_name="Anbarasan",
        customer_email="anbu@gmail.com",
        customer_phone="+919876543210",
        shipping_address=_SHIPPING_ADDRESS,
        subtotal=Decimal("500.00") * quantity,
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("500.00") * quantity,
        status="delivered" if shipment_status == "delivered" else "processing",
        payment_status="paid",
    )
    db_session.add(order)
    db_session.flush()

    order_item = OrderItem(
        order_id=order.id,
        product_id=product_id,
        variant_id=variant_id,
        product_name="Indoor Plant",
        variant_name="Medium",
        sku=f"SKU-{uuid.uuid4().hex[:6].upper()}",
        quantity=quantity,
        unit_price=Decimal("500.00"),
        line_total=Decimal("500.00") * quantity,
    )
    db_session.add(order_item)
    db_session.flush()

    shipment = Shipment(
        business_id=business.id,
        order_id=order.id,
        shipment_number=f"SHP-{uuid.uuid4().hex[:12].upper()}",
        status=shipment_status,
        shipping_address=_SHIPPING_ADDRESS,
    )
    db_session.add(shipment)
    db_session.flush()

    shipment_item = ShipmentItem(
        shipment_id=shipment.id,
        order_item_id=order_item.id,
        quantity=quantity,
    )
    db_session.add(shipment_item)
    db_session.commit()
    db_session.refresh(order)
    db_session.refresh(shipment)
    db_session.refresh(shipment_item)
    return order, shipment, shipment_item


def test_create_return_delivered_shipment_item_success(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=3
    )

    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Leaf damaged during transit",
            items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=2)],
        ),
    )

    assert ret.business_id == business.id
    assert ret.order_id == order.id
    assert ret.return_number.startswith("RET-")
    assert ret.status == "requested"
    assert ret.reason == "Leaf damaged during transit"
    assert len(ret.items) == 1
    assert ret.items[0].shipment_item_id == shipment_item.id
    assert ret.items[0].quantity == 2
    assert len(ret.tracking_events) == 1
    assert ret.tracking_events[0].status == "requested"


def test_create_return_pending_shipment_item_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="pending", quantity=2
    )

    with pytest.raises(
        ValueError, match="Only delivered shipment items can be returned"
    ):
        create_return(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            return_data=ReturnCreate(
                reason="Changed my mind",
                items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1)],
            ),
        )


def test_create_return_another_business_shipment_item_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    biz_a, _ = create_business_with_membership(user=owner, role="owner")
    store_a = create_store(business=biz_a)
    order_a, _, _ = _seed_shipment_with_item(
        db_session, biz_a, store_a, shipment_status="delivered", quantity=2
    )

    biz_b, _ = create_business_with_membership(user=owner, role="owner")
    store_b = create_store(business=biz_b)
    _, _, foreign_item = _seed_shipment_with_item(
        db_session, biz_b, store_b, shipment_status="delivered", quantity=2
    )

    with pytest.raises(
        ValueError, match="One or more shipment items do not belong to this order"
    ):
        create_return(
            db=db_session,
            business_id=biz_a.id,
            order_id=order_a.id,
            return_data=ReturnCreate(
                reason="Wrong item",
                items=[ReturnItemCreate(shipment_item_id=foreign_item.id, quantity=1)],
            ),
        )


def test_create_return_quantity_greater_than_delivered_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=3
    )

    with pytest.raises(
        ValueError,
        match="Cannot return 4 units. Only 3 units remain eligible for return.",
    ):
        create_return(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            return_data=ReturnCreate(
                reason="Too many units",
                items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=4)],
            ),
        )


def test_create_return_duplicate_shipment_item_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=5
    )

    with pytest.raises(ValueError, match="Duplicate shipment items are not allowed"):
        create_return(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            return_data=ReturnCreate(
                reason="Duplicate lines",
                items=[
                    ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1),
                    ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1),
                ],
            ),
        )


def test_create_return_overlapping_requests_prevent_over_return(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=5
    )

    first = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="First partial return",
            items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=4)],
        ),
    )
    assert first.items[0].quantity == 4

    with pytest.raises(
        ValueError,
        match="Cannot return 3 units. Only 1 units remain eligible for return.",
    ):
        create_return(
            db=db_session,
            business_id=business.id,
            order_id=order.id,
            return_data=ReturnCreate(
                reason="Overlapping second return",
                items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=3)],
            ),
        )


def test_approve_requested_return_success_and_repeat_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=2
    )

    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Damaged pot",
            items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1)],
        ),
    )

    approved = approve_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        approval_data=ReturnApproval(decision_notes="Approved for pickup"),
    )
    assert approved.status == "approved"
    assert approved.approved_at is not None
    assert approved.decision_notes == "Approved for pickup"
    assert [e.status for e in approved.tracking_events] == ["requested", "approved"]

    with pytest.raises(ValueError, match="Only requested returns can be approved"):
        approve_return(
            db=db_session,
            business_id=business.id,
            return_id=ret.id,
            approval_data=ReturnApproval(decision_notes="Second approval"),
        )


def _seed_received_return_with_inventory(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    *,
    ordered_quantity: int = 5,
    return_quantity: int = 3,
    quantity_on_hand: int = 10,
    with_variant: bool = True,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    product = None
    variant = None
    inventory = None
    if with_variant:
        product = create_product(business=business, store=store, status="active")
        variant = create_variant(product=product)
        inventory = Inventory(
            variant_id=variant.id,
            quantity_on_hand=quantity_on_hand,
            reserved_quantity=0,
        )
        db_session.add(inventory)
        db_session.commit()
        db_session.refresh(inventory)

    order, shipment, shipment_item = _seed_shipment_with_item(
        db_session,
        business,
        store,
        shipment_status="delivered",
        quantity=ordered_quantity,
        product_id=product.id if product else None,
        variant_id=variant.id if variant else None,
    )

    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Customer returned items",
            items=[
                ReturnItemCreate(
                    shipment_item_id=shipment_item.id,
                    quantity=return_quantity,
                )
            ],
        ),
    )

    ret_row = db_session.get(Return, ret.id)
    ret_row.status = "received"
    db_session.commit()
    db_session.refresh(ret_row)

    return business, store, order, shipment, ret_row, inventory


def test_inspect_received_return_success(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, _ = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        return_quantity=3,
    )

    inspected = inspect_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        inspection_data=ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret.items[0].id,
                    item_condition="good",
                    restock_quantity=2,
                    inspection_notes="2 good, 1 minor scratch",
                )
            ],
            notes="Warehouse inspection complete",
        ),
    )

    assert inspected.status == "inspected"
    assert inspected.items[0].item_condition == "good"
    assert inspected.items[0].restock_quantity == 2
    assert inspected.items[0].inspection_notes == "2 good, 1 minor scratch"
    assert inspected.tracking_events[-1].status == "inspected"
    assert inspected.tracking_events[-1].description == "Warehouse inspection complete"


def test_inspect_requested_return_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    order, _, shipment_item = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=2
    )
    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Wrong size",
            items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1)],
        ),
    )

    with pytest.raises(ValueError, match="Only received returns can be inspected"):
        inspect_return(
            db=db_session,
            business_id=business.id,
            return_id=ret.id,
            inspection_data=ReturnInspection(
                items=[
                    ReturnItemInspection(
                        return_item_id=ret.items[0].id,
                        item_condition="good",
                        restock_quantity=1,
                    )
                ]
            ),
        )


def test_inspect_restock_more_than_returned_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, _ = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        return_quantity=2,
    )

    with pytest.raises(
        ValueError, match="Restock quantity cannot exceed returned quantity"
    ):
        inspect_return(
            db=db_session,
            business_id=business.id,
            return_id=ret.id,
            inspection_data=ReturnInspection(
                items=[
                    ReturnItemInspection(
                        return_item_id=ret.items[0].id,
                        item_condition="good",
                        restock_quantity=3,
                    )
                ]
            ),
        )


def test_inspect_restock_damaged_products_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, _ = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        return_quantity=2,
    )

    with pytest.raises(ValueError, match="Only good-condition items can be restocked"):
        inspect_return(
            db=db_session,
            business_id=business.id,
            return_id=ret.id,
            inspection_data=ReturnInspection(
                items=[
                    ReturnItemInspection(
                        return_item_id=ret.items[0].id,
                        item_condition="damaged",
                        restock_quantity=1,
                    )
                ]
            ),
        )


def test_complete_without_inspection_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, _ = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        return_quantity=2,
    )

    with pytest.raises(ValueError, match="Only inspected returns can be completed"):
        complete_return(db=db_session, business_id=business.id, return_id=ret.id)


def test_complete_inspected_return_success_and_repeat_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, inventory = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        ordered_quantity=5,
        return_quantity=3,
        quantity_on_hand=10,
    )

    inspect_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        inspection_data=ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret.items[0].id,
                    item_condition="good",
                    restock_quantity=2,
                )
            ]
        ),
    )

    completed = complete_return(
        db=db_session, business_id=business.id, return_id=ret.id
    )

    assert completed.status == "completed"
    assert completed.completed_at is not None
    assert completed.tracking_events[-1].status == "completed"

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 12

    movements = (
        db_session.query(InventoryMovement)
        .filter(InventoryMovement.inventory_id == inventory.id)
        .all()
    )
    assert len(movements) == 1
    assert movements[0].movement_type == "return"
    assert movements[0].quantity_change == 2
    assert movements[0].quantity_after == 12

    with pytest.raises(ValueError, match="Only inspected returns can be completed"):
        complete_return(db=db_session, business_id=business.id, return_id=ret.id)


def test_complete_return_inventory_failure_rolls_back(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    product = create_product(business=business, store=store, status="active")
    variant_ok = create_variant(product=product, name="OK Variant")
    variant_missing_inv = create_variant(product=product, name="No Inventory Variant")

    inv_ok = Inventory(
        variant_id=variant_ok.id,
        quantity_on_hand=10,
        reserved_quantity=0,
    )
    db_session.add(inv_ok)
    db_session.flush()

    cart = Cart(
        business_id=business.id,
        store_id=store.id,
        session_id=uuid.uuid4(),
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}",
        business_id=business.id,
        store_id=store.id,
        cart_id=cart.id,
        customer_name="Anbarasan",
        customer_email="anbu@gmail.com",
        customer_phone="+919876543210",
        shipping_address=_SHIPPING_ADDRESS,
        subtotal=Decimal("1000.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("1000.00"),
        status="delivered",
        payment_status="paid",
    )
    db_session.add(order)
    db_session.flush()

    oi_ok = OrderItem(
        order_id=order.id,
        product_id=product.id,
        variant_id=variant_ok.id,
        product_name="Item 1",
        variant_name="OK Variant",
        sku=f"SKU-{uuid.uuid4().hex[:6].upper()}",
        quantity=2,
        unit_price=Decimal("500.00"),
        line_total=Decimal("1000.00"),
    )
    oi_missing = OrderItem(
        order_id=order.id,
        product_id=product.id,
        variant_id=variant_missing_inv.id,
        product_name="Item 2",
        variant_name="No Inventory Variant",
        sku=f"SKU-{uuid.uuid4().hex[:6].upper()}",
        quantity=2,
        unit_price=Decimal("500.00"),
        line_total=Decimal("1000.00"),
    )
    db_session.add_all([oi_ok, oi_missing])
    db_session.flush()

    shipment = Shipment(
        business_id=business.id,
        order_id=order.id,
        shipment_number=f"SHP-{uuid.uuid4().hex[:12].upper()}",
        status="delivered",
        shipping_address=_SHIPPING_ADDRESS,
    )
    db_session.add(shipment)
    db_session.flush()

    si_ok = ShipmentItem(shipment_id=shipment.id, order_item_id=oi_ok.id, quantity=2)
    si_missing = ShipmentItem(
        shipment_id=shipment.id, order_item_id=oi_missing.id, quantity=2
    )
    db_session.add_all([si_ok, si_missing])
    db_session.commit()

    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Both items returned",
            items=[
                ReturnItemCreate(shipment_item_id=si_ok.id, quantity=1),
                ReturnItemCreate(shipment_item_id=si_missing.id, quantity=1),
            ],
        ),
    )
    ret_row = db_session.get(Return, ret.id)
    ret_row.status = "received"
    db_session.commit()

    inspect_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        inspection_data=ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=item.id,
                    item_condition="good",
                    restock_quantity=1,
                )
                for item in ret.items
            ]
        ),
    )

    with pytest.raises(ValueError, match="Inventory record not found for variant"):
        complete_return(db=db_session, business_id=business.id, return_id=ret.id)

    db_session.refresh(inv_ok)
    db_session.refresh(ret_row)
    assert inv_ok.quantity_on_hand == 10
    assert ret_row.status == "inspected"
    assert (
        db_session.query(InventoryMovement)
        .filter(InventoryMovement.inventory_id == inv_ok.id)
        .count()
        == 0
    )


def test_complete_return_deleted_variant_rejected(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    business, _, _, _, ret, _ = _seed_received_return_with_inventory(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        return_quantity=2,
        with_variant=False,
    )

    inspect_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        inspection_data=ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret.items[0].id,
                    item_condition="good",
                    restock_quantity=1,
                )
            ]
        ),
    )

    with pytest.raises(ValueError, match="Cannot restock deleted product variant"):
        complete_return(db=db_session, business_id=business.id, return_id=ret.id)

    db_session.refresh(ret)
    assert ret.status == "inspected"


def _seed_completed_return_with_payments(
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    *,
    ordered_quantity: int = 2,
    return_quantity: int = 1,
    payment_amounts: list[Decimal] | None = None,
    role: str = "owner",
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role=role)
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("500.00"))
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    order, _, shipment_item = _seed_shipment_with_item(
        db_session,
        business,
        store,
        shipment_status="delivered",
        quantity=ordered_quantity,
        product_id=product.id,
        variant_id=variant.id,
    )

    payments: list[Payment] = []
    for idx, amount in enumerate(
        payment_amounts if payment_amounts is not None else [order.total_amount]
    ):
        payment = Payment(
            order_id=order.id,
            business_id=business.id,
            store_id=store.id,
            payment_number=f"PAY-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=f"order_{uuid.uuid4().hex[:8]}",
            provider_payment_id=f"pay_rzp_{idx}_{uuid.uuid4().hex[:6]}",
            amount=amount,
            currency="INR",
            status="captured",
        )
        db_session.add(payment)
        payments.append(payment)
    db_session.commit()
    for payment in payments:
        db_session.refresh(payment)

    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Customer returned item",
            items=[
                ReturnItemCreate(
                    shipment_item_id=shipment_item.id,
                    quantity=return_quantity,
                )
            ],
        ),
    )
    ret_row = db_session.get(Return, ret.id)
    ret_row.status = "received"
    db_session.commit()

    inspect_return(
        db=db_session,
        business_id=business.id,
        return_id=ret.id,
        inspection_data=ReturnInspection(
            items=[
                ReturnItemInspection(
                    return_item_id=ret.items[0].id,
                    item_condition="good",
                    restock_quantity=return_quantity,
                )
            ]
        ),
    )
    completed = complete_return(
        db=db_session, business_id=business.id, return_id=ret.id
    )
    return user, business, store, order, completed, payments


def test_initiate_return_refund_endpoint_success_and_duplicate_rejected(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    owner, business, _, order, completed, payments = (
        _seed_completed_return_with_payments(
            db_session,
            create_user,
            create_business_with_membership,
            create_store,
            create_product,
            create_variant,
            ordered_quantity=2,
            return_quantity=1,
        )
    )

    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        lambda **kwargs: {
            "id": "rfnd_return_test_001",
            "payment_id": kwargs["payment_id"],
            "amount": kwargs["amount"],
            "currency": "INR",
            "status": "pending",
            "speed_processed": "normal",
        },
    )

    url = f"/businesses/{business.id}/returns/{completed.id}/refund"
    resp = client.post(url, headers=auth_headers(owner))
    assert resp.status_code == 200
    data = resp.json()
    assert data["message"] == "Return refund initiation completed"
    assert len(data["refunds"]) == 1

    refund_item = data["refunds"][0]
    assert refund_item["payment_id"] == str(payments[0].id)
    assert refund_item["return_id"] == str(completed.id)
    assert Decimal(str(refund_item["amount"])) == Decimal("500.00")
    assert refund_item["currency"] == "INR"
    assert refund_item["status"] == "pending"
    assert refund_item["provider_refund_id"] == "rfnd_return_test_001"

    saved_refund = db_session.get(Refund, uuid.UUID(refund_item["id"]))
    assert saved_refund is not None
    assert saved_refund.order_id == order.id
    assert saved_refund.return_id == completed.id
    assert saved_refund.initiated_by_user_id == owner.id

    # Duplicate initiation for the same return is rejected
    dup_resp = client.post(url, headers=auth_headers(owner))
    assert dup_resp.status_code == 400
    assert (
        dup_resp.json()["detail"]
        == "Refunds have already been initiated for this return"
    )


def test_initiate_return_refund_non_completed_return_rejected(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, price=Decimal("500.00"))
    order, _, shipment_item = _seed_shipment_with_item(
        db_session,
        business,
        store,
        shipment_status="delivered",
        quantity=2,
        product_id=product.id,
        variant_id=variant.id,
    )
    ret = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order.id,
        return_data=ReturnCreate(
            reason="Not yet completed",
            items=[ReturnItemCreate(shipment_item_id=shipment_item.id, quantity=1)],
        ),
    )

    resp = client.post(
        f"/businesses/{business.id}/returns/{ret.id}/refund",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert (
        resp.json()["detail"]
        == "Refunds can only be initiated for completed returns"
    )


def test_initiate_return_refund_splits_across_multiple_payments(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    owner, business, _, _, completed, payments = (
        _seed_completed_return_with_payments(
            db_session,
            create_user,
            create_business_with_membership,
            create_store,
            create_product,
            create_variant,
            ordered_quantity=2,
            return_quantity=1,
            payment_amounts=[Decimal("300.00"), Decimal("300.00")],
        )
    )

    counter = {"n": 0}

    def _fake_razorpay_refund(**kwargs):
        counter["n"] += 1
        return {
            "id": f"rfnd_split_{counter['n']}",
            "payment_id": kwargs["payment_id"],
            "amount": kwargs["amount"],
            "currency": "INR",
            "status": "pending",
            "speed_processed": "normal",
        }

    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        _fake_razorpay_refund,
    )

    resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    refunds = resp.json()["refunds"]
    assert len(refunds) == 2
    amounts = sorted(Decimal(str(r["amount"])) for r in refunds)
    assert amounts == [Decimal("200.00"), Decimal("300.00")]
    assert sum(amounts) == Decimal("500.00")
    assert {r["payment_id"] for r in refunds} == {
        str(payments[0].id),
        str(payments[1].id),
    }


def test_initiate_return_refund_insufficient_balance_rejected(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner, business, _, _, completed, _ = _seed_completed_return_with_payments(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        ordered_quantity=2,
        return_quantity=2,
        payment_amounts=[Decimal("400.00"), Decimal("200.00")],
    )

    resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert "Insufficient refundable payment balance" in resp.json()["detail"]
    assert (
        db_session.query(Refund).filter(Refund.return_id == completed.id).count()
        == 0
    )


def test_initiate_return_refund_staff_forbidden(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff, business, _, _, completed, _ = _seed_completed_return_with_payments(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        role="staff",
    )

    resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(staff),
    )
    assert resp.status_code == 403


def test_initiate_return_refund_gateway_failure_keeps_committed_refund(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    monkeypatch,
):
    owner, business, _, _, completed, _ = _seed_completed_return_with_payments(
        db_session,
        create_user,
        create_business_with_membership,
        create_store,
        create_product,
        create_variant,
        ordered_quantity=2,
        return_quantity=1,
    )

    def _failing_gateway(**kwargs):
        raise RuntimeError("Razorpay timeout")

    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        _failing_gateway,
    )

    resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    refunds = resp.json()["refunds"]
    assert len(refunds) == 1
    assert Decimal(str(refunds[0]["amount"])) == Decimal("500.00")
    assert refunds[0]["provider_refund_id"] is None

    saved = (
        db_session.query(Refund).filter(Refund.return_id == completed.id).all()
    )
    assert len(saved) == 1
    assert saved[0].amount == Decimal("500.00")
    assert saved[0].status in {"pending", "processing", "failed"}


def test_initiate_return_refund_previously_processed_refund_not_duplicated(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # Case A: Previously processed refund on payment reduces refundable balance
    owner, business, _, order, completed, payments = (
        _seed_completed_return_with_payments(
            db_session,
            create_user,
            create_business_with_membership,
            create_store,
            create_product,
            create_variant,
            ordered_quantity=2,
            return_quantity=1,
            payment_amounts=[Decimal("1000.00")],
        )
    )
    prior_processed = Refund(
        payment_id=payments[0].id,
        order_id=order.id,
        return_id=None,
        refund_number=f"REF-{uuid.uuid4().hex[:12].upper()}",
        provider="razorpay",
        provider_refund_id=f"rfnd_prior_{uuid.uuid4().hex[:8]}",
        amount=Decimal("700.00"),
        currency="INR",
        status="processed",
        reason="Prior partial refund",
        speed_requested="normal",
    )
    db_session.add(prior_processed)
    db_session.commit()

    resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 400
    assert "Insufficient refundable payment balance" in resp.json()["detail"]
    assert (
        db_session.query(Refund).filter(Refund.return_id == completed.id).count()
        == 0
    )

    # Case B: Previously processed refund already linked to this return cannot be duplicated
    prior_processed.return_id = completed.id
    db_session.commit()

    dup_resp = client.post(
        f"/businesses/{business.id}/returns/{completed.id}/refund",
        headers=auth_headers(owner),
    )
    assert dup_resp.status_code == 400
    assert (
        dup_resp.json()["detail"]
        == "Refunds have already been initiated for this return"
    )


def test_return_to_refund_webhook_lifecycle(
    client: TestClient,
    db_session,
    monkeypatch,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    # ---------------------------------------------------------
    # 1. Seed business, store, product, variant, and inventory
    # ---------------------------------------------------------
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="E2E-RET-1", price=Decimal("500.00"), status="active"
    )
    inventory = Inventory(
        variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0
    )
    db_session.add(inventory)
    db_session.commit()

    # ---------------------------------------------------------
    # 2. Create cart, add 2 units, and checkout
    # ---------------------------------------------------------
    session_id = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts"
    ).json()["session_id"]

    add_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/items",
        json={"variant_id": str(variant.id), "quantity": 2},
        headers={"X-Cart-Session": session_id},
    )
    assert add_resp.status_code == 200

    checkout_resp = client.post(
        f"/businesses/{business.id}/stores/{store.id}/carts/checkout",
        json={
            "customer_name": "Anbarasan",
            "customer_email": "anbu@gmail.com",
            "customer_phone": "+919876543210",
            "shipping_address": _SHIPPING_ADDRESS,
        },
        headers={"X-Cart-Session": session_id},
    )
    assert checkout_resp.status_code == 201
    order_data = checkout_resp.json()
    order_id = uuid.UUID(order_data["id"])
    order_item_id = order_data["items"][0]["id"]

    # ---------------------------------------------------------
    # 3. Initiate payment and create Razorpay gateway order
    # ---------------------------------------------------------
    pay_resp = client.post(
        f"/businesses/{business.id}/orders/{order_id}/payments",
        json={"provider": "razorpay"},
        headers=auth_headers(owner),
    )
    assert pay_resp.status_code == 200
    payment_id = uuid.UUID(pay_resp.json()["id"])

    class _FakeOrderApi:
        def create(self, data):
            assert data["amount"] == 100000
            return {
                "id": "order_e2e_1",
                "amount": 100000,
                "currency": "INR",
                "status": "created",
            }

    class _FakeClient:
        order = _FakeOrderApi()

    monkeypatch.setattr(
        "app.services.payment_service.get_razorpay_client", lambda: _FakeClient()
    )
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_e2e")
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret")

    gw_resp = client.post(
        f"/businesses/{business.id}/payments/{payment_id}/razorpay-order",
        headers=auth_headers(owner),
    )
    assert gw_resp.status_code == 200

    # ---------------------------------------------------------
    # 4. Capture payment via signed webhook
    # ---------------------------------------------------------
    pay_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_e2e_1",
                    "order_id": "order_e2e_1",
                    "amount": 100000,
                    "currency": "INR",
                    "status": "captured",
                    "method": "upi",
                }
            }
        },
    }
    pay_body = json.dumps(pay_payload).encode("utf-8")
    pay_sig = hmac.new(
        b"test_webhook_secret", pay_body, hashlib.sha256
    ).hexdigest()
    pay_wh_resp = client.post(
        "/webhooks/razorpay",
        content=pay_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": pay_sig,
            "x-razorpay-event-id": "evt_e2e_payment_captured",
        },
    )
    assert pay_wh_resp.status_code == 200
    assert process_pending_webhook_events(db_session)["processed"] == 1

    # ---------------------------------------------------------
    # 5. Confirm and move order to processing
    # ---------------------------------------------------------
    for next_status in ("confirmed", "processing"):
        st_resp = client.patch(
            f"/businesses/{business.id}/orders/{order_id}/status",
            json={"status": next_status},
            headers=auth_headers(owner),
        )
        assert st_resp.status_code == 200

    # ---------------------------------------------------------
    # 6. Create shipment and deliver all 2 units
    # ---------------------------------------------------------
    ship_resp = client.post(
        f"/businesses/{business.id}/orders/{order_id}/shipments",
        json={
            "carrier_name": "Delhivery",
            "tracking_number": "TRK-E2E-1",
            "items": [{"order_item_id": order_item_id, "quantity": 2}],
        },
        headers=auth_headers(owner),
    )
    assert ship_resp.status_code == 201
    shipment_data = ship_resp.json()
    shipment_id = shipment_data["id"]
    shipment_item_id = shipment_data["items"][0]["id"]

    for ship_status in (
        "ready_to_ship",
        "shipped",
        "in_transit",
        "out_for_delivery",
        "delivered",
    ):
        ss_resp = client.patch(
            f"/businesses/{business.id}/shipments/{shipment_id}/status",
            json={"status": ship_status},
            headers=auth_headers(owner),
        )
        assert ss_resp.status_code == 200

    order_row = db_session.get(Order, order_id)
    db_session.refresh(order_row)
    assert order_row.status == "delivered"

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 8
    assert inventory.reserved_quantity == 0

    # ---------------------------------------------------------
    # 7-11. Return lifecycle: create -> approve -> receive -> inspect -> complete
    # ---------------------------------------------------------
    ret_resp = client.post(
        f"/businesses/{business.id}/orders/{order_id}/returns",
        json={
            "reason": "Returning 1 of 2 items",
            "items": [{"shipment_item_id": shipment_item_id, "quantity": 1}],
        },
        headers=auth_headers(owner),
    )
    assert ret_resp.status_code == 201
    ret_data = ret_resp.json()
    return_id = ret_data["id"]
    return_item_id = ret_data["items"][0]["id"]

    assert (
        client.patch(
            f"/businesses/{business.id}/returns/{return_id}/approve",
            json={"decision_notes": "Approved"},
            headers=auth_headers(owner),
        ).status_code
        == 200
    )

    for ret_status in ("pickup_scheduled", "picked_up", "received"):
        assert (
            client.patch(
                f"/businesses/{business.id}/returns/{return_id}/status",
                json={"status": ret_status},
                headers=auth_headers(owner),
            ).status_code
            == 200
        )

    assert (
        client.patch(
            f"/businesses/{business.id}/returns/{return_id}/inspect",
            json={
                "items": [
                    {
                        "return_item_id": return_item_id,
                        "item_condition": "good",
                        "restock_quantity": 1,
                        "inspection_notes": "Good condition",
                    }
                ],
                "notes": "Inspected",
            },
            headers=auth_headers(owner),
        ).status_code
        == 200
    )

    assert (
        client.post(
            f"/businesses/{business.id}/returns/{return_id}/complete",
            headers=auth_headers(owner),
        ).status_code
        == 200
    )

    db_session.refresh(inventory)
    assert inventory.quantity_on_hand == 9

    # ---------------------------------------------------------
    # 12. Initiate return refund (500.00 INR) with mocked Razorpay
    # ---------------------------------------------------------
    monkeypatch.setattr(
        "app.services.refund_service.create_razorpay_refund",
        lambda **kwargs: {
            "id": "rfnd_e2e_1",
            "payment_id": "pay_e2e_1",
            "amount": 50000,
            "currency": "INR",
            "status": "pending",
            "speed_processed": "normal",
        },
    )

    refund_resp = client.post(
        f"/businesses/{business.id}/returns/{return_id}/refund",
        headers=auth_headers(owner),
    )
    assert refund_resp.status_code == 200
    refund_id = uuid.UUID(refund_resp.json()["refunds"][0]["id"])

    # ---------------------------------------------------------
    # 13. Process refund.processed webhook
    # ---------------------------------------------------------
    refund_payload = {
        "event": "refund.processed",
        "payload": {
            "refund": {
                "entity": {
                    "id": "rfnd_e2e_1",
                    "payment_id": "pay_e2e_1",
                    "amount": 50000,
                    "currency": "INR",
                    "status": "processed",
                    "speed_processed": "normal",
                }
            }
        },
    }
    refund_body = json.dumps(refund_payload).encode("utf-8")
    refund_signature = hmac.new(
        b"test_webhook_secret",
        refund_body,
        hashlib.sha256,
    ).hexdigest()

    webhook_resp = client.post(
        "/webhooks/razorpay",
        content=refund_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": refund_signature,
            "x-razorpay-event-id": "evt_e2e_refund_processed",
        },
    )
    assert webhook_resp.status_code == 200
    assert process_pending_webhook_events(db_session)["processed"] == 1

    # ---------------------------------------------------------
    # 14. Verify final state
    # ---------------------------------------------------------
    db_session.expire_all()
    refund = db_session.get(Refund, refund_id)
    payment = db_session.get(Payment, payment_id)
    order = db_session.get(Order, order_id)

    assert refund.status == "processed"
    assert payment.status == "partially_refunded"
    assert order.payment_status == "partially_refunded"
    # A refund must not change the operational order lifecycle.
    assert order.status == "delivered"


def test_list_business_returns_pagination_filtering_and_sorting(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    order_1, _, si_1 = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=3
    )
    order_2, _, si_2 = _seed_shipment_with_item(
        db_session, business, store, shipment_status="delivered", quantity=3
    )

    r1 = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order_1.id,
        return_data=ReturnCreate(
            reason="Reason 1",
            items=[ReturnItemCreate(shipment_item_id=si_1.id, quantity=1)],
        ),
    )
    r2 = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order_1.id,
        return_data=ReturnCreate(
            reason="Reason 2",
            items=[ReturnItemCreate(shipment_item_id=si_1.id, quantity=1)],
        ),
    )
    r3 = create_return(
        db=db_session,
        business_id=business.id,
        order_id=order_2.id,
        return_data=ReturnCreate(
            reason="Reason 3",
            items=[ReturnItemCreate(shipment_item_id=si_2.id, quantity=1)],
        ),
    )
    approve_return(
        db=db_session,
        business_id=business.id,
        return_id=r2.id,
        approval_data=ReturnApproval(decision_notes="Approved"),
    )

    # Pagination
    resp = client.get(
        f"/businesses/{business.id}/returns?page=1&page_size=2",
        headers=auth_headers(owner),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3
    assert body["total_pages"] == 2
    assert len(body["items"]) == 2

    # Filter by status=approved & order_id
    filt = client.get(
        f"/businesses/{business.id}/returns?status=approved&order_id={order_1.id}",
        headers=auth_headers(owner),
    )
    assert filt.status_code == 200
    assert filt.json()["total"] == 1
    assert filt.json()["items"][0]["id"] == str(r2.id)

    # Sort by status asc
    sorted_resp = client.get(
        f"/businesses/{business.id}/returns?sort_by=status&sort_order=asc",
        headers=auth_headers(owner),
    )
    assert sorted_resp.status_code == 200
    assert [i["status"] for i in sorted_resp.json()["items"]] == [
        "approved",
        "requested",
        "requested",
    ]
