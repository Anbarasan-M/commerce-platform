from datetime import datetime, timezone
import uuid
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.returns import Return, ReturnItem, ReturnTrackingEvent
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.schemas.returns import ReturnApproval, ReturnCreate, ReturnInspection
from app.services.return_policy_service import check_order_item_return_window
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

# Active and completed statuses reserve/consume delivered returnable quantities.
# Rejected and cancelled returns release their quantities back to eligible pool.
ACTIVE_RETURN_QUANTITY_STATUSES = (
    "requested",
    "approved",
    "pickup_scheduled",
    "picked_up",
    "received",
    "inspected",
    "completed",
)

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


def generate_return_number() -> str:
    return f"RET-{uuid.uuid4().hex[:12].upper()}"


def _load_return_detail(
    db: Session,
    *,
    return_id: UUID,
    business_id: UUID | None = None,
) -> Return:
    stmt = (
        select(Return)
        .where(Return.id == return_id)
        .options(
            selectinload(Return.items),
            selectinload(Return.tracking_events),
        )
    )
    if business_id is not None:
        stmt = stmt.where(Return.business_id == business_id)

    ret = db.execute(stmt).scalar_one_or_none()
    if not ret:
        raise ValueError("Return request not found")
    return ret


def _resolve_return_hint(
    db: Session,
    *,
    return_id: UUID,
    business_id: UUID | None = None,
    order_id: UUID | None = None,
) -> tuple[UUID, UUID, UUID | None]:
    stmt = select(Return.id, Return.order_id, Return.seller_order_id).where(
        Return.id == return_id
    )
    if business_id is not None:
        stmt = stmt.where(Return.business_id == business_id)
    if order_id is not None:
        stmt = stmt.where(Return.order_id == order_id)

    row = db.execute(stmt).one_or_none()
    if row is None:
        raise ValueError("Return request not found")
    return row.id, row.order_id, row.seller_order_id


