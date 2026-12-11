from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment

from app.services.payment_gateway import (
    fetch_razorpay_payment,
    fetch_razorpay_order_payments,
)

from app.services.order_payment_service import (
    recalculate_order_payment_status,
)
from app.services.reconciliation_log_service import (
    create_reconciliation_log,
)


def reconcile_payment(
    db: Session,
    payment_id,
) -> dict:
    """
    Reconcile one local payment against Razorpay.
    """

    # Locate payment.
    payment_hint = db.get(Payment, payment_id)

    if payment_hint is None:
        raise ValueError("Payment not found")

    if payment_hint.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if not payment_hint.provider_order_id:
        raise ValueError("Razorpay order ID missing")

    # Lock order first.
    order = db.execute(
        select(Order)
        .where(Order.id == payment_hint.order_id)
        .with_for_update()
    ).scalar_one_or_none()

    if order is None:
        raise ValueError("Associated order not found")

    # Lock payment.
    payment = db.execute(
        select(Payment)
        .where(Payment.id == payment_id)
        .with_for_update()
    ).scalar_one_or_none()

    if payment is None:
        raise ValueError("Payment not found")

    # Fetch gateway information.
    if payment.provider_payment_id:
        gateway_payment = fetch_razorpay_payment(
            payment.provider_payment_id
        )
    else:
        gateway_response = fetch_razorpay_order_payments(
            payment.provider_order_id
        )

        gateway_payments = gateway_response.get("items", [])

        matching_payments = [
            item
            for item in gateway_payments
            if item.get("amount") == int(payment.amount * 100)
            and item.get("currency") == payment.currency
        ]

        if len(matching_payments) != 1:
            return {
                "result": "unchanged",
                "message": "Unable to uniquely identify gateway payment",
                "payment_id": str(payment.id),
                "matches": len(matching_payments),
            }

        gateway_payment = matching_payments[0]

    # Validate gateway identifiers.
    if gateway_payment.get("order_id") != payment.provider_order_id:
        raise ValueError("Razorpay order ID mismatch")

    if gateway_payment.get("amount") != int(payment.amount * 100):
        raise ValueError("Payment amount mismatch")

    if gateway_payment.get("currency") != payment.currency:
        raise ValueError("Payment currency mismatch")

    gateway_payment_id = gateway_payment.get("id")

    if not gateway_payment_id:
        raise ValueError("Gateway payment ID missing")

    if (
        payment.provider_payment_id
        and payment.provider_payment_id != gateway_payment_id
    ):
        raise ValueError("Razorpay payment ID mismatch")

    gateway_status = gateway_payment.get("status")
    previous_status = payment.status

    # Never overwrite a terminal payment status.
    if payment.status in {
        "captured",
        "partially_refunded",
        "refunded",
        "failed",
    }:
        if (
            (payment.status == "failed" and gateway_status == "failed")
            or (
                payment.status in {"captured", "partially_refunded", "refunded"}
                and gateway_status == "captured"
            )
        ):
            create_reconciliation_log(
                db=db,
                entity_type="payment",
                entity_id=payment.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status=gateway_status,
                resulting_status=payment.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Payment already reconciled",
                "payment_id": str(payment.id),
                "status": payment.status,
            }

        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=payment.status,
            result="mismatch",
        )
        return {
            "result": "mismatch",
            "message": "Terminal payment status preserved",
            "payment_id": str(payment.id),
            "local_status": payment.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }

    if gateway_status == "authorized":
        payment.status = "authorized"

    elif gateway_status == "captured":
        payment.status = "captured"

    elif gateway_status == "failed":
        payment.status = "failed"

    else:
        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=payment.status,
            result="unchanged",
        )
        return {
            "result": "unchanged",
            "message": "Gateway payment is not in a final state",
            "payment_id": str(payment.id),
            "gateway_status": gateway_status,
        }

    payment.provider_payment_id = gateway_payment_id
    payment.payment_method = gateway_payment.get("method")
    payment.gateway_response = gateway_payment

    if gateway_status == "failed":
        payment.failure_reason = (
            gateway_payment.get("error_description")
            or gateway_payment.get("error_reason")
            or "Payment failed"
        )
    else:
        payment.failure_reason = None

    if gateway_status == "captured":
        db.flush()

        recalculate_order_payment_status(
            db,
            order,
        )

    create_reconciliation_log(
        db=db,
        entity_type="payment",
        entity_id=payment.id,
        provider="razorpay",
        previous_status=previous_status,
        gateway_status=gateway_status,
        resulting_status=payment.status,
        result="reconciled",
    )

    db.flush()

    return {
        "result": "reconciled",
        "message": "Payment reconciled successfully",
        "payment_id": str(payment.id),
        "local_status": payment.status,
        "gateway_status": gateway_status,
    }