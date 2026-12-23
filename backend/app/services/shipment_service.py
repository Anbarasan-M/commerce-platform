import logging
import uuid

from sqlalchemy import select, func
from sqlalchemy.orm import Session, selectinload

from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.seller_order import SellerOrder
from app.models.shipment import (
    Shipment,
    ShipmentItem,
    ShipmentTrackingEvent,
)

from app.schemas.shipment import ShipmentCreate

from datetime import datetime, timezone

from app.services.business_notifications import (
    notify_shipment_delivered_in_tx,
    notify_shipment_dispatched_in_tx,
)
from app.services.inventory_reservation_service import consume_inventory_for_order_item
from app.services.marketplace_order_service import recalculate_marketplace_order_status
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)


SHIPMENT_SORT_COLUMNS = {
    "created_at": Shipment.created_at,
    "status": Shipment.status,
    "shipped_at": Shipment.shipped_at,
}


class ShipmentStateConflictError(ValueError):
    """Raised when a shipment cannot be cancelled or transitioned in its current state."""



SHIPMENT_STATUS_TRANSITIONS = {
    "pending": {"ready_to_ship", "cancelled"},
    "ready_to_ship": {"shipped", "cancelled"},
    "shipped": {"in_transit"},
    "in_transit": {"out_for_delivery"},
    "out_for_delivery": {"delivered", "delivery_failed"},
    "delivery_failed": {"out_for_delivery", "returned"},
    "delivered": set(),
    "returned": set(),
    "cancelled": set(),
}


def generate_shipment_number():
    return f"SHP-{uuid.uuid4().hex[:12].upper()}"


