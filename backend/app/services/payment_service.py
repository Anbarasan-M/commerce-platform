import uuid

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment

from app.services.payment_gateway import (
    get_razorpay_client,
    verify_razorpay_signature,
    fetch_razorpay_payment,
)

from app.core.config import settings
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)


PAYMENT_SORT_COLUMNS = {
    "created_at": Payment.created_at,
    "amount": Payment.amount,
    "status": Payment.status,
}


def generate_payment_number() -> str:
    return f"PAY-{uuid.uuid4().hex[:12].upper()}"


def initiate_payment(
    db: Session,
    business_id,
    order_id,
    provider: str,
):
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
            raise ValueError("Order not found")

        if order.status == "cancelled":
            raise ValueError("Cannot pay for a cancelled order")

        if order.status in {"shipped", "delivered"}:
            raise ValueError(
                "Cannot initiate payment for an already shipped order"
            )

        if order.payment_status == "paid":
            raise ValueError("Order has already been paid")

        # Prevent another active payment attempt.
        active_payment = db.execute(
            select(Payment).where(
                Payment.order_id == order.id,
                Payment.status.in_(
                    ["pending", "initiated", "authorized"]
                ),
            )
        ).scalar_one_or_none()

        if active_payment:
            raise ValueError(
                "An active payment attempt already exists"
            )

        payment = Payment(
            order_id=order.id,
            business_id=order.business_id,
            store_id=order.store_id,
            payment_number=generate_payment_number(),
            provider=provider.lower(),
            amount=Decimal(str(order.total_amount)),
            currency="INR",
            status="pending",
        )

        db.add(payment)
        db.commit()
        db.refresh(payment)

        return payment

    except Exception:
        db.rollback()
        raise

def create_razorpay_order(
    db: Session,
    payment_id,
    business_id,
):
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

        if payment.provider != "razorpay":
            raise ValueError("Unsupported payment provider")

        if payment.status != "pending":
            raise ValueError(
                "Only pending payments can be initiated"
            )

        # Convert rupees into paise.
        amount_in_paise = int(payment.amount * 100)

        client = get_razorpay_client()

        razorpay_order = client.order.create(
            data={
                "amount": amount_in_paise,
                "currency": payment.currency,
                "receipt": payment.payment_number,
                "notes": {
                    "payment_id": str(payment.id),
                    "order_id": str(payment.order_id),
                },
            }
        )

        payment.provider_order_id = razorpay_order["id"]
        payment.status = "initiated"
        payment.gateway_response = {
            "razorpay_order_status": razorpay_order["status"],
        }

        db.commit()
        db.refresh(payment)

        return {
            "payment_id": payment.id,
            "payment_number": payment.payment_number,
            "razorpay_key_id": settings.RAZORPAY_KEY_ID,
            "razorpay_order_id": razorpay_order["id"],
            "amount": razorpay_order["amount"],
            "currency": razorpay_order["currency"],
        }

    except Exception:
        db.rollback()
        raise


def verify_payment(
    db: Session,
    business_id,
    payment_id,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
):
    try:
        # 1. Lock the internal payment record.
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

        if payment.provider != "razorpay":
            raise ValueError("Unsupported payment provider")

        # 2. Ensure the gateway order belongs to this payment.
        if payment.provider_order_id != razorpay_order_id:
            raise ValueError("Razorpay order ID mismatch")

        # 3. Handle repeated verification requests.
        if payment.status == "captured":
            if payment.provider_payment_id == razorpay_payment_id:
                db.commit()
                return payment

            raise ValueError(
                "Another payment has already been captured"
            )

        if payment.status not in {"initiated", "authorized"}:
            raise ValueError(
                f"Cannot verify payment with status {payment.status}"
            )

        # 4. Verify signature.
        verify_razorpay_signature(
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )

        # 5. Fetch payment directly from Razorpay.
        gateway_payment = fetch_razorpay_payment(
            razorpay_payment_id
        )

        # 6. Verify gateway payment details.
        if gateway_payment["order_id"] != payment.provider_order_id:
            raise ValueError("Gateway payment order mismatch")

        expected_amount = int(payment.amount * 100)

        if gateway_payment["amount"] != expected_amount:
            raise ValueError("Payment amount mismatch")

        if gateway_payment["currency"] != payment.currency:
            raise ValueError("Payment currency mismatch")

        # 7. Check actual gateway payment status.
        gateway_status = gateway_payment["status"]

        if gateway_status == "authorized":
            payment.status = "authorized"

            db.commit()
            db.refresh(payment)

            return payment

        if gateway_status != "captured":
            payment.status = "failed"
            payment.failure_reason = (
                gateway_payment.get("error_description")
                or f"Gateway payment status: {gateway_status}"
            )

            db.commit()
            db.refresh(payment)

            return payment

        # 8. Lock the associated order.
        order = db.execute(
            select(Order)
            .where(
                Order.id == payment.order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Associated order not found")

        if order.payment_status == "paid":
            raise ValueError(
                "Order has already been paid by another payment"
            )

        if order.status in {"cancelled", "shipped", "delivered"}:
            raise ValueError(
                "Order is no longer eligible for payment confirmation"
            )

        # 9. Update internal payment.
        payment.provider_payment_id = razorpay_payment_id
        payment.payment_method = gateway_payment.get("method")
        payment.status = "captured"
        payment.failure_reason = None

        # Store only necessary gateway information.
        payment.gateway_response = {
            "status": gateway_status,
            "method": gateway_payment.get("method"),
            "captured": gateway_payment.get("captured"),
        }

        # 10. Update order.
        order.payment_status = "paid"

        db.commit()
        db.refresh(payment)

        return payment

    except Exception:
        db.rollback()
        raise


def get_business_payments(
    db: Session,
    business_id: uuid.UUID,
    page: int = 1,
    page_size: int = 10,
    status: str | None = None,
    provider: str | None = None,
    order_id: uuid.UUID | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    stmt = select(Payment).where(Payment.business_id == business_id)

    if status:
        stmt = stmt.where(Payment.status == status)

    if provider:
        stmt = stmt.where(Payment.provider == provider)

    if order_id:
        stmt = stmt.where(Payment.order_id == order_id)

    stmt = apply_sorting(
        stmt, Payment, PAYMENT_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)