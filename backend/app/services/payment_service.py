import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.metrics import payments_captured_total
from app.models.order import Order
from app.models.payment import Payment
from app.models.seller_order import SellerOrder
from app.services.commission_service import (
    allocate_gateway_fee_deterministically,
    snapshot_seller_order_commission,
)
from app.services.inventory_reservation_service import (
    ensure_reservations_for_marketplace_order,
    release_reservations_for_marketplace_order,
)
from app.services.ledger_service import post_seller_order_capture_entries
from app.services.order_payment_service import recalculate_order_payment_status
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)
from app.services.payment_gateway import (
    fetch_razorpay_payment,
    get_razorpay_client,
    verify_razorpay_signature,
)

logger = logging.getLogger(__name__)

MONEY_QUANT = Decimal("0.01")


class PaymentCaptureConflictError(ValueError):
    """Raised when gateway reports capture for a locally failed/ineligible payment."""

    def __init__(
        self,
        message: str,
        *,
        payment_id: uuid.UUID,
        provider: str,
        previous_status: str,
        gateway_status: str | None = "captured",
    ) -> None:
        super().__init__(message)
        self.payment_id = payment_id
        self.provider = provider
        self.previous_status = previous_status
        self.gateway_status = gateway_status

PAYMENT_SORT_COLUMNS = {
    "created_at": Payment.created_at,
    "amount": Payment.amount,
    "status": Payment.status,
}


def generate_payment_number() -> str:
    return f"PAY-{uuid.uuid4().hex[:12].upper()}"


def _extract_gateway_fee_decimal(gateway_payment: dict) -> Decimal:
    """Convert Razorpay integer paise fee (if present) into Decimal currency units."""
    raw_fee = gateway_payment.get("fee")
    if raw_fee is None:
        return Decimal("0.00")
    fee_decimal = (Decimal(str(raw_fee)) / Decimal("100")).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if fee_decimal < Decimal("0.00"):
        raise ValueError("Gateway fee cannot be negative")
    return fee_decimal


def finalize_captured_payment(
    db: Session,
    *,
    order: Order,
    payment: Payment,
    seller_orders: list[SellerOrder],
    gateway_payment_id: str,
    gateway_payment: dict,
    gateway_response_payload: dict | None = None,
) -> bool:
    """
    Canonical idempotent capture handler shared by:
      - Synchronous payment verification
      - payment.captured webhook processing
      - Payment reconciliation

    Precondition: caller holds FOR UPDATE locks in canonical order:
      Order -> SellerOrders (id ASC) -> Payment.

    Returns True if this call transitioned the payment to captured, False if already captured.
    Does not commit or rollback.
    """
    if payment.status in {"captured", "partially_refunded", "refunded"}:
        if payment.provider_payment_id and payment.provider_payment_id != gateway_payment_id:
            raise ValueError("Another payment has already been captured")
        # Ensure ledger entries and order payment status remain consistent (idempotent no-op).
        if order.business_id is None and seller_orders:
            for so in sorted(seller_orders, key=lambda s: s.id):
                snapshot_seller_order_commission(db, so)
                post_seller_order_capture_entries(
                    db,
                    seller_order=so,
                    payment=payment,
                    gateway_fee=Decimal(str(so.gateway_fee_amount)),
                )
        recalculate_order_payment_status(db, order)
        return False

    if payment.status == "failed":
        raise PaymentCaptureConflictError(
            "Cannot capture payment in failed status; manual reconciliation required",
            payment_id=payment.id,
            provider=payment.provider,
            previous_status=payment.status,
            gateway_status=gateway_payment.get("status") or "captured",
        )

    if payment.status not in {"pending", "initiated", "authorized"}:
        raise PaymentCaptureConflictError(
            f"Cannot capture payment with status {payment.status}",
            payment_id=payment.id,
            provider=payment.provider,
            previous_status=payment.status,
            gateway_status=gateway_payment.get("status") or "captured",
        )

    if order.payment_status == "paid":
        raise ValueError("Order has already been paid by another payment")

    if order.status in {"cancelled", "shipped", "delivered"}:
        raise ValueError("Order is no longer eligible for payment confirmation")

    payment.provider_payment_id = gateway_payment_id
    payment.payment_method = gateway_payment.get("method")
    payment.status = "captured"
    payment.failure_reason = None
    if gateway_response_payload is not None:
        payment.gateway_response = gateway_response_payload
    else:
        payment.gateway_response = {
            "status": gateway_payment.get("status"),
            "method": gateway_payment.get("method"),
            "captured": gateway_payment.get("captured"),
        }

    db.flush()
    if (
        order.refund_status == "none"
        and order.payment_status == "unpaid"
        and Decimal(str(payment.amount)) >= Decimal(str(order.total_amount))
    ):
        order.payment_status = "paid"
    else:
        recalculate_order_payment_status(db, order)

    # For marketplace orders (order.business_id is None), snapshot commissions,
    # allocate actual captured gateway fees, and post immutable seller ledger entries.
    if order.business_id is None and seller_orders:
        ordered_sos = sorted(seller_orders, key=lambda s: s.id)
        total_gw_fee = _extract_gateway_fee_decimal(gateway_payment)
        fee_allocations = allocate_gateway_fee_deterministically(
            ordered_sos, total_gw_fee
        )
        for so in ordered_sos:
            so.gateway_fee_amount = fee_allocations[so.id]
            snapshot_seller_order_commission(db, so, force_recalculate=True)
            post_seller_order_capture_entries(
                db,
                seller_order=so,
                payment=payment,
                gateway_fee=so.gateway_fee_amount,
            )

    payments_captured_total.inc()
    return True


