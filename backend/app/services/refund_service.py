import logging
import uuid

from decimal import Decimal
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.payment import Payment
from app.models.refund import Refund
from app.schemas.refund import RefundCreate

from app.core.metrics import refunds_processed_total
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.returns import Return, ReturnItem
from app.models.shipment import ShipmentItem

from app.services.payment_gateway import create_razorpay_refund, fetch_razorpay_refund
from app.services.order_payment_service import recalculate_order_payment_status
from app.services.payment_webhook_service import recalculate_payment_refund_status
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)

logger = logging.getLogger(__name__)


REFUND_SORT_COLUMNS = {
    "created_at": Refund.created_at,
    "amount": Refund.amount,
    "status": Refund.status,
}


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

    # --------------------------------------------------
    # 1. Read identifiers without acquiring locks.
    # --------------------------------------------------

    refund_hint = db.execute(
        select(
            Refund.id,
            Refund.payment_id,
            Payment.order_id,
        )
        .join(Payment, Refund.payment_id == Payment.id)
        .where(
            Refund.id == refund_id,
            Payment.business_id == business_id,
        )
    ).one_or_none()

    if not refund_hint:
        raise ValueError("Refund not found")

    payment_id = refund_hint.payment_id
    order_id = refund_hint.order_id

    db.rollback()

    # --------------------------------------------------
    # 2. Lock records in standard order.
    # Order -> Payment -> Refund
    # --------------------------------------------------

    try:
        order = db.execute(
            select(Order)
            .where(
                Order.id == order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Associated order not found")

        payment = db.execute(
            select(Payment)
            .where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Associated payment not found")

        refund = db.execute(
            select(Refund)
            .where(
                Refund.id == refund_id,
                Refund.payment_id == payment.id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not refund:
            raise ValueError("Refund not found")

        if refund.provider != "razorpay":
            raise ValueError("Unsupported refund provider")

        if refund.status != "pending":
            raise ValueError("Only pending refunds can be submitted")

        if not payment.provider_payment_id:
            raise ValueError("Gateway payment ID is missing")

        # Mark processing before external API call.
        refund.status = "processing"

        # Preserve the values needed after the transaction.
        gateway_payment_id = payment.provider_payment_id
        amount_in_paise = int(refund.amount * 100)
        refund_number = refund.refund_number
        refund_speed = refund.speed_requested

        db.commit()

    except Exception:
        db.rollback()
        raise

    # --------------------------------------------------
    # 3. Make external API call outside the transaction.
    # --------------------------------------------------

    try:
        gateway_response = create_razorpay_refund(
            payment_id=gateway_payment_id,
            amount=amount_in_paise,
            refund_number=refund_number,
            speed=refund_speed,
        )

    except Exception:
        # Keep processing for reconciliation.
        raise

    # --------------------------------------------------
    # 4. Validate gateway response.
    # --------------------------------------------------

    gateway_refund_id = gateway_response.get("id")
    gateway_status = gateway_response.get("status")

    if not gateway_refund_id:
        raise ValueError("Gateway refund ID is missing")

    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Invalid gateway refund status")

    if gateway_response.get("payment_id") != gateway_payment_id:
        raise ValueError("Gateway payment ID mismatch")

    if int(gateway_response.get("amount", -1)) != amount_in_paise:
        raise ValueError("Gateway refund amount mismatch")

    if gateway_response.get("currency") != payment.currency:
        raise ValueError("Gateway refund currency mismatch")

    # --------------------------------------------------
    # 5. Reacquire locks after the API call.
    # A webhook may have updated these records meanwhile.
    # --------------------------------------------------

    try:
        order = db.execute(
            select(Order)
            .where(
                Order.id == order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Associated order not found")

        payment = db.execute(
            select(Payment)
            .where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Associated payment not found")

        refund = db.execute(
            select(Refund)
            .where(
                Refund.id == refund_id,
                Refund.payment_id == payment.id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not refund:
            raise ValueError("Refund not found")

        # Ensure the gateway refund ID hasn't changed.
        if (
            refund.provider_refund_id
            and refund.provider_refund_id != gateway_refund_id
        ):
            raise ValueError("Refund ID mismatch")

        refund.provider_refund_id = gateway_refund_id

        # Never overwrite a terminal state established by a webhook.
        if refund.status not in {"processed", "failed"}:

            prev_refund_status = refund.status
            refund.status = gateway_status
            if prev_refund_status != "processed" and gateway_status == "processed":
                refunds_processed_total.inc()

            refund.speed_requested = gateway_response.get(
                "speed_requested",
                refund.speed_requested,
            )

            refund.speed_processed = gateway_response.get(
                "speed_processed"
            )

        refund.gateway_response = {
            "id": gateway_refund_id,
            "status": gateway_response.get("status"),
            "amount": gateway_response.get("amount"),
            "currency": gateway_response.get("currency"),
            "payment_id": gateway_response.get("payment_id"),
            "speed_requested": gateway_response.get("speed_requested"),
            "speed_processed": gateway_response.get("speed_processed"),
        }

        # Recalculate associated payment and order.
        recalculate_payment_refund_status(db, payment)
        recalculate_order_payment_status(db, order)

        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise


def sync_refund_status(
    db: Session,
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
) -> Refund:

    # --------------------------------------------------
    # 1. Read identifiers without acquiring row locks.
    # --------------------------------------------------

    refund_hint = db.execute(
        select(
            Refund.id,
            Refund.payment_id,
            Refund.provider_refund_id,
            Payment.order_id,
        )
        .join(Payment, Refund.payment_id == Payment.id)
        .where(
            Refund.id == refund_id,
            Payment.business_id == business_id,
        )
    ).one_or_none()

    if not refund_hint:
        raise ValueError("Refund not found")

    gateway_refund_id = refund_hint.provider_refund_id

    if not gateway_refund_id:
        raise ValueError("Razorpay refund ID is missing")

    payment_id = refund_hint.payment_id
    order_id = refund_hint.order_id

    # End the read transaction before making the API request.
    db.rollback()

    # --------------------------------------------------
    # 2. Fetch refund status outside the DB transaction.
    # --------------------------------------------------

    gateway_response = fetch_razorpay_refund(
        gateway_refund_id
    )

    if gateway_response.get("id") != gateway_refund_id:
        raise ValueError("Gateway refund ID mismatch")

    if not gateway_response.get("payment_id"):
        raise ValueError("Gateway payment ID is missing")

    gateway_status = gateway_response.get("status")

    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Unknown refund status from gateway")

    try:
        # --------------------------------------------------
        # 3. Acquire locks in standard order:
        # Order -> Payment -> Refund
        # --------------------------------------------------

        order = db.execute(
            select(Order)
            .where(
                Order.id == order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Associated order not found")

        payment = db.execute(
            select(Payment)
            .where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Associated payment not found")

        refund = db.execute(
            select(Refund)
            .where(
                Refund.id == refund_id,
                Refund.payment_id == payment.id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not refund:
            raise ValueError("Refund not found")

        # --------------------------------------------------
        # 4. Revalidate gateway response against locked data.
        # --------------------------------------------------

        if refund.provider_refund_id != gateway_refund_id:
            raise ValueError("Refund reference changed")

        if payment.order_id != order.id:
            raise ValueError("Payment order mismatch")

        if gateway_response.get("payment_id") != payment.provider_payment_id:
            raise ValueError("Gateway payment does not match internal payment")

        if int(gateway_response.get("amount", -1)) != int(
            refund.amount * 100
        ):
            raise ValueError("Refund amount mismatch")

        if gateway_response.get("currency") != refund.currency:
            raise ValueError("Refund currency mismatch")

        # --------------------------------------------------
        # 5. Protect terminal refund states.
        # --------------------------------------------------

        if refund.status in {"processed", "failed"}:
            if refund.status != gateway_status:
                raise ValueError(
                    "Refund has already reached a different terminal status"
                )

        prev_refund_status = refund.status
        refund.status = gateway_status
        if prev_refund_status != "processed" and gateway_status == "processed":
            refunds_processed_total.inc()

        refund.speed_requested = gateway_response.get(
            "speed_requested",
            refund.speed_requested,
        )

        refund.speed_processed = gateway_response.get(
            "speed_processed"
        )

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

        # --------------------------------------------------
        # 6. Recalculate payment status.
        # --------------------------------------------------

        db.flush()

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

        # --------------------------------------------------
        # 7. Recalculate order payment status.
        # --------------------------------------------------

        recalculate_order_payment_status(db, order)

        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise
    
    
def initiate_return_refund(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
) -> list[Refund]:

    refund_ids = []

    try:
        # 1. Find the return and lock its order.
        return_request = db.execute(
            select(Return).where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
        ).scalar_one_or_none()

        if not return_request:
            raise ValueError("Return request not found")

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

        # 2. Lock the return.
        return_request = db.execute(
            select(Return)
            .where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one()

        if return_request.status != "completed":
            raise ValueError(
                "Refunds can only be initiated for completed returns"
            )

        # 3. Prevent duplicate refund creation.
        existing_refunds = db.execute(
            select(Refund.id).where(
                Refund.return_id == return_id
            )
        ).scalars().all()

        if existing_refunds:
            raise ValueError(
                "Refunds have already been initiated for this return"
            )

        # 4. Calculate the refund amount.
        return_items = db.execute(
            select(ReturnItem, OrderItem)
            .join(
                ShipmentItem,
                ShipmentItem.id == ReturnItem.shipment_item_id,
            )
            .join(
                OrderItem,
                OrderItem.id == ShipmentItem.order_item_id,
            )
            .where(ReturnItem.return_id == return_id)
        ).all()

        refund_amount = Decimal("0.00")

        for return_item, order_item in return_items:
            refund_amount += (
                Decimal(str(order_item.unit_price))
                * return_item.quantity
            )

        refund_amount = refund_amount.quantize(Decimal("0.01"))

        if refund_amount <= 0:
            raise ValueError("No refundable amount found")

        # 5. Lock eligible payments in a consistent order.
        payments = db.execute(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.business_id == business_id,
                Payment.provider == "razorpay",
                Payment.status.in_(
                    REFUNDABLE_PAYMENT_STATUSES
                ),
            )
            .order_by(Payment.id)
            .with_for_update()
        ).scalars().all()

        remaining_amount = refund_amount

        # 6. Allocate the refund across available payment balances.
        for payment in payments:

            if remaining_amount <= 0:
                break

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

            refundable_balance = (
                Decimal(str(payment.amount))
                - Decimal(str(reserved_amount))
            )

            if refundable_balance <= 0:
                continue

            allocation = min(
                remaining_amount,
                refundable_balance,
            )

            refund = _create_refund_record(
                db=db,
                payment=payment,
                refund_data=RefundCreate(
                    amount=allocation,
                    reason=f"Return {return_request.return_number}",
                    speed_requested="normal",
                ),
                user_id=user_id,
            )

            refund.return_id = return_id

            db.flush()

            refund_ids.append(refund.id)
            remaining_amount -= allocation

        if remaining_amount > 0:
            raise ValueError(
                f"Insufficient refundable payment balance. "
                f"Remaining amount: {remaining_amount}"
            )

        # 7. Commit all refund records together.
        db.commit()

    except Exception:
        db.rollback()
        raise

    # 8. Submit refunds after committing.
    for refund_id in refund_ids:
        try:
            submit_refund_to_razorpay(
                db=db,
                business_id=business_id,
                refund_id=refund_id,
            )

        except Exception:
            logger.exception(
                "Failed to submit refund %s to Razorpay",
                refund_id,
            )
            db.rollback()

    # Return every persisted refund associated with this return,
    # regardless of whether Razorpay submission succeeded.
    return db.execute(
        select(Refund)
        .where(Refund.return_id == return_id)
        .order_by(Refund.created_at)
    ).scalars().all()


def get_business_refunds(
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
        select(Refund)
        .join(Payment, Refund.payment_id == Payment.id)
        .where(Payment.business_id == business_id)
    )

    if status:
        stmt = stmt.where(Refund.status == status)

    if order_id:
        stmt = stmt.where(Refund.order_id == order_id)

    stmt = apply_sorting(
        stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)