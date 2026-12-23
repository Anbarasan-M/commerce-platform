"""Transactional business-event notification helpers (R6-2).

All helpers resolve authoritative recipients via read-only SELECTs (no extra FOR UPDATE
locks), construct minimal non-sensitive payloads, use deterministic idempotency keys, and
delegate to `enqueue_notification_in_tx` without committing or calling email providers.
"""

from decimal import Decimal, ROUND_HALF_UP
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.orm import Session

from app.models.business_membership import BusinessMembership
from app.models.customer import Customer
from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement
from app.models.shipment import Shipment
from app.models.user import User
from app.services.notification_service import enqueue_notification_in_tx

logger = logging.getLogger(__name__)

_MONEY_QUANT = Decimal("0.01")


def _fmt_money(value: Any) -> str:
    return str(Decimal(str(value)).quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP))


def resolve_customer_recipient(
    db: Session,
    order: Order,
) -> tuple[UUID | None, str] | None:
    """Resolve authoritative (user_id, email) for an order's customer."""
    if order.customer_id is not None:
        row = db.execute(
            select(User.id, User.email)
            .join(Customer, Customer.user_id == User.id)
            .where(Customer.id == order.customer_id, User.is_active.is_(True))
        ).first()
        if row is not None and row.email:
            return row.id, row.email.strip().lower()

    fallback = (order.customer_email or "").strip().lower()
    if fallback and "@" in fallback:
        return None, fallback
    return None


def resolve_seller_recipient(
    db: Session,
    business_id: UUID,
) -> tuple[UUID, str] | None:
    """Resolve authoritative active owner/admin (user_id, email) for a seller business."""
    role_rank = case(
        (BusinessMembership.role == "owner", 0),
        (BusinessMembership.role == "admin", 1),
        else_=2,
    )
    row = db.execute(
        select(User.id, User.email)
        .join(BusinessMembership, BusinessMembership.user_id == User.id)
        .where(
            BusinessMembership.business_id == business_id,
            BusinessMembership.status == "active",
            BusinessMembership.role.in_(("owner", "admin")),
            User.is_active.is_(True),
        )
        .order_by(role_rank.asc(), BusinessMembership.id.asc())
        .limit(1)
    ).first()
    if row is None or not row.email:
        return None
    return row.id, row.email.strip().lower()


def _safe_enqueue(db: Session, **kwargs) -> bool:
    """Enqueue inside caller tx; missing recipient skips cleanly without failing business ops."""
    _, created = enqueue_notification_in_tx(db, **kwargs)
    return created


def notify_order_placed_in_tx(db: Session, order: Order) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"order_placed:{order.id}",
        event_type="customer.order_placed",
        template_key="customer.order_placed",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="order",
        entity_id=order.id,
        payload={
            "order_number": order.order_number,
            "total_amount": _fmt_money(order.total_amount),
            "currency": order.currency,
        },
    )


def notify_seller_new_order_in_tx(db: Session, seller_order: SellerOrder) -> bool:
    recipient = resolve_seller_recipient(db, seller_order.business_id)
    if recipient is None:
        logger.info(
            "Skipping seller.new_order notification: no active owner/admin recipient",
            extra={"business_id": str(seller_order.business_id), "seller_order_id": str(seller_order.id)},
        )
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"seller_new_order:{seller_order.id}",
        event_type="seller.new_order",
        template_key="seller.new_order",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="seller_order",
        entity_id=seller_order.id,
        payload={
            "seller_order_number": seller_order.seller_order_number,
            "total_amount": _fmt_money(seller_order.total_amount),
            "currency": seller_order.currency,
        },
    )


def notify_payment_captured_in_tx(db: Session, order: Order, payment: Payment) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"payment_captured:{payment.id}",
        event_type="customer.payment_captured",
        template_key="customer.payment_captured",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="payment",
        entity_id=payment.id,
        payload={
            "order_number": order.order_number,
            "amount": _fmt_money(payment.amount),
            "currency": payment.currency,
        },
    )


