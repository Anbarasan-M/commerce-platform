from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_order import SellerOrder

MONEY_QUANT = Decimal("0.01")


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
            Refund.is_orphaned_capture_refund.is_(False),
        )
    ).scalar_one()

    return (
        total_paid.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        Decimal(str(processed_refunds)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
    )


def recalculate_payment_refund_status(
    db: Session,
    payment: Payment,
) -> str:
    """
    Recalculate payment status based on non-orphaned processed refunds.

    Preserves 'failed' and pre-capture statuses without overwriting them.
    """
    if payment.status == "failed":
        return payment.status

    if payment.status not in {"captured", "partially_refunded", "refunded"}:
        return payment.status

    db.flush()

    processed_amount = db.execute(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.payment_id == payment.id,
            Refund.status == "processed",
            Refund.is_orphaned_capture_refund.is_(False),
        )
    ).scalar_one()

    processed_amount = Decimal(str(processed_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    payment_amount = Decimal(str(payment.amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    if processed_amount >= payment_amount:
        payment.status = "refunded"
    elif processed_amount > Decimal("0.00"):
        payment.status = "partially_refunded"
    else:
        payment.status = "captured"

    return payment.status


def recalculate_seller_order_refund_status(
    db: Session,
    seller_order: SellerOrder,
) -> str:
    """
    Recalculate SellerOrder.refund_status from processed non-orphaned refunds.

    Returns 'refunded' only once total processed refunds reach seller_order.total_amount
    (so merchandise-only return refunds on an order with shipping remain 'partially_refunded').
    """
    db.flush()

    processed_amount = db.execute(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.seller_order_id == seller_order.id,
            Refund.status == "processed",
            Refund.is_orphaned_capture_refund.is_(False),
        )
    ).scalar_one()

    processed = Decimal(str(processed_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    so_total = Decimal(str(seller_order.total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    if processed <= Decimal("0.00"):
        seller_order.refund_status = "none"
    elif so_total > Decimal("0.00") and processed >= so_total:
        seller_order.refund_status = "refunded"
    else:
        seller_order.refund_status = "partially_refunded"

    return seller_order.refund_status


def recalculate_marketplace_order_refund_status(
    db: Session,
    order: Order,
    seller_orders: list[SellerOrder] | None = None,
) -> str:
    """
    Deterministically aggregate parent Marketplace Order.refund_status from child
    SellerOrders and processed non-orphaned order refunds.
    """
    db.flush()

    if order.business_id is not None:
        return order.refund_status

    if seller_orders is None:
        seller_orders = (
            db.execute(
                select(SellerOrder)
                .where(SellerOrder.marketplace_order_id == order.id)
                .order_by(SellerOrder.id.asc())
            )
            .scalars()
            .all()
        )

    order_refunded_raw = db.execute(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.order_id == order.id,
            Refund.status == "processed",
            Refund.is_orphaned_capture_refund.is_(False),
        )
    ).scalar_one()
    total_refunded = Decimal(str(order_refunded_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    order_total = Decimal(str(order.total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    if seller_orders:
        if (
            all(so.refund_status == "none" for so in seller_orders)
            and total_refunded <= Decimal("0.00")
        ):
            order.refund_status = "none"
        elif (
            all(so.refund_status == "refunded" for so in seller_orders)
            and order_total > Decimal("0.00")
            and total_refunded >= order_total
        ):
            order.refund_status = "refunded"
        else:
            order.refund_status = "partially_refunded"
    else:
        if total_refunded <= Decimal("0.00"):
            order.refund_status = "none"
        elif order_total > Decimal("0.00") and total_refunded >= order_total:
            order.refund_status = "refunded"
        else:
            order.refund_status = "partially_refunded"

    return order.refund_status


def recalculate_order_payment_status(
    db: Session,
    order: Order,
) -> str:
    total_paid, total_refunded = _compute_order_payment_totals(db, order.id)
    net_paid = total_paid - total_refunded
    order_total = Decimal(str(order.total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    # Marketplace orders keep payment_status independent from refunds: once paid,
    # payment_status stays "paid" while Order.refund_status tracks refunds.
    if order.business_id is None:
        if total_paid >= order_total:
            payment_status = "paid"
        elif total_paid > Decimal("0.00"):
            payment_status = "partially_paid"
        else:
            payment_status = "unpaid"
    else:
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


def get_order_payment_coverage(
    db: Session,
    order: Order,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (total_paid, total_refunded, net_paid) for an order."""
    total_paid, total_refunded = _compute_order_payment_totals(db, order.id)
    return total_paid, total_refunded, total_paid - total_refunded
