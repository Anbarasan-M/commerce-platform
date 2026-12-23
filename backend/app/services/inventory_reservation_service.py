from datetime import datetime, timedelta, timezone
import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.seller_order import SellerOrder
from app.services.business_notifications import (
    notify_order_cancelled_in_tx,
    notify_seller_order_cancelled_in_tx,
)
from app.services.order_payment_service import (
    LOCAL_EXPIRY_FAILURE_REASON,
    close_open_payments_on_locked_order,
    lock_order_payments_for_update,
    recalculate_order_payment_status,
)

logger = logging.getLogger(__name__)

RESERVATION_TTL_MINUTES = 30
ACTIVE_RESERVATION_STATUSES = ("reserved", "partially_consumed")


def default_reservation_expiry(now: datetime | None = None) -> datetime:
    base = now or datetime.now(timezone.utc)
    return base + timedelta(minutes=RESERVATION_TTL_MINUTES)


def create_reservation_for_order_item(
    db: Session,
    *,
    inventory: Inventory,
    order_item: OrderItem,
    marketplace_order_id: UUID,
    seller_order_id: UUID,
    expires_at: datetime | None = None,
) -> InventoryReservation:
    """Reserve inventory for an order item within an active checkout transaction."""
    inventory.reserved_quantity += order_item.quantity
    reservation = InventoryReservation(
        inventory_id=inventory.id,
        variant_id=order_item.variant_id,
        marketplace_order_id=marketplace_order_id,
        seller_order_id=seller_order_id,
        order_item_id=order_item.id,
        quantity=order_item.quantity,
        consumed_quantity=0,
        status="reserved",
        expires_at=expires_at or default_reservation_expiry(),
    )
    db.add(reservation)
    return reservation


