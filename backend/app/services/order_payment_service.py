from decimal import Decimal

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund


def recalculate_order_payment_status(
    db: Session,
    order: Order,
) -> str:

    payments = db.execute(
        select(Payment).where(
            Payment.order_id == order.id
        )
    ).scalars().all()

    total_paid = Decimal("0.00")
    total_refunded = Decimal("0.00")

    for payment in payments:

        if payment.status in {
            "captured",
            "partially_refunded",
            "refunded",
        }:
            total_paid += Decimal(str(payment.amount))

        processed_refunds = db.execute(
            select(
                func.coalesce(func.sum(Refund.amount), 0)
            ).where(
                Refund.payment_id == payment.id,
                Refund.status == "processed",
            )
        ).scalar_one()

        total_refunded += Decimal(str(processed_refunds))

    net_paid = total_paid - total_refunded
    order_total = Decimal(str(order.total_amount))

    if total_refunded > 0 and net_paid <= 0:
        payment_status = "refunded"

    elif total_refunded > 0:
        payment_status = "partially_refunded"

    elif net_paid >= order_total:
        payment_status = "paid"

    elif net_paid > 0:
        payment_status = "partially_paid"

    else:
        payment_status = "unpaid"

    order.payment_status = payment_status

    return payment_status



def get_order_net_paid(
    db: Session,
    order: Order,
) -> Decimal:
    payments = db.execute(
        select(Payment).where(
            Payment.order_id == order.id
        )
    ).scalars().all()

    total_paid = Decimal("0.00")
    total_refunded = Decimal("0.00")

    for payment in payments:
        if payment.status in {
            "captured",
            "partially_refunded",
            "refunded",
        }:
            total_paid += Decimal(str(payment.amount))

        refunded = db.execute(
            select(
                func.coalesce(func.sum(Refund.amount), 0)
            ).where(
                Refund.payment_id == payment.id,
                Refund.status == "processed",
            )
        ).scalar_one()

        total_refunded += Decimal(str(refunded))

    return total_paid - total_refunded
