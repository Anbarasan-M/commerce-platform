import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.metrics import payments_captured_total, refunds_processed_total
from app.models.payment import Payment
from app.models.order import Order
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.refund import Refund
from app.models.seller_order import SellerOrder

from app.services.order_payment_service import (
    recalculate_order_payment_status,
)
from app.services.payment_service import (
    finalize_captured_payment,
    handle_failed_payment,
)

logger = logging.getLogger(__name__)


def enqueue_razorpay_webhook(
    db: Session,
    event_id: str,
    payload: dict,
) -> dict:
    normalized_event_id = event_id.strip() if event_id else ""
    if not normalized_event_id or len(normalized_event_id) > 255:
        raise ValueError("Invalid webhook event ID")

    event_type = payload.get("event")

    if not event_type:
        raise ValueError("Missing webhook event type")

    dialect = db.get_bind().dialect.name
    insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert

    statement = (
        insert_fn(PaymentWebhookEvent)
        .values(
            id=uuid.uuid4(),
            event_id=normalized_event_id,
            event_type=event_type,
            payload=payload,
            status="pending",
            attempt_count=0,
            received_at=datetime.now(timezone.utc),
        )
        .on_conflict_do_nothing(
            index_elements=["event_id"]
        )
        .returning(PaymentWebhookEvent.id)
    )

    try:
        inserted_event_id = db.execute(statement).scalar_one_or_none()
        db.commit()

        if inserted_event_id is None:
            logger.info(
                "Duplicate webhook ignored",
                extra={"event_id": normalized_event_id, "event_type": event_type},
            )
            return {
                "message": "Duplicate webhook ignored",
                "event_id": normalized_event_id,
            }

        logger.info(
            "Webhook accepted for processing",
            extra={"event_id": normalized_event_id, "event_type": event_type},
        )
        return {
            "message": "Webhook accepted for processing",
            "event_id": normalized_event_id,
            "event_type": event_type,
            "status": "pending",
        }

    except Exception:
        db.rollback()
        raise
    
    