def handle_failed_payment(
    db: Session,
    *,
    order: Order,
    payment: Payment,
    failure_reason: str,
    gateway_payment_id: str | None = None,
    gateway_response: dict | None = None,
) -> bool:
    """
    Canonical handler for payment failure across verification, webhooks, and reconciliation.

    Precondition: caller holds FOR UPDATE locks in canonical order:
      Order -> SellerOrders (id ASC) -> Payment.

    Releases marketplace inventory reservations ONLY if no other valid/active/captured
    payment exists on the order and the order remains unpaid.
    """
    if payment.status in {"captured", "partially_refunded", "refunded"}:
        return False

    payment.status = "failed"
    if gateway_payment_id:
        payment.provider_payment_id = gateway_payment_id
    payment.failure_reason = failure_reason
    if gateway_response is not None:
        payment.gateway_response = gateway_response

    db.flush()
    recalculate_order_payment_status(db, order)

    if order.business_id is None and order.payment_status == "unpaid":
        other_valid_payment = db.execute(
            select(Payment.id)
            .where(
                Payment.order_id == order.id,
                Payment.id != payment.id,
                Payment.status.in_(
                    (
                        "pending",
                        "initiated",
                        "authorized",
                        "captured",
                        "partially_refunded",
                        "refunded",
                    )
                ),
            )
            .limit(1)
        ).scalar_one_or_none()

        if other_valid_payment is None:
            release_reservations_for_marketplace_order(
                db, order.id, release_status="released"
            )

    return True


def _create_payment_for_locked_order(
    db: Session,
    *,
    order: Order,
    provider: str,
    business_id: uuid.UUID | None,
    store_id: uuid.UUID | None,
) -> Payment:
    if order.status == "cancelled":
        raise ValueError("Cannot pay for a cancelled order")

    if order.status in {"shipped", "delivered"}:
        raise ValueError(
            "Cannot initiate payment for an already shipped order"
        )

    if order.payment_status == "paid":
        raise ValueError("Order has already been paid")

    active_payment = db.execute(
        select(Payment).where(
            Payment.order_id == order.id,
            Payment.status.in_(["pending", "initiated", "authorized"]),
        )
    ).scalar_one_or_none()

    if active_payment:
        raise ValueError("An active payment attempt already exists")

    # If a prior failed attempt released marketplace reservations, re-reserve stock.
    if order.business_id is None:
        ensure_reservations_for_marketplace_order(db, order.id)

    payment = Payment(
        order_id=order.id,
        business_id=business_id,
        store_id=store_id,
        payment_number=generate_payment_number(),
        provider=provider.lower(),
        amount=Decimal(str(order.total_amount)),
        currency=(order.currency or "INR").upper(),
        status="pending",
    )

    db.add(payment)
    db.commit()
    db.refresh(payment)
    return payment