def _lock_return_hierarchy(
    db: Session,
    *,
    order_id: UUID,
    seller_order_id: UUID | None,
    return_id: UUID | None = None,
    expected_business_id: UUID | None = None,
    expected_customer_id: UUID | None = None,
    require_marketplace_order: bool = False,
    require_legacy_order: bool = False,
    lock_active_sibling_returns: bool = False,
    load_items: bool = False,
) -> tuple[Order, SellerOrder | None, Return | None]:
    """
    Acquire row locks in strict canonical order:
      Order -> SellerOrder (id ASC, if present) -> Return (id ASC).

    Uses populate_existing=True on every FOR UPDATE query so PostgreSQL
    transactions always see fresh post-lock state. Does not lock Shipment or
    ShipmentItem rows because Order/SellerOrder locks already serialize against
    shipment creation/status transitions and delivered shipments are terminal.
    """
    order = (
        db.execute(
            select(Order)
            .where(Order.id == order_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalar_one_or_none()
    )
    if not order:
        raise ValueError("Order not found")

    if require_marketplace_order and order.business_id is not None:
        raise ValueError("Order not found")
    if require_legacy_order and order.business_id is None:
        raise ValueError("Marketplace returns must be requested by the customer")

    if expected_customer_id is not None and order.customer_id != expected_customer_id:
        raise ValueError("Order not found")

    if expected_business_id is not None and order.business_id is not None:
        if order.business_id != expected_business_id:
            raise ValueError("Order not found")

    seller_order: SellerOrder | None = None
    if seller_order_id is not None:
        so_stmt = select(SellerOrder).where(
            SellerOrder.id == seller_order_id,
            SellerOrder.marketplace_order_id == order.id,
        )
        if expected_business_id is not None:
            so_stmt = so_stmt.where(SellerOrder.business_id == expected_business_id)
        seller_order = (
            db.execute(
                so_stmt.order_by(SellerOrder.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalar_one_or_none()
        )
        if not seller_order:
            raise ValueError("Seller order not found")
    elif order.business_id is None:
        raise ValueError("Marketplace return requires a valid seller order")

    locked_return: Return | None = None
    if return_id is not None:
        ret_stmt = select(Return).where(
            Return.id == return_id,
            Return.order_id == order.id,
        )
        if seller_order_id is None:
            ret_stmt = ret_stmt.where(Return.seller_order_id.is_(None))
        else:
            ret_stmt = ret_stmt.where(Return.seller_order_id == seller_order_id)
        if expected_business_id is not None:
            ret_stmt = ret_stmt.where(Return.business_id == expected_business_id)
        if load_items:
            ret_stmt = ret_stmt.options(selectinload(Return.items))

        locked_return = db.execute(
            ret_stmt.order_by(Return.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not locked_return:
            raise ValueError("Return request not found")
    elif lock_active_sibling_returns:
        sibling_stmt = (
            select(Return)
            .where(Return.status.in_(ACTIVE_RETURN_QUANTITY_STATUSES))
            .order_by(Return.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if seller_order is not None:
            sibling_stmt = sibling_stmt.where(Return.seller_order_id == seller_order.id)
        else:
            sibling_stmt = sibling_stmt.where(Return.order_id == order.id)
        db.execute(sibling_stmt).scalars().all()

    return order, seller_order, locked_return


def _create_return_locked(
    db: Session,
    *,
    order: Order,
    seller_order: SellerOrder | None,
    business_id: UUID,
    return_data: ReturnCreate,
    requested_by_user_id: UUID | None,
    require_paid_order: bool,
) -> Return:
    if order.status == "cancelled" or (
        seller_order is not None and seller_order.status == "cancelled"
    ):
        raise ValueError("Cancelled orders cannot be returned")

    if require_paid_order and order.payment_status != "paid":
        raise ValueError("Only paid marketplace orders can be returned")

    requested_ids = [item.shipment_item_id for item in return_data.items]
    if len(requested_ids) != len(set(requested_ids)):
        raise ValueError("Duplicate shipment items are not allowed")

    # Read-only lookup of ShipmentItems/Shipments/OrderItems under Order/SellerOrder locks.
    item_stmt = (
        select(ShipmentItem, Shipment, OrderItem)
        .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
        .join(OrderItem, OrderItem.id == ShipmentItem.order_item_id)
        .where(
            ShipmentItem.id.in_(requested_ids),
            Shipment.order_id == order.id,
            Shipment.business_id == business_id,
            OrderItem.order_id == order.id,
        )
    )
    if seller_order is not None:
        item_stmt = item_stmt.where(
            Shipment.seller_order_id == seller_order.id,
            OrderItem.seller_order_id == seller_order.id,
        )

    rows = db.execute(item_stmt).all()
    if len(rows) != len(requested_ids):
        msg = (
            "One or more shipment items do not belong to this seller order"
            if seller_order is not None
            else "One or more shipment items do not belong to this order"
        )
        raise ValueError(msg)

    shipment_items_by_id: dict[UUID, ShipmentItem] = {}
    for shipment_item, shipment, order_item in rows:
        if shipment.status != "delivered":
            raise ValueError("Only delivered shipment items can be returned")
        check_order_item_return_window(
            order_item=order_item,
            delivered_at=shipment.delivered_at,
        )
        shipment_items_by_id[shipment_item.id] = shipment_item

    for requested_item in return_data.items:
        shipment_item = shipment_items_by_id[requested_item.shipment_item_id]
        already_returned = db.execute(
            select(func.coalesce(func.sum(ReturnItem.quantity), 0))
            .join(Return, Return.id == ReturnItem.return_id)
            .where(
                ReturnItem.shipment_item_id == shipment_item.id,
                Return.status.in_(ACTIVE_RETURN_QUANTITY_STATUSES),
            )
        ).scalar_one()

        remaining_returnable = shipment_item.quantity - already_returned
        if requested_item.quantity > remaining_returnable:
            raise ValueError(
                f"Cannot return {requested_item.quantity} units. "
                f"Only {remaining_returnable} units remain eligible for return."
            )

    return_request = Return(
        business_id=business_id,
        order_id=order.id,
        seller_order_id=seller_order.id if seller_order is not None else None,
        requested_by_user_id=requested_by_user_id,
        return_number=generate_return_number(),
        status="requested",
        reason=return_data.reason,
    )
    db.add(return_request)
    db.flush()

    for requested_item in return_data.items:
        db.add(
            ReturnItem(
                return_id=return_request.id,
                shipment_item_id=requested_item.shipment_item_id,
                quantity=requested_item.quantity,
            )
        )

    db.add(
        ReturnTrackingEvent(
            return_id=return_request.id,
            status="requested",
            description="Return requested",
        )
    )

    db.commit()
    return _load_return_detail(db, return_id=return_request.id, business_id=business_id)


def create_return(
    db: Session,
    business_id: uuid.UUID,
    order_id: uuid.UUID,
    return_data: ReturnCreate,
):
    """Create a return on a legacy single-business order."""
    try:
        so_hint = db.execute(
            select(SellerOrder.id)
            .where(
                SellerOrder.marketplace_order_id == order_id,
                SellerOrder.business_id == business_id,
            )
        ).scalar_one_or_none()

        order, seller_order, _ = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=so_hint,
            expected_business_id=business_id,
            require_legacy_order=True,
            lock_active_sibling_returns=True,
        )

        # Preserve compatibility with direct legacy fixtures where shipments have seller_order_id=None
        # even if a 1:1 SellerOrder record exists on the order.
        if seller_order is not None:
            requested_ids = [item.shipment_item_id for item in return_data.items]
            linked_count = db.execute(
                select(func.count(ShipmentItem.id))
                .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
                .where(
                    ShipmentItem.id.in_(requested_ids),
                    Shipment.order_id == order.id,
                    Shipment.business_id == business_id,
                    Shipment.seller_order_id == seller_order.id,
                )
            ).scalar_one()
            if linked_count == 0:
                seller_order = None

        return _create_return_locked(
            db,
            order=order,
            seller_order=seller_order,
            business_id=business_id,
            return_data=return_data,
            requested_by_user_id=None,
            require_paid_order=False,
        )
    except Exception:
        db.rollback()
        raise


def create_marketplace_return(
    db: Session,
    *,
    order_id: UUID,
    seller_order_id: UUID,
    customer_id: UUID,
    requested_by_user_id: UUID,
    return_data: ReturnCreate,
) -> Return:
    """Create a customer return strictly attributed to one marketplace SellerOrder."""
    try:
        order, seller_order, _ = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            expected_customer_id=customer_id,
            require_marketplace_order=True,
            lock_active_sibling_returns=True,
        )
        assert seller_order is not None
        return _create_return_locked(
            db,
            order=order,
            seller_order=seller_order,
            business_id=seller_order.business_id,
            return_data=return_data,
            requested_by_user_id=requested_by_user_id,
            require_paid_order=True,
        )
    except Exception:
        db.rollback()
        raise


def _find_verified_guest_order(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
) -> Order:
    norm_number = (order_number or "").strip().upper()
    norm_email = (customer_email or "").strip().lower()
    if not norm_number or not norm_email:
        raise ValueError("Order not found")

    order = db.execute(
        select(Order).where(
            Order.order_number == norm_number,
            Order.customer_email == norm_email,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if not order:
        raise ValueError("Order not found")

    if order.customer_id is not None:
        raise ValueError(
            "Registered customer orders must use authenticated return endpoints"
        )
    return order


def create_guest_marketplace_return(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
    seller_order_id: UUID,
    return_data: ReturnCreate,
) -> Return:
    """Create a marketplace return for an unauthenticated guest order (customer_id IS NULL)."""
    try:
        order_hint = _find_verified_guest_order(
            db,
            order_number=order_number,
            customer_email=customer_email,
        )
        so_hint = db.execute(
            select(SellerOrder.id).where(
                SellerOrder.id == seller_order_id,
                SellerOrder.marketplace_order_id == order_hint.id,
            )
        ).scalar_one_or_none()
        if so_hint is None:
            raise ValueError("Seller order not found")

        order, seller_order, _ = _lock_return_hierarchy(
            db,
            order_id=order_hint.id,
            seller_order_id=so_hint,
            require_marketplace_order=True,
            lock_active_sibling_returns=True,
        )
        if order.customer_id is not None:
            raise ValueError(
                "Registered customer orders must use authenticated return endpoints"
            )
        if (
            order.order_number != order_number.strip().upper()
            or order.customer_email != customer_email.strip().lower()
        ):
            raise ValueError("Order not found")

        assert seller_order is not None
        return _create_return_locked(
            db,
            order=order,
            seller_order=seller_order,
            business_id=seller_order.business_id,
            return_data=return_data,
            requested_by_user_id=None,
            require_paid_order=True,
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
        _, order_id, seller_order_id = _resolve_return_hint(
            db, return_id=return_id, business_id=business_id
        )
        _, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_business_id=business_id,
        )
        assert return_request is not None

        if return_request.status != "requested":
            raise ValueError("Only requested returns can be approved")

        return_request.status = "approved"
        return_request.approved_at = datetime.now(timezone.utc)
        return_request.decision_notes = approval_data.decision_notes

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="approved",
                description=(approval_data.decision_notes or "Return request approved"),
            )
        )

        db.commit()
        return _load_return_detail(db, return_id=return_request.id, business_id=business_id)
    except Exception:
        db.rollback()
        raise


def reject_return(
    db: Session,
    business_id: UUID,
    return_id: UUID,
    rejection_data: ReturnApproval,
) -> Return:
    """Reject a pending requested return, releasing its reserved returnable quantities."""
    try:
        _, order_id, seller_order_id = _resolve_return_hint(
            db, return_id=return_id, business_id=business_id
        )
        _, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_business_id=business_id,
        )
        assert return_request is not None

        if return_request.status != "requested":
            raise ValueError("Only requested returns can be rejected")

        return_request.status = "rejected"
        return_request.decision_notes = rejection_data.decision_notes

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status="rejected",
                description=(rejection_data.decision_notes or "Return request rejected"),
            )
        )

        db.commit()
        return _load_return_detail(db, return_id=return_request.id, business_id=business_id)
    except Exception:
        db.rollback()
        raise


def _apply_customer_cancellation(
    db: Session,
    return_request: Return,
    *,
    note: str | None,
    default_description: str,
) -> Return:
    if return_request.status != "requested":
        raise ValueError("Customers can only cancel returns in requested status")

    return_request.status = "cancelled"
    db.add(
        ReturnTrackingEvent(
            return_id=return_request.id,
            status="cancelled",
            description=(note or default_description),
        )
    )
    db.commit()
    return _load_return_detail(db, return_id=return_request.id)


def cancel_customer_return(
    db: Session,
    *,
    return_id: UUID,
    customer_id: UUID,
    note: str | None = None,
) -> Return:
    """Allow owning customer to cancel a marketplace return while status is still 'requested'."""
    try:
        _, order_id, seller_order_id = _resolve_return_hint(db, return_id=return_id)
        _, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_customer_id=customer_id,
            require_marketplace_order=True,
        )
        assert return_request is not None
        return _apply_customer_cancellation(
            db,
            return_request,
            note=note,
            default_description="Cancelled by customer",
        )
    except Exception:
        db.rollback()
        raise


def cancel_guest_marketplace_return(
    db: Session,
    *,
    return_id: UUID,
    order_number: str,
    customer_email: str,
    note: str | None = None,
) -> Return:
    """
    Allow an unauthenticated guest customer to cancel a marketplace return
    while status is 'requested', after verifying normalized (order_number,
    customer_email) and Order.customer_id IS NULL.

    Canonical lock order: Order -> SellerOrder -> Return.
    """
    try:
        order_hint = _find_verified_guest_order(
            db,
            order_number=order_number,
            customer_email=customer_email,
        )
        _, order_id, seller_order_id = _resolve_return_hint(
            db,
            return_id=return_id,
            order_id=order_hint.id,
        )
        order, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            require_marketplace_order=True,
        )
        if order.customer_id is not None:
            raise ValueError(
                "Registered customer orders must use authenticated return endpoints"
            )
        if (
            order.order_number != order_number.strip().upper()
            or order.customer_email != customer_email.strip().lower()
        ):
            raise ValueError("Order not found")

        assert return_request is not None
        return _apply_customer_cancellation(
            db,
            return_request,
            note=note,
            default_description="Cancelled by guest customer",
        )
    except Exception:
        db.rollback()
        raise


def get_return_by_id(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
):
    return _load_return_detail(db, return_id=return_id, business_id=business_id)


def inspect_return(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    inspection_data: ReturnInspection,
):
    try:
        _, order_id, seller_order_id = _resolve_return_hint(
            db, return_id=return_id, business_id=business_id
        )
        _, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_business_id=business_id,
            load_items=True,
        )
        assert return_request is not None

        if return_request.status != "received":
            raise ValueError("Only received returns can be inspected")

        existing_items = {item.id: item for item in return_request.items}
        requested_ids = [item.return_item_id for item in inspection_data.items]
        if len(requested_ids) != len(set(requested_ids)):
            raise ValueError("Duplicate return items in inspection request")
        if set(requested_ids) != set(existing_items.keys()):
            raise ValueError("Inspection must include every return item")

        for item_data in inspection_data.items:
            return_item = existing_items[item_data.return_item_id]

            if item_data.restock_quantity > return_item.quantity:
                raise ValueError("Restock quantity cannot exceed returned quantity")
            if item_data.item_condition != "good" and item_data.restock_quantity > 0:
                raise ValueError("Only good-condition items can be restocked")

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
        return _load_return_detail(db, return_id=return_request.id, business_id=business_id)
    except Exception:
        db.rollback()
        raise