def create_shipment(
    db: Session,
    business_id: uuid.UUID,
    order_id: uuid.UUID,
    shipment_data: ShipmentCreate,
):
    try:
        # 1. Resolve SellerOrder (supports either SellerOrder.id or legacy Order.id).
        so_hint = db.execute(
            select(SellerOrder.id, SellerOrder.marketplace_order_id).where(
                SellerOrder.business_id == business_id,
                (SellerOrder.id == order_id)
                | (SellerOrder.marketplace_order_id == order_id),
            )
        ).one_or_none()

        order = None
        seller_order = None
        if so_hint is not None:
            order = db.execute(
                select(Order)
                .where(Order.id == so_hint.marketplace_order_id)
                .with_for_update()
            ).scalar_one_or_none()
            seller_order = db.execute(
                select(SellerOrder)
                .where(SellerOrder.id == so_hint.id)
                .with_for_update()
            ).scalar_one_or_none()
        else:
            order = db.execute(
                select(Order)
                .where(
                    Order.id == order_id,
                    Order.business_id == business_id,
                )
                .with_for_update()
            ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        # 2. Validate fulfillment status.
        current_fulfillment_status = (
            seller_order.status if seller_order is not None else order.status
        )
        if current_fulfillment_status not in {"processing", "partially_shipped"}:
            raise ValueError(
                "Shipments can only be created for orders "
                "in processing status"
            )

        # 3. Prevent duplicate order items in the request.
        requested_item_ids = [
            item.order_item_id
            for item in shipment_data.items
        ]

        if len(requested_item_ids) != len(set(requested_item_ids)):
            raise ValueError(
                "Duplicate order items are not allowed"
            )

        # 4. Fetch and lock order items.
        item_scope = (
            OrderItem.seller_order_id == seller_order.id
            if seller_order is not None
            else OrderItem.order_id == order.id
        )
        order_items = db.execute(
            select(OrderItem)
            .where(
                item_scope,
                OrderItem.id.in_(requested_item_ids),
            )
            .with_for_update()
        ).scalars().all()

        if len(order_items) != len(requested_item_ids):
            raise ValueError(
                "One or more order items do not belong to this order"
            )

        order_items_by_id = {
            item.id: item
            for item in order_items
        }

        # 5. Validate quantities against previous shipments.
        for requested_item in shipment_data.items:

            order_item = order_items_by_id[
                requested_item.order_item_id
            ]

            already_allocated = db.execute(
                select(
                    func.coalesce(
                        func.sum(ShipmentItem.quantity),
                        0,
                    )
                )
                .join(
                    Shipment,
                    Shipment.id == ShipmentItem.shipment_id,
                )
                .where(
                    ShipmentItem.order_item_id == order_item.id,
                    Shipment.status != "cancelled",
                )
            ).scalar_one()

            remaining_quantity = (
                order_item.quantity - already_allocated
            )

            if requested_item.quantity > remaining_quantity:
                raise ValueError(
                    f"Cannot allocate {requested_item.quantity} "
                    f"units of {order_item.product_name}. "
                    f"Only {remaining_quantity} units remain."
                )

        # 6. Create shipment.
        shipment = Shipment(
            business_id=business_id,
            order_id=order.id,
            seller_order_id=seller_order.id if seller_order is not None else None,
            shipment_number=generate_shipment_number(),
            carrier=shipment_data.carrier,
            shipping_method=shipment_data.shipping_method,
            tracking_number=shipment_data.tracking_number,
            status="pending",
            shipping_address=order.shipping_address,
            estimated_delivery_at=(
                shipment_data.estimated_delivery_at
            ),
        )

        db.add(shipment)
        db.flush()

        # 7. Create shipment items.
        for requested_item in shipment_data.items:

            shipment_item = ShipmentItem(
                shipment_id=shipment.id,
                order_item_id=requested_item.order_item_id,
                quantity=requested_item.quantity,
            )

            db.add(shipment_item)

        # 8. Create initial tracking event.
        tracking_event = ShipmentTrackingEvent(
            shipment_id=shipment.id,
            status="pending",
            description="Shipment created",
        )

        db.add(tracking_event)

        # 9. Commit everything together.
        db.commit()

        db.refresh(shipment)

        return shipment

    except Exception:
        db.rollback()
        raise
    
    
def update_shipment_status(
    db: Session,
    business_id: uuid.UUID,
    shipment_id: uuid.UUID,
    new_status: str,
    description: str | None = None,
    location: str | None = None,
):
    try:
        # 1. Find shipment to identify its order.
        shipment = db.execute(
            select(Shipment).where(
                Shipment.id == shipment_id,
                Shipment.business_id == business_id,
            )
        ).scalar_one_or_none()

        if not shipment:
            raise ValueError("Shipment not found")

        # 2. Lock in canonical order: Order -> SellerOrder -> Shipment.
        order = db.execute(
            select(Order)
            .where(Order.id == shipment.order_id)
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        seller_order = None
        if shipment.seller_order_id is not None:
            seller_order = db.execute(
                select(SellerOrder)
                .where(
                    SellerOrder.id == shipment.seller_order_id,
                    SellerOrder.business_id == business_id,
                )
                .with_for_update()
            ).scalar_one_or_none()

        # 3. Lock and reload shipment.
        shipment = db.execute(
            select(Shipment)
            .where(Shipment.id == shipment_id)
            .with_for_update()
        ).scalar_one_or_none()

        current_status = shipment.status

        allowed_statuses = SHIPMENT_STATUS_TRANSITIONS.get(
            current_status,
            set(),
        )

        if new_status not in allowed_statuses:
            raise ValueError(
                f"Cannot change shipment status from "
                f"{current_status} to {new_status}"
            )

        # 4. Handle inventory when shipment leaves the warehouse (idempotent guard).
        if new_status == "shipped":
            if shipment.inventory_consumed:
                raise ValueError("Inventory already consumed for this shipment")

            shipment_items = db.execute(
                select(ShipmentItem)
                .where(ShipmentItem.shipment_id == shipment.id)
                .order_by(ShipmentItem.order_item_id)
            ).scalars().all()

            if not shipment_items:
                raise ValueError("Shipment contains no items")

            # Retrieve corresponding order items.
            order_item_ids = [
                item.order_item_id for item in shipment_items
            ]

            order_items = db.execute(
                select(OrderItem)
                .where(OrderItem.id.in_(order_item_ids))
            ).scalars().all()

            order_items_by_id = {
                item.id: item for item in order_items
            }

            for shipment_item in shipment_items:
                order_item = order_items_by_id.get(
                    shipment_item.order_item_id
                )
                if not order_item or order_item.order_id != order.id:
                    raise ValueError(
                        "Invalid order item in shipment"
                    )
                if order_item.variant_id is None:
                    raise ValueError(
                        f"Product variant unavailable for {order_item.product_name}"
                    )

            # Batch-lock all Inventory rows in canonical ascending variant_id order.
            sorted_variant_ids = sorted(
                {order_items_by_id[si.order_item_id].variant_id for si in shipment_items}
            )
            db.execute(
                select(Inventory)
                .where(Inventory.variant_id.in_(sorted_variant_ids))
                .order_by(Inventory.variant_id.asc())
                .with_for_update()
            ).scalars().all()

            ordered_shipment_items = sorted(
                shipment_items,
                key=lambda si: (
                    order_items_by_id[si.order_item_id].variant_id,
                    si.order_item_id,
                ),
            )

            for shipment_item in ordered_shipment_items:
                order_item = order_items_by_id[shipment_item.order_item_id]

                consume_inventory_for_order_item(
                    db,
                    order_item=order_item,
                    quantity_to_consume=shipment_item.quantity,
                    reason=f"Shipment {shipment.shipment_number} shipped",
                )

            shipment.inventory_consumed = True

            shipment.shipped_at = datetime.now(timezone.utc)

        # 5. Update delivery timestamp.
        if new_status == "delivered":
            shipment.delivered_at = datetime.now(timezone.utc)

        # 6. Update shipment status.
        shipment.status = new_status

        # 7. Record tracking event.
        db.add(
            ShipmentTrackingEvent(
                shipment_id=shipment.id,
                status=new_status,
                description=description,
                location=location,
            )
        )

        # 8. Update seller_order / order fulfillment status.
        if seller_order is not None:
            db.flush()
            so_items = db.execute(
                select(OrderItem).where(OrderItem.seller_order_id == seller_order.id)
            ).scalars().all()

            if new_status == "shipped":
                all_shipped = True
                for oi in so_items:
                    shipped_qty = db.execute(
                        select(func.coalesce(func.sum(ShipmentItem.quantity), 0))
                        .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
                        .where(
                            ShipmentItem.order_item_id == oi.id,
                            Shipment.status.in_(
                                ("shipped", "in_transit", "out_for_delivery", "delivered")
                            ),
                        )
                    ).scalar_one()
                    if shipped_qty < oi.quantity:
                        all_shipped = False
                        break
                seller_order.status = "shipped" if all_shipped else "partially_shipped"
                recalculate_marketplace_order_status(db, order)

            elif new_status == "delivered":
                all_delivered = True
                for oi in so_items:
                    delivered_qty = db.execute(
                        select(func.coalesce(func.sum(ShipmentItem.quantity), 0))
                        .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
                        .where(
                            ShipmentItem.order_item_id == oi.id,
                            Shipment.status == "delivered",
                        )
                    ).scalar_one()
                    if delivered_qty < oi.quantity:
                        all_delivered = False
                        break
                if all_delivered:
                    seller_order.status = "delivered"
                    recalculate_marketplace_order_status(db, order)
        else:
            # Legacy order status update
            if new_status == "delivered" and order.status == "shipped":
                db.flush()

                order_items = db.execute(
                    select(OrderItem).where(
                        OrderItem.order_id == order.id
                    )
                ).scalars().all()

                all_delivered = True

                for order_item in order_items:
                    delivered_quantity = db.execute(
                        select(
                            func.coalesce(
                                func.sum(ShipmentItem.quantity),
                                0,
                            )
                        )
                        .join(
                            Shipment,
                            Shipment.id == ShipmentItem.shipment_id,
                        )
                        .where(
                            ShipmentItem.order_item_id == order_item.id,
                            Shipment.order_id == order.id,
                            Shipment.status == "delivered",
                        )
                    ).scalar_one()

                    if delivered_quantity < order_item.quantity:
                        all_delivered = False
                        break

                if all_delivered:
                    order.status = "delivered"

            if new_status == "shipped":

                order_items = db.execute(
                    select(OrderItem)
                    .where(OrderItem.order_id == order.id)
                ).scalars().all()

                all_shipped = True

                for order_item in order_items:

                    shipped_quantity = db.execute(
                        select(
                            func.coalesce(
                                func.sum(ShipmentItem.quantity),
                                0,
                            )
                        )
                        .join(
                            Shipment,
                            Shipment.id == ShipmentItem.shipment_id,
                        )
                        .where(
                            ShipmentItem.order_item_id == order_item.id,
                            Shipment.status != "cancelled",
                        )
                    ).scalar_one()

                    if shipped_quantity < order_item.quantity:
                        all_shipped = False
                        break

                if all_shipped:
                    order.status = "shipped"

        if current_status != new_status:
            if new_status == "shipped":
                notify_shipment_dispatched_in_tx(db, order, shipment)
            elif new_status == "delivered":
                notify_shipment_delivered_in_tx(db, order, shipment)

        db.commit()

        db.refresh(shipment)

        return shipment

    except Exception:
        db.rollback()
        raise



def get_order_shipments(
    db: Session,
    business_id: uuid.UUID,
    order_id: uuid.UUID,
):
    # Support both marketplace orders (parent Order.id or child SellerOrder.id) and legacy single-business orders.
    so = db.execute(
        select(SellerOrder).where(
            SellerOrder.business_id == business_id,
            (SellerOrder.id == order_id)
            | (SellerOrder.marketplace_order_id == order_id),
        )
    ).scalar_one_or_none()

    if so is not None:
        return (
            db.execute(
                select(Shipment)
                .where(
                    Shipment.seller_order_id == so.id,
                    Shipment.business_id == business_id,
                )
                .options(selectinload(Shipment.items))
                .order_by(Shipment.created_at.desc(), Shipment.id.desc())
            )
            .scalars()
            .all()
        )

    order = db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id == business_id,
        )
    ).scalar_one_or_none()

    if not order:
        raise ValueError("Order not found")

    shipments = db.execute(
        select(Shipment)
        .where(
            Shipment.order_id == order_id,
            Shipment.business_id == business_id,
        )
        .options(
            selectinload(Shipment.items)
        )
        .order_by(Shipment.created_at.desc(), Shipment.id.desc())
    ).scalars().all()

    return shipments


