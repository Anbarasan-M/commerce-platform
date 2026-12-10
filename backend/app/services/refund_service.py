import uuid

from decimal import Decimal
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.payment import Payment
from app.models.refund import Refund
from app.schemas.refund import RefundCreate

from app.services.payment_gateway import create_razorpay_refund, fetch_razorpay_refund


ACTIVE_REFUND_STATUSES = {"pending", "processing"}

REFUNDABLE_PAYMENT_STATUSES = {
    "captured",
    "partially_refunded",
}


def generate_refund_number() -> str:
    return f"REF-{uuid.uuid4().hex[:12].upper()}"


def _create_refund_record(
    db: Session,
    payment: Payment,
    refund_data: RefundCreate,
    user_id: uuid.UUID | None = None,
) -> Refund:

    """
    Create a refund record within the caller's transaction.

    The caller must lock the payment row before calling
    this helper to prevent concurrent refund reservations.

    This function does not commit or rollback.
    """
    
    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.status not in REFUNDABLE_PAYMENT_STATUSES:
        raise ValueError(
            "Only captured payments can be refunded"
        )

    if not payment.provider_payment_id:
        raise ValueError("Gateway payment ID is missing")

    # Calculate the amount already refunded or reserved.
    reserved_amount = db.execute(
        select(
            func.coalesce(
                func.sum(Refund.amount),
                0,
            )
        ).where(
            Refund.payment_id == payment.id,
            Refund.status.in_(
                ACTIVE_REFUND_STATUSES | {"processed"}
            ),
        )
    ).scalar_one()

    reserved_amount = Decimal(str(reserved_amount))

    refundable_balance = (
        Decimal(str(payment.amount)) - reserved_amount
    )

    if refundable_balance <= 0:
        raise ValueError("No refundable balance available")

    refund_amount = (
        refund_data.amount
        if refund_data.amount is not None
        else refundable_balance
    )

    refund_amount = Decimal(str(refund_amount))

    if refund_amount > refundable_balance:
        raise ValueError(
            f"Refund amount exceeds available balance "
            f"of {refundable_balance}"
        )

    refund = Refund(
        payment_id=payment.id,
        order_id=payment.order_id,
        refund_number=generate_refund_number(),
        provider=payment.provider,
        amount=refund_amount,
        currency=payment.currency,
        status="pending",
        reason=refund_data.reason,
        speed_requested=refund_data.speed_requested,
        initiated_by_user_id=user_id,
    )

    db.add(refund)
    db.flush()

    return refund


