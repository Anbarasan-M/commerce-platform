from decimal import Decimal

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund


def _compute_order_payment_totals(
    db: Session,
    order_id,
) -> tuple[Decimal, Decimal]:
    payments = db.execute(
        select(Payment.id, Payment.status, Payment.amount).where(
            Payment.order_id == order_id
        )
    ).all()

    if not payments:
        return Decimal("0.00"), Decimal("0.00")

    total_paid = Decimal("0.00")
    payment_ids = []
    for payment_id, status, amount in payments:
        payment_ids.append(payment_id)
        if status in {"captured", "partially_refunded", "refunded"}:
            total_paid += Decimal(str(amount))

    processed_refunds = db.execute(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.payment_id.in_(payment_ids),
            Refund.status == "processed",
        )
    ).scalar_one()

    return total_paid, Decimal(str(processed_refunds))


def recalculate_order_payment_status(
    db: Session,
    order: Order,
) -> str:
    total_paid, total_refunded = _compute_order_payment_totals(db, order.id)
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
    total_paid, total_refunded = _compute_order_payment_totals(db, order.id)
    return total_paid - total_refunded