def complete_return(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
):
    """
    Complete an inspected return and restock approved quantities once.

    Canonical lock order: Order -> SellerOrder -> Return -> Inventory (variant_id ASC).
    Does NOT initiate Razorpay refunds or post ledger entries.
    """
    try:
        _, order_id, seller_order_id = _resolve_return_hint(
            db, return_id=return_id, business_id=business_id
        )
        order, seller_order, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_business_id=business_id,
            load_items=True,
        )
        assert return_request is not None

        if return_request.status != "inspected":
            raise ValueError("Only inspected returns can be completed")

        restock_plan: list[tuple[UUID, ReturnItem]] = []
        for return_item in return_request.items:
            if return_item.restock_quantity <= 0:
                continue

            if return_item.item_condition != "good":
                raise ValueError("Only good-condition items can be restocked")

            si_row = db.execute(
                select(ShipmentItem, Shipment)
                .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
                .where(ShipmentItem.id == return_item.shipment_item_id)
            ).one_or_none()
            if not si_row:
                raise ValueError("Shipment item not found")
            shipment_item, shipment = si_row

            if (
                seller_order is not None
                and shipment.seller_order_id != seller_order.id
            ):
                raise ValueError("Shipment item does not belong to this seller order")

            oi_stmt = select(OrderItem).where(
                OrderItem.id == shipment_item.order_item_id,
                OrderItem.order_id == order.id,
            )
            if seller_order is not None:
                oi_stmt = oi_stmt.where(OrderItem.seller_order_id == seller_order.id)

            order_item = db.execute(oi_stmt).scalar_one_or_none()
            if not order_item:
                raise ValueError("Order item not found")

            if order_item.variant_id is None:
                raise ValueError("Cannot restock deleted product variant")

            restock_plan.append((order_item.variant_id, return_item))

        if restock_plan:
            sorted_variant_ids = sorted({variant_id for variant_id, _ in restock_plan})
            inventories = (
                db.execute(
                    select(Inventory)
                    .where(Inventory.variant_id.in_(sorted_variant_ids))
                    .order_by(Inventory.variant_id.asc())
                    .execution_options(populate_existing=True)
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            inv_by_variant = {inv.variant_id: inv for inv in inventories}

            for variant_id in sorted_variant_ids:
                if variant_id not in inv_by_variant:
                    raise ValueError("Inventory record not found for variant")

            ordered_plan = sorted(
                restock_plan,
                key=lambda entry: (
                    entry[0],
                    entry[1].shipment_item_id,
                    entry[1].id,
                ),
            )
            for variant_id, return_item in ordered_plan:
                inventory = inv_by_variant[variant_id]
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
        return _load_return_detail(db, return_id=return_request.id, business_id=business_id)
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
        if new_status in {"inspected", "completed"}:
            raise ValueError(
                f"Use dedicated workflow endpoint to mark a return {new_status}"
            )

        _, order_id, seller_order_id = _resolve_return_hint(
            db, return_id=return_id, business_id=business_id
        )
        _, _, return_request = _lock_return_hierarchy(
            db,
            order_id=order_id,
            seller_order_id=seller_order_id,
            return_id=return_id,
            expected_business_id=business_id,
        )
        assert return_request is not None

        current_status = return_request.status
        allowed = RETURN_STATUS_TRANSITIONS.get(current_status, set())
        if new_status not in allowed:
            raise ValueError(
                f"Cannot change return status from {current_status} to {new_status}"
            )

        now = datetime.now(timezone.utc)
        if new_status == "approved":
            return_request.approved_at = now
        elif new_status == "received":
            return_request.received_at = now

        if new_status in {"approved", "rejected"} and description and not return_request.decision_notes:
            return_request.decision_notes = description

        return_request.status = new_status

        db.add(
            ReturnTrackingEvent(
                return_id=return_request.id,
                status=new_status,
                description=(description or f"Return status updated to {new_status}"),
                location=location,
            )
        )

        db.commit()
        return _load_return_detail(db, return_id=return_id, business_id=business_id)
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
    seller_order_id: uuid.UUID | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    stmt = (
        select(Return)
        .where(Return.business_id == business_id)
        .options(
            selectinload(Return.items),
            selectinload(Return.tracking_events),
        )
    )

    if status:
        stmt = stmt.where(Return.status == status)

    if order_id:
        stmt = stmt.where(Return.order_id == order_id)

    if seller_order_id:
        stmt = stmt.where(Return.seller_order_id == seller_order_id)

    stmt = apply_sorting(stmt, Return, RETURN_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def list_customer_order_shipments(
    db: Session,
    *,
    customer_id: UUID,
    order_id: UUID,
) -> list[Shipment]:
    order = db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.customer_id == customer_id,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if not order:
        raise ValueError("Order not found")

    return (
        db.execute(
            select(Shipment)
            .where(Shipment.order_id == order.id)
            .options(
                selectinload(Shipment.items),
                selectinload(Shipment.tracking_events),
            )
            .order_by(Shipment.created_at.asc(), Shipment.id.asc())
        )
        .scalars()
        .all()
    )


def list_customer_returns(
    db: Session,
    *,
    customer_id: UUID,
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 10,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    stmt = (
        select(Return)
        .join(Order, Order.id == Return.order_id)
        .where(
            Order.customer_id == customer_id,
            Order.business_id.is_(None),
        )
        .options(
            selectinload(Return.items),
            selectinload(Return.tracking_events),
        )
    )
    if order_id is not None:
        stmt = stmt.where(Return.order_id == order_id)
    if seller_order_id is not None:
        stmt = stmt.where(Return.seller_order_id == seller_order_id)
    if status:
        stmt = stmt.where(Return.status == status)

    stmt = apply_sorting(stmt, Return, RETURN_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def get_customer_return_by_id(
    db: Session,
    *,
    customer_id: UUID,
    return_id: UUID,
) -> Return:
    ret = (
        db.execute(
            select(Return)
            .join(Order, Order.id == Return.order_id)
            .where(
                Return.id == return_id,
                Order.customer_id == customer_id,
                Order.business_id.is_(None),
            )
            .options(
                selectinload(Return.items),
                selectinload(Return.tracking_events),
            )
        )
        .scalar_one_or_none()
    )
    if not ret:
        raise ValueError("Return request not found")
    return ret


def list_guest_order_shipments(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
) -> list[Shipment]:
    order = _find_verified_guest_order(
        db,
        order_number=order_number,
        customer_email=customer_email,
    )
    return (
        db.execute(
            select(Shipment)
            .where(Shipment.order_id == order.id)
            .options(
                selectinload(Shipment.items),
                selectinload(Shipment.tracking_events),
            )
            .order_by(Shipment.created_at.asc(), Shipment.id.asc())
        )
        .scalars()
        .all()
    )


def list_guest_returns(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
    seller_order_id: UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 10,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    order = _find_verified_guest_order(
        db,
        order_number=order_number,
        customer_email=customer_email,
    )
    stmt = (
        select(Return)
        .where(Return.order_id == order.id)
        .options(
            selectinload(Return.items),
            selectinload(Return.tracking_events),
        )
    )
    if seller_order_id is not None:
        stmt = stmt.where(Return.seller_order_id == seller_order_id)
    if status:
        stmt = stmt.where(Return.status == status)

    stmt = apply_sorting(stmt, Return, RETURN_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def get_guest_return_by_id(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
    return_id: UUID,
) -> Return:
    order = _find_verified_guest_order(
        db,
        order_number=order_number,
        customer_email=customer_email,
    )
    ret = (
        db.execute(
            select(Return)
            .where(
                Return.id == return_id,
                Return.order_id == order.id,
            )
            .options(
                selectinload(Return.items),
                selectinload(Return.tracking_events),
            )
        )
        .scalar_one_or_none()
    )
    if not ret:
        raise ValueError("Return request not found")
    return ret


def list_admin_returns(
    db: Session,
    *,
    business_id: UUID | None = None,
    order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    stmt = select(Return).options(
        selectinload(Return.items),
        selectinload(Return.tracking_events),
    )
    if business_id is not None:
        stmt = stmt.where(Return.business_id == business_id)
    if order_id is not None:
        stmt = stmt.where(Return.order_id == order_id)
    if seller_order_id is not None:
        stmt = stmt.where(Return.seller_order_id == seller_order_id)
    if status:
        stmt = stmt.where(Return.status == status)

    stmt = apply_sorting(stmt, Return, RETURN_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def get_admin_return_by_id(
    db: Session,
    *,
    return_id: UUID,
) -> Return:
    return _load_return_detail(db, return_id=return_id)