def notify_payment_failed_in_tx(db: Session, order: Order, payment: Payment) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"payment_failed:{payment.id}",
        event_type="customer.payment_failed",
        template_key="customer.payment_failed",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="payment",
        entity_id=payment.id,
        payload={
            "order_number": order.order_number,
            "amount": _fmt_money(payment.amount),
            "currency": payment.currency,
        },
    )


def notify_shipment_dispatched_in_tx(db: Session, order: Order, shipment: Shipment) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"shipment_dispatched:{shipment.id}",
        event_type="customer.shipment_dispatched",
        template_key="customer.shipment_dispatched",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="shipment",
        entity_id=shipment.id,
        payload={
            "order_number": order.order_number,
            "shipment_number": shipment.shipment_number,
            "carrier": shipment.carrier or "",
            "tracking_number": shipment.tracking_number or "",
        },
    )


def notify_shipment_delivered_in_tx(db: Session, order: Order, shipment: Shipment) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"shipment_delivered:{shipment.id}",
        event_type="customer.shipment_delivered",
        template_key="customer.shipment_delivered",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="shipment",
        entity_id=shipment.id,
        payload={
            "order_number": order.order_number,
            "shipment_number": shipment.shipment_number,
        },
    )


def notify_order_cancelled_in_tx(db: Session, order: Order) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"order_cancelled:{order.id}",
        event_type="customer.order_cancelled",
        template_key="customer.order_cancelled",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="order",
        entity_id=order.id,
        payload={"order_number": order.order_number},
    )


def notify_seller_order_cancelled_in_tx(db: Session, seller_order: SellerOrder) -> bool:
    recipient = resolve_seller_recipient(db, seller_order.business_id)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"seller_order_cancelled:{seller_order.id}",
        event_type="seller.order_cancelled",
        template_key="seller.order_cancelled",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="seller_order",
        entity_id=seller_order.id,
        payload={"seller_order_number": seller_order.seller_order_number},
    )


def notify_refund_initiated_in_tx(db: Session, order: Order, refund: Refund) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"refund_initiated:{refund.id}",
        event_type="customer.refund_initiated",
        template_key="customer.refund_initiated",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="refund",
        entity_id=refund.id,
        payload={
            "order_number": order.order_number,
            "amount": _fmt_money(refund.amount),
            "currency": refund.currency,
        },
    )


def notify_refund_completed_in_tx(db: Session, order: Order, refund: Refund) -> bool:
    recipient = resolve_customer_recipient(db, order)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"refund_completed:{refund.id}",
        event_type="customer.refund_completed",
        template_key="customer.refund_completed",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="refund",
        entity_id=refund.id,
        payload={
            "order_number": order.order_number,
            "amount": _fmt_money(refund.amount),
            "currency": refund.currency,
        },
    )


def notify_seller_refund_processed_in_tx(
    db: Session,
    seller_order: SellerOrder,
    refund: Refund,
) -> bool:
    recipient = resolve_seller_recipient(db, seller_order.business_id)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"seller_refund_processed:{refund.id}",
        event_type="seller.refund_processed",
        template_key="seller.refund_processed",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="refund",
        entity_id=refund.id,
        payload={
            "seller_order_number": seller_order.seller_order_number,
            "amount": _fmt_money(refund.amount),
            "currency": refund.currency,
        },
    )


def notify_seller_settlement_paid_in_tx(
    db: Session,
    settlement: SellerSettlement,
) -> bool:
    recipient = resolve_seller_recipient(db, settlement.business_id)
    if recipient is None:
        return False
    user_id, email = recipient
    return _safe_enqueue(
        db,
        idempotency_key=f"seller_settlement_paid:{settlement.id}",
        event_type="seller.settlement_paid",
        template_key="seller.settlement_paid",
        recipient_user_id=user_id,
        recipient_address=email,
        entity_type="seller_settlement",
        entity_id=settlement.id,
        payload={
            "settlement_number": settlement.settlement_number,
            "payout_amount": _fmt_money(settlement.net_payout_amount),
            "currency": settlement.currency,
        },
    )