def initiate_refund(
    db: Session,
    business_id: uuid.UUID,
    payment_id: uuid.UUID,
    user_id: uuid.UUID,
    refund_data: RefundCreate,
) -> Refund:

    try:
        payment = db.execute(
            select(Payment)
            .where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Payment not found")

        refund = _create_refund_record(
            db=db,
            payment=payment,
            refund_data=refund_data,
            user_id=user_id,
        )

        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise


def submit_refund_to_razorpay(
    db: Session,
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
) -> Refund:

    refund = db.execute(
        select(Refund)
        .join(Payment, Refund.payment_id == Payment.id)
        .where(
            Refund.id == refund_id,
            Payment.business_id == business_id,
        )
        .with_for_update()
    ).scalar_one_or_none()

    if not refund:
        raise ValueError("Refund not found")

    if refund.provider != "razorpay":
        raise ValueError("Unsupported refund provider")

    if refund.status != "pending":
        raise ValueError(
            "Only pending refunds can be submitted"
        )

    payment = db.execute(
        select(Payment)
        .where(Payment.id == refund.payment_id)
    ).scalar_one()

    if not payment.provider_payment_id:
        raise ValueError("Gateway payment ID is missing")

    # Mark as processing before making the external API call.
    refund.status = "processing"

    db.commit()
    db.refresh(refund)

    amount_in_paise = int(refund.amount * 100)

    try:
        gateway_response = create_razorpay_refund(
            payment_id=payment.provider_payment_id,
            amount=amount_in_paise,
            refund_number=refund.refund_number,
            speed=refund.speed_requested,
        )

    except Exception:
        # Do not mark the refund as failed automatically.
        # A network timeout could mean Razorpay received the request
        # but our application did not receive its response.
        # Keep it processing for reconciliation.
        raise

    # Save the response from Razorpay.
    refund.provider_refund_id = gateway_response["id"]

    refund.status = gateway_response.get(
        "status",
        "pending",
    )

    refund.speed_requested = gateway_response.get(
        "speed_requested",
        refund.speed_requested,
    )

    refund.speed_processed = gateway_response.get(
        "speed_processed"
    )

    refund.gateway_response = {
        "id": gateway_response.get("id"),
        "status": gateway_response.get("status"),
        "amount": gateway_response.get("amount"),
        "currency": gateway_response.get("currency"),
        "payment_id": gateway_response.get("payment_id"),
        "speed_requested": gateway_response.get("speed_requested"),
        "speed_processed": gateway_response.get("speed_processed"),
    }

    db.commit()
    db.refresh(refund)

    return refund


def sync_refund_status(
    db: Session,
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
) -> Refund:

    # First read the refund without holding a database lock
    # while making an external API request.
    refund = db.execute(
        select(Refund)
        .join(Payment, Refund.payment_id == Payment.id)
        .where(
            Refund.id == refund_id,
            Payment.business_id == business_id,
        )
    ).scalar_one_or_none()

    if not refund:
        raise ValueError("Refund not found")

    if not refund.provider_refund_id:
        raise ValueError("Razorpay refund ID is missing")

    gateway_refund_id = refund.provider_refund_id

    # External API call happens outside the DB transaction.
    gateway_response = fetch_razorpay_refund(
        gateway_refund_id
    )

    # Validate that the gateway returned the expected refund.
    if gateway_response.get("id") != gateway_refund_id:
        raise ValueError("Gateway refund ID mismatch")

    if gateway_response.get("payment_id") is None:
        raise ValueError("Gateway payment ID is missing")

    gateway_status = gateway_response.get("status")

    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Unknown refund status from gateway")

    try:
        # Lock refund and payment before updating internal records.
        locked_refund = db.execute(
            select(Refund)
            .where(Refund.id == refund_id)
            .with_for_update()
        ).scalar_one_or_none()

        if not locked_refund:
            raise ValueError("Refund not found")

        payment = db.execute(
            select(Payment)
            .where(Payment.id == locked_refund.payment_id)
            .with_for_update()
        ).scalar_one()

        if locked_refund.provider_refund_id != gateway_refund_id:
            raise ValueError("Refund reference changed")

        if gateway_response.get("payment_id") != payment.provider_payment_id:
            raise ValueError("Gateway payment does not match internal payment")

        if int(gateway_response.get("amount", -1)) != int(
            locked_refund.amount * 100
        ):
            raise ValueError("Refund amount mismatch")

        if gateway_response.get("currency") != locked_refund.currency:
            raise ValueError("Refund currency mismatch")

        # Do not allow a terminal state to move backwards.
        if locked_refund.status in {"processed", "failed"}:
            if locked_refund.status != gateway_status:
                raise ValueError(
                    "Refund has already reached a different terminal status"
                )

        locked_refund.status = gateway_status

        locked_refund.speed_requested = gateway_response.get(
            "speed_requested",
            locked_refund.speed_requested,
        )

        locked_refund.speed_processed = gateway_response.get(
            "speed_processed"
        )

        # Store only useful response fields.
        locked_refund.gateway_response = {
            "id": gateway_response.get("id"),
            "status": gateway_status,
            "amount": gateway_response.get("amount"),
            "currency": gateway_response.get("currency"),
            "payment_id": gateway_response.get("payment_id"),
            "speed_requested": gateway_response.get("speed_requested"),
            "speed_processed": gateway_response.get("speed_processed"),
            "acquirer_data": gateway_response.get("acquirer_data"),
        }

        db.flush()

        # Calculate the total successfully refunded amount.
        processed_amount = db.execute(
            select(
                func.coalesce(
                    func.sum(Refund.amount),
                    0,
                )
            ).where(
                Refund.payment_id == payment.id,
                Refund.status == "processed",
            )
        ).scalar_one()

        processed_amount = Decimal(str(processed_amount))

        if processed_amount == Decimal(str(payment.amount)):
            payment.status = "refunded"

        elif processed_amount > 0:
            payment.status = "partially_refunded"

        else:
            payment.status = "captured"

        db.commit()
        db.refresh(locked_refund)

        return locked_refund

    except Exception:
        db.rollback()
        raise