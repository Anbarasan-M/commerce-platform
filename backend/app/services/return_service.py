import uuid
from datetime import datetime, timezone

from sqlalchemy import select, func
from sqlalchemy.orm import Session, selectinload

from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.shipment import Shipment, ShipmentItem
from app.models.returns import Return, ReturnItem, ReturnTrackingEvent
from app.schemas.returns import ReturnCreate, ReturnApproval, ReturnInspection
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)


RETURN_SORT_COLUMNS = {
    "created_at": Return.created_at,
    "requested_at": Return.requested_at,
    "status": Return.status,
}


RETURN_STATUS_TRANSITIONS = {
    "requested": {"approved", "rejected", "cancelled"},
    "approved": {"pickup_scheduled", "cancelled"},
    "pickup_scheduled": {"picked_up"},
    "picked_up": {"received"},
    "received": {"inspected"},
    "inspected": {"completed"},
    "completed": set(),
    "rejected": set(),
    "cancelled": set(),
}


def generate_return_number():
    return f"RET-{uuid.uuid4().hex[:12].upper()}"


def create_return(
    db: Session,
    business_id: uuid.UUID,
    order_id: uuid.UUID,
    return_data: ReturnCreate,
):
    try:
        # 1. Lock order to serialize return requests belonging to the same order.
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

        # 2. Prevent duplicate shipment items in request.
        requested_ids = [
            item.shipment_item_id
            for item in return_data.items
        ]

        if len(requested_ids) != len(set(requested_ids)):
            raise ValueError("Duplicate shipment items are not allowed")

        # 3. Lock shipment items and retrieve their shipments.
        rows = db.execute(
            select(ShipmentItem, Shipment)
            .join(
                Shipment,
                Shipment.id == ShipmentItem.shipment_id,
            )
            .where(
                ShipmentItem.id.in_(requested_ids),
                Shipment.order_id == order.id,
                Shipment.business_id == business_id,
            )
            .with_for_update()
        ).all()

        if len(rows) != len(requested_ids):
            raise ValueError(
                "One or more shipment items do not belong to this order"
            )

        shipment_items_by_id = {}
        for shipment_item, shipment in rows:
            if shipment.status != "delivered":
                raise ValueError(
                    "Only delivered shipment items can be returned"
                )
            shipment_items_by_id[shipment_item.id] = shipment_item

        # 4. Validate requested quantities against already returned/active quantities.
        for requested_item in return_data.items:
            shipment_item = shipment_items_by_id[
                requested_item.shipment_item_id
            ]

            already_returned = db.execute(
                select(
                    func.coalesce(
                        func.sum(ReturnItem.quantity),
                        0,
                    )
                )
                .join(
                    Return,
                    Return.id == ReturnItem.return_id,
                )
                .where(
                    ReturnItem.shipment_item_id == shipment_item.id,
                    Return.status.notin_(["rejected", "cancelled"]),
                )
            ).scalar_one()

            remaining_returnable = shipment_item.quantity - already_returned

            if requested_item.quantity > remaining_returnable:
                raise ValueError(
                    f"Cannot return {requested_item.quantity} units. "
                    f"Only {remaining_returnable} units remain eligible for return."
                )

        # 5. Create return request.
        return_request = Return(
            business_id=business_id,
            order_id=order.id,
            return_number=generate_return_number(),
            status="requested",
            reason=return_data.reason,
        )
        db.add(return_request)
        db.flush()

        # 6. Create return items.
        for requested_item in return_data.items:
            db.add(
                ReturnItem(
                    return_id=return_request.id,
                    shipment_item_id=requested_item.shipment_item_id,
                    quantity=requested_item.quantity,
                )
            )

        # 7. Create initial tracking event.
        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="requested",
                description="Return requested",
            )
        )

        db.commit()

        return get_return_by_id(
            db,
            business_id,
            return_request.id,
        )

    except Exception:
        db.rollback()
        raise


def approve_return(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    approval_data: ReturnApproval,
):
    try:
        return_request = db.execute(
            select(Return)
            .where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not return_request:
            raise ValueError("Return request not found")

        if return_request.status != "requested":
            raise ValueError(
                "Only requested returns can be approved"
            )

        return_request.status = "approved"
        return_request.approved_at = datetime.now(timezone.utc)
        return_request.decision_notes = approval_data.decision_notes

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="approved",
                description=(
                    approval_data.decision_notes
                    or "Return request approved"
                ),
            )
        )

        db.commit()

        return get_return_by_id(
            db,
            business_id,
            return_request.id,
        )

    except Exception:
        db.rollback()
        raise


def get_return_by_id(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
):
    return_request = db.execute(
        select(Return)
        .where(
            Return.id == return_id,
            Return.business_id == business_id,
        )
        .options(
            selectinload(Return.items),
            selectinload(Return.tracking_events),
        )
    ).scalar_one_or_none()

    if not return_request:
        raise ValueError("Return request not found")

    return return_request