def _create_razorpay_order_for_locked_payment(
    db: Session,
    payment: Payment,
) -> dict:
    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.status != "pending":
        raise ValueError("Only pending payments can be initiated")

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


def _verify_payment_core(
    db: Session,
    *,
    payment_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
    business_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> Payment:
    # 1. Read payment identifiers without acquiring row locks.
    stmt = (
        select(
            Payment.id,
            Payment.order_id,
            Payment.provider,
            Payment.provider_order_id,
            Payment.provider_payment_id,
            Payment.status,
            Payment.amount,
            Payment.currency,
        )
        .join(Order, Order.id == Payment.order_id)
        .where(Payment.id == payment_id)
    )
    if business_id is not None:
        stmt = stmt.where(Payment.business_id == business_id)
    if customer_id is not None:
        stmt = stmt.where(Order.customer_id == customer_id)
    if guest_order_number is not None and guest_email is not None:
        stmt = stmt.where(
            Order.order_number == guest_order_number.strip().upper(),
            Order.customer_email == guest_email.strip().lower(),
            Order.customer_id.is_(None),
        )

    payment_hint = db.execute(stmt).one_or_none()

    if not payment_hint:
        raise ValueError("Payment not found")

    if payment_hint.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment_hint.provider_order_id != razorpay_order_id:
        raise ValueError("Razorpay order ID mismatch")

    if payment_hint.status == "captured":
        if payment_hint.provider_payment_id == razorpay_payment_id:
            return db.get(Payment, payment_hint.id)
        raise ValueError("Another payment has already been captured")

    if payment_hint.status not in {"initiated", "authorized"}:
        raise ValueError(
            f"Cannot verify payment with status {payment_hint.status}"
        )

    order_id = payment_hint.order_id
    expected_amount = int(payment_hint.amount * 100)
    expected_currency = payment_hint.currency
    expected_order_id = payment_hint.provider_order_id

    # End read transaction before external gateway verification & fetch.
    db.rollback()

    # 2. Verify signature and fetch payment outside DB locks.
    verify_razorpay_signature(
        razorpay_order_id=razorpay_order_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_signature=razorpay_signature,
    )

    gateway_payment = fetch_razorpay_payment(razorpay_payment_id)

    if gateway_payment["order_id"] != expected_order_id:
        raise ValueError("Gateway payment order mismatch")

    if gateway_payment["amount"] != expected_amount:
        raise ValueError("Payment amount mismatch")

    if gateway_payment["currency"] != expected_currency:
        raise ValueError("Payment currency mismatch")

    gateway_status = gateway_payment["status"]

    try:
        # 3. Acquire locks in canonical order: Order -> SellerOrder (id ASC) -> Payment.
        order_stmt = select(Order).where(Order.id == order_id)
        if business_id is not None:
            order_stmt = order_stmt.where(Order.business_id == business_id)
        order = db.execute(
            order_stmt.execution_options(populate_existing=True).with_for_update()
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

        pay_stmt = select(Payment).where(Payment.id == payment_id)
        if business_id is not None:
            pay_stmt = pay_stmt.where(Payment.business_id == business_id)
        payment = db.execute(
            pay_stmt.execution_options(populate_existing=True).with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Payment not found")

        if payment.status == "captured":
            if payment.provider_payment_id == razorpay_payment_id:
                db.commit()
                return payment
            raise ValueError("Another payment has already been captured")

        if payment.status not in {"initiated", "authorized"}:
            raise ValueError(
                f"Cannot verify payment with status {payment.status}"
            )

        if gateway_status == "authorized":
            payment.status = "authorized"
            payment.provider_payment_id = razorpay_payment_id
            db.commit()
            db.refresh(payment)
            return payment

        if gateway_status != "captured":
            handle_failed_payment(
                db,
                order=order,
                payment=payment,
                failure_reason=(
                    gateway_payment.get("error_description")
                    or f"Gateway payment status: {gateway_status}"
                ),
                gateway_payment_id=razorpay_payment_id,
            )
            db.commit()
            db.refresh(payment)
            return payment

        newly_captured = finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=razorpay_payment_id,
            gateway_payment=gateway_payment,
        )

        captured_order_id = str(order.id)
        captured_payment_id = str(payment.id)

        db.commit()
        db.refresh(payment)

        if newly_captured:
            logger.info(
                "Payment captured via verification",
                extra={
                    "business_id": str(business_id) if business_id else None,
                    "order_id": captured_order_id,
                    "payment_id": captured_payment_id,
                    "provider_payment_id": razorpay_payment_id,
                },
            )

        return payment

    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------------------
# Legacy Business-Scoped Payment APIs (preserved for SaaS compatibility)
# ---------------------------------------------------------------------------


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

        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .with_for_update()
        ).scalars().all()

        payment = _create_payment_for_locked_order(
            db,
            order=order,
            provider=provider,
            business_id=order.business_id,
            store_id=order.store_id,
        )

        logger.info(
            "Payment initiated",
            extra={
                "business_id": str(order.business_id),
                "order_id": str(order.id),
                "payment_id": str(payment.id),
                "provider": payment.provider,
                "amount": str(payment.amount),
            },
        )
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

        return _create_razorpay_order_for_locked_payment(db, payment)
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
    return _verify_payment_core(
        db,
        payment_id=payment_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_order_id=razorpay_order_id,
        razorpay_signature=razorpay_signature,
        business_id=business_id,
    )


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


# ---------------------------------------------------------------------------
# Marketplace Customer & Guest Payment APIs
# ---------------------------------------------------------------------------


def initiate_marketplace_payment(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
    provider: str = "razorpay",
) -> Payment:
    """Initiate a single marketplace payment covering a parent Order and its SellerOrders."""
    try:
        stmt = select(Order).where(Order.business_id.is_(None))
        if customer_id is not None and order_id is not None:
            stmt = stmt.where(
                Order.id == order_id,
                Order.customer_id == customer_id,
            )
        elif guest_order_number is not None and guest_email is not None:
            stmt = stmt.where(
                Order.order_number == guest_order_number.strip().upper(),
                Order.customer_email == guest_email.strip().lower(),
                Order.customer_id.is_(None),
            )
        else:
            raise ValueError("Order lookup parameters missing")

        order = db.execute(stmt.with_for_update()).scalar_one_or_none()
        if not order:
            raise ValueError("Order not found")

        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .with_for_update()
        ).scalars().all()

        return _create_payment_for_locked_order(
            db,
            order=order,
            provider=provider,
            business_id=None,
            store_id=None,
        )
    except Exception:
        db.rollback()
        raise


