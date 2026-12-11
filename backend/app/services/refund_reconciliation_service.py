from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund
from app.services.order_payment_service import recalculate_order_payment_status
from app.services.payment_gateway import fetch_razorpay_refund
from app.services.payment_webhook_service import recalculate_payment_refund_status
from app.services.reconciliation_log_service import create_reconciliation_log


def reconcile_refund(
    db: Session,
    refund_id,
) -> dict:
    """Reconcile one local refund against Razorpay."""
    refund_hint = db.get(Refund, refund_id)

    if refund_hint is None:
        raise ValueError("Refund not found")

    if refund_hint.provider != "razorpay":
        raise ValueError("Unsupported refund provider")

    if not refund_hint.provider_refund_id:
        raise ValueError("Razorpay refund ID missing")

    payment_hint = db.get(Payment, refund_hint.payment_id)
    if payment_hint is None:
        raise ValueError("Associated payment not found")

    gateway_refund_id = refund_hint.provider_refund_id
    payment_id = refund_hint.payment_id
    order_id = payment_hint.order_id

    gateway_response = fetch_razorpay_refund(gateway_refund_id)

    if gateway_response.get("id") != gateway_refund_id:
        raise ValueError("Gateway refund ID mismatch")

    gateway_status = gateway_response.get("status")
    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Unknown refund status from gateway")

    # Lock records in standard order: Order -> Payment -> Refund.
    order = db.execute(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
    ).scalar_one_or_none()
    if order is None:
        raise ValueError("Associated order not found")

    payment = db.execute(
        select(Payment)
        .where(Payment.id == payment_id)
        .with_for_update()
    ).scalar_one_or_none()
    if payment is None:
        raise ValueError("Associated payment not found")

    refund = db.execute(
        select(Refund)
        .where(Refund.id == refund_id, Refund.payment_id == payment.id)
        .with_for_update()
    ).scalar_one_or_none()
    if refund is None:
        raise ValueError("Refund not found")

    if refund.provider_refund_id != gateway_refund_id:
        raise ValueError("Refund reference changed")

    if gateway_response.get("payment_id") != payment.provider_payment_id:
        raise ValueError("Gateway payment does not match internal payment")

    if int(gateway_response.get("amount", -1)) != int(
        Decimal(str(refund.amount)) * 100
    ):
        raise ValueError("Refund amount mismatch")

    if gateway_response.get("currency") != refund.currency:
        raise ValueError("Refund currency mismatch")

    previous_status = refund.status

    # Never overwrite a terminal refund status.
    if refund.status in {"processed", "failed"}:
        if refund.status == gateway_status:
            create_reconciliation_log(
                db=db,
                entity_type="refund",
                entity_id=refund.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status=gateway_status,
                resulting_status=refund.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Refund already reconciled",
                "refund_id": str(refund.id),
                "status": refund.status,
            }

        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="mismatch",
        )
        return {
            "result": "mismatch",
            "message": "Terminal refund status preserved",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }

    # Keep processing refunds in processing while gateway still reports pending.
    if gateway_status == "pending":
        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="unchanged",
        )
        return {
            "result": "unchanged",
            "message": "Refund is still pending at gateway",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "gateway_status": gateway_status,
        }

    refund.status = gateway_status
    refund.speed_requested = gateway_response.get(
        "speed_requested",
        refund.speed_requested,
    )
    refund.speed_processed = gateway_response.get("speed_processed")
    refund.gateway_response = {
        "id": gateway_response.get("id"),
        "status": gateway_status,
        "amount": gateway_response.get("amount"),
        "currency": gateway_response.get("currency"),
        "payment_id": gateway_response.get("payment_id"),
        "speed_requested": gateway_response.get("speed_requested"),
        "speed_processed": gateway_response.get("speed_processed"),
        "acquirer_data": gateway_response.get("acquirer_data"),
    }

    recalculate_payment_refund_status(db, payment)
    recalculate_order_payment_status(db, order)
    create_reconciliation_log(
        db=db,
        entity_type="refund",
        entity_id=refund.id,
        provider="razorpay",
        previous_status=previous_status,
        gateway_status=gateway_status,
        resulting_status=refund.status,
        result="reconciled",
    )
    db.flush()

    return {
        "result": "reconciled",
        "message": "Refund reconciled successfully",
        "refund_id": str(refund.id),
        "local_status": refund.status,
        "gateway_status": gateway_status,
        "payment_status": payment.status,
        "order_payment_status": order.payment_status,
    }