def _release_reservations(
    db: Session,
    *,
    marketplace_order_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    release_status: str = "released",
) -> int:
    """
    Idempotently release active reservations for a marketplace or seller order.

    Canonical lock order: caller must already hold Order -> SellerOrder locks.
    This helper locks Inventory (variant_id ASC) -> InventoryReservation (id ASC).
    """
    if release_status not in {"released", "expired"}:
        raise ValueError(f"Invalid release_status: {release_status}")

    filter_col = (
        InventoryReservation.seller_order_id == seller_order_id
        if seller_order_id is not None
        else InventoryReservation.marketplace_order_id == marketplace_order_id
    )

    candidate_rows = db.execute(
        select(
            InventoryReservation.id,
            InventoryReservation.inventory_id,
            InventoryReservation.variant_id,
        )
        .where(
            filter_col,
            InventoryReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
        )
        .order_by(InventoryReservation.variant_id.asc(), InventoryReservation.id.asc())
    ).all()

    if not candidate_rows:
        return 0

    inventory_ids = sorted({row.inventory_id for row in candidate_rows})
    inventories = db.execute(
        select(Inventory)
        .where(Inventory.id.in_(inventory_ids))
        .order_by(Inventory.variant_id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()
    inv_by_id = {inv.id: inv for inv in inventories}

    reservation_ids = sorted(row.id for row in candidate_rows)
    reservations = db.execute(
        select(InventoryReservation)
        .where(InventoryReservation.id.in_(reservation_ids))
        .order_by(InventoryReservation.id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()

    now = datetime.now(timezone.utc)
    released_count = 0

    for res in reservations:
        if res.status not in ACTIVE_RESERVATION_STATUSES:
            continue

        remaining = res.quantity - res.consumed_quantity
        if remaining > 0:
            inv = inv_by_id.get(res.inventory_id)
            if inv is None or inv.reserved_quantity < remaining:
                raise ValueError(
                    "Reserved inventory is insufficient to cancel this order"
                )
            inv.reserved_quantity -= remaining

        res.status = release_status
        res.released_at = now
        released_count += 1

    return released_count


def release_reservations_for_seller_order(
    db: Session,
    seller_order_id: UUID,
    *,
    release_status: str = "released",
) -> int:
    return _release_reservations(
        db,
        seller_order_id=seller_order_id,
        release_status=release_status,
    )


def release_reservations_for_marketplace_order(
    db: Session,
    marketplace_order_id: UUID,
    *,
    release_status: str = "released",
) -> int:
    return _release_reservations(
        db,
        marketplace_order_id=marketplace_order_id,
        release_status=release_status,
    )


def ensure_reservations_for_marketplace_order(
    db: Session,
    marketplace_order_id: UUID,
    *,
    expires_at: datetime | None = None,
) -> int:
    """
    Re-reserve released reservations when retrying payment on a pending unpaid order.

    Canonical lock order: caller holds Order -> SellerOrders.
    This helper locks Inventory (variant_id ASC) -> InventoryReservation (id ASC).
    """
    candidate_rows = db.execute(
        select(
            InventoryReservation.id,
            InventoryReservation.inventory_id,
            InventoryReservation.variant_id,
        )
        .where(
            InventoryReservation.marketplace_order_id == marketplace_order_id,
            InventoryReservation.status == "released",
        )
        .order_by(InventoryReservation.variant_id.asc(), InventoryReservation.id.asc())
    ).all()

    if not candidate_rows:
        return 0

    inventory_ids = sorted({row.inventory_id for row in candidate_rows})
    inventories = db.execute(
        select(Inventory)
        .where(Inventory.id.in_(inventory_ids))
        .order_by(Inventory.variant_id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()
    inv_by_id = {inv.id: inv for inv in inventories}

    reservation_ids = sorted(row.id for row in candidate_rows)
    reservations = db.execute(
        select(InventoryReservation)
        .where(InventoryReservation.id.in_(reservation_ids))
        .order_by(InventoryReservation.id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()

    new_expiry = expires_at or default_reservation_expiry()
    reactivated = 0

    for res in reservations:
        if res.status != "released":
            continue
        inv = inv_by_id.get(res.inventory_id)
        if inv is None:
            raise ValueError("Inventory record missing for reservation retry")
        remaining = res.quantity - res.consumed_quantity
        available = inv.quantity_on_hand - inv.reserved_quantity
        if remaining > available:
            raise ValueError("Insufficient stock to retry payment")
        inv.reserved_quantity += remaining
        res.status = "reserved"
        res.released_at = None
        res.expires_at = new_expiry
        reactivated += 1

    return reactivated


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def revalidate_and_reactivate_reservations_for_recovery(
    db: Session,
    *,
    marketplace_order_id: UUID,
    now: datetime | None = None,
    expires_at: datetime | None = None,
    reservation_error_cls: type[Exception] = ValueError,
    insufficient_inventory_error_cls: type[Exception] = ValueError,
) -> int:
    """
    Strictly validate all OrderItem reservations and re-reserve released stock
    for Option A orphaned-capture recovery.

    Canonical lock order: caller MUST already hold
      Order -> SellerOrder (id ASC) -> Payment (id ASC) -> PaymentCaptureConflict (id ASC).
    This helper acquires locks in canonical order:
      Inventory (variant_id ASC) -> InventoryReservation (id ASC)
    with populate_existing=True.
    """
    current_now = _normalize_utc(now or datetime.now(timezone.utc))
    new_expiry = _normalize_utc(expires_at or default_reservation_expiry(current_now))

    order_items = (
        db.execute(
            select(OrderItem)
            .where(OrderItem.order_id == marketplace_order_id)
            .order_by(OrderItem.variant_id.asc(), OrderItem.id.asc())
        )
        .scalars()
        .all()
    )
    if not order_items:
        raise reservation_error_cls(
            "Marketplace order has no items eligible for inventory recovery"
        )

    variant_ids: list[UUID] = []
    for item in order_items:
        if item.variant_id is None:
            raise reservation_error_cls(
                f"Product variant unavailable for order item {item.id}"
            )
        variant_ids.append(item.variant_id)

    unique_variant_ids = sorted(set(variant_ids))
    inventories = (
        db.execute(
            select(Inventory)
            .where(Inventory.variant_id.in_(unique_variant_ids))
            .order_by(Inventory.variant_id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    inv_by_variant = {inv.variant_id: inv for inv in inventories}
    for vid in unique_variant_ids:
        if vid not in inv_by_variant:
            raise insufficient_inventory_error_cls(
                f"Inventory record missing for variant {vid}"
            )

    reservations = (
        db.execute(
            select(InventoryReservation)
            .where(InventoryReservation.marketplace_order_id == marketplace_order_id)
            .order_by(InventoryReservation.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    res_by_item = {res.order_item_id: res for res in reservations}
    if len(reservations) != len(order_items):
        raise reservation_error_cls(
            "Inventory reservations do not match marketplace order items"
        )

    # Validate every order item's reservation before applying mutations
    ordered_pairs: list[tuple[OrderItem, InventoryReservation, Inventory]] = []
    for item in order_items:
        res = res_by_item.get(item.id)
        if res is None:
            raise reservation_error_cls(
                f"Missing inventory reservation for order item {item.id}"
            )
        if res.variant_id != item.variant_id or res.seller_order_id != item.seller_order_id:
            raise reservation_error_cls(
                f"Invalid inventory reservation association for order item {item.id}"
            )
        if res.quantity != item.quantity or res.quantity <= 0:
            raise reservation_error_cls(
                f"Invalid reservation quantity for order item {item.id}"
            )
        if res.consumed_quantity > 0 or res.status in {"consumed", "partially_consumed"}:
            raise reservation_error_cls(
                f"Cannot recover order: reservation for item {item.id} is already consumed"
            )
        if res.status == "expired":
            raise reservation_error_cls(
                f"Cannot recover order: reservation for item {item.id} has expired"
            )
        if res.status not in {"released", "reserved"}:
            raise reservation_error_cls(
                f"Cannot recover order: unexpected reservation status '{res.status}'"
            )
        if res.status == "reserved" and _normalize_utc(res.expires_at) <= current_now:
            raise reservation_error_cls(
                f"Cannot recover order: reservation for item {item.id} has expired"
            )
        inv = inv_by_variant[item.variant_id]
        ordered_pairs.append((item, res, inv))

    reserved_required_by_variant: dict[UUID, int] = {}
    for _, res, _ in ordered_pairs:
        if res.status == "reserved":
            reserved_required_by_variant[res.variant_id] = (
                reserved_required_by_variant.get(res.variant_id, 0) + res.quantity
            )

    for vid, needed in reserved_required_by_variant.items():
        inv = inv_by_variant[vid]
        if inv.reserved_quantity < needed or inv.reserved_quantity > inv.quantity_on_hand:
            raise insufficient_inventory_error_cls(
                f"Inventory reservation inconsistency for variant {vid}"
            )

    reactivated = 0
    for item, res, inv in ordered_pairs:
        if res.status == "reserved":
            continue

        available = inv.quantity_on_hand - inv.reserved_quantity
        if res.quantity > available:
            raise insufficient_inventory_error_cls(
                f"Insufficient available inventory to recover variant {item.variant_id}"
            )
        inv.reserved_quantity += res.quantity
        res.status = "reserved"
        res.released_at = None
        res.expires_at = new_expiry
        reactivated += 1

    return reactivated


def consume_inventory_for_order_item(
    db: Session,
    *,
    order_item: OrderItem,
    quantity_to_consume: int,
    reason: str,
) -> None:
    """
    Atomically deduct on-hand and reserved inventory for shipped quantity
    and record an InventoryMovement.

    Canonical lock order: caller holds Order -> SellerOrder -> Shipment locks.
    This helper locks Inventory -> InventoryReservation.
    """
    if quantity_to_consume <= 0:
        raise ValueError("quantity_to_consume must be positive")
    if order_item.variant_id is None:
        raise ValueError(
            f"Product variant unavailable for {order_item.product_name}"
        )

    inventory = db.execute(
        select(Inventory)
        .where(Inventory.variant_id == order_item.variant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if not inventory:
        raise ValueError(f"Inventory not found for {order_item.product_name}")

    reservation = db.execute(
        select(InventoryReservation)
        .where(InventoryReservation.order_item_id == order_item.id)
        .with_for_update()
    ).scalar_one_or_none()

    if reservation is not None:
        if reservation.status not in ACTIVE_RESERVATION_STATUSES:
            raise ValueError(
                f"Reservation for {order_item.product_name} is {reservation.status}"
            )
        remaining = reservation.quantity - reservation.consumed_quantity
        if quantity_to_consume > remaining:
            raise ValueError(
                f"Cannot ship {quantity_to_consume} units of {order_item.product_name}; "
                f"only {remaining} reserved units remain"
            )
        reservation.consumed_quantity += quantity_to_consume
        if reservation.consumed_quantity == reservation.quantity:
            reservation.status = "consumed"
            reservation.consumed_at = datetime.now(timezone.utc)
        else:
            reservation.status = "partially_consumed"

    if inventory.reserved_quantity < quantity_to_consume:
        raise ValueError("Insufficient reserved inventory")
    if inventory.quantity_on_hand < quantity_to_consume:
        raise ValueError("Insufficient physical inventory")

    inventory.quantity_on_hand -= quantity_to_consume
    inventory.reserved_quantity -= quantity_to_consume

    db.add(
        InventoryMovement(
            inventory_id=inventory.id,
            movement_type="sale",
            quantity_change=-quantity_to_consume,
            quantity_after=inventory.quantity_on_hand,
            reason=reason,
        )
    )


def expire_stale_reservations(
    db: Session,
    *,
    now: datetime | None = None,
    limit: int = 50,
) -> dict:
    """
    Expire stale unpaid inventory reservations without violating canonical lock order.

    Step 1: Read candidate marketplace_order_ids without acquiring row locks.
    Step 2: For each order, lock Order -> SellerOrders (id ASC) -> Payments (id ASC)
            -> Inventory (variant_id ASC) -> InventoryReservations (id ASC).
    """
    cutoff = _normalize_utc(now or datetime.now(timezone.utc))
    candidate_order_ids = (
        db.execute(
            select(InventoryReservation.marketplace_order_id)
            .where(
                InventoryReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                InventoryReservation.expires_at <= cutoff,
            )
            .distinct()
            .limit(limit)
        )
        .scalars()
        .all()
    )
    # End read snapshot before acquiring write locks.
    db.rollback()

    expired_orders = 0
    released_reservations = 0

    for order_id in candidate_order_ids:
        try:
            order = db.execute(
                select(Order)
                .where(Order.id == order_id)
                .execution_options(populate_existing=True)
                .with_for_update()
            ).scalar_one_or_none()
            if order is None:
                db.rollback()
                continue

            seller_orders = db.execute(
                select(SellerOrder)
                .where(SellerOrder.marketplace_order_id == order.id)
                .order_by(SellerOrder.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            ).scalars().all()

            # Do not expire reservations if the order is already paid or not pending.
            if order.payment_status != "unpaid" or order.status != "pending":
                db.rollback()
                continue

            # Acquire Payment locks strictly before Inventory / InventoryReservation locks.
            payments = lock_order_payments_for_update(db, order.id)
            if recalculate_order_payment_status(db, order) != "unpaid":
                db.rollback()
                continue

            count = release_reservations_for_marketplace_order(
                db, order.id, release_status="expired"
            )
            if count > 0:
                close_open_payments_on_locked_order(
                    db,
                    order=order,
                    payments=payments,
                    failure_source="order_expired",
                    failure_reason=LOCAL_EXPIRY_FAILURE_REASON,
                    closed_at=cutoff,
                )
                prev_order_status = order.status
                for so in seller_orders:
                    if so.status == "pending":
                        so.status = "cancelled"
                        notify_seller_order_cancelled_in_tx(db, so)
                order.status = "cancelled"
                if prev_order_status != "cancelled":
                    notify_order_cancelled_in_tx(db, order)
                expired_orders += 1
                released_reservations += count
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            logger.exception(
                "Failed to expire reservations for order %s", order_id
            )

    return {
        "checked_orders": len(candidate_order_ids),
        "expired_orders": expired_orders,
        "released_reservations": released_reservations,
    }