def process_razorpay_webhook_event(
    db: Session,
    event_id: str,
    payload: dict,
) -> dict:
    """Process a Razorpay webhook payload within the caller's transaction."""
    event_type = payload.get("event")

    if not event_type:
        raise ValueError("Missing webhook event type")

    # Process refund events.
    if event_type in {
        "refund.created",
        "refund.processed",
        "refund.failed",
    }:
        result = process_refund_webhook(
            db=db,
            event_type=event_type,
            payload=payload,
        )

        return {
            **result,
            "status": "processed",
            "event_id": event_id,
            "event_type": event_type,
        }

    # Process payment events.
    if event_type not in {
        "payment.authorized",
        "payment.captured",
        "payment.failed",
    }:
        return {
            "status": "ignored",
            "message": "Event received but not processed",
            "event_id": event_id,
            "event_type": event_type,
        }

    payment_entity = (
        payload.get("payload", {})
        .get("payment", {})
        .get("entity", {})
    )

    gateway_payment_id = payment_entity.get("id")
    gateway_order_id = payment_entity.get("order_id")

    if not gateway_payment_id or not gateway_order_id:
        raise ValueError("Invalid payment entity in webhook")

    # First, locate the payment identifiers without loading a stale ORM entity.
    payment_hint = db.execute(
        select(Payment.id, Payment.order_id).where(
            Payment.provider == "razorpay",
            Payment.provider_order_id == gateway_order_id,
        )
    ).one_or_none()

    if not payment_hint:
        raise ValueError("Payment record not found")

    # Lock in canonical order: Order -> SellerOrder (id ASC) -> Payment.
    order = db.execute(
        select(Order)
        .where(Order.id == payment_hint.order_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if not order:
        raise ValueError("Associated order not found")

    seller_orders = (
        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )

    # Then lock and populate fresh Payment state.
    payment = db.execute(
        select(Payment)
        .where(Payment.id == payment_hint.id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if not payment:
        raise ValueError("Payment record not found")

    if (
        payment.provider_payment_id
        and payment.provider_payment_id != gateway_payment_id
    ):
        raise ValueError("Razorpay payment ID mismatch")

    # Verify amount and currency against our internal record.
    expected_amount = int(payment.amount * 100)

    if int(payment_entity.get("amount", -1)) != expected_amount:
        raise ValueError("Payment amount mismatch")

    if payment_entity.get("currency") != payment.currency:
        raise ValueError("Payment currency mismatch")

    gateway_status = payment_entity.get("status")

    if event_type == "payment.authorized" and gateway_status != "authorized":
        raise ValueError("Payment authorized event has invalid gateway status")

    if event_type == "payment.failed" and gateway_status != "failed":
        raise ValueError("Payment failed event has invalid gateway status")

    if event_type == "payment.authorized":
        if payment.status in {"pending", "initiated", "authorized"}:
            payment.status = "authorized"
            payment.provider_payment_id = gateway_payment_id
            payment.payment_method = payment_entity.get("method")

    elif event_type == "payment.captured":
        if gateway_status != "captured":
            raise ValueError("Payment is not captured at gateway")

        # Preserve an existing capture belonging to this payment (and ensure idempotent ledger).
        if payment.status in {
            "captured",
            "partially_refunded",
            "refunded",
        }:
            finalize_captured_payment(
                db,
                order=order,
                payment=payment,
                seller_orders=seller_orders,
                gateway_payment_id=gateway_payment_id,
                gateway_payment=payment_entity,
                gateway_response_payload=payment.gateway_response,
            )
            return {
                "status": "processed",
                "message": "Payment already captured",
                "event_id": event_id,
            }

        finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=gateway_payment_id,
            gateway_payment=payment_entity,
            gateway_response_payload=payment.gateway_response,
        )

    elif event_type == "payment.failed":
        if gateway_status == "failed":
            if payment.status in {
                "captured",
                "partially_refunded",
                "refunded",
            }:
                return {
                    "status": "processed",
                    "message": "Payment already captured; failure ignored",
                    "event_id": event_id,
                }

            handle_failed_payment(
                db,
                order=order,
                payment=payment,
                failure_reason=(
                    payment_entity.get("error_description")
                    or payment_entity.get("error_reason")
                    or "Payment failed"
                ),
                gateway_payment_id=gateway_payment_id,
            )

    return {
        "status": "processed",
        "message": "Webhook processed successfully",
        "event_id": event_id,
        "event_type": event_type,
    }


def recalculate_payment_refund_status(
    db: Session,
    payment: Payment,
) -> None:
    """
    Recalculate payment status based on successfully processed refunds.
    """

    db.flush()

    processed_amount = db.execute(
        select(func.coalesce(func.sum(Refund.amount), 0))
        .where(
            Refund.payment_id == payment.id,
            Refund.status == "processed",
        )
    ).scalar_one()

    processed_amount = Decimal(str(processed_amount))
    payment_amount = Decimal(str(payment.amount))

    if processed_amount >= payment_amount:
        payment.status = "refunded"

    elif processed_amount > 0:
        payment.status = "partially_refunded"

    else:
        payment.status = "captured"


def process_refund_webhook(
    db: Session,
    event_type: str,
    payload: dict,
) -> dict:
    """
    Process Razorpay refund webhook events.
    """

    refund_entity = (
        payload.get("payload", {})
        .get("refund", {})
        .get("entity", {})
    )

    gateway_refund_id = refund_entity.get("id")
    gateway_payment_id = refund_entity.get("payment_id")

    if not gateway_refund_id or not gateway_payment_id:
        raise ValueError("Invalid refund entity in webhook")

    gateway_amount = refund_entity.get("amount")

    if gateway_amount is None:
        raise ValueError("Refund amount missing")

    try:
        refund_amount = Decimal(str(gateway_amount)) / Decimal("100")
    except Exception:
        raise ValueError("Invalid refund amount")

    gateway_currency = refund_entity.get("currency")
    gateway_status = refund_entity.get("status")

    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Invalid refund status")

    # Locate refund without acquiring a lock.
    refund_hint = db.execute(
        select(Refund)
        .where(
            Refund.provider == "razorpay",
            Refund.provider_refund_id == gateway_refund_id,
        )
    ).scalar_one_or_none()

    # Fallback to internal refund receipt.
    if refund_hint is None:
        receipt = refund_entity.get("receipt")

        if receipt:
            refund_hint = db.execute(
                select(Refund)
                .where(
                    Refund.provider == "razorpay",
                    Refund.refund_number == receipt,
                )
            ).scalar_one_or_none()

    if refund_hint is None:
        raise ValueError("Refund record not found")

    # Read payment to identify the associated order.
    payment_hint = db.get(Payment, refund_hint.payment_id)

    if payment_hint is None:
        raise ValueError("Associated payment not found")

    # 1. Lock Order.
    order = db.execute(
        select(Order)
        .where(Order.id == payment_hint.order_id)
        .with_for_update()
    ).scalar_one_or_none()

    if order is None:
        raise ValueError("Associated order not found")

    # 2. Lock Payment.
    payment = db.execute(
        select(Payment)
        .where(Payment.id == refund_hint.payment_id)
        .with_for_update()
    ).scalar_one_or_none()

    if payment is None:
        raise ValueError("Associated payment not found")

    # 3. Lock Refund.
    refund = db.execute(
        select(Refund)
        .where(Refund.id == refund_hint.id)
        .with_for_update()
    ).scalar_one_or_none()

    if refund is None:
        raise ValueError("Refund record not found")

    # Validate the gateway data against our database.
    if payment.provider_payment_id != gateway_payment_id:
        raise ValueError("Refund payment ID mismatch")

    if refund_amount != Decimal(str(refund.amount)):
        raise ValueError("Refund amount mismatch")

    if gateway_currency != refund.currency:
        raise ValueError("Refund currency mismatch")

    # Ensure an existing Razorpay refund ID cannot be replaced.
    if (
        refund.provider_refund_id
        and refund.provider_refund_id != gateway_refund_id
    ):
        raise ValueError("Refund ID mismatch")

    refund.provider_refund_id = gateway_refund_id

    # A terminal state must never be overwritten by a stale event.
    if refund.status in {"processed", "failed"}:
        if refund.status != gateway_status:
            return {
                "message": "Conflicting terminal refund event ignored",
                "refund_id": gateway_refund_id,
                "current_status": refund.status,
                "received_status": gateway_status,
                "reconciliation_required": True,
            }

        # Ensure associated payment and order statuses remain consistent.
        recalculate_payment_refund_status(db, payment)
        recalculate_order_payment_status(db, order)

        return {
            "message": "Refund already in terminal state",
            "refund_id": gateway_refund_id,
            "status": refund.status,
            "payment_status": payment.status,
        }

    if event_type == "refund.created" and gateway_status != "pending":
        raise ValueError("Refund created event has invalid gateway status")

    if event_type == "refund.created":
        if refund.status not in {"processing", "processed", "failed"}:
            refund.status = "pending"

    elif event_type == "refund.processed":
        if gateway_status != "processed":
            raise ValueError(
                "Refund processed event has invalid gateway status"
            )

        refund.status = "processed"
        refunds_processed_total.inc()

    elif event_type == "refund.failed":
        if gateway_status != "failed":
            raise ValueError(
                "Refund failed event has invalid gateway status"
            )

        refund.status = "failed"

    refund.speed_processed = refund_entity.get("speed_processed")
    refund.gateway_response = refund_entity

    recalculate_payment_refund_status(db, payment)
    recalculate_order_payment_status(
        db,
        order,
    )

    return {
        "message": "Refund webhook processed successfully",
        "refund_id": gateway_refund_id,
        "status": refund.status,
        "payment_status": payment.status,
    }