def create_marketplace_razorpay_order(
    db: Session,
    *,
    payment_id: uuid.UUID,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> dict:
    try:
        stmt = (
            select(Payment)
            .join(Order, Order.id == Payment.order_id)
            .where(
                Payment.id == payment_id,
                Order.business_id.is_(None),
            )
        )
        if customer_id is not None:
            stmt = stmt.where(Order.customer_id == customer_id)
        elif guest_order_number is not None and guest_email is not None:
            stmt = stmt.where(
                Order.order_number == guest_order_number.strip().upper(),
                Order.customer_email == guest_email.strip().lower(),
                Order.customer_id.is_(None),
            )
        else:
            raise ValueError("Authorization context missing")

        payment = db.execute(stmt.with_for_update()).scalar_one_or_none()
        if not payment:
            raise ValueError("Payment not found")

        return _create_razorpay_order_for_locked_payment(db, payment)
    except Exception:
        db.rollback()
        raise


def verify_marketplace_payment(
    db: Session,
    *,
    payment_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> Payment:
    return _verify_payment_core(
        db,
        payment_id=payment_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_order_id=razorpay_order_id,
        razorpay_signature=razorpay_signature,
        customer_id=customer_id,
        guest_order_number=guest_order_number,
        guest_email=guest_email,
    )


def list_marketplace_order_payments(
    db: Session,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> list[Payment]:
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.customer_id == customer_id)
        .first()
    )
    if not order:
        raise ValueError("Order not found")

    return (
        db.execute(
            select(Payment)
            .where(Payment.order_id == order.id)
            .order_by(Payment.created_at.desc(), Payment.id.desc())
        )
        .scalars()
        .all()
    )