def get_shipment_by_id(
    db: Session,
    business_id: uuid.UUID,
    shipment_id: uuid.UUID,
):
    shipment = db.execute(
        select(Shipment)
        .where(
            Shipment.id == shipment_id,
            Shipment.business_id == business_id,
        )
        .options(
            selectinload(Shipment.items),
            selectinload(Shipment.tracking_events),
        )
    ).scalar_one_or_none()

    if not shipment:
        raise ValueError("Shipment not found")

    return shipment


def get_shipment_tracking(
    db: Session,
    business_id: uuid.UUID,
    shipment_id: uuid.UUID,
):
    shipment = db.execute(
        select(Shipment).where(
            Shipment.id == shipment_id,
            Shipment.business_id == business_id,
        )
    ).scalar_one_or_none()

    if not shipment:
        raise ValueError("Shipment not found")

    tracking_events = db.execute(
        select(ShipmentTrackingEvent)
        .where(
            ShipmentTrackingEvent.shipment_id == shipment_id
        )
        .order_by(
            ShipmentTrackingEvent.event_time.asc()
        )
    ).scalars().all()

    return tracking_events



def cancel_shipment(
    db: Session,
    business_id: uuid.UUID,
    shipment_id: uuid.UUID,
    reason: str,
):
    """
    Idempotently cancel an unshipped shipment owned by the seller.

    Canonical lock order: Order -> SellerOrder -> Shipment.
    Rejects cancellation after dispatch/consumption so inventory is never silently restored.
    """
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 3:
        raise ValueError("Cancellation reason must be at least 3 characters")

    try:
        hint = db.execute(
            select(
                Shipment.id,
                Shipment.order_id,
                Shipment.seller_order_id,
            ).where(
                Shipment.id == shipment_id,
                Shipment.business_id == business_id,
            )
        ).one_or_none()
        if hint is None:
            raise ValueError("Shipment not found")

        db.execute(
            select(Order)
            .where(Order.id == hint.order_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

        if hint.seller_order_id is not None:
            db.execute(
                select(SellerOrder)
                .where(
                    SellerOrder.id == hint.seller_order_id,
                    SellerOrder.business_id == business_id,
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            ).scalar_one_or_none()

        shipment = db.execute(
            select(Shipment)
            .where(
                Shipment.id == shipment_id,
                Shipment.business_id == business_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not shipment:
            raise ValueError("Shipment not found")

        # Repeated cancellation is safe and idempotent.
        if shipment.status == "cancelled":
            return shipment

        if shipment.inventory_consumed:
            raise ShipmentStateConflictError(
                "Cannot cancel a shipment whose inventory has already been consumed"
            )

        # Only unshipped shipments can be cancelled.
        if shipment.status not in {"pending", "ready_to_ship"}:
            raise ShipmentStateConflictError(
                "Only pending or ready-to-ship shipments can be cancelled"
            )

        shipment.status = "cancelled"

        # Record tracking event.
        db.add(
            ShipmentTrackingEvent(
                shipment_id=shipment.id,
                status="cancelled",
                description=clean_reason,
            )
        )

        db.commit()
        db.refresh(shipment)

        logging.getLogger(__name__).info(
            "Shipment cancelled",
            extra={
                "business_id": str(business_id),
                "order_id": str(shipment.order_id),
                "shipment_id": str(shipment.id),
            },
        )

        return shipment

    except Exception:
        db.rollback()
        raise


def get_business_shipments(
    db: Session,
    business_id: uuid.UUID,
    page: int = 1,
    page_size: int = 10,
    status: str | None = None,
    order_id: uuid.UUID | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    stmt = (
        select(Shipment)
        .where(Shipment.business_id == business_id)
        .options(selectinload(Shipment.items))
    )

    if status:
        stmt = stmt.where(Shipment.status == status)

    if order_id:
        stmt = stmt.where(Shipment.order_id == order_id)

    stmt = apply_sorting(
        stmt, Shipment, SHIPMENT_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)