def inspect_return(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    inspection_data: ReturnInspection,
):
    try:
        # 1. Find return to identify its order.
        return_request = db.execute(
            select(Return).where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
        ).scalar_one_or_none()

        if not return_request:
            raise ValueError("Return request not found")

        # 2. Lock order to serialize inventory-related
        # return operations for this order.
        order = db.execute(
            select(Order)
            .where(
                Order.id == return_request.order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        # 3. Lock return with items.
        return_request = db.execute(
            select(Return)
            .where(Return.id == return_id)
            .options(selectinload(Return.items))
            .with_for_update()
        ).scalar_one()

        if return_request.status != "received":
            raise ValueError("Only received returns can be inspected")

        # 4. Validate that every return item is inspected once.
        existing_items = {item.id: item for item in return_request.items}
        requested_ids = [item.return_item_id for item in inspection_data.items]
        if len(requested_ids) != len(set(requested_ids)):
            raise ValueError("Duplicate return items in inspection request")
        if set(requested_ids) != set(existing_items.keys()):
            raise ValueError("Inspection must include every return item")

        # 5. Validate conditions and restock quantities, then apply updates.
        for item_data in inspection_data.items:
            return_item = existing_items[item_data.return_item_id]

            if item_data.restock_quantity > return_item.quantity:
                raise ValueError(
                    "Restock quantity cannot exceed returned quantity"
                )
            if item_data.item_condition != "good" and item_data.restock_quantity > 0:
                raise ValueError(
                    "Only good-condition items can be restocked"
                )

            return_item.item_condition = item_data.item_condition
            return_item.restock_quantity = item_data.restock_quantity
            return_item.inspection_notes = item_data.inspection_notes

        return_request.status = "inspected"

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="inspected",
                description=inspection_data.notes or "Return inspected",
            )
        )

        db.commit()
        return get_return_by_id(db, business_id, return_request.id)
    except Exception:
        db.rollback()
        raise


def complete_return(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
):
    try:
        # 1. Find return.
        return_request = db.execute(
            select(Return).where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
        ).scalar_one_or_none()

        if not return_request:
            raise ValueError("Return request not found")

        # 2. Lock order.
        order = db.execute(
            select(Order)
            .where(
                Order.id == return_request.order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        # 3. Lock return with items.
        return_request = db.execute(
            select(Return)
            .where(Return.id == return_id)
            .options(selectinload(Return.items))
            .with_for_update()
        ).scalar_one()

        if return_request.status != "inspected":
            raise ValueError("Only inspected returns can be completed")

        # 4. Restock eligible items in deterministic order.
        for return_item in sorted(return_request.items, key=lambda i: i.id):
            if return_item.restock_quantity <= 0:
                continue

            if return_item.item_condition != "good":
                raise ValueError("Only good-condition items can be restocked")

            shipment_item = db.execute(
                select(ShipmentItem).where(
                    ShipmentItem.id == return_item.shipment_item_id
                )
            ).scalar_one_or_none()
            if not shipment_item:
                raise ValueError("Shipment item not found")

            order_item = db.execute(
                select(OrderItem).where(
                    OrderItem.id == shipment_item.order_item_id,
                    OrderItem.order_id == order.id,
                )
            ).scalar_one_or_none()
            if not order_item:
                raise ValueError("Order item not found")

            if order_item.variant_id is None:
                raise ValueError(
                    "Cannot restock deleted product variant"
                )

            inventory = db.execute(
                select(Inventory)
                .where(Inventory.variant_id == order_item.variant_id)
                .with_for_update()
            ).scalar_one_or_none()
            if not inventory:
                raise ValueError("Inventory record not found for variant")

            inventory.quantity_on_hand += return_item.restock_quantity
            db.add(
                InventoryMovement(
                    inventory_id=inventory.id,
                    movement_type="return",
                    quantity_change=return_item.restock_quantity,
                    quantity_after=inventory.quantity_on_hand,
                    reason=f"Return {return_request.return_number} restocked",
                )
            )

        return_request.status = "completed"
        return_request.completed_at = datetime.now(timezone.utc)

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="completed",
                description="Return completed",
            )
        )

        db.commit()
        return get_return_by_id(db, business_id, return_request.id)
    except Exception:
        db.rollback()
        raise


def update_return_status(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    new_status: str,
    description: str | None = None,
    location: str | None = None,
):
    try:
        # 1. Lock return.
        return_request = db.execute(
            select(Return)
            .where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not return_request:
            raise ValueError("Return request not found")

        # 2. Validate transition.
        current_status = return_request.status
        allowed = RETURN_STATUS_TRANSITIONS.get(
            current_status,
            set(),
        )
        if new_status not in allowed:
            raise ValueError(
                f"Cannot change return status from "
                f"{current_status} to {new_status}"
            )

        # 3. Update timestamps.
        now = datetime.now(timezone.utc)
        if new_status == "received":
            return_request.received_at = now

        # 4. Update status.
        return_request.status = new_status

        # 5. Record tracking event.
        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status=new_status,
                description=(
                    description or f"Return status updated to {new_status}"
                ),
                location=location,
            )
        )

        db.commit()
        return get_return_by_id(
            db,
            business_id,
            return_id,
        )
    except Exception:
        db.rollback()
        raise


def get_business_returns(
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
        select(Return)
        .where(Return.business_id == business_id)
        .options(selectinload(Return.items))
    )

    if status:
        stmt = stmt.where(Return.status == status)

    if order_id:
        stmt = stmt.where(Return.order_id == order_id)

    stmt = apply_sorting(
        stmt, Return, RETURN_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)
