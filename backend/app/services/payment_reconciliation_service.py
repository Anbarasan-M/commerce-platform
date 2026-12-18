from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.seller_order import SellerOrder

from app.services.payment_gateway import (
    fetch_razorpay_order_payments,
    fetch_razorpay_payment,
)
from app.services.payment_service import (
    finalize_captured_payment,
    handle_failed_payment,
    record_payment_capture_conflict_locked,
)
from app.services.reconciliation_log_service import (
    create_reconciliation_log,
)


def reconcile_payment(
    db: Session,
    payment_id,
) -> dict:
    """
    Reconcile one local payment against Razorpay without holding DB locks across gateway calls.

    Phase 1: Read payment identifiers without locks and close read snapshot.
    Phase 2: Fetch authoritative gateway payment state outside DB locks.
    Phase 3: Lock Order -> SellerOrders (id ASC) -> Payment (FOR UPDATE + populate_existing),
             revalidate all identifiers/amounts/status, and apply idempotent state transition.
    """
    # ------------------------------------------------------------------
    # Phase 1: Lock-free scalar read
    # ------------------------------------------------------------------
    payment_hint = db.execute(
        select(
            Payment.id,
            Payment.order_id,
            Payment.provider,
            Payment.provider_order_id,
            Payment.provider_payment_id,
            Payment.amount,
            Payment.currency,
            Payment.status,
        ).where(Payment.id == payment_id)
    ).one_or_none()

    if payment_hint is None:
        raise ValueError("Payment not found")

    if payment_hint.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if not payment_hint.provider_order_id:
        raise ValueError("Razorpay order ID missing")

    hint_order_id = payment_hint.order_id
    hint_status = payment_hint.status
    hint_provider_order_id = payment_hint.provider_order_id
    hint_provider_payment_id = payment_hint.provider_payment_id
    hint_amount_paise = int(
        (Decimal(str(payment_hint.amount)) * Decimal("100")).quantize(Decimal("1"))
    )
    hint_currency = payment_hint.currency

    # Close read transaction before external Razorpay network I/O.
    db.rollback()

    # ------------------------------------------------------------------
    # Phase 2: External Razorpay API calls outside DB locks
    # ------------------------------------------------------------------
    gateway_payment: dict | None = None
    allow_sibling_capture_pid = False
    multiple_captured_count = 0
    no_capture_gateway_status = "not_captured"

    if hint_status == "failed":
        gateway_payments: list[dict] = []
        if hint_provider_payment_id:
            direct_payment = fetch_razorpay_payment(hint_provider_payment_id)
            if direct_payment.get("status") == "captured":
                gateway_payment = direct_payment
            else:
                no_capture_gateway_status = str(
                    direct_payment.get("status") or "failed"
                )
                allow_sibling_capture_pid = True
                gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
                gateway_payments = gateway_response.get("items", []) or []
        else:
            allow_sibling_capture_pid = True
            gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
            gateway_payments = gateway_response.get("items", []) or []

        if gateway_payment is None:
            captured_candidates = [
                item for item in gateway_payments if item.get("status") == "captured"
            ]
            if len(captured_candidates) > 1:
                multiple_captured_count = len(captured_candidates)
            elif len(captured_candidates) == 1:
                gateway_payment = captured_candidates[0]
            else:
                if not hint_provider_payment_id and gateway_payments:
                    no_capture_gateway_status = str(
                        gateway_payments[0].get("status") or "not_captured"
                    )
    else:
        if hint_provider_payment_id:
            gateway_payment = fetch_razorpay_payment(hint_provider_payment_id)
        else:
            gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
            gateway_payments = gateway_response.get("items", [])

            matching_payments = [
                item
                for item in gateway_payments
                if item.get("amount") == hint_amount_paise
                and item.get("currency") == hint_currency
            ]

            if len(matching_payments) != 1:
                return {
                    "result": "unchanged",
                    "message": "Unable to uniquely identify gateway payment",
                    "payment_id": str(payment_id),
                    "matches": len(matching_payments),
                }

            gateway_payment = matching_payments[0]

    gateway_payment_id: str | None = None
    if gateway_payment is not None:
        if gateway_payment.get("order_id") != hint_provider_order_id:
            raise ValueError("Razorpay order ID mismatch")

        if gateway_payment.get("amount") != hint_amount_paise:
            raise ValueError("Payment amount mismatch")

        if gateway_payment.get("currency") != hint_currency:
            raise ValueError("Payment currency mismatch")

        gateway_payment_id = gateway_payment.get("id")
        if not gateway_payment_id:
            raise ValueError("Gateway payment ID missing")

        if (
            not allow_sibling_capture_pid
            and hint_provider_payment_id
            and hint_provider_payment_id != gateway_payment_id
        ):
            raise ValueError("Razorpay payment ID mismatch")

    # ------------------------------------------------------------------
    # Phase 3: Reacquire canonical locks and revalidate live DB state
    # ------------------------------------------------------------------
    order = db.execute(
        select(Order)
        .where(Order.id == hint_order_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if order is None:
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

    payment = db.execute(
        select(Payment)
        .where(Payment.id == payment_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if payment is None:
        raise ValueError("Payment not found")

    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.provider_order_id != hint_provider_order_id:
        raise ValueError("Razorpay order ID mismatch")

    if multiple_captured_count > 1:
        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=payment.status,
            gateway_status="multiple_captured",
            resulting_status=payment.status,
            result="mismatch",
            error=(
                f"Detected {multiple_captured_count} captured gateway payments on "
                f"order {payment.provider_order_id}; manual resolution required"
            ),
        )
        db.flush()
        return {
            "result": "mismatch",
            "message": "Multiple captured gateway payments detected; manual resolution required",
            "payment_id": str(payment.id),
            "captured_count": multiple_captured_count,
            "local_status": payment.status,
            "gateway_status": "multiple_captured",
            "reconciliation_required": True,
        }

    if gateway_payment is None:
        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=payment.status,
            gateway_status=no_capture_gateway_status,
            resulting_status=payment.status,
            result="unchanged",
        )
        db.flush()
        return {
            "result": "unchanged",
            "message": "Payment already reconciled",
            "payment_id": str(payment.id),
            "status": payment.status,
        }

    locked_amount_paise = int(
        (Decimal(str(payment.amount)) * Decimal("100")).quantize(Decimal("1"))
    )
    if gateway_payment.get("amount") != locked_amount_paise:
        raise ValueError("Payment amount mismatch")

    if gateway_payment.get("currency") != payment.currency:
        raise ValueError("Payment currency mismatch")

    if (
        not allow_sibling_capture_pid
        and payment.provider_payment_id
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

        conflict_id_str: str | None = None
        if payment.status == "failed" and gateway_status == "captured":
            captured_dec = (
                Decimal(str(gateway_payment["amount"])) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            conflict = record_payment_capture_conflict_locked(
                db,
                order=order,
                payment=payment,
                gateway_payment_id=gateway_payment_id,
                captured_amount=captured_dec,
                currency=gateway_payment.get("currency") or payment.currency,
                provider=payment.provider,
                provider_order_id=payment.provider_order_id,
                gateway_response=gateway_payment,
                detected_via="reconciliation",
            )
            conflict_id_str = str(conflict.id)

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
        resp = {
            "result": "mismatch",
            "message": "Terminal payment status preserved",
            "payment_id": str(payment.id),
            "gateway_payment_id": gateway_payment_id,
            "local_status": payment.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }
        if conflict_id_str is not None:
            resp["conflict_id"] = conflict_id_str
        return resp

    if gateway_status == "authorized":
        payment.status = "authorized"
        payment.provider_payment_id = gateway_payment_id
        payment.payment_method = gateway_payment.get("method")
        payment.gateway_response = gateway_payment
        payment.failure_reason = None

    elif gateway_status == "captured":
        finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=gateway_payment_id,
            gateway_payment=gateway_payment,
            gateway_response_payload=gateway_payment,
            detected_via="reconciliation",
        )

    elif gateway_status == "failed":
        handle_failed_payment(
            db,
            order=order,
            payment=payment,
            failure_reason=(
                gateway_payment.get("error_description")
                or gateway_payment.get("error_reason")
                or "Payment failed"
            ),
            gateway_payment_id=gateway_payment_id,
            gateway_response=gateway_payment,
        )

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